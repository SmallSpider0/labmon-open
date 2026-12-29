"""已归还主机、超估时显示与共享盘时钟偏差的离线测试。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import tomllib
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import fake_status, isolated, kill_procs, make_queue, queue_procs, running_job, waiting_job, write_config  # noqa: E402
from tests.sizes import LargeTest, SmallTest  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon.config import load, parse_time, set_returned  # noqa: E402
from labmon.state import write_atomic  # noqa: E402


class _Isolated:
    def setUp(self):
        self.d = isolated(self).resolve()


class Base(_Isolated, LargeTest):
    REQUIRES = frozenset({"posix", "python"})

    def setUp(self):
        super().setUp()
        self.lock, self.cur = queue_procs()
        self.addCleanup(kill_procs, self.lock, self.cur)


class ReturnedTest(Base):
    def setup_hosts(self, shared: bool):
        sh = f'shared = ["{self.d}"]\n' if shared else ""
        (self.d / "hosts.toml").write_text(f"""
[[hosts]]
id = "here"
{sh}
[[hosts]]
id = "gone"
label = "借来的机器"
ssh = "nobody@invalid.example"
returned = "2026-11-04 18:40"
{sh}
[[hosts.checks]]
id = "keepalive"
cmd = "false"
when_idle = "保活不在"
""")
        root = self.d / "proj"
        make_queue(root, self.lock.pid, self.cur.pid)
        (self.d / "monitor.toml").write_text(f"""
out_dir = "{self.d / 'out'}"
[[hosts]]
id = "here"
[[queues]]
id = "q"
host = "gone"
root = "{root}"
jobs = "jobs/q.txt"
""")
        return load(self.d / "monitor.toml")

    def test_read_via_shared_disk(self):
        cfg = self.setup_hosts(shared=True)
        self.assertEqual(cfg["queues"][0]["read_via"], "here")
        snap = C.collect(cfg)
        gone = next(h for h in snap["hosts"] if h["id"] == "gone")
        self.assertEqual((gone["returned"], gone["error"]), (parse_time("2026-11-04 18:40"), "已归还"))   # 没有去连；归还时刻是 epoch 秒
        lane = snap["lanes"][0]
        self.assertEqual((lane["returned"], lane["read_via"], lane["alive"]), (parse_time("2026-11-04 18:40"), "here", False))
        jobs = {j["id"]: j["status"] for j in snap["jobs"]}
        self.assertEqual(jobs["a_done"], "done")
        self.assertEqual(jobs["a_run"], "queued")          # 进程在别的机器上，这里不当它在跑
        keys = [a["key"] for a in snap["alerts"]]
        self.assertEqual(keys, [f"returned_unfinished:q:gone:{int(parse_time('2026-11-04 18:40'))}"])   # 不报队列进程不在、连接失败或保活不在；key 带主机与归还时刻（#129）

    def test_no_shared_disk(self):
        cfg = self.setup_hosts(shared=False)
        self.assertIsNone(cfg["queues"][0]["read_via"])
        # 直接 build（未走范围裁剪）：没有归还前数据时车道标 missing 且无告警
        snap_raw = C.build(cfg, {"here": ({"t": time.time(), "queues": {}}, None), "gone": (None, "已归还")}, self.d / "out")
        self.assertTrue(snap_raw["lanes"][0]["missing"])    # 没有归还前的数据可显示
        self.assertEqual(snap_raw["alerts"], [])
        # collect 经项目可用算力范围收口（#417、#431）：无活跃任务的已归还范围外主机及其孤儿车道同步裁剪，且无告警
        snap = C.collect(cfg)
        self.assertEqual([h["id"] for h in snap["hosts"]], ["here"])
        self.assertEqual(snap["lanes"], [])
        self.assertEqual(snap["alerts"], [])

    def test_set_returned(self):
        hf = self.d / "hosts.toml"
        hf.write_text('[[hosts]]\nid = "a"\nssh = "u@a"\n\n[[hosts]]\nid = "b"   # 借用\nssh = "u@b"\n\n'
                      '[[hosts.checks]]\nid = "k"\ncmd = "true"\n')
        set_returned("b", "2026-11-04 18:40")
        set_returned("b", "2026-11-05 09:00")                # 再标一次只改时间
        hs = {h["id"]: h for h in tomllib.loads(hf.read_text())["hosts"]}
        self.assertEqual(hs["b"]["returned"], "2026-11-05 09:00")
        self.assertNotIn("returned", hs["a"])
        self.assertEqual(hs["b"]["checks"][0]["id"], "k")
        self.assertEqual(hf.read_text().count("returned ="), 1)  # 只有一行，不重复写
        set_returned("b", None)
        self.assertNotIn("returned", tomllib.loads(hf.read_text())["hosts"][1])
        with self.assertRaises(Exception):
            set_returned("nope", "2026-11-04")


class OverrunAndSkewTest(Base):
    def setUp(self):
        super().setUp()
        self.root = self.d / "proj"
        make_queue(self.root, self.lock.pid, self.cur.pid)

    def collect(self):
        return C.collect(load(write_config(self.d, self.root, self.d / "out")))

    def test_overrun(self):
        jf = self.root / "jobs" / "q.txt"
        jf.write_text(jf.read_text().replace("a_run|echo b   # est_min=30", "a_run|echo b   # est_min=4"))
        (self.root / "logs" / "a_run.log").write_text("没有进度行\n")
        snap = self.collect()
        run = next(j for j in snap["jobs"] if j["id"] == "a_run")
        self.assertEqual(run["eta_source"], "已超估时")
        self.assertAlmostEqual(run["overrun_min"], 6, delta=0.5)   # 已跑 10 分、估时 4 分
        self.assertTrue(snap["lanes"][0]["overrun"])
        # #138：超了估时又没进度，剩余按 overrun_left（已用的 20%、至少 10 分钟，同 worker 的 run_end），不写 0（以前 eta_ts 就是这一轮的现在）
        self.assertAlmostEqual(run["remaining_min"], 10, delta=0.01)
        self.assertAlmostEqual(run["eta_ts"], snap["generated"] + 600, delta=1)

    def test_fs_skew_corrected(self):
        st = self.root / "state"
        now = time.time()
        last = (st / "queue.log").read_text().strip().splitlines()[-1][:19]
        t_last = parse_time(last)
        os.utime(st / "queue.log", (t_last + 180, t_last + 180))         # 盘的时钟快 3 分钟
        os.utime(self.root / "logs" / "a_run.log", (now + 180, now + 180))
        snap = self.collect()
        self.assertAlmostEqual(snap["lanes"][0]["fs_skew"], 180, delta=1)
        run = next(j for j in snap["jobs"] if j["id"] == "a_run")
        self.assertAlmostEqual(run["log_mtime"], now, delta=5)

    def test_done_mark_yields_to_queue(self):
        # 计划项的 done_when 已勾选，但组里还有任务在跑：以队列为准，不显示“完成”
        cfg = write_config(self.d, self.root, self.d / "out")
        (self.d / "tasks.md").write_text("- [x] A 已勾选\n")
        cfg.write_text(cfg.read_text().replace('prefix = "a_"', f'prefix = "a_"\ndone_when = {{ file = "{self.d / "tasks.md"}", pattern = "^- \\\\[x\\\\] A" }}'))
        gs = {g["id"]: g["status"] for g in C.collect(load(cfg))["groups"]}
        self.assertEqual(gs["A"], "运行中")


class AudienceTest(SmallTest):
    """告警给谁看（#142）：受众随告警一起定（collect.alert，写错直接报错），页面上显眼列的只取给用户的（collect.user_alerts）。"""

    def test_alert_needs_audience(self):
        with self.assertRaises(ValueError):
            C.alert("x:1", "page", "m")
        al = [C.alert("a:1", "agent", "会话做"), C.alert("b:1", "user", "用户看"), C.alert("c:1", "both", "会话那份", "用户那份")]
        self.assertEqual(C.user_alerts(al), ["用户看", "用户那份"])
        self.assertEqual(al[1], {"key": "b:1", "to": "user", "msg": "用户看"})


class IdleCheckTest(_Isolated, SmallTest):
    """保活不在、本项目没有车道在跑：卡上有别的进程时不报空闲关机风险。"""

    def snap(self, gpu_procs: list, disk_gb: float | None = None, hosts_toml: str = ""):
        """disk_gb：给 h 配一块 /data（告警线 50 GiB），探针报它还剩这么多。"""
        (self.d / "hosts.toml").write_text(hosts_toml)
        (self.d / "monitor.toml").write_text(f"""
out_dir = "{self.d / 'out'}"
[[hosts]]
id = "h"
{'mounts = [{ path = "/data", label = "数据盘", min_gb = 50 }]' if disk_gb is not None else ""}
[[hosts.checks]]
id = "keepalive"
cmd = "false"
when_idle = "保活不在"
""")
        cfg = load(self.d / "monitor.toml")
        probe = {"t": time.time(), "gpu": [{"util": 90, "mem_used": 21000}], "gpu_procs": gpu_procs,
                 "checks": [{"id": "keepalive", "state": "fail", "out": ""}]}
        if disk_gb is not None:
            probe["mounts"] = {"/data": {"total": 100 * 2 ** 30, "avail": disk_gb * 2 ** 30, "used": (100 - disk_gb) * 2 ** 30}}
        return C.build(cfg, {"h": (probe, None)}, self.d / "out")

    def test_disk_low_both(self):
        """磁盘余量低两边都要（#142）：页面上给用户“只剩多少”，给会话的那份写先清什么、删什么前先问用户。"""
        self.worker_status(waiting=[waiting_job("u", "out")])
        snap = self.snap([{"pid": 123, "mem": 21000.0, "cmd": ""}], disk_gb=12.5)
        a = next(x for x in snap["alerts"] if x["key"] == "disk_low:h:/data")
        self.assertEqual(a["to"], "both")
        self.assertEqual(a["page"], "h 数据盘 只剩 12.5 GiB")
        self.assertTrue(a["msg"].startswith(a["page"] + "：先清本项目能重算的中间文件"), a["msg"])
        self.assertIn("先问用户", a["msg"])
        self.assertEqual(C.user_alerts(snap["alerts"]), [a["page"]])

    def test_other_project_on_gpu(self):
        snap = self.snap([{"pid": 123, "mem": 21000.0, "cmd": ""}])
        self.assertEqual([a["key"] for a in snap["alerts"]], [])

    def worker_status(self, **st):
        """工作台快照里这台主机的 worker 状态（同机别的项目、本项目在等的单元从这里看）。"""
        (self.d / "state" / "overview").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "overview" / "snapshot.json").write_text(json.dumps({"hosts": [{"id": "h", "status": fake_status(**st)}]}))

    def age_idle(self):
        st = self.d / "out" / ".labmon" / "state.json"
        d = json.loads(st.read_text())
        d["hosts"]["h"]["idle_since"] -= C.IDLE_GRACE_S
        st.write_text(json.dumps(d))

    def test_really_idle(self):
        self.worker_status(waiting=[waiting_job("u", "out")])                      # 本项目有事在等，卡却空着
        self.assertEqual(self.snap([])["alerts"], [])                          # 刚空下来：可能是任务之间、拉起保活前的空档
        self.age_idle()
        snap = self.snap([])
        self.assertEqual([a["key"] for a in snap["alerts"]], ["idle:h:keepalive"])
        self.assertIsNone(snap["no_work_since"])
        a = snap["alerts"][0]                                                   # 两边都要（#142）：用户看到可能被回收，会话那份写先查什么
        self.assertEqual(a["to"], "both")
        self.assertIn("labmon worker start h", a["msg"])
        self.assertNotIn("labmon", a["page"])
        self.assertEqual(C.user_alerts(snap["alerts"]), [a["page"]])

    def test_no_work_no_host_alerts(self):
        # 本项目暂时没实验：主机的事不归它报（主机仍由工作台和在用它的项目盯着）
        self.snap([])
        self.age_idle()
        snap = self.snap([])
        self.assertEqual(snap["alerts"], [])
        self.assertIsNotNone(snap["no_work_since"])

    def test_other_project_job_starting(self):
        self.worker_status(running=[running_job("x", "other")])                    # 同机别的项目的任务刚起来，还没占卡
        self.snap([])
        st = self.d / "out" / ".labmon" / "state.json"
        self.assertIsNone(json.loads(st.read_text())["hosts"]["h"]["idle_since"])


