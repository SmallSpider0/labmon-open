"""labmon wait --job（#135）：等某个任务跑完。判定在看板那边（waits.py：读项目快照、全局快照与工作台存的用量记录，不连服务器）；
命令行经 POST /api/wait 问（#162），CmdWaitJobTest 起一个临时看板服务。

    python -m unittest tests.test_wait_job -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, isolated, kill_procs, make_queue, queue_procs, register, write_config  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402

from labmon import __main__ as M  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import waits as W  # noqa: E402
from labmon.config import load  # noqa: E402
from labmon.state import save_json, state_dir  # noqa: E402
from labmon import store as DB  # noqa: E402


def lane(lid, host, **kw):
    return {"id": lid, "label": f"车道 {lid}", "host": host, "state_dir": f"/r/{lid}/state", "logs_dir": f"/r/{lid}/logs", **kw}


def job(name, lid, status, **kw):
    return {"id": name, "lane": lid, "status": status, **kw}


def psnap(jobs, lanes, gen=None, **kw):
    return {"id": "p1", "generated": gen or time.time(), "alerts": [], "hosts": [{"id": "29", "label": "29（A6000）"}, {"id": "27", "label": "27"}],
            "lanes": lanes, "jobs": jobs, **kw}


class JobStateTest(SmallTest):
    """job_state：按名字认快照里的任务（几条车道、几台主机都有同名的时还会跑的优先），不会再跑的认定，结果与位置一句话，快照里没有的看用量记录。"""

    def test_unassigned_attempt_does_not_inherit_history(self):
        snap = {"jobs": [dict(id="example", attempt_id="new", status="queued")]}
        old = [("demo", dict(attempt_id="old", st="failed", s=1, t=2))]
        self.assertEqual(W.job_state(snap, "example", old)["st"], "queued")
        self.assertEqual(W.job_state(None, "example", old, attempt_id="new")["st"], "unknown")
        self.assertEqual(W.job_state(None, "example", old, attempt_id="old")["st"], "failed")

    def test_states(self):
        lanes = [lane("a", "29"), lane("b", "27", dep="failed", waiting="等的 x 跑失败了"), lane("c", "27", returned=1793776000)]
        now = time.time()
        js = W.job_state
        # 在跑
        s = js(psnap([job("x", "a", "running", eta_ts=now + 3600)], lanes), "x", [])
        self.assertEqual(s["st"], "running")
        self.assertIn("29（A6000） 车道 a", s["text"])
        # 一台跑完了、另一台的清单里还排着：还会跑的优先（worker 依赖判定同一口径）
        s = js(psnap([job("x", "a", "done", end_ts=now - 60), job("x", "c", "queued"), job("x", "a", "queued", plan_start_ts=now + 600)], lanes), "x", [])
        self.assertEqual(s["st"], "queued")
        self.assertIn("车道 a 排队，预计", s["text"])
        # 排着但卡在依赖上、或主机已归还：不会再跑
        s = js(psnap([job("y", "b", "queued")], lanes), "y", [])
        self.assertEqual(s["st"], "blocked")
        self.assertIn("卡在依赖上：等的 x 跑失败了", s["text"])
        s = js(psnap([job("y", "c", "queued")], lanes), "y", [])
        self.assertEqual(s["st"], "blocked")
        self.assertIn("已归还", s["text"])
        # 跑完：取最晚结束的那条，带日志位置；失败的写要删的 .failed
        s = js(psnap([job("z", "a", "failed", end_ts=now - 7200), job("z", "b", "done", end_ts=now - 60, actual_min=90)], lanes), "z", [])
        self.assertEqual(s["st"], "done")
        self.assertIn("用时 1.5 小时", s["text"])
        self.assertIn("日志 27:/r/b/logs/z.log", s["text"])
        s = js(psnap([job("z", "a", "failed", end_ts=now - 60, killed=137)], lanes), "z", [])
        self.assertEqual(s["st"], "failed")
        self.assertIn("被信号终止（退出码 137）", s["text"])
        self.assertIn("要重跑请执行 labmon queue retry 29 <清单> --project p1 --job z", s["text"])
        # 快照里没有（车道收起了）：用量记录里最后一次，停下重排的不算
        rows = [("29", {"n": "w", "p": "p1", "st": "failed", "s": now - 9000, "t": now - 8000, "root": "/r", "queue": "q.txt"}),
                ("27", {"n": "w", "p": "p1", "st": "done", "s": now - 4000, "t": now - 3000, "root": "/r", "queue": "q.txt"}),
                ("27", {"n": "w", "p": "p1", "st": "stop", "s": now - 100, "t": now - 50, "root": "/r", "queue": "q.txt"})]
        s = js(psnap([], lanes), "w", rows)
        self.assertEqual(s["st"], "done")
        self.assertIn("27 上 /r 的 q.txt", s["text"])
        self.assertEqual(js(psnap([], lanes), "v", [])["st"], "missing")
        self.assertEqual(js(None, "v", [])["st"], "missing")

    def test_parallel_lane_blocks_only_own_row(self):
        # 并行清单（#147）：窗口里一行的依赖等不来，别的行照跑：只有那一行判成不会再跑
        js = W.job_state
        lanes = [lane("p", "29", par=2, dep="failed", waiting="等的 x 跑失败了", bad={"y": "等的 x 跑失败了"})]
        self.assertEqual(js(psnap([job("y", "p", "queued"), job("z", "p", "queued")], lanes), "y", [])["st"], "blocked")
        self.assertEqual(js(psnap([job("y", "p", "queued"), job("z", "p", "queued")], lanes), "z", [])["st"], "queued")
        # #334：par=3 并行窗口被 cycle 死锁占满时，窗口外排队任务 u1 也判为 blocked
        lanes_dead = [lane("p3", "29", par=3, dep="cycle", win_deadlock=True, waiting="依赖成环：窗口内任务均在等窗口外靠后的任务",
                           bad={"j1": "死锁", "j2": "死锁", "j3": "死锁"})]
        st_u1 = js(psnap([job("j1", "p3", "queued"), job("u1", "p3", "queued")], lanes_dead), "u1", [])
        self.assertEqual(st_u1["st"], "blocked")
        self.assertIn("并行窗口已死锁", st_u1["text"])
        lanes_dead[0].pop("win_deadlock")
        self.assertEqual(js(psnap([job("u1", "p3", "queued")], lanes_dead), "u1", [])["st"], "queued")

    def test_job_key(self):
        self.assertEqual(W.job_key("x", "p1"), ("p1", "x"))
        self.assertEqual(W.job_key("p2/x", "p1"), ("p2", "x"))


class _Base:
    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS)
        (self.d / "m.toml").write_text('id = "p1"\n')
        self.cfg, self.out = load(self.d / "m.toml"), self.d / "p1"
        self.out.mkdir()
        self.ov = self.d / "ov.json"
        save_json(self.ov, {"wake": []})

    def put(self, jobs, gen=None, **kw):
        save_json(self.out / "snapshot.json", psnap(jobs, [lane("a", "29")], gen, **kw))


class JobWatchTest(_Base, MediumTest):
    def test_shared_snapshot(self):
        watch = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        sf = self.d / "w.json"
        path = self.out / "snapshot.json"
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            for status in ("queued", "running"):
                self.put([job("x", "a", status)])
                raw = path.read_text(encoding="utf-8")
                for _ in range(2):
                    W.wait_check(self.cfg, self.out, sf, self.ov)
                    self.assertEqual(watch.check()[("p1", "x")]["st"], status)
                self.assertEqual(loads.call_args_list.count(mock.call(raw)), 1)
            self.assertEqual(loads.call_args_list.count(mock.call(self.ov.read_text(encoding="utf-8"))), 1)

    def test_viewer_overlay(self):
        from labmon import colabpool as CLP
        self.put([job("x", "a", "queued")])
        path = self.out / "snapshot.json"
        original = json.loads(path.read_text(encoding="utf-8"))

        def overlay(pid, *, viewer_pools):
            if viewer_pools:
                return [lane("a", "virtual")], [job("private", "a", "running")], {}
            return [], [], {}

        with mock.patch.object(CLP, "user_pool_ids", side_effect=lambda v: {"pool"} if v == "u1" else set()), \
                mock.patch.object(CLP, "waits_project_snapshot_overlay", side_effect=overlay):
            for viewer, expected in (("u1", "private"), ("u2", "x")):
                watch = W.JobWatch(self.cfg, self.out, ["x"], self.ov, viewer=viewer)
                snap, _ = watch._snap("p1")
                self.assertEqual([j["id"] for j in snap["jobs"]], [expected])
                snap["jobs"][0]["status"] = "failed"
                self.assertEqual(W.cached_json(path), original)

    def test_attempt_survives_snapshot_gap_and_old_terminal(self):
        t = time.time()
        base = dict(p="p1", n="x", root="/example", queue="q", s=t - 20, t=t, st="done")
        DB.keep_usage("example", [base, dict(base, s=t - 10, attempt_id="old", st="failed")], t=t, keep_s=None)
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        key = ("p1", "x")
        for status in ("queued", "allocating", "running", "unknown"):
            self.put([job("x", "a", status, attempt_id="new")])
            self.assertFalse(w.check()[key]["final"])
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov).restore(json.loads(json.dumps(w.state())))
        for i in range(3):
            self.put([job("x", "a", "done", attempt_id="old")], gen=t + i)
            self.assertEqual(w.check()[key]["st"], "unknown")
        DB.keep_usage("example", [dict(base, s=t, t=t + 1, attempt_id="new")], t=t, keep_s=None)
        self.put([])
        result = w.check()[key]
        self.assertEqual((result["st"], result["final"]), ("done", True))

    def test_seen_running_then_done_is_immediate(self):
        self.put([job("x", "a", "running")])
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        self.assertEqual(w.check()[("p1", "x")]["final"], False)
        self.put([job("x", "a", "done", end_ts=time.time())])
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("done", True))

    def test_already_ended_or_missing_needs_two_fresh_snapshots(self):
        # 一开始就是跑完、找不到的：开始等之前写的快照不算，再要连着两份开始等之后写的才报（刚加的行、刚删掉 .done 的不被旧快照骗）
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() - 30)
        w = W.JobWatch(self.cfg, self.out, ["x", "nope"], self.ov)
        st = w.check()
        self.assertEqual([(s["st"], s["final"]) for s in st.values()], [("done", False), ("missing", False)])
        self.assertTrue(st[("p1", "x")]["text"].startswith("还在确认"))
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() + 1)
        self.assertEqual([s["final"] for s in w.check().values()], [False, False])
        self.assertEqual([s["final"] for s in w.check().values()], [False, False])      # 同一份快照读两遍只算一份
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() + 2, lan={"ok": False})
        self.assertEqual([s["final"] for s in w.check().values()], [False, False])      # 本机不在内网：数据是离开前的，不算
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() + 3)
        self.assertEqual([(s["st"], s["final"]) for s in w.check().values()], [("done", True), ("missing", True)])

    def test_stale_lane_not_evidence(self):
        # 主机探针失败、车道沿用上一次的数据（stale）：快照照样写新的 generated，但那份不算确认（Codex 审 #138）
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() - 30)
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        w.check()
        for i in (1, 2, 3):
            save_json(self.out / "snapshot.json", psnap([job("x", "a", "done", end_ts=time.time() - 60)], [lane("a", "29", stale=True)], time.time() + i))
            self.assertFalse(w.check()[("p1", "x")]["final"])

    def test_old_usage_rows_ignored(self):
        # 用量记录兜底只看近 30 天（不裁剪写入历史老行，查询时仍按近 30 天过滤）
        now = time.time()
        DB.keep_usage("29", [{"t": now - 40 * 86400, "s": now - 41 * 86400, "n": "old", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], keep_s=None, t=now)
        self.put([], gen=now + 1)
        w = W.JobWatch(self.cfg, self.out, ["old"], self.ov)
        self.assertEqual(w.check()[("p1", "old")]["st"], "missing")

    def test_seen_queued_ignores_older_usage_rows(self):
        """#614：等的过程中见过它排队，之后车道一度不在快照里（登记搬家那一轮）：用量记录里早于那份快照结束的同名任务（前一日另一台的失败）
        不是这一次的结果，不当场报失败；车道回来照样排队。真在那之后跑完的记录照算。见过它的时刻随 state() 带回。"""
        now = time.time()
        hid = "27"
        DB.keep_usage(hid, [{"t": now - 86400, "s": now - 90000, "n": "x", "p": "p1", "root": "/r", "queue": "q.txt", "st": "failed"}], t=now, keep_s=None)
        self.put([job("x", "a", "queued")], gen=now + 1)
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        self.assertEqual(w.check()[("p1", "x")]["st"], "queued")
        self.put([], gen=now + 2)                                           # 车道这一轮不在快照里
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("missing", False))
        w2 = W.JobWatch(self.cfg, self.out, ["x"], self.ov).restore(json.loads(json.dumps(w.state())))
        self.assertEqual(w2.check()[("p1", "x")]["st"], "missing")          # 带回的状态照样认
        self.put([job("x", "a", "queued")], gen=now + 3)
        self.assertEqual(w2.check()[("p1", "x")]["st"], "queued")
        DB.keep_usage(hid, [{"t": now + 4, "s": now + 3.5, "n": "x", "p": "p1", "root": "/r", "queue": "q.txt", "st": "failed"}], t=now, keep_s=None)   # 之后真跑完了（车道又收起）：照算
        self.put([], gen=now + 5)
        st = w2.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("failed", True))

    def test_stale_lane_does_not_raise_seen_bound(self):
        """#614（Codex 审）：探针失败时车道沿用上一次的数据（stale），快照时刻却是新的：拿它推进“见过在跑”的时刻，
        会把真在那之后结束的记录挡掉。stale 的那轮不推进；之后车道收起，结束记录照算。"""
        now = time.time()
        save_json(self.out / "snapshot.json", psnap([job("x", "a", "running")], [lane("a", "29")], now + 1))
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        self.assertEqual(w.check()[("p1", "x")]["st"], "running")
        save_json(self.out / "snapshot.json", psnap([job("x", "a", "running")], [lane("a", "29", stale=True)], now + 10))   # 断连：旧数据
        self.assertEqual(w.check()[("p1", "x")]["st"], "running")
        hid = "29"
        DB.keep_usage(hid, [{"t": now + 5, "s": now, "n": "x", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], t=now, keep_s=None)   # 断连期间跑完了
        self.put([], gen=now + 20)                                         # 恢复连接时车道已收起
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("done", True))

    def test_seen_bound_allows_end_before_generated(self):
        """#614（Codex 复审）：generated 是整轮采集结束时刻（等所有主机探完才 build），用量记录的 t 是那台容器的时钟：
        探针读到在跑之后、这一轮 build 之前就跑完的（或容器时钟慢几分钟），结束时刻早于 generated，照算这次的结果。"""
        now = time.time()
        self.put([job("x", "a", "running")], gen=now + 100)
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        self.assertEqual(w.check()[("p1", "x")]["st"], "running")
        hid = "29"
        DB.keep_usage(hid, [{"t": now + 95, "s": now, "n": "x", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], t=now, keep_s=None)
        self.put([], gen=now + 160)                                        # 下一轮车道已收起
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("done", True))

    def test_other_project_collector_stale(self):
        # 等别的项目的任务：那个项目的采集停了（快照太旧、没有快照）要报 collector_stale:<项目>，不无限等（Codex 审 #138）
        self.put([])
        other = self.d / "o"
        other.mkdir()
        register(write_config(other, self.d / "q9", self.d / "p9"))               # 别的项目按看板上的登记找，快照在登记的输出目录里（#161）
        save_json(PJ.out_dir("p9") / "snapshot.json", psnap([job("y", "a", "running")], [lane("a", "29")], time.time() - 3600) | {"id": "p9"})
        w = W.JobWatch(self.cfg, self.out, ["p9/y"], self.ov)
        raw = (PJ.out_dir("p9") / "snapshot.json").read_text(encoding="utf-8")
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            w.check()
            w.check()
            self.assertEqual(loads.call_args_list.count(mock.call(raw)), 1)
        self.assertIn("collector_stale:p9", w.stale)
        self.assertIn("p9", W.wait_check(self.cfg, self.out, self.d / "w.json", self.ov, w.stale)["collector_stale:p9"])

    def test_new_line_appears_before_confirmed(self):
        # 刚往清单里加的行：上一份快照里没有，下一轮出现了就接着等，不报找不到
        self.put([], gen=time.time() - 30)
        w = W.JobWatch(self.cfg, self.out, ["x"], self.ov)
        self.assertEqual(w.check()[("p1", "x")]["st"], "missing")
        self.put([job("x", "a", "queued")], gen=time.time() + 1)
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("queued", False))

    def test_voided_and_cross_project(self):
        # 作废：开始等之后新出现的 void:（overview._voided 带 job）才算；别的项目读它自己的快照；不在看板上的项目当场报
        self.put([job("x", "a", "running")])
        old = O._voided([{"id": "29", "label": "29", "status": {"voided": [{"t": 1, "name": "x", "project": "p1", "why": "旧的", "how": "void"}]}}], 2)
        unrelated = {"key": "void:private", "job": ["private", "secret"], "msg": "别人项目"}
        save_json(self.ov, {"wake": [*old, unrelated]})
        other = self.d / "o"
        other.mkdir()
        register(write_config(other, self.d / "q9", self.d / "p9"))
        save_json(PJ.out_dir("p9") / "snapshot.json", psnap([job("y", "a", "done", end_ts=time.time())], [lane("a", "29")]) | {"id": "p9"})
        w = W.JobWatch(self.cfg, self.out, ["x", "p9/y", "zz/q"], self.ov)
        st = w.check()
        self.assertEqual(st[("p1", "x")]["st"], "running")                    # 开始等之前的作废不算
        self.assertEqual(w.state()["voids0"], [old[0]["key"]])
        self.assertEqual(st[("p9", "y")]["st"], "done")
        self.assertEqual((st[("zz", "q")]["st"], st[("zz", "q")]["final"]), ("missing", True))
        self.assertEqual(st[("zz", "q")]["text"], "看板上没有项目 zz")
        new = O._voided([{"id": "29", "label": "29（A6000）", "status": {"voided": [{"t": time.time(), "name": "x", "project": "p1", "why": "卡上来了别的进程", "how": "void"}]}}], time.time())
        save_json(self.ov, {"wake": old + new})
        st = w.check()[("p1", "x")]
        self.assertEqual((st["st"], st["final"]), ("voided", True))
        self.assertIn("卡上来了别的进程", st["text"])
        self.assertEqual(w.void_keys, {new[0]["key"]})

    def test_cycle_wake_cross_lane_and_dedup(self):
        # #334：上游车道（含 par=3 窗口死锁）出现 cycle 时，经 overview._cycle_wakes 与 waits.wait_check
        # 主动唤醒 labmon wait（即使只盯住下游车道末尾任务），且 overview.wake 与项目快照 dep:...:cycle 严格去重只唤醒一次
        hosts = [{
            "id": "29", "label": "29（A6000）", "worker_up": True,
            "status": {"waiting": [
                {"project": "p1", "root": "/r/p1", "queue": "up.txt", "name": "J1", "dep": "cycle", "win_deadlock": True, "why": "窗口内任务均在等窗口外靠后的任务"},
                {"project": "p1", "root": "/r/p1", "queue": "up.txt", "name": "J2", "dep": "cycle", "win_deadlock": True, "why": "窗口内任务均在等窗口外靠后的任务"},
                {"project": "p1", "root": "/r/p1", "queue": "up.txt", "name": "J3", "dep": "cycle", "win_deadlock": True, "why": "窗口内任务均在等窗口外靠后的任务"},
            ]},
        }]
        wakes = O._cycle_wakes(hosts)
        self.assertEqual(len(wakes), 1)
        up_wake = next(w for w in wakes if "up.txt" in w["msg"])
        self.assertEqual(up_wake["projects"], ["p1"])
        self.assertNotIn("host", up_wake)
        self.assertIn("J1、J2、J3", up_wake["msg"])

        # 项目快照只包含下游车道末尾任务 tail_job（正常 queued），但 overview.wake 含上游死锁 -> 立刻唤醒一次，第二轮不重复
        save_json(self.ov, {"wake": [up_wake]})
        save_json(self.out / "snapshot.json", psnap([job("tail_job", "down", "queued")], [lane("down", "27")]))
        sf = self.d / "w.json"
        first = W.wait_check(self.cfg, self.out, sf, self.ov)
        self.assertEqual(list(first.keys()), [up_wake["key"]])
        # 随后项目快照也采到了上游车道的 dep=cycle 与 dep:up:J1:cycle -> 同键去重，不二次唤醒
        up_lane = lane("up", "29", root="/r/p1", queue="up.txt", par=3, dep="cycle", head="J1",
                       win_deadlock=True, waiting="窗口内任务均在等窗口外靠后的任务", bad={"J1": "x", "J2": "x", "J3": "x"})
        save_json(self.out / "snapshot.json", psnap(
            [job("tail_job", "down", "queued")],
            [lane("down", "27"), up_lane],
            alerts=[{"key": "dep:up:J1:cycle", "to": "agent", "msg": "29 车道 up 卡在依赖上"}],
        ))
        second = W.wait_check(self.cfg, self.out, sf, self.ov)
        self.assertEqual(second, {})

        # 跨项目 wait --job p9/tail 时，若 p9 快照某车道出现 dep == "cycle"，JobWatch._snap 一并纳入唤醒
        other = self.d / "o_cyc"
        other.mkdir()
        register(write_config(other, self.d / "q9c", self.d / "p9c"))
        p9_up = lane("u9", "29", root="/r/p9", queue="q.txt", dep="cycle", head="B", waiting="B 等 A，A 排在 B 后面")
        save_json(PJ.out_dir("p9c") / "snapshot.json",
                  psnap([job("tail", "d9", "queued")], [lane("d9", "27"), p9_up]) | {"id": "p9c"})
        w = W.JobWatch(self.cfg, self.out, ["p9c/tail"], self.ov)
        w.check()
        self.assertTrue(any(k.startswith("cycle:29:/r/p9/q.txt:") for k in w.stale), w.stale)


class CmdWaitJobTest(_Base, LargeTest):
    """cmd_wait 带 jobs（经临时看板服务的 /api/wait，#162）：告警照常唤醒（退出 1，另列还在等的任务）；任务都有结果时退出，全成功 0、其余 4；
    等的任务的 void: 只在任务那段写；等的任务的确认状态（watch）每轮带回看板。"""

    def setUp(self):
        super().setUp()
        register(self.d / "m.toml")
        self.out = PJ.out_dir("p1")
        self.out.mkdir(parents=True, exist_ok=True)
        board(self)

    def run_wait(self, jobs, steps):
        """steps：每轮问下来没有消息、命令行 sleep 时依次调一个，改快照或全局快照。看板那边不挂（HOLD_MAX 换成 0）。"""
        it = iter(steps)
        buf = io.StringIO()
        cli_time = mock.Mock(wraps=time)
        cli_time.sleep.side_effect = lambda s: next(it)()
        with mock.patch.object(M, "HOLD_MAX", 0), mock.patch.object(M, "time", cli_time), contextlib.redirect_stdout(buf):
            rc = M.cmd_wait(str(self.d / "m.toml"), jobs)
        return rc, buf.getvalue()

    def test_confirm_state_carried_across_requests(self):
        # 开始等之前就跑完的：要两份开始等之后写的快照；“见过几份”在命令行带回的 watch 里，看板不记会话（#162）
        self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=time.time() - 30)
        gens = iter([time.time() + 1, time.time() + 2])
        rc, text = self.run_wait(["x"], [lambda: self.put([job("x", "a", "done", end_ts=time.time() - 60)], gen=next(gens))] * 2)
        self.assertEqual(rc, 0)
        self.assertIn("  - x：还在确认", text)
        self.assertIn("等的任务都有结果了：\n  - x：成功", text)

    def test_done_ok_and_failed(self):
        self.put([job("x", "a", "running"), job("y", "a", "queued")])
        rc, text = self.run_wait(["x", "y"], [lambda: self.put([job("x", "a", "done", end_ts=time.time()), job("y", "a", "running")]),
                                          lambda: self.put([job("x", "a", "done", end_ts=time.time()), job("y", "a", "done", end_ts=time.time())])])
        self.assertEqual(rc, 0)
        self.assertIn("同时等 2 个任务跑完", text)
        self.assertIn("等的任务都有结果了", text)
        self.assertIn("  - y：成功", text)
        self.put([job("x", "a", "running")])
        rc, text = self.run_wait(["x"], [lambda: self.put([job("x", "a", "failed", end_ts=time.time())])])
        self.assertEqual(rc, M.JOB_BAD_RC)
        self.assertIn("  - x：失败", text)

    def test_alert_first_lists_jobs(self):
        self.put([job("x", "a", "running")], alerts=[{"key": "gpu_idle:29", "msg": "GPU 空着"}])
        rc, text = self.run_wait(["x"], [])
        self.assertEqual(rc, 1)
        self.assertIn("[gpu_idle:29] GPU 空着", text)
        self.assertIn("等的任务：\n  - x：在 29（A6000） 车道 a 上跑", text)

    def test_alert_and_done_same_round_returns_1(self):
        # 同一轮既有新告警、任务也都跑完：照旧退出 1（告警已记成报过，退出码不能让人以为不用处理）
        self.put([job("x", "a", "running")])
        rc, text = self.run_wait(["x"], [lambda: self.put([job("x", "a", "done", end_ts=time.time())], alerts=[{"key": "failed:z", "msg": "z 失败"}])])
        self.assertEqual(rc, 1)
        self.assertIn("[failed:z] z 失败", text)
        self.assertIn("等的任务都有结果了", text)

    def test_void_of_watched_job_not_listed_as_alert(self):
        self.put([job("x", "a", "running"), job("y", "a", "queued")])
        new = O._voided([{"id": "29", "label": "29", "status": {"voided": [{"t": time.time(), "name": "x", "project": "p1", "why": "被打扰", "how": "void"}]}}], time.time())

        def void():
            save_json(state_dir() / "snapshot.json", {"wake": new})
        rc, text = self.run_wait(["x", "y"], [void, lambda: self.put([job("x", "a", "queued"), job("y", "a", "done", end_ts=time.time())])])
        self.assertEqual(rc, M.JOB_BAD_RC)
        self.assertNotIn("新告警", text)                                         # 作废只在任务那段写一次，也不先单独唤醒
        self.assertIn("  - x：作废：", text)

    def test_nonblocking_deploy_and_report_notes_end_to_end(self):
        # 真实上游链路：deploy.tell_sessions -> records.tell/told -> overview wake -> waits._wait -> commit_delivery -> __main__._wait_poll
        from labmon import deploy as DP, records as RC
        now = time.time()
        self.put([job("x", "a", "running")])
        DP.tell_sessions("abc1234", ["abc1234 fix: cli"], ["labmon/__main__.py"], restart=False, projects=["p1"])
        RC.tell("p1", "report", "问题报告的修复已部署上线：R-01", t=now - 1, src="部署", quiet=True)
        save_json(state_dir() / "snapshot.json", {"generated": now, "wake": RC.told(now)})
        rc, text = self.run_wait(["x"], [lambda: self.put([job("x", "a", "done", end_ts=time.time())])])
        self.assertEqual(rc, 0)
        self.assertIn("通知 2 条（继续等待）", text)
        self.assertIn("abc1234", text)
        self.assertIn("R-01", text)
        self.assertNotIn("新告警", text)
        self.assertEqual(text.count("page:deploy:p1:"), 1)
        self.assertEqual(text.count("page:report:p1:"), 1)
        st = json.loads(W.state_file(self.out).read_text())
        self.assertTrue(any(k.startswith("page:deploy:p1:") for k in st["reported"]))
        self.assertTrue(any(k.startswith("page:report:p1:") for k in st["reported"]))

    def test_plain_wait_nonblocking_deploy_and_blocking_skill_or_admin(self):
        # 默认全项目 wait：纯信息部署不打断；含 skills/ 的部署与 page:admin 仍立即 exit 1
        from labmon import deploy as DP, records as RC
        now = time.time()
        self.put([job("x", "a", "running")])
        DP.tell_sessions("abc1234", ["abc1234 fix: serve"], ["labmon/serve.py"], restart=True, projects=["p1"])
        save_json(state_dir() / "snapshot.json", {"generated": now, "wake": RC.told(now)})

        def push_skill():
            DP.tell_sessions("def5678", ["def5678 feat: skill"], ["skills/lab-experiments/SKILL.md"], restart=False, projects=["p1"])
            save_json(state_dir() / "snapshot.json", {"generated": time.time(), "wake": RC.told()})

        rc, text = self.run_wait([], [push_skill])
        self.assertEqual(rc, 1)
        self.assertIn("通知 1 条（继续等待）", text)
        self.assertIn("abc1234", text)
        self.assertIn("新告警 1 条", text)
        self.assertIn("def5678", text)
        self.assertNotIn("盯跑的任务仍在排队/运行", text)

        RC.tell("p1", "admin", "请核对队列", t=time.time() + 1, src="管理员（boss）")
        save_json(state_dir() / "snapshot.json", {"generated": time.time() + 2, "wake": RC.told(time.time() + 2)})
        rc2, text2 = self.run_wait([], [])
        self.assertEqual(rc2, 1)
        self.assertIn("page:admin:p1:", text2)

    def test_legacy_tell_without_quiet_flag_compat(self):
        # 兼容升级前未带 quiet 字段的旧 wake：report 与无 skill 部署进 notes；含 skill 部署进 new
        now = time.time()
        sf = self.d / "w_legacy.json"
        wakes = [
            {"key": "page:report:p1:1", "projects": ["p1"], "msg": "部署 10:00：报告已上线"},
            {"key": "page:deploy:p1:2", "projects": ["p1"], "msg": "部署 10:01：看板已部署到 abc1234（已重启看板）"},
            {"key": "page:deploy:p1:3", "projects": ["p1"], "msg": "部署 10:02：看板已部署到 def5678（已更新 skill）"},
            {"key": "page:config:p1:4", "projects": ["p1"], "msg": "看板页面上 10:03：改了配置"},
        ]
        save_json(self.ov, {"generated": now, "wake": wakes})
        self.put([job("x", "a", "running")])
        notes = {}
        new = W.wait_check(self.cfg, self.out, sf, self.ov, out_notes=notes)
        self.assertEqual(set(notes), {"page:report:p1:1", "page:deploy:p1:2"})
        self.assertEqual(set(new), {"page:deploy:p1:3", "page:config:p1:4"})


class CmdWaitClientTest(_Base, LargeTest):
    """已打桩看板调用的命令行用例，仍会经版本与会话识别调用 git 或 ps。"""

    def test_alt_hint_keeps_waiting(self):
        polls = [{"alt_hint": "提示：另有空卡", "board_urls": {}},
                 {"done": True, "board_urls": {}, "jobs": [{"name": "x", "st": "done", "text": "成功"}]}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(str(self.d / "m.toml"), ["x"]), 0)
        self.assertEqual(buf.getvalue().splitlines().count("[labmon] 提示：另有空卡"), 1)
        self.assertNotIn("新告警", buf.getvalue())

    def test_update_resumes_watch_without_replaying_first_poll(self):
        watch = {"t0": 12, "live": ["p1/x"]}
        commit = "b" * 40
        config = str(self.d / "m.toml")
        bin_path = self.d / commit / "bin" / "labmon"
        polls = [{"watch": watch, "commit": commit, "client_status": "outdated", "board_urls": {}, "jobs": [{"name": "x", "text": "运行中"}]},
                 {"done": True, "board_urls": {}, "jobs": [{"name": "x", "st": "done", "text": "完成"}]}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls) as http, \
             mock.patch.object(M.dist, "installed", return_value=True), mock.patch.object(M.client, "install_update", return_value=(commit, M.dist.Installed(bin_path, bin_path, None, []))), \
             mock.patch.object(M.os, "execve", side_effect=InterruptedError) as execute, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(config, ["x"]), 0)
            _, args, env = execute.call_args.args
            self.assertEqual(args[1:], ["wait", "-c", config, "--job=x"])
            self.assertEqual(http.call_args.args[2]["watch"], watch)
            self.assertNotEqual(http.call_args_list[0].args[2]["rid"], http.call_args.args[2]["rid"])
            with mock.patch.dict(os.environ, {M.WAIT_RESUME: env[M.WAIT_RESUME]}):
                self.assertEqual(M._wait_resume(config, ["x"])["watch"], watch)
                self.assertNotIn(M.WAIT_RESUME, os.environ)

    def test_skill_change_wakes_once_after_update(self):
        # #57：wait 换了版本时，上一版把自己那份 skill 带给新进程；新进程比出改了哪几节就当告警叫醒一次（退出 1），没改就接着等
        commit, config = "b" * 40, str(self.d / "m.toml")
        old, new = self.d / "old", self.d / "new"
        for pkg, text in ((old, "# 实验\n## 跑和盯\n挂 wait。\n"), (new, "# 实验\n## 跑和盯\n挂 wait，换版本后重读。\n")):
            (pkg / "skills/lab-experiments").mkdir(parents=True)
            (pkg / "skills/lab-experiments/SKILL.md").write_text(text)
        bin_path = self.d / commit / "bin" / "labmon"
        polls = [{"commit": commit, "client_status": "outdated", "board_urls": {}}, {"done": True, "board_urls": {}, "jobs": []}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls), \
             mock.patch.object(M.dist, "HERE", old), mock.patch.object(M.dist, "version", return_value="a" * 40), \
             mock.patch.object(M.dist, "installed", return_value=True), mock.patch.object(M.client, "install_update", return_value=(commit, M.dist.Installed(bin_path, bin_path, None, []))), \
             mock.patch.object(M.os, "execve", side_effect=InterruptedError) as execute, mock.patch.object(M.time, "sleep"), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            M.cmd_wait(config)                         # execve 打桩成失败：接着等到下一轮结束
        env = execute.call_args.args[2]
        self.assertEqual(json.loads(env[M.WAIT_RESUME])["skill"], [str(old / "skills/lab-experiments"), "a" * 40])
        for here, want_rc in ((new, 1), (old, 0)):
            polls = [{"done": True, "jobs": []}]
            with mock.patch.dict(os.environ, {M.WAIT_RESUME: env[M.WAIT_RESUME]}), mock.patch.object(M.dist, "HERE", here), \
                 mock.patch.object(M.dist, "version", return_value=commit), mock.patch.object(M, "_sync", return_value={"act": "same"}), \
                 mock.patch.object(M.client, "call", side_effect=polls) as http, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(M.cmd_wait(config), want_rc)
            if want_rc == 1:
                http.assert_not_called()               # 先叫醒会话：会话重挂 wait 后再问看板
                self.assertIn("[skill_updated] skill 已更新（aaaaaaa → bbbbbbb）：改了 SKILL.md「跑和盯」；先重挂 labmon wait", out.getvalue())
            else:
                self.assertNotIn("skill_updated", out.getvalue())

    def test_skill_updated_lists_paths_and_diff_summary(self):
        # #888：wait 换版本触发 skill_updated 时，展开待重读完整路径、给出强前置指令与红线优先精简摘要
        commit, config = "b" * 40, str(self.d / "m.toml")
        old, new = self.d / "old888", self.d / "new888"
        (old / "skills/lab-experiments").mkdir(parents=True)
        (new / "skills/lab-experiments").mkdir(parents=True)
        (old / "skills/lab-experiments/SKILL.md").write_text(
            "# 实验\n## 跑和盯\n旧流程。\n## 红线\n- 旧红线\n", encoding="utf-8"
        )
        (new / "skills/lab-experiments/SKILL.md").write_text(
            "# 实验\n## 跑和盯\n新流程。\n## 红线\n- 新红线：先重读再操作\n", encoding="utf-8"
        )
        (old / "skills/lab-experiments/old.md").write_text("# 旧文档\n", encoding="utf-8")
        (new / "skills/lab-experiments/alerts.md").write_text("# 告警\n- skill_updated 新规\n", encoding="utf-8")
        entry = self.d / "entry/skills/lab-experiments"
        resume = json.dumps({"config": config, "jobs": [], "watch": None, "skill": [str(old / "skills/lab-experiments"), "a" * 40]})
        with mock.patch.dict(os.environ, {M.WAIT_RESUME: resume}), \
                mock.patch.object(M.dist, "HERE", new), \
                mock.patch.object(M.dist, "version", return_value=commit), \
                mock.patch.object(M.dist, "skill_entry", return_value=entry), \
                mock.patch.object(M.dist, "ensure_skill", return_value=[]), \
                mock.patch.object(M.client, "call") as http, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(M.cmd_wait(config), 1)
        http.assert_not_called()
        text = out.getvalue()
        self.assertIn("[skill_updated] skill 已更新（aaaaaaa → bbbbbbb）：", text)
        self.assertIn("先重挂 labmon wait，在继续任何实验或队列操作前立即重读以下文件，并核对当前在跑/待提交清单是否需按新规调整", text)
        self.assertIn(str(entry / "SKILL.md"), text)
        self.assertIn(str(entry / "alerts.md"), text)
        self.assertNotIn(str(entry / "old.md"), text)
        self.assertIn("精简变更摘要", text)
        self.assertLess(text.index("[SKILL.md「红线」]"), text.index("[SKILL.md「跑和盯」]"))

        # 旧目录已不存在时仍不抛错，优雅省略精简摘要段
        resume_missing = json.dumps({"config": config, "jobs": [], "watch": None, "skill": [str(self.d / "deleted-old"), "a" * 40]})
        with mock.patch.dict(os.environ, {M.WAIT_RESUME: resume_missing}), \
                mock.patch.object(M.dist, "HERE", new), \
                mock.patch.object(M.dist, "version", return_value=commit), \
                mock.patch.object(M.dist, "skill_entry", return_value=entry), \
                mock.patch.object(M.dist, "ensure_skill", return_value=[]), \
                mock.patch.object(M.client, "call") as http2, \
                contextlib.redirect_stdout(io.StringIO()) as out2:
            self.assertEqual(M.cmd_wait(config), 1)
        http2.assert_not_called()
        self.assertIn(str(entry / "SKILL.md"), out2.getvalue())
        self.assertNotIn("精简变更摘要", out2.getvalue())

    def test_does_not_update_before_reporting_alert(self):
        poll = {"new": {"gpu_idle": "GPU 空着"}, "client_status": "outdated", "commit": "b" * 40}
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", return_value=poll), \
             mock.patch.object(M.dist, "installed", return_value=True), mock.patch.object(M, "_wait_update") as update, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(M.cmd_wait(str(self.d / "m.toml")), 1)
        update.assert_not_called()
        self.assertIn("[gpu_idle] GPU 空着", out.getvalue())

    def test_outdated_exit_after_sync_or_wait_refusal(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err, \
             mock.patch.object(M.dist, "installed", return_value=False), mock.patch.object(M, "_wait_update") as update:
            for sync in ({"act": "error", "code": 426, "msg": "跑 labmon update"}, {"act": "same"}):
                with mock.patch.object(M, "_sync", return_value=sync), \
                     mock.patch.object(M.client, "call", side_effect=M.client.Failed(426, "跑 labmon update")):
                    self.assertEqual(M.cmd_wait(str(self.d / "m.toml")), 5)
        update.assert_not_called()                     # 不是看板安装的客户端：照旧退出，交给 labmon update
        self.assertEqual(err.getvalue().count("[client_outdated]"), 2)

    def test_outdated_refusal_tries_update_once(self):
        # #17：低于最低版本（426）时，看板安装的客户端也先自动更新一次（426 带在跑的提交就按它核对下载的版本），装不成再退出 5
        commit = "b" * 40
        cases = [({"act": "error", "code": 426, "msg": "跑 labmon update"}, None, None),
                 ({"act": "same"}, M.client.Failed(426, "跑 labmon update", {"commit": commit}), commit)]
        for sync, refusal, want in cases:
            with mock.patch.object(M, "_sync", return_value=sync), mock.patch.object(M.client, "call", side_effect=refusal), \
                 mock.patch.object(M.dist, "installed", return_value=True), mock.patch.object(M, "_wait_update", return_value="装不上") as update, \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(M.cmd_wait(str(self.d / "m.toml")), 5)
            self.assertEqual(update.call_count, 1)
            self.assertEqual(update.call_args.args[0], want)
            self.assertIn("装不上", err.getvalue())
            self.assertIn("[client_outdated]", err.getvalue())

    def test_take_survives_update(self):
        # #142 审查：--take 还没生效（第一轮就 426）时自动更新，exec 起来的新版本照样带 --take
        commit = "b" * 40
        bin_path = self.d / commit / "bin" / "labmon"
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", side_effect=M.client.Failed(426, "跑 labmon update", {"commit": commit})), \
             mock.patch.object(M.dist, "installed", return_value=True), \
             mock.patch.object(M.client, "install_update", return_value=(commit, M.dist.Installed(bin_path, bin_path, None, []))), \
             mock.patch.object(M.os, "execve", side_effect=RuntimeError("exec")) as execute, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                M.cmd_wait(str(self.d / "m.toml"), ["x"], take=True)
        self.assertEqual(execute.call_args.args[1][1:], ["wait", "-c", str(self.d / "m.toml"), "--job=x", "--take"])

    def test_unknown_version_only_hints_once(self):
        # #17：看板认不出这个客户端的版本（unknown）：不拦、不自动换包，stderr 提示一次
        polls = [{"client_status": "unknown", "commit": "b" * 40, "jobs": [{"name": "x", "text": "运行中"}]}] * 2 + \
                [{"done": True, "client_status": "unknown", "jobs": [{"name": "x", "st": "done", "text": "完成"}]}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls), \
             mock.patch.object(M.dist, "installed", return_value=True), mock.patch.object(M, "_wait_update") as update, \
             mock.patch.object(M.time, "sleep"), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(M.cmd_wait(str(self.d / "m.toml"), ["x"]), 0)
        update.assert_not_called()
        self.assertEqual(err.getvalue().count("认不出这个命令行的版本"), 1)

    def test_session_and_take(self):
        # 每轮带会话标识（#142）；--take 只在第一轮带上；别的会话在等（409）时以 3 退出、打出看板的说法
        polls = [{"new": {}, "board_urls": {}}, {"new": {"a": "一"}, "board_urls": {}}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls) as http, \
             mock.patch.object(M.client, "session_id", return_value="s1"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.cmd_wait(str(self.d / "m.toml"), take=True), 1)
        self.assertEqual([(c.args[2]["session"], c.args[2]["take"]) for c in http.call_args_list], [("s1", True), ("s1", False)])
        err = io.StringIO()
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", side_effect=M.client.Failed(409, "项目 p1 已有另一个会话在挂 labmon wait")), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(M.cmd_wait(str(self.d / "m.toml")), 3)
        self.assertIn("已有另一个会话在挂 labmon wait", err.getvalue())
        got = []
        with mock.patch.object(M, "cmd_wait", lambda cfg_path, jobs=None, take=False: got.append(take) or 0):
            M.main(["wait", "-c", str(self.d / "m.toml"), "--take"])
        self.assertEqual(got, [True])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            M.main(["check", "-c", str(self.d / "m.toml"), "--take"])

    def test_windows_update_resumes_holder_without_repeating_take(self):
        commit = "b" * 40
        exe = self.d / commit / "Scripts" / "labmon.exe"
        inst = M.dist.Installed(exe, exe, None, [])
        config = str(self.d / "m.toml")

        def poll(method, path, body, **kwargs):
            polls.append(body)
            with W._claim_window("p1", None):
                W._claim("p1", sf, body["session"], None, body["take"], False, 100 + len(polls), body["wid"])
            if len(polls) == 1:
                return {"commit": commit, "client_status": "outdated", "board_urls": {}}
            return {"done": True, "board_urls": {}}

        def restart(argv, env):
            self.assertNotIn("--take", argv)
            with mock.patch.dict(os.environ, {M.WAIT_RESUME: env[M.WAIT_RESUME]}):
                return M.main(argv[1:])

        for take in (False, True):
            with self.subTest(take=take):
                polls = []
                sf = self.d / f"wait-{take}.json"
                if take:
                    W._claim("p1", sf, "previous", None, False, False, 100, "old")
                with (contextlib.redirect_stdout(io.StringIO()),
                      mock.patch.object(M, "_sync", return_value={"act": "same"}),
                      mock.patch.object(M.client, "call", side_effect=poll),
                      mock.patch.object(M.client, "session_id", side_effect=["original", "child"]),
                      mock.patch.object(M.dist, "_is_win", return_value=True),
                      mock.patch.object(M.dist, "installed", return_value=True),
                      mock.patch.object(M.dist, "ensure_skill"),
                      mock.patch.object(M.dist, "skill_problem_hint", return_value=None),
                      mock.patch.object(M.client, "install_update", return_value=(commit, inst)),
                      mock.patch.object(M.subprocess, "call", side_effect=restart),
                      self.assertRaises(SystemExit) as result):
                    M.cmd_wait(config, take=take)
                self.assertEqual(result.exception.code, 0)
                self.assertEqual([p["take"] for p in polls], [take, False])
                holder = json.loads(sf.read_text())["holder"]
                self.assertTrue(polls[0]["wid"])
                self.assertEqual((holder["s"], holder["w"], holder["t0"], holder["t"]),
                                 ("original", polls[0]["wid"], 101, 102))
                with self.assertRaises(PJ.Refused) as conflict:
                    W._claim("p1", sf, "other", None, False, False, 103, holder["w"])
                self.assertEqual(conflict.exception.code, 409)

    def test_plain_wait_wid_stable_and_survives_update(self):
        # 普通 wait 每轮（含断网重试、自动更新 exec）保持同一 wid，不自踢；wait --job 不带 wid（#165）
        config = str(self.d / "m.toml")
        polls = [{"new": {}, "board_urls": {}}, M.client.Unreachable("断网"), {"new": {"a": "一"}, "board_urls": {}}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=polls) as http, \
             mock.patch.object(M.time, "sleep"), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(config), 1)
        wids = [c.args[2]["wid"] for c in http.call_args_list]
        self.assertTrue(all(isinstance(w, str) and len(w) == 16 for w in wids))
        self.assertEqual(len(set(wids)), 1)
        # wait --job 不带 wid
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", return_value={"done": True, "board_urls": {}, "jobs": [{"name": "x", "st": "done", "text": "完成"}]}) as http, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.cmd_wait(config, ["x"]), 0)
        self.assertIsNone(http.call_args.args[2]["wid"])
        # 自动更新 exec 经 WAIT_RESUME 保留同一 wid，exec 后的新进程继续带同一个 wid
        commit = "b" * 40
        bin_path = self.d / commit / "bin" / "labmon"
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", side_effect=[{"commit": commit, "client_status": "outdated", "board_urls": {}}, {"new": {"a": "一"}, "board_urls": {}}]) as http, \
             mock.patch.object(M.dist, "installed", return_value=True), \
             mock.patch.object(M.client, "install_update", return_value=(commit, M.dist.Installed(bin_path, bin_path, None, []))), \
             mock.patch.object(M.os, "execve", side_effect=InterruptedError) as execute, mock.patch.object(M.time, "sleep"), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(config), 1)
        orig_wid = http.call_args_list[0].args[2]["wid"]
        env = execute.call_args.args[2]
        self.assertEqual(json.loads(env[M.WAIT_RESUME])["wid"], orig_wid)
        with mock.patch.dict(os.environ, {M.WAIT_RESUME: env[M.WAIT_RESUME]}), mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", return_value={"new": {"a": "二"}, "board_urls": {}}) as http2, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.cmd_wait(config), 1)
        self.assertEqual(http2.call_args.args[2]["wid"], orig_wid)
        # 426 强制更新时同样保留 wid
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", side_effect=M.client.Failed(426, "跑 labmon update", {"commit": commit})) as http3, \
             mock.patch.object(M.dist, "installed", return_value=True), \
             mock.patch.object(M.client, "install_update", return_value=(commit, M.dist.Installed(bin_path, bin_path, None, []))), \
             mock.patch.object(M.os, "execve", side_effect=RuntimeError("exec")) as execute3, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                M.cmd_wait(config)
        self.assertEqual(json.loads(execute3.call_args.args[2][M.WAIT_RESUME])["wid"], http3.call_args.args[2]["wid"])

    def test_cli(self):
        # --job 可重复、也认逗号分隔（同 after=）；只用于 wait
        got = []
        with mock.patch.object(M, "cmd_wait", lambda cfg_path, jobs=None, take=False: got.append(jobs) or 0):
            M.main(["wait", "-c", str(self.d / "m.toml"), "--job", "x, y", "--job", "p9/z"])
        self.assertEqual(got, [["x", "y", "p9/z"]])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            M.main(["check", "-c", str(self.d / "m.toml"), "--job", "x"])

    def test_wait_job_bulk_summary_and_changes(self):
        """#200：wait --job <=5 个逐行打印；>5 个首轮与中间唤醒打汇总并仅列变动/异常项；最终全成功打汇总、有失败列全部非成功项。"""
        cfg = str(self.d / "m.toml")
        # 1) 5 个任务：保持逐行打印
        five = [{"name": f"j{i}", "st": "done", "text": f"成功；日志 h:/l/j{i}.log"} for i in range(1, 6)]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", return_value={"done": True, "jobs": five}), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, [x["name"] for x in five]), 0)
        out5 = buf.getvalue()
        for i in range(1, 6):
            self.assertIn(f"  - j{i}：", out5)
        # 2) 6 个任务：首轮打汇总并只列 blocked；中间告警唤醒只列状态变化(j2)与异常(j6)
        r1 = [{"name": "j1", "st": "running", "text": "在 h 上跑"},
              {"name": "j2", "st": "queued", "text": "排队"},
              {"name": "j3", "st": "queued", "text": "排队"},
              {"name": "j4", "st": "queued", "text": "排队"},
              {"name": "j5", "st": "queued", "text": "排队"},
              {"name": "j6", "st": "blocked", "text": "队首依赖失败"}]
        r2 = [{"name": "j1", "st": "running", "text": "在 h 上跑"},
              {"name": "j2", "st": "running", "text": "在 h 上跑"},
              {"name": "j3", "st": "queued", "text": "排队"},
              {"name": "j4", "st": "queued", "text": "排队"},
              {"name": "j5", "st": "queued", "text": "排队"},
              {"name": "j6", "st": "blocked", "text": "队首依赖失败"}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.time, "sleep"), \
             mock.patch.object(M.client, "call", side_effect=[{"done": False, "board_urls": {}, "jobs": r1}, {"done": False, "board_urls": {}, "new": {"disk:p1": "涨得快"}, "jobs": r2}]), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, [x["name"] for x in r1]), 1)
        out_mid = buf.getvalue()
        self.assertIn("4 排队、1 运行、1 卡住", out_mid)
        self.assertIn("等的任务（6 个）：3 排队、2 运行、1 卡住", out_mid)
        self.assertIn("  - j6：队首依赖失败", out_mid)
        self.assertIn("  - j2：在 h 上跑", out_mid)
        for quiet in ("  - j1：", "  - j3：", "  - j4：", "  - j5："):
            self.assertNotIn(quiet, out_mid)
        # 3) 6 个任务全部成功：最终退出只打汇总行
        all_ok = [{"name": f"j{i}", "st": "done", "text": f"成功；日志 h:/l/j{i}.log"} for i in range(1, 7)]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", return_value={"done": True, "jobs": all_ok}), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, [x["name"] for x in all_ok]), 0)
        out_ok = buf.getvalue()
        self.assertIn("6 个任务全部成功", out_ok)
        self.assertNotIn("  - j1：", out_ok)
        # 4) 6 个任务含 1 个失败：最终退出码 4，打汇总并逐行列出全部非成功任务及日志位置
        with_fail = all_ok[:5] + [{"name": "j6", "st": "failed", "text": "失败；日志 h:/l/j6.log；要重跑删掉 /s/j6.failed"}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
             mock.patch.object(M.client, "call", return_value={"done": True, "jobs": with_fail}), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, [x["name"] for x in with_fail]), M.JOB_BAD_RC)
        out_bad = buf.getvalue()
        self.assertIn("等的任务都有结果了（6 个）：5 成功、1 失败", out_bad)
        self.assertIn("  - j6：失败；日志 h:/l/j6.log", out_bad)
        self.assertNotIn("  - j1：", out_bad)

    def test_notes_before_done_and_reattach_hint_locales(self):
        from labmon import i18n
        cfg = str(self.d / "m.toml")
        # 1) 同轮 notes + done=True：先打 notes 再按终态返回 0 / JOB_BAD_RC
        p_ok = {"done": True, "notes": {"page:report:p1:1": "报告已上线"}, "jobs": [{"name": "x", "st": "done", "text": "成功"}]}
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", return_value=p_ok), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, ["x"]), 0)
        out_ok = buf.getvalue()
        self.assertLess(out_ok.index("报告已上线"), out_ok.index("等的任务都有结果了"))
        p_bad = {"done": True, "notes": {"page:deploy:p1:2": "看板已部署"}, "jobs": [{"name": "x", "st": "failed", "text": "失败"}]}
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", return_value=p_bad), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(M.cmd_wait(cfg, ["x"]), M.JOB_BAD_RC)
        self.assertLess(buf.getvalue().index("看板已部署"), buf.getvalue().index("等的任务都有结果了"))
        # 2) --job 且 not done 遇真告警 exit 1：末尾含中英双语重挂提示
        p_alert = {"done": False, "new": {"failed:z": "z 失败"}, "jobs": [{"name": "x", "st": "running", "text": "在 h 上跑"}]}
        for lang, want in (("zh-CN", "请重新挂载原 labmon wait 命令"), ("en", "Re-attach the original labmon wait command")):
            tok = i18n.CLI_PREF.set(lang)
            try:
                with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", return_value=p_alert), \
                     contextlib.redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(M.cmd_wait(cfg, ["x"]), 1)
                self.assertIn(want, buf.getvalue().strip().splitlines()[-1])
            finally:
                i18n.CLI_PREF.reset(tok)


