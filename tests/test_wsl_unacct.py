"""Issue #114 阶段 3（PR 3：Windows WSL2 适配——通用 unacct_vram 外部占卡与 9p 路径预警）专项测试：
1. unacct_vram 差额识别：底噪（<512 MiB）过滤、1.5 GiB（1536 MiB）显存触发、无可见进程+利用率 >=15% 触发、
   WDDM 单进程显存 [N/A]（mb <= 0）保护、有我方/保活可见进程时不误靠利用率触发、滞回（1024 MiB / 5%）解除与释放自动恢复；
2. 准入与全链路对齐：默认整卡暂停放新任务（ext_gpu、不成屏障不挡纯 CPU 任务、不报异常/不产生告警、不杀已跑非独占任务）、
   多卡隔离、allow_shared_gpu 经 sched.json 免重启切换为按剩余显存共享、真放行 place 与 simulate/forecast/fit 一致、
   独占任务（exclusive=gpu/host）准入拦截与运行中持续 2 轮外部占卡触发 void_check 作废重排、保活自动让路、重启 load_prev 保留滞回；
3. WSL2 /mnt/[a-z]/ 9p 路径预警：is_wsl_mnt / wsl_mnt_warn 唯一实现，覆盖 worker status、labmon check、exthost.test_external；
4. 看板后端集成：caps.host_env_sh、overview._to_worker 下发 allow_shared_gpu、exthost 读写校验、collect._hosts 透传
   unacct_mb/unacct_paused 与 _host_alerts 豁免全卡外部占卡的 gpu_idle 误报、api.status 输出 unacct_lines。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from fixtures import Clock, add_account, fleet_cfg, host_entry, isolated, running_job, worker_module  # noqa: E402
from tests.sizes import LargeTest, SmallTest  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import exthost as EH  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.worker.pure import is_wsl_mnt, wsl_mnt_warn  # noqa: E402
from labmon.state import write_atomic  # noqa: E402


def _gpu(i: int, used: float, total: float = 24576.0, util: float = 0.0, uuid: str | None = None) -> dict:
    return {
        "i": i, "uuid": uuid or f"GPU-wsl-{i}", "name": "RTX 4090",
        "used": float(used), "total": float(total), "free": float(total - used), "util": float(util),
    }


class UnacctVramPureTest(SmallTest):
    """unacct_vram 核心计算、WDDM [N/A] 保护、底噪过滤与滞回边界测试。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.m = worker_module(Path(self.td.name))

    def tearDown(self):
        self.td.cleanup()

    def test_thresholds_noise_and_wddm_na(self):
        m = self.m
        # < 512 MiB：按驱动/上下文底噪过滤，不扣减也不标 busy（返回空字典）
        r = m.unacct_vram([_gpu(0, 480, util=0)], [])
        self.assertEqual(r, {})

        # 512 MiB <= 差额 < 1536 MiB（如 1535.9）：扣减可放显存，但不触发整卡暂停
        r = m.unacct_vram([_gpu(0, 1535.9, util=0)], [])
        self.assertAlmostEqual(r["GPU-wsl-0"]["deduct"], 1535.9, places=1)
        self.assertFalse(r["GPU-wsl-0"]["busy"])

        # >= 1536 MiB（1.5 GiB）：触发外部活跃占卡
        r = m.unacct_vram([_gpu(0, 1536.0, util=0)], [])
        self.assertEqual(r["GPU-wsl-0"]["deduct"], 1536.0)
        self.assertTrue(r["GPU-wsl-0"]["busy"])
        self.assertIn("1.5 GiB", r["GPU-wsl-0"]["why"])

        # 有可见进程时按 (used - sum(gp)) 算差额（400 MiB < 512 MiB，过滤掉）
        gp = [{"uuid": "GPU-wsl-0", "hpid": 100, "mb": 8000.0, "owner": "job"}]
        r = m.unacct_vram([_gpu(0, 8400.0, util=80)], gp, running_cards={"GPU-wsl-0"})
        self.assertEqual(r, {})

        # WDDM 场景：可见进程行显存为 [N/A]（gp 里 mb == 0）时，不把这些进程已占显存误归为外部差额
        gp_na = [{"uuid": "GPU-wsl-0", "hpid": 100, "mb": 0.0, "owner": "job"}]
        r = m.unacct_vram([_gpu(0, 10000.0, util=90)], gp_na, running_cards={"GPU-wsl-0"})
        self.assertEqual(r["GPU-wsl-0"]["kind"], "unknown")
        self.assertFalse(r["GPU-wsl-0"]["busy"])

    def test_util_trigger_and_hysteresis(self):
        m = self.m
        # 无可见进程、无在跑任务：14.9% 不触发，15.0% 触发
        r0 = m.unacct_vram([_gpu(0, 200, util=14.9)], [])
        self.assertEqual(r0, {})
        r1 = m.unacct_vram([_gpu(0, 200, util=15.0)], [])
        self.assertTrue(r1["GPU-wsl-0"]["busy"])
        self.assertIn("利用率", r1["GPU-wsl-0"]["why"])

        # 存在我方在跑任务或可见保活进程时，不因高利用率误触发外部占卡
        r_run = m.unacct_vram([_gpu(0, 200, util=80.0)], [], running_cards={"GPU-wsl-0"})
        self.assertEqual(r_run["GPU-wsl-0"]["kind"], "unknown")
        self.assertFalse(r_run["GPU-wsl-0"]["busy"])
        r_ka = m.unacct_vram([_gpu(0, 700, util=95.0)], [{"uuid": "GPU-wsl-0", "hpid": 10, "mb": 700.0, "owner": "keepalive"}])
        self.assertEqual(r_ka, {})

        # 滞回（显存）：1536 触发 → 1200 保持 busy → 1023.0 且 util < 5% 解除（但 1023 >= 512 仍保留 deduct）
        r_hold = m.unacct_vram([_gpu(0, 1200.0, util=0.0)], [], prev_busy={"GPU-wsl-0"})
        self.assertTrue(r_hold["GPU-wsl-0"]["busy"])
        r_still = m.unacct_vram([_gpu(0, 1024.0, util=0.0)], [], prev_busy={"GPU-wsl-0"})
        self.assertTrue(r_still["GPU-wsl-0"]["busy"])
        r_clear = m.unacct_vram([_gpu(0, 1023.0, util=4.9)], [], prev_busy={"GPU-wsl-0"})
        self.assertFalse(r_clear["GPU-wsl-0"]["busy"])
        self.assertEqual(r_clear["GPU-wsl-0"]["deduct"], 1023.0)

        # 滞回（利用率）：15% 触发 → 8% 保持 → 4.9% 解除
        r_uhold = m.unacct_vram([_gpu(0, 200.0, util=8.0)], [], prev_busy={"GPU-wsl-0"})
        self.assertTrue(r_uhold["GPU-wsl-0"]["busy"])
        r_uclear = m.unacct_vram([_gpu(0, 200.0, util=4.9)], [], prev_busy={"GPU-wsl-0"})
        self.assertEqual(r_uclear, {})

        # 释放骤降：从 6000 MiB 骤降到 120 MiB → 下一轮立即解除
        r_rel = m.unacct_vram([_gpu(0, 120.0, util=0.0)], [], prev_busy={"GPU-wsl-0"})
        self.assertEqual(r_rel, {})

    def test_is_wsl_detection_and_mnt_path(self):
        # 唯一实现 is_wsl_mnt / wsl_mnt_warn
        self.assertTrue(is_wsl_mnt("/mnt/c/labmon/work"))
        self.assertTrue(is_wsl_mnt("/mnt/D/exp"))
        self.assertTrue(is_wsl_mnt("/mnt/e"))
        self.assertFalse(is_wsl_mnt("/mnt/data/labmon"))
        self.assertFalse(is_wsl_mnt("/home/u/.local/share/labmon/work"))
        self.assertFalse(is_wsl_mnt("~/.local/share/labmon/work"))
        self.assertIn("ext4", wsl_mnt_warn("/mnt/c/work", "wsl-1"))

        # measure.is_wsl 经 LABMON_PROC 注入检测
        with tempfile.TemporaryDirectory() as pd:
            osrel = Path(pd) / "sys" / "kernel" / "osrelease"
            osrel.parent.mkdir(parents=True)
            osrel.write_text("5.15.153.1-microsoft-standard-WSL2\n")
            m_wsl = worker_module(Path(self.td.name), LABMON_PROC=pd)
            self.assertTrue(m_wsl.is_wsl())
            osrel.write_text("6.8.0-45-generic\n")
            self.assertFalse(m_wsl.is_wsl())