class WaitGoneTest(IdleCheckTest):
    """#1146 方案 A：正常在跑无异常只写 wait_gone_since 不报红；无活跃 wait 时未领走的 agent/no_work 告警立即升级并可恢复。"""

    def setUp(self):
        super().setUp()
        from labmon import deploy as DP
        self.enterContext(unittest.mock.patch.dict(DP.RUNNING, started=round(time.time()) - 86400))

    def waited(self, ago: float, *, reported=None, last=None):
        from labmon import waits as WT
        now = time.time()
        wt = now - ago
        sf = WT.state_file(self.d / "out")
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"reported": list(reported or ()), "last": dict(last or {}), "t": wt, "wait_t": wt}))
        return wt

    def test_passive_wait_gone_since_no_red_alert(self):
        from labmon import waits as WT
        self.worker_status(waiting=[waiting_job("u", "out")])
        self.waited(WT.WAIT_GONE_S - 60)
        s0 = self.snap([])
        self.assertIsNone(s0["wait_gone_since"])
        self.assertEqual(s0["alerts"], [])
        last = self.waited(WT.WAIT_GONE_S + 60)
        s1 = self.snap([])
        self.assertAlmostEqual(s1["wait_gone_since"], last, delta=1)
        self.assertEqual(s1["alerts"], [])
        self.assertEqual(C.user_alerts(s1["alerts"]), [])
        with unittest.mock.patch.dict(WT._ACTIVE, {"out": 1}):
            self.assertIsNone(self.snap([])["wait_gone_since"])                  # 进程内活跃长轮询：立刻视为活跃
        self.waited(5)
        self.assertIsNone(self.snap([])["wait_gone_since"])

    def test_legacy_refusal_does_not_alert(self):
        from labmon import waits as WT
        sf = WT.state_file(self.d / "out")
        sf.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        sf.write_text(json.dumps({"t": now, "wait_t": now, "holder": {"s": "A", "t0": now - 600, "t": now}, "refused": {"a": "B", "t": now - 60}}))
        self.assertEqual(self.snap([])["alerts"], [])

    def test_quiet_and_paused_cases(self):
        from labmon import deploy as DP
        from labmon import waits as WT
        self.waited(WT.WAIT_GONE_S + 60)
        self.assertIsNone(self.snap([])["wait_gone_since"])                     # 暂时没实验：不显示未挂灰标
        self.worker_status(waiting=[waiting_job("u", "out")])
        DP.RUNNING["started"] = round(time.time()) - 60                         # 看板刚重启缓冲：不置灰标
        self.assertIsNone(self.snap([])["wait_gone_since"])
        DP.RUNNING["started"] = None                                            # 非看板服务：不判
        self.assertIsNone(self.snap([])["wait_gone_since"])
        DP.RUNNING["started"] = round(time.time()) - 86400
        self.assertIsNone(self.snap([], hosts_toml="[sched.pause]\nout = true\n")["wait_gone_since"])  # 全局暂停且无在跑：不置灰标
        self.worker_status(running=[running_job("r1", "out")])                  # 虽设 pause 但仍有在跑任务：算活跃
        self.assertIsNotNone(self.snap([], hosts_toml="[sched.pause]\nout = true\n")["wait_gone_since"])
        self.worker_status(waiting=[waiting_job("u", "out")])
        WT.state_file(self.d / "out").unlink()                                  # 纯手工从未挂过 wait：不置灰标
        self.assertIsNone(self.snap([])["wait_gone_since"])
        sf = WT.state_file(self.d / "out")
        sf.write_text(json.dumps({"reported": ["page:x"], "last": {}, "t": time.time() - WT.WAIT_GONE_S - 60}))
        self.assertIsNone(self.snap([])["wait_gone_since"])                     # 只跑过 labmon check：不置灰标

    def test_escalate_agent_and_both_and_recover(self):
        from labmon import waits as WT
        now = time.time()
        cfg = {"id": "out"}
        base_snap = lambda: {
            "lanes": [{"id": "q1", "host": "h", "unfinished": 1, "paused": None}],
            "jobs": [{"id": "j1", "status": "queued"}],
            "no_work_since": None,
            "alerts": [
                C.alert("failed:j1", "agent", "任务失败：j1"),
                C.alert("disk:out", "both", "共享盘暴涨：清理缓存", "共享盘近 24 小时 +40 GiB"),
            ],
        }
        # 1) 活跃 wait 在连（_ACTIVE 或宽限内）：不升级不附注
        self.waited(WT.WAIT_ALERT_GRACE_S + 30)
        s_act = base_snap()
        with unittest.mock.patch.dict(WT._ACTIVE, {"out": 1}):
            C._wait_gone(cfg, s_act, self.d / "out", now)
        self.assertEqual([a["to"] for a in s_act["alerts"]], ["agent", "both"])
        self.assertNotIn(C.NO_WAIT_NOTE, s_act["alerts"][1]["page"])
        # 2) 无活跃 wait 满 WAIT_ALERT_GRACE_S（远早于 15 分钟）：agent 升为 both、both 末尾附注且保留原 msg
        s_esc = base_snap()
        C._wait_gone(cfg, s_esc, self.d / "out", now)
        self.assertIsNone(s_esc["wait_gone_since"])                             # 未满 15 分钟灰标门槛，但告警已立即升级
        fa, ba = s_esc["alerts"]
        self.assertEqual((fa["to"], fa["msg"]), ("both", "任务失败：j1"))
        self.assertIn(C.NO_WAIT_NOTE, fa["page"])
        self.assertEqual(ba["to"], "both")
        self.assertEqual(ba["page"].count(C.NO_WAIT_NOTE), 1)
        # 3) 会话重挂领走 reported 后再断连：已领走告警不再升级，也不再附注
        (self.d / "out" / "snapshot.json").write_text(json.dumps({**s_esc, "generated": now, "hosts": []}))
        new = WT.wait_check({"id": "out", "interval": 120, "alerts": {"stale_min": 5}}, self.d / "out", WT.state_file(self.d / "out"))
        self.assertEqual(new["failed:j1"], "任务失败：j1")
        self.waited(WT.WAIT_ALERT_GRACE_S + 60, reported=["failed:j1", "disk:out"], last={"failed:j1": now, "disk:out": now})
        s_done = base_snap()
        C._wait_gone(cfg, s_done, self.d / "out", now)
        self.assertEqual([a["to"] for a in s_done["alerts"]], ["agent", "both"])
        self.assertNotIn(C.NO_WAIT_NOTE, s_done["alerts"][1]["page"])

    def test_escalate_no_work_never_swallowed_and_pause_or_cycle_guarded(self):
        from labmon import waits as WT
        now = time.time()
        cfg = {"id": "out"}
        # 1) 实验全部跑完（no_work_since 非空）且无活跃 wait：绝不被 no_work_since 吞掉，立即升级提醒用户
        self.waited(WT.WAIT_ALERT_GRACE_S + 60)
        snw = {
            "lanes": [], "jobs": [], "no_work_since": now - 30,
            "alerts": [C.alert(f"no_work:{round(now - 30)}", "agent", "项目没有活了")],
        }
        C._wait_gone(cfg, snw, self.d / "out", now)
        self.assertIsNone(snw["wait_gone_since"])
        self.assertEqual(snw["alerts"][0]["to"], "both")
        self.assertEqual(snw["alerts"][0]["page"], C.NO_WORK_UNATTACHED_PAGE)
        self.assertEqual(snw["alerts"][0]["msg"], "项目没有活了")
        # 领走后自动回退为 agent
        self.waited(WT.WAIT_ALERT_GRACE_S + 60, reported=[f"no_work:{round(now - 30)}"])
        snw2 = {"lanes": [], "jobs": [], "no_work_since": now - 30, "alerts": [C.alert(f"no_work:{round(now - 30)}", "agent", "项目没有活了")]}
        C._wait_gone(cfg, snw2, self.d / "out", now)
        self.assertEqual(snw2["alerts"][0]["to"], "agent")
        # 2) 全暂停项目不升级噪音告警
        sp = {"lanes": [{"id": "q1", "unfinished": 2, "paused": "已暂停"}], "jobs": [], "no_work_since": None,
              "alerts": [C.alert("failed:old", "agent", "旧失败")]}
        C._wait_gone(cfg, sp, self.d / "out", now)
        self.assertIsNone(sp["wait_gone_since"])
        self.assertEqual(sp["alerts"][0]["to"], "agent")
        # 3) 依赖死锁（dep:...:cycle）若已按 cycle_wake_key 领走，不误升级
        ckey = WT.cycle_wake_key("h", "/r", "q.txt", ["a", "b"])
        self.waited(WT.WAIT_ALERT_GRACE_S + 60, reported=[ckey], last={ckey: now})
        scyc = {
            "hosts": [{"id": "h", "label": "h"}],
            "lanes": [{"id": "l1", "host": "h", "root": "/r", "queue": "q.txt", "unfinished": 2, "paused": None, "dep": "cycle", "cycles": ["a", "b"]}],
            "jobs": [], "no_work_since": None,
            "alerts": [C.alert("dep:l1:a:cycle", "agent", "依赖成环")],
        }
        C._wait_gone(cfg, scyc, self.d / "out", now)
        self.assertEqual(scyc["alerts"][0]["to"], "agent")

    def test_pending_no_work_survives_new_work_during_grace(self):
        """P1-3：宽限期内短暂跑空后新任务开始，上一批未送达的 no_work 仍会升级并写清“上一批实验于 … 跑完”，领走后清除。"""
        from labmon import waits as WT
        now = time.time()
        cfg = {"id": "out"}
        self.waited(10)                                                          # 刚断联 10s（宽限内）
        nw_key = f"no_work:{round(now - 5)}"
        s1 = {"lanes": [], "jobs": [], "no_work_since": now - 5, "alerts": [C.alert(nw_key, "agent", "项目没有活了")]}
        C._wait_gone(cfg, s1, self.d / "out", now)
        self.assertEqual(s1["alerts"][0]["to"], "agent")                         # 宽限期内暂不升级，但已落 pending_no_work
        # 60s 后新任务已开始（no_work_since=None），过宽限仍未领走：补发并升级上一批跑完提醒
        t2 = now + WT.WAIT_ALERT_GRACE_S + 30
        s2 = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None}], "jobs": [{"id": "j2", "lane": "q1", "status": "running"}],
              "no_work_since": None, "alerts": []}
        C._wait_gone(cfg, s2, self.d / "out", t2)
        nw = next(a for a in s2["alerts"] if a["key"] == nw_key)
        self.assertEqual((nw["to"], nw["wait_escalated"]), ("both", True))
        self.assertIn("上一批实验于", nw["page"])
        self.assertIn("当时未挂 labmon wait", nw["page"])
        # 会话重挂领走后，pending_no_work 清除且不再出现
        (self.d / "out" / "snapshot.json").write_text(json.dumps({**s2, "generated": t2, "hosts": []}))
        WT.wait_check({"id": "out", "interval": 120, "alerts": {"stale_min": 5}}, self.d / "out", WT.state_file(self.d / "out"))
        s3 = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None}], "jobs": [{"id": "j2", "lane": "q1", "status": "running"}],
              "no_work_since": None, "alerts": []}
        C._wait_gone(cfg, s3, self.d / "out", t2 + 60)
        self.assertEqual(s3["alerts"], [])

    def test_job_wait_clears_leftover_no_work_nonblocking(self):
        """#1563：--job 有活跃/排队任务时遗留 pending_no_work/no_work 归入 notes、commit_delivery 清红框不 exit 1；无活跃任务或普通 wait 仍唤醒。"""
        from labmon import projects as PJ, waits as WT
        now = time.time()
        cfg_file = self.d / "out.toml"
        cfg_file.write_text('id = "out"\ntitle = "测试项目"\n')
        PJ.put_config("out", cfg_file.read_text(), {})
        out_dir = PJ.out_dir("out")
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = WT.state_file(out_dir)
        nw_key = f"no_work:{round(now - 20)}"
        st_init = {"wait_t": now - WT.WAIT_ALERT_GRACE_S - 60, "reported": [], "last": {},
                   "pending_no_work": {"key": nw_key, "since": now - 20, "msg": "上一批跑完"}}
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(st_init))
        # 1) --job 有 running 任务且 snapshot.alerts 尚未补入 pending_no_work：直接经 waits.wait 归入 notes 并清 pending_no_work
        snap_run = {"generated": now, "hosts": [{"id": "h", "label": "h"}],
                    "lanes": [{"id": "q1", "host": "h", "unfinished": 1, "paused": None}],
                    "jobs": [{"id": "j2", "lane": "q1", "status": "running"}], "no_work_since": None, "alerts": []}
        (out_dir / "snapshot.json").write_text(json.dumps(snap_run))
        delivered = []
        res = WT.wait("out", ["j2"], hold=0, on_deliver=delivered.append)
        self.assertEqual(res["new"], {})
        self.assertIn(nw_key, res.get("notes", {}))
        self.assertIn("已确认上一批跑空提醒", res["notes"][nw_key])
        self.assertNotIn("pending_no_work", json.loads(sf.read_text()))
        # 后续 collect 不再产生红框，再次 wait 也不重复
        s_next = {**snap_run, "alerts": []}
        C._wait_gone({"id": "out"}, s_next, out_dir, now + 30)
        self.assertEqual(s_next["alerts"], [])
        self.assertIsNone(WT.wait("out", ["j2"], hold=0).get("notes"))

        # 2) 非 --job 模式，或 --job 中已无 running/queued 任务（如 blocked）：no_work 仍走 new 立即唤醒
        nw2 = f"no_work:{round(now - 10)}"
        snap_blk = {**snap_run, "lanes": [{"id": "q1", "host": "h", "unfinished": 1, "paused": None, "dep": "failed", "waiting": "依赖失败"}],
                    "jobs": [{"id": "j3", "lane": "q1", "status": "queued"}],
                    "alerts": [C.alert(nw2, "agent", "上一批跑完")]}
        (out_dir / "snapshot.json").write_text(json.dumps(snap_blk))
        res_blk = WT.wait("out", ["j3"], hold=0)
        self.assertIn(nw2, res_blk["new"])
        self.assertIsNone(res_blk.get("notes"))

        nw3 = f"no_work:{round(now - 5)}"
        (out_dir / "snapshot.json").write_text(json.dumps({**snap_run, "alerts": [C.alert(nw3, "agent", "项目跑空")]}))
        res_plain = WT.wait("out", None, hold=0)
        self.assertIn(nw3, res_plain["new"])
        self.assertIsNone(res_plain.get("notes"))

    def test_paused_placeholder_hold_and_partial_host_pause(self):
        """P1-4：排除 worker paused 占位行与人工 hold 任务；全局暂停且 no_work_since 非空时不误升级旧失败但仍兜底 no_work；部分暂停保活。"""
        from labmon import waits as WT
        now = time.time()
        cfg = {"id": "out"}
        self.waited(WT.WAIT_GONE_S + 60)
        # 1) worker 状态目录 paused 占位行（name=None, held=None）不得判为活跃排队
        g_paused = {"hosts": [{"id": "h", "status": fake_status(waiting=[{"key": "q1", "project": "out", "name": None, "why": "已暂停（状态目录有 paused）", "held": None}])}]}
        s_ph = {"lanes": [{"id": "q1", "unfinished": 1, "paused": "已暂停"}], "jobs": [], "no_work_since": None,
                "alerts": [C.alert("failed:old", "agent", "旧失败")]}
        C._wait_gone(cfg, s_ph, self.d / "out", now, glob_snap=g_paused)
        self.assertIsNone(s_ph["wait_gone_since"])
        self.assertEqual(s_ph["alerts"][0]["to"], "agent")
        # 2) 全局暂停时运行中的人工 hold 任务不计活跃；即使 no_work_since 非空也压制旧失败、仅兜底有效 no_work
        (self.d / "hosts.toml").write_text("[sched.pause]\nout = true\n")
        g_hold = {"hosts": [{"id": "h", "status": fake_status(running=[running_job("hold_gpu", "out")])}]}
        s_hold = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None, "holding": True}],
                  "jobs": [{"id": "hold_gpu", "lane": "q1", "status": "running", "hold": True}],
                  "no_work_since": None, "alerts": [C.alert("failed:old", "agent", "旧失败")]}
        C._wait_gone(cfg, s_hold, self.d / "out", now, glob_snap=g_hold)
        self.assertIsNone(s_hold["wait_gone_since"])
        self.assertEqual(s_hold["alerts"][0]["to"], "agent")
        s_pnw = {"lanes": [], "jobs": [], "no_work_since": now - 30,
                 "alerts": [C.alert("failed:old", "agent", "旧失败"), C.alert(f"no_work:{round(now - 30)}", "agent", "跑空")]}
        C._wait_gone(cfg, s_pnw, self.d / "out", now)
        self.assertEqual([a["to"] for a in s_pnw["alerts"]], ["agent", "both"])
        # 3) 部分主机暂停时，另一未暂停主机上的真实任务仍算活跃并正常置灰标/升级
        (self.d / "hosts.toml").write_text("")
        s_part = {"lanes": [{"id": "q1", "unfinished": 1, "paused": "已暂停"}, {"id": "q2", "unfinished": 1, "paused": None}],
                  "jobs": [{"id": "j2", "lane": "q2", "status": "queued"}], "no_work_since": None,
                  "alerts": [C.alert("failed:j3", "agent", "失败 j3")]}
        C._wait_gone(cfg, s_part, self.d / "out", now)
        self.assertIsNotNone(s_part["wait_gone_since"])
        self.assertEqual(s_part["alerts"][0]["to"], "both")

    def test_each_time_vanish_and_reappear_while_unattached(self):
        """P1-5：断联期间 failed: 消失再复现时自动从 reported 清理，新失败立即升级且重挂可领；stale 快照不误清理、非 EACH_TIME 冷却不变。"""
        from labmon import waits as WT
        now = time.time()
        cfg = {"id": "out"}
        self.waited(WT.WAIT_ALERT_GRACE_S + 60, reported=["failed:j1", "gpu_idle:h:1"], last={"failed:j1": now - 600, "gpu_idle:h:1": now - 600})
        # 1) 车道 stale 时不误清 reported
        s_stale = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None, "stale": True}], "jobs": [], "no_work_since": None, "alerts": []}
        C._wait_gone(cfg, s_stale, self.d / "out", now)
        WT.publish_snapshot(self.d / "out", s_stale)
        self.assertIn("failed:j1", json.loads(WT.state_file(self.d / "out").read_text())["reported"])
        # 2) 新鲜快照确认 failed:j1 消失：清理 reported 中的 failed:j1，但保留 gpu_idle 的 REWAKE_S 冷却
        s_ok = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None}], "jobs": [{"id": "j1", "lane": "q1", "status": "running"}],
                "no_work_since": None, "alerts": []}
        C._wait_gone(cfg, s_ok, self.d / "out", now + 60)
        WT.publish_snapshot(self.d / "out", s_ok)
        self.assertNotIn("failed:j1", json.loads(WT.state_file(self.d / "out").read_text())["reported"])
        # 3) 再次失败：failed:j1 立即升级，gpu_idle 仍在 REWAKE_S 静默内不升级；重挂 wait_check 收到 failed:j1
        s_fail = {**s_ok, "alerts": [C.alert("failed:j1", "agent", "二次失败"), C.alert("gpu_idle:h:1", "agent", "空转")]}
        C._wait_gone(cfg, s_fail, self.d / "out", now + 120)
        self.assertEqual([a["to"] for a in s_fail["alerts"]], ["both", "agent"])
        (self.d / "out" / "snapshot.json").write_text(json.dumps({**s_fail, "generated": now + 120, "hosts": []}))
        new = WT.wait_check({"id": "out", "interval": 120, "alerts": {"stale_min": 5}}, self.d / "out", WT.state_file(self.d / "out"))
        self.assertEqual(list(new), ["failed:j1"])

    def test_dep_cycle_exact_lane_no_prefix_collision(self):
        """P2-1：车道 ID q 与 q:b（含 :stall:cycle）精确匹配不串键，alert_wait_key 与 wait_check 同口径。"""
        from labmon import waits as WT
        now = time.time()
        ck_q = WT.cycle_wake_key("h", "/r1", "q.txt", ["a"])
        ck_qb = WT.cycle_wake_key("h", "/r2", "qb.txt", ["x"])
        self.waited(WT.WAIT_ALERT_GRACE_S + 60, reported=[ck_q], last={ck_q: now})
        snap = {
            "generated": now,
            "hosts": [{"id": "h", "label": "h"}],
            "lanes": [
                {"id": "q", "host": "h", "root": "/r1", "queue": "q.txt", "unfinished": 1, "paused": None, "dep": "cycle", "cycles": ["a"]},
                {"id": "q:b", "host": "h", "root": "/r2", "queue": "qb.txt", "unfinished": 2, "paused": None, "dep": "cycle", "cycles": ["x"]},
            ],
            "jobs": [], "no_work_since": None,
            "alerts": [
                C.alert("dep:q:a:cycle", "agent", "q 环") | {"lane": "q"},
                C.alert("dep:q:b:x:cycle", "agent", "q:b 环"),
                C.alert("dep:q:b:x:stall:cycle", "agent", "q:b 停摆环"),
            ],
        }
        cmap = WT.lane_cycle_map(snap)
        self.assertEqual(WT.alert_wait_key(snap["alerts"][0], snap, cmap), ck_q)
        self.assertEqual(WT.alert_wait_key(snap["alerts"][1], snap, cmap), ck_qb)
        self.assertEqual(WT.alert_wait_key(snap["alerts"][2], snap, cmap), ck_qb)
        C._wait_gone({"id": "out"}, snap, self.d / "out", now)
        self.assertEqual([a["to"] for a in snap["alerts"]], ["agent", "both", "both"])
        (self.d / "out" / "snapshot.json").write_text(json.dumps(snap))
        new = WT.wait_check({"id": "out", "interval": 120, "alerts": {"stale_min": 5}}, self.d / "out", WT.state_file(self.d / "out"))
        self.assertEqual(list(new), [ck_qb])


