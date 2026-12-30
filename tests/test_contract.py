"""看板 ↔ worker 的契约测试：起真的 worker 在临时目录里跑出 status.json、usage.jsonl、events.jsonl，再让看板按真实路径读它们，
走完 项目看板（probe.worker_view → collect.build）→ 工作台（overview.fetch → overview.collect，含 sched_view、occupancy）→ 渲染两页 的整条链。

断言页面要用的字段都在、类型对（running[].t0、done[].t0 / t1、waiting[].pos / start、sched.projects 各键、plan.lanes），
项目 id 一路是 worker 写的 project，给页面的快照里没有文字时刻（start / end）。字段改名只改了一边、页面永远走空分支、死字段堆积，
这类问题以后在这里失败。

    python -m unittest tests.test_contract -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import WORKER, gate, isolated, register, release, skip_on_windows, worker_env  # noqa: E402
from tests.sizes import LargeTest, SmallTest  # noqa: E402
from tests.worker.helpers import wait_until  # noqa: E402

from labmon import collect as C  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import probe as P  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon.config import STALE_S, load  # noqa: E402
from labmon.state import state_dir  # noqa: E402
from labmon.serve import Overview, Project  # noqa: E402

NUM = (int, float)
TEXT_TIME = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?$")


def text_times(x, path="") -> list[str]:
    """数据里所有长得像 YYYY-MM-DD HH:MM[:SS] 的字符串的位置（看板只认 epoch 秒，这种字段不该再有）。"""
    if isinstance(x, dict):
        return [p for k, v in x.items() for p in text_times(v, f"{path}.{k}")]
    if isinstance(x, list):
        return [p for i, v in enumerate(x) for p in text_times(v, f"{path}[{i}]")]
    return [path] if isinstance(x, str) and TEXT_TIME.match(x) else []


@skip_on_windows("依赖 POSIX bash 任务与 os.killpg 进程组信号")
class ContractTest(LargeTest):
    """两个项目各一条队列：pa 的 a0（不用卡）跑完、a1 等卡，pb 的 b1 占着卡在跑；卡只放得下一个 30 GiB 的任务。"""

    def setUp(self):
        self.d = isolated(self, lan="on", reset_overview=True).resolve()
        self.env = worker_env(self.d)
        self.home = self.d / "home" / "hosts" / "t"
        (self.d / "hosts.toml").write_text(f'[[hosts]]\nid = "t"\nworker_home = "{self.d / "home"}"\n')
        # 第一轮 a0（不用卡）与 b1 一起放行，a0 立刻跑完；第二轮 a1 要的显存 b1 占着：等。看板读的那几秒 worker 被 SIGSTOP 冻住、状态不变，
        # b1 停在闸门上一直跑着（不靠它睡得久：CI 慢时会在看板读完之前跑完）
        self.roots = {"pa": self.queue("pa", ["# labmon: per_host=1", "a0|true   # gpus=0 est_min=1", "a1|sleep 0.5   # vram=30 est_min=1"]),
                      "pb": self.queue("pb", [f"b1|{gate(self.d)}   # vram=30 est_min=1"])}
        self.cfgs = {pid: self.project(pid) for pid in self.roots}
        self.worker = subprocess.Popen([sys.executable, str(WORKER), "run", "--host", "t", "--replace"], env=self.env)
        if sys.platform == "darwin":
            self._worker_command_fixture()

    def _worker_command_fixture(self):
        """沙箱禁用 ps 时，仅为本用例启动的 worker 提供真实启动参数，探针仍须核对锁 PID 和进程存活。"""
        import shlex
        from unittest.mock import patch
        pid = self.worker.pid
        try:
            probe = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True)
        except PermissionError:
            pass
        else:
            if probe.returncode == 0:
                return
        ps = self.d / "ps"
        args = shlex.quote(shlex.join(self.worker.args))
        ps.write_text(f'#!/bin/sh\n[ "$*" = "-p {pid} -o args=" ] || exit 1\nprintf "%s\\n" {args}\n', encoding="utf-8")
        ps.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=str(self.d) + os.pathsep + os.environ["PATH"]))

    def tearDown(self):
        try:
            os.kill(self.worker.pid, signal.SIGCONT)
        except OSError:
            pass
        self.worker.terminate()
        self.worker.wait()

    def queue(self, pid, lines):
        root = self.d / pid
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("\n".join(lines) + "\n")
        (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n")
        r = subprocess.run([sys.executable, str(WORKER), "add", str(root), "jobs/q.txt", "--project", pid, "--host", "t"], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return root

    def project(self, pid):
        """项目 pid 的 monitor.toml：主机 t（本机、不经 ssh；worker_home 从用户级主机清单合并进来）、一条队列；登记到看板上（#161）。"""
        cfg = self.d / pid / "monitor.toml"
        cfg.write_text(f'id = "{pid}"\ntitle = "项目 {pid}"\n[[hosts]]\nid = "t"\n'
                       f'[[queues]]\nid = "q"\nroot = "{self.roots[pid]}"\njobs = "jobs/q.txt"\n')
        register(cfg)
        return cfg

    def status(self):
        try:
            return json.loads((self.home / "status.json").read_text())
        except (OSError, ValueError):
            return {}

    def chain(self):
        """看板读一遍：项目看板各采集一次 → 工作台采集（含 sched_view、occupancy）；返回 (各项目快照, proj_info, 工作台快照)。"""
        snaps = {pid: C.collect(load(cfg)) for pid, cfg in self.cfgs.items()}
        info = Overview([Project(pid) for pid in self.cfgs]).proj_info()
        return snaps, info, O.collect(info)

    def check_js(self, html: Path):
        """抽出页面里的可执行 <script>，node --check 能过；离线 JSON 数据块单独校验可解析。"""
        node = shutil.which("node")
        if not node:
            self.skipTest("没有 node")
        text = html.read_text()
        for raw in re.findall(r'<script\b[^>]*\btype=["\']?application/json\b[^>]*>(.*?)</script>', text, re.S):
            json.loads(raw)
        for i, body in enumerate(re.findall(r"<script(?![^>]*\b(?:src=|type=[\"']?application/json\b))[^>]*>(.*?)</script>", text, re.S)):
            f = html.with_name(f"{html.stem}_{i}.js")
            f.write_text(body)
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_fields_flow_through(self):
        # 排期在采样心跳之后异步发布，等到对应的等待行进入计划再冻结。
        def ready():
            s = self.status()
            if not (s.get("running") and s.get("waiting") and (self.home / "usage.jsonl").exists()):
                return False
            wait = s["waiting"][0]
            return any(ln["project"] == wait["project"] and any(j["name"] == wait["name"] for j in ln["jobs"])
                       for ln in s["plan"]["lanes"])

        self.assertTrue(wait_until(ready, timeout=20), "未同时观察到运行、等卡、用量记录和对应排期")
        os.kill(self.worker.pid, signal.SIGSTOP)              # 冻住 worker：读的这几秒状态不变（任务进程照跑）
        try:
            st0 = self.status()
            self.assertLessEqual(st0["settled_through"], time.monotonic())
            snaps, info, snap = self.chain()
        finally:
            os.kill(self.worker.pid, signal.SIGCONT)
        run, wait = st0["running"][0], st0["waiting"][0]
        self.assertEqual({run["project"], wait["project"]}, {"pa", "pb"})

        w = self._assert_host(snap, run, wait)
        self._assert_plan(snap, run, wait, w)
        self._assert_schedule(snap, run, wait)
        self._assert_projects(snaps, info, snap, run, wait, w)
        self._assert_pages()
        self._assert_finished(run, wait)

    def _assert_host(self, snap, run, wait):
        # ---- 工作台快照里这台主机：worker 写的字段原样到页面，项目 id 就是登记的 ----
        h = snap["hosts"][0]
        self.assertEqual((h["id"], h["worker_up"], h["status_error"], h["error"]), ("t", True, None, None))
        self.assertIsInstance(h["clock"], int)
        st = h["status"]
        j = st["running"][0]
        self.assertEqual((j["name"], j["project"], j["link"]), (run["name"], run["project"], run["project"]))   # 看板上有这个项目：链到项目页
        self.assertIsInstance(j["t0"], NUM)
        self.assertLess(time.time() - j["t0"], 60)
        self.assertNotIn("start", j)
        self.assertEqual(j["gpus"], ["GPU-aaa"])
        self.assertEqual((st["kafight"], st["watchdogs"]), (None, {"frozen": [], "seen": []}))           # 保活没被拉起、不是借来的
        self.assertEqual(st["keepalive"], {"ctl": True, "why": None, "stuck": None, "mine": None})                                     # 假 ka.sh：worker 管保活，有任务要卡、没有不拉起的原因（#61）
        self.assertIn("throttle", st)                                                                    # CPU 限流（#39）：测试里读不到 cpu.stat，没在限流为 None
        self.assertIsNone(st["throttle"])
        self.assertIsInstance(st["ka_stop"], NUM)                                                        # 有任务要卡：worker 停着保活，停它的时刻（重启时找回，#124）
        for k in ("pid", "cmd", "tail", "log", "use", "est", "hold", "kind", "queue", "root", "cpus", "io", "io_sus", "cpu_fit", "vrel"):   # 任务卡展开要用的（vrel：显存已让出，#582）
            self.assertIn(k, j)
        self.assertIsNone(j["cpu_fit"])                                                                  # 开跑不满 10 分钟：不判核数给多给少（#46）
        self.assertLessEqual({"cpus", "cpu_src"}, set(j["est"]))                                       # CPU 估计与记账（主机页 CPU 一行、任务详情）
        self.assertIsInstance(j["acct"]["cpu"], NUM)
        self.assertLessEqual({"ram", "margin", "gpus", "cpu", "cpu_cap", "other_cpu", "keep", "owner"}, set(st["room"]))   # 测试里读不到配额：cpu、cpu_cap 为 None；owner 不放的卡、other_cpu（fit 用）
        self.assertLessEqual({"now", "m10", "h1", "cov"}, set(st["gpu_busy"]["GPU-aaa"]))               # 各卡的吃满程度（#51）：页面上的利用率
        self.assertEqual([b["i"] for b in h["busy"]], [g["i"] for g in st["info"]["gpus"]])              # 主机项的 busy（overview.gpu_busy）与 info.gpus 一一对应
        w = st["waiting"][0]
        self.assertEqual((w["name"], w["project"], w["link"], w["held"], w["dep"]), (wait["name"], wait["project"], wait["project"], None, None))
        self.assertEqual(w["pos"]["n"], 1)                                                              # 排位：等待表“排第几”
        self.assertIsInstance(w["start"], NUM)                                                            # 推演里预计开始（epoch 秒）
        self.assertGreaterEqual(w["start"], j["t0"])
        self.assertIsInstance(w["since"], NUM)
        self.assertIn("显存", w["why"])
        self.assertIsNone(w["cpu_wait"])                                                                 # 没被 CPU 挡：不告警
        self.assertLessEqual({"cpus", "cpu_src"}, set(w["est"]))
        d = h["done"]
        self.assertEqual([(r["name"], r["project"], r["link"]) for r in d], [("a0", "pa", "pa")])
        self.assertTrue(isinstance(d[0]["t0"], int) and isinstance(d[0]["t1"], int) and d[0]["t0"] <= d[0]["t1"])
        self.assertFalse({"start", "end"} & set(d[0]))
        self.assertEqual((d[0]["rc"], d[0]["gpus"], d[0]["wait"]), ("0", [], 0.0))
        self.assertLessEqual({"cores_peak", "rd_peak", "wr_peak", "rd_b", "wr_b", "cpus", "io"}, set(d[0]))      # CPU 与读写的测量、清单提示（期 1 只记录）
        self.assertIsNone(d[0]["oom"])                                                                    # 失败是不是 OOM（#62）：跑成功的为 None
        self.assertEqual(set(st["info"]["press"]), {"thr", "psi", "nfs", "disk"})                         # 主机压力：读不到的项为 None（测试里没有假 /proc）
        self.assertIsNone(st["info"]["rootfs"])                                                           # 根盘开机以来的新写入（#149）：测试里根盘指到不存在的目录
        self.assertEqual(set(st["storage"]), {"t", "local", "own", "wrote", "projects"})                  # 本地盘（LocalDisk.summary）：测不准时只扫 labmon 目录，wrote 为 None
        self.assertIsNone(st["storage"]["wrote"])
        self.assertEqual(text_times(st) + text_times(d), [])                                              # 状态里没有文字时刻
        return w

    def _assert_plan(self, snap, run, wait, w):
        st = snap["hosts"][0]["status"]
        # 队列与推演：lanes 带 root / queue / project，jobs 的 t0 / t1 是 epoch 秒、gpus 是卡序号；等着的写明等谁
        self.assertEqual({q["project"] for q in st["queues"]}, {"pa", "pb"})
        for q in st["queues"]:
            self.assertEqual(set(q), {"root", "jobs", "gpus", "project", "stop", "empty", "sleeping", "empty_since", "added_t", "dur", "par", "per_host"})
            self.assertEqual(q["per_host"], 1 if q["project"] == "pa" else None)
            self.assertIsInstance(q["added_t"], int)                                                      # 登记时刻（epoch 秒）：看板在同一清单登记在两台时取晚的（#94）
        lanes = {ln["project"]: ln for ln in st["plan"]["lanes"]}
        self.assertEqual(set(lanes), {"pa", "pb"})
        for ln in lanes.values():
            self.assertLessEqual({"root", "queue", "project", "kind", "jobs", "stuck", "stuck_dep"}, set(ln))
            self.assertIsNone(ln["stuck_dep"])                                                            # 停在依赖上的那一行（#183）；都排上了为 null
            for x in ln["jobs"]:
                self.assertIsInstance(x["t0"], int)
                self.assertTrue(x["t1"] is None or isinstance(x["t1"], int))
                self.assertEqual(x["gpus"], [0])
        pr, pw = lanes[run["project"]]["jobs"][0], lanes[wait["project"]]["jobs"][0]
        self.assertEqual((pr["name"], pr["run"]), (run["name"], True))
        self.assertEqual((pw["name"], pw["after"]), (wait["name"], [[run["project"], run["name"]]]))
        self.assertAlmostEqual(pw["t0"], w["start"], delta=1)                                             # 等待表的预计开始取自推演
        self.assertEqual(set(st["share"]), {"pool", "wait_cap_min", "half_life_h", "weight", "use", "cuse", "contended", "wait", "run"})
        self.assertIsNone(st["share"]["pool"])
        self.assertEqual(st["share"]["run"][0][0], run["project"])
        self.assertIsInstance(st["share"]["run"][0][4], list)
        self.assertIsInstance(st["share"]["contended"], bool)
        self.assertIsInstance(st["share"]["wait"], list)
        for ln in st["todo"]:                                                                             # 还会跑的（list_state）：别的主机按它认依赖
            self.assertEqual(set(ln), {"project", "root", "queue", "jobs", "deps", "held", "gang"})   # gang：成组的行 {任务: [组名, 人数]}（#180）
        self.assertEqual({(ln["project"], ln["queue"]) for ln in st["todo"]}, {(q["project"], q["jobs"]) for q in st["queues"]})
        self.assertNotIn("offers", st)                                                                    # 挪法已删（#671 PR4b）：状态里没有 offers、快照里没有 rebalance
        self.assertNotIn("rebalance", snap)

    def _assert_schedule(self, snap, run, wait):
        # ---- 调度卡：各项目一行、键齐全 ----
        S = snap["sched"]
        self.assertIsInstance(S["cap_min"], NUM)
        self.assertIsInstance(S["hl_h"], NUM)
        self.assertIsInstance(S["use_sum"], NUM)
        self.assertIsInstance(S["cuse_sum"], NUM)
        self.assertIsInstance(S["contended"], bool)
        self.assertEqual(S["crank_n"], 0)
        sp = {p["id"]: p for p in S["projects"]}
        self.assertEqual(set(sp), {"pa", "pb"})
        for p in sp.values():
            self.assertEqual(set(p), {"id", "person", "pk", "puse", "pw", "crank", "gpu_active", "w", "use", "cards", "queued", "waiting", "wait_avg", "wait_n", "focus", "paused", "totals", "totals_by_host"})
            self.assertIsNone(p["crank"])
            self.assertIsInstance(p["gpu_active"], bool)
            self.assertLessEqual({"gpu_h", "cpu_h", "jobs"}, set(p["totals"]))
            self.assertIsInstance(p["totals_by_host"], dict)
        self.assertEqual((sp[wait["project"]]["waiting"], sp[wait["project"]]["queued"]), (1, 1))
        self.assertGreater(sp[run["project"]]["cards"], 0)
        self.assertEqual((sp["pa"]["wait_n"], sp["pa"]["wait_avg"]), (1, 0.0))                             # a0 一来就放行：等待 0 分钟

        # ---- 占用（时间线）：已跑的（含非占位纯 CPU 任务 a0，#207）取用量记录，在跑与排队的来自推演，车道名是项目看板定的 ----
        occ = {x["n"]: x for x in snap["occ"]["t"]}
        self.assertEqual(set(occ), {"a0", run["name"], wait["name"]})
        for x in occ.values():
            self.assertLessEqual({"p", "n", "lane", "t0", "t1", "g", "st"}, set(x))
            self.assertEqual((x["lane"], x["g"]), ("车道 1", [] if x["n"] == "a0" else [0]))
        self.assertEqual((occ["a0"]["st"], occ[run["name"]]["st"], occ[wait["name"]]["st"], occ[wait["name"]]["after"]), ("done", "run", "plan", [[run["project"], run["name"]]]))
        self.assertEqual(text_times(snap["occ"]) + text_times(S), [])

    def _assert_projects(self, snaps, info, snap, run, wait, w):
        # ---- 项目看板：worker_view 认出它在管的队列，快照里排队任务的预计时间只取推演 ----
        key = lambda pid: os.path.normpath(str(self.roots[pid] / "jobs" / "q.txt"))   # noqa: E731
        wv = P.worker_view(str(self.home / "status.json"), STALE_S)
        self.assertEqual(set(wv), {key("pa"), key("pb")})
        self.assertEqual((wv[key(wait["project"])]["wait"], wv[key(wait["project"])]["held"], wv[key(wait["project"])]["dep"]), (wait["why"], None, None))
        self.assertIsNone(wv[key(run["project"])]["wait"])
        self.assertEqual(wv[key(wait["project"])]["plan"][wait["name"]]["after"], [[run["project"], run["name"]]])
        self.assertTrue(wv[key(run["project"])]["plan"][run["name"]]["run"])
        pa, pb = snaps["pa"], snaps["pb"]
        self.assertEqual((pa["id"], pb["id"]), ("pa", "pb"))
        jobs = {j["id"]: j for s in snaps.values() for j in s["jobs"]}
        self.assertEqual({k: v["status"] for k, v in jobs.items()}, {"a0": "done", run["name"]: "running", wait["name"]: "queued"})
        self.assertTrue(isinstance(jobs["a0"]["end_ts"], NUM) and isinstance(jobs["a0"]["actual_min"], NUM))
        self.assertTrue(isinstance(jobs[run["name"]]["start_ts"], NUM) and isinstance(jobs[run["name"]]["eta_ts"], NUM))
        self.assertAlmostEqual(jobs[wait["name"]]["plan_start_ts"], w["start"], delta=1)
        self.assertEqual(jobs[wait["name"]]["after"], [[run["project"], run["name"]]])
        self.assertEqual((jobs[wait["name"]]["dur_min"], jobs[wait["name"]]["dur_src"]), (1.0, "清单估时"))
        lane = {s["id"]: s["lanes"][0] for s in snaps.values()}
        self.assertEqual(lane["pa"]["per_host"], 1)
        self.assertEqual((lane[wait["project"]]["managed"], lane[wait["project"]]["waiting"], lane[wait["project"]]["label"]), (True, wait["why"], "车道 1"))
        self.assertTrue(lane[run["project"]]["alive"])
        self.assertEqual((lane["pa"]["root"], lane["pa"]["queue"]), (str(self.roots["pa"]), "jobs/q.txt"))   # 工作台按它给 worker 的任务标车道名
        self.assertEqual([a["key"] for s in snaps.values() for a in s["alerts"]], [])
        # proj_info 把项目看板算的预计结束带给工作台，工作台再写进 worker 的 eta.json（键是 项目|任务，worker 的 load_eta 按它认）
        pi = {p["id"]: p for p in info}
        self.assertEqual(pi["pa"]["lanes"], [{"host": "t", "root": str(self.roots["pa"]), "queue": "jobs/q.txt", "label": "车道 1",
                                               "unfinished": 1, "returned": None, "run": 0}])   # 项目「管理」抽屉要的未完成、在跑几个（#93）
        # 登记的全局视图（#93）：在用主机取 worker 状态里的 queues，项目 id 是 worker add --project 写的
        self.assertEqual([(x["host"], x["state"], sorted((q["project"], q["jobs"]) for q in x["queues"])) for x in snap["regs"]],
                         [("t", "active", [("pa", "jobs/q.txt"), ("pb", "jobs/q.txt")])])
        self.assertEqual({q["project"]: q.get("per_host") for q in snap["regs"][0]["queues"]}, {"pa": 1, "pb": None})
        self.assertEqual([r["id"] for r in pi[run["project"]]["running"]], [run["name"]])
        eta = json.loads((self.home / "eta.json").read_text())
        self.assertEqual(list(eta["jobs"]), [f"{run['project']}|{run['name']}"])
        self.assertEqual(eta["prog"], [])
        self.assertAlmostEqual(eta["jobs"][f"{run['project']}|{run['name']}"], jobs[run["name"]]["eta_ts"], delta=60)
        sj = json.loads((self.home / "sched.json").read_text())
        self.assertEqual(sj, {"owner": {k: sj["owner"]["pa"] for k in ("pa", "pb")}})   # 没有 [sched]；两个项目都归管理员、算一个人（#23）
        pi = {p["id"]: p for p in Overview([Project(pid) for pid in self.cfgs]).proj_info()}
        self.assertEqual((pi["pa"]["alerts"], pi["pa"]["alert_msgs"]), (0, []))

    def _assert_pages(self):
        # ---- 两个页面渲染出来脚本仍合法，数据按 epoch 内联 ----
        ov = state_dir() / "index.html"
        self.assertIn('"t0":', ov.read_text())
        self.assertNotIn('"start": "20', ov.read_text())
        self.check_js(ov)
        self.check_js(PJ.out_dir("pa") / "index.html")

    def _assert_finished(self, run, wait):
        # ---- 都跑完以后：done 三行、占用条按本机存的用量记录画（带卡序号 gi），没有在跑的 ----
        release(self.d)

        def finished():
            done = all((self.roots[p] / "state" / f"{n}.done").exists() for p, n in (("pa", "a1"), ("pb", "b1")))
            return done and self.status().get("running") == []

        self.assertTrue(wait_until(finished, timeout=40), "任务未全部完成")
        snaps, info, snap = self.chain()
        h = snap["hosts"][0]
        self.assertEqual(sorted((r["name"], r["project"]) for r in h["done"]), [("a0", "pa"), ("a1", "pa"), ("b1", "pb")])
        for r in h["done"]:
            self.assertTrue(isinstance(r["t0"], int) and isinstance(r["t1"], int) and not {"start", "end"} & set(r))
        self.assertEqual((h["status"]["running"], h["status"]["waiting"]), ([], []))
        self.assertEqual({q["empty"] for q in h["status"]["queues"]}, {True})
        from labmon import store as DB
        rows = [r for _, r in DB.query_usage(hosts=["t"])]
        self.assertEqual([(r["n"], r["p"], r["gi"], r["st"]) for r in rows], [("a0", "pa", [], "done"), (run["name"], run["project"], [0], "done"), (wait["name"], wait["project"], [0], "done")])
        occ = {x["n"]: x for x in snap["occ"]["t"]}
        self.assertEqual({(x["st"], x["lane"]) for x in occ.values()}, {("done", "车道 1")})
        self.assertEqual({k: x["g"] for k, x in occ.items()}, {"a0": [], run["name"]: [0], wait["name"]: [0]})   # a0 纯 CPU 保留 g=[]（#207）
        self.assertEqual(snap["sched"]["projects"] and {p["id"]: p["cards"] for p in snap["sched"]["projects"]}, {"pa": 0, "pb": 0})
        self.assertEqual({j["status"] for s in snaps.values() for j in s["jobs"]}, {"done"})
        self.assertEqual(text_times(h["status"]) + text_times(h["done"]), [])
        # 项目“暂时没实验”看的是工作台上一轮快照里 worker 的 running / waiting：工作台采过空的这一轮后，项目下一次采集才标
        self.assertEqual([s["no_work_since"] for s in snaps.values()], [None, None])
        again = [C.collect(load(cfg)) for cfg in self.cfgs.values()]
        self.assertTrue(all(s["no_work_since"] for s in again))
        # 跑空了给实验会话一条 no_work:<起点>（#43/#1146：未曾挂 wait 或活跃 wait 时只给会话，不进页面告警数）
        for s in again:
            a = next(a for a in s["alerts"] if a["key"].startswith("no_work:"))
            self.assertEqual((a["key"], a["to"]), (f"no_work:{round(s['no_work_since'])}", "agent"))
            self.assertIn("没有活了", a["msg"])