class CollectLogsDirTest(LargeTest):
    """探针把清单 .env 的 QUEUE_LOGS 解析出的日志目录带到车道的 logs_dir；真采集一轮后 wait --job 的结果写出日志位置。"""

    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS)
        self.lock, self.cur = queue_procs()

    def tearDown(self):
        kill_procs(self.lock, self.cur)

    def test_logs_dir_and_result(self):
        root, out = self.d / "proj", PJ.out_dir("out")
        make_queue(root, self.lock.pid, self.cur.pid)
        cfg = load(write_config(self.d, root, out))
        snap = C.collect(cfg)
        self.assertEqual(snap["lanes"][0]["logs_dir"], str(root / "logs"))
        w = W.JobWatch(cfg, out, ["a_run", "a_done"], self.d / "none.json")
        self.assertEqual([s["st"] for s in w.check().values()], ["running", "done"])
        (root / "state" / "a_run.done").write_text("")
        (root / "state" / "current").unlink()
        C.collect(cfg)
        st = w.check()
        self.assertEqual((st[("out", "a_run")]["st"], st[("out", "a_run")]["final"]), ("done", True))
        self.assertIn(f"日志 here:{root}/logs/a_run.log", st[("out", "a_run")]["text"])
        self.assertFalse(st[("out", "a_done")]["final"])                         # 开始等之前就跑完的：再要一份新快照
        C.collect(cfg)
        self.assertTrue(w.check()[("out", "a_done")]["final"])


class UsageFallbackTest(MediumTest):
    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS)

    def test_usage_fallback(self):
        # 车道收起后快照里没有：看工作台存的用量记录
        (self.d / "m.toml").write_text('id = "p1"\n')
        cfg, out = load(self.d / "m.toml"), self.d / "p1"
        out.mkdir()
        now = time.time()
        save_json(out / "snapshot.json", psnap([], [], now + 1))
        DB.keep_usage("29", [{"t": now - 60, "s": now - 3600, "n": "old", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], keep_s=86400 * 30, t=now)
        w = W.JobWatch(cfg, out, ["old"], self.d / "none.json")
        st = w.check()[("p1", "old")]
        self.assertEqual(st["st"], "done")
        self.assertIn("29 上 /r 的 q.txt", st["text"])


if __name__ == "__main__":
    unittest.main()