class GpuObservationTest(SmallTest):
    """合成进程表，保留查卡、进程树归属、采样、独占与状态落盘的真实路径。"""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.m = worker_module(Path(td.name))
        self.m.time = Clock()
        self.w = self.m.Worker("wsl-host", standalone=True)
        Path(self.w.p.status).parent.mkdir(parents=True, exist_ok=True)
        self.card = "GPU-wsl-0"
        self.job = running_job("train", "proj-a", key="train", pid=101, gpus=[self.card], ngpu=1,
                               est={"vram": 8.0, "ram": 1.0, "cpus": 1}, excl="gpu")
        self.w.running["train"] = self.job
        self.procs = {101: dict(comm="训练", state="R", ppid=1, pgid=101, sid=101, ticks=0, hpid=101)}
        self.enterContext(mock.patch.object(self.m.measure, "scan_procs", return_value=self.procs))
        self.enterContext(mock.patch.dict(os.environ, LABMON_GPUS=self.card + ":11776:24576:34", LABMON_GPU_APPS=""))

    def _request(self, vram):
        now = self.m.time.time()
        req = self.m.new_req("slot", "slot:2", "proj-b", "next", id="2", pid=202, t=now,
                             vram=vram, cpus=1, ram=1, est_min=10, share_gpu=True)
        return self.w.prep(req, now, {})

    def _board_sample(self, d, *, pool=False):
        from labmon import config
        hid, now = self.w.host, self.m.time.time()
        (d / "hosts.toml").write_text(
            f'[[hosts]]\nid="{hid}"\nssh="alice@host-wsl"\nusers=["alice"]\n'
            + (f'share_host=true\n[pools.demo]\nhosts=["{hid}"]\nmembers=["bob"]\n' if pool else ""))
        h = config.active_hosts()[0]
        self.w.sample([])
        self.w.write_status([], {}, {}, self.m.POLICY, {}, now)
        st = json.loads(Path(self.w.p.status).read_text())
        e = host_entry(h, st, now=now)
        O._annotate(e, h, [], {}, {}, now)
        self.assertTrue(e["worker_up"])
        snap = {"generated": now, "hosts": [e], "occ": O.occupancy([e], [], now - 3600)}
        write_atomic(O.state_dir() / "snapshot.json", json.dumps(snap))
        return snap

    def test_card_projection_and_anonymous_occupancy(self):
        from labmon import config
        d = isolated(self)
        os.environ["LABMON_GPUS"] += ",GPU-wsl-1:11776:24576:34"
        snap = self._board_sample(d, pool=True)
        e = snap["hosts"][0]
        cards = e["status"]["info"]["gpus"]
        self.assertEqual([g["unacct_kind"] for g in cards], ["unknown", "external"])
        self.assertEqual(e["caps"]["pool"], config.host_pool(self.w.host)["id"])
        for name, role in (("admin", "admin"), ("alice", "user"), ("bob", "user"), ("carol", "user")):
            who = U.Ident(name, role, frozenset({"read"}), "session", "")
            view = U.view(who, snap, lite=True)
            if name == "carol":
                self.assertFalse(view["hosts"])
                self.assertNotIn(self.w.host, view["occ"])
                continue
            st = view["hosts"][0]["status"]
            self.assertEqual(st["info"]["gpus"], cards)
            self.assertEqual(st["room"]["unacct"], ["GPU-wsl-1"])
            self.assertEqual(view["occ"][self.w.host][0]["g"], [0])
            if role == "user":
                self.assertTrue(st["running"][0]["other"])
                self.assertNotIn("proj-a", json.dumps(view))
                self.assertNotIn('"train"', json.dumps(view))
        self.assertEqual(e["status"]["running"][0]["name"], "train")

    def test_project_collect_and_status(self):
        from labmon import config
        d = isolated(self, primary=True)
        hid = self.w.host
        snap = self._board_sample(d)
        cfg = config.load(d / "monitor.toml", text=f'id="demo"\n[[hosts]]\nid="{hid}"\n')
        for gpu in ([], [{"index": 0, "util": 34, "mem_used": 12800, "mem_total": 24576}]):
            probe = {"t": snap["generated"], "gpu": gpu}
            with mock.patch.object(C.L, "gather", return_value=({"ok": True}, {hid: (probe, None)})):
                project = C.collect(cfg, use_ssh=False, write_html=False)
            g = project["hosts"][0]["gpus"][0]
            self.assertEqual(g.get("unacct_kind"), snap["hosts"][0]["status"]["info"]["gpus"][0]["unacct_kind"])
            self.assertEqual((g["unacct_kind"], g["unacct_mb"]), ("unknown", 12800))
            self.assertIn("逐进程显存", g["unacct_why"])
            self.assertFalse(g.get("unacct_busy") or g.get("unacct_paused"))
            self.assertNotIn("外部", json.dumps(project["alerts"], ensure_ascii=False))
            for glob in (snap, None):
                out = A.status(cfg["id"], glob=glob)["out"]
                self.assertIn("逐进程显存", out)
                self.assertNotIn("外部", out)

    def test_idle_exemption_tracks_actual_pause(self):
        from labmon import config
        d = isolated(self)
        hid = self.w.host
        os.environ["LABMON_GPUS"] = self.card + ":11776:24576:0"
        for kind in ("unknown", "external", "unavailable", ""):
            if kind == "external":
                self.w.running.clear()
            if not kind:
                os.environ["LABMON_GPUS"] = self.card + ":24576:24576:0"
            with mock.patch.object(self.m.measure, "gpu_procs", return_value=([], kind != "unavailable")):
                glob = self._board_sample(d)
            now = glob["generated"]
            cfg = config.load(d / "monitor.toml", text=f'id="demo"\n[[hosts]]\nid="{hid}"\n[alerts]\ngpu_idle_min=15\n')
            hist = [{"host": hid, "t": now - i * 60, "ok": True, "util": [0]} for i in range(20, 0, -1)]
            snap = {"hosts": [], "alerts": [], "jobs": [], "lanes": [{"id": "q", "label": "训练", "host": hid, "unfinished": 1}]}
            state = {}
            C._hosts(cfg, {hid: ({"t": now}, None)}, False, glob, snap, state, hist, d, now)
            g = snap["hosts"][0]["gpus"][0]
            paused = kind in ("external", "unavailable")
            self.assertEqual((g["unacct_kind"], bool(g.get("unacct_busy")), bool(g.get("unacct_paused"))), (kind, paused, paused))
            C._host_alerts(cfg, snap, state, hist, glob, now)
            self.assertEqual(any(a["key"].startswith("gpu_idle:") for a in snap["alerts"]), not paused)
            self.assertNotIn("外部", json.dumps(snap["alerts"], ensure_ascii=False))

    def test_member_probe_does_not_publish_other_commands(self):
        from labmon import config
        d = isolated(self)
        add_account("admin", "admin")
        add_account("alice", "user")
        hid = self.w.host
        os.environ["LABMON_GPUS"] += ",GPU-wsl-1:11776:24576:75"
        os.environ["LABMON_GPU_APPS"] = "101:0:" + self.card
        glob = self._board_sample(d)
        text = f'id="demo"\n[[hosts]]\nid="{hid}"\n'
        PJ.put_config("demo", text, owner="alice")
        cfg = config.load(d / "monitor.toml", text=text)
        probe = {"t": glob["generated"], "gpu": [{"index": 0, "uuid": "GPU-wsl-1"}, {"index": 1, "uuid": self.card}],
                 "gpu_procs": [{"pid": 101, "gpu_uuid": self.card, "cmd": "训练命令", "mem": None}]}
        snap = {"hosts": [], "alerts": []}
        C._hosts(cfg, {hid: (probe, None)}, False, glob, snap, {}, [], d, glob["generated"])
        hd = snap["hosts"][0]
        self.assertNotIn("训练命令", json.dumps(hd, ensure_ascii=False))
        self.assertEqual(probe["gpu_procs"][0]["cmd"], "训练命令")
        self.assertEqual([g["unacct_kind"] for g in hd["gpus"]], ["external", ""])
        self.assertEqual([bool(g.get("unacct_paused")) for g in hd["gpus"]], [True, False])
        self.assertEqual([b["now"] for b in hd["busy"]], [75, 34])
        self.job["project"] = "demo"
        glob = self._board_sample(d)
        for fresh in (False, True):
            snap = {"hosts": [], "alerts": []}
            C._hosts(cfg, {hid: (probe if fresh else None, None)}, False, glob, snap, {}, [], d, glob["generated"])
            cmd = snap["hosts"][0]["gpu_procs"][0]["cmd"]
            self.assertEqual(cmd, "训练命令" if fresh else "")

    def test_stale_cards_are_not_fresh_usage(self):
        from labmon import fleet as F
        d = isolated(self)
        for kind in ("unknown", "external"):
            if kind == "external":
                self.w.running.clear()
            self._board_sample(d)
            with mock.patch.object(self.m.measure, "sample_gpu_table", return_value=None):
                st = self._board_sample(d)["hosts"][0]["status"]
            self.assertTrue(st["info"]["gpus_stale"])
            self.assertEqual(st["info"]["gpus"][0]["unacct_kind"], kind)
            self.assertIn("上次采样", A.unacct_lines(st)[0])
            a = F.from_worker(st, fleet_cfg(servers=[]))
            self.assertEqual((a["state"], a["vram_real"], a["share"]), ("idle", 0, False))

    def test_fleet_usage_with_invisible_processes(self):
        from labmon import fleet as F, fleetboot as FB, fleetview as FV
        d = isolated(self)
        cfg = fleet_cfg(servers=[])
        for state in ("job", "unknown"):
            if state == "unknown":
                self.w.running.clear()
                self.m.time.advance(3600)
            snap = self._board_sample(d)
            row, = FB.public_fixed(cfg, snap["hosts"])
            a = row["sample"]
            self.assertEqual(a["state"], state)
            self.assertEqual(bool(row["by"]), state == "job")
            self.assertFalse(a["share"])
            self.assertEqual((a["util_real"], a["vram_real"]), (34, 12800))
            self.assertEqual(a["work"], [])
            F.record_mine([row], snap["generated"], cfg)
        now = snap["generated"]
        for days in (7, 30):
            since = now - days * 86400
            rows = FV._rows(self.w.host, F.accs()[self.w.host], since)
            stats = FV._stats(rows, since)
            self.assertEqual((stats["h"]["job"], stats["h"]["unknown"]), (1, 1))
            self.assertEqual(stats["vram_job"], 12800)

    def test_cli_card_notes_and_retained_pause(self):
        from labmon import __main__ as cli
        import io
        d = isolated(self)
        for kind, note in (("unknown", "逐进程显存"), ("external", "外部"), ("unavailable", "维持原暂停")):
            if kind == "external":
                self.w.running.clear()
            if kind == "unavailable":
                self.enterContext(mock.patch.object(self.m.measure, "gpu_procs", return_value=([], False)))
            snap = self._board_sample(d)
            st = snap["hosts"][0]["status"]
            self.assertEqual(st["info"]["gpus"][0]["unacct_kind"], kind)
            fit = self.m.FitHost(self.w.host, st, [], {})
            if kind != "unknown":
                _, why, barrier = self.m.place(self.w.as_job(self._request(8)), fit.S, snap["generated"])
                self.assertEqual((fit.S["code"], barrier), ("ext_gpu", False))
                self.assertIn(note, why)
                self.assertIn(note, self.w.local_cards()[1])
            with mock.patch.object(cli, "_call", return_value=A.hosts()), mock.patch("sys.stdout", new_callable=io.StringIO) as buf:
                self.assertEqual(cli.cmd_host(["list"]), 0)
            for out in (self.m.format_status(st, projects=set()), "\n".join(fit.card_lines("demo")), buf.getvalue()):
                self.assertIn(note, out)
                self.assertNotIn("train", out)
                if kind != "external":
                    self.assertNotIn("外部", out)

    def test_unknown_card_room_and_admission(self):
        from labmon import pool
        m, w, u = self.m, self.w, self.card
        self.job["excl"] = None
        w.sample([])
        now = m.time.time()
        snap = w.snapshot({})
        self.assertEqual(m.card_free(snap)[u], 11776)
        self.assertFalse(snap["ext_busy"] | snap["unacct"])
        self.assertEqual(w.local_cards()[0], [0])
        w.write_status([], {}, {}, m.POLICY, {}, now)
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(st["room"]["gpus"][u], 11776)
        self.assertEqual(pool._card_sched_free_mb(st), 11776)
        self.assertEqual(st["info"]["gpus"][0]["unacct_kind"], "unknown")
        self.assertEqual(st["room"]["unacct"], [])
        for view in (snap, m.fit_snapshot(st), m.sim_snapshot(snap, None)):
            self.assertEqual(m.card_free(view)[u], 11776)
            self.assertTrue(m.place(w.as_job(self._request(10.5)), view, now)[0])
            self.assertIsNone(m.place(w.as_job(self._request(11)), view, now)[0])
            self.assertEqual(view["code"], "vram")
        self.assertEqual(m.card_free(w.snapshot({}, [(0, u, 9000)]))[u], 9000)
        self.assertEqual(w.acct(self.job)["vram"][u], 8192)
        self.assertIsNone(self.job["use"]["vram"])

    def test_unknown_declaration_quota_and_same_tick_launch(self):
        m, w, u = self.m, self.w, self.card
        self.job["excl"] = None
        w.sample([])
        # 本轮刚放行的任务不能拿上轮占用再次抵扣。
        w._add_running(dict(self.job, key="next", name="next", pid=202, use={}), new=True)
        self.assertEqual(m.card_free(w.snapshot({}))[u], 11776 - 8192)
        self.procs[202] = dict(self.procs[101], hpid=202, sid=202, pgid=202)
        w.sample([])
        self.assertEqual(m.card_free(w.snapshot({}))[u], 8192)
        w._vram_quota_gb = 18
        self.assertEqual(m.card_free(w.snapshot({}))[u], 2048)

    def test_launch_before_first_sample_uses_same_physical_limit(self):
        m, w, u = self.m, self.w, self.card
        w.running.clear()
        os.environ["LABMON_GPUS"] = u + ":24576:24576:0"
        w.sample([])
        w._add_running(self.job, new=True)
        # 放行后再查卡，进程用量要到下一轮才有。
        for free, expected in ((11776, 11776), (22000, 16384)):
            snap = w.snapshot({}, [(0, u, free)])
            sim = m.sim_snapshot(snap, None)
            self.assertEqual(m.card_free(snap)[u], expected)
            self.assertEqual(m.card_free(sim)[u], expected)
            self.assertEqual(m.card_free(dict(sim, jobs=[]))[u], 24576)

    def test_unknown_with_visible_external_and_driver_reserve(self):
        m, w, u = self.m, self.w, self.card
        self.job["excl"] = None
        os.environ["LABMON_GPU_APPS"] = "999999:2048:" + u
        w.sample([])
        w.info["gpus"][0]["free"] -= 500
        snap = w.snapshot({}, gp=w.gp)
        self.assertEqual(snap["cards"][0]["other"], 2048)
        self.assertEqual(m.card_free(snap)[u], 11276)
        sim = m.sim_snapshot(snap, None)
        self.assertIn(u, sim["ext_theirs"])
        self.assertEqual(m.card_free(sim)[u], 11276)
        self.assertEqual(m.card_free(dict(sim, jobs=[]))[u], 24576 - 2048 - 500)

    def test_unknown_does_not_precredit_keepalive_or_release_tail(self):
        from labmon import pool
        m, w, u = self.m, self.w, self.card
        self.job["excl"] = None
        self.procs[202] = dict(self.procs[101], hpid=202, sid=202, pgid=202)
        os.environ["LABMON_GPU_APPS"] = "202:2048:" + u
        w.ka_reg = "ka"
        with mock.patch.object(m.keepalive, "proc_args", return_value=(["keep_alive.py"], "")):
            w.sample([])
        self.assertEqual(w.gp[0]["owner"], "keepalive")
        self.assertFalse(w._ka_unacct(u, True, w.other["unacct"]))
        self.assertEqual(m.card_free(w.snapshot({}, reclaim_ka=True))[u], 11776)
        w.write_status([], {}, {}, m.POLICY, {}, m.time.time())
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(pool._card_sched_free_mb(st), 11776)
        self.assertEqual(m.card_free(m.fit_snapshot(st))[u], 11776)
        os.environ.update(LABMON_GPU_APPS="", LABMON_GPUS=u + ":24476:24576:0")
        w.sample([])
        now = m.time.time()
        snap = w.snapshot({})
        self.assertEqual(snap["cards"][0]["unacct_kind"], "unknown")
        self.assertFalse(m.job_reclaim_events(snap["jobs"][0], now, snap, tail_min=10, end_t=now + 1800))
        sim = m.sim_snapshot(snap, None)
        self.assertIn("v", m.shared_room(sim, sim["jobs"], now, nrun=1)["cards"][0][3])

    def test_unknown_forecast_pool_and_fluid_share_one_charge(self):
        m, w, now = self.m, self.w, self.m.time.time()
        self.job.update(kind="slot", excl=None, est_min=31, t0=now - 60)
        w.sample([])
        snap = w.snapshot({})
        sim = m.sim_snapshot(snap, None)
        self.assertEqual(sim["ext_n"], 0)
        self.assertEqual(m.sim_snapshot(sim, None), sim)
        room = m.shared_room(sim, sim["jobs"], now, nrun=1)
        self.assertEqual(room["cards"][0][2], 24576)
        peer = m.Worker("host-peer", standalone=True)
        peer.sample([])
        blocked = m.sim_snapshot(peer.snapshot({}), None)
        views = {peer.host: m.shared_room(blocked, [], now, nrun=0), w.host: room}
        self.assertEqual(m.card_free(m.room_run_snap({"shared_room": room}, now)), {"c0": 11776})
        for vram, delay in ((8, 0), (16, 1800)):
            req = self._request(vram)
            w.forecast([], [req], {}, now, m.POLICY)
            self.assertEqual(w.starts[("slot:2", "next")], round(now + delay))
            x = w.as_job(req)
            lane = dict(key="q", project="proj-b", par=1, since=now, run=[], hosts=list(views), jobs=[x])
            out, stuck = m.backlog_sched(now, [lane], views)
            self.assertFalse(stuck)
            self.assertEqual(out[0]["host"], w.host)
            self.assertEqual(round(out[0]["t0"]), round(now + delay))
            probe = m.forecast._fluid_probe_host(sim, sim["jobs"], x, now, 4)
            self.assertEqual(probe and probe["n"], 1 if not delay else None)

    def test_external_without_binding_still_blocks_card(self):
        m, w = self.m, self.w
        w.running.clear()
        w.sample([])
        snap = w.snapshot({})
        self.assertEqual(w.info["gpus"][0]["unacct_kind"], "external")
        self.assertIsNone(m.place(w.as_job(self._request(8)), snap, m.time.time())[0])
        self.assertEqual(snap["code"], "ext_gpu")
        self.assertEqual(m.card_free(snap)[self.card], 11776)
        self.assertTrue(w._ka_unacct(self.card, True, w.other["unacct"]))

    def test_card_delta_and_release(self):
        w, j, card = self.w, self.job, self.card
        j["excl"] = None
        w.running.clear()
        os.environ["LABMON_GPUS"] = card + ":23776:24576:0"
        w.sample([])
        w.running["train"] = j
        self.procs[102] = dict(self.procs[101], hpid=102, ppid=101)
        os.environ.update(LABMON_GPUS=card + ":13360:24576:40", LABMON_GPU_APPS=f"101:[N/A]:{card},102:0:{card}")
        w.sample([])
        g, u = w.info["gpus"][0], j["use"]
        self.assertEqual((g["unacct_kind"], g.get("unacct_mb", 0)), ("", 0))
        self.assertEqual(u["vram_by"], {card: 10416})
        for key in ("vram", "vram_peak", "vram_card_peak"):
            self.assertAlmostEqual(u[key] / 1024, 10.17, places=2)
        snap, now = w.snapshot({}), self.m.time.time()
        self.assertEqual(self.m.card_free(snap)[card], 13360)
        u["v_off"] = now - 600
        with mock.patch.object(self.m.sched, "vram_tail_ok", return_value=True):
            w.vram_release(now)
        self.assertFalse(j.get("vrel"))
        self.assertFalse(self.m.job_reclaim_events(snap["jobs"][0], now, snap, tail_min=10, end_t=now + 1800))
        os.environ["LABMON_GPUS"] = card + ":24000:24576:0"
        w.sample([])
        self.assertEqual(u["vram"], 0)
        self.assertNotIn("v_off", u)
        os.environ.update(LABMON_GPUS=card + ":13360:24576:40", LABMON_GPU_APPS="")
        w.sample([])
        self.assertEqual(w.info["gpus"][0]["unacct_kind"], "unknown")
        self.assertIsNone(u["vram"])
        self.assertEqual(u["vram_peak"], 10416)

    def test_card_only_shared_and_missing_binding(self):
        w, j, card = self.w, self.job, self.card
        j["excl"] = None
        self.procs[102] = dict(self.procs[101], hpid=102, sid=102, pgid=102)
        second = dict(j, name="second", key="second", pid=102, use={})
        w.running["second"] = second
        os.environ["LABMON_GPU_APPS"] = f"101:0:{card},102:0:{card}"
        w.sample([])
        g = w.info["gpus"][0]
        self.assertEqual((g["unacct_kind"], g["unacct_mb"]), ("card_only", 12800))
        self.assertFalse(g.get("unacct_busy"))
        for job in (j, second):
            self.assertIsNone(job["use"]["vram"])
            self.assertIsNone(job["use"]["vram_peak"])
            self.assertFalse(job["use"]["vram_by"])
        snap = w.snapshot({})
        w.write_status([], {}, {}, self.m.POLICY, {}, self.m.time.time())
        st = json.loads(Path(w.p.status).read_text())
        for view in (snap, self.m.fit_snapshot(st), self.m.sim_snapshot(snap, None)):
            self.assertEqual(self.m.card_free(view)[card], 8192)
            self.assertFalse(view["unacct"])
        self.assertIn("仅整卡显存", self.m.measure.unacct_note(g, False))
        for extra in ("", f",102:0:{card},999999:0:{card}", f",102:128:{card}"):
            os.environ["LABMON_GPU_APPS"] = f"101:0:{card}" + extra
            w.sample([])
            self.assertEqual(w.info["gpus"][0]["unacct_kind"], "unknown")

    def test_card_delta_per_uuid_without_baseline(self):
        card, other = self.card, "GPU-wsl-1"
        self.job.update(ngpu=2, gpus=[card, other])
        os.environ["LABMON_GPUS"] += f",{other}:20480:24576:22"
        with mock.patch.object(self.m.measure, "gpu_procs", return_value=([(101, None, card), (101, 0, other)], True)):
            self.w.sample([])
        u = self.job["use"]
        self.assertEqual(u["vram_by"], {card: 12800, other: 4096})
        self.assertEqual((u["vram"], u["vram_peak"], u["vram_card_peak"]), (16896, 16896, 12800))

    def test_empty_table_never_voids_or_creates_zero_peak(self):
        w, j = self.w, self.job
        with mock.patch.object(w, "void_job") as void:
            for scope in ("gpu", "host"):
                j["excl"] = scope
                w.sample([])
                self.m.time.advance(10)
                w.sample([])
                self.assertEqual(j["void_n"], 0)
            void.assert_not_called()
        g = w.info["gpus"][0]
        self.assertEqual((g["unacct_kind"], g["used"], g["unacct_mb"]), ("unknown", 12800, 12800))
        self.assertFalse(g.get("unacct_busy"))
        self.assertNotIn("外部", g["unacct_why"])
        self.assertFalse(w.snapshot({})["unacct"])
        self.assertFalse(w.other["vram"])
        self.assertFalse(j["owner_gpu"])
        self.assertEqual(j["use"]["nproc"], 1)
        self.assertIsNone(j["use"]["vram"])
        rec = w.usage_rec(j, "0", None, False)
        self.assertEqual((rec["with_gpu"], rec["with_host"]), ([], []))
        for key in ("vram_peak", "vram_card_peak", "gpu_util", "v_tail"):
            self.assertIsNone(rec[key])
        self.assertEqual(self.m.peak_rows([rec], "vram_peak"), [])
        self.assertTrue(self.m.sched.is_hint_src(self.m.estimate([rec], j)["src"]))

    def test_per_card_live_binding_and_partial_visibility(self):
        os.environ["LABMON_GPUS"] += ",GPU-wsl-1:11776:24576:34"
        j = self.job
        j["excl"] = None
        self.procs[102] = dict(self.procs[101], hpid=102, sid=102, pgid=102)
        second = dict(j, key="second", pid=102, use={})
        self.w.running["second"] = second
        os.environ["LABMON_GPU_APPS"] = "101:4096:" + self.card
        self.w.sample([])
        a, b = self.w.info["gpus"]
        self.assertEqual((a["unacct_kind"], b["unacct_kind"]), ("unknown", "external"))
        self.assertEqual(self.w.snapshot({})["unacct"], {"GPU-wsl-1"})
        self.assertIsNone(second["use"]["vram_peak"])
        for change in ({"hold": True}, {"vrel": 10}, {"pid": 999999}, {"ngpu": 0}):
            with self.subTest(change=change):
                self.w.running["second"] = dict(second, **change)
                self.w.sample([])
                self.assertEqual(self.w.info["gpus"][0]["unacct_kind"], "external")
                self.assertEqual(self.w.other["vram"][self.card], 8704)

    def test_one_of_two_gpu_processes_disappears_but_stays_alive(self):
        self.procs[102] = dict(self.procs[101], hpid=102, ppid=101)
        os.environ["LABMON_GPU_APPS"] = "101:4096:GPU-wsl-0,102:8704:GPU-wsl-0"
        self.w.sample([])
        os.environ["LABMON_GPU_APPS"] = "101:4096:GPU-wsl-0"
        with mock.patch.object(self.w, "void_job") as void:
            for _ in range(3):
                self.w.sample([])
                self.assertEqual(self.w.info["gpus"][0]["unacct_kind"], "unknown")
                self.assertIsNone(self.job["use"]["vram"])
            void.assert_not_called()
        del self.procs[102]
        self.w.sample([])
        self.assertEqual(self.w.info["gpus"][0]["unacct_kind"], "external")

    def test_real_interference_still_voids(self):
        for apps, kind in (("101:4096:", "external"), ("999999:2048:", "unknown")):
            with self.subTest(kind=kind), mock.patch.object(self.w, "void_job") as void:
                self.job["void_n"] = 0
                os.environ["LABMON_GPU_APPS"] = apps + self.card
                self.w.sample([])
                self.assertEqual(self.w.info["gpus"][0]["unacct_kind"], kind)
                self.assertEqual(self.job["void_n"], 1)
                self.w.sample([])
                void.assert_called_once()
                self.assertEqual(self.w._ext_sample()["v"]["0"], 8704 if kind == "external" else 2048)

    def test_press_records_this_round_and_excludes_unknown(self):
        w = self.w
        w.running.clear()
        w.sample([])
        self.assertTrue(w.info["gpus"][0]["unacct_busy"])
        self.assertEqual(w._ext_sample()["v"], {"0": 12800})
        w.running["train"] = self.job
        for _ in range(self.m.common.EXT_REG_MIN_N):
            self.m.time.advance(self.m.common.PRESS_EVERY + 1)
            w.sample([])
        for row in w.prows:
            self.assertNotIn("v", row["ext"])
            self.assertNotIn("b", row["ext"])
        profile = self.m.ext_profile(w.prows, self.m.time.time())
        self.assertNotIn("v", profile)
        self.assertNotIn("b", profile)

    def test_observation_loss_cancels_release_and_keeps_valid_peak(self):
        w, j = self.w, self.job
        j["excl"] = None
        os.environ["LABMON_GPU_APPS"] = "101:12800:" + self.card
        w.sample([])
        u = j["use"]
        self.assertEqual(u["vram_peak"], 12800)
        for apps in ("", "101:[N/A]:" + self.card + ",999999:0:" + self.card):
            os.environ["LABMON_GPU_APPS"] = apps
            w.sample([])
            self.assertIsNone(u.get("v_off"))
            self.assertIsNone(u["vram"])
            self.assertEqual((u["vram_peak"], u["vram_card_peak"]), (12800, 12800))
            u["v_off"] = j["vrel"] = time.time() - 600
            w.sample([])
            self.assertIsNone(j["vrel"])
            self.assertIsNone(u.get("v_off"))
            self.assertGreaterEqual(w.acct(j)["vram"][self.card], 8192)

    def test_guest_guard_still_reserves_unknown_without_history(self):
        from labmon import borrow, fleet
        w = self.w
        self.job["excl"] = None
        w.ovr = [{"kind": "guest", "target": "wsl-host", "keep": {"vram": 4, "ram": 1, "cpu": 1}}]
        w.sample([])
        snap = w.snapshot({})
        self.assertEqual(snap["cards"][0]["other"], 12800)
        self.assertLessEqual(snap["cards"][0]["free"], 11776)
        self.assertIn(self.card, snap["owner"])
        self.assertIsNone(self.m.place(w.as_job(self._request(1)), snap, self.m.time.time())[0])
        w.write_status([], {}, {}, self.m.POLICY, {}, self.m.time.time())
        st = json.loads(Path(w.p.status).read_text())
        self.assertFalse(borrow.can_borrow(fleet.from_worker(st, None)))
        self.assertIn("gpu", borrow._borrow_signals(st, {}, False)[3])
        self.assertIn(self.card, self.m.fit_snapshot(st)["owner"])
        self.assertFalse(w.other["vram"])
        self.assertNotIn("b", w._ext_sample())
        self.assertNotIn("v", w._ext_sample())

    def test_failed_query_keeps_pause_without_reusing_interference(self):
        w, j = self.w, self.job
        w.running.clear()
        w.sample([])
        w.running["train"] = j
        j["use"].update(v_last=1, v_off=2, vram_peak=4096)
        with mock.patch.object(self.m.measure, "gpu_procs", return_value=([(999999, 12800, self.card)], False)), mock.patch.object(w, "void_job") as void:
            w.sample([])
            w.sample([])
            void.assert_not_called()
        self.assertIn(self.card, w.snapshot({})["unacct"])
        self.assertEqual(w.info["gpus"][0]["unacct_kind"], "unavailable")
        self.assertFalse(w.other["vram"])
        self.assertFalse(j["use"]["with_gpu"])
        self.assertIsNone(j["use"].get("v_off"))
        self.assertNotIn("b", w._ext_sample())
        self.assertNotIn("v", w._ext_sample())
        w.sample([])
        self.assertEqual(w.info["gpus"][0]["unacct_kind"], "unknown")
        self.assertFalse(w.snapshot({})["unacct"])

    def test_unknown_then_failed_query_keeps_borrow_and_capacity_guards(self):
        from labmon import borrow, fleet
        m, w, u = self.m, self.w, self.card
        w.sample([])
        with mock.patch.object(m.measure, "gpu_procs", return_value=([], False)):
            w.sample([])
        snap = w.snapshot({})
        self.assertEqual(snap["cards"][0]["unacct_kind"], "unavailable")
        self.assertFalse(snap["unacct"])
        self.assertEqual(m.card_free(snap)[u], 11776 - 8192)
        w.write_status([], {}, {}, m.POLICY, {}, m.time.time())
        st = json.loads(Path(w.p.status).read_text())
        self.assertFalse(borrow.can_borrow(fleet.from_worker(st, None)))
        w.sample([])
        self.assertEqual(m.card_free(w.snapshot({}))[u], 11776)

    def test_only_confirmed_exit_can_start_off_timer(self):
        w, j = self.w, self.job
        j["excl"] = None
        self.procs[102] = dict(self.procs[101], hpid=102, ppid=101)
        os.environ["LABMON_GPU_APPS"] = "102:12800:" + self.card
        w.sample([])
        os.environ.update(LABMON_GPU_APPS="", LABMON_GPUS=self.card + ":24576:24576:0")
        w.sample([])
        self.assertIsNone(j["use"].get("v_off"))
        os.environ["LABMON_GPU_APPS"] = "102:12800:" + self.card
        w.sample([])
        os.environ["LABMON_GPU_APPS"] = ""
        del self.procs[102]
        w.sample([])
        off = j["use"]["v_off"]
        w.sample([])
        self.assertEqual(j["use"]["v_off"], off)
        os.environ["LABMON_GPUS"] = self.card + ":11776:24576:34"
        w.sample([])
        self.assertIsNone(j["use"].get("v_off"))

    def test_maintenance_rejects_unverified_card_after_task_exit(self):
        from labmon import fleetboot, hostmaint
        w = self.w
        w.sample([])
        w.running.clear()
        w.write_status([], {}, {}, self.m.POLICY, {}, time.time())
        st = json.loads(Path(w.p.status).read_text())
        self.assertFalse(st["room"]["unacct"])
        self.assertNotIn(self.card, self.m.fit_snapshot(st)["unacct_info"])
        host = {"id": "wsl-host", "status": st}
        self.assertEqual(fleetboot.worker_probe_state(host, maintenance=True)[0], "unknown")
        obs = hostmaint.observe(host, {}, st["t"])
        self.assertTrue(obs["fresh"])
        self.assertFalse(obs["clear"])