class RamContractTest(SmallTest):
    def test_live_ram_shrink_fields_have_no_text_times(self):
        """契约校验：room.ram_shrink_off、running[].ram_shrunk/ram_fit、waiting[].pos 均不含文字时刻。"""
        st = {
            "t": 1793800000, "room": {"ram": 40.0, "margin": 8.0, "ram_shrink_off": "近期容器 OOM 冷却中", "ram_oom_until": 1793821600},
            "running": [{"name": "a1", "t0": 1793797000, "acct": {"ram": 6.0, "vram": 4096, "cpu": 2.0},
                         "ram_shrunk": {"from": 24.0, "to": 6.0, "peak": 2.0},
                         "ram_fit": {"peak": 2.0, "ram": 24.0, "sug": 4, "by": "name", "cls": "a"}}],
            "waiting": [{"name": "b1", "code": "ram_est", "since": 1793780000,
                         "why": "内存不够：要 16.0 GiB（提示值）+ 余量 8.0 GiB；实际物理内存充裕，是在跑的 1 个手写 ram= 任务记账共 24 GiB（实测峰值共 2.0 GiB），稳定满 30 分钟后将按实测安全收缩",
                         "pos": {"n": 2, "barrier": False}}],
        }
        self.assertEqual(text_times(st), [])