class ProbeDownTest(_Isolated, SmallTest):
    """项目页的掉线判定与工作台同一处（health.link_step）：探针连不上要连续至少 2 次、持续 DOWN_S 秒才报 host_down；
    本机不在内网那轮不计；连续两次连上才清掉。"""

    def build(self, ok: bool, lan: dict | None = None) -> dict:
        (self.d / "hosts.toml").write_text("")
        (self.d / "monitor.toml").write_text(f'out_dir = "{self.d / "out"}"\n[[hosts]]\nid = "h"\nssh = "root@192.0.2.9"\n')
        (self.d / "state" / "overview").mkdir(parents=True, exist_ok=True)        # 本项目有事在等：不算“暂时没实验”，主机的事归它报
        (self.d / "state" / "overview" / "snapshot.json").write_text(json.dumps({"hosts": [{"id": "h", "status": fake_status(waiting=[waiting_job("u", "out")])}]}))
        probe =({"t": time.time(), "gpu": [], "gpu_procs": [], "checks": []}, None) if ok else (None, "本机不在内网" if lan else "探针超时")
        return C.build(load(self.d / "monitor.toml"), {"h": probe}, self.d / "out", lan)

    def state(self) -> dict:
        """这台的连通状态（health.link_step 记在 .labmon/state.json 里的 fails / since / down）。"""
        return json.loads((self.d / "out" / ".labmon" / "state.json").read_text())["hosts"]["h"]

    def age(self, s: float) -> None:
        st = self.d / "out" / ".labmon" / "state.json"
        d = json.loads(st.read_text())
        d["hosts"]["h"]["since"] -= s
        st.write_text(json.dumps(d))

    def test_down_after_two_fails_and_down_s(self):
        from labmon.health import DOWN_S
        self.build(True)
        h = self.build(False)["hosts"][0]
        self.assertEqual((h["ok"], self.state()["fails"], h["error"]), (False, 1, "探针超时"))   # 抖一下：不报
        self.assertEqual(self.build(False)["alerts"], [])                                       # 第 2 次但没到 DOWN_S
        self.age(DOWN_S)
        snap = self.build(False)
        self.assertEqual([(a["key"], a["to"]) for a in snap["alerts"]], [("host_down:h", "user")])   # 连不上只有用户能处理（#142、#715）
        self.assertIn("SSH 采集连续失败 3 次", snap["alerts"][0]["msg"])
        self.assertEqual(self.state()["fails"], 3)
        self.assertEqual(self.build(False)["alerts"][0]["key"], "host_down:h")                   # 一直连不上：告警一直在
        first = self.build(True)
        self.assertTrue(first["hosts"][0]["ok"])
        self.assertEqual([a["key"] for a in first["alerts"]], ["host_down:h"])
        snap = self.build(True)
        self.assertEqual(snap["alerts"], [])
        st = self.state()
        self.assertEqual((st["fails"], st["down"]), (0, None))

    def test_offline_round_not_counted(self):
        self.build(True)
        self.build(False)
        off = {"ok": False, "since": time.time(), "checked": time.time()}
        h = self.build(False, lan=off)["hosts"][0]
        self.assertEqual((h["ok"], self.state()["fails"], h["error"]), (False, 0, "本机不在内网"))   # 离开内网前那一次连不上不算数
        self.build(False, lan=off)
        self.assertEqual(self.state()["fails"], 0)
        self.build(False)
        self.assertEqual(self.state()["fails"], 1)                                             # 回来后重新计