class Wsl2SchedulingE2ETest(SmallTest):
    """端到端 WSL2 外部占卡调度：默认整卡暂停、allow_shared_gpu 切换、多卡隔离、推演/fit、独占与保活让路。"""

    def _mk_worker(self, d: Path, **env):
        data_root = d / "work"
        local = data_root / ".tmp"
        m = worker_module(d, LABMON_LOCAL=str(local), LABMON_DATA_ROOT=str(data_root), LABMON_STANDALONE="1", **env)
        w = m.Worker("wsl-1", standalone=True)
        return m, w, data_root

    def test_default_pause_no_barrier_no_kill_and_release_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 模拟 WSL2 宿主机占了 6 GiB 显存（used=6144, total=24576, 同时我方已跑任务占 2048）
            m, w, dr = self._mk_worker(d)

            now = time.time()
            # 预先放一个非独占在跑任务：验证外部占卡出现后绝不杀它
            w.running["keep-run"] = {
                "key": "keep-run", "kind": "queue", "project": "proj-a", "name": "already_running",
                "root": str(dr / "projects/proj-a/old"), "queue": "jobs.txt", "pid": os.getpid(),
                "gpus": ["GPU-wsl-0"], "ngpu": 1, "exclusive": None, "t0": now - 60,
                "est": {"vram": 2.0, "ram": 1.0, "cpus": 1}, "acct": {"vram": 2048.0, "ram": 1.0, "cpu": 1},
                "use": {}, "stop": None,
            }
            with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-wsl-0:18432:24576:25", "LABMON_GPU_APPS": f"{os.getpid()}:2048:GPU-wsl-0"}):
                # 宿主机外占 6144 - 2048 = 4096 MiB >= 1536 MiB → 触发暂停放新任务
                w.sample([])
                self.assertTrue(w.info["gpus"][0]["unacct_busy"])
                self.assertAlmostEqual(w.info["gpus"][0]["unacct_mb"], 4096.0, places=0)
                S = w.snapshot({})
                self.assertIn("GPU-wsl-0", S["unacct"])

                # GPU 任务被暂停放行且不成屏障，等待原因清晰写明外部占卡
                req_gpu = {"key": "k_gpu", "kind": "queue", "project": "proj-a", "name": "gpu_job", "ngpu": 1, "allowed": None,
                           "excl": None, "vram": 4.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                           "cpus": 1, "cpu_src": "缺省 1 核", "tag": None, "hold": False, "dur": 20.0}
                pick, why, bar = m.place(req_gpu, S, now)
                self.assertIsNone(pick)
                self.assertFalse(bar)
                self.assertIn("外部（如宿主机）占卡", why)

                # 纯 CPU 任务不受影响、照常放行
                req_cpu = {"key": "k_cpu", "kind": "queue", "project": "proj-a", "name": "cpu_job", "ngpu": 0, "allowed": None,
                           "excl": None, "vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                           "cpus": 1, "cpu_src": "缺省 1 核", "tag": None, "hold": False, "dur": 5.0}
                pick_c, why_c, _ = m.place(req_cpu, S, now)
                self.assertEqual(pick_c, [])
                self.assertIsNone(why_c)

                # 非独占在跑任务未被作废/杀掉
                self.assertIn("keep-run", w.running)
                self.assertFalse(w.running["keep-run"].get("void_n"))

                self._check_paused_sim_and_fit(m, w, S, req_gpu, now)

                # 宿主机释放后下一轮自动恢复可放行
                os.environ["LABMON_GPUS"] = "GPU-wsl-0:22528:24576:2"
                w.sample([])
                self.assertFalse(w.info["gpus"][0].get("unacct_busy"))
                S2 = w.snapshot({})
                self.assertEqual(S2["unacct"], set())
                pick2, why2, _ = m.place(req_gpu, S2, now + 10)
                self.assertEqual([c["uuid"] for c in pick2], ["GPU-wsl-0"])
                self.assertIsNone(why2)

    def _check_paused_sim_and_fit(self, m, w, S, req_gpu, now):
        # 推演与 fit 对齐
        sim_s = m.sim_snapshot(S, None)
        self.assertIn("GPU-wsl-0", sim_s["unacct"])
        spick, swhy, sbar = m.place(req_gpu, sim_s, now)
        self.assertIsNone(spick)
        self.assertFalse(sbar)
        self.assertIn("外部（如宿主机）占卡暂停放行", swhy)

        # 写入 status.json 后检验 room.unacct 与 fit_snapshot / unacct_lines
        w.write_status([], {}, {}, m.POLICY, {}, now)
        st = json.loads(Path(w.p.status).read_text(encoding="utf-8"))
        self.assertEqual(st["room"]["unacct"], ["GPU-wsl-0"])
        self.assertTrue(any("默认整卡暂停放新任务" in ln for ln in m.unacct_lines(st)))

        fs = m.fit_snapshot(st)
        self.assertIn("GPU-wsl-0", fs["unacct"])
        fpick, fwhy, _ = m.place(req_gpu, fs, now)
        self.assertIsNone(fpick)
        self.assertIn("外部（如宿主机）占卡", fwhy)

        ok_cards, owhy = w.local_cards()
        self.assertIsNone(ok_cards)
        self.assertIn("外部（如宿主机）占卡", owhy)

    def test_allow_shared_gpu_via_sched_json_and_sim_alignment(self):
        """allow_shared_gpu = true 经 sched.json 免重启即时生效：按剩余显存共享，真放行与推演一致。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 24 GiB 卡，宿主机外占 12 GiB（free=12288, used=12288），无可见进程
            m, w, _ = self._mk_worker(d)
            now = time.time()
            with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-wsl-0:12288:24576:20"}):
                w.sample([])
                # 默认暂停
                self.assertFalse(w.allow_shared_gpu())
                S0 = w.snapshot({})
                self.assertIn("GPU-wsl-0", S0["unacct"])

                # 通过 sched.json 开启 allow_shared_gpu（免重启 worker）
                Path(w.p.sched).parent.mkdir(parents=True, exist_ok=True)
                write_atomic(Path(w.p.sched), json.dumps({"allow_shared_gpu": True}))
                w.policy()
                self.assertTrue(w.allow_shared_gpu())

                S1 = w.snapshot({})
                self.assertEqual(S1["unacct"], set())
                # 6 GiB 任务可放行
                req_small = {"key": "k_s", "kind": "queue", "project": "proj-a", "name": "small", "ngpu": 1, "allowed": None,
                             "excl": None, "vram": 6.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                             "cpus": 1, "cpu_src": "缺省 1 核", "tag": None, "hold": False, "dur": 10.0}
                pick_s, why_s, _ = m.place(req_small, S1, now + 5)
                self.assertEqual([c["uuid"] for c in pick_s], ["GPU-wsl-0"])
                self.assertIsNone(why_s)

                # 16 GiB 任务放不下（可用显存已扣 12 GiB，余 ~11.5 GiB < 16 GiB），真放行与推演均挡住
                req_big = {"key": "k_b", "kind": "queue", "project": "proj-a", "name": "big", "ngpu": 1, "allowed": None,
                           "excl": None, "vram": 16.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                           "cpus": 1, "cpu_src": "缺省 1 核", "tag": None, "hold": False, "dur": 10.0}
                pick_b, why_b, _ = m.place(req_big, S1, now + 5)
                self.assertIsNone(pick_b)
                self.assertIn("显存", why_b)
                sim_s = m.sim_snapshot(S1, None)
                spick_b, swhy_b, _ = m.place(req_big, sim_s, now + 5)
                self.assertIsNone(spick_b)
                self.assertIn("显存", swhy_b)

    def test_multi_gpu_isolation_exclusive_void_keepalive_and_restart_hysteresis(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 双卡：GPU 0 宿主机外占 6 GiB，GPU 1 空闲
            m, w, dr = self._mk_worker(d)
            now = time.time()
            with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-wsl-0:18432:24576:30,GPU-wsl-1:24576:24576:0"}):
                w.sample([])
                S = w.snapshot({})
                self.assertEqual(S["unacct"], {"GPU-wsl-0"})

                # 单卡任务自动落在空闲的 GPU 1
                req1 = {"key": "k1", "kind": "queue", "project": "proj-a", "name": "j1", "ngpu": 1, "allowed": None,
                        "excl": None, "vram": 4.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                        "cpus": 1, "cpu_src": "缺省 1 核", "tag": None, "hold": False, "dur": 10.0}
                pick1, why1, _ = m.place(req1, S, now)
                self.assertEqual([c["uuid"] for c in pick1], ["GPU-wsl-1"])
                self.assertIsNone(why1)

                # 2 卡任务因仅剩 1 张未暂停卡而报 ext_gpu
                req2 = dict(req1, key="k2", name="j2", ngpu=2)
                pick2, why2, _ = m.place(req2, S, now)
                self.assertIsNone(pick2)
                self.assertIn("外部（如宿主机）占卡", why2)

                # 整机独占在有外部占卡时不放行
                req_xh = dict(req1, key="kxh", name="xh", excl="host")
                pick_xh, why_xh, _ = m.place(req_xh, S, now)
                self.assertIsNone(pick_xh)
                self.assertIn("外部", why_xh)

                # 独占任务运行中遇到所在卡外部活跃占卡：连续 2 轮触发 void_check（第 1 轮记 strike，第 2 轮作废）
                ex_j = {
                    "key": "ex1", "kind": "queue", "project": "proj-a", "name": "ex_job",
                    "root": str(dr / "projects/proj-a/ex"), "queue": "jobs.txt", "pid": 999999,
                    "gpus": ["GPU-wsl-0"], "ngpu": 1, "excl": "gpu", "t0": now - 120,
                    "est": {"vram": 2.0, "ram": 1.0, "cpus": 1}, "acct": {"vram": 2048.0, "ram": 1.0, "cpu": 1},
                    "use": {}, "stop": None,
                }
                w.running["ex1"] = ex_j
                cards_on = {id(ex_j): {"GPU-wsl-0"}}
                with mock.patch.object(w, "void_job") as vj:
                    w.void_check([ex_j], cards_on, w.gp, None, unacct=w.other["unacct"])
                    self.assertEqual(ex_j.get("void_n"), 1)
                    vj.assert_not_called()
                    w.void_check([ex_j], cards_on, w.gp, None, unacct=w.other["unacct"])
                    vj.assert_called_once()
                w.running.pop("ex1", None)

                self._check_keepalive_on_free_card(w, d)

                # 重启接管 load_prev 保留 unacct_busy 滞回状态
                w.write_status([], {}, {}, m.POLICY, {}, now)
                w2 = m.Worker("wsl-1", standalone=True)
                self.assertIn("GPU-wsl-0", w2.other["unacct"])
                # 此时降到 1200 MiB（介于 1024 与 1536 之间），因继承了 prev_busy 仍保持 busy
                os.environ["LABMON_GPUS"] = "GPU-wsl-0:23376:24576:0,GPU-wsl-1:24576:24576:0"
                w2.sample([])
                self.assertTrue(w2.info["gpus"][0]["unacct_busy"])

    def _check_keepalive_on_free_card(self, w, d):
        # 逐卡保活让路（#889）：GPU 0 有外部占卡、GPU 1 空闲时，未分卡保活在跑则停保活让路；
        # 未在跑时仅替空闲卡 1 拉起保活（绝不拉起被外占的卡 0）并在 ka_why 写明卡 0 外部占卡；
        # 若全卡都被外部占卡，则整机均不拉起保活。
        w.ka_reg = str(d / "ka_reg")
        w.ka_checked = 0
        with mock.patch.object(w, "ka_groups", return_value=[123]), mock.patch.object(w, "ka_stop", return_value=None) as ks:
            w.keepalive(False)
            ks.assert_called_once()
        w.ka_checked = 0
        w.ka_idle = 5
        with mock.patch.object(w, "ka_groups", return_value=None), mock.patch.object(w, "ka_others", return_value=[]), \
                mock.patch.object(w, "ka", return_value=mock.Mock(returncode=0)) as ka_start, mock.patch.object(w, "ka_mark"):
            w.keepalive(False)
            ka_start.assert_called_once_with("start", [1])
            self.assertIn("外部", w.ka_why or "")
        w.ka_checked = 0
        w.ka_idle = 5
        w.other["unacct"]["GPU-wsl-1"] = {"mb": 6144.0, "deduct": 6144.0, "util": 30.0, "busy": True, "why": "外部（如宿主机）占卡"}
        with mock.patch.object(w, "ka_groups", return_value=None), mock.patch.object(w, "ka_others", return_value=[]), \
                mock.patch.object(w, "ka") as ka_start2:
            w.keepalive(False)
            ka_start2.assert_not_called()
            self.assertIn("外部", w.ka_why or "")
        w.other["unacct"].pop("GPU-wsl-1", None)

    def test_gpu_procs_query_failure_does_not_trigger_unacct_or_void(self):
        """回归（Codex 审查）：compute-apps 查询超时/失败时，绝不把我方在跑任务显存误判为外部占卡，也不作废独占实验。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            m, w, dr = self._mk_worker(d)
            now = time.time()
            # 我方正在跑一个独占 GPU 实验，卡总显存已用 6 GiB
            ex_j = {
                "key": "ex1", "kind": "queue", "project": "proj-a", "name": "ex_job",
                "root": str(dr / "projects/proj-a/ex"), "queue": "jobs.txt", "pid": os.getpid(),
                "gpus": ["GPU-wsl-0"], "ngpu": 1, "excl": "gpu", "t0": now - 120,
                "est": {"vram": 6.0, "ram": 1.0, "cpus": 1}, "acct": {"vram": 6144.0, "ram": 1.0, "cpu": 1},
                "use": {}, "stop": None,
            }
            w.running["ex1"] = ex_j
            meas_mod = m.Worker.sample.__globals__["_M"]
            with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-wsl-0:18432:24576:80"}):
                os.environ.pop("LABMON_GPU_APPS", None)
                # 连续两轮模拟 nvidia-smi --query-compute-apps 超时（with_ok 返回 False）
                with mock.patch.object(meas_mod, "gpu_procs", return_value=([], False)), \
                        mock.patch.object(w, "void_job") as vj:
                    w.sample([])
                    w.sample([])
                    self.assertFalse(w.info["gpus"][0].get("unacct_busy"))
                    self.assertEqual(w.info["gpus"][0]["unacct_kind"], "unavailable")
                    self.assertFalse(ex_j.get("void_n"))
                    vj.assert_not_called()

            # smi() 本身在 returncode != 0 或超时时返回 ([], False)
            bad_proc = mock.Mock(returncode=1, stdout="", stderr="NVML timeout")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LABMON_GPUS", None)
                os.environ.pop("LABMON_GPU_APPS", None)
                with mock.patch.object(m.osutil, "run_bounded", return_value=bad_proc):
                    self.assertEqual(m.gpu_procs(with_ok=True), ([], False))

    def test_ext_gpu_takes_precedence_over_ram_and_cpu_barrier(self):
        """回归（Codex 审查）：外部占卡暂停与内存/CPU 紧缺叠加时，仍返回 ext_gpu（bar=False），绝不成屏障挡住纯 CPU 任务。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            m, w, _ = self._mk_worker(d)
            now = time.time()
            with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-wsl-0:18432:24576:30"}):
                w.sample([])
                S = w.snapshot({})
                # 容器内存上限 40 GiB / 配额 8 核（1 卡预留 2 核），在跑任务占 30 GiB 与 5 核：
                # GPU 请求（12 GiB / 4 核）不触发 nofit，但同时缺内存与 CPU；纯 CPU 请求（1 GiB / 1 核）资源刚好够
                S["room"], S["margin"], S["limit"] = 40.0, 2.0, 40.0
                S["cpu_cap"], S["cpu_room"] = 8, 8.0
                S["jobs"] = [{"key": "run0", "project": "proj-x", "name": "busy_cpu", "t0": now - 60, "t1": now + 600,
                              "gpus": [], "vram": {}, "ram": 30.0, "cpu": 5.0, "excl": None, "tag": None, "hold": False, "ngpu": 0, "use": {}, "cards": 0.0}]

                req_gpu = {"key": "k_gpu", "kind": "queue", "project": "proj-a", "name": "gpu_big_ram", "ngpu": 1, "allowed": None,
                           "excl": None, "vram": 4.0, "src": "提示值", "ram": 12.0, "ram_src": "提示值",
                           "cpus": 4, "cpu_src": "提示值", "tag": None, "hold": False, "dur": 20.0}
                pick, why, bar = m.place(req_gpu, S, now)
                self.assertIsNone(pick)
                self.assertFalse(bar)
                self.assertEqual(S["code"], "ext_gpu")
                self.assertIn("外部（如宿主机）占卡", why)

                # 等满 wait_cap（>30 分钟）后走 admit()，排在后面的 1 GiB / 1 核纯 CPU 任务绝不被挡住
                req_cpu = {"key": "k_cpu", "kind": "queue", "project": "proj-b", "name": "cpu_small", "ngpu": 0, "allowed": None,
                           "excl": None, "vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                           "cpus": 1, "cpu_src": "提示值", "tag": None, "hold": False, "dur": 5.0}
                reqs = [
                    dict(req_gpu, since=now - 3600, charge=0.5),
                    dict(req_cpu, since=now - 60, charge=0.0),
                ]
                launched = []

                def do_place(r):
                    cs, why_, bar_ = m.place(r, S, now)
                    if cs is not None:
                        launched.append(r["name"])
                        return None
                    return why_, bar_

                waits = m.admit(reqs, set(), m.POLICY, {}, now, do_place, shadow=lambda r: None)
                self.assertEqual(launched, ["cpu_small"])
                self.assertEqual(len(waits), 1)
                self.assertEqual(waits[0][0]["name"], "gpu_big_ram")
                self.assertFalse((waits[0][2] or {}).get("barrier"))


class Wsl2BackendIntegrationTest(SmallTest):
    """看板后端集成：worker_env、_to_worker、exthost、api.check/status、collect._hosts 与 gpu_idle 豁免。"""

    def test_worker_env_and_to_worker_allow_shared_gpu(self):
        from labmon import caps as CP
        h_off = {"id": "wsl-1", "standalone": True, "data_root": "~/.local/share/labmon/work", "allow_shared_gpu": False}
        h_on = {**h_off, "allow_shared_gpu": True}
        self.assertNotIn("LABMON_ALLOW_SHARED_GPU", CP.host_env_sh(h_off))
        self.assertIn("LABMON_ALLOW_SHARED_GPU=1", CP.host_env_sh(h_on))

        with tempfile.TemporaryDirectory() as td:
            hosts_f = Path(td) / "hosts.toml"
            hosts_f.write_text('[[hosts]]\nid = "wsl-1"\nssh = "u@203.0.113.20"\nstandalone = true\nallow_shared_gpu = true\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(td) / "st"), "LABMON_HOSTS": str(hosts_f)}):
                _, for_host = O._to_worker([], time.time(), {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
                out_on = for_host(h_on)
                out_off = for_host(h_off)
                self.assertTrue(out_on["sched.json"]["allow_shared_gpu"])
                self.assertFalse(out_off["sched.json"]["allow_shared_gpu"])
                # 非独立主机未显式配置时不平白追加 allow_shared_gpu 键
                out_cluster = for_host({"id": "srv-a", "ssh": "u@192.0.2.1"})
                self.assertNotIn("allow_shared_gpu", out_cluster["sched.json"])

    def test_collect_unacct_passthrough_and_gpu_idle_exemption(self):
        """collect._hosts 将 worker 的 unacct_mb/unacct_paused 合并到项目快照，且全卡外部占卡暂停不触发 gpu_idle。"""
        now = time.time()
        cfg = {
            "id": "proj-w", "title": "W",
            "hosts": [{"id": "wsl-1", "label": "WSL2", "ssh": "", "returned": None, "mounts": [], "checks": []}],
            "queues": [],
            "alerts": {"gpu_idle_util": 5.0, "gpu_idle_min": 15, "stale_min": 5, "log_silent_min": 0},
        }
        probe = {"t": now, "gpu": [{"index": 0, "name": "RTX 4090", "util": 0, "mem_used": 6144, "mem_total": 24576}],
                 "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": []}
        glob_snap = {"hosts": [{
            "id": "wsl-1", "worker_up": True,
            "status": {
                "info": {"gpus": [{"i": 0, "uuid": "GPU-wsl-0", "used": 6144, "total": 24576, "util": 0,
                                   "unacct_mb": 6144.0, "unacct_busy": True, "unacct_why": "外部未归因显存 6.0 GiB（≥ 1.5 GiB）"}]},
                "room": {"gpus": {"GPU-wsl-0": 18432.0}, "unacct": ["GPU-wsl-0"]},
                "running": [], "waiting": [], "keepalive": {},
            },
        }]}
        snap = {"hosts": [], "lanes": [{"id": "q1", "host": "wsl-1", "label": "q1", "unfinished": 2, "no_gpu": 0,
                                        "waiting": "外部（如宿主机）占卡暂停放行"}], "jobs": [], "alerts": []}
        # 连续 20 分钟 util=0 的历史
        hist = [{"t": now - 1200 + k * 60, "host": "wsl-1", "ok": True, "util": [0], "busy": [0]} for k in range(20)]
        state: dict = {}
        with tempfile.TemporaryDirectory() as td:
            C._hosts(cfg, {"wsl-1": (probe, None)}, False, glob_snap, snap, state, hist, Path(td), now)
            hd = snap["hosts"][0]
            self.assertEqual(hd["gpus"][0]["unacct_mb"], 6144.0)
            self.assertTrue(hd["gpus"][0]["unacct_paused"])

            # 外部占卡暂停时绝不报 gpu_idle
            C._host_alerts(cfg, snap, state, hist, glob_snap, now)
            self.assertFalse(any(a["key"].startswith("gpu_idle:") for a in snap["alerts"]))

            # 解除外部占卡后，同样的 20 分钟 util=0 照常报 gpu_idle
            hd["gpus"][0].pop("unacct_paused", None)
            C._host_alerts(cfg, snap, state, hist, glob_snap, now)
            self.assertTrue(any(a["key"].startswith("gpu_idle:") for a in snap["alerts"]))

    def test_api_status_shows_unacct_lines(self):
        with tempfile.TemporaryDirectory() as td:
            st_root = Path(td) / "state"
            hosts_f = Path(td) / "hosts.toml"
            hosts_f.write_text("", encoding="utf-8")
            now = time.time()
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(st_root), "LABMON_HOSTS": str(hosts_f)}):
                out_dir = PJ.out_dir("proj-w")
                out_dir.mkdir(parents=True, exist_ok=True)
                snap = {
                    "id": "proj-w", "title": "W", "generated": now, "thresholds": {"stale_s": 600},
                    "hosts": [{"id": "wsl-1", "label": "WSL2", "ok": True,
                               "gpus": [{"index": 0, "util": 0, "mem_used": 6144, "mem_total": 24576}]}],
                    "lanes": [], "jobs": [], "alerts": [], "groups": [],
                }
                (out_dir / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
                glob = {"hosts": [{
                    "id": "wsl-1", "worker_up": True,
                    "status": {
                        "info": {"gpus": [{"i": 0, "uuid": "GPU-wsl-0", "used": 6144, "total": 24576, "util": 0,
                                           "unacct_mb": 6144.0, "unacct_busy": True, "unacct_why": "外部未归因显存 6.0 GiB（≥ 1.5 GiB）"}]},
                        "room": {"gpus": {"GPU-wsl-0": 18432.0}, "unacct": ["GPU-wsl-0"]},
                        "running": [], "waiting": [], "keepalive": {},
                    },
                }]}
                r = A.status("proj-w", glob=glob, now=now)
                self.assertEqual(r["rc"], 0)
                self.assertIn("默认整卡暂停放新任务", r["out"])


class WslExternalHostTest(LargeTest):
    REQUIRES = frozenset({"ssh-keygen"})

    def test_exthost_allow_shared_gpu_and_wsl_mnt_warnings(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("新增外部主机需要 ssh-keygen")
        with tempfile.TemporaryDirectory() as td:
            st_root = Path(td) / "state"
            sec_root = Path(td) / "secrets"
            hosts_f = Path(td) / "hosts.toml"
            hosts_f.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(st_root), "LABMON_SECRETS": str(sec_root), "LABMON_HOSTS": str(hosts_f)}):
                add_account("boss", "admin", "init")
                who = U.Ident(name="boss", role="admin", scopes=frozenset({"admin"}), via="session", key="k")
                # 校验非法布尔值被拒
                with self.assertRaises(U.Denied):
                    EH.add_external({"id": "wsl-bad", "ssh": "u@203.0.113.21", "allow_shared_gpu": "yes"}, who)

                # 新增外部机带 allow_shared_gpu = True 及 /mnt/c 路径
                res = EH.add_external({
                    "id": "wsl-home", "label": "WSL2 本机", "ssh": "u@203.0.113.22",
                    "platform_kind": "none", "data_root": "/mnt/c/labmon/work", "allow_shared_gpu": True,
                }, who)
                self.assertTrue(res["host"]["allow_shared_gpu"])

                # api.hosts 透出 allow_shared_gpu
                hl = A.hosts()["hosts"]
                self.assertTrue(next(x for x in hl if x["id"] == "wsl-home")["allow_shared_gpu"])

                # test_external 在 WSL2 + /mnt/c 下返回 9p 性能提醒但不阻断 ok
                fake_info = {"os": "Linux", "release": "5.15-microsoft-standard-WSL2", "arch": "x86_64",
                             "is_wsl": True, "py": "3.11.0", "gpus": ["RTX 4090, 24576 MiB"],
                             "data_root": "/mnt/c/labmon/work", "free_gb": 120.0, "writable": True}
                fake_run = mock.Mock(returncode=0, stdout=json.dumps(fake_info) + "\n", stderr="")
                with mock.patch.object(EH.lan, "ssh_run", return_value=fake_run):
                    tr = EH.test_external("wsl-home", who)
                self.assertTrue(tr["ok"])
                self.assertIn("ext4", tr["msg"])
                self.assertIn("warn", tr)

                # labmon check 对独立机 /mnt/c 发出 9p 警告
                chk = A.check("proj-w", 'id = "proj-w"\ntitle = "W"\n[[hosts]]\nid = "wsl-home"\n')
                self.assertTrue(any("9p" in ln or "ext4" in ln for ln in chk["after"]))

                # edit_external 关闭 allow_shared_gpu
                res2 = EH.edit_external("wsl-home", {"allow_shared_gpu": False}, who)
                self.assertFalse(res2["host"]["allow_shared_gpu"])


if __name__ == "__main__":
    unittest.main()
