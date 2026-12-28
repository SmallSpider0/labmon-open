"""实验会话的只读命令（#52）：labmon status、disk、records 经看板接口（GET /api/project/<id>/…），看板排版、命令行原样打出，--json 打原始数据；
普通用户只看自己的项目，没登记的退出 3；备用看板让命令行接着找主那台。skill 里不再叫会话看页面或自己 curl。

    python -m unittest tests.test_reads -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, host_entry, host_table_rows, make_token, register  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402

from labmon import __main__ as M  # noqa: E402
from labmon import api  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon.config import GIB  # noqa: E402
from labmon.records import log_events  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def run(argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = M.main(argv)
    return rc, out.getvalue(), err.getvalue()


class SkillReadTest(SmallTest):
    def test_skill_uses_commands_not_pages(self):
        # skill 里不再叫会话看页面、自己 curl：要读的都换成命令（#52）。叫用户在页面上做的（权重、归档）可以提。
        documents = [p.read_text(encoding="utf-8") for p in (ROOT / "skills" / "lab-experiments").glob("*.md")]
        text = "\n".join(documents)
        for bad in ("curl", "#/log", "snapshot.json", "主机页", "组内服务器页", "记录页", "项目页「", "项目页车道", "项目页多", "项目页时间线", "labmon fleet", "labmon service"):
            self.assertFalse(bad in text, f"skill 里还有 {bad}")
        self.assertNotRegex(text, r"(?i)\b(?:hosts?|fleet|records?|project|team servers?) page\b")
        for need in ("labmon status", "labmon disk", "labmon records", "$LABMON_CACHE"):
            self.assertTrue(need in text, f"skill 里没有 {need}")


class ReadsTest(MediumTest):
    def setUp(self):
        self.enterContext(mock.patch("labmon.dist.version", return_value="dev"))
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state"), "LABMON_HOSTS": NO_HOSTS, "LABMON_LAN": "on",
                                                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        (self.d / "proj").mkdir()
        self.cfg = self.d / "proj" / "monitor.toml"
        self.cfg.write_text('id = "p1"\ntitle = "示例"\n')
        register(self.cfg)
        self.now = time.time()
        self.snap()

    def snap(self, **kw):
        now = self.now
        s = {"id": "p1", "title": "示例", "generated": now - 120, "all_done_ts": now + 7200, "thresholds": {"stale_s": 420},
             "hosts": [{"id": "h1", "label": "h1（A6000）", "ok": True, "gpus": [{"index": 0, "util": 97, "mem_used": 30720, "mem_total": 46068}],
                        "mounts": [{"path": "/tmp", "label": "容器 /tmp", "avail_gb": 24.9}]},
                       {"id": "h2", "label": "h2", "ok": False, "error": "连不上", "last_ok": now - 900},
                       {"id": "h3", "label": "h3", "returned": now - 86400},
                       {"id": "pool", "label": "算力池", "pool": True, "ok": True, "error": None}],
             "lanes": [{"id": "L1", "label": "车道 1", "host": "h1", "queue": "jobs/a.txt", "alive": True, "managed": True, "total": 5, "done": 2,
                        "failed": 1, "unfinished": 2, "eta_ts": now + 7200, "logs_dir": "/data/p1/_logs"},
                       {"id": "L2", "label": "车道 1", "host": "h2", "queue": "jobs/b.txt", "managed": True, "total": 3, "done": 0, "unfinished": 3,
                        "stuck": "放不下：要 60 GiB 显存"}],
             "jobs": [{"id": "train_s1", "lane": "L1", "status": "running", "progress": [50, 200], "elapsed_min": 30, "eta_ts": now + 3600,
                       "eta_source": "近期速度", "last_line": "PROGRESS 50/200 loss=0.3", "log_mtime": now - 60},
                      {"id": "train_s2", "lane": "L1", "status": "queued", "plan_start_ts": now + 3600, "eta_ts": now + 7200},
                      {"id": "big", "lane": "L2", "status": "queued", "plan_start_ts": None},
                      {"id": "train_s0", "lane": "L1", "status": "failed", "end_ts": now - 600, "killed": 137, "last_line": "Killed"}],
             "groups": [{"id": "E1", "label": "E1 训练", "status": "运行中", "total": 5, "done": 2, "failed": 1, "running": 1, "queued": 1,
                         "eta_ts": now + 7200, "ratios": [{"cls": "train", "k": 0.8}]}],
             "alerts": [{"key": "failed:train_s0", "to": "agent", "msg": "train_s0 失败"}, {"key": "host_down:h2", "to": "user", "msg": "h2 连不上"}]}
        s.update(kw)
        save_json(PJ.out_dir("p1") / "snapshot.json", s)

    def glob(self, **kw):
        g = {"generated": self.now, "hosts": [{"id": "h1", "worker_up": True, "status": {
            "running": [{"project": "p1", "name": "train_s1", "use": {"cores": 3.25}}, {"project": "other", "name": "train_s1", "use": {"cores": 9}}],
            "info": {"gpus": [{"i": 0, "uuid": "GPU-a"}]}, "keepalive": {"ctl": True, "why": None},
            "gpu_procs": [{"hpid": 5300, "pid": 300, "mb": 6886, "uuid": "GPU-a", "owner": "keepalive", "ka": False, "t0": self.now - 600}]}},
            {"id": "h2", "worker_up": False, "status": {"keepalive": {"ctl": True, "why": None}}}]}
        g.update(kw)
        save_json(state_dir() / "snapshot.json", g)

    def _offline_reads(self):
        who = U.Ident("amy", "admin", frozenset({"read", "project"}), "token", "test")

        def call(method, path, body, **kwargs):
            code, payload = self._request(who, path)
            self.assertEqual(code, 200)
            return payload

        self.enterContext(mock.patch.object(M.client, "call", side_effect=call))

    def test_failed_tail_limit(self):
        self._offline_reads()
        self.glob()
        self.snap(jobs=[dict(id="bad", lane="L1", status="failed", last_line="错\n" + "字" * 300)])
        rc, out, err = run(["status", "p1"])
        self.assertEqual(rc, 0, err)
        self.assertIn("错 " + "字" * 157 + "…；日志", out)
        self.assertNotIn("字" * 158, out)

    def test_records_detail_limits(self):
        self._offline_reads()
        details = ["甲\n乙\n丙\n丁", "长" * 210]
        for i, detail in enumerate(details):
            log_events([dict(kind="renew", hosts=["h1"], msg="续租", detail=detail)], self.now - 10 + i)
        rc, out, err = run(["records", "p1"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.count("--full"), 2)
        self.assertIn("甲\n      乙\n      丙…", out)
        self.assertNotIn("丁", out)
        self.assertLessEqual(len(next(x.strip() for x in out.splitlines() if "长" in x)), 200)
        full = run(["records", "p1", "--full"])[1]
        for detail in details:
            self.assertIn(detail.replace("\n", "\n      "), full)
        self.assertEqual([r["detail"] for r in json.loads(run(["records", "p1", "--json"])[1])], details[::-1])

    def test_status_prints_project_overview(self):
        board(self)
        self.glob()
        rc, out, err = run(["status", "-c", str(self.cfg)])
        self.assertEqual(rc, 0, err)
        for s in ("示例（p1）快照", "（2 分钟前）", "预计全部跑完", "h1（A6000）：正常；卡 0 97% 30.0/45 GiB", "h2：连不上：连不上", "h3：已归还", "算力池：交给池、还没放到哪台的清单在这里等",
                  "车道 1（h1，jobs/a.txt）：2/5 跑完，失败 1；预计", "车道 1（h2，jobs/b.txt）：0/3 跑完", "推演排不上：放不下：要 60 GiB 显存",
                  "train_s1（车道 1（h1））：进度 50/200，已跑 30 分钟，预计", "（近期速度）", "CPU 3.2 核", "日志 1 分钟前：PROGRESS 50/200 loss=0.3",
                  "排队（2 个）", "train_s2（车道 1（h1））：预计", "big（车道 1（h2））：推演不出何时开始",
                  "train_s0（车道 1（h1））", "退出码 137", "日志 /data/p1/_logs/train_s0.log",
                  "E1 训练：运行中，2/5 跑完，1 在跑，1 排队，失败 1", "train 实际/估时 ×0.80",
                  "告警（2 条）", "[failed:train_s0] train_s0 失败", "[host_down:h2] h2 连不上（要用户处理）"):
            self.assertIn(s, out)
        self.assertNotIn("看板没在采集", out)
        # 这台的保活（#61）：nvidia-smi 里的 PID 对得上；连不上、worker 不在的主机不报；#197 同时附他项聚合数
        self.assertIn("h1（A6000）：正常；卡 0 97% 30.0/45 GiB；他项 1 跑\n    GPU 保活：在跑（", out)
        self.assertIn("PID 5300（容器内 300），卡 0 占 6.7 GiB；有任务要卡时 worker 自动停", out)
        self.assertEqual(out.count("GPU 保活"), 1)
        # 这台的 CPU 配额与已记的核（#112，同 worker status 的 cpu_line）；worker 不在的主机不报
        self.assertIn("6.7 GiB；有任务要卡时 worker 自动停\n    CPU：容器没设配额，不按核记账\n", out)
        self.assertEqual(out.count("CPU："), 1)
        g = load_json(state_dir() / "snapshot.json", {})
        st = g["hosts"][0]["status"]
        st["info"]["cpu_quota"], st["info"]["nproc"], st["room"] = 7.0, 64, {"cpu": 2.0, "cpu_cap": 7}
        st["running"][0]["acct"], st["running"][1]["acct"] = {"cpu": 3.0}, {"cpu": 2.0}
        save_json(state_dir() / "snapshot.json", g)
        rc, out, _ = run(["status", "p1"])
        self.assertIn("    CPU：配额 7 核（为 GPU 保底留 1 核，纯 CPU 上限 6 核），nproc 报的 64 是宿主机的核数；labmon 在跑 2 个任务记 5 核，还能给新任务 2 核\n", out)
        rc, out, _ = run(["status", "p1", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["alerts"][0]["key"], "failed:train_s0")
        self.assertNotIn("挪法", out)                    # 挪法建议已删（#671 PR4b）

    def test_status_stale_and_missing_snapshot(self):
        board(self)
        self.snap(generated=self.now - 3600)
        rc, out, _ = run(["status", "p1"])
        self.assertIn("看板没在采集，告诉用户", out)
        (PJ.out_dir("p1") / "snapshot.json").unlink()
        rc, out, _ = run(["status", "p1"])
        self.assertEqual(rc, 0)
        self.assertIn("第一次采集还没完成", out)
        rc, out, _ = run(["status", "p1", "--json"])
        self.assertEqual(out.strip(), "null")

    def test_status_unknown_gpu_fields(self):
        # nvidia-smi 回 N/A 时探针记 None（probe.num）：照样出整份，未知的写“?”
        board(self)
        hosts = [{"id": "h1", "label": "h1", "ok": True, "gpus": [{"index": 0, "util": None, "mem_used": None, "mem_total": None},
                                                                  {"index": 1, "util": 5, "mem_used": 1024, "mem_total": None}]}]
        self.snap(hosts=hosts)
        rc, out, err = run(["status", "p1"])
        self.assertEqual(rc, 0, err)
        self.assertIn("卡 0 ?% ?/? GiB", out)
        self.assertIn("卡 1 5% 1.0/? GiB", out)
        self.assertIn("告警（2 条）", out)

    def test_unregistered_and_not_owner(self):
        board(self)
        rc, _, err = run(["status", "nope"])
        self.assertEqual(rc, 3)
        self.assertIn("看板上没有项目 nope", err)
        rc, _, err = run(["status", "-c", str(self.d / "missing.toml")])
        self.assertEqual(rc, 3)
        self.assertIn("配置错误", err)
        # 普通用户：别人的项目 403（退出 3），自己的能看
        os.environ["LABMON_TOKEN"] = make_token("amy", role="user", scopes=("project",))
        for cmd in ("status", "disk", "records"):
            rc, out, err = run([cmd, "nope"])
            self.assertEqual((rc, out), (3, ""), cmd)
            self.assertIn("看板上没有项目 nope", err)
            self.assertIn("labmon project list", err)
            rc, _, err = run([cmd, "p1"])
            self.assertEqual(rc, 3, cmd)
            self.assertIn("不是你的", err)
        self.assertEqual(json.loads(run(["project", "list", "--json"])[1]), [])
        PJ.set_owner("p1", "amy", "测试")
        self.assertIn("p1\t示例\t本人", run(["project", "list"])[1])
        for cmd in ("status", "disk", "records"):
            self.assertEqual(run([cmd, "p1"])[0], 0, cmd)

    def test_cli_reads_go_to_primary(self):
        # 备用上的快照是旧的：命令行读的这几个也回 409 standby，客户端接着试下一个地址（serve.CLI_READS）
        for what in ("status", "disk", "records"):
            self.assertTrue(SV.CLI_READS.fullmatch(f"/api/project/p1/{what}"))
            r = SV.route_of("GET", f"/api/project/p1/{what}")
            self.assertEqual((r.scope, r.own, r.admin), ("read", "path", False))

    def _request(self, who, path):
        h = object.__new__(SV.Handler)
        h.path = path
        path = path.partition("?")[0]
        h._json = mock.Mock()
        h._send = mock.Mock()
        route = SV.route_of("GET", path)
        try:
            if h._own(route, path, who):
                getattr(h, route.handler)(who, path)
        except U.Denied as e:
            return e.code, {"error": e.msg}
        return (h._json if h._json.called else h._send).call_args.args[:2]

    def test_project_read_routes(self):
        make_token("amy", role="user", scopes=("project",))
        who = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "test")
        make_token("bob", role="user", scopes=("read",))
        PJ.set_owner("p1", "bob", "测试")
        paths = ["/api/project/{}/" + cmd for cmd in ("status", "disk", "records")]
        for fmt in paths + ["/p/{}/", "/p/{}/collect/status.json"]:
            self.assertEqual(self._request(who, fmt.format("bad!id"))[0], 403)
            code, data = self._request(who, fmt.format("missing"))
            self.assertEqual(code, 404, fmt)
            self.assertIn("没有", str(data))
            if fmt in paths:
                self.assertIn("labmon project list", data["error"])
            code, data = self._request(who, fmt.format("p1"))
            self.assertEqual(code, 403, fmt)
            self.assertEqual(set(data), {"error"})
            self.assertNotIn("示例", str(data))
        with self.assertRaises(U.Denied):
            path = "/p/missing/collect"
            object.__new__(SV.Handler)._own(SV.route_of("POST", path), path, who)
        PJ.set_owner("p1", who.name, "测试")
        for fmt in paths:
            self.assertEqual(self._request(who, fmt.format("p1"))[0], 200, fmt)

    def test_project_list_alerts(self):
        for name in ("amy", "bob"):
            make_token(name, role="user", scopes=("read",))
        PJ.set_owner("p1", "bob", "测试")
        PJ.put_config("mine", 'id = "mine"\n', owner="amy")
        # 保留夹具中分别发给用户和代理的告警，仅用户告警计入总览。
        self.snap(jobs=[], lanes=[], groups=[])
        self.glob(projects=SV.Overview([SV.Project("p1"), SV.Project("mine")]).proj_info())
        member = U.Ident("amy", "user", frozenset({"read"}), "token", "test")
        admin = U.Ident("boss", "admin", member.scopes, "token", "test")
        rows = api.project_list(U.read_viewer(admin, "all"))["data"]
        other = next(row for row in rows if row["id"] == "p1")
        self.assertEqual((other["state"], other["alerts"], other["readonly"]), ("空闲", 1, True))
        self.assertEqual(api.project_list(admin)["data"], [])
        mine = api.project_list(U.read_viewer(member, "all"))["data"]
        self.assertEqual([(row["id"], row["alerts"]) for row in mine], [("mine", 0)])

    def test_project_list(self):
        make_token("amy", role="user", scopes=("read",))
        who = U.Ident("amy", "user", frozenset({"read"}), "token", "test")
        admin = U.Ident("boss", "admin", who.scopes, "token", "test")
        self.assertTrue(SV.CLI_READS.fullmatch("/api/projects"))
        self.assertEqual(SV.route_of("GET", "/api/projects").scope, "read")

        def call(method, path, body, **kw):
            self.assertEqual((method, path, body), ("GET", "/api/projects", None))
            code, data = self._request(who, path)
            self.assertEqual(code, 200)
            return data

        self.enterContext(mock.patch.object(M.client, "call", side_effect=call))
        cmd = ["project", "list"]
        self.assertIn("暂无可见项目", run(cmd)[1])
        self.assertEqual(json.loads(run(cmd + ["--json"])[1]), [])
        PJ.set_owner("p1", who.name, "测试")
        PJ.put_config("other", 'id = "other"\ntitle = "私人标题"')
        make_token("bob", role="user", scopes=("read",))
        PJ.put_config("private", 'id = "private"\ntitle = "不可见"', owner="bob")
        self.assertIn("待采集", run(cmd)[1])
        self.glob(projects=SV.Overview([SV.Project("p1"), SV.Project("other"), SV.Project("private")]).proj_info())
        rc, out, err = run(cmd)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("p1\t示例\t本人\t在跑", out)
        self.assertNotIn("私人标题", out)
        self.assertNotIn("不可见", out)
        self.assertEqual(json.loads(run(cmd + ["--json"])[1]),
                         [{"id": "p1", "title": "示例", "owner": "amy", "state": "在跑", "alerts": 1}])
        self.assertEqual([p["id"] for p in self._request(admin, "/api/projects")[1]["data"]], ["other"])
        self.glob(projects=[{"id": "p1", "lanes": [{"unfinished": 1, "run": 0}]}])
        self.assertIn("等待", run(cmd)[1])
        save_json(state_dir() / "projects.json", {"archived": {"p1": {"id": "p1", "title": "示例", "regs": ["私有路径"]}}})
        self.assertIn("已归档", run(cmd)[1])
        self.assertNotIn("私有路径", run(cmd + ["--json"])[1])

    def test_disk(self):
        board(self)
        root = "/data/alice/projects/p1"
        n = self.now
        jobs = [{"name": "a1", "host": "h1", "t0": n - 7200, "t1": n - 3600, "st": "done", "b": 33 * GIB, "top": [["cache", 30 * GIB]],
                 "from": n - 7300, "to": n - 3500, "with": 1, "pending": 0, "wait": False, "big": True, "grp": f"a1:{n - 3600}"},
                {"name": "a2", "host": "h1", "t0": n - 7000, "t1": n - 3400, "st": "done", "b": 33 * GIB, "top": [["cache", 30 * GIB]],
                 "from": n - 7300, "to": n - 3500, "with": 1, "pending": 0, "wait": False, "big": True, "grp": f"a1:{n - 3600}"},
                {"name": "b1", "host": "h1", "t0": n - 900, "t1": n - 300, "st": "failed", "b": -2 * GIB, "top": [],
                 "from": None, "to": None, "with": 0, "pending": 1, "wait": True, "big": False, "grp": f"b1:{n - 300}"}]
        st = {"roots": [root], "b": 120 * GIB, "d24": 33 * GIB, "d7": 39 * GIB, "pending": 2, "burst": True,
              "dirs": [{"path": f"{root}/out", "name": "out", "b": 40 * GIB, "d24": 0, "d7": -GIB, "n": 12, "m": n, "t": n - 600, "top": []},
                       {"path": f"{root}/cache", "name": "cache", "b": 80 * GIB, "d24": 33 * GIB, "d7": 40 * GIB, "n": 1203, "m": n, "t": n - 600,
                        "top": [["feat", 70 * GIB, n]]},
                       {"path": root, "name": ".", "b": GIB // 2, "d24": None, "d7": None, "n": 3, "m": n, "t": n - 600, "top": []}],
              "gone": [{"path": f"{root}/tmp_old", "name": "tmp_old", "d24": 0, "d7": -5 * GIB}], "jobs": jobs,
              "at": n - 600, "free": 500 * GIB, "total": 2000 * GIB, "eta": 5.25, "eta7": None, "warn_gb": 30, "burst_gb": 30, "bigwrite_gb": 5,
              "local": {"h1": {"cache": 12 * GIB, "scratch": GIB // 2}}}
        self.snap(storage=st)
        rc, out, err = run(["disk", "-c", str(self.cfg)])
        self.assertEqual(rc, 0, err)
        for x in ("共享盘剩 500 GiB / 共 2000 GiB（25%）；按近 24 小时的速度约 5.25 天满",
                  f"本项目在共享盘上（{root}）：合计 120 GiB（近 24 小时 +33 GiB，近 7 天 +39 GiB）；近 24 小时涨得快", "还有 2 个目录没扫到",
                  "cache  80 GiB（近 24 小时 +33 GiB，近 7 天 +40 GiB）  1203 个文件", "      feat  70 GiB", "out  40 GiB（近 7 天 −1.0 GiB）",
                  "项目根下的文件  0.5 GiB", "tmp_old（已删）  近 7 天 −5.0 GiB",
                  "a1、a2 跑的这段时间本项目在共享盘上净增 33 GiB，大头 cache +30 GiB；h1 上", "超过提醒线",
                  "b1 跑的这段时间本项目在共享盘上净减 2.0 GiB；h1 上", "还在等重扫",
                  "h1（A6000）：本项目缓存 12 GiB，单格临时 0.5 GiB；容器 /tmp 剩 24.9 GiB", "h2：本项目没有缓存"):
            self.assertIn(x, out)
        self.assertLess(out.index("cache  80"), out.index("out  40"))
        self.assertLess(out.index("b1 跑的"), out.index("a1、a2 跑的"))              # 新结束的在前；同一组扫描的合成一条
        self.assertEqual(out.count("a2"), 1)
        for x in ("h3", "算力池"):
            self.assertNotIn(x, out)
        js = json.loads(run(["disk", "p1", "--json"])[1])
        self.assertEqual(js["jobs"][2]["grp"], f"b1:{n - 300}")

    def test_disk_nothing_scanned(self):
        board(self)
        rc, out, _ = run(["disk", "p1"])                 # 快照里的 storage 还空着（#53 之前的快照没有这一项）
        self.assertEqual(rc, 0)
        self.assertIn("共享盘的总量与剩余还没读到", out)
        self.assertIn("共享盘还没扫到本项目的目录", out)
        (PJ.out_dir("p1") / "snapshot.json").unlink()
        rc, out, _ = run(["disk", "p1"])
        self.assertIn("第一次采集还没完成", out)
        self.assertEqual(run(["disk", "p1", "--json"])[1].strip(), "null")

    def test_disk_me_and_fallback(self):
        """#211：labmon disk --me 与无 monitor.toml 时回退 GET /api/disk，仅展示本人共享盘与总盘概况。"""
        from labmon import fleetboot as FB, users as U
        board(self)
        FB.set_person("OWNER", create=True, roster_only=True)
        FB.set_person("OTHER", create=True, roster_only=True)
        tok = make_token("amy", role="user", scopes=("read",))
        with U._edit() as d:
            d["users"]["amy"]["fleet_person"] = "OWNER"
        os.environ["LABMON_TOKEN"] = tok
        self.glob(disk={
            "root": "/data/share", "at": self.now - 120, "eta": 14.5, "warn_gb": 30,
            "df": {"total": 1000 * GIB, "used": 400 * GIB, "free": 600 * GIB},
            "names": ["OWNER", "OTHER"], "now": "/data/share/other/secret",
            "owners": [
                {"name": "OWNER", "public": False, "b": 80 * GIB, "d24": 4 * GIB, "d7": 9 * GIB, "cold": 12 * GIB,
                 "units": [{"u": "owner/proj", "b": 80 * GIB, "d24": 4 * GIB, "d7": 9 * GIB, "n": 100}]},
                {"name": "OTHER", "public": False, "b": 200 * GIB, "units": [{"u": "other/secret", "b": 200 * GIB}]},
            ],
            "alerts": [{"key": "low", "msg": "剩余不足"}, {"key": "burst:OWNER", "msg": "OWNER 涨得快"}, {"key": "burst:OTHER", "msg": "OTHER 涨得快"}],
        })
        # 1. labmon disk --me（文本 + JSON）
        rc, out, err = run(["disk", "--me"])
        self.assertEqual(rc, 0, err)
        for s in ("共享盘剩 600 GiB / 共 1000 GiB", "本人（OWNER）在共享盘上：合计 80 GiB", "owner/proj  80 GiB", "OWNER 涨得快"):
            self.assertIn(s, out)
        for bad in ("OTHER", "other/secret", "OTHER 涨得快"):
            self.assertNotIn(bad, out)
        rc, out, err = run(["disk", "--me", "--json"])
        self.assertEqual(rc, 0, err)
        js = json.loads(out)
        self.assertEqual([o["name"] for o in js["owners"]], ["OWNER"])
        self.assertNotIn("names", js)
        # 2. --me 与项目 id / -c 互斥
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
            M.main(["disk", "p1", "--me"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("不能和项目 id", err_buf.getvalue())
        # 3. 无项目参数且当前目录无 monitor.toml 时自动回退 GET /api/disk
        empty_dir = self.d / "empty_cwd"
        empty_dir.mkdir()
        old_cwd = os.getcwd()
        try:
            os.chdir(empty_dir)
            rc, out, err = run(["disk"])
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0, err)
        self.assertIn("本人（OWNER）在共享盘上", out)
        # 4. 路由登记与备用节点检查
        self.assertTrue(SV.CLI_READS.fullmatch("/api/disk"))
        r = SV.route_of("GET", "/api/disk")
        self.assertEqual((r.scope, r.own, r.admin), ("read", None, False))
        # 5. 未绑定或无目录人员的降级提示
        os.environ["LABMON_TOKEN"] = make_token("stranger", role="user", scopes=("read",))
        rc, out, err = run(["disk", "--me"])
        self.assertEqual(rc, 0, err)
        self.assertIn("共享盘上暂无归属 stranger 的目录", out)

    def test_records_only_this_project(self):
        board(self)
        t = self.now
        log_events([{"kind": "relaunch", "host": "h1", "msg": "拉起 worker"}], t - 300)
        log_events([{"kind": "void", "host": "h1", "project": "other", "msg": "别的项目的作废"}], t - 200)
        log_events([{"kind": "host_down", "host": "h9", "msg": "别的主机掉线"}], t - 100)
        log_events([{"kind": "override", "okind": "pause", "target": "p1", "msg": "暂停 p1"}], t - 50)
        log_events([{"kind": "override", "okind": "pause", "target": "other", "msg": "暂停 other"}], t - 40)
        log_events([{"kind": "renew", "hosts": ["h2", "h9"], "msg": "续租 h2", "detail": "第一行\n第二行"}], t - 30)
        rc, out, err = run(["records", "-c", str(self.cfg)])
        self.assertEqual(rc, 0, err)
        for s in ("[h1] 拉起：拉起 worker", "[全部主机] 指令：暂停 p1", "[h2、h9] 续租：续租 h2", "      第一行\n      第二行"):
            self.assertIn(s, out)
        for s in ("别的项目的作废", "别的主机掉线", "暂停 other"):
            self.assertNotIn(s, out)
        self.assertLess(out.index("续租 h2"), out.index("拉起 worker"))     # 新的在前
        rc, out, _ = run(["records", "p1", "--host", "h1"])
        self.assertIn("拉起 worker", out)
        self.assertNotIn("暂停 p1", out)
        self.assertNotIn("续租", out)
        rc, out, _ = run(["records", "p1", "-n", "1"])
        self.assertEqual(out.count("\n"), 3)                                # 一条（带两行细节）
        rc, out, _ = run(["records", "p1", "-q", "拉起"])
        self.assertIn("拉起 worker", out)
        self.assertNotIn("续租", out)
        rc, _, err = run(["records", "p1", "--host", "h9"])
        self.assertEqual(rc, 3)
        self.assertIn("不在项目 p1 用的主机里", err)
        rc, out, _ = run(["records", "p1", "--json", "--cat", "queue"])
        self.assertEqual({e["kind"] for e in json.loads(out)}, {"relaunch", "override"})

    def test_lease_end_expose_hosts_collect_and_status(self):
        """#272、#1044：两条命令区分周期续租、外租到期与借用归还，快照保留原始时刻。"""
        from labmon import api as A
        from labmon.caps import caps_of_entry, host_caps
        from labmon.config import active_hosts, fmt_time

        hosts_toml = self.d / "hosts_lease.toml"
        hosts_toml.write_text(
            '[[hosts]]\nid = "h1"\nssh = "root@192.0.2.1"\nlabel = "自用机1"\nplatform_kind = "scm"\nlease_days = 7\n'
            '[[hosts]]\nid = "ext1"\nssh = "u@203.0.113.10"\nlabel = "自有外部机"\nplatform_kind = "none"\nstandalone = true\n'
            '[[hosts]]\nid = "ext2"\nssh = "u@203.0.113.11"\nlabel = "外租机"\nplatform_kind = "other"\nstandalone = true\nlease_until = "2026-12-01 12:00"\n'
            '[[hosts]]\nid = "ret1"\nssh = "root@192.0.2.2"\nlabel = "已归还机"\nreturned = "2026-11-01 10:00"\nlease_days = 7\n'
            '[[fleet.servers]]\nid = "guest"\nssh = "root@192.0.2.3"\nholder = "甲"\npool = "p"\n'
            'borrow_since = "2026-11-28 09:00"\nborrow_until = "2026-11-30 18:00"\n'
        )
        le1 = round(self.now + 3 * 86400)
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_toml)}):
            hosts = active_hosts()
            entries = []
            for h in hosts:
                if h["id"] == "ext2":  # 外租机缺全局快照，两个入口均从配置的 lease_until 取时间
                    continue
                entry = host_entry(h, now=self.now)
                if h["id"] in ("h1", "guest"):
                    entry["lease_end"] = le1
                self.assertEqual(caps_of_entry(entry), host_caps(h))
                entries.append(entry)
            self.glob(hosts=entries)
            by_id = {h["id"]: h for h in A.hosts()["hosts"]}
            self.assertEqual(by_id["h1"]["lease_end"], le1)
            self.assertIsNone(by_id["ext1"]["lease_end"])
            self.assertIsNotNone(by_id["ext2"]["lease_end"])
            self.assertIsNone(by_id["ret1"]["lease_end"])

            board(self)
            rc, out, err = run(["host", "list"])
            self.assertEqual(rc, 0, err)
            lines = host_table_rows(out.splitlines())
            self._check_lease_lines(lines, fmt_time(le1))
            self.assertNotIn("租期到", lines["ret1"])
            self.assertNotIn("外租到期", lines["ret1"])
            self._check_lease_snapshot(hosts, le1)

    def _check_lease_lines(self, lines, when):
        self.assertIn(f"租期到 {when}（续租重启容器，非收回）", lines["h1"])
        self.assertIn("外租到期 12-01 12:00", lines["ext2"])
        self.assertIn("借 甲（11-28 09:00 起），约定 11-30 18:00 还", lines["guest"])
        self.assertIn(f"主机租期到 {when}", lines["guest"])
        for hid in ("ext2", "guest"):
            self.assertNotIn("续租重启", lines[hid])
        self.assertNotIn("租期到", lines["ext1"])
        self.assertNotIn("外租到期", lines["ext1"])

    def _check_lease_snapshot(self, hosts, le1):
        from labmon import collect as CL
        from labmon.caps import caps_of_entry, host_caps
        from labmon.config import fmt_time

        cfg = {"id": "p1", "hosts": [dict(h, returned=None, mounts=[], checks=[]) for h in hosts], "queues": []}
        probes = {h["id"]: ({"t": self.now, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {}}, None) for h in hosts}
        psnap: dict = {"hosts": [], "alerts": []}
        sd = self.d / "sd_lease"
        sd.mkdir()
        CL._hosts(cfg, probes, False, load_json(state_dir() / "snapshot.json", {}), psnap, {}, [], sd, self.now)
        ph = {h["id"]: h for h in psnap["hosts"]}
        self.assertEqual(ph["h1"].get("lease_end"), le1)
        self.assertNotIn("lease_end", ph["ext1"])

        for h in hosts:
            self.assertEqual(caps_of_entry(ph[h["id"]]), host_caps(h))

        self.snap(hosts=psnap["hosts"])
        rc, out, err = run(["status", "p1"])
        self.assertEqual(rc, 0, err)
        lines = {hid: next(ln for ln in out.splitlines() if ln.startswith(f"  {h['label']}：")) for hid, h in ph.items()}
        self._check_lease_lines(lines, fmt_time(le1))

        rc, jout, err = run(["status", "p1", "--json"])
        self.assertEqual(rc, 0, err)
        jhosts = {h["id"]: h for h in json.loads(jout)["hosts"]}
        self.assertEqual(jhosts["h1"]["lease_end"], le1)
        self.assertNotIn("lease_end", jhosts["ext1"])
        self.assertEqual(jhosts["ext2"]["lease_end"], ph["ext2"]["lease_end"])
        self.assertEqual(jhosts["guest"]["lease_end"], le1)

        # 项目快照缺时刻、借用明细时，仍按借用能力解释全局快照的租期。
        guest = ph["guest"].copy()
        del guest["lease_end"], guest["borrow"]
        self.snap(hosts=[guest])
        rc, out, err = run(["status", "p1"])
        self.assertEqual(rc, 0, err)
        self.assertIn(f"主机租期到 {fmt_time(le1)}", out)
        self.assertNotIn("续租重启", out)

    def _shared_pool_snapshot(self):
        wh = self.d / "shared_wh"
        (wh / "hosts" / "h1").mkdir(parents=True)
        (wh / "hosts" / "h2").mkdir(parents=True)
        proj_root = self.d / "shared_p1"
        logs_dir = proj_root / "_logs"
        state_q = proj_root / "_state"
        logs_dir.mkdir(parents=True)
        state_q.mkdir(parents=True)
        (proj_root / "pool_jobs.txt").write_text("train_s1 | python train.py\ntrain_s2 | python eval.py\n", encoding="utf-8")
        (proj_root / "pool_jobs.env").write_text(f"QUEUE_STATE={state_q}\nQUEUE_LOGS={logs_dir}\n", encoding="utf-8")
        (logs_dir / "train_s1.log").write_text("PROGRESS 10/100 loss=0.4\n", encoding="utf-8")
        (state_q / "current").write_text(f"train_s1 {os.getpid()} 2026-12-08 12:00:00 h2 a1 t{int(self.now - 300)}\n", encoding="utf-8")
        dom_state = proj_root / "_dom_state"
        dom_logs = proj_root / "_dom_logs"
        dom_state.mkdir(parents=True)
        dom_logs.mkdir(parents=True)
        (proj_root / "dom_jobs.txt").write_text("dom_j1 | python dom.py\n", encoding="utf-8")
        (proj_root / "dom_jobs.env").write_text(f"QUEUE_STATE={dom_state}\nQUEUE_LOGS={dom_logs}\n", encoding="utf-8")

        hosts_toml = self.d / "hosts_pool.toml"
        hosts_base = (
            f'[[hosts]]\nid = "h1"\nssh = "root@192.0.2.1"\nlabel = "节点1"\nworker_home = "{wh.as_posix()}"\n'
            f'[[hosts]]\nid = "h2"\nssh = "root@192.0.2.2"\nlabel = "节点2"\nworker_home = "{wh.as_posix()}"\n'
        )
        hosts_toml.write_text(
            hosts_base + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1", "h2"]\nmembers = ["amy"]\n',
            encoding="utf-8",
        )
        g_snap = {
            "generated": self.now,
            "hosts": [
                {"id": "h1", "worker_up": True, "home": str(wh), "status": {"t": self.now, "running": [], "info": {"gpus": []}}},
                {
                    "id": "h2", "worker_up": True, "home": str(wh),
                    "status": {
                        "t": self.now,
                        "running": [{"project": "p1", "name": "train_s1", "shared": "g", "use": {"cores": 4.5}}],
                        "shared_pools": ["g"],
                        "shared_scope": {"g": None},
                        "info": {"gpus": []},
                    },
                },
            ],
            "regs": [
                {
                    "host": "pool:g", "state": "pool", "pool_id": "g", "home": str(wh), "stale": False,
                    "queues": [{"root": str(proj_root), "jobs": "pool_jobs.txt", "project": "p1", "shared": "g"}],
                },
                {
                    "host": "domain", "state": "pool", "pool_id": "domain", "home": str(wh), "stale": False,
                    "queues": [{"root": str(proj_root), "jobs": "dom_jobs.txt", "project": "p1", "shared": "domain"}],
                },
            ],
        }
        return hosts_toml, hosts_base, g_snap

    def test_status_shared_pool_and_orphan_pool_host_and_cpu_from_real_collect(self):
        """#902：经真实 collect.collect 上游快照验证正常共享池与已删孤儿池（管理员与无单机权限普通用户）的宿主机 id、实时 CPU 核数与孤儿池提示。"""
        from labmon import collect as CL
        from labmon import probe as PR

        amy_tok = make_token("amy", role="user", scopes=("read", "project"))
        hosts_toml, hosts_base, g_snap = self._shared_pool_snapshot()

        def fake_run_probe(cfg_arg, h_arg):
            spec = CL.probe_spec(cfg_arg, h_arg)
            return {
                "t": self.now, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {},
                "queues": {q["id"]: PR.queue_gpu_queue(dict(q, me=spec.get("host"))) for q in spec["queues"]},
            }, None

        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_toml)}):
            save_json(state_dir() / "snapshot.json", g_snap)
            with mock.patch.object(CL, "run_probe", side_effect=fake_run_probe):
                psnap = CL.collect(PJ.load_cfg("p1"), write_html=False)
            j1 = next(j for j in psnap["jobs"] if j["id"] == "train_s1")
            self.assertEqual(j1.get("host"), "h2")

            board(self)
            adm_tok = os.environ["LABMON_TOKEN"]
            PJ.set_owner("p1", "amy", "测试")

            # 1. 正常共享池：管理员与普通用户均能看到实际宿主机 h2 与实时 CPU 4.5 核，且不误标已移除
            for tok in (adm_tok, amy_tok):
                os.environ["LABMON_TOKEN"] = tok
                rc, out, err = run(["status", "p1"])
                self.assertEqual(rc, 0, err)
                self.assertIn("共有池G：交给池、还没放到哪台的清单在这里等", out)
                self.assertNotIn("算力池已移除", out)
                run_line = next(ln for ln in out.splitlines() if "train_s1（" in ln)
                self.assertIn("pool:g，在 h2 运行", run_line)
                self.assertIn("CPU 4.5 核", run_line)

            # 2. 移除 [pools.g] 成为孤儿池（amy 对 h2 无单机 users 权限），重新跑真实 collect.collect
            hosts_toml.write_text(hosts_base, encoding="utf-8")
            with mock.patch.object(CL, "run_probe", side_effect=fake_run_probe):
                psnap_orphan = CL.collect(PJ.load_cfg("p1"), write_html=False)
            j1_o = next(j for j in psnap_orphan["jobs"] if j["id"] == "train_s1")
            self.assertEqual(j1_o.get("host"), "h2")

            for tok in (adm_tok, amy_tok):
                os.environ["LABMON_TOKEN"] = tok
                rc, out, err = run(["status", "p1"])
                self.assertEqual(rc, 0, err)
                self.assertIn("pool:g：算力池已移除，仅余在跑/残留队列收尾", out)
                # domain 共享盘域伪主机绝不被误标为已移除算力池
                dom_lines = [ln for ln in out.splitlines() if "同盘共享清单：" in ln]
                self.assertTrue(dom_lines, out)
                self.assertNotIn("算力池已移除", dom_lines[0])
                run_line = next(ln for ln in out.splitlines() if "train_s1（" in ln)
                self.assertIn("pool:g，在 h2 运行", run_line)
                self.assertIn("CPU 4.5 核", run_line)

    def test_status_all_done_missing_with_unfinished_lanes(self):
        """#1780：all_done_ts 为空且非准备/非跑空时，按未完成车道状态输出 CLI 头部提示。"""
        self._offline_reads()
        self.glob()
        cases = (
            ([{"id": "L1", "label": "车道 1", "host": "h1", "queue": "jobs/a.txt", "managed": True, "total": 5, "done": 1, "failed": 0, "unfinished": 4, "eta_ts": None, "stuck": "推演到 7 天后还没轮到"}],
             "；尚有未完成任务，暂无法推演全部完成时刻", None),
            ([{"id": "L1", "label": "车道 1", "host": "h1", "queue": "jobs/a.txt", "managed": True, "paused": "手动暂停", "total": 5, "done": 2, "failed": 0, "unfinished": 3, "eta_ts": None}],
             "；未完成车道均已暂停", None),
            ([{"id": "L1", "label": "车道 1", "host": "h1", "queue": "jobs/a.txt", "managed": True, "prep": True, "total": 2, "done": 0, "failed": 0, "unfinished": 2, "eta_ts": None}],
             "；临时主机还在准备，全部跑完时刻暂不推演", None),
            ([{"id": "L1", "label": "车道 1", "host": "h1", "queue": "jobs/a.txt", "managed": True, "total": 2, "done": 2, "failed": 0, "unfinished": 0, "eta_ts": None}],
             None, ("尚有未完成任务", "未完成车道均已暂停", "临时主机还在准备")),
        )
        for lanes, expected, forbidden in cases:
            self.snap(all_done_ts=None, no_work_since=None, lanes=lanes, jobs=[])
            rc, out, err = run(["status", "p1"])
            self.assertEqual(rc, 0, err)
            head = out.splitlines()[0]
            if expected:
                self.assertIn(expected, head)
            for s in forbidden or ():
                self.assertNotIn(s, head)


if __name__ == "__main__":
    unittest.main()