class P2aEtaContractTest(SmallTest):
    """#920 P2a 跨平台契约校验（无 POSIX 子进程依赖，Windows 与 Linux 均执行）。"""

    def test_p2a_ext_reg_and_eta_hi_contract_no_text_times(self):
        """#920 P2a 契约校验：press.jsonl ext、shared_room.ext_reg、plan.lanes[].eta_hi 与项目快照 eta_hi 均无文字时刻且符合纯数字白名单。"""
        from labmon.worker.pure import clean_eta_hi
        t0 = 1793800000
        payload = {
            "press": {"t": t0, "thr": 0.0, "ext": {"v": {"0": 16384}, "b": [0], "r": 8.0, "c": 2.0, "w": 1}},
            "status": {
                "t": t0,
                "shared_room": {"cards": [[0, 48000.0, 10000.0, "u"]], "ext_reg": [t0 + 1800, [[0, 48000.0, 38000.0, 1]], 6.0, 1.5, 1]},
                "plan": {"t": t0, "lanes": [{"project": "pa", "jobs": [{"name": "j1", "t0": t0, "t1": t0 + 3600}], "eta_hi": t0 + 7200}]},
            },
            "snapshot": {"all_done_ts": t0 + 3600, "eta_hi": t0 + 7200, "lanes": [{"id": "l1", "eta_ts": t0 + 3600, "eta_hi": t0 + 7200}]},
        }
        self.assertEqual(text_times(payload), [])
        self.assertEqual(clean_eta_hi(t0 + 7200.4, t0 + 3600), t0 + 7200)
        for bad in (None, True, "1793807200", float("nan"), float("inf"), -1, t0 + 3600, t0 + 1800):
            self.assertIsNone(clean_eta_hi(bad, t0 + 3600))


if __name__ == "__main__":
    unittest.main()