class RegLanesTest(Base):
    """项目的车道按 worker 登记生成（#94）：monitor.toml 的 [[queues]] 可选，写了的主机以登记为准；登记读自全局快照的 regs（overview._regs）。"""

    def setUp(self):
        super().setUp()
        self.root = self.d / "proj"
        make_queue(self.root, self.lock.pid, self.cur.pid)
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\nssh = "nobody@invalid.example"\n'
                                           f'returned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n')

    def regs(self, *xs):
        """写全局快照（工作台上一轮的）的 regs：xs 是 (主机, state, [(项目, root, jobs[, 共享清单的来源])])。"""
        from labmon.state import save_json, state_dir
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": h, "label": h, "state": st, "stale": False, "t": 0,
                                                            "queues": None if qs is None else [{"root": q[1], "jobs": q[2], "project": q[0], "stop": None, "gpus": None, **({"shared": q[3]} if len(q) > 3 else {})} for q in qs]}
                                                           for h, st, qs in xs]})

    def cfg(self, queues: str = "") -> dict:
        (self.d / "monitor.toml").write_text(f'id = "p1"\n{queues}')
        return load(self.d / "monitor.toml")

    def gone_long(self, *keys):
        """登记已不见满 REG_GONE_S（#614）：把 reg_lanes.json 里这几条上次见到的时刻往前拨，之后的采集按登记真没了算。"""
        from labmon.state import load_json, save_json
        f = PJ.out_dir("p1") / ".labmon" / "reg_lanes.json"
        mem = load_json(f, {})
        for k in keys:
            mem[k]["seen"] -= C.REG_GONE_S + 1
        save_json(f, mem)

    def test_no_queues_lane_from_registration(self):
        # monitor.toml 不写 [[queues]]、也不写 [[hosts]]：登记在 here 的清单出现在项目页，主机从用户级主机清单取；别的项目的、主机清单里没有的不算
        self.regs(("here", "active", [("p1", str(self.root) + "/", "jobs/q.txt"), ("p9", "/r/x", "jobs/x.txt")]),
                  ("old", "unlisted", [("p1", "/r/old", "jobs/o.txt")]))
        cfg = self.cfg()
        self.assertEqual((cfg["hosts"], cfg["queues"]), ([], []))
        snap = C.collect(cfg)
        self.assertEqual([h["id"] for h in snap["hosts"]], ["here"])
        self.assertEqual([(ln["id"], ln["host"], ln["label"], ln["root"], ln["queue"]) for ln in snap["lanes"]],
                         [("proj/jobs/q.txt", "here", "车道 1", str(self.root) + "/", "jobs/q.txt")])
        self.assertEqual({j["id"]: j["status"] for j in snap["jobs"]}["a_run"], "running")
        self.assertEqual(snap["alerts"], [])

    def test_pool_lane(self):
        # #24、#417：池里的清单（regs 里 host 为 pool）：项目页上有「算力池」小卡与一条车道；#671 PR4a 起池只用共享队列，登记带 shared；
        # 项目处于不限模式时同时按 compute_scope 展开可用主机 here
        self.regs(("pool", "pool", [("p1", str(self.root), "jobs/q.txt", "pool")]), ("here", "active", []))
        snap = C.collect(self.cfg())
        self.assertEqual([(h["id"], h["label"], h.get("pool")) for h in snap["hosts"]], [("here", "here", None), ("pool", "算力池", True)])
        ln, = snap["lanes"]
        self.assertEqual((ln["host"], ln.get("pool"), ln.get("shared"), ln["alive"]), ("pool", True, "pool", False))
        self.assertIn("a_done", {j["id"] for j in snap["jobs"]})          # 清单状态经 here 代读到了
        self.assertEqual([a["key"].split(":")[0] for a in snap["alerts"]], ["lock_dead"])   # 没有 worker 领它、锁里的进程不在：照报


    def test_pool_lane_running_elsewhere(self):
        # #78：清单刚从借来的主机搬回池里，那台手上的那一格还在跑（current 里放行的主机是 a）：池车道上它算在跑，不当成排队（旧代码 readonly 一律不算在跑）；
        # current 没写放行的主机的认不出是谁的，不查这台的 PID
        st = self.root / "state"
        cur = (st / "current").read_text().split()
        (st / "current").write_text(" ".join(cur[:4] + ["a"]))
        self.regs(("pool", "pool", [("p1", str(self.root), "jobs/q.txt")]), ("here", "active", []))
        snap = C.collect(self.cfg())
        self.assertEqual({j["id"]: j["status"] for j in snap["jobs"]}["a_run"], "running")
        (st / "current").write_text(" ".join(cur[:4]))
        self.assertEqual({j["id"]: j["status"] for j in C.collect(self.cfg())["jobs"]}["a_run"], "queued")

    def test_registration_overrides_returned_host(self):
        # monitor.toml 写着 host = 已还的 gone，清单已登记到 here：车道在 here 上、id 与用途沿用 monitor.toml 的，不报 returned_unfinished（旧代码会报）
        q = f'[[queues]]\nid = "q"\nlabel = "训练方"\nhost = "gone"\nroot = "{self.root}"\njobs = "jobs/q.txt"\n'
        self.regs(("here", "active", [("p1", str(self.root), "jobs/q.txt")]))
        snap = C.collect(self.cfg(q))
        self.assertEqual([(ln["id"], ln["host"], ln["label"], ln.get("returned")) for ln in snap["lanes"]], [("q", "here", "车道 1 训练方", None)])
        self.assertFalse(any(a["key"].startswith("returned_unfinished:") for a in snap["alerts"]))
        self.assertEqual({j["id"]: j["status"] for j in snap["jobs"]}["a_run"], "running")
        # 登记还在已还的 gone 上（没搬走）：车道在 gone 上，经 here 代读（项目里没有 here，从主机清单补一台能代读的），照报没跑完
        self.regs(("gone", "returned", [("p1", str(self.root), "jobs/q.txt")]), ("here", "active", []))
        snap = C.collect(self.cfg(q))
        self.assertEqual([(ln["id"], ln["host"], ln["read_via"]) for ln in snap["lanes"]], [("q", "gone", "here")])
        self.assertTrue(any(a["key"].startswith("returned_unfinished:q:gone:") for a in snap["alerts"]))

    def done_list(self, name: str, age: float, jobs: int = 2, done: bool = True) -> Path:
        """一份清单 <d>/<name>/jobs/<name>.txt：jobs 个任务，done 时都已跑完（完成标记与队列日志是 age 秒前的），否则从没启动过。"""
        r = self.d / name
        (r / "jobs").mkdir(parents=True)
        (r / "jobs" / f"{name}.txt").write_text("".join(f"{name}_{i}|echo {i}\n" for i in range(jobs)))
        (r / "jobs" / f"{name}.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n")
        (r / "state").mkdir()
        (r / "logs").mkdir()
        if done:
            for f in [r / "state" / f"{name}_{i}.done" for i in range(jobs)] + [r / "state" / "queue.log"]:
                f.write_text("")
                os.utime(f, (time.time() - age, time.time() - age))
        return r

    def test_finished_registered_lanes_fold(self):
        # #117、#164：0 任务空清单不出车道；已归还无未完成无失败、已摘登记无未完成、已休眠立即收起；
        # 在用主机 24 小时内全成功跑完的非 monitor.toml 车道不占“车道 N”编号（标 done_lane、叫“已跑完”）；
        # monitor.toml 写明的一直留着。
        from labmon.state import save_json, state_dir
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\n'
                                           f'ssh = "nobody@invalid.example"\nreturned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n')
        old, recent, gold = self.done_list("old", 2 * 86400), self.done_list("recent", 3600), self.done_list("gold", 3 * 86400)
        fresh, gpend, gempty = self.done_list("fresh", 0, jobs=0, done=False), self.done_list("gpend", 0, done=False), self.done_list("gempty", 0, jobs=0, done=False)
        kept = self.done_list("kept", 5 * 86400)
        now = time.time()
        q = lambda r, **kw: {"root": str(r), "jobs": f"jobs/{r.name}.txt", "project": "p1", "stop": None, "gpus": None, **kw}   # noqa: E731
        here = [q(self.root, jobs="jobs/q.txt", added_t=now - 9 * 86400), q(old, added_t=now - 9 * 86400, empty=True),
                q(recent, added_t=now - 9 * 86400, empty=True), q(fresh, added_t=now - 60), q(kept)]
        # worker 在管 here 上的清单（状态里有，跑完的也有）：#94 以前也按“在”算，一直显示
        wst = self.d / "data" / "labmon" / "hosts" / "here" / "status.json"
        wst.parent.mkdir(parents=True)
        write_atomic(wst, json.dumps(fake_status(queues=[{"root": x["root"], "jobs": x["jobs"], "project": "p1"} for x in here])))
        gone = [q(gold, added="2026-11-01 10:00"), q(gpend, added="2026-11-01 10:00"), q(gempty, added="2026-11-01 10:00")]
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": here},
                                                           {"host": "gone", "state": "returned", "stale": False, "t": 0, "queues": gone}]})
        cfg = self.cfg(f'[[queues]]\nid = "kept"\nhost = "here"\nroot = "{kept}"\njobs = "jobs/kept.txt"\n')
        snap = C.collect(cfg)
        self.assertEqual([(ln["id"], ln["host"], ln["label"], bool(ln.get("done_lane"))) for ln in snap["lanes"]],
                         [("kept", "here", "车道 1", False), ("gpend/jobs/gpend.txt", "gone", "车道 1", False),
                          ("proj/jobs/q.txt", "here", "车道 2", False), ("recent/jobs/recent.txt", "here", "已跑完", True)])     # 0 任务空清单与已归还全跑完立即收起，24h 内全跑完不占号
        self.assertTrue(any(a["key"].startswith("returned_unfinished:gpend/jobs/gpend.txt:gone:") for a in snap["alerts"]))
        # 收起的车道所在的主机还是项目的主机：labmon wait 的要还、已还照样报给它
        self.assertEqual([h["id"] for h in snap["hosts"]], ["here", "gone"])
        # 都跑完以后：车道收起，“暂时没实验”的起点是最后一次活动，不是现在
        (self.root / "state" / "lock").unlink()
        (self.root / "state" / "current").unlink()
        for n in ("b_next", "b_noest", "a_run"):
            (self.root / "state" / f"{n}.done").write_text("")
        for f in (self.root / "state").iterdir():
            os.utime(f, (now - 3 * 86400, now - 3 * 86400))
        for r in (recent, fresh):
            for f in (r / "state").iterdir():
                os.utime(f, (now - 2 * 86400, now - 2 * 86400))
        here[2:4] = [q(recent, added_t=now - 9 * 86400, empty=True), q(fresh, added_t=now - 2 * 86400)]
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": here}]})
        (gpend / "jobs" / "gpend.txt").write_text("")
        snap = C.collect(cfg)
        self.assertEqual([ln["id"] for ln in snap["lanes"]], ["kept"])        # gone 上的登记没了：留 24 小时，但跑完久了照样收起
        self.assertAlmostEqual(snap["no_work_since"], now - 2 * 86400, delta=5)

    def test_sleeping_and_returned_done_shortcut_and_no_idle_regs(self):
        # #164：1) 彻底删除 idle_regs: 提示并清掉 state.json 里的旧 idle_regs 字段；
        # 2) worker 休眠队列探针短路（不读 .env/状态目录/清单）并立即收起、在 quiet 里标 sleeping=True；
        # 3) 已归还主机全跑完清单记下 done_sig 后探针短路，往清单追加新行后自动重新全量读并报 returned_unfinished。
        from labmon.state import load_json, save_json, state_dir
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\n'
                                           f'ssh = "nobody@invalid.example"\nreturned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n')
        slp, gold, kept = self.done_list("slp", 3 * 86400), self.done_list("gold", 3600), self.done_list("kept", 5 * 86400)
        now = time.time()
        q = lambda r, **kw: {"root": str(r), "jobs": f"jobs/{r.name}.txt", "project": "p1", "stop": None, "gpus": None, "added_t": now - 9 * 86400, **kw}   # noqa: E731
        wst = self.d / "data" / "labmon" / "hosts" / "here" / "status.json"
        wst.parent.mkdir(parents=True)
        write_atomic(wst, json.dumps(fake_status(queues=[
            {"root": str(slp), "jobs": "jobs/slp.txt", "project": "p1", "empty": True, "sleeping": True, "empty_since": int(now - 3 * 86400)},
            {"root": str(kept), "jobs": "jobs/kept.txt", "project": "p1", "empty": True, "sleeping": False},
        ])))
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "here", "state": "active", "stale": False, "t": 0, "queues": [q(slp, empty=True, sleeping=True), q(kept, empty=True)]},
            {"host": "gone", "state": "returned", "stale": False, "t": 0, "queues": [q(gold, added="2026-11-01 10:00")]},
        ]})
        cfg = self.cfg(f'[[queues]]\nid = "kept"\nhost = "here"\nroot = "{kept}"\njobs = "jobs/kept.txt"\n')
        sd = PJ.out_dir("p1") / ".labmon"
        sd.mkdir(parents=True, exist_ok=True)
        save_json(sd / "state.json", {"idle_regs": {"gen": 2, "keys": ["old"]}})    # 旧状态里的 idle_regs 字段
        # 把 slp 的 .env 和状态目录改成坏内容：探针因 worker.sleeping 短路不会读它们
        (slp / "jobs" / "slp.env").unlink()
        (slp / "jobs" / "slp.txt").write_text("new_unseen|echo 1\n")                 # 假装状态还没醒，探针只信 worker.sleeping 不读清单
        snap = C.collect(cfg)
        self.assertFalse([a for a in snap["alerts"] if a["key"].startswith("idle_regs:")])
        self.assertNotIn("idle_regs", load_json(sd / "state.json", {}))
        self.assertEqual([ln["id"] for ln in snap["lanes"]], ["kept"])              # slp 和 gold 都立即收起
        quiet = {(x["host"], x["queue"]): x["sleeping"] for x in snap["quiet"]}
        self.assertEqual(quiet, {("here", "jobs/slp.txt"): True, ("gone", "jobs/gold.txt"): False})
        # gold 已确认全跑完：reg_lanes.json 记下了 done_sig，下一轮探针走 readonly_done 短路（不读 .env 正文）
        mem = load_json(sd / "reg_lanes.json", {})
        gk = C.list_path(str(gold), "jobs/gold.txt")
        self.assertTrue(mem[gk].get("done_sig"))
        snap2 = C.collect(cfg)
        self.assertEqual([ln["id"] for ln in snap2["lanes"]], ["kept"])
        self.assertFalse(any(a["key"].startswith("returned_unfinished:") for a in snap2["alerts"]))
        # 删除 .env 改变状态目录，必须重新解析。恢复后重新缓存，再核对追加任务。
        (gold / "jobs" / "gold.env").unlink()
        self.assertIn("gold/jobs/gold.txt", [ln["id"] for ln in C.collect(cfg)["lanes"]])
        (gold / "jobs" / "gold.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n")
        self.assertEqual([ln["id"] for ln in C.collect(cfg)["lanes"]], ["kept"])
        with (gold / "jobs" / "gold.txt").open("a") as f:
            f.write("gold_extra|echo extra\n")
        snap3 = C.collect(cfg)
        self.assertIn("gold/jobs/gold.txt", [ln["id"] for ln in snap3["lanes"]])
        self.assertTrue(any(a["key"].startswith("returned_unfinished:gold/jobs/gold.txt:gone:") for a in snap3["alerts"]))
        self.assertNotIn("done_sig", load_json(sd / "reg_lanes.json", {})[gk])

    def test_status_folds_done_lanes(self):
        from labmon.state import save_json
        now = time.time()
        self.cfg()
        # api.status 对超过 2 条（或有活跃车道时）的 done_lane 自动折成一条汇总
        from labmon import api as A
        fake = {"id": "p1", "title": "测试", "generated": now, "hosts": [{"id": "here", "ok": True, "gpus": []}],
                "lanes": [{"id": "act", "host": "here", "label": "车道 1", "alive": True, "done": 0, "total": 1, "unfinished": 1},
                          {"id": "d1", "host": "here", "label": "已跑完", "done_lane": True, "done": 1, "total": 1},
                          {"id": "d2", "host": "here", "label": "已跑完", "done_lane": True, "done": 2, "total": 2}],
                "jobs": [{"id": "j1", "lane": "act", "status": "running"}],
                "groups": [], "alerts": []}
        save_json(PJ.out_dir("p1") / "snapshot.json", fake)
        st_txt = A.status("p1", glob={}, now=now)["out"]
        self.assertIn("另有 2 条已跑完的车道（共 3 个任务，不占车道编号）", st_txt)

    def test_explicit_monitor_lane_keeps_results_when_sleeping(self):
        # 主审意见 #4：monitor.toml 显式配置的车道即使 worker 已休眠（sleeping=True），
        # 因为该车道按约定始终显示，探针不能短路成空列表，需保留完成统计（2/2）与失败告警（failed:）。
        from labmon.state import save_json, state_dir
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n')
        kept = self.done_list("kept", 3 * 86400)
        (kept / "state" / "kept_1.done").unlink()
        (kept / "state" / "kept_1.failed").write_text("")
        now = time.time()
        wst = self.d / "data" / "labmon" / "hosts" / "here" / "status.json"
        wst.parent.mkdir(parents=True)
        write_atomic(wst, json.dumps(fake_status(queues=[
            {"root": str(kept), "jobs": "jobs/kept.txt", "project": "p1", "empty": True, "sleeping": True, "empty_since": int(now - 3 * 86400)},
        ])))
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "here", "state": "active", "stale": False, "t": 0,
             "queues": [{"root": str(kept), "jobs": "jobs/kept.txt", "project": "p1", "stop": None, "gpus": None, "empty": True, "sleeping": True, "added_t": now - 9 * 86400}]},
        ]})
        cfg = self.cfg(f'[[queues]]\nid = "kept"\nhost = "here"\nroot = "{kept}"\njobs = "jobs/kept.txt"\n')
        snap = C.collect(cfg)
        (ln,) = snap["lanes"]
        self.assertEqual((ln["id"], ln["total"], ln["done"], ln["failed"]), ("kept", 2, 1, 1))
        self.assertTrue(any(a["key"].startswith("failed:kept_1:q:") and ":r0:m:" in a["key"] and ":t:" in a["key"] for a in snap["alerts"]))

    def test_returned_read_error_not_cached_as_done_sig(self):
        # 第二轮主审意见 #2：已归还主机代读清单时，stat 成功但正文读取临时失败，不得缓存 done_sig；
        # 恢复可读后应立即识别未完成任务并报 returned_unfinished。
        from labmon import probe as P
        from labmon.state import load_json, save_json, state_dir
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\n'
                                           f'ssh = "nobody@invalid.example"\nreturned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n')
        gpend = self.done_list("gpend", 0, jobs=1, done=False)
        jpath = str(gpend / "jobs" / "gpend.txt")
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "here", "state": "active", "stale": False, "t": 0, "queues": []},
            {"host": "gone", "state": "returned", "stale": False, "t": 0,
             "queues": [{"root": str(gpend), "jobs": "jobs/gpend.txt", "project": "p1", "stop": None, "gpus": None, "added": "2026-11-01 10:00"}]},
        ]})
        cfg = self.cfg()
        sd = PJ.out_dir("p1") / ".labmon"
        # 模拟一次探针读正文失败（不经子进程，直接调 P.queue_gpu_queue 测探针输出 + C.build 端到端）
        real_read = P.read
        with unittest.mock.patch.object(P, "read", side_effect=lambda p, default=None: default if str(p) == jpath else real_read(p, default)):
            raw_err = P.queue_gpu_queue({"root": str(gpend), "jobs": "jobs/gpend.txt", "readonly": True})
        self.assertNotIn("jobs_sig", raw_err)
        # 即使拿该次探针结果跑一轮 collect，也不写 done_sig；下一轮恢复可读立即报 returned_unfinished
        with unittest.mock.patch.object(C, "run_probe", return_value=({"t": time.time(), "queues": {"gpend/jobs/gpend.txt": raw_err}}, None)):
            C.collect(cfg)
        gk = C.list_path(str(gpend), "jobs/gpend.txt")
        self.assertNotIn("done_sig", (load_json(sd / "reg_lanes.json", {}).get(gk) or {}))
        snap2 = C.collect(cfg)
        self.assertIn("gpend/jobs/gpend.txt", [ln["id"] for ln in snap2["lanes"]])
        self.assertTrue(any(a["key"].startswith("returned_unfinished:gpend/jobs/gpend.txt:gone:") for a in snap2["alerts"]))

    def test_stale_sleeping_status_does_not_hide_live_queued_jobs(self):
        # 第二轮主审意见 #3：worker 休眠后停止更新状态（status.json 过期），用户往清单追加了新任务：
        # 探针现场读到新排队任务（worker=None），不得被旧全局快照里的 reg_sleeping=True 盖掉导致车道与队列不在告警消失。
        from labmon.state import save_json, state_dir
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n')
        slp = self.done_list("slp", 3 * 86400, jobs=1, done=True)
        with (slp / "jobs" / "slp.txt").open("a") as f:
            f.write("slp_new|echo new\n")
        now = time.time()
        wst = self.d / "data" / "labmon" / "hosts" / "here" / "status.json"
        wst.parent.mkdir(parents=True)
        # status.json 已经过期（早于 STALE_S），所以 probe.worker_view 忽略它，现场读清单
        write_atomic(wst, json.dumps(fake_status(t=now - 3600, queues=[
            {"root": str(slp), "jobs": "jobs/slp.txt", "project": "p1", "empty": True, "sleeping": True, "empty_since": int(now - 3 * 86400)},
        ])))
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "here", "state": "active", "stale": True, "t": now - 3600,
             "queues": [{"root": str(slp), "jobs": "jobs/slp.txt", "project": "p1", "stop": None, "gpus": None, "empty": True, "sleeping": True, "added_t": now - 9 * 86400}]},
        ]})
        snap = C.collect(self.cfg())
        self.assertEqual([ln["id"] for ln in snap["lanes"]], ["slp/jobs/slp.txt"])
        self.assertEqual({j["id"]: j["status"] for j in snap["jobs"]}["slp_new"], "queued")
        self.assertTrue(any(a["key"].startswith("lock_dead:") for a in snap["alerts"]))

    def test_returned_done_sig_cleared_when_host_becomes_active_again(self):
        # 第四轮主审意见 #3：已归还主机全跑完缓存了 done_sig 后，若该主机恢复使用（active）、删掉 .done 重跑，
        # 在用期间必须清掉旧 done_sig；之后若任务未跑完再次归还且清单正文未变，不能命中旧 done_sig 返回 readonly_done，应报 returned_unfinished。
        from labmon.state import load_json, save_json, state_dir
        hosts_ret = (f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\n'
                     f'ssh = "nobody@invalid.example"\nreturned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n')
        hosts_act = (f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n[[hosts]]\nid = "gone"\n'
                     f'shared = ["{self.d}"]\n')
        gold = self.done_list("gold", 3600, jobs=2, done=True)
        q_ret = {"root": str(gold), "jobs": "jobs/gold.txt", "project": "p1", "stop": None, "gpus": None, "added": "2026-11-01 10:00"}
        q_act = {"root": str(gold), "jobs": "jobs/gold.txt", "project": "p1", "stop": None, "gpus": None, "added_t": time.time()}
        cfg = self.cfg()
        sd = PJ.out_dir("p1") / ".labmon"
        gk = C.list_path(str(gold), "jobs/gold.txt")
        # 1) 第一次归还全跑完：记下 done_sig
        (self.d / "hosts.toml").write_text(hosts_ret)
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": []},
                                                           {"host": "gone", "state": "returned", "stale": False, "t": 0, "queues": [q_ret]}]})
        C.collect(cfg)
        self.assertTrue(load_json(sd / "reg_lanes.json", {})[gk].get("done_sig"))
        # 2) 主机恢复使用（active）并删掉 .done 准备重跑：reg_queues 必须清除旧 done_sig
        (self.d / "hosts.toml").write_text(hosts_act)
        for i in range(2):
            (gold / "state" / f"gold_{i}.done").unlink()
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": []},
                                                           {"host": "gone", "state": "active", "stale": False, "t": 0, "queues": [q_act]}]})
        snap_act = C.collect(cfg)
        self.assertNotIn("done_sig", load_json(sd / "reg_lanes.json", {})[gk])
        self.assertEqual([j["status"] for j in snap_act["jobs"]], ["queued", "queued"])
        # 3) 任务还没跑完再次归还（清单正文未变）：不得命中旧 done_sig，必须显示车道并报 returned_unfinished
        (self.d / "hosts.toml").write_text(hosts_ret)
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": []},
                                                           {"host": "gone", "state": "returned", "stale": False, "t": 0, "queues": [q_ret]}]})
        snap_ret2 = C.collect(cfg)
        self.assertIn("gold/jobs/gold.txt", [ln["id"] for ln in snap_ret2["lanes"]])
        self.assertTrue(any(a["key"].startswith("returned_unfinished:gold/jobs/gold.txt:gone:") for a in snap_ret2["alerts"]))

    def test_wait_targets_hosts_with_lanes(self):
        # labmon wait 的主机定向按项目快照的主机（登记带来的主机也算），不看 monitor.toml
        from labmon.waits import wait_check
        from labmon.state import save_json
        self.regs(("here", "active", [("p1", str(self.root), "jobs/q.txt")]))
        cfg = self.cfg()
        C.collect(cfg)
        ov = self.d / "ov.json"
        save_json(ov, {"wake": [{"key": "host_expiring:here", "projects": None, "host": "here", "msg": "要还"},
                                {"key": "host_expiring:x", "projects": None, "host": "x", "msg": "别的主机"}]})
        self.assertEqual(wait_check(cfg, PJ.out_dir("p1"), self.d / "w.json", ov), {"host_expiring:here": "要还"})

    def test_reg_queues_order_keep_and_duplicates(self):
        cfg = self.cfg(f'[[queues]]\nid = "q"\nhost = "here"\nroot = "{self.root}"\njobs = "jobs/q.txt"\n'
                       f'[[queues]]\nid = "auto"\nhost = "here"\nroot = "{self.d}/p*"\njobs = "jobs/*.txt"\n')
        R = lambda h, st, qs: {"host": h, "state": st, "queues": None if qs is None else [dict(project="p1", root=r, jobs=j, **kw) for r, j, kw in qs]}   # noqa: E731
        t = 1_800_000_000
        hx = hashlib.sha1(b"/b/x").hexdigest()[:6]
        # 只在登记里有的排在 monitor.toml 的后面；同时见到的按清单路径；目录末级名与清单撞了的接目录的短哈希；同一清单两台都登记取在用的；没读到的主机不算
        regs = [R("gone", "returned", [("/a/x", "jobs/b.txt", {"added": "2026-11-10 10:00"})]),
                R("here", "active", [("/a/x/", "jobs/b.txt", {}), ("/b/x", "jobs/b.txt", {}), ("/a/y", "jobs/a.txt", {})]),
                R("nobody", "active", None)]
        qs, mem = C.reg_queues(cfg, regs, {}, t)
        self.assertEqual([(q["id"], q["host"]) for q in qs],
                         [("q", "here"), ("auto", "here"), ("x/jobs/b.txt", "here"), ("y/jobs/a.txt", "here"), ("x/jobs/b.txt@" + hx, "here")])
        # 后来新登记的接在最后，前面的编号不动；登记没了的按上次见到的主机留 24 小时，之后收起
        qs, mem = C.reg_queues(cfg, [R("here", "active", [("/a/x", "jobs/b.txt", {}), ("/b/x", "jobs/b.txt", {}), ("/0/new", "jobs/n.txt", {})])], mem, t + 60)
        self.assertEqual([q["id"] for q in qs][2:], ["x/jobs/b.txt", "y/jobs/a.txt", "x/jobs/b.txt@" + hx, "new/jobs/n.txt"])
        qs, mem = C.reg_queues(cfg, [], mem, t + 30 + C.REG_KEEP_S)             # y 是 t 见到的：过了 24 小时；别的是 t + 60 见到的：还留着
        self.assertEqual([q["id"] for q in qs], ["q", "auto", "x/jobs/b.txt", "x/jobs/b.txt@" + hx, "new/jobs/n.txt"])
        qs, mem = C.reg_queues(cfg, None, mem, t + 120 + 2 * C.REG_KEEP_S)        # 全局快照里没有 regs：只剩 monitor.toml 的
        self.assertEqual(([q["id"] for q in qs], mem), (["q", "auto"], {}))
        # 撞名后带哈希的那条，先来的那条没了以后也不改名：车道 id 记在 mem 里沿用（进度采样、挂起累计按 车道/任务 记；Codex 审查 #114）
        two = [R("here", "active", [("/a/x", "jobs/b.txt", {}), ("/b/x", "jobs/b.txt", {})])]
        qs, mem = C.reg_queues(cfg, two, {}, t)
        self.assertEqual([q["id"] for q in qs][2:], ["x/jobs/b.txt", "x/jobs/b.txt@" + hx])
        qs, mem = C.reg_queues(cfg, [R("here", "active", [("/b/x", "jobs/b.txt", {})])], mem, t + 60)
        qs, mem = C.reg_queues(cfg, [R("here", "active", [("/b/x", "jobs/b.txt", {})])], mem, t + 120 + C.REG_KEEP_S)
        self.assertEqual([q["id"] for q in qs][2:], ["x/jobs/b.txt@" + hx])
        # monitor.toml 写了的清单：登记换了主机跟着走，登记没了 24 小时后回到 monitor.toml 写的主机
        qs, mem = C.reg_queues(cfg, [R("gone", "returned", [(str(self.root), "jobs/q.txt", {})])], {}, t)
        self.assertEqual(qs[0]["host"], "gone")
        self.assertEqual(C.reg_queues(cfg, [], mem, t + 10)[0][0]["host"], "gone")
        self.assertEqual(C.reg_queues(cfg, [], mem, t + C.REG_KEEP_S + 10)[0][0]["host"], "here")
        # 登记过的清单进探针的 explicit_jobs：通配符在别的主机下发现同一清单时跳过它，不会两台各显示一次；登记带来的主机补进项目
        e = C.lanes_cfg(cfg, {"regs": [R("gone", "returned", [(f"{self.d}/p2", "jobs/z.txt", {})])]}, self.d / "out" / ".labmon", t)
        self.assertIn(f"{self.d}/p2/jobs/z.txt", C.probe_spec(e, e["hosts"][0])["explicit_jobs"])
        self.assertEqual([h["id"] for h in e["hosts"]], ["here", "gone"])
        self.assertEqual(next(q for q in e["queues"] if q["id"] == "p2/jobs/z.txt")["read_via"], "here")

    def test_reg_live_slow_peer_only_within_home_key(self):
        """#614（Codex 审）：已摘登记不见满 REG_GONE_S 后，同一共享域（config.home_key）里有 worker 慢的主机才照算还在；
        两台独立主机 worker_home 路径相同也不是同一个域，B 慢不能让 A 撤掉的登记一直挂着。"""
        cfg = self.cfg()
        t = 1_800_000_000
        R = lambda h, qs, sa: {"host": h, "state": "active", "home": "/w/home", "standalone": sa,   # noqa: E731
                               "queues": [dict(project="p1", root=r, jobs=j) for r, j in qs]}
        for sa, want in ((True, False), (False, True)):
            with self.subTest(standalone=sa):
                _, mem = C.reg_queues(cfg, [R("a", [("/a/x", "jobs/a.txt")], sa), R("b", [], sa)], {}, t)
                later = t + C.REG_GONE_S + 1                                   # a 撤了登记、过了宽限；b 的 worker 慢
                qs, _ = C.reg_queues(cfg, [R("a", [], sa), R("b", [], sa)], mem, later, {"b"})
                self.assertEqual(next(q for q in qs if q["id"] == "x/jobs/a.txt")["reg_live"], want)

    def test_removed_reg_with_deleted_dir_quiet_and_pruned(self):
        """#431：已移除登记并删除目录的空队列应立即收起并从 reg_lanes.json 提前淘汰，同时保护在管清单、在跑已摘登记与探针失败旧缓存。"""
        import shutil
        from labmon.state import load_json, save_json, state_dir

        now = time.time()
        q_base = {"id": "tmp/jobs/q.txt", "host": "here", "root": str(self.d / "tmp"), "jobs": "jobs/q.txt",
                  "type": "gpu_queue", "discover": False, "hide_done_hours": 24, "read_via": None}
        # 1) _quiet 边界矩阵
        self.assertTrue(C._quiet(dict(q_base, reg=True, reg_live=False), {"jobs": [], "jobs_err": True, "lock_alive": False}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=True, reg_live=False), {"jobs": [], "jobs_err": True, "lock_alive": True}, False, now))
        # #463：已摘登记且无锁无在跑时，即便磁盘残留 queued / failed 行也立即收起；但仍有 running 任务时不收起
        self.assertTrue(C._quiet(dict(q_base, reg=True, reg_live=False),
                                 {"jobs": [{"name": "j1", "cmd": "echo 1"}, {"name": "j2", "cmd": "echo 2"}],
                                  "marks": {"j2.failed": now - 60}, "log_tail": [], "lock_alive": False, "current": []}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=True, reg_live=False),
                                  {"jobs": [{"name": "j1", "cmd": "echo 1"}], "marks": {}, "log_tail": [],
                                   "lock_alive": False, "current": [{"name": "j1", "alive": True, "t0": now - 30}]}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=True, reg_live=True),
                                  {"jobs": [{"name": "j1", "cmd": "echo 1"}], "marks": {}, "log_tail": [], "lock_alive": False, "current": []}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=True, reg_live=True), {"jobs": [], "jobs_err": True, "lock_alive": False}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=False), {"jobs": [], "jobs_err": True, "lock_alive": False}, False, now))
        self.assertFalse(C._quiet(dict(q_base, reg=False),
                                  {"jobs": [{"name": "j1", "cmd": "echo 1"}], "marks": {}, "log_tail": [], "lock_alive": False, "current": []}, False, now))

        # 2) 端到端：登记临时队列 → 移除登记并删目录 → 立即收起且淘汰 reg_lanes.json，下一轮退出 queues 与 explicit_jobs
        tmp_root = self.done_list("tmpq", 10, jobs=1, done=True)
        q_key = C.list_path(str(tmp_root), "jobs/tmpq.txt")
        self.regs(("here", "active", [("p1", str(tmp_root), "jobs/tmpq.txt")]))
        cfg = self.cfg()
        sd = PJ.out_dir("p1") / ".labmon"
        snap1 = C.collect(cfg)
        self.assertIn("tmpq/jobs/tmpq.txt", [ln["id"] for ln in snap1["lanes"]])
        self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))

        # 模拟 worker rm + 删除整个临时目录；登记不见不满 REG_GONE_S 时可能只是在搬（#614），车道照留
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": []}]})
        shutil.rmtree(tmp_root)
        self.assertEqual([ln["id"] for ln in C.collect(cfg)["lanes"]], ["tmpq/jobs/tmpq.txt"])
        self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))
        self.gone_long(q_key)

        # 2a) 若本轮实时探针失败（仅回退旧缓存 last_probe），不得误淘汰 reg_lanes.json
        cfg_rm = C.lanes_cfg(cfg, load_json(state_dir() / "snapshot.json", {}), sd, now + 5)
        C.build(cfg_rm, {"here": (None, "探针超时")}, PJ.out_dir("p1"), glob_snap=load_json(state_dir() / "snapshot.json", {}))
        self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))

        # 2b) 本轮实时探针正常返回（目录已删 → jobs_err=True）：立即收起并从 reg_lanes.json 淘汰
        snap2 = C.collect(cfg)
        self.assertEqual([ln["id"] for ln in snap2["lanes"]], [])
        self.assertNotIn(q_key, load_json(sd / "reg_lanes.json", {}))

        # 2c) 下一轮 lanes_cfg 与 probe_spec 彻底不再包含该队列与 explicit_jobs
        cfg_next = C.lanes_cfg(cfg, load_json(state_dir() / "snapshot.json", {}), sd, now + 60, save=False)
        self.assertEqual(cfg_next["queues"], [])
        spec_next = C.probe_spec(cfg_next, cfg_next["hosts"][0])
        self.assertEqual(spec_next["queues"], [])
        self.assertNotIn(q_key, spec_next["explicit_jobs"])

    def test_removed_reg_with_queued_and_failed_quiet_and_pruned(self):
        """#463：已 worker rm 撤除的废弃清单（磁盘仍有未跑完 queued / failed 行且无活跃进程）应立即收起并淘汰 reg_lanes.json，
        项目进入 no_work 不再误报 lock_dead / gpu_idle / wait_gone；同时守住已归还保留 returned_unfinished 与未读主机不误收起边界。"""
        from labmon import deploy as DP
        from labmon import waits as WT
        from labmon.state import load_json, save_json, state_dir

        now = time.time()
        # 构造一条包含 1 个 failed + 1 个 queued 且曾启动过队列锁（lock 指向已退出进程）的废弃清单
        abandoned = self.done_list("abandoned", 120, jobs=2, done=False)
        (abandoned / "state" / "j0.failed").write_text("")
        (abandoned / "state" / "lock").write_text("999999\n")
        q_key = C.list_path(str(abandoned), "jobs/abandoned.txt")
        self.regs(("here", "active", [("p1", str(abandoned), "jobs/abandoned.txt")]))
        cfg = self.cfg()
        sd = PJ.out_dir("p1") / ".labmon"

        # 准备已超期的 wait_state，使有未完成任务时会置 wait_gone_since 并升级未领走的异常
        with unittest.mock.patch.dict(DP.RUNNING, started=round(now) - 86400):
            WT.state_file(PJ.out_dir("p1")).parent.mkdir(parents=True, exist_ok=True)
            WT.state_file(PJ.out_dir("p1")).write_text(json.dumps({"wait_t": now - WT.WAIT_GONE_S - 120, "t": now - WT.WAIT_GONE_S - 120}))

            # 1) 登记仍在时：正常显示车道、存在未完成任务，置 wait_gone_since（仅真实故障告警升级为 both）
            snap1 = C.collect(cfg)
            self.assertEqual([ln["id"] for ln in snap1["lanes"]], ["abandoned/jobs/abandoned.txt"])
            self.assertIsNone(snap1["no_work_since"])
            self.assertIsNotNone(snap1["wait_gone_since"])
            self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))
            self.assertEqual({a["key"].split(":")[0] for a in snap1["alerts"]}, {"lock_dead"})
            self.assertTrue(any(a["key"].startswith("lock_dead:") and a["to"] == "both" for a in snap1["alerts"]))

            # 2) 主机本轮未读到（queues=None / unread）或全局快照缺 regs：reg_live 保持 True，绝不误收起
            save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": True, "t": 0, "queues": None}]})
            snap_unread = C.collect(cfg)
            self.assertEqual([ln["id"] for ln in snap_unread["lanes"]], ["abandoned/jobs/abandoned.txt"])
            self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))

            # 3) 模拟 labmon worker rm（here 的 queues 为空），磁盘废弃清单文件仍留着 queued / failed 行：
            #    登记不见不满 REG_GONE_S（可能只是在搬，#614）：车道照留；here 的 worker 在，算它在管，不报 lock_dead
            here_up = {"id": "here", "label": "here", "error": None, "worker_up": True, "worker_slow": False, "status": fake_status(host="here")}
            save_json(state_dir() / "snapshot.json", {"regs": [{"host": "here", "state": "active", "stale": False, "t": 0, "queues": []}], "hosts": [here_up]})
            snap_gap = C.collect(cfg)
            self.assertEqual([(ln["id"], ln["managed"]) for ln in snap_gap["lanes"]], [("abandoned/jobs/abandoned.txt", True)])
            self.assertFalse(any(a["key"].startswith("lock_dead:") for a in snap_gap["alerts"]))
            self.assertIn(q_key, load_json(sd / "reg_lanes.json", {}))
            #    满 REG_GONE_S 还不见：立即收起并从 reg_lanes.json 淘汰，项目进入 no_work，不再报 lock_dead / gpu_idle 且清 wait_gone_since
            self.gone_long(q_key)
            snap2 = C.collect(cfg)
            self.assertEqual(snap2["lanes"], [])
            self.assertIsNotNone(snap2["no_work_since"])
            self.assertIsNone(snap2["wait_gone_since"])
            self.assertNotIn(q_key, load_json(sd / "reg_lanes.json", {}))
            alert_kinds = {a["key"].split(":")[0] for a in snap2["alerts"]}
            self.assertFalse(alert_kinds & {"lock_dead", "gpu_idle"})

            self._check_returned_unfinished()

    def _check_returned_unfinished(self):
        from labmon.state import save_json, state_dir

        # 4) 边界：已归还主机上登记记录仍在（state == "returned"，reg_live == True）且有未完成任务：仍保留展示并照常报 returned_unfinished
        (self.d / "hosts.toml").write_text(
            f'[[hosts]]\nid = "here"\ndata_root = "{self.d / "data"}"\nshared = ["{self.d}"]\n\n'
            f'[[hosts]]\nid = "gone"\nssh = "nobody@invalid.example"\nreturned = "2026-11-04 18:40"\nshared = ["{self.d}"]\n'
        )
        ret_root = self.done_list("retq", 0, jobs=1, done=False)
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "here", "state": "active", "stale": False, "t": 0, "queues": []},
            {"host": "gone", "state": "returned", "stale": False, "t": 0,
             "queues": [{"root": str(ret_root), "jobs": "jobs/retq.txt", "project": "p1", "added": "2026-11-01 10:00"}]},
        ]})
        snap_ret = C.collect(self.cfg())
        self.assertEqual([ln["id"] for ln in snap_ret["lanes"]], ["retq/jobs/retq.txt"])
        self.assertTrue(any(a["key"].startswith("returned_unfinished:retq/jobs/retq.txt:gone:") for a in snap_ret["alerts"]))

    def test_prune_out_of_scope_hosts_drops_orphan_lanes(self):
        """#431：_prune_out_of_scope_hosts 删除范围外无活跃任务主机时，同步过滤 snap['lanes'] 消除孤儿车道。"""
        snap = {
            "hosts": [
                {"id": "srv-in", "ok": True},
                {"id": "srv-oos", "ok": True, "out_of_scope": True},
            ],
            "lanes": [
                {"id": "in/q.txt", "host": "srv-in", "unfinished": 1, "total": 1, "done": 0},
                {"id": "oos/q.txt", "host": "srv-oos", "unfinished": 0, "total": 0, "done": 0, "managed": False},
            ],
            "jobs": [],
            "history": [{"host": "srv-in", "t": 1}, {"host": "srv-oos", "t": 1}],
            "alerts": [],
        }
        C._prune_out_of_scope_hosts(snap, "p1", {})
        self.assertEqual([h["id"] for h in snap["hosts"]], ["srv-in"])
        self.assertEqual([ln["id"] for ln in snap["lanes"]], ["in/q.txt"])
        self.assertEqual([x["host"] for x in snap["history"]], ["srv-in"])


if __name__ == "__main__":
    unittest.main()
