"""Issue #798：共有算力池多机单点预约排空（保留 exclusive=host/gpu，防全池锁卡陪等）与共享清单认领撞车静默跳过测试。"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fixtures import Hosts, fake_status, usage_row  # noqa: E402


class PoolSingleHoldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts = Hosts(self.d)
        self.m = self.hosts.m

    def tearDown(self):
        self.hosts.close()
        self.tmp.cleanup()

    def _setup_pool_worker(self, hid, pool_hosts, *, ngpus=2, total_mb=81920.0, free_mb=81920.0, mem_gb=128.0, cpu=16.0, own=None):
        w = self.hosts.worker(hid)
        pol = {
            "cap": 1800,
            "hl": 86400,
            "w": {},
            "own": dict(own or {"pa": "u_a", "pb": "u_b"}),
            "pool": "p1",
            "pool_hosts": list(pool_hosts),
            "claim": [{"pool": "p1", "projects": None}],
        }
        (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")
        w.info = {
            "os": "linux",
            "gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}", "total": total_mb, "free": free_mb, "name": "A100"} for i in range(ngpus)],
            "mem": {"limit": mem_gb, "anon": 4.0},
            "cpu_quota": cpu,
            "cpu_quota_src": "cfs",
        }
        return w, pol

    def _add_shared_queue(self, name, proj, lines):
        sd = self.hosts.home / "hosts" / "pool:p1" / "shared"
        sd.mkdir(parents=True, exist_ok=True)
        q, = self.hosts.queues({name: lines}, proj)
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q["logs"], exist_ok=True)
        (sd / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": proj}),
            encoding="utf-8",
        )
        return dict(q, shared="p1", pool="p1")

    def _make_peer_room(self, now, *, ngpus=2, total_mb=81920.0, jobs=(), cut=None, mem_gb=128.0, cpu=16.0):
        return {
            "cards": [[i, total_mb, total_mb, ""] for i in range(ngpus)],
            "ng": ngpus,
            "cap": int(cpu),
            "cpu": float(cpu),
            "mem": [float(mem_gb), 8.0, float(mem_gb)],
            "tags": {},
            "os": "linux",
            "jobs": list(jobs),
            "nrun": len(jobs),
            **({"cut": list(cut)} if cut else {}),
        }

    def _put_running(self, w, name, proj, gpus, *, t0, est_min, vram=10.0, ram=4.0, cpus=2, excl=None, pid=99991):
        w.running[f"run:{name}"] = {
            "key": f"run:{name}",
            "kind": "queue",
            "project": proj,
            "name": name,
            "pid": pid,
            "t0": t0,
            "gpus": list(gpus),
            "ngpu": len(gpus),
            "vram": vram,
            "excl": excl,
            "est": {"vram": vram, "ram": ram, "cpus": cpus, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
            "est_min": est_min,
            "use": {},
            "q": {"key": f"q_{name}", "root": str(self.d), "jobs": f"{name}.txt", "state": str(self.d), "logs": str(self.d), "project": proj, "stop": "boundary"},
        }

    def test_pool_hold_pick_deterministic_and_hysteresis(self):
        pick = self.m.pool_hold_pick
        # 最快优先
        self.assertEqual(pick({"h1": (0, 600), "h2": (0, 1200)}), "h1")
        # 60s 向上分桶 + host id 确定性 tie-break：550s 与 590s 均在 600s 桶内
        self.assertEqual(pick({"h2": (0, 550), "h1": (0, 590)}), "h1")
        # 现任滞回（120s 内不换机）
        self.assertEqual(pick({"h1": (0, 500), "h2": (0, 600)}, cur_holders=["h2"], hyst=120, bucket=60), "h2")
        # 差值超滞回立即切机
        self.assertEqual(pick({"h1": (0, 400), "h2": (0, 600)}, cur_holders=["h2"], hyst=120, bucket=60), "h1")
        # 另一台已立即可用 (0, 0) 而现任仍在等，不等滞回立即切给空机
        self.assertEqual(pick({"h1": (0, 0), "h2": (0, 60)}, cur_holders=["h2"], hyst=120, bucket=60), "h1")
        # 并发初态双现任 1 轮收敛为单台
        self.assertEqual(pick({"h1": (0, 600), "h2": (0, 600)}, cur_holders=["h1", "h2"], hyst=120, bucket=60), "h1")
        # 未知时长档 (1, unk_n) 确定性挑单台；有已知时长档时立即切给已知档
        self.assertEqual(pick({"h2": (1, 1), "h1": (1, 2)}), "h2")
        self.assertEqual(pick({"h1": (1, 1), "h2": (1, 1)}), "h1")
        self.assertEqual(pick({"h1": (0, 1800), "h2": (1, 1)}, cur_holders=["h2"]), "h1")
        # 现任不在候选集（如掉线/满盘）时自动切到次快主机
        self.assertEqual(pick({"h2": (0, 900), "h3": (0, 1500)}, cur_holders=["h1"]), "h2")
        self.assertIsNone(pick({}))

    def test_pool_allows_exclusive_host_and_gpu(self):
        # 维护者已定硬约束：绝不禁止 exclusive=host / exclusive=gpu 进共有算力池
        f = self.d / "bench.txt"
        f.write_text("bench_host|echo 1   # exclusive=host est_min=20\nbench_gpu|echo 2   # exclusive=gpu est_min=10\n", encoding="utf-8")
        self.assertIsNone(self.m.pool_refuse(str(f), "boundary", None))

    def test_exclusive_host_single_hold_backfill_and_full_card_cspan(self):
        # 3 台 2 卡机：h1 剩 10 分钟腾空、h2 剩 40 分钟、h3 剩 60 分钟
        # 共享清单含 1 条 exclusive=host 任务 + 1 条 5 分钟短任务（可回填） + 1 条 25 分钟长任务（不可回填 h1，但可在 h2/h3 满速跑）
        now = self.hosts.now()
        pool_hosts = ["h1", "h2", "h3"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=2)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=2)
        w3, pol3 = self._setup_pool_worker("h3", pool_hosts, ngpus=2)
        self._add_shared_queue("q_excl", "pa", ["bench_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=30"])
        self._add_shared_queue("q_short", "pb", ["short_bf|sleep 10   # gpus=1 vram=10 est_min=5"])
        self._add_shared_queue("q_long", "pb", ["long_run|sleep 10   # gpus=1 vram=10 est_min=25"])

        # 三台都在卡 0 上跑着不同剩余时长的任务，卡 1 空着
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0)   # 剩 10 分钟
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=50.0)   # 剩 40 分钟
        self._put_running(w3, "bg3", "pb", ["GPU-h3-0"], t0=now - 600, est_min=70.0)   # 剩 60 分钟

        def write_peer(hid, rem_s):
            room = self._make_peer_room(
                now, ngpus=2,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=2.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}", "total": 81920.0, "free": 81920.0, "name": "A100"} for i in range(2)]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )

        write_peer("h1", 600)
        write_peer("h2", 2400)
        write_peer("h3", 3600)

        def run_admit_only(w, pol):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
            admit_reqs = [r for r in reqs if not r["held"] and not r["dep"]]
            w.assign_pool_holds(admit_reqs, limits, now, pol)
            launched = []
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]

            def _place(r):
                S = w.snapshot(limits, gpus, [])
                return w.place(r, S, launch=lambda rr, cs: launched.append(rr["name"]) and None)

            out = self.m.admit(admit_reqs, set(), pol, {}, now, _place, lambda r: None, cuse={}, contended=True)
            return launched, out

        # 在最快主机 h1：承接 bench_host 整机排空预约，回填 5 分钟短任务 short_bf，拦截 25 分钟长任务 long_run
        l1, out1 = run_admit_only(w1, pol1)
        self.assertIn("short_bf", l1)
        self.assertNotIn("long_run", l1)
        self.assertTrue(any(v["cards"] == ["*"] for v in w1.excl_hold.values()))
        why_long1 = next(why for r, why, _ in out1 if r["name"] == "long_run")
        self.assertIn("留给等腾空的独占任务", why_long1)

        # 在其余两台主机 h2 / h3：绝不写 excl_hold，不陪等，照常满速放行 long_run 与 short_bf
        for w, pol in ((w2, pol2), (w3, pol3)):
            launched, out = run_admit_only(w, pol)
            self.assertEqual(w.excl_hold, {}, w.host)
            self.assertIn("long_run", launched, w.host)
            bench_row = next((r, why, pos) for r, why, pos in out if r["name"] == "bench_host")
            self.assertEqual(bench_row[2].get("hold_host"), "h1")
            self.assertFalse(bench_row[2].get("barrier"))
            self.assertIn("由主机 h1 预约排空", bench_row[1])

        # 验证整机独占在 2 卡机运行期间按整机全卡数（2.0 卡）计竞争期 c_spans 与 cuse（复用 #797）
        w1.running.clear()
        w1.excl_hold.clear()
        self._put_running(w1, "bench_host", "pa", ["GPU-h1-0"], t0=now, est_min=30.0, excl="host")
        self.assertEqual(w1.job_cards(w1.running["run:bench_host"]), 2.0)
        w1._contended = True
        w1._init_cspan(w1.running["run:bench_host"])
        t2 = self.hosts.advance(60)
        w1.update_cspans(t2, contended=True)
        spans = w1.running["run:bench_host"]["use"]["c_spans"]
        self.assertEqual(len(spans), 1)
        self.assertAlmostEqual(spans[0][1] - spans[0][0], 60.0, delta=1.0)
        rec = w1.usage_rec(w1.running["run:bench_host"], "0", None, False)
        self.assertEqual(rec["cards"], 2.0)
        self.assertTrue(rec["c_spans"])

    def test_exclusive_gpu_single_hold_and_tiebreak(self):
        # 两台 1 卡机预计腾空时刻落在同一 60s 桶，exclusive=gpu 按 host id 确定性由 h1 留卡，h2 不留卡
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_xg", "pa", ["ex_gpu|sleep 10   # exclusive=gpu gpus=1 vram=10 est_min=20"])
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 610, est_min=20.0)   # 剩 590s
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 630, est_min=20.0)   # 剩 570s（同属 600s 桶）

        for hid, rem_s in (("h1", 590), ("h2", 570)):
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )

        for w, pol, expect_hold in ((w1, pol1, True), (w2, pol2, False)):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
            w.assign_pool_holds(reqs, limits, now, pol)
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]
            self.m.admit(reqs, set(), pol, {}, now, lambda r: w.place(r, w.snapshot(limits, gpus, []), launch=lambda rr, cs: None), lambda r: None)
            self.assertEqual(bool(w.excl_hold), expect_hold, w.host)

    def test_barrier_single_hold_prevents_pool_lockout(self):
        # 普通大显存共享任务（vram=60，非独占）等满 wait_cap（甚至满 STARVE_S）且所属主体 0 卡在跑（#798/#876）：
        # 仅最快主机 h1 设 barrier 拦住长任务，h2 虽排最前评估（starve=240）但放不下时不设 barrier、不留卡、照常放行其他项目普通任务，
        # 且等待原因与 format_status 明确说明“已由主机 h1 预约排空，本机不陪等”
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_big", "pa", ["big_vram|sleep 10   # gpus=1 vram=60 est_min=30"])
        self._add_shared_queue("q_norm", "pb", ["norm_job|sleep 10   # gpus=1 vram=10 est_min=30"])
        # h1 跑 30G 任务剩 10 分钟（装不下 60G，但装得下 10G），h2 跑 30G 任务剩 50 分钟
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0, vram=30.0)
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=60.0, vram=30.0)

        for hid, rem_s in (("h1", 600), ("h2", 3000)):
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [30720.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 51200.0, "name": "A100"}]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
                share={"run": [["pb", 0.375, now - 600, now + rem_s, []]]},
            )

        def run_host(w, pol):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
                if r["name"] == "big_vram":
                    r["since"] = now - 5 * 3600    # 等满 STARVE_S（4 小时）
            w.assign_pool_holds(reqs, limits, now, pol)
            launched = []
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]
            out = self.m.admit(
                reqs, set(), pol, {}, now,
                lambda r: w.place(r, w.snapshot(limits, gpus, []), launch=lambda rr, cs: launched.append(rr["name"]) and None),
                lambda r: now + 600,
                cuse={}, contended=True, active_runs=w.active_gpu_runs(now, pol),
            )
            return launched, out

        l1, out1 = run_host(w1, pol1)
        self.assertNotIn("norm_job", l1)
        big1 = next(pos for r, _, pos in out1 if r["name"] == "big_vram")
        self.assertTrue(big1.get("barrier"))
        self.assertEqual(big1.get("starve"), 240)

        l2, out2 = run_host(w2, pol2)
        self.assertIn("norm_job", l2)
        big2 = next((why, pos) for r, why, pos in out2 if r["name"] == "big_vram")
        self.assertFalse(big2[1].get("barrier"))
        self.assertEqual(big2[1].get("starve"), 240)
        self.assertEqual(big2[1].get("hold_host"), "h1")
        self.assertIn("已等满 240 分钟排最前，本机此刻放不下且已由主机 h1 预约排空", big2[0])
        self.assertIn("本机不陪等", big2[0])
        # format_status 文案：非 holder 机标明不陪等且不标屏障
        cli_txt = self.m.format_status(
            {"t": now, "waiting": [{"queue": "q.txt", "project": "pa", "name": "big_vram", "why": big2[0], "pos": big2[1], "start": None}]},
            up=True, now=now,
        )
        self.assertIn("等满 240 分钟排到最前（已由主机 h1 预约排空，本机不陪等）", cli_txt)
        self.assertNotIn("，屏障", cli_txt)

    def test_failover_on_offline_disk_gate_drain_and_theirs(self):
        # 3 台主机：h1 最快（10 分钟）、h2 次快（30 分钟）、h3 最慢（60 分钟）
        now = self.hosts.now()
        pool_hosts = ["h1", "h2", "h3"]
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_excl", "pa", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=40.0)   # h2 剩 30 分钟

        def set_peers(h1_age=1.0, h1_disk_on=False, h1_gate_on=False, h1_ovr=(), h1_other_cpu=None, h1_cut=None, h1_holds=()):
            for hid, rem_s, extra in (
                ("h1", 600, {
                    "age": h1_age,
                    "disk_gate": {"on": h1_disk_on, "why": "满盘"} if h1_disk_on else None,
                    "gate": {"on": h1_gate_on, "at": 0.9},
                    "overrides": list(h1_ovr),
                    "room": {"other_cpu": h1_other_cpu},
                    "pool_holds": list(h1_holds),
                    "cut": h1_cut,
                }),
                ("h3", 3600, {"age": 1.0, "disk_gate": None, "gate": {"on": False, "at": 0.9}, "overrides": [], "room": {"other_cpu": None}, "pool_holds": [], "cut": None}),
            ):
                room = self._make_peer_room(
                    now, ngpus=1,
                    jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
                    cut=extra["cut"],
                )
                self.hosts.status(
                    hid, age=extra["age"], caps=list(self.m.CAPS),
                    shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                    info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
                    room=extra["room"], gpu_procs=[], external=[], overrides=extra["overrides"],
                    disk_gate=extra["disk_gate"], gate=extra["gate"],
                    **({"pool_holds": extra["pool_holds"]} if extra["pool_holds"] else {}),
                )

        def eval_h2():
            w2.peer_t = 0
            w2.peers(now, every=0)
            qs = w2.registry()
            w2.queue_durs(qs)
            _, reqs = w2.requests(qs, False, pol=pol2)
            limits = {"tags": {}}
            for r in reqs:
                w2.prep(r, now, limits)
            w2.assign_pool_holds(reqs, limits, now, pol2)
            return reqs[0].get("no_hold")

        # 正常情况：h1 最快，h2 上 no_hold == "h1"
        set_peers()
        self.assertEqual(eval_h2(), "h1")
        # 1. h1 中途掉线（age > STATUS_STALE_S）→ 自动切给次快主机 h2（no_hold 为 None）
        set_peers(h1_age=self.m.STATUS_STALE_S + 30)
        self.assertIsNone(eval_h2())
        # 2. h1 满盘（disk_gate.on=True）→ 即使曾持有 pool_holds 也自动切给 h2
        set_peers(h1_disk_on=True, h1_holds=[[self.m.path_key(self.m.list_path(str(self.d / "q_excl"), "jobs/q.txt")), "ex_host"]])
        self.assertIsNone(eval_h2())
        # 3. h1 开内存闸门 → 自动切给 h2
        set_peers(h1_gate_on=True)
        self.assertIsNone(eval_h2())
        # 4. h1 被 drain → 自动切给 h2
        set_peers(h1_ovr=[{"kind": "drain", "target": None, "until": None}])
        self.assertIsNone(eval_h2())
        # 5. h1 有外部进程占 CPU > VOID_CPU（intruders 判 xhost_theirs）→ 自动切给 h2
        set_peers(h1_other_cpu=2.5)
        self.assertIsNone(eval_h2())
        # 6. h1 临近截止（腾空后跑不完 20 分钟独占任务）→ 自动切给 h2
        set_peers(h1_cut=(now + 900, False))
        self.assertIsNone(eval_h2())

    def test_clock_skew_immune(self):
        # h1 时钟比 h2 快 300s：h1 实际剩 1200s、h2 实际剩 600s，跨容器时钟偏差不颠倒最快判断
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_excl", "pa", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=20.0)   # h2 剩 600s
        # h1 时钟快 300s，但 status.json 的 t 与 shared_room.t1 同用 h1 自己时钟：差值 1200s
        t_h1 = now + 300
        room1 = self._make_peer_room(
            t_h1, ngpus=1,
            jobs=[[t_h1 - 600, t_h1 + 1200, "bg1", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
        )
        self.hosts.status(
            "h1", age=-300.0, caps=list(self.m.CAPS),
            shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room1,
            info={"os": "linux", "gpus": [{"i": 0, "uuid": "GPU-h1-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
            room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
        )
        w2.peer_t = 0
        w2.peers(now, every=0)
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=pol2)
        for r in reqs:
            w2.prep(r, now, {"tags": {}})
        w2.assign_pool_holds(reqs, {"tags": {}}, now, pol2)
        self.assertIsNone(reqs[0].get("no_hold"))   # h2 确实更快，由 h2 承接

    def test_shared_claim_race_silent_skip_and_continues_next_row(self):
        # 共享清单 par=2（j1, j2, j3）：h2 准备认领 j1 时遭遇 h1 先一步抢锁领走 j1：
        # h2 静默跳过 j1（不写入 waiting、不发 wait 事件、不虚增虚拟 charge），并在同一轮 tick 内直接认领开跑下一行 j2！
        now = self.hosts.now()
        w2, pol2 = self._setup_pool_worker("h2", ["h1", "h2"], ngpus=2)
        q = self._add_shared_queue("q_par", "pa", [
            "# labmon: par=2",
            "j1|sleep 30   # gpus=1 vram=10 est_min=10",
            "j2|sleep 30   # gpus=1 vram=10 est_min=10",
            "j3|sleep 30   # gpus=1 vram=10 est_min=10",
        ])
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=pol2)
        self.assertEqual([r["name"] for r in reqs], ["j1", "j2"])

        # 在 h2 进入 admit 之前，模拟 h1 先抢走 j1（此时 h2 窗口已拿到 [j1, j2]）
        att1, why1, raced1 = self.m.claim_try(q, "j1", "h1", now)
        self.assertEqual((att1, why1, raced1), (1, None, False))

        limits = {"tags": {}}
        for r in reqs:
            w2.prep(r, now, limits)
        gpus = [(g["i"], g["uuid"], g["free"]) for g in w2.info["gpus"]]
        use0 = {"pa": 0.0}
        out = self.m.admit(reqs, set(), pol2, use0, now, lambda r: w2.place(r, w2.snapshot(limits, gpus, [])), lambda r: None, cuse=dict(use0), contended=True)
        w2.note_waits([dict(r, why=why, pos=pos) for r, why, pos in out], reqs, now)

        # j1 被静默跳过，不进 waiting，也没有 wait 事件；同轮已直接认领并开跑 j2！
        self.assertEqual(out, [])
        self.assertIn("j2", [j["name"] for j in w2.running.values()])
        self.assertNotIn("j1", [j["name"] for j in w2.running.values()])
        evs = self.m.load_jsonl(w2.p.events)
        self.assertFalse(any(e.get("kind") == "wait" and "领走" in (e.get("msg") or "") for e in evs), evs)

        # 再验证：真实故障（attempts.json 损坏）不被静默吞掉，仍正常进入 waiting 并记 wait 事件
        q_bad = self._add_shared_queue("q_bad", "pb", ["jb|sleep 10   # gpus=1 vram=10 est_min=10"])
        (Path(q_bad["state"]) / self.m.ATTEMPTS).write_text("{bad json", encoding="utf-8")
        att_b, why_b, raced_b = self.m.claim_try(q_bad, "jb", "h2", now)
        self.assertIsNone(att_b)
        self.assertFalse(raced_b)
        self.assertIn("写坏了", why_b)

    def test_pool_single_hold_worst_case_perf_regression(self):
        # 16 台主机 × 每台 8 个在跑任务 × 8 条共享独占/大任务（最坏规模性能回归，#798）
        now = self.hosts.now()
        M, J, K = 16, 8, 8
        pool_hosts = [f"h{i:02d}" for i in range(M)]
        w, pol = self._setup_pool_worker("h00", pool_hosts, ngpus=4, total_mb=81920.0, free_mb=10000.0, mem_gb=256.0, cpu=32.0)
        for j in range(J):
            self._put_running(w, f"bg_{j}", "p_bg", [f"GPU-h00-{j % 4}"], t0=now - 600, est_min=30.0 + j * 10, vram=16.0, ram=8.0, cpus=2, pid=20000 + j)
        for i in range(1, M):
            hid = f"h{i:02d}"
            jobs = [[now - 600, now + 600 + i * 60 + j * 120, f"bg_{i}_{j}", [j % 4], [16384.0], 8.0, 2.0, 1, None, None, 0, 0, []] for j in range(J)]
            room = self._make_peer_room(now, ngpus=4, total_mb=81920.0, jobs=jobs, mem_gb=256.0, cpu=32.0)
            self.hosts.status(
                hid, age=2.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": g, "uuid": f"GPU-{hid}-{g}", "total": 81920.0, "free": 10000.0, "name": "A100"} for g in range(4)]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )
        w.peer_t = 0
        w.peers(now, every=0)
        reqs = []
        for k in range(K):
            q = {"key": f"sq{k}", "root": str(self.d / f"sp{k}"), "jobs": "q.txt", "project": f"p{k}",
                 "gpus": None, "shared": "p1", "pool": "p1", "par": 1, "state": str(self.d), "logs": str(self.d), "stop": "boundary"}
            excl = "host" if k < 4 else ("gpu" if k < 6 else None)
            ngpu = 1 if k < 6 else 4
            vram = 20.0 if k < 6 else 60.0
            r = self.m.new_req("queue", q["key"], q["project"], f"job_{k}", ngpu=ngpu, vram=vram, excl=excl, est_min=30.0, q=q, root=q["root"], queue=q["jobs"])
            r["est"] = {"vram": vram, "ram": 16.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"}
            r["held"], r["dep"], r["dur"], r["cut"], r["stall"], r["since"] = None, None, 30.0, 36.0, None, now - 2400
            r["charge"] = self.m.charge_hours(self.m.card_share(ngpu, vram, excl, 80.0, 4), 30.0)
            reqs.append(r)

        calls = [0]
        real_place = self.m.sched.place

        def counted_place(*a, **kw):
            calls[0] += 1
            return real_place(*a, **kw)

        t0 = time.perf_counter()
        with mock.patch.object(self.m.sched, "place", side_effect=counted_place):
            w.assign_pool_holds(reqs, {"tags": {}}, now, pol)
        took = time.perf_counter() - t0
        # 借助 spec_key 轮内缓存（8 条归并为 3 类规格）与整机剪枝，place 调用次数远低于朴素 1152 次
        self.assertLessEqual(calls[0], 350, calls[0])
        self.assertLess(took, 0.5, took)

    def test_full_tick_writes_pool_holds_and_load_prev_restores(self):
        # 端到端 tick() → status.json（pool_holds / shared_room.nrun）→ load_prev() 恢复现任黏性，且非预约机不闪停保活
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, _ = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, _ = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_ex", "pa", ["ex_h|sleep 30   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0)   # 剩 10 分钟
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=60.0)   # 剩 50 分钟
        # 打桩 sample / keepalive / query_gpus / gpu_now / alive_job 保持离线确定性
        for w, hid, rem_s in ((w1, "h1", 600), (w2, "h2", 3000)):
            w.sample = lambda qs: None
            w.alive_job = lambda j: True
            w.gpu_now = lambda: []
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info=w.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )
        ka_calls = []
        w2.running.clear()   # h2 上仅跑 1 个纯 CPU 任务剩 50 分钟（无 GPU 任务），验证不会为 h1 预约的整机独占任务闪停保活
        self._put_running(w2, "cpu2", "pb", [], t0=now - 600, est_min=60.0, vram=0.0, cpus=4)
        w2.keepalive = lambda need: ka_calls.append(bool(need))
        w1.keepalive = lambda need: None

        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 70000.0)]):
            w1.peer_t = 0
            w1.tick(w1.registry(), False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertEqual(len(st1.get("pool_holds") or ()), 1)
        self.assertEqual(st1["pool_holds"][0][1], "ex_h")
        self.assertEqual((st1.get("shared_room") or {}).get("nrun"), 1)

        # 重启接管：load_prev 恢复 pool_holds
        w1_new = self.hosts.worker("h1")
        self.assertEqual(w1_new.pool_holds, st1["pool_holds"])

        # h2 上 tick：由 h1 承接预约，h2 不写 excl_hold / pool_holds，且 keepalive(need_gpu=False) 不闪停保活
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
            w2.peer_t = 0
            w2.tick(w2.registry(), False)
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        self.assertFalse(st2.get("pool_holds"))
        self.assertFalse((st2.get("room") or {}).get("holds"))
        self.assertEqual(ka_calls, [False])

    def test_missing_local_needs_and_row_blockers_excluded_from_hold_candidates(self):
        # Codex P2 回归：空闲主机 h1 缺失某行 needs= 且无法补齐的本地文件（真实 tick 状态 shared_lists[].take=true 但 waiting[].miss=true），
        # 在跑任务的主机 h2 具备该文件时，必须将 h1 排除出该行预约候选，由 h2 自己预约排空而不把 no_hold 挂给 h1；同清单另一行无缺失时仍可选 h1
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, _ = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, _ = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        need_path = str(self.d / "only_on_h2.bin")
        q = self._add_shared_queue("q_needs", "pa", [
            "# labmon: par=2",
            f"need_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}",
            "plain_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20",
        ])
        self._add_shared_queue("q_bg", "pb", ["long_other|sleep 10   # gpus=1 vram=10 est_min=40"])

        # h1 空闲但缺 need_path；h2 正在跑 20 分钟任务，且具备 need_path
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=30.0)
        for w in (w1, w2):
            w.sample = lambda qs: None
            w.alive_job = lambda j: True
            w.gpu_now = lambda: []
            w.keepalive = lambda need: None

        # 先让 h1 跑真实 tick（need_path 不存在），核验真实状态：shared_lists[].take=True 且 waiting[].miss=True
        # 只让 need_ex 留在清单（用独立单行清单测完整 tick 排空行为）
        q1 = self._add_shared_queue("q_need1", "pa", [f"need_only|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}"])
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 81920.0)]):
            w1.peer_t = 0
            w1.tick([q1], False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        sl1 = next(s for s in st1.get("shared_lists") or () if s["root"] == q1["root"])
        self.assertTrue(sl1["take"])
        w_need1 = next(w for w in st1.get("waiting") or () if w.get("name") == "need_only")
        self.assertTrue(w_need1["miss"])
        list_pk1 = self.m.path_key(self.m.list_path(q1["root"], q1["jobs"]))
        self.assertFalse(self.m.host_can_hold(st1, "p1", "pa", list_pk1, "need_only"))
        # 同清单另一行未报 miss 时，host_can_hold 不误伤它
        self.assertTrue(self.m.host_can_hold(st1, "p1", "pa", list_pk1, "other_row"))

        # 切到 h2 视角：模拟 h2 本地有 need_path，跑真实 tick 读 h1 的真实 status.json
        Path(need_path).write_bytes(b"ok")
        launched_h2 = []
        orig_launch = w2.launch
        w2.launch = lambda r, cs: launched_h2.append(r["name"]) and None
        try:
            with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
                w2.peer_t = 0
                w2.tick([q1, self._add_shared_queue("q_long2", "pb", ["long_other2|sleep 10   # gpus=1 vram=10 est_min=40"])], False)
        finally:
            w2.launch = orig_launch
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        # h2 必须排除缺文件的 h1，自己为 need_only 建立整机排空预约（excl_hold + pool_holds），并拦截长任务抢卡
        self.assertIn([list_pk1, "need_only"], st2.get("pool_holds") or [])
        self.assertTrue(any(v.get("cards") == ["*"] for v in ((st2.get("room") or {}).get("holds") or {}).values()))
        self.assertNotIn("long_other2", launched_h2)

        # 同类行级阻塞核验（held / dep / 清单级 name=None 阻塞均排除；普通资源等待不排除）
        pk_q = self.m.path_key(self.m.list_path(q["root"], q["jobs"]))
        base_st = dict(st1, shared_lists=[{"root": q["root"], "jobs": q["jobs"], "project": "pa", "pool": "p1", "take": True, "empty": False}], waiting=[])
        self.assertTrue(self.m.host_can_hold(base_st, "p1", "pa", pk_q, "plain_ex"))
        for bad_w in (
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "miss": True},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "held": "deadline"},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "dep": "wait"},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "elsewhere": ["h9", "plain_ex"]},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": None, "why": "已暂停"},
        ):
            self.assertFalse(self.m.host_can_hold(dict(base_st, waiting=[bad_w]), "p1", "pa", pk_q, "plain_ex"), bad_w)
        ok_w = {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "miss": False, "held": None, "dep": None}
        self.assertTrue(self.m.host_can_hold(dict(base_st, waiting=[ok_w]), "p1", "pa", pk_q, "plain_ex"))

    def test_host_ready_wait_unknown_preserves_known_cutoff_for_host_and_gpu(self):
        # Codex P2 回归：未知时长分支必须保留已知在跑任务的最早腾空时间与截止约束（cut），
        # 防止加入未知任务反而让已赶不上截止的主机从 None 变成 (1, 1) 抢走预约权（覆盖 exclusive=host 与多卡通用分支）
        now = self.hosts.now()

        def make_snap(jobs, *, ngpus=2, cut=None):
            room = self._make_peer_room(now, ngpus=ngpus, jobs=jobs, cut=cut)
            st = fake_status(
                t=now, shared_room=room,
                info={"os": "linux", "gpus": [{"i": i, "uuid": f"GPU-x-{i}", "total": 81920.0, "free": 81920.0, "name": "A100"} for i in range(ngpus)]},
                room={"other_cpu": None}, gpu_procs=[], external=[],
            )
            return self.m.room_run_snap(st, now)

        def make_req(*, ngpu=1, vram=10.0, excl=None, dur=10.0, cut_m=10.0):
            return {
                "key": "req1", "project": "pa", "name": "req1", "ngpu": ngpu, "vram": vram, "ram": 4.0, "cpus": 2,
                "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值",
                "excl": excl, "tag": None, "hold": False, "dur": dur, "cut": cut_m, "allowed": None, "cards": float(ngpu),
            }

        # 1. exclusive=host：请求跑 10m、主机 30m 后截止；在跑 1 个 60m 已知任务 → None；再加 1 个未知任务仍必须是 None
        x_host = make_req(ngpu=1, excl="host", dur=10.0, cut_m=10.0)
        j_60m = [now - 600, now + 3600, "known_60m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_15m = [now - 600, now + 900, "known_15m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk = [now - 600, None, "unk_job", [1], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk2 = [now - 600, None, "unk_job2", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        cut_30m = (now + 1800, False)

        self.assertIsNone(self.m.host_ready_wait(make_snap([j_60m], cut=cut_30m), x_host, now))
        self.assertIsNone(self.m.host_ready_wait(make_snap([j_60m, j_unk], cut=cut_30m), x_host, now))
        # 已知任务 15m + 请求 10m <= 30m 截止 → 可进未知档 (1, 1)
        self.assertEqual(self.m.host_ready_wait(make_snap([j_15m, j_unk], cut=cut_30m), x_host, now), (1, 1))
        # 配合 pool_hold_pick：h1（30m 截止 + 60m 已知 + 1 未知）淘汰，选出无截止但有 2 个未知任务的 h2
        w_h1 = self.m.host_ready_wait(make_snap([j_60m, j_unk], cut=cut_30m), x_host, now)
        w_h2 = self.m.host_ready_wait(make_snap([j_unk, j_unk2], cut=None), x_host, now)
        cands = {h: w for h, w in (("h1", w_h1), ("h2", w_h2)) if w is not None}
        self.assertEqual(self.m.pool_hold_pick(cands), "h2")

        # 2. 同模式通用多卡分支（exclusive=gpu 与非独占 2 卡大任务）：
        #    2 卡机 30m 截止，卡 0 跑 60m 已知，卡 1 跑未知：
        #    - 要 2 张卡（必须等卡 0 的 60m 任务，已过截止）→ None
        #    - 要 1 张卡（只要卡 1 的未知任务先结束即可放卡 1，赶得上截止）→ (1, 1)
        S_mix = make_snap([j_60m, j_unk], ngpus=2, cut=cut_30m)
        self.assertIsNone(self.m.host_ready_wait(S_mix, make_req(ngpu=2, excl="gpu", dur=10.0, cut_m=10.0), now))
        self.assertIsNone(self.m.host_ready_wait(S_mix, make_req(ngpu=2, vram=75.0, excl=None, dur=10.0, cut_m=10.0), now))
        self.assertEqual(self.m.host_ready_wait(S_mix, make_req(ngpu=1, excl="gpu", dur=10.0, cut_m=10.0), now), (1, 1))
        self.assertEqual(self.m.host_ready_wait(S_mix, make_req(ngpu=1, vram=75.0, excl=None, dur=10.0, cut_m=10.0), now), (1, 1))

        # 3. 已知任务超过 24h 推演视界 + 未知任务 → None
        j_25h = [now - 600, now + self.m.FORECAST_S + 3600, "known_25h", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        self.assertIsNone(self.m.host_ready_wait(make_snap([j_25h, j_unk], cut=None), x_host, now))

    def test_starve_scenario_a_already_running_user_never_beats_high_weight(self):
        # #876 场景 A（多机共有算力池，旧代码必失败）：
        # 低权重高欠账用户 u_low（pw=1.0, cuse=20.0）已有在跑非占位 GPU 任务，另有一条等满 5 小时的共享任务；
        # 高权重零占用用户 u_high（pw=4.0, cuse=0.0）新排队 → 无论 holder 还是非 holder 机，高权重用户优先放行，低权重不标 starve
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_low": "u_low", "p_low2": "u_low", "p_hi": "u_high"}
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1, own=own)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1, own=own)
        for w, pol in ((w1, pol1), (w2, pol2)):
            pol["pw"] = {"u_high": 4.0, "u_low": 1.0}
            (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")

        self._add_shared_queue("q_low", "p_low", ["low_wait|sleep 10   # gpus=1 vram=50 est_min=30"])
        self._add_shared_queue("q_hi", "p_hi", ["hi_new|sleep 10   # gpus=1 vram=50 est_min=30"])
        # u_low 名下另一项目 p_low2 已在 h1 上占着 1 张卡在跑（模拟非零在跑，跨项目按人合并）
        self._put_running(w1, "low_bg", "p_low2", ["GPU-h1-0"], t0=now - 600, est_min=30.0, vram=10.0)
        # h1 写 status 给 h2 读到 u_low 在跑
        room1 = self._make_peer_room(
            now, ngpus=1,
            jobs=[[now - 600, now + 1200, "low_bg", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
        )
        room2 = self._make_peer_room(now, ngpus=1, jobs=[])
        self.hosts.status(
            "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room1,
            info=w1.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            share={"run": [["p_low2", 0.125, now - 600, now + 1200, []]]},
            running=[{"project": "p_low2", "name": "low_bg", "gpus": ["GPU-h1-0"], "hold": False}],
        )
        self.hosts.status(
            "h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room2,
            info=w2.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            share={"run": []}, running=[],
        )

        # 1. 在非 holder 机（人为标 no_hold="h1"）与 holder 机（no_hold=None）各验证：都只放得下 1 条 50G 任务 → 高权重 hi_new 必须先放，low_wait 不标 starve
        for label, w, pol, mark_no_hold in (("holder_h1", w1, pol1, False), ("non_holder_h2", w2, pol2, True)):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
                if r["name"] == "low_wait":
                    r["since"] = now - 5 * 3600
                    if mark_no_hold:
                        r["no_hold"] = "h1"
                else:
                    r["since"] = now - 60
            launched = []
            # 模拟本机有效可用显存为 55 GiB（只放得下 1 条 50G 任务；h1 上 low_bg 有 10G 记账显存未入实测，故原始 free 传 65 GiB）
            raw_free = 66560.0 if w is w1 else 56320.0
            gpus = [(0, f"GPU-{w.host}-0", raw_free)]
            S_box = [w.snapshot(limits, gpus, [])]

            def _pl(r):
                S = S_box[0]
                res = w.place(r, S, launch=lambda rr, cs: (
                    launched.append(rr["name"]),
                    S["jobs"].append(self.m.acct_job(w.as_job(rr), cs, now, None, S["cpu_cap"], 1)),
                ) and None)
                return res

            out = self.m.admit(
                reqs, set(), pol, {"p_low": 20.0, "p_hi": 0.0}, now, _pl, lambda r: None,
                cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True, active_runs=w.active_gpu_runs(now, pol),
            )
            self.assertEqual(launched, ["hi_new"], label)
            low_pos = next(pos for r, _, pos in out if r["name"] == "low_wait")
            self.assertNotIn("starve", low_pos, label)

        # 2. 反向边界：若 u_low 在跑的只是纯 CPU 任务与占位任务（无非占位 GPU 任务），不剥夺 GPU 防饿死资格
        w2.running.clear()
        self._put_running(w2, "low_cpu", "p_low2", [], t0=now - 600, est_min=30.0, vram=0.0, cpus=2)
        self._put_running(w2, "hold_low", "p_low2", [], t0=now - 600, est_min=30.0, vram=0.0, cpus=0)
        self.hosts.status(
            "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room2,
            info=w1.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            share={"run": []}, running=[],
        )
        w2.peer_t = 0
        w2.peers(now, every=0)
        self.assertEqual(self.m.starve_active_owners(pol2, w2.active_gpu_runs(now, pol2), now=now), set())

    def test_starve_scenario_b_par4_single_quota_across_pool_and_race_skip(self):
        # #876 场景 B（多机共有池，旧代码必失败）：
        # 低权重高欠账用户 u_low 初始 0 卡在跑，有 par=4 共享清单 4 行同时等满 5 小时；高权重零占用用户 u_high 有 par=4 共享清单排队；
        # 1) h1（2 卡）先跑：至多保底放行 u_low 的 1 条，第 2 张卡立即退回 fair_key 放行 u_high；
        # 2) h2（2 卡）在 peer_st 尚未刷新（15s 同步窗内）紧接着跑：通过共享清单 current 实时认出 u_low 已在 h1 认领跑着 1 条，
        #    u_low 其余 3 行全部失去 starve，h2 两张卡全分给 u_high（全池 4 卡：u_low 仅 1 条保底，u_high 拿 3 条）；
        # 3) 毫秒级并发撞车（SKIP）：即使 h2 没读到 current 而在抢锁时撞车返回 SKIP，同轮也立即将 u_low 加入活跃主体，绝不连放第 2 条！
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_low": "u_low", "p_hi": "u_high"}
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=2, own=own)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=2, own=own)
        for w, pol in ((w1, pol1), (w2, pol2)):
            pol["pw"] = {"u_high": 4.0, "u_low": 1.0}
            (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")

        q_low = self._add_shared_queue("q_low", "p_low", ["# labmon: par=4"] + [f"low_{i}|sleep 30   # gpus=1 vram=50 est_min=30" for i in range(1, 5)])
        self._add_shared_queue("q_hi", "p_hi", ["# labmon: par=4"] + [f"hi_{i}|sleep 30   # gpus=1 vram=50 est_min=30" for i in range(1, 5)])

        for hid, w in (("h1", w1), ("h2", w2)):
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
                shared_room=self._make_peer_room(now, ngpus=2), info=w.info, room={"other_cpu": None},
                gpu_procs=[], external=[], overrides=[], share={"run": []}, running=[],
            )

        def run_claim_admit(w, pol, *, refresh_peers=True):
            if refresh_peers:
                w.peer_t = 0
                w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
                r["since"] = now - 5 * 3600 if r["project"] == "p_low" else now - 60
            launched = []
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]

            def _launch_fake(r, cs):
                q = r["q"]
                att, why, raced = self.m.claim_try(q, r["name"], w.host, now)
                if att is None:
                    return self.m.SKIP if raced else (why or "认领失败", False)
                self.m.confirm_claim(q, r["name"], w.host, att, 30000 + len(launched))
                self._put_running(w, r["name"], r["project"], [c["uuid"] for c in cs], t0=now, est_min=30.0, vram=50.0, pid=30000 + len(launched))
                launched.append(r["name"])
                return None

            out = self.m.admit(
                reqs, set(), pol, {"p_low": 20.0, "p_hi": 0.0}, now,
                lambda r: w.place(r, w.snapshot(limits, gpus, []), launch=_launch_fake),
                lambda r: None, cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True,
                active_runs=w.active_gpu_runs(now, pol),
            )
            return launched, out

        # 1. h1 放行：仅放 1 条 low_1 保底 + 1 条 hi_1
        l1, out1 = run_claim_admit(w1, pol1, refresh_peers=True)
        self.assertEqual(l1, ["low_1", "hi_1"])
        for r, _, pos in out1:
            if r["project"] == "p_low":
                self.assertNotIn("starve", pos)

        # 2. h2 不刷新 peer_st（模拟 15s 同步窗内，h2 仍看到 h1 share.run 为空），仅靠共享清单 current 实时认出 low_1 已在跑
        w2.peer_t = now   # 跳过 peers 重读，保留旧的空 peer_by/peer_st
        l2, out2 = run_claim_admit(w2, pol2, refresh_peers=False)
        self.assertEqual(l2, ["hi_2", "hi_3"])
        for r, _, pos in out2:
            if r["project"] == "p_low":
                self.assertNotIn("starve", pos)

        # 3. 毫秒级同刻并发撞车区分 SKIP_ACTIVE vs SKIP（#876 复审 P2-1）：
        #    - SKIP_ACTIVE（锁内确认别机领走且活跃运行非占位 GPU 任务）必须立即将 u_low 记入活跃主体，让高权重 hi_1 优先放行；
        #    - SKIP（如行已删除/已标完/纯 CPU 跳过，无活跃 GPU 认领）绝不误扣防饿死名额，u_low 的 low_2 照常优先于 hi_1。
        r_low1 = {"key": "k1", "kind": "queue", "project": "p_low", "name": "low_1", "since": now - 5 * 3600, "dur": 30.0, "charge": 0.5, "ngpu": 1, "excl": None}
        r_low2 = {"key": "k2", "kind": "queue", "project": "p_low", "name": "low_2", "since": now - 5 * 3600, "dur": 30.0, "charge": 0.5, "ngpu": 1, "excl": None}
        r_hi = {"key": "kh", "kind": "queue", "project": "p_hi", "name": "hi_1", "since": now - 60, "dur": 30.0, "charge": 0.5, "ngpu": 1, "excl": None}
        picked_active = []
        self.m.admit(
            [r_low1, r_low2, r_hi], set(), pol2, {"p_low": 20.0, "p_hi": 0.0}, now,
            lambda r: self.m.SKIP_ACTIVE if r["name"] == "low_1" else (picked_active.append(r["name"]) and None),
            cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True, active_runs=[],
        )
        self.assertEqual(picked_active, ["hi_1", "low_2"])

        picked_skip = []
        self.m.admit(
            [r_low1, r_low2, r_hi], set(), pol2, {"p_low": 20.0, "p_hi": 0.0}, now,
            lambda r: self.m.SKIP if r["name"] == "low_1" else (picked_skip.append(r["name"]) and None),
            cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True, active_runs=[],
        )
        self.assertEqual(picked_skip, ["low_2", "hi_1"])
        self.assertTrue(os.path.exists(os.path.join(q_low["state"], "current")))

    def test_skip_deleted_and_done_rows_never_consume_starve_quota(self):
        # #876 熔断清盘 P2-1 端到端回归（真实 queue.claim_try + Worker.start，旧代码必失败）：
        # 全池 0 卡在跑，低权重高欠账用户 u_low 有两条等满 5h 的共享清单 q_a、q_b，高权重零占用 u_high 新排队 q_hi：
        # 1) q_a 的行在收集请求后被从清单删除 → 真实 start() 返回 SKIP（非 SKIP_ACTIVE），不误扣 u_low 防饿死名额，q_b 压过 q_hi 优先放行；
        # 2) q_a 的行在收集请求后刚标 .done → 真实 start() 返回 SKIP，同样不误扣名额，q_b 压过 q_hi 优先放行；
        # 3) q_a 的纯 CPU 行刚被同池 h1 领走 → 真实 start() 返回 SKIP（无活跃 GPU 认领），不误扣 GPU 防饿死名额，q_b 照常压过 q_hi；
        # 4) q_a 的非占位 GPU 行刚被同池 h1 领走仍在 current 中 → 真实 start() 返回 SKIP_ACTIVE 并写入 shared_claims_active，
        #    立即扣掉 u_low 防饿死名额，高权重 q_hi 优先放行！
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_low1": "u_low", "p_low2": "u_low", "p_hi": "u_high"}
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1, own=own)
        pol2["pw"] = {"u_high": 4.0, "u_low": 1.0}
        (Path(w2.p.dir) / "sched.json").write_text(json.dumps(pol2), encoding="utf-8")
        w2._tick_pol = pol2

        def run_case(tag, q_a_lines, mutate_after_collect, expect_first):
            q_a = self._add_shared_queue(f"qa_{tag}", "p_low1", q_a_lines)
            q_b = self._add_shared_queue(f"qb_{tag}", "p_low2", [f"keep_{tag}|sleep 10   # gpus=1 vram=50 est_min=30"])
            q_h = self._add_shared_queue(f"qh_{tag}", "p_hi", [f"hi_{tag}|sleep 10   # gpus=1 vram=50 est_min=30"])
            qs = [q_a, q_b, q_h]
            w2.running.clear()
            w2.shared_claims_active = []
            w2.queue_durs(qs)
            _, reqs = w2.requests(qs, False, pol=pol2)
            limits = {"tags": {}}
            for r in reqs:
                w2.prep(r, now, limits)
                if r["project"] == "p_low1":
                    r["since"] = now - 5 * 3600 - 120   # 让 q_a 先于 q_b 被 admit 评估
                elif r["project"] == "p_low2":
                    r["since"] = now - 5 * 3600
                else:
                    r["since"] = now - 60
            # 在收集请求后、进入 admit 前注入共享目录并发变更
            mutate_after_collect(q_a)

            launched = []
            gpus = [(0, "GPU-h2-0", 81920.0)]
            S_box = [w2.snapshot(limits, gpus, [])]

            def _place_real_start(r):
                S = S_box[0]
                if r["q"] is q_a:
                    # 走真实 Worker.start() → 真实 queue.claim_try() 分支，不真起子进程（raced 必在 popen 前返回）
                    res = w2.start(r["q"], r, [])
                    return res
                return w2.place(r, S, launch=lambda rr, cs: (
                    launched.append(rr["name"]),
                    S["jobs"].append(self.m.acct_job(w2.as_job(rr), cs, now, None, S["cpu_cap"], 1)),
                ) and None)

            self.m.admit(
                reqs, set(), pol2, {"p_low1": 20.0, "p_low2": 20.0, "p_hi": 0.0}, now,
                _place_real_start, lambda r: None,
                cuse={"p_low1": 20.0, "p_low2": 20.0, "p_hi": 0.0}, contended=True, active_runs=[],
            )
            self.assertEqual(launched, [expect_first], tag)

        # 1) 行已从清单删除 → SKIP 不消耗防饿死名额，keep_del 优先于 hi_del
        run_case(
            "del", ["gone_del|sleep 10   # gpus=1 vram=50 est_min=30"],
            lambda q_a: Path(q_a["jobs_path"]).write_text("# empty\n", encoding="utf-8"),
            "keep_del",
        )
        # 2) 行刚标完 .done → SKIP 不消耗防饿死名额，keep_done 优先于 hi_done
        run_case(
            "done", ["done_row|sleep 10   # gpus=1 vram=50 est_min=30"],
            lambda q_a: (Path(q_a["state"]) / "done_row.done").write_text("", encoding="utf-8"),
            "keep_done",
        )
        # 3) 同池 h1 刚领走的是纯 CPU 行 → SKIP 不消耗 GPU 防饿死名额，keep_cpu 优先于 hi_cpu
        run_case(
            "cpu", ["cpu_row|sleep 10   # gpus=0 cpus=2 est_min=30"],
            lambda q_a: self.m.claim_try(q_a, "cpu_row", "h1", now),
            "keep_cpu",
        )
        # 4) 同池 h1 刚领走的是非占位 GPU 行 → SKIP_ACTIVE 消耗防饿死名额并写入 shared_claims_active，hi_gpu 优先！
        run_case(
            "gpu", ["gpu_row|sleep 10   # gpus=1 vram=50 est_min=30"],
            lambda q_a: self.m.claim_try(q_a, "gpu_row", "h1", now),
            "hi_gpu",
        )
        self.assertTrue(any(x[0] == "p_low1" and x[1] == "h1" and x[3] == "gpu_row" for x in w2.shared_claims_active))

        # 5) 预审 P2 回归（与 peer_starve_runs 同源过期口径）：par=2 共享清单含失联超 STATUS_STALE_S（1h 前）且未标 gone 的 h_dead 冻结 GPU 认领
        #    + 在线 h3 刚领走的纯 CPU 行导致满 par 撞车（同时覆盖分支 4 满 par 与分支 2 被占行）：
        #    真实 peers() + start() 经 shared_claim_fresh 过滤过期认领，返回 SKIP（非 SKIP_ACTIVE），
        #    不写入 shared_claims_active、不误扣 u_low 防饿死名额，keep_stale 优先于 hi_stale，与 peer_starve_runs 100% 一致！
        pol2["pool_hosts"] = ["h1", "h2", "h3", "h_dead"]
        w2._tick_pol = pol2
        self.hosts.status("h1", age=1.0, share={"run": []}, running=[])
        self.hosts.status("h3", age=1.0, share={"run": []}, running=[])
        self.hosts.status("h_dead", age=3600.0, share={"run": []}, running=[])   # 失联超 STATUS_STALE_S 且未标 gone
        w2.peer_t = 0
        w2.peers(now, every=0)
        self.assertIn("h3", w2.peer_st)
        self.assertNotIn("h_dead", w2.peer_st)

        def _inject_stale_par2(q_a):
            self.m.claim_try(q_a, "frozen_gpu", "h_dead", now - 3600)
            self.m.claim_try(q_a, "live_cpu", "h3", now)

        run_case(
            "stale",
            ["# labmon: par=2",
             "wait_gpu|sleep 10   # gpus=1 vram=50 est_min=30",
             "frozen_gpu|sleep 10   # gpus=1 vram=50 est_min=30",
             "live_cpu|sleep 10   # gpus=0 cpus=2 est_min=30"],
            _inject_stale_par2,
            "keep_stale",
        )
        self.assertEqual(w2.shared_claims_active, [])
        self.assertEqual(w2.peer_gpu_runs(now, pol2), [])

    def test_starve_scenario_c_non_holder_preempts_when_fits_and_releases_holder(self):
        # #876 场景 C（多机共有池，旧代码必失败）：
        # 真正 0 卡运行且等满 4h 的共享任务，在非 holder 机（带 no_hold="h1"）刚好有空位时压过未满 4h 的高权重任务立刻抢跑，
        # 随即释放 holder 机 h1 的预约排空；若为独占任务且非 holder 机放不下，不留卡不建屏障且文案准确写明不陪等。
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_low": "u_low", "p_hi": "u_high"}
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1, own=own)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1, own=own)
        for w, pol in ((w1, pol1), (w2, pol2)):
            pol["pw"] = {"u_high": 4.0, "u_low": 1.0}
            (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")
            w.sample = lambda qs: None
            w.alive_job = lambda j: True
            w.gpu_now = lambda: []
            w.keepalive = lambda need: None

        q_starve = self._add_shared_queue("q_starve", "p_low", ["big_starve|sleep 30   # gpus=1 vram=50 est_min=30"])
        self._add_shared_queue("q_hi", "p_hi", ["hi_new|sleep 30   # gpus=1 vram=50 est_min=30"])
        # h1 上跑着 pb 的 40G 任务剩 10 分钟（放不下 50G，故 h1 为 big_starve 建立屏障并写入 pool_holds）
        self._put_running(w1, "bg1", "p_other", ["GPU-h1-0"], t0=now - 600, est_min=20.0, vram=40.0)
        room1 = self._make_peer_room(
            now, ngpus=1,
            jobs=[[now - 600, now + 600, "bg1", [0], [40960.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
        )
        room2_busy = self._make_peer_room(
            now, ngpus=1,
            jobs=[[now - 600, now + 3000, "bg2", [0], [40960.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
        )
        self.hosts.status(
            "h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room2_busy,
            info=w2.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[], share={"run": []}, running=[],
        )
        # h1 先跑一轮 tick：为等满 5h 的 big_starve 建屏障并记入 pool_holds（按 registry 真实 key 写 wsince）
        qs1 = w1.registry()
        k_starve = next(q["key"] for q in qs1 if q["root"] == q_starve["root"])
        w1.wsince = {k_starve: ("big_starve", now - 5 * 3600, False)}
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 40960.0)]):
            w1.peer_t = 0
            w1.tick(qs1, False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertTrue(any(p[1] == "big_starve" for p in (st1.get("pool_holds") or ())))

        # h2 刚腾出空卡（80G 全空，直接放得下 50G），但假设因快照滞回仍带着 no_hold="h1"：
        # big_starve（u_low 0 卡在跑且等满 5h）必须压过高权重 hi_new 立刻在非 holder 机 h2 抢跑成功！
        self.hosts.status(
            "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room1,
            info=w1.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            pool_holds=st1.get("pool_holds") or [], share={"run": []}, running=[],
        )
        w2.peer_t = 0
        w2.peers(now, every=0)
        qs2 = w2.registry()
        w2.queue_durs(qs2)
        _, reqs2 = w2.requests(qs2, False, pol=pol2)
        limits = {"tags": {}}
        for r in reqs2:
            w2.prep(r, now, limits)
            if r["name"] == "big_starve":
                r["since"] = now - 5 * 3600
                r["no_hold"] = "h1"
                r["hold_eta"] = "（预计约 10 分钟后腾空）"
            else:
                r["since"] = now - 60
        launched2 = []

        def _launch_h2(r, cs):
            att, why, raced = self.m.claim_try(r["q"], r["name"], w2.host, now)
            if att is None:
                return self.m.SKIP if raced else (why, False)
            self.m.confirm_claim(r["q"], r["name"], w2.host, att, 40001)
            self._put_running(w2, r["name"], r["project"], [c["uuid"] for c in cs], t0=now, est_min=30.0, vram=50.0, pid=40001)
            launched2.append(r["name"])
            return None

        gpus2 = [(0, "GPU-h2-0", 81920.0)]
        self.m.admit(
            reqs2, set(), pol2, {"p_low": 20.0, "p_hi": 0.0}, now,
            lambda r: w2.place(r, w2.snapshot(limits, gpus2, []), launch=_launch_h2),
            lambda r: None, cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True,
            active_runs=w2.active_gpu_runs(now, pol2),
        )
        self.assertEqual(launched2, ["big_starve"])

        # h1 下一轮 tick：big_starve 已被 h2 认领走，h1 自动释放 pool_holds 预约！
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 40960.0)]):
            w1.peer_t = 0
            w1.tick(w1.registry(), False)
        st1_after = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertFalse(any(p[1] == "big_starve" for p in (st1_after.get("pool_holds") or ())))

        # 补充核验：exclusive=host 真饿死带 no_hold="h1" 在非 holder 机放不下时，不留 excl_hold、不建屏障，文案准确写明不陪等
        q_ex = self._add_shared_queue("q_ex_s", "p_low", ["ex_starve|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"])
        w2.running.clear()
        self._put_running(w2, "bg_ex", "p_other", ["GPU-h2-0"], t0=now - 600, est_min=40.0, vram=10.0)
        qs_ex = [q_ex]
        w2.queue_durs(qs_ex)
        _, reqs_ex = w2.requests(qs_ex, False, pol=pol2)
        for r in reqs_ex:
            w2.prep(r, now, limits)
            r["since"] = now - 5 * 3600
            r["no_hold"] = "h1"
            r["hold_eta"] = "（预计约 10 分钟后腾空）"
        out_ex = self.m.admit(
            reqs_ex, set(), pol2, {}, now,
            lambda r: w2.place(r, w2.snapshot(limits, [(0, "GPU-h2-0", 70000.0)], [])),
            lambda r: None, cuse={}, contended=True, active_runs=[],
        )
        self.assertEqual(w2.excl_hold, {})
        self.assertEqual(len(out_ex), 1)
        self.assertFalse(out_ex[0][2].get("barrier"))
        self.assertEqual(out_ex[0][2].get("starve"), 240)
        self.assertEqual(out_ex[0][2].get("hold_host"), "h1")
        self.assertEqual(out_ex[0][1], "已等满 240 分钟排最前，本机此刻放不下且已由主机 h1 预约排空（预计约 10 分钟后腾空），本机不陪等")

    def test_peer_zero_vram_gpu_run_consistent_across_admit_forecast_backlog_fit(self):
        # #876 复审 P2 多机端到端回归（旧代码必失败）：
        # 同伴机 h1 上 u_low 正跑着 ngpu=1、vram=0（share.run 折算 cards=0.0）且剩 15 分钟的非占位 GPU 任务，
        # h2 上 u_low 有等满 5 小时的排队任务、高权重零占用 u_high 有新排队任务：
        # 1) 真放行 admit 与 Worker.forecast()（simulate）完全同序：t=0 均先排 hi_new、不触发 u_low 防饿死；
        # 2) h2 若被他人 20 分钟背景任务挡住，h1 的零显存 GPU 任务在 t=15m 结束 → t=20m 推演自动释放活跃态，u_low 恢复防饿死先排；
        # 3) Worker.forecast plan_key 在同伴零显存任务预计结束变动或消失时当轮立即重推，超时回退 _overrun 不打穿缓存；
        # 4) 积压推演 backlog_sched 通过同一 peer_gpu_runs 入口在 t=0 与 t=20m 亦 100% 一致。
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_low": "u_low", "p_low_zero": "u_low", "p_hi": "u_high"}
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1, own=own)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1, own=own)
        for w, pol in ((w1, pol1), (w2, pol2)):
            pol["pw"] = {"u_high": 4.0, "u_low": 1.0}
            (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")

        # 记入历史欠账使 u_low 近期高欠账（use/cuse=20）、u_high 零占用
        self.hosts.usage("h1", [usage_row("past_lo", "p_low", now - 7200, now - 3600, cards=20.0, c_spans=[[now - 7200, now - 3600]])])
        w2.reload_hist()

        # h2 本地两条待排队列（方便端到端走 Worker.forecast -> simulate，同时校验 admit）
        def add_local_queue(name, project, line):
            rdir = self.d / name
            (rdir / "jobs").mkdir(parents=True, exist_ok=True)
            (rdir / "jobs" / "q.txt").write_text(line + "\n", encoding="utf-8")
            (rdir / "state").mkdir(exist_ok=True)
            reg_dir = Path(w2.p.queues)
            reg_dir.mkdir(parents=True, exist_ok=True)
            (reg_dir / f"{name}.json").write_text(
                json.dumps({"root": str(rdir), "jobs": "jobs/q.txt", "project": project, "gpus": None}),
                encoding="utf-8",
            )
            return rdir

        r_lo = add_local_queue("loc_lo", "p_low", "low_wait|sleep 10   # gpus=1 vram=50 est_min=30")
        add_local_queue("loc_hi", "p_hi", "hi_new|sleep 10   # gpus=1 vram=50 est_min=30")

        def put_h1_zero_vram(t1_val, est_min=25.0, running_on=True):
            running = ([{"project": "p_low_zero", "name": "z_gpu", "gpus": ["GPU-h1-0"], "vram": 0.0,
                         "t0": now - 600, "est_min": est_min, "hold": False}] if running_on else [])
            plan = ({"t": now, "lanes": [{"project": "p_low_zero", "kind": "queue",
                                          "jobs": [{"name": "z_gpu", "run": True, "t0": round(now - 600),
                                                    "t1": None if t1_val is None else round(t1_val), "gpus": [0]}]}]}
                    if running_on else {"t": now, "lanes": []})
            sh_run = ([["p_low_zero", 0.0, now - 600, round(t1_val) if t1_val is not None else now + 1800, []]]
                      if running_on else [])
            self.hosts.status(
                "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
                shared_room=self._make_peer_room(now, ngpus=1, jobs=[]), info=w1.info, room={"other_cpu": None},
                gpu_procs=[], external=[], overrides=[], share={"run": sh_run}, running=running, plan=plan,
            )

        put_h1_zero_vram(now + 900, est_min=25.0, running_on=True)
        w2.peer_t = 0
        w2.peers(now, every=0)
        qs2 = w2.registry()
        w2.queue_durs(qs2)
        _, reqs2 = w2.requests(qs2, False, pol=pol2)
        limits = {"tags": {}}
        k_lo = next(q["key"] for q in qs2 if q["root"] == str(r_lo))
        w2.wsince = {k_lo: ("low_wait", now - 5 * 3600, False)}
        for r in reqs2:
            w2.prep(r, now, limits)
            if r["name"] == "low_wait":
                r["since"] = now - 5 * 3600
            else:
                r["since"] = now - 60

        # 1) 真放行 admit：u_low 在 h1 有 vram=0 GPU 任务 → 取消防饿死，先放 hi_new
        launched = []
        gpus2 = [(0, "GPU-h2-0", 81920.0)]
        S_box = [w2.snapshot(limits, gpus2, [])]
        out_admit = self.m.admit(
            reqs2, set(), pol2, {"p_low": 20.0, "p_hi": 0.0}, now,
            lambda r: w2.place(r, S_box[0], launch=lambda rr, cs: (
                launched.append(rr["name"]),
                S_box[0]["jobs"].append(self.m.acct_job(w2.as_job(rr), cs, now, None, S_box[0]["cpu_cap"], 1)),
            ) and None),
            lambda r: None, cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True,
            active_runs=w2.active_gpu_runs(now, pol2),
        )
        self.assertEqual(launched, ["hi_new"])
        self.assertNotIn("starve", next(pos for r, _, pos in out_admit if r["name"] == "low_wait"))

        # 2) Worker.forecast()（走 simulate）：与真放行完全同序，t=0 先排 hi_new、t=30m 再排 low_wait
        w2.forecast(qs2, reqs2, limits, now, pol2)
        plan_t0 = {j["name"]: round((j["t0"] - now) / 60) for ln in w2.plan["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual((plan_t0["hi_new"], plan_t0["low_wait"]), (0, 30))

        # 3) plan_key 灵敏度：h1 上 vram=0 任务预计结束从 +15m 变更为 +45m → 不满 FORECAST_EVERY 也当轮立即重推
        t_prev = w2.plan["t"]
        put_h1_zero_vram(now + 2700, est_min=55.0, running_on=True)
        w2.peer_t = 0
        w2.peers(now + 5, every=0)
        w2.forecast(qs2, reqs2, limits, now + 5, pol2)
        self.assertEqual(w2.plan["t"], now + 5)
        self.assertNotEqual(w2.plan["t"], t_prev)

        # 3b) 同伴零显存任务消失 → 当轮立即重推并立刻翻转为 low_wait 在 t=0 抢先！
        put_h1_zero_vram(None, running_on=False)
        w2.peer_t = 0
        w2.peers(now + 10, every=0)
        w2.forecast(qs2, reqs2, limits, now + 10, pol2)
        self.assertEqual(w2.plan["t"], now + 10)
        plan_free = {j["name"]: round((j["t0"] - (now + 10)) / 60) for ln in w2.plan["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual((plan_free["low_wait"], plan_free["hi_new"]), (0, 30))

        # 3c) 同伴零显存任务处于超时回退态（est_min 已过但仍在 running）：t=now+15 仍算活跃（先排 hi_new），且 65s 后不打穿 plan_key 缓存
        put_h1_zero_vram(now - 60, est_min=5.0, running_on=True)
        w2.peer_t = 0
        w2.peers(now + 15, every=0)
        w2.forecast(qs2, reqs2, limits, now + 15, pol2)
        t_over = w2.plan["t"]
        plan_over = {j["name"]: round((j["t0"] - (now + 15)) / 60) for ln in w2.plan["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual((plan_over["hi_new"], plan_over["low_wait"]), (0, 30))
        w2.peer_t = 0
        w2.peers(now + 80, every=0)
        w2.forecast(qs2, reqs2, limits, now + 80, pol2)
        self.assertEqual(w2.plan["t"], t_over)

        # 3d) 预审 Nit-3 回归：同伴有未知时长（plan t1=None）且 cards>0 的 GPU 任务，share.run 会按 now+1800 每分钟滚动，
        #     starve_plan_key 按主体归并（任一 None 则整主体记 None），80s 后不打穿 plan_key 缓存！
        for dt_s in (20, 100):
            self.hosts.status(
                "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
                shared_room=self._make_peer_room(now + dt_s, ngpus=1, jobs=[]), info=w1.info, room={"other_cpu": None},
                gpu_procs=[], external=[], overrides=[],
                share={"run": [["p_low_zero", 0.5, now - 600, now + dt_s + 1800, []]]},
                running=[{"project": "p_low_zero", "name": "unk_gpu", "gpus": ["GPU-h1-0"], "vram": 10.0, "t0": now - 600, "est_min": None, "hold": False}],
                plan={"t": now + dt_s, "lanes": [{"project": "p_low_zero", "kind": "queue",
                                                  "jobs": [{"name": "unk_gpu", "run": True, "t0": round(now - 600), "t1": None, "gpus": [0]}]}]},
            )
            w2.peer_t = 0
            w2.peers(now + dt_s, every=0)
            w2.forecast(qs2, reqs2, limits, now + dt_s, pol2)
            if dt_s == 20:
                t_unk = w2.plan["t"]
            else:
                self.assertEqual(w2.plan["t"], t_unk)

        # 4) 推演时间轴释放：h2 卡上跑着他人 20 分钟任务（挡到 +20m），h1 上 vram=0 任务在 +15m 结束 →
        #    到 +20m 腾卡时 u_low 自动恢复 0 卡真饿死资格，forecast 先排 low_wait (+20m) 再排 hi_new (+50m)
        put_h1_zero_vram(now + 900, est_min=25.0, running_on=True)
        self._put_running(w2, "bg_h2", "p_other", ["GPU-h2-0"], t0=now, est_min=20.0, vram=50.0)
        w2.peer_t = 0
        w2.peers(now, every=0)
        w2.plan_key = None
        w2.forecast(qs2, reqs2, limits, now, pol2)
        plan_rel = {j["name"]: round((j["t0"] - now) / 60) for ln in w2.plan["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual((plan_rel["low_wait"], plan_rel["hi_new"]), (20, 50))

        # 5) 积压推演 backlog_sched 通过同一 peer_gpu_runs 入口在 t=0（取消防饿死）与 t=20m（自动释放）亦 100% 一致
        bl_starve = w2.peer_gpu_runs(now, pol2)
        bl_lists = [
            {"key": "bl_lo", "project": "p_low", "par": 1, "since": now - 5 * 3600, "run": [], "hosts": ["h2"],
             "jobs": [w2.job_spec("low_bl", {"ngpu": 1, "vram": 50.0, "ram": 4.0, "cpus": 2, "excl": None, "tag": None, "deps": [], "deps_any": [], "gang": None, "gn": None, "needs": []},
                                  {"vram": 50.0, "ram": 4.0, "cpus": 2, "src": "hint", "ram_src": "hint", "cpu_src": "hint"}, 30.0, None, 36.0)]},
            {"key": "bl_hi", "project": "p_hi", "par": 1, "since": now - 60, "run": [], "hosts": ["h2"],
             "jobs": [w2.job_spec("hi_bl", {"ngpu": 1, "vram": 50.0, "ram": 4.0, "cpus": 2, "excl": None, "tag": None, "deps": [], "deps_any": [], "gang": None, "gn": None, "needs": []},
                                  {"vram": 50.0, "ram": 4.0, "cpus": 2, "src": "hint", "ram_src": "hint", "cpu_src": "hint"}, 30.0, None, 36.0)]},
        ]
        bl_out0, _ = self.m.backlog_sched(
            now, bl_lists, {"h2": self._make_peer_room(now, ngpus=1, jobs=[])},
            pol=pol2, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0},
            peer_runs=w2.share_parts(now, pol2)[0], starve_runs=bl_starve,
        )
        m_bl0 = {e["name"]: round((e["t0"] - now) / 60) for e in bl_out0}
        self.assertEqual((m_bl0["hi_bl"], m_bl0["low_bl"]), (0, 30))

        bl_out20, _ = self.m.backlog_sched(
            now, bl_lists,
            {"h2": self._make_peer_room(now, ngpus=1, jobs=[[now, now + 1200, "bg_h2", [0], [51200.0], 4.0, 2.0, 1, None, None, 0, 0, []]])},
            pol=pol2, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0},
            peer_runs=w2.share_parts(now, pol2)[0], starve_runs=bl_starve,
        )
        m_bl20 = {e["name"]: round((e["t0"] - now) / 60) for e in bl_out20}
        self.assertEqual((m_bl20["low_bl"], m_bl20["hi_bl"]), (20, 50))

    def test_fit_queue_block_reads_live_shared_claims_consistent_with_tick(self):
        # #876 第 3 轮 P2-1 回归（旧代码必失败）：
        # 共有算力池两机 h1、h2：alice（高欠账）在 h1 上有等满 5h 的 big1 作为上一轮防饿死屏障；
        # 15s 同步窗内 h2 已在真实共享清单 current 中认领同人另一项目的 GPU 任务 a_run，但 h2/status.json 尚未刷出该任务：
        # 1) FitHost.queue_block（无论直接构造 lists=None 还是经 fit_list 传 lists）与真实 Worker.tick() 均读取共享清单实时认领，
        #    立即取消 big1 的防饿死资格，一致放行高权重零占用 bob 的 s1；
        # 2) 纯 CPU 认领、失联超 STATUS_STALE_S 冻结认领、已归还主机（gone）、孤儿认领（is_orphan_claim）及池外主机认领均不误取消防饿死屏障。
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        own = {"p_a1": "u_alice", "p_a2": "u_alice", "p_b": "u_bob"}
        w1, _ = self._setup_pool_worker("h1", pool_hosts, ngpus=1, own=own)
        w2, _ = self._setup_pool_worker("h2", pool_hosts, ngpus=1, own=own)
        sched_cfg = {
            "wait_cap_min": 30, "half_life_h": 24, "weight": {},
            "owner": own, "person_weight": {"u_bob": 4.0, "u_alice": 1.0},
            "pool": "p1", "pool_hosts": pool_hosts,
            "claim": [{"pool": "p1", "projects": None}],
        }
        for w in (w1, w2):
            (Path(w.p.dir) / "sched.json").write_text(json.dumps(sched_cfg), encoding="utf-8")
        pol1 = w1.policy()

        # 真实共享清单（p_a2，属于同一人 u_alice）含 GPU 行 a_run 与纯 CPU 行 a_cpu
        q_sh = self._add_shared_queue("sh_a2", "p_a2", [
            "a_run|sleep 10   # gpus=1 vram=20 est_min=30",
            "a_cpu|sleep 10   # gpus=0 ram=1 cpus=1 est_min=30",
        ])
        # h1 上登记 p_a1 的直投清单（big1 等满 5h，显存大到此刻被背景或仅作屏障状态）
        r_a1 = self.d / "loc_a1"
        (r_a1 / "jobs").mkdir(parents=True, exist_ok=True)
        (r_a1 / "jobs" / "q.txt").write_text("big1|sleep 10   # gpus=1 vram=60 est_min=60\n", encoding="utf-8")
        (r_a1 / "state").mkdir(exist_ok=True)
        Path(w1.p.queues).mkdir(parents=True, exist_ok=True)
        (Path(w1.p.queues) / "loc_a1.json").write_text(
            json.dumps({"root": str(r_a1), "jobs": "jobs/q.txt", "project": "p_a1", "gpus": None}),
            encoding="utf-8",
        )
        # 待 fit 评估的 p_b 新清单（s1，小显存可放得下）
        r_b = self.d / "loc_b"
        (r_b / "jobs").mkdir(parents=True, exist_ok=True)
        (r_b / "jobs" / "q.txt").write_text("s1|sleep 10   # gpus=1 vram=10 est_min=30\n", encoding="utf-8")
        (r_b / "state").mkdir(exist_ok=True)

        # 写入 h1 与 h2 状态：h2 尚未刷出 a_run（同步窗），h1 上一轮有 big1 防饿死屏障（until 远于 s1 时长）
        st1_payload = {
            "t": now, "host": "h1", "info": w1.info, "running": [], "overrides": [], "external": [], "gpu_procs": [],
            "room": {"gpus": {"GPU-h1-0": 81920.0}, "ram": 120.0, "margin": 8.0, "cpu_cap": 16, "cpu": 16.0, "other_cpu": 0.0, "owner": []},
            "share": {"use": {"p_a1": 20.0, "p_b": 0.0}, "cuse": {"p_a1": 20.0, "p_b": 0.0}, "contended": True, "run": [], "wait": ["p_a1"]},
            "waiting": [{
                "kind": "queue", "project": "p_a1", "name": "big1", "root": str(r_a1), "queue": "jobs/q.txt",
                "since": now - 5 * 3600, "gpu_n": 1, "why": "显存不够",
                "pos": {"n": 1, "barrier": True, "starve": 240, "until": round(now + 1800)},
            }],
        }
        self.hosts.status("h1", age=0.0, **{k: v for k, v in st1_payload.items() if k not in ("host", "t")})
        self.hosts.status(
            "h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
            info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[],
        )

        # 写入真实共享清单 current：h2 刚刚在 5 秒前认领 GPU 任务 a_run
        cur_path = Path(q_sh["state"]) / "current"
        cur_path.write_text(self.m.cur_line("a_run", 12345, now - 5, "h2", 1) + "\n", encoding="utf-8")

        q_b = self.m.load_queue({"_slug": self.m.qslug(str(r_b), "jobs/q.txt"), "root": str(r_b), "jobs": "jobs/q.txt", "project": "p_b"})
        # 1a) 直接 FitHost(lists=None) 调用 open / queue_block：应自动扫描共享清单 current，取消 big1 防饿死并放行 s1
        fh_direct = self.m.FitHost("h1", st1_payload, [], {})
        r_s1, e_s1, x_s1 = fh_direct.req(q_b, "s1", "sleep 10   # gpus=1 vram=10 est_min=30", None)
        self.assertIsNone(fh_direct.queue_block(r_s1, x_s1, now))
        say_s1, why_s1 = fh_direct.open(r_s1, e_s1, x_s1, now)
        self.assertIsNotNone(say_s1)
        self.assertIsNone(why_s1)

        # 1b) 经 fit_list（传 known_lists）亦允许 s1 立刻在 h1 开车道
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with mock.patch.object(self.m.time, "time", return_value=now), redirect_stdout(buf):
            rc = self.m.fit_list(w1.p, str(r_b), "jobs/q.txt", "p_b", ["h1"])
        self.assertEqual(rc, 0)
        self.assertIn("合计可再开 1 条车道", buf.getvalue())

        # 1c) 紧接着真实 Worker.requests + admit：同样取消 big1 防饿死，先放 s1 与 fit 100% 一致
        w1.peer_t = 0
        qs1 = w1.registry()
        w1.queue_durs(qs1)
        _, reqs1 = w1.requests(qs1, False, pol=pol1)
        req_big = next(r for r in reqs1 if r["name"] == "big1")
        req_s1 = self.m.queue_req(q_b, self.m.job_of("s1", "sleep 10   # gpus=1 vram=10 est_min=30"))
        for r in (req_big, req_s1):
            w1.prep(r, now, {"tags": {}})
        req_big["since"] = now - 5 * 3600
        req_s1["since"] = now - 30
        launched = []
        out_tick = self.m.admit(
            [req_big, req_s1], set(), pol1, {"p_a1": 20.0, "p_b": 0.0}, now,
            lambda r: (launched.append(r["name"]) and None) if r["name"] == "s1" else ("显存不够", True),
            lambda r: now + 1800, cuse={"p_a1": 20.0, "p_b": 0.0}, contended=True,
            active_runs=w1.active_gpu_runs(now, pol1),
        )
        self.assertEqual(launched, ["s1"])
        self.assertNotIn("starve", next(pos for r, _, pos in out_tick if r["name"] == "big1"))

        # 2) 负向隔离校验：纯 CPU / 失联超期冻结 / 已归还 gone / 孤儿认领 / 池外主机均不得误取消 big1 防饿死屏障
        def check_still_blocked(label):
            fh = self.m.FitHost("h1", st1_payload, [], {})
            r_, _, x_ = fh.req(q_b, "s1", "sleep 10   # gpus=1 vram=10 est_min=30", None)
            blk = fh.queue_block(r_, x_, now)
            self.assertIsNotNone(blk, f"{label} 不应取消 big1 的防饿死屏障")
            self.assertIn("排到最前", blk, f"{label} 应保留防饿死屏障文案")

        # 2a) 纯 CPU 认领
        cur_path.write_text(self.m.cur_line("a_cpu", 12346, now - 5, "h2", 2) + "\n", encoding="utf-8")
        check_still_blocked("纯 CPU 认领")

        # 2b) 失联超 STATUS_STALE_S 冻结认领（h_dead 无 status.json 且 t0 距今 1 小时）
        cur_path.write_text(self.m.cur_line("a_run", 12347, now - 3600, "h_dead", 3) + "\n", encoding="utf-8")
        check_still_blocked("失联超时冻结认领")

        # 2c) 已归还主机（returned.json 含 h2）
        Path(w1.p.returned).write_text(json.dumps({"hosts": ["h2"]}), encoding="utf-8")
        cur_path.write_text(self.m.cur_line("a_run", 12348, now - 5, "h2", 4) + "\n", encoding="utf-8")
        check_still_blocked("已归还主机认领")
        Path(w1.p.returned).write_text(json.dumps({"hosts": []}), encoding="utf-8")

        # 2d) 孤儿认领（h2 状态在认领 120s 后、不再消费 p1 且 running 为空）
        self.hosts.status(
            "h2", age=0.0, caps=list(self.m.CAPS), shared_pools=[], shared_scope={},
            info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[],
        )
        cur_path.write_text(self.m.cur_line("a_run", 12349, now - 120, "h2", 5) + "\n", encoding="utf-8")
        check_still_blocked("孤儿认领")

        # 2e) 池外主机（h_out 不在 pool_hosts=["h1","h2"]）
        self.hosts.status(
            "h_out", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
            info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[],
        )
        cur_path.write_text(self.m.cur_line("a_run", 12350, now - 5, "h_out", 6) + "\n", encoding="utf-8")
        check_still_blocked("池外主机认领")


if __name__ == "__main__":
    unittest.main()
