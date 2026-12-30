"""Issue #1150 回归测试：stop_job 超时转轮询、操作交接宽限与防重提联动、submit_job 双路回退与 poolName 兜底。"""
from __future__ import annotations

import io
import json
import tempfile
import urllib.error
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock, patch

from labmon import collect as COL
from labmon import config as C
from labmon import fleet as F
from labmon import fleetboot as FB
from labmon import fleetgrab as FG
from labmon import fleetops as FO
from labmon import lease as LS
from labmon import overview as O
from labmon import platform as P
from labmon import records as REC
from labmon import renew as R
from labmon import users as U
from labmon import util as UT
from labmon.state import load_json, save_json
from tests.fixtures import NO_HOSTS, add_account, isolated
from tests.sizes import SmallTest


def _poll_fast(fn, what: str, wait_s: float, poll: float):
    for _ in range(10):
        v = fn()
        if v:
            return v
    raise P.PlatformError(f"等了 {wait_s / 60:.0f} 分钟还没{what}")


class SubmitClockTest(SmallTest):
    """仅替换 HTTP 传输，沿真实列表、角色与抢卡状态读写路径验证时钟校准。"""

    def setUp(self):
        isolated(self, lan="off", primary=True, hosts_toml=NO_HOSTS)
        self.now = 1_800_000_000
        self.enterContext(UT.freeze_clock(self.now))
        self.port = P.PORTS[0] + 7
        self.cli = P.Client("https://example.invalid")
        self.http = self.enterContext(patch.object(self.cli.http, "open"))
        self.row = dict(id="fresh", taskName="sample", poolName="target", runningCount=1,
                        createTime=C.fmt_time(self.now - 600, year=True, sec=True))

    def _response(self, data=None, offset=None):
        response = io.BytesIO(json.dumps({"code": 0, "data": data}).encode())
        response.headers = {} if offset is None else {"Date": formatdate(self.now + offset, usegmt=True)}
        return response

    def _page(self, *rows, offset=None, total=None, pages=None, page_num=1):
        data = dict(workManageVOList=rows, total=len(rows) if total is None else total)
        if pages is not None:
            data.update(pages=pages, pageNum=page_num)
        return self._response(data, offset)

    def _roles(self, status=1, delta=0):
        return self._response(dict(workTaskRoleVOList=[dict(status=status, portMap={"22": self.port + delta})]))

    def test_http_date_latest_valid_sample(self):
        bad = self._response()
        bad.headers["Date"] = "invalid"
        error = urllib.error.HTTPError(self.cli.base, 503, "busy", self._response(offset=-600).headers, None)
        self.http.side_effect = [self._response(), bad, self._response(offset=-600), self._response(offset=600),
                                 self._response(), self._response(offset=-864000), error, self._response(offset=0)]
        self.cli.jobs()
        self.cli.submit({})
        self.assertIsNone(self.cli.clock_offset_s)
        self.assertEqual(P.adjusted_submit_time(self.cli, self.now), self.now)
        self.cli._get(self.cli.base)
        self.assertEqual(self.cli.clock_offset_s, -600)
        self.cli.submit({})
        self.assertEqual(self.cli.clock_offset_s, 600)
        self.cli.jobs()
        self.cli.jobs()
        self.assertEqual(P.adjusted_submit_time(self.cli, self.now, -600), self.now + 600)
        with self.assertRaises(P.TransientError):
            self.cli.jobs()
        self.assertEqual(self.cli.clock_offset_s, -600)
        self.cli.jobs()
        self.assertEqual(self.cli.clock_offset_s, 0)
        self.assertEqual(P.adjusted_submit_time(self.cli, self.now, fallback_offset_s=-600), self.now)

    def _submit(self, **kwargs):
        name = self.row["taskName"]
        return FO.submit_job(FO._Run(0), self.cli, "slot", {"taskName": name}, name, "target",
                             wait_s=0, poll=0, port=self.port, **kwargs)

    def test_same_name_uses_list_date_and_keeps_both_lower_bounds(self):
        cases = (
            (-600, 0, 900, True), (-600, 300, 900, True), (-600, 301, 900, False),
            (-600, 180, 100, False), (600, 0, 900, True), (600, 360, 900, False), (None, 600, 900, False),
        )
        for offset, age, baseline_age, accept in cases:
            with self.subTest(offset=offset, age=age, baseline_age=baseline_age):
                self.cli.clock_offset_s = None
                base_ts = self.now + (offset or 0)
                old = dict(self.row, id="baseline", createTime=C.fmt_time(base_ts - baseline_age, year=True, sec=True))
                older = dict(old, id="older")
                row = dict(self.row, createTime=C.fmt_time(base_ts - age, year=True, sec=True))
                b1 = self._page(old, total=120, pages=3, page_num=1)
                b2 = self._page(older, total=120, pages=3, page_num=2)
                p1 = self._page(row, old, offset=offset, total=121, pages=3, page_num=1)
                p2 = self._page(older, offset=offset, total=121, pages=3, page_num=2)
                self.http.side_effect = [b1, b2, self._response(), p1, *(
                    [self._roles()] if accept else [p2, self._roles()]
                )]
                if accept:
                    self.assertEqual(self._submit()["id"], "fresh")
                else:
                    with self.assertRaisesRegex(P.PlatformError, "还没运行"):
                        self._submit()

    def test_unique_name_without_date_requires_new_id_exact_slot_and_port(self):
        self.row["taskName"] = "sample-round"
        rows = [dict(self.row, id="known"), dict(self.row, id="other", poolName="elsewhere"),
                dict(self.row, id="similar", taskName="sample-round-extra"), self.row]
        for delta in (1, 0):
            self.http.side_effect = [self._response(), self._page(*rows), self._roles(delta=delta)]
            with patch.object(FO, "log") as log:
                if delta:
                    with self.assertRaisesRegex(P.PlatformError, "还没运行"):
                        self._submit(local_before=["known"], unique_name=True)
                    self.assertNotIn("时钟偏差", str(log.call_args_list))
                else:
                    result = self._submit(local_before=["known"], unique_name=True)
                    self.assertEqual(result["id"], "fresh")
                    self.assertIn("时钟偏差", str(log.call_args_list))

    def test_grab_submit_saves_clock_offset_and_passes_unique_name(self):
        cfg = dict(platform=self.cli.base, platform_user="sample", servers=[], private_pools=[], public_max=4)
        att_id = "a_11223344"
        job_name = f"sample-{att_id}"
        plan = dict(job=job_name, pool="target", pool_id="p1", tier=1, port=self.port, gpus=1,
                    spec="sp1", c={"taskName": job_name}, nodes=["192.0.2.10"])
        row = dict(self.row, taskName=job_name)
        for submit_offset, expect_offset in ((-540, -540.0), (None, None)):
            with self.subTest(submit_offset=submit_offset):
                self.cli.clock_offset_s = -600.0 if submit_offset is not None else None
                task = dict(id="g1", rev=1, mode="open", status="running", holder="sample", target_pool="target",
                            targets=[dict(pool="target", spec="sp1")], gpus=1,
                            attempt=dict(id=att_id, submit_sent=False, refused=False, stage="preflight"))
                save_json(F.state_file("grab.json"), dict(version=1, tasks=[task]))
                self.http.side_effect = [self._response(offset=submit_offset), self._page(row), self._roles()]
                with patch.object(FO, "_grab_resolve_new_endpoint", side_effect=RuntimeError("stop-after-submit")):
                    with self.assertRaises(FO._GrabNeedsReconcile):
                        FO._grab_submit_and_handoff(
                            FO._Run(0), self.cli, cfg, task, None, plan, key="g1", account=None, wait_s=0, poll=0,
                            ssh_fn=Mock(), forget_fn=Mock(), ssh_poll=0, ssh_wait_s=0, hosts={}, probe=Mock(),
                            start_worker=None, ovr=None, now_fn=lambda: self.now, mark_sent=Mock(),
                        )
                saved_att = FG.load_state()["tasks"][0]["attempt"]
                self.assertEqual(saved_att.get("clock_offset_s"), expect_offset)
                self.assertEqual(saved_att["new_job_id"], "fresh")

    def test_reconcile_live_saved_and_missing_date(self):
        cfg = dict(platform=self.cli.base, platform_user="sample", servers=[], private_pools=[])
        for live, saved, unique, status, expected in (
            (-600, 600, False, 1, "active"), (None, -600, False, 5, "terminal"),
            (None, None, True, 1, "active"), (None, None, True, 5, "terminal"),
            (0, -600, False, 1, "absent"),
        ):
            with self.subTest(live=live, saved=saved, unique=unique, status=status):
                cli = P.Client(self.cli.base)
                name = "sample-round" if unique else "sample"
                att = dict(id="round", job_name=name, before_ids=["known"], submit_at=self.now,
                           clock_offset_s=saved, port=self.port)
                task = dict(id="grab", mode="open", status="needs_reconcile", holder="sample",
                            target_pool="target", targets=[dict(pool="target")], attempt=att)
                save_json(F.state_file("grab.json"), dict(version=1, tasks=[task]))
                row = dict(self.row, taskName=name, runningCount=int(status == 1))
                page = self._page(dict(row, id="known"), row, offset=live)
                with patch.object(cli.http, "open", side_effect=[page, self._roles(status)]):
                    FO.run_grab_reconcile(cfg, cli, task["id"], pace=0)
                checked = FG.load_state()["tasks"][0]
                result = checked["attempt"]
                self.assertEqual(result["reconcile_new_state"], expected)
                self.assertEqual(result["reconcile_no_new_job"], expected == "absent")
                self.assertEqual(result.get("new_job_id"), None if expected == "absent" else "fresh")
                self.assertEqual("时钟偏差" in checked["last_note"], unique)


class PlatformStopTimeoutAndSubmittedIdTest(SmallTest):
    """验证 STOP_TIMEOUT 独立透传、submitted_job_id 收紧过滤与 job_inventory 的 poolName 兜底。"""

    def test_client_stop_passes_stop_timeout_to_http_open_and_keeps_default(self) -> None:
        cli = P.Client("https://example.org")
        self.assertEqual(cli.timeout, 30)
        self.assertEqual(P.STOP_TIMEOUT, 90)
        timeouts: list[tuple[str, float]] = []

        def fake_open(req, timeout=None):
            timeouts.append((req.full_url, timeout))
            return io.BytesIO(json.dumps({"code": "0", "data": {}}).encode())

        with patch.object(cli.http, "open", side_effect=fake_open):
            cli.stop("job-1")
            cli.jobs("ALICE", pool_name="pool-a")
            cli.submit({"taskName": "ALICE"})
        self.assertEqual(timeouts[0][1], P.STOP_TIMEOUT)
        self.assertEqual(timeouts[1][1], 30)
        self.assertEqual(timeouts[2][1], 30)

    def test_specs_timeout_only_applies_to_one_request(self) -> None:
        cli = P.Client("https://example.invalid")
        with patch.object(cli.http, "open", side_effect=lambda *a, **kw: io.BytesIO(b'{"code":0,"data":[]}')) as opened:
            cli.specs("p1", timeout=0.2)
            cli.specs("p1")
        self.assertEqual([c.kwargs["timeout"] for c in opened.call_args_list], [0.2, 30])

    def test_submitted_job_id_filters_scalar_and_bad_dict_values(self) -> None:
        for bad in (None, "", 0, -1, 1, 2, 200, 99999, True, False,
                    "0", "1", "200", "99999", "-1", "-1234567", "ok", "OK", "success", "submitted", "created", "running", "abc",
                    {"id": "0"}, {"id": "-1"}, {"id": 0}, {"id": -5}, {"id": "ok"}):
            self.assertIsNone(P.submitted_job_id(bad), f"应拒绝伪值 {bad!r}")
        for raw, want in (
            ("a1b2c3d4e5f60718293a4b5c6d7e8f90", "a1b2c3d4e5f60718293a4b5c6d7e8f90"),
            ("abcdefabcdefabcd", "abcdefabcdefabcd"),
            ("task-20261106-01", "task-20261106-01"),
            (100000, "100000"),
            ("100001", "100001"),
            ({"id": "j2"}, "j2"),
            ({"workTaskId": "new-1"}, "new-1"),
            ({"taskId": 12345}, "12345"),
            ({"jobId": "j-ret-1"}, "j-ret-1"),
        ):
            self.assertEqual(P.submitted_job_id(raw), want)

    def test_job_inventory_pool_fallback_empty_fuzzy_and_narrow_stub(self) -> None:
        pool = "公用池(多卡)"
        rows_all = [
            {"id": "j-other", "taskName": "ALICE", "poolName": "专用池", "runningCount": 1},
            {"id": "j-hit", "taskName": "ALICE", "poolName": pool, "runningCount": 1},
        ]
        calls: list[tuple[str, str]] = []

        class BrokenPoolCli:
            def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1, page_size: int = 50):
                calls.append((task_name, pool_name))
                if pool_name:
                    # 仅返回模糊同名，精确 ALICE 缺失 → 同样触发受控回退
                    return P.JobPage({"workManageVOList": [{"id": "j-fz", "taskName": "ALICE-2", "poolName": pool}], "total": 1}, page_num=page_num)
                return P.JobPage({"workManageVOList": rows_all, "total": len(rows_all)}, page_num=page_num)

        inv = P.job_inventory(BrokenPoolCli(), task_name="ALICE", pool_name=pool, max_pages=2, pool_fallback=True)
        self.assertTrue(inv.pool_fallback_used)
        self.assertEqual(calls, [("ALICE", pool), ("ALICE", "")])
        self.assertEqual([r["id"] for r in inv.exact()], ["j-hit"])

        stub_calls = 0

        class NarrowStub:
            def jobs(self, name: str = ""):
                nonlocal stub_calls
                stub_calls += 1
                return []

        inv2 = P.job_inventory(NarrowStub(), task_name="ALICE", pool_name=pool, pool_fallback=True)
        self.assertFalse(inv2.pool_fallback_used)
        self.assertEqual(stub_calls, 1)


class StopJobTimeoutAndResilienceTest(SmallTest):
    """验证 stop_job 在超时转轮询、空列表防误停、Refused/AuthError 撤回与失租中止下的完整语义。"""

    def setUp(self) -> None:
        self.d = isolated(self, lan="on", primary=True, hosts_toml=NO_HOSTS)
        self.enterContext(patch.object(FO, "notify"))

    def test_stop_timeout_transitions_to_poll_and_completes(self) -> None:
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["s1"], "active": True,
            "servers": {"s1": {}},
            "steps": [{"name": "停止旧作业", "state": "run", "note": None}],
        })
        cli = Mock()
        cli.stop.side_effect = P.TransientError("/workManage/stop 请求失败：timed out")
        cli.roles.side_effect = [P.TransientError("read timed out"), [{"status": "5", "portMap": {"22": 22001}}]]
        cli.jobs.side_effect = [P.TransientError("502 Bad Gateway")]
        with patch.object(FO, "_until", side_effect=_poll_fast):
            FO.stop_job(FO._Run(0), cli, "s1", {"id": "j-old", "poolName": "pool-a"}, "ALICE",
                        wait_s=5, poll=0.01, hid="s1", pool="pool-a")
        srv = FO.op()["servers"]["s1"]
        self.assertTrue(srv["stop_sent"] and srv["stopped"])
        self.assertIn("s1", R.state()["renewing"])
        self.assertEqual(cli.roles.call_count, 2)

    def test_stop_timeout_with_roles_error_and_ambiguous_or_empty_rows_never_marks_stopped(self) -> None:
        ambiguous_rows = [
            [],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "waitingCount": 0}],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "status": "UNKNOWN"}],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "status": ""}],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "status": "UNKNOWN"}],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "status": "5", "taskStatus": "1"}],
            [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "status": "5", "taskStatus": "UNKNOWN"}],
        ]
        for rows in ambiguous_rows:
            with self.subTest(rows=rows):
                save_json(F.state_file("op.json"), {
                    "kind": "renew", "ids": ["s1"], "active": True,
                    "servers": {"s1": {}}, "steps": [{"name": "停止", "state": "run", "note": None}],
                })
                cli = Mock()
                cli.stop.side_effect = P.TransientError("timeout")
                cli.roles.side_effect = P.TransientError("offline")
                cli.jobs.return_value = P.JobPage({"workManageVOList": rows, "total": len(rows)})
                with self.assertRaisesRegex(P.PlatformError, "还没停下"):
                    FO.stop_job(FO._Run(0), cli, "s1", {"id": "j-old", "poolName": "pool-a"}, "ALICE",
                                wait_s=0, poll=0.0, pool="pool-a")
                srv = FO.op()["servers"]["s1"]
                self.assertTrue(srv["stop_sent"])
                self.assertFalse(srv.get("stopped"))
        # R4-P1-4：roles 自身含冲突未知状态（status=5, taskStatus=UNKNOWN）时，即使列表在跑也绝不凭 roles 误判已停
        cli_rc = Mock()
        cli_rc.stop.side_effect = P.TransientError("timeout")
        cli_rc.roles.return_value = [{"status": "5", "taskStatus": "UNKNOWN"}]
        cli_rc.jobs.return_value = P.JobPage({"workManageVOList": [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}], "total": 1})
        with self.assertRaisesRegex(P.PlatformError, "还没停下"):
            FO.stop_job(FO._Run(0), cli_rc, "s1", {"id": "j-old", "poolName": "pool-a"}, "ALICE", wait_s=0, poll=0.0, pool="pool-a")
        self.assertGreaterEqual(cli_rc.jobs.call_count, 1)

    def test_run_renew_seamlessly_continues_after_stop_timeout(self) -> None:
        cfg = {
            "platform": "https://example.org", "platform_user": "u", "lease_days": 7,
            "private_pools": ["pool-a"], "keepalive_cmd": "bash /x/ka.sh",
            "servers": [{"id": "s1", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": 22001, "pool": "pool-a"}],
        }
        old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-01 08:00:00"}
        new_row = {"id": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "taskName": "ALICE", "poolName": "pool-a",
                   "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        clone = {"taskName": "ALICE", "poolId": "p1", "machineAmount": 1, "envMap": {},
                 "cloneTaskRoleVOList": [{"allocatedQuantity": 2, "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}]}
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "active": True,
                                            "servers": {"s1": {}}, "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")]})
        cli = Mock()
        cli.jobs.side_effect = [
            P.JobPage({"workManageVOList": [old_row], "total": 1}),
            P.JobPage({"workManageVOList": [old_row], "total": 1}),
            P.JobPage({"workManageVOList": [new_row, old_row], "total": 2}),
        ]
        cli.roles.side_effect = [
            [{"status": "1", "portMap": {"22": 22001}}],
            [{"status": "1", "portMap": {"22": 22001}}],
            [{"status": "5", "portMap": {"22": 22001}}],
            [{"status": "1", "portMap": {"22": 22001}}],
        ]
        cli.clone.return_value = clone
        cli.stop.side_effect = P.TransientError("timed out")
        cli.submit.return_value = 1
        with patch.object(FO, "_until", side_effect=_poll_fast), patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_renew(cfg, cli, ["s1"], pace=0, poll=0.01, ssh_poll=0.01,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        op_after = FO.op()
        self.assertIsNone(op_after.get("error"), op_after)
        self.assertTrue(op_after["servers"]["s1"]["stopped"] and op_after["servers"]["s1"]["up"])
        self.assertEqual(op_after["servers"]["s1"]["job"], new_row["id"])

    def test_stop_refused_reverts_even_without_hid_and_standby_aborts(self) -> None:
        save_json(F.state_file("op.json"), {"kind": "swap", "ids": ["s1"], "active": True, "servers": {"s1": {}}, "steps": []})
        cli = Mock()
        cli.stop.side_effect = P.Refused("不可停")
        with self.assertRaises(P.Refused):
            FO.stop_job(FO._Run(0), cli, "s1", {"id": "j-old", "poolName": "p1"}, "ALICE", wait_s=5, poll=0.0, pool="p1")
        self.assertFalse(FO.op()["servers"]["s1"]["stop_sent"])
        # 失去主租约时在 cli.stop 前直接中止
        cli.reset_mock()
        with patch.object(LS, "primary", return_value=False):
            with self.assertRaisesRegex(P.PlatformError, "停止作业中止"):
                FO.stop_job(FO._Run(0), cli, "s1", {"id": "j-old", "poolName": "p1"}, "ALICE", wait_s=5, poll=0.0, pool="p1")
        cli.stop.assert_not_called()

    def test_stop_refused_and_auth_error_with_hid_abort_renewing(self) -> None:
        for exc in (P.Refused("作业不可停"), P.AuthError("令牌失效")):
            with self.subTest(exc=type(exc).__name__):
                save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["h1"], "active": True, "servers": {"h1": {}}, "steps": []})
                save_json(O.state_dir() / "renew.json", {})
                cli = Mock()
                cli.stop.side_effect = exc
                with self.assertRaises(type(exc)):
                    FO.stop_job(FO._Run(0), cli, "h1", {"id": "j-old", "poolName": "p1"}, "ALICE",
                                wait_s=5, poll=0.0, hid="h1", pool="p1")
                self.assertFalse(FO.op()["servers"]["h1"]["stop_sent"])
                self.assertNotIn("h1", R.state()["renewing"])
                cli.roles.assert_not_called()


class OpGraceAndAutoRecoverLinkageTest(SmallTest):
    """验证操作交接宽限、跨操作持久化防重提、批量隔离、项目页正负对照与多用户脱敏。"""

    def setUp(self) -> None:
        self.d = isolated(self, lan="on", primary=True)
        self.now = 1_800_000_000.0
        self.enterContext(UT.freeze_clock(self.now))
        self.enterContext(patch.object(FO, "notify"))

    def test_interrupted_stop_grace_suppresses_false_down_but_allows_auto_recover(self) -> None:
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["h1"], "active": False, "error": "提交前出错",
            "ended": round(self.now), "servers": {"h1": {"stop_sent": True, "stopped": True}},
        })
        cfg_h = {"h1": {"id": "h1", "label": "主机1", "ssh": "root@192.0.2.10", "port": 22001,
                        "platform": "https://example.org", "platform_job": "ALICE", "platform_pool": "pool-a"}}
        for dt in (30, 210):
            e = {"id": "h1", "label": "主机1", "error": "ssh 超时", "status": None}
            notices = O.health([e], cfg_h, self.now + dt, fleet_ids=set())
            self.assertEqual(notices, [])
            self.assertEqual(e["health"]["state"], "renew")
            self.assertTrue(e["health"]["allow_recover"])
        slot = {"id": "h1", "holder": "ALICE", "label": "主机1", "job": "ALICE", "pool": "pool-a",
                "ssh": "root@192.0.2.10", "port": 22001, "mine": True}
        clone = {"taskName": "ALICE", "cloneTaskRoleVOList": [{"cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}]}
        save_json(F.state_file("boot.json"), {"h1": {"job_id": "j-old", "job": "ALICE", "pool": "pool-a", "clone": clone}})
        cli = Mock()
        cli.roles.return_value = [{"status": "5", "portMap": {"22": 22001}}]
        cli.jobs.return_value = P.JobPage({"workManageVOList": [], "total": 0})
        started: list[dict] = []
        fcfg = {"servers": [], "private_pools": [], "auto_recover": True, "auto_recover_min": 3}
        with patch.dict(FO.SESS, {"cli": cli, "at": self.now}), \
             patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}), \
             patch.object(FO.FB, "slots", return_value=[slot]):
            FO.auto_recover_tick(fcfg, hosts=[e], t=self.now + 210, start_fn=lambda *a, **k: started.append(k), pace=0)
        self.assertEqual([x["ids"] for x in started], [["h1"]])

    def test_pending_submit_hard_trip_survives_grace_expiry_dismiss_and_since_drift(self) -> None:
        # 模拟 run_renew 发出提交后超时退出，随后宽限过期、op.json 被 dismiss、且失联 since 漂移 >60s：绝不重提
        FO._mark_recover_submitting("h1", None, self.now)
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["h1"], "active": False, "error": "等待运行超时",
            "ended": round(self.now), "servers": {"h1": {"stop_sent": True, "stopped": True, "submit_sent": True}},
        })
        cfg_h = {"h1": {"id": "h1", "label": "主机1", "ssh": "root@192.0.2.10", "port": 22001,
                        "platform": "https://example.org", "platform_job": "ALICE", "platform_pool": "pool-a"}}
        O.health([{"id": "h1", "label": "主机1", "error": "ssh 超时", "status": None}], cfg_h, self.now + 30, fleet_ids=set())
        e_exp = {"id": "h1", "label": "主机1", "error": "ssh 超时", "status": None}
        notices_out = O.health([e_exp], cfg_h, self.now + FO.OP_GRACE_S + 20, probe=lambda _: True, fleet_ids=set())
        self.assertEqual(e_exp["health"]["state"], "down")
        self.assertEqual(len(notices_out), 1)
        FO.dismiss()  # 清空 op.json，且人为漂移 since 超过 RECOVER_DOWN_TOL_S=60
        e_exp["health"]["since"] = self.now + 120
        slot = {"id": "h1", "holder": "ALICE", "label": "主机1", "job": "ALICE", "pool": "pool-a", "port": 22001, "mine": True}
        clone = {"taskName": "ALICE", "cloneTaskRoleVOList": [{"cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}]}
        save_json(F.state_file("boot.json"), {"h1": {"job_id": "j-old", "job": "ALICE", "pool": "pool-a", "clone": clone}})
        cli = Mock()
        cli.roles.return_value = [{"status": "5", "portMap": {"22": 22001}}]
        cli.jobs.return_value = P.JobPage({"workManageVOList": [], "total": 0})
        started: list[dict] = []
        fcfg = {"servers": [], "private_pools": [], "auto_recover": True, "auto_recover_min": 3}
        with patch.dict(FO.SESS, {"cli": cli, "at": self.now}), \
             patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}), \
             patch.object(FO.FB, "slots", return_value=[slot]):
            FO.auto_recover_tick(fcfg, hosts=[e_exp], t=self.now + FO.OP_GRACE_S + 200, start_fn=lambda *a, **k: started.append(k), pace=0)
        self.assertEqual(started, [])

    def test_collect_project_grace_positive_and_negative_controls(self) -> None:
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["s1"], "active": False, "error": None,
            "done": round(self.now), "ended": round(self.now), "servers": {"s1": {"up": True, "ka": True}},
        })
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_dir = td_p / "out"
            C.hosts_file().write_text('[[hosts]]\nid = "s1"\nlabel = "S1"\nssh = "root@192.0.2.10"\nport = 22001\n', encoding="utf-8")
            mfile = td_p / "monitor.toml"
            mfile.write_text('[project]\nid = "p1"\ntitle = "P1"\n[[hosts]]\nid = "s1"\n[[queues]]\nid = "q1"\nhost = "s1"\nlist = "/tmp/q.txt"\n', encoding="utf-8")
            pcfg = C.load(mfile)
            # 提供含活跃任务的假队列使 _no_work 保持 False，确保 host_down 告警真实可触发
            glob_snap = {"hosts": [{"id": "s1", "status": {"running": [{"project": pcfg["id"], "name": "train1"}]}}]}
            # 1) 宽限期内：推进 fails/since、保留管理员交接标签、且不发 host_down:s1 告警
            COL.build(pcfg, {"s1": (None, "ssh 超时")}, out_dir, lan={"ok": True}, glob_snap=glob_snap, t=self.now + 20)
            snap_in = COL.build(pcfg, {"s1": (None, "ssh 超时")}, out_dir, lan={"ok": True}, glob_snap=glob_snap, t=self.now + 200)
            self.assertFalse(any(a.get("key") == "host_down:s1" for a in snap_in["alerts"]))
            self.assertEqual(snap_in["hosts"][0].get("op_label"), "续租交接中")
            # 2) 对照组：宽限到期（>= OP_GRACE_S=240s）后同一离线主机立刻升级并触发 host_down:s1 告警
            snap_out = COL.build(pcfg, {"s1": (None, "ssh 超时")}, out_dir, lan={"ok": True}, glob_snap=glob_snap, t=self.now + FO.OP_GRACE_S + 10)
            self.assertTrue(any(a.get("key") == "host_down:s1" for a in snap_out["alerts"]))

    def test_batch_active_done_at_and_worker_last_ok_ends_grace_for_recover(self) -> None:
        # 1) 批量续租仍 active 时：已完成单机 A 立即退出 busy_ops，按 done_at 计时并在宽限期内凭 last_ok 提前结束
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["a", "b"], "active": True, "t0": round(self.now - 10),
            "done_at": {"a": self.now}, "servers": {"a": {"ka": True}, "b": {"stop_sent": True}},
        })
        with patch.object(FO, "_live", return_value=True):
            bops = FO.busy_ops()
            self.assertNotIn("a", bops)
            self.assertIn("b", bops)
            self.assertIsNotNone(FO.host_op_grace("a", now=self.now + 30))
            self.assertIsNone(FO.host_op_grace("a", now=self.now + 30, last_ok=self.now + 10))
        # 2) worker 分支 _host_down_info 传入 last_ok：操作于 t 结束、t+10 采通、t+20 再真掉线 → t+205 立即放行恢复
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["h1"], "active": False, "ended": round(self.now), "done": round(self.now),
            "servers": {"h1": {"ka": True}},
        })
        slot = {"id": "h1", "holder": "ALICE", "label": "H1", "job": "ALICE", "pool": "pool-a", "port": 22001, "mine": True}
        e_down = {"id": "h1", "health": {"state": "down", "fails": 3, "since": self.now + 20, "last_ok": self.now + 10}}
        online, fails, since = FO._host_down_info(slot, {"h1": e_down}, {}, now=self.now + 205)
        self.assertEqual((online, fails, since), (False, 3, self.now + 20))
        # 3) 正在 active 操作期间即使快照仍是旧 ok，_host_down_info 也不返回在线（防误清恢复状态）
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["h1"], "active": True, "t0": round(self.now)})
        e_stale_ok = {"id": "h1", "health": {"state": "ok", "fails": 0, "since": None, "last_ok": self.now - 30}}
        with patch.object(FO, "_live", return_value=True):
            self.assertEqual(FO._host_down_info(slot, {"h1": e_stale_ok}, {}, now=self.now + 5), (False, 0, None))

    def test_unresolved_submit_survives_stale_online_blocks_force_renew_and_unblocks_borrow(self) -> None:
        # 真实 run_renew 发出提交后确认超时：旧在线样本绝不清除硬熔断，且同时阻断临期强续、放行借用归还
        clone = {"taskName": "ALICE", "poolId": "p1", "machineAmount": 1, "envMap": {},
                 "cloneTaskRoleVOList": [{"allocatedQuantity": 2, "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}]}
        srv = {"id": "s1", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": 22001, "pool": "pool-a"}
        cfg = {"platform": "https://example.org", "platform_user": "u", "lease_days": 7, "private_pools": ["pool-a"],
               "auto_renew": True, "force_renew_min": 30, "auto_recover": True, "servers": [srv]}
        save_json(F.state_file("boot.json"), {"s1": {"job_id": "j-old", "job": "ALICE", "pool": "pool-a", "clone": clone}})
        st_ts = round(self.now - 7 * 86400 + 600)
        F._save_state({"s1": {"fails": 0, "down": None, "started": st_ts,
                              "sample": {"t": round(self.now - 10), "started": st_ts, "state": "keepalive"}}})
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "active": True, "servers": {"s1": {}},
                                            "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")]})
        cli = Mock()
        cli.jobs.return_value = P.JobPage({"workManageVOList": [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}], "total": 1})
        cli.roles.side_effect = [[{"status": "1", "portMap": {"22": 22001}}], [{"status": "5", "portMap": {"22": 22001}}]]
        cli.clone.return_value = clone
        cli.submit.return_value = None
        FO.run_renew(cfg, cli, ["s1"], pace=0, wait_s=0, poll=0.0, probe=lambda _: ("keepalive", ""), t=self.now)
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"].get("s1")))
        # 旧 sample.t = now-10 < submit_t = now：auto_recover 绝不清除硬熔断
        FO._recover_candidates([srv], {}, F._load_state(), FO.auto_recover_state(),
                               FO.boot(), self.now + 30, 180, True, cfg=cfg)
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"].get("s1")))
        # 临期强续与 _auto_renew_blocked 均消费未决提交硬熔断，且借用归还不再死等
        started: list[dict] = []
        sess_ok = {"logged_in": True, "state": "ok"}
        with patch.object(FO, "session", return_value=sess_ok):
            FO.auto_renew_tick(cfg, hosts=[], t=self.now + 30, start_fn=lambda *a, **k: started.append(k))
        self.assertEqual(started, [])
        self.assertIn("已自动停用待核对", FO._auto_renew_blocked(cfg, FO.auto_renew_state(), sess_ok, self.now + 30).get("s1", ""))
        cfg_b = {**cfg, "servers": [{**srv, "borrow_since": round(self.now - 3600), "borrow_for": "p1",
                                     "borrow_until": C.fmt_time(self.now + 3600, year=True)}]}
        self.assertTrue(F.borrowed(cfg_b["servers"][0]))
        self.assertFalse(FO.recover_defer_borrow_return("s1", cfg=cfg_b, t=self.now + 30, returning=False))
        # 对照组：收到严格晚于 submit_t 的新在线样本（t=now+60）解除硬熔断后，临期强续与借用暂缓均恢复正常
        FO._clear_recover_host("s1", online_at=self.now + 60)
        self.assertNotIn("s1", FO.auto_recover_state()["tried"])
        self.assertTrue(FO.recover_defer_borrow_return("s1", cfg=cfg_b, t=self.now + 70, returning=False))
        with patch.object(FO, "session", return_value=sess_ok):
            FO.auto_renew_tick(cfg, hosts=[], t=self.now + 70, start_fn=lambda *a, **k: started.append(k))
        self.assertEqual([x["ids"] for x in started], [["s1"]])

    def test_renew_guard_isolated_from_old_since_and_finish_keeps_submit_t(self) -> None:
        # 1) R4-P1-1 & R5-P1-1：毫秒精度 submit_t（1100.800）与组内机 F.record sample.t（1100.600）均保留毫秒，绝不向上取整误清硬熔断
        FO._mark_recover_try("s2", 900, 1000.0)
        FO._mark_recover_submitting("s2", 900, 1100.8)
        FO._finish_recover_try("s2", 900, ok=False, err="确认超时", phase="uncertain", submit_sent=True, t=1200.0)
        self.assertAlmostEqual(FO.auto_recover_state()["tried"]["s2"]["submit_t"], 1100.8, places=3)
        from tests.test_fleet import probe_out
        C.hosts_file().write_text('[fleet]\nlease_days = 7\n[[fleet.servers]]\nid = "s2"\nholder = "ALICE"\nssh = "root@192.0.2.10"\nport = 22001\npool = "pool-a"\n', encoding="utf-8")
        fcfg = F.conf()
        assert fcfg is not None
        st_f: dict = {}
        F.record(fcfg["servers"][0], probe_out(), None, fcfg, st_f, 1100.6)
        self.assertAlmostEqual(st_f["sample"]["t"], 1100.6, places=3)
        FO._clear_recover_host("s2", online_at=st_f["sample"]["t"])
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"].get("s2")))
        FO._clear_recover_host("s2", online_at=1100.9)
        self.assertNotIn("s2", FO.auto_recover_state()["tried"])
        # 2) P1-1 & R4-P1-5：真实 run_renew 第 1 次超时留下未决守卫后，第 2 次人工续租遭 Refused 绝不清除第 1 次守卫
        clone = {"taskName": "ALICE", "poolId": "p1", "machineAmount": 1, "envMap": {},
                 "cloneTaskRoleVOList": [{"allocatedQuantity": 2, "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}]}
        srv = {"id": "s1", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": 22001, "pool": "pool-a"}
        cfg = {"platform": "https://example.org", "platform_user": "u", "lease_days": 7, "private_pools": ["pool-a"], "servers": [srv]}
        save_json(F.state_file("auto_recover.json"), {
            "tried": {"s1": {"since": 900, "t": 905, "phase": "blocked", "submit_sent": False, "ok": False}},
        })
        old_j = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}
        cli = Mock()
        cli.jobs.return_value = P.JobPage({"workManageVOList": [old_j], "total": 1})
        cli.roles.side_effect = [[{"status": "1", "portMap": {"22": 22001}}], [{"status": "5", "portMap": {"22": 22001}}],
                                 [{"status": "1", "portMap": {"22": 22001}}], [{"status": "5", "portMap": {"22": 22001}}]]
        cli.clone.return_value = clone
        cli.submit.side_effect = [None, P.Refused("满卡拒绝")]
        for _ in range(2):
            save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "active": True, "servers": {"s1": {}},
                                                "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")]})
            FO.run_renew(cfg, cli, ["s1"], pace=0, wait_s=0, poll=0.0, probe=lambda _: ("keepalive", ""), t=self.now)
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"].get("s1")))

    def test_batch_per_host_done_at_standby_op_readonly_and_existing_down(self) -> None:
        # 1) 批量续租 A 已在 t=1000 完成且 t=1050 采通，后续 B 在 t=1800 失败：A 不受整批 ended=1800 覆写
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["a", "b"], "active": False, "error": "B 失败", "ended": self.now + 800,
            "done_at": {"a": self.now}, "servers": {"a": {"ka": True}, "b": {"stop_sent": True}},
        })
        self.assertIsNone(FO.host_op_grace("a", now=self.now + 810, last_ok=self.now + 50))
        self.assertIsNotNone(FO.host_op_grace("b", now=self.now + 810))
        # 2) 备用节点读取崩溃遗留 op.json 绝不写盘或发事件
        save_json(F.state_file("op.json"), {
            "kind": "renew", "ids": ["a"], "active": True, "pid": 99999999,
            "t0": round(self.now - 3600), "steps": [{"name": "停旧", "state": "run", "note": None}],
        })
        with patch.object(LS, "primary", return_value=False), patch.object(FO, "_op_event") as ev_mock:
            ro = FO.op()
        self.assertFalse(ro["active"])
        ev_mock.assert_not_called()
        self.assertTrue(FO.load_json(F.state_file("op.json"), {})["active"])
        # 3) 操作前已经 down 的主机遇到中断不伪装成 renew
        save_json(F.state_file("op.json"), {
            "kind": "recover", "ids": ["h1"], "active": False, "error": "中断", "ended": round(self.now),
            "servers": {"h1": {"stop_sent": True}},
        })
        save_json(O.state_dir() / "health.json", {"h1": {"fails": 5, "since": self.now - 500, "down": "原有掉线", "warned": []}})
        e = {"id": "h1", "label": "H1", "error": "ssh 超时", "status": None}
        O.health([e], {"h1": {}}, self.now + 20, fleet_ids=set())
        self.assertEqual(e["health"]["state"], "down")

    def test_multiuser_view_sanitizes_grace_fields_both_orders(self) -> None:
        add_account("admin", role="admin")
        add_account("alice", role="user")
        C.hosts_file().write_text(
            '[[hosts]]\nid = "h1"\nlabel = "H1"\nssh = "root@192.0.2.10"\nport = 22001\nusers = ["alice"]\n'
            'platform = "https://example.org"\nplatform_job = "ALICE"\nplatform_pool = "pool-a"\n',
            encoding="utf-8",
        )
        admin_who = U.Ident("admin", "admin", frozenset({"read", "write", "admin"}), "session", "k-adm")
        user_who = U.Ident("alice", "user", frozenset({"read"}), "session", "k-usr")
        save_json(F.state_file("op.json"), {
            "kind": "recover", "ids": ["h1"], "active": False, "error": "中断",
            "ended": round(self.now), "servers": {"h1": {"stop_sent": True}},
        })
        cfg_h = {h["id"]: h for h in C.active_hosts()}
        e = {"id": "h1", "label": "H1", "error": "ssh 超时", "status": None}
        O.health([e], cfg_h, self.now + 30, fleet_ids=set())
        snap = {"generated": round(self.now + 30), "hosts": [e], "projects": {}, "regs": {}, "alerts": [], "notices": []}
        for first, second in ((admin_who, user_who), (user_who, admin_who)):
            v1, v2 = U.view(first, snap), U.view(second, snap)
            adm_h = (v1 if first.role == "admin" else v2)["hosts"][0]
            usr_h = (v2 if first.role == "admin" else v1)["hosts"][0]
            self.assertTrue(adm_h["health"]["allow_recover"])
            self.assertEqual((usr_h["op_kind"], usr_h["op_label"], usr_h["health"]["why"]), ("maint", "维护中", "维护中"))
            self.assertNotIn("grace", usr_h["health"])
            self.assertNotIn("allow_recover", usr_h["health"])
            self.assertNotIn("last_ok", usr_h["health"])
        # 在途操作且主机仍在线（op_kind="renew", state="ok", last_ok=100）：非管理员同样剥离 last_ok（R3-P2-2）
        e_ok_op = {"id": "h1", "label": "H1", "error": None, "status": {}, "op_kind": "renew", "op_label": "续租中",
                   "health": {"state": "ok", "fails": 0, "since": None, "why": None, "last_ok": round(self.now)}}
        snap_ok = {"generated": round(self.now + 40), "hosts": [e_ok_op], "projects": {}, "regs": {}, "alerts": [], "notices": []}
        usr_ok = U.view(user_who, snap_ok)["hosts"][0]
        self.assertEqual(usr_ok["op_label"], "续租中")
        self.assertNotIn("last_ok", usr_ok["health"])


class SubmitJobFallbackAndReconcileTest(SmallTest):
    """验证 submit_job 伪 ID 回退、端口强核验、防早停误认、poolName 兜底与抢卡核对安全边界。"""

    def setUp(self) -> None:
        self.d = isolated(self, lan="on", primary=True, hosts_toml=NO_HOSTS)
        self.now = C.parse_time("2026-11-06 10:00:00")
        assert self.now is not None
        self.enterContext(UT.freeze_clock(self.now))
        self.enterContext(patch.object(FO, "notify"))
        self.clone = {
            "taskName": "ALICE", "poolId": "p1", "machineAmount": 1, "envMap": {},
            "cloneTaskRoleVOList": [{"allocatedQuantity": 2, "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "22001"}]}],
        }

    def test_submit_scalar_or_fake_id_falls_back_and_enforces_port_check(self) -> None:
        for ret_val, roles_side in (
            (1, None),
            ("200", None),
            ({"id": "fake-req-9999"}, [P.PlatformError("404 Not Found"), [{"status": "1", "portMap": {"22": 22001}}]]),
            ({"id": "fake-req-8888"}, [[{"status": "6"}], [{"status": "1", "portMap": {"22": 22001}}]]),
        ):
            with self.subTest(ret_val=ret_val):
                save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}},
                                                    "steps": [{"name": "提交", "state": "run", "note": None}]})
                old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "createTime": "2026-11-05 09:00:00"}
                new_row = {"id": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "taskName": "ALICE", "poolName": "pool-a",
                           "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
                cli = Mock()
                cli.submit.return_value = ret_val
                cli.jobs.side_effect = [
                    P.JobPage({"workManageVOList": [old_row], "total": 1}),
                    P.JobPage({"workManageVOList": [new_row, old_row], "total": 2}),
                ]
                if roles_side is not None:
                    cli.roles.side_effect = roles_side
                else:
                    cli.roles.return_value = [{"status": "1", "portMap": {"22": 22001}}]
                got = FO.submit_job(FO._Run(0), cli, "h1", self.clone, "ALICE", "pool-a",
                                    wait_s=5, poll=0.0, old_jid="j-old", port=22001)
                self.assertEqual(got["id"], new_row["id"])

    def test_submit_rejects_wrong_port_unique_cand_and_unverified_synthetic_and_decoy_page1(self) -> None:
        # 1) 唯一候选端口不符（22002 != 22001）绝不误认领
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}}, "steps": []})
        old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "createTime": "2026-11-05 09:00:00"}
        wrong = {"id": "j-other", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        cli1 = Mock()
        cli1.submit.return_value = None
        cli1.jobs.side_effect = [P.JobPage({"workManageVOList": [old_row], "total": 1}), P.JobPage({"workManageVOList": [wrong, old_row], "total": 2})]
        cli1.roles.return_value = [{"status": "1", "portMap": {"22": 22002}}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli1, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, old_jid="j-old", port=22001)
        # 2) 返回 ID 角色缺端口映射且不在列表中：绝不凭空合成
        cli2 = Mock()
        cli2.submit.return_value = {"id": "bad-3"}
        cli2.jobs.side_effect = [P.JobPage({"workManageVOList": [old_row], "total": 1}),
                                 P.JobPage({"workManageVOList": [old_row], "total": 1}),
                                 P.JobPage({"workManageVOList": [old_row], "total": 1})]
        cli2.roles.return_value = [{"status": "1"}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli2, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, old_jid="j-old", port=22001)
        # 3) 返回 ID 在第 2 页且 roles 证实端口时才认领，不被第 1 页 decoy 早停；roles=[] 零端口证据绝不认领
        decoy = {"id": "decoy", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:02"}
        real_ret = {"id": "real-p2", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        p1 = P.JobPage({"workManageVOList": [decoy, *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a"} for i in range(49)]],
                        "total": 51, "pages": 2, "pageNum": 1}, page_num=1)
        p2 = P.JobPage({"workManageVOList": [real_ret], "total": 51, "pages": 2, "pageNum": 2}, page_num=2)
        cli_noport = Mock()
        cli_noport.submit.return_value = {"id": "real-p2"}
        cli_noport.roles.return_value = []
        cli_noport.jobs.side_effect = [P.JobPage({"workManageVOList": [old_row], "total": 1}), p1, p2]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli_noport, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, old_jid="j-old", port=22001)
        self.assertLessEqual(cli_noport.roles.call_count, 5)
        # 返回 ID 角色查询遇 Refused 或非 404 业务 PlatformError 立即上抛，不静默回退（P1-6）
        for exc in (P.Refused("接口拒绝"), P.PlatformError("参数错误")):
            cli_err = Mock()
            cli_err.submit.return_value = {"id": "ret-err-1"}
            cli_err.jobs.return_value = P.JobPage({"workManageVOList": [old_row], "total": 1})
            cli_err.roles.side_effect = exc
            with self.assertRaises(type(exc)):
                FO.submit_job(FO._Run(0), cli_err, "h1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0.0, old_jid="j-old", port=22001)
        # 真实翻第 2 页命中返回 ID：第 1 轮 roles=[] 触发翻页读取第 2 页但暂不认领，第 2 轮 roles 补齐端口后认领
        role_calls = [0]

        def _roles_p2(jid):
            role_calls[0] += 1
            if role_calls[0] <= 1:
                return []
            return [{"status": "1", "portMap": {"22": 22001}}] if jid == "real-p2" else [{"status": "1", "portMap": {"22": 22002}}]

        cli3 = Mock()
        cli3.submit.return_value = {"id": "real-p2"}
        cli3.roles.side_effect = _roles_p2
        cli3.jobs.side_effect = [P.JobPage({"workManageVOList": [old_row], "total": 1}), p1, p2, p1, p2]
        with patch.object(FO, "_until", side_effect=_poll_fast):
            got3 = FO.submit_job(FO._Run(0), cli3, "h1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0.0, old_jid="j-old", port=22001)
        self.assertEqual(got3["id"], "real-p2")
        self.assertTrue(any(c.kwargs.get("page_num") == 2 for c in cli3.jobs.call_args_list))

    def test_submit_without_ret_id_reads_page2_past_wrong_port_or_notime_decoy(self) -> None:
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}}, "steps": []})
        old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "createTime": "2026-11-05 09:00:00"}
        real = {"id": "real-p2", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        for decoy, decoy_port, tot, pgs in (
            ({"id": "decoy-p1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:02"}, 22002, 51, 2),
            ({"id": "notime-p1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}, 22001, 51, 2),
            ({"id": "notime-p1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}, 22001, 120, 3),
        ):
            with self.subTest(decoy=decoy["id"], tot=tot):
                p1 = P.JobPage({"workManageVOList": [decoy, *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a"} for i in range(49)]],
                                "total": tot, "pages": pgs, "pageNum": 1}, page_num=1)
                p2 = P.JobPage({"workManageVOList": [real], "total": tot, "pages": pgs, "pageNum": 2}, page_num=2)
                cli = Mock()
                cli.submit.return_value = None
                cli.jobs.side_effect = [P.JobPage({"workManageVOList": [old_row], "total": 1}), p1, p2]
                cli.roles.side_effect = lambda jid, dp=decoy_port: [{"status": "1", "portMap": {"22": 22001 if jid == "real-p2" else dp}}]
                got = FO.submit_job(FO._Run(0), cli, "h1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0.0, old_jid="j-old", port=22001)
                self.assertEqual(got["id"], "real-p2")
                self.assertTrue(any(c.kwargs.get("page_num") == 2 for c in cli.jobs.call_args_list))

    def test_submit_http_403_with_404_in_id_raises_and_fail_probe_capped(self) -> None:
        # 1) R4-P1-6：真实 Client.roles("ret-404-1") 收到 HTTP 403 时，绝不因路径含 "404" 误判 404 回退
        import urllib.error
        cli_http = P.Client("https://example.org")
        http_403 = urllib.error.HTTPError("https://example.org/api/workManage/getWorkTaskInfo/ret-404-1", 403, "Forbidden", {}, None)
        with patch.object(cli_http.http, "open", side_effect=http_403):
            with self.assertRaises(P.PlatformError) as cm:
                cli_http.roles("ret-404-1")
        self.assertEqual(cm.exception.http_status, 403)
        self.assertFalse(P.is_http_404(cm.exception))
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}}, "steps": []})
        cli_s = Mock()
        cli_s.submit.return_value = {"id": "ret-404-1"}
        cli_s.jobs.return_value = P.JobPage({"workManageVOList": [], "total": 0})
        cli_s.roles.side_effect = cm.exception
        with self.assertRaisesRegex(P.PlatformError, "403"):
            FO.submit_job(FO._Run(0), cli_s, "h1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0.0, port=22001)
        # 2) 普通无 ret_id 路径下 10 条非活跃新候选最多仅触发 _MAX_FAIL_ROLE_PROBES=3 次 roles 探测
        inactive = [{"id": f"st-{i}", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "createTime": "2026-11-06 10:00:05"} for i in range(10)]
        cli_cap = Mock()
        cli_cap.submit.return_value = None
        cli_cap.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), P.JobPage({"workManageVOList": [], "total": 0}),
                                    P.JobPage({"workManageVOList": inactive, "total": 10})]
        cli_cap.roles.return_value = []
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli_cap, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, port=22001)
        self.assertEqual(cli_cap.roles.call_count, FO._MAX_FAIL_ROLE_PROBES)

    def test_r5_conflict_status_decoy_waiting_404_cache_and_reconcile_page2_auth_error(self) -> None:
        # 1) R5-P1-3：同名同池含冲突未知状态行（status=5, taskStatus=UNKNOWN）时，_job_evidence 与 _check_recover_slot 均判 unknown 不放行
        slot = {"id": "s1", "holder": "ALICE", "job": "ALICE", "pool": "pool-a", "port": 22001}
        conf_row = {"id": "j-conf", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "status": "5", "taskStatus": "UNKNOWN"}
        cli_c = Mock()
        cli_c.roles.return_value = [{"status": "5", "portMap": {"22": 22001}}]
        cli_c.jobs.return_value = P.JobPage({"workManageVOList": [conf_row], "total": 1})
        ev, fault, active, unc = FO._check_recover_slot(cli_c, slot, [slot], {"job_id": "j-old", "job": "ALICE", "pool": "pool-a"})
        self.assertTrue(ev is not None and ev.state == "unknown" and unc and not fault)
        # 2) R5-P1-4：完整 2 页中真实新作业 roles 暂空/瞬态异常时，绝不误认领第 1 页缺 createTime 诱饵
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}}, "steps": []})
        notime = {"id": "notime-p1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}
        real = {"id": "real-p2", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        p1 = P.JobPage({"workManageVOList": [notime, *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a"} for i in range(49)]], "total": 51, "pages": 2, "pageNum": 1}, page_num=1)
        p2 = P.JobPage({"workManageVOList": [real], "total": 51, "pages": 2, "pageNum": 2}, page_num=2)
        cli_d = Mock()
        cli_d.submit.return_value = None
        cli_d.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), P.JobPage({"workManageVOList": [], "total": 0}), p1, p2]
        cli_d.roles.side_effect = lambda jid: [] if jid == "real-p2" else [{"status": "1", "portMap": {"22": 22001}}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli_d, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, port=22001)
        # 3) R6-P2-1：无 ret_id 第 1 页候选 roles 返回 HTTP 404 时安全跳过并翻第 2 页命中真实新作业，非运行候选 404 也不上抛
        p1_404 = P.JobPage({"workManageVOList": [
            {"id": "cand-404", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:04"},
            {"id": "st-404", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "createTime": "2026-11-06 10:00:03"},
            *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a"} for i in range(48)],
        ], "total": 51, "pages": 2, "pageNum": 1}, page_num=1)
        cli_404 = Mock()
        cli_404.submit.return_value = None
        cli_404.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), P.JobPage({"workManageVOList": [], "total": 0}), p1_404, p2]
        cli_404.roles.side_effect = lambda jid: (_ for _ in ()).throw(P.PlatformError("404", http_status=404)) if jid.endswith("404") else [{"status": "1", "portMap": {"22": 22001}}]
        got404 = FO.submit_job(FO._Run(0), cli_404, "h1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0.0, port=22001)
        self.assertEqual(got404["id"], "real-p2")
        # 4) R5-P1-2 & R6-P1-2：抢卡核对登录失败或第 2 页翻页抛 AuthError 前均已撤销旧 reconcile_no_new_job=True
        cfg_g = {"platform": "https://example.org", "platform_user": "u", "servers": [], "private_pools": []}
        save_json(F.state_file("op.json"), {"kind": "grab_reconcile", "ids": [], "active": True, "steps": [{"name": "登录", "state": "ok"}, {"name": "核对", "state": "run"}]})
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [{
            "id": "g-p2a", "mode": "open", "holder": "ALICE", "status": "needs_reconcile", "target_pool": "pool-a",
            "targets": [{"pool": "pool-a"}], "gpus": 2, "rev": 1,
            "attempt": {"id": "ap2", "submit_sent": True, "job_name": "ALICE", "port": 22001, "before_ids": [], "reconcile_no_new_job": True},
        }]})
        with patch.object(FO, "login", side_effect=P.AuthError("自动登录失败")):
            FO.run_grab_reconcile(cfg_g, None, "g-p2a", pace=0, t=self.now)
        self.assertFalse(FG.load_state()["tasks"][0]["attempt"]["reconcile_no_new_job"])

    def test_r6_end_to_end_invariants(self) -> None:
        # 1) R6-P1-1：连续两次未决续租刷新 submit_t 防第 2 次前旧样本误清；第 2 次 Refused 还原第 1 次 submit_t
        FO._mark_recover_submitting("s1", None, 1000.0, source="renew", guard_token="t1")
        FO._mark_recover_submitting("s1", None, 1100.8, source="renew", guard_token="t2")
        self.assertAlmostEqual(FO.auto_recover_state()["tried"]["s1"]["submit_t"], 1100.8, places=3)
        FO._clear_recover_host("s1", online_at=1100.6)
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"].get("s1")))
        FO._clear_renew_submit_guard("s1", guard_token="t2")
        self.assertAlmostEqual(FO.auto_recover_state()["tried"]["s1"]["submit_t"], 1000.0, places=3)
        # 2) R6-P1-3：roles 含冲突未知状态时 find_old 不判停；roles 空且列表仅有 waitingCount=0 时 _job_evidence 判 unknown
        slot = {"id": "s1", "holder": "ALICE", "job": "ALICE", "pool": "pool-a", "port": 22001}
        cli_rc = Mock()
        cli_rc.roles.return_value = [{"status": "5", "taskStatus": "UNKNOWN"}]
        cli_rc.jobs.return_value = P.JobPage({"workManageVOList": [{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0}], "total": 1})
        save_json(F.state_file("boot.json"), {"s1": {"job_id": "j-old", "job": "ALICE", "pool": "pool-a"}})
        self.assertFalse(FO.find_old(cli_rc, slot, lambda: None)[2])
        cli_wc = Mock()
        cli_wc.roles.return_value = []
        inv_wc = P.JobInventory(rows=[{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "waitingCount": 0}], history_complete=True, pages_read=1)
        self.assertEqual(FO._job_evidence(cli_wc, slot, boot_rec={"job_id": "j-old", "job": "ALICE", "pool": "pool-a"}, inventory=inv_wc).state, "unknown")
        # 3) R6-P1-4：真实新作业尚在排队（status=6, waitingCount=1）时，完整 2 页绝不误认领第 1 页缺时间诱饵
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}}, "steps": []})
        p1_q = P.JobPage({"workManageVOList": [{"id": "notime", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1},
                                               *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a"} for i in range(49)]],
                          "total": 51, "pages": 2, "pageNum": 1}, page_num=1)
        p2_q = P.JobPage({"workManageVOList": [{"id": "real-q", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0, "waitingCount": 1, "status": "6", "createTime": "2026-11-06 10:00:05"}],
                          "total": 51, "pages": 2, "pageNum": 2}, page_num=2)
        cli_q = Mock()
        cli_q.submit.return_value = None
        cli_q.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), P.JobPage({"workManageVOList": [], "total": 0}), p1_q, p2_q]
        cli_q.roles.return_value = [{"status": "1", "portMap": {"22": 22001}}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli_q, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, port=22001)
        # 4) R6-P1-5：ret_id 已命中列表但 roles 空绝不抢领 other；ret_id 未命中列表时绝不误认领前一天历史作业
        other_old = {"id": "other-1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-05 08:00:00"}
        real_hit = {"id": "ret-real", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        for poll_rows in ([real_hit, other_old], [other_old]):
            cli_r = Mock()
            cli_r.submit.return_value = {"id": "ret-real"}
            cli_r.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), P.JobPage({"workManageVOList": [], "total": 0}),
                                      P.JobPage({"workManageVOList": poll_rows, "total": len(poll_rows)})]
            cli_r.roles.side_effect = lambda jid: [] if jid == "ret-real" else [{"status": "1", "portMap": {"22": 22001}}]
            with self.assertRaisesRegex(P.PlatformError, "还没运行"):
                FO.submit_job(FO._Run(0), cli_r, "h1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0.0, port=22001)

    def test_submit_pool_filter_broken_and_fallback_truncated_blocks_recover(self) -> None:
        pool = "公用池(多卡)"
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["h1"], "servers": {"h1": {}},
                                            "steps": [{"name": "提交", "state": "run", "note": None}]})
        old_failed = {"id": "old-fail-1", "taskName": "ALICE", "poolName": pool, "runningCount": 0,
                      "failedCount": 1, "status": "FAILED", "createTime": "2026-11-06 09:58:00"}
        new_row = {"id": "new-real-9999", "taskName": "ALICE", "poolName": pool, "runningCount": 1,
                   "createTime": "2026-11-06 10:00:05"}
        submitted = False

        class BrokenPoolCli:
            def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1, page_size: int = 50):
                if pool_name:
                    return P.JobPage({"workManageVOList": [], "total": 0})
                rows = [new_row, old_failed] if submitted else [old_failed]
                return P.JobPage({"workManageVOList": rows, "total": len(rows)})

            def submit(self, c):
                nonlocal submitted
                submitted = True
                return 1

            def roles(self, jid):
                return [{"status": "1", "portMap": {"22": 22001}}] if jid == new_row["id"] else []

        got = FO.submit_job(FO._Run(0), BrokenPoolCli(), "h1", self.clone, "ALICE", pool, wait_s=5, poll=0.0, port=22001)
        self.assertEqual(got["id"], new_row["id"])
        # 回退查询 2 页后仍截断（total=120，前 2 页全为他池历史）：_check_recover_slot 与 _lookup_job 均保守判 unknown（P1-4）
        slot = {"id": "s1", "holder": "ALICE", "job": "ALICE", "pool": pool, "port": 22001}
        p1 = P.JobPage({"workManageVOList": [{"id": f"o1-{i}", "taskName": "ALICE", "poolName": "他池"} for i in range(50)],
                        "total": 120, "pages": 3, "pageNum": 1}, page_num=1)
        p2 = P.JobPage({"workManageVOList": [{"id": f"o2-{i}", "taskName": "ALICE", "poolName": "他池"} for i in range(50)],
                        "total": 120, "pages": 3, "pageNum": 2}, page_num=2)
        cli_rec = Mock()
        cli_rec.roles.return_value = [{"status": "5", "portMap": {"22": 22001}}]
        cli_rec.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), p1, p2]
        ev, fault, active, unc = FO._check_recover_slot(cli_rec, slot, [slot], {"job_id": "j-old", "job": "ALICE", "pool": pool})
        self.assertTrue(unc and active and not fault)
        self.assertEqual(ev.state if ev else None, "unknown")
        cli_lk = Mock()
        cli_lk.roles.return_value = [{"status": "5", "portMap": {"22": 22001}}]
        cli_lk.jobs.side_effect = [P.JobPage({"workManageVOList": [], "total": 0}), p1, p2]
        ev_out: dict = {}
        with self.assertRaisesRegex(FO._TruncatedJobs, "截断"):
            FO._lookup_job(
                cli_lk, [], slot, lambda: None, {}, boot_rec={"job_id": "j-old", "job": "ALICE", "pool": pool}, evidence_out=ev_out)
        self.assertNotIn("s1", ev_out)

    def test_fleetgrab_reconcile_fallback_and_never_opens_reset_with_saved_ret_id(self) -> None:
        pool = "公用池(A800)"
        cfg = {"platform": "https://example.org", "platform_user": "u", "servers": [], "private_pools": []}
        # 1) 伪 ID 404 + 服务端池过滤空 → 回退列表校验端口命中真实新作业
        task1 = {
            "id": "g-1", "mode": "open", "holder": "ALICE", "status": "needs_reconcile",
            "target_pool": pool, "targets": [{"pool": pool}], "gpus": 2, "rev": 1,
            "attempt": {"id": "att-1", "job_name": "ALICE", "port": 22001, "new_job_id": "fake-id-01", "before_ids": ["old-1"]},
        }
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [task1]})
        save_json(F.state_file("op.json"), {"kind": "grab_reconcile", "ids": [], "active": True,
                                            "steps": [{"name": "登录", "state": "ok"}, {"name": "核对", "state": "run"}]})
        real_new = {"id": "real-grab-id-1", "taskName": "ALICE", "poolName": pool,
                    "runningCount": 1, "createTime": "2026-11-06 10:00:05"}

        class ReconcileCli:
            def roles(self, jid):
                if jid == "fake-id-01":
                    raise P.PlatformError("404")
                return [{"status": "1", "portMap": {"22": 22001}}]

            def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1, page_size: int = 50):
                if pool_name:
                    return P.JobPage({"workManageVOList": [], "total": 0})
                return P.JobPage({"workManageVOList": [real_new, {"id": "old-1", "taskName": "ALICE", "poolName": pool, "runningCount": 0}], "total": 2})

        FO.run_grab_reconcile(cfg, ReconcileCli(), "g-1", pace=0, t=self.now)
        self.assertEqual(FG.load_state()["tasks"][0]["attempt"]["new_job_id"], "real-grab-id-1")
        # 2) 两轮连续核对：第 1 轮仅见缺 ID 行/缺时间/roles 异常均绝不覆写 orig_new_job_id；第 2 轮空列表仍不开放 reset_waiting
        task2 = {
            "id": "g-2", "mode": "open", "holder": "ALICE", "status": "needs_reconcile",
            "target_pool": pool, "targets": [{"pool": pool}], "gpus": 2, "rev": 1,
            "attempt": {"id": "att-2", "submit_sent": True, "submit_at": round(self.now - 10),
                        "job_name": "ALICE", "port": 22001, "new_job_id": "ret-99", "before_ids": ["old-1"]},
        }
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [task2]})
        cli_two = Mock()
        cli_two.roles.side_effect = [P.PlatformError("404"), []]
        cli_two.jobs.side_effect = [
            P.JobPage({"workManageVOList": [{"taskName": "ALICE", "poolName": pool, "runningCount": 1}], "total": 1}),
            P.JobPage({"workManageVOList": [], "total": 0}),
            P.JobPage({"workManageVOList": [], "total": 0}),
        ]
        FO.run_grab_reconcile(cfg, cli_two, "g-2", pace=0, t=self.now)
        att_r1 = FG.load_state()["tasks"][0]["attempt"]
        self.assertEqual((att_r1.get("new_job_id"), att_r1.get("orig_new_job_id")), ("ret-99", "ret-99"))
        self.assertFalse(att_r1.get("reconcile_no_new_job"))
        FO.run_grab_reconcile(cfg, cli_two, "g-2", pace=0, t=self.now + 30)
        att_r2 = FG.load_state()["tasks"][0]["attempt"]
        self.assertFalse(att_r2.get("reconcile_no_new_job"))
        self.assertEqual(att_r2.get("reconcile_new_state"), "unknown")

    def test_fleetgrab_reconcile_port_mismatch_unverified_and_revokes_stale_reset(self) -> None:
        pool = "公用池(A800)"
        cfg = {"platform": "https://example.org", "platform_user": "u", "servers": [], "private_pools": []}
        save_json(F.state_file("op.json"), {"kind": "grab_reconcile", "ids": [], "active": True,
                                            "steps": [{"name": "登录", "state": "ok"}, {"name": "核对", "state": "run"}]})
        # 1) 已保存 ID 端口不符（22002 != 22001）+ 列表候选缺时间/缺端口/roles 异常均绝不认领（P1-5）
        t1 = {"id": "g-pm", "mode": "open", "holder": "ALICE", "status": "needs_reconcile",
              "target_pool": pool, "targets": [{"pool": pool}], "gpus": 2, "rev": 1,
              "attempt": {"id": "a1", "job_name": "ALICE", "port": 22001, "new_job_id": "saved-wrong", "before_ids": []}}
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [t1]})
        cli1 = Mock()
        cli1.roles.side_effect = [[{"status": "1", "portMap": {"22": 22002}}], P.TransientError("502"), [{"status": "1"}]]
        cli1.jobs.return_value = P.JobPage({"workManageVOList": [
            {"id": "no-time", "taskName": "ALICE", "poolName": pool, "runningCount": 1},
            {"id": "err-role", "taskName": "ALICE", "poolName": pool, "runningCount": 1, "createTime": "2026-11-06 10:00:05"},
            {"id": "no-port", "taskName": "ALICE", "poolName": pool, "runningCount": 1, "createTime": "2026-11-06 10:00:06"},
        ], "total": 3})
        FO.run_grab_reconcile(cfg, cli1, "g-pm", pace=0, t=self.now)
        att1 = FG.load_state()["tasks"][0]["attempt"]
        self.assertEqual((att1["new_job_id"], att1["reconcile_new_state"]), ("saved-wrong", "unknown"))
        # 2) R3-P1-1：第 1 轮空列表置 reconcile_no_new_job=True，第 2 轮定位新作业后旧作业 roles 瞬态失败 → 立即撤销旧重置许可
        t2 = {"id": "g-rev", "mode": "migrate", "sid": "s1", "source_job_id": "j-src", "holder": "ALICE",
              "status": "needs_reconcile", "target_pool": pool, "targets": [{"pool": pool}], "gpus": 2, "rev": 1,
              "attempt": {"id": "a2", "submit_sent": True, "submit_at": round(self.now - 10),
                          "job_name": "ALICE", "port": 22001, "before_ids": [], "reconcile_no_new_job": True}}
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [t2]})
        cli2 = Mock()
        cli2.jobs.return_value = P.JobPage({"workManageVOList": [
            {"id": "j-new-ok", "taskName": "ALICE", "poolName": pool, "runningCount": 1, "createTime": "2026-11-06 10:00:05"},
        ], "total": 1})
        cli2.roles.side_effect = [[{"status": "1", "portMap": {"22": 22001}}], P.TransientError("502")]
        FO.run_grab_reconcile(cfg, cli2, "g-rev", pace=0, t=self.now + 20)
        att2 = FG.load_state()["tasks"][0]["attempt"]
        self.assertEqual((att2["new_job_id"], att2["reconcile_new_state"], att2["reconcile_old_state"]),
                         ("j-new-ok", "active", "unknown"))
        self.assertFalse(att2["reconcile_no_new_job"])
        # 3) R4-P1-2 & R4-P1-3：候选 roles 抛 AuthError 必撤销旧重置许可；首次定位新作业后旧作业 roles 抛 AuthError 不丢证据
        t3 = {"id": "g-a1", "mode": "migrate", "sid": "s1", "source_job_id": "j-src", "holder": "ALICE",
              "status": "needs_reconcile", "target_pool": pool, "targets": [{"pool": pool}], "gpus": 2, "rev": 1,
              "attempt": {"id": "a3", "submit_sent": True, "submit_at": round(self.now - 10),
                          "job_name": "ALICE", "port": 22001, "before_ids": [], "reconcile_no_new_job": True}}
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [t3]})
        cli3 = Mock()
        cli3.jobs.return_value = P.JobPage({"workManageVOList": [
            {"id": "j-cand-a", "taskName": "ALICE", "poolName": pool, "runningCount": 1, "createTime": "2026-11-06 10:00:05"},
        ], "total": 1})
        cli3.roles.side_effect = P.AuthError("登录失效")
        FO.run_grab_reconcile(cfg, cli3, "g-a1", pace=0, t=self.now + 30)
        self.assertFalse(FG.load_state()["tasks"][0]["attempt"]["reconcile_no_new_job"])
        t4 = {**t3, "id": "g-a2", "attempt": {**t3["attempt"], "id": "a4", "reconcile_no_new_job": False}}
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [t4]})
        cli4 = Mock()
        cli4.jobs.return_value = cli3.jobs.return_value
        cli4.roles.side_effect = [[{"status": "1", "portMap": {"22": 22001}}], P.AuthError("登录失效")]
        FO.run_grab_reconcile(cfg, cli4, "g-a2", pace=0, t=self.now + 40)
        att4 = FG.load_state()["tasks"][0]["attempt"]
        self.assertEqual((att4.get("new_job_id"), att4.get("reconcile_new_state")), ("j-cand-a", "active"))
        self.assertFalse(att4.get("reconcile_no_new_job"))

    def test_r7_five_entry_parity_start_reconcile_and_no_handoff_backoff(self) -> None:
        # 1) R7-P1-1 & R8-P1-1：经 HTTP 真实入口（含前后空白 ID）启动核对，外层 platform_conf 失败也已撤销陈旧 reconcile_no_new_job
        task = {"id": "g-start", "mode": "open", "holder": "ALICE", "status": "needs_reconcile",
                "target_pool": "pool-a", "targets": [{"pool": "pool-a"}], "gpus": 2, "rev": 1,
                "attempt": {"id": "as1", "submit_sent": True, "job_name": "ALICE", "port": 22001,
                            "before_ids": [], "reconcile_no_new_job": True}}
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [task]})
        with self.assertRaises(P.PlatformError):
            FO.start_grab_reconcile({"servers": [], "private_pools": []}, " g-start ", rev=1)
        att = FG.load_state()["tasks"][0]["attempt"]
        self.assertFalse(att.get("reconcile_no_new_job"))
        self.assertEqual(att.get("reconcile_new_state"), "unknown")
        # 2) R7-P1-2 & R7-P1-3：缺状态字段裸行与冲突角色行，在 5 个判停入口必须一致返回 unknown/未停机
        slot = {"id": "s1", "holder": "ALICE", "job": "ALICE", "pool": "pool-a", "port": 22001}
        boot_rec = {"job_id": "j-old", "job": "ALICE", "pool": "pool-a"}
        save_json(F.state_file("boot.json"), {"s1": boot_rec})
        for row, roles in (
            ({"id": "j-old", "taskName": "ALICE", "poolName": "pool-a"}, []),
            ({"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0}, [{"status": "5", "taskStatus": "UNKNOWN"}]),
        ):
            cli = Mock()
            cli.roles.return_value = roles
            cli.jobs.return_value = P.JobPage({"workManageVOList": [row], "total": 1})
            inv = P.JobInventory(rows=[row], history_complete=True, pages_read=1)
            self.assertEqual(FO._job_evidence(cli, slot, boot_rec=boot_rec, inventory=inv).state, "unknown")
            self.assertFalse(FO._lookup_job(cli, [], slot, lambda: None, {}, boot_rec=boot_rec)[3])
            self.assertFalse(FO.find_old(cli, slot, lambda: None)[2])
            with self.assertRaisesRegex(P.PlatformError, "暂缓判定"):
                FO._old_job(FO._Run(0), cli, "off", slot, {"s1"}, lambda _sid: ("down", ""), lambda _hid: ("down", ""))
            ev, fault, active, unc = FO._check_recover_slot(cli, slot, [slot], boot_rec)
            self.assertTrue(unc and not fault and (ev is None or ev.state == "unknown"))
        # 3) R7-P2-1：统一时钟为 self.now 验证提交前退避 no_handoff 不触发 240s 宽限（含去掉 no_handoff 的反向对照）
        t0 = self.now
        for exc in (FO._RecoverPoolFull("满卡"), P.TransientError("502")):
            save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["s1"], "active": True,
                                                "servers": {"s1": {}}, "steps": [{"name": "核对", "state": "run"}]})
            FO._handle_recover_failure("s1", slot, "ALICE（s1）", round(t0 - 200), t0, exc, FO._Run(0),
                                       submit_sent=False, refused=False, cli=None, hid="s1", created_renew=None, alerts=[])
            FO._Run(0).done()  # 由整批统一关闭 op
            self.assertIsNone(FO.host_op_grace("s1", now=t0 + 120))
            online, fails, since = FO._host_down_info(slot, {}, {"s1": {"fails": 3, "since": t0 - 200, "down": True}}, now=t0 + 120)
            self.assertEqual((online, fails, since), (False, 3, t0 - 200))
            op_no_flag = {**FO.op(), "servers": {"s1": {}}}
            self.assertIsNotNone(FO.host_op_grace("s1", now=t0 + 120, cur_op=op_no_flag))

    def test_r8_sync_homepage_bare_pending_and_grace_survives_dismiss(self) -> None:
        slot = {"id": "s1", "holder": "ALICE", "job": "ALICE", "pool": "pool-a", "port": 22001}
        boot_rec = {"job_id": "j-old", "job": "ALICE", "pool": "pool-a"}
        # 1) R8-P1-2：首页含同名同池新作业裸行，按名查询返回完整空列表时 _lookup_job 仍合并首页行并拒绝判停
        cli_bare = Mock()
        cli_bare.roles.return_value = []
        cli_bare.jobs.return_value = P.JobPage({"workManageVOList": [], "total": 0})
        home_bare = [{"id": "j-new-bare", "taskName": "ALICE", "poolName": "pool-a"}]
        _, _, why, is_stopped = FO._lookup_job(cli_bare, home_bare, slot, lambda: None, {}, boot_rec=boot_rec)
        self.assertFalse(is_stopped)
        self.assertIn("暂缓判定", why or "")
        # 2) R8-P2-1：known_id 终态后复核遇截断列表 + 端口未核实替代活跃作业 → 抛 _TruncatedJobs 进入 pending 不误列未登记
        cli_tr = Mock()
        cli_tr.roles.side_effect = lambda jid: [{"status": "5", "portMap": {"22": 22001}}] if jid == "j-old" else []
        alt = {"id": "j-alt", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}
        p1 = P.JobPage({"workManageVOList": [alt, *[{"id": f"h-{i}", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0} for i in range(49)]],
                        "total": 120, "pages": 3, "pageNum": 1}, page_num=1)
        p2 = P.JobPage({"workManageVOList": [{"id": f"h2-{i}", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0} for i in range(50)],
                        "total": 120, "pages": 3, "pageNum": 2}, page_num=2)
        cli_tr.jobs.side_effect = [p1, p2]
        with self.assertRaises(FO._TruncatedJobs):
            FO._lookup_job(cli_tr, [], slot, lambda: None, {}, boot_rec=boot_rec)
        # 3) R8-P2-2 & R9-P2-2：dismiss() 或后续 sync 覆写 op.json 后，经真实消费路径 O._health / _host_down_info 仍延续 240s 宽限
        t0 = self.now
        save_json(F.state_file("op.json"), {"kind": "move", "ids": ["s1"], "active": False, "ended": t0,
                                            "servers": {"s1": {"up": True}}})
        FO.dismiss()
        self.assertEqual(FO.op(), {})
        fst = {"s1": {"fails": 3, "since": t0 + 10, "down": True}}
        self.assertEqual(FO._host_down_info(slot, {}, fst, now=t0 + 210), (False, 0, None))
        # 模拟下一轮 sync 覆写 op.json：O.health（显式传 cur_op=FO.op()）同样命中归档宽限不误报掉线，240s 到期或 last_ok 提前退出
        save_json(F.state_file("op.json"), {"kind": "sync", "ids": [], "active": False, "ended": t0 + 5})
        cfg_h = {"s1": {"id": "s1", "label": "S1", "ssh": "root@192.0.2.10", "port": 22001}}
        e1 = {"id": "s1", "label": "S1", "error": "ssh 连不上"}
        O.health([e1], cfg_h, t0 + 30)
        e2 = {"id": "s1", "label": "S1", "error": "ssh 连不上"}
        notes = O.health([e2], cfg_h, t0 + 210)
        self.assertEqual(e2["health"]["state"], "renew")
        self.assertEqual(notes, [])
        self.assertIsNone(FO.host_op_grace("s1", now=t0 + 210, last_ok=t0 + 50, cur_op=FO.op()))
        self.assertIsNone(FO.host_op_grace("s1", now=t0 + 250, cur_op=FO.op()))

    def test_run_recover_long_ssh_wait_records_completion_done_at_for_grace(self) -> None:
        # PR #1158 Codex P2：自动拉起等待 SSH/善后超过 OP_GRACE_S（>240s）后，done_at 须记录善后完成时刻而非 submit 时刻
        with UT.freeze_clock(self.now) as clk:
            t0 = self.now
            srv = {"id": "s1", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": 16001, "pool": "pool-a"}
            cfg = {"platform": "https://example.org", "platform_user": "u", "servers": [srv], "private_pools": ["pool-a"], "lease_days": 7}
            self.clone["cloneTaskRoleVOList"][0]["cloneTaskHostPortDTOList"][0]["hostPort"] = srv["port"]
            self.clone["cloneTaskRoleVOList"][0]["imageName"] = "test/image"
            save_json(F.state_file("op.json"), {
                "kind": "recover", "ids": ["s1"], "active": True, "servers": {"s1": {}},
                "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "校验", "提交", "等 ssh")],
            })
            new_row = {"id": "j-new-long-1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
            cli = Mock()
            cli.submit.return_value = {"id": "j-new-long-1"}
            self.clone["cloneTaskRoleVOList"][0]["specificationId"] = "first"
            save_json(F.state_file("boot.json"), {"s1": {"job_id": "j-old", "job": srv["job"], "pool": srv["pool"], "clone": self.clone}})
            cli.pools.return_value = [{"poolId": self.clone["poolId"], "specificationId": "first",
                                      "quantityAvailable": 2, "isSchedule": 0, "queueNum": 0}]
            cli.jobs.side_effect = [
                P.JobPage({"workManageVOList": [], "total": 0}),
                P.JobPage({"workManageVOList": [new_row], "total": 1}),
            ]
            cli.roles.return_value = [{"status": "1", "portMap": {"22": 16001}}]

            def _slow_keepalive(*_a, **_kw) -> str:
                clk.advance(300)
                return "保活已开"

            with patch.object(FO, "keepalive", side_effect=_slow_keepalive), patch.object(FO, "_trigger_wake"):
                FO.run_recover(cfg, cli, ["s1"], pace=0, poll=0.0, wait_s=5, probe=lambda _sid: ("idle", ""), forget_fn=lambda _s: None)
            self.assertIsNone(FO.op().get("error"), FO.op())
            done_at = FO.op().get("done_at", {}).get("s1")
            self.assertAlmostEqual(done_at, t0 + 300, places=2)
            g = FO.host_op_grace("s1", now=t0 + 360, cur_op=FO.op())
            self.assertIsNotNone(g)
            assert g is not None
            self.assertEqual((g["phase"], g["allow_recover"], g["since"], g["until"]), ("handoff", False, t0 + 300, t0 + 300 + FO.OP_GRACE_S))
            self.assertIsNone(FO.host_op_grace("s1", now=t0 + 300 + FO.OP_GRACE_S, cur_op=FO.op()))


class FastRenewSwapHandoffTest(SmallTest):
    """Issue #1507：续租/换人/换节点停旧前预采基线、高频停机确认、0 休眠直发与释放同步乐观重试。"""

    def setUp(self) -> None:
        isolated(self, lan="on", primary=True, hosts_toml=NO_HOSTS)
        self.now = C.parse_time("2026-11-06 10:00:00")
        assert self.now is not None
        self.enterContext(UT.freeze_clock(self.now))
        self.enterContext(patch.object(FO, "notify"))
        self.port = P.PORTS[0] + 1
        self.clone = {
            "taskName": "ALICE", "poolId": "p1", "machineAmount": 1, "envMap": {},
            "cloneTaskRoleVOList": [{
                "specificationId": "sp1", "allocatedQuantity": 1, "imageName": "reg/img:v1",
                "cmd": "sleep infinity",
                "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": str(self.port)}],
            }],
        }

    def _make_handoff_cli(self, events: list[str], old_row: dict) -> object:
        clone_cfg, port = self.clone, self.port
        state = {"stopped": False, "submitted": ""}

        class FakeCli:
            def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1, page_size: int = 50):
                events.append(f"jobs:{task_name}:{pool_name}")
                rows = [{"id": "j-new-1", "taskName": state["submitted"], "poolName": "pool-a",
                         "runningCount": 1, "createTime": "2026-11-06 10:00:02"}, old_row] if state["submitted"] else [old_row]
                return P.JobPage({"workManageVOList": rows, "total": len(rows)}, page_num=page_num)

            def roles(self, jid):
                events.append(f"roles:{jid}")
                st = ("5" if state["stopped"] else "1") if jid == "j-old" else "1"
                return [{"status": st, "ipAddress": "192.0.2.10", "portMap": {"22": port}}]

            def clone(self, jid):
                events.append(f"clone:{jid}")
                return json.loads(json.dumps(clone_cfg))

            def stop(self, jid):
                events.append(f"stop:{jid}")
                state["stopped"] = True

            def submit(self, c):
                events.append("submit")
                state["submitted"] = str(c.get("taskName") or "")
                return {"id": "j-new-1"}

        return FakeCli()

    def _force_case(self):
        self.cfg = dict(platform="https://example.invalid", platform_user="sample", lease_days=7,
                        auto_renew=True, private_pools=["pool-a"], keepalive_cmd="bash /x/ka.sh",
                        servers=[dict(id="s1", holder="ALICE", job="ALICE", ssh="root@192.0.2.10",
                                      port=self.port, pool="pool-a")])
        self.end = self.now + 1700
        started = self.end - 7 * 86400
        F._save_state({"s1": dict(started=started, sample=dict(state="keepalive", started=started))})
        self.events = []
        row = dict(id="j-old", taskName="ALICE", poolName="pool-a", runningCount=1, createTime=C.fmt_time(started, year=True))
        self.client = self._make_handoff_cli(self.events, row)
        self.enterContext(patch.object(FO, "session", return_value=dict(logged_in=True, state="ok")))
        self.enterContext(patch.object(F, "ka_start", return_value=("ok", "已开")))
        self.enterContext(patch.object(FO, "_until", side_effect=_poll_fast))
        self.enterContext(patch.object(FO, "_auto_login", side_effect=AssertionError("不可触发登录")))

    def _force_tick(self, t, client):
        def start(kind, cfg, **kw):
            self.assertEqual((kind, kw["auto_mode"]), ("renew", "force"))
            save_json(F.state_file("op.json"), dict(kind=kind, ids=["s1"], active=True, servers={"s1": {}}))
            FO.run_renew(cfg, client, **kw, pace=0, poll=0, ssh_poll=0, t=t, probe=lambda _: ("keepalive", ""),
                         ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        run = Mock(side_effect=start)
        FO.auto_renew_tick(self.cfg, hosts=[], t=t, start_fn=run)
        return run.call_count, FO.auto_renew_state()["tried"].get("s1", {})

    def test_force_read_errors_cool_then_recover_in_same_period(self):
        self._force_case()
        t = self.now
        for client in (None, Mock(jobs=Mock(side_effect=OSError("合成查询异常"))), Mock(jobs=Mock(return_value=[]))):
            n, rec = self._force_tick(t, client)
            self.assertEqual(n, 1)
            self.assertNotIn("force", rec)
            self.assertTrue(rec["preflight"]["err"])
            t = rec["preflight"]["retry_at"]
            self.assertEqual(self._force_tick(t - 1, self.client)[0], 0)
            self.assertEqual(self.events, [])
        n, rec = self._force_tick(t, self.client)
        self.assertEqual(n, 1)
        self.assertTrue(rec["force"]["ok"], rec)
        self.assertNotIn("preflight", rec)
        self.assertEqual(self.events.count("stop:j-old"), 1)
        self.assertEqual(self.events.count("submit"), 1)

    def test_force_baseline_failure_then_unknown_submission_trips(self):
        self._force_case()
        with patch.object(FO, "_snapshot_before_submit", side_effect=P.TransientError("限流", retry_after=400)):
            n, rec = self._force_tick(self.now, self.client)
        self.assertEqual(n, 1)
        self.assertNotIn("force", rec)
        self.assertNotIn("stop:j-old", self.events)
        t = rec["preflight"]["retry_at"]
        self.assertGreaterEqual(t, self.now + 400)
        with patch.object(self.client, "submit", side_effect=OSError("回执未知")) as submit:
            n, rec = self._force_tick(t, self.client)
            self.assertEqual(n, 1)
            self.assertFalse(rec["force"]["ok"])
            self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"]["s1"]))
            self.assertEqual(self._force_tick(t + 600, self.client)[0], 0)
            submit.assert_called_once()
        self.assertEqual(self.events.count("stop:j-old"), 1)

    def test_force_stop_failure_already_consumed(self):
        self._force_case()
        with patch.object(self.client, "stop", side_effect=P.AuthError("登录失效")) as stop:
            _, rec = self._force_tick(self.now, self.client)
            stop.assert_called_once()
        self.assertFalse(rec["force"]["ok"])
        self.assertEqual(self._force_tick(self.now + 900, self.client)[0], 0)
        self.assertNotIn("submit", self.events)

    def test_force_already_stopped_attempt_starts_at_submit(self):
        self._force_case()
        old = dict(id="j-old", taskName="ALICE", poolName="pool-a", runningCount=0)
        with patch.object(FO, "find_old", return_value=(old, None, True)):
            with patch.object(FO, "_snapshot_before_submit", side_effect=P.TransientError("临时故障")):
                _, rec = self._force_tick(self.now, self.client)
            self.assertNotIn("force", rec)
            t = rec["preflight"]["retry_at"]
            with patch.object(self.client, "submit", side_effect=P.Refused("拒绝")) as submit:
                _, rec = self._force_tick(t, self.client)
                submit.assert_called_once()
            self.assertFalse(rec["force"]["ok"])
            self.assertEqual(self._force_tick(t + 900, self.client)[0], 0)
        self.assertNotIn("stop:j-old", self.events)

    def test_run_renew_zero_list_zero_human_and_fast_stop_poll(self) -> None:
        cfg = {
            "platform": "https://example.org", "platform_user": "u", "lease_days": 7,
            "private_pools": ["pool-a"], "keepalive_cmd": "bash /x/ka.sh",
            "servers": [{"id": "s1", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": self.port, "pool": "pool-a"}],
        }
        old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-01 08:00:00"}
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "active": True, "servers": {"s1": {}},
                                            "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")]})
        events: list[str] = []
        until_polls: list[tuple[str, float]] = []
        cli = self._make_handoff_cli(events, old_row)
        with patch.object(FO._Run, "human", side_effect=lambda: events.append("human")), \
             patch.object(FO, "_until", side_effect=lambda fn, w, ws, p: (until_polls.append((w, p)), _poll_fast(fn, w, ws, p))[1]), \
             patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_renew(cfg, cli, ["s1"], pace=3, poll=20, ssh_poll=0,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        self.assertIsNone(FO.op().get("error"), FO.op())
        i_stop, i_sub = events.index("stop:j-old"), events.index("submit")
        self.assertEqual(events[i_stop + 1:i_sub], ["roles:j-old"])
        self.assertIn("jobs:ALICE:pool-a", events[:i_stop])
        self.assertIn(("停下", 0.2), until_polls)
        self.assertIn(("运行", 20), until_polls)

    def test_run_swap_and_move_zero_list_zero_human_and_pre_stop_baseline(self) -> None:
        for kind, person, spec, want_job in (("swap", "BOB", None, "BOB"), ("move", None, "sp2", "ALICE")):
            with self.subTest(kind=kind):
                srv = {"id": f"20-{self.port}", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": self.port, "pool": "pool-a"}
                cfg = {"platform": "https://example.org", "platform_user": "u", "lease_days": 7, "private_pools": ["pool-a"],
                       "keepalive_cmd": "bash /x/ka.sh", "servers": [srv]}
                old_row = {"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-01 08:00:00"}
                save_json(F.state_file("op.json"), {"kind": kind, "ids": [srv["id"]], "active": True, "servers": {srv["id"]: {}},
                                                    "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")]})
                events: list[str] = []
                until_polls: list[tuple[str, float]] = []
                cli = self._make_handoff_cli(events, old_row)
                hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
                with patch.object(FO._Run, "human", side_effect=lambda: events.append("human")), \
                     patch.object(FO, "_until", side_effect=lambda fn, w, ws, p: (until_polls.append((w, p)), _poll_fast(fn, w, ws, p))[1]), \
                     patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "sp2，可用"}]), \
                     patch.object(F, "ka_start", return_value=("ok", "started")), \
                     patch.object(FO, "person_of", return_value=("ADMIN", None)):
                    FO.run_swap(cfg, cli, ids=[srv["id"]], kind=kind, person=person, spec=spec,
                                pace=3, poll=20, ssh_poll=0, probe=lambda _: ("keepalive", ""),
                                ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                                tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
                self.assertIsNone(FO.op().get("error"), FO.op())
                i_stop, i_sub = events.index("stop:j-old"), events.index("submit")
                self.assertEqual(events[i_stop + 1:i_sub], ["roles:j-old"])
                self.assertIn(f"jobs:{want_job}:pool-a", events[:i_stop])
                self.assertIn(("停下", FO.FAST_STOP_POLL_S), until_polls)

    def _handoff(self, kind, mine=False, error=None, lose_lease=False):
        sid = f"20-{self.port}"
        job = self.clone["taskName"]
        srv = dict(id=sid, holder=job, job=job, ssh="root@192.0.2.10", port=self.port, pool="pool-a")
        cfg = dict(platform="https://example.invalid", platform_user="sample", lease_days=7,
                   private_pools=["pool-a"], keepalive_cmd="bash /x/ka.sh", servers=[] if mine else [srv])
        hosts = {k: Mock() for k in ("holder", "add", "remove", "add_mine", "return_mine")}
        old = dict(id="j-old", taskName=job, poolName="pool-a", runningCount=1, createTime="2026-11-01 08:00:00")
        cli = self._make_handoff_cli([], old)
        save_json(F.state_file("boot.json"), {})
        save_json(F.state_file("platform.json"), {"running": [{"id": old["id"]}]})
        edits, sent = [], []
        edit, submit, roles = F.edit_state, cli.submit, cli.roles

        def off_count():
            return sum(row["kind"] == "fleet_off" for row in REC.records(limit=50))

        initial = off_count()

        def record(file, *args, **kwargs):
            result = edit(file, *args, **kwargs)
            if file == "op.json" and not sent:
                edits.append(load_json(F.state_file(file), {})["servers"][sid])
            return result

        def send(c):
            sent.append((FO.platform_state()["running"], hosts["return_mine"].call_count, off_count() - initial,
                         FO.auto_recover_state()["tried"].get(sid)))
            if error:
                raise error
            return submit(c)

        def check_roles(jid):
            rows = roles(jid)
            if jid == "j-new-1":
                steps_now = load_json(F.state_file("op.json"), {})["steps"]
                self.assertEqual([step["state"] for step in steps_now[2:4]], ["ok", "run"])
                self.assertEqual(off_count() - initial, int(kind == "swap"))
            if lose_lease and rows[0]["status"] == "5":
                primary.return_value = False
            return rows

        cli.submit, cli.roles = send, check_roles
        active = [dict(srv, platform_job=job, platform_pool=srv["pool"])] if mine else []
        opts = dict(pace=0, poll=0, wait_s=0, ssh_poll=0, probe=lambda _: ("keepalive", ""),
                    probe_mine=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        with patch.object(FB, "active_hosts", return_value=active), patch.object(LS, "primary", return_value=True) as primary, \
             patch.object(FB, "check", return_value=[]), patch.object(FO, "person_of", return_value=("sample", None)), \
             patch.object(F, "ka_start", return_value=("ok", "started")), patch.object(F, "edit_state", side_effect=record):
            steps = FO.steps_of(kind, cfg, [sid], "next")
            save_json(F.state_file("op.json"), dict(kind=kind, ids=[sid], active=True, servers={sid: {}},
                                                    steps=[dict(name=n, state="wait") for n in steps]))
            if kind == "renew":
                FO.run_renew(cfg, cli, [sid], **opts)
            else:
                FO.run_swap(cfg, cli, [sid], kind=kind, person="next", hosts=hosts, tcp=lambda *_: False, **opts)
        return sid, hosts, edits, sent, off_count() - initial

    def _check_handoff(self, kind, mine=False, error=None, lose_lease=False):
        sid, hosts, edits, sent, count = self._handoff(kind, mine, error, lose_lease)
        op = FO.op()
        failed = bool(error or lose_lease)
        self.assertEqual(bool(op.get("error")), failed, op.get("error"))
        self.assertEqual([s["state"] for s in op["steps"]], ["ok"] * 3 + (["err", "wait"] if failed else ["ok", "ok"]))
        self.assertIn("创建的已停", op["steps"][2]["note"])
        if not failed:
            self.assertIn("创建", op["steps"][3]["note"])
        server = op["servers"][sid]
        self.assertTrue(server["stopped"])
        self.assertEqual(bool(server.get("submit_sent")), not (lose_lease or isinstance(error, P.Refused)))
        self.assertEqual(len(sent), int(not lose_lease))
        if sent:
            self.assertEqual([s for s in edits if s.get("stop_sent")],
                             [dict(stop_sent=True), dict(stop_sent=True, stopped=True, submit_sent=True)])
            self.assertEqual(sent[0][:3], ([{"id": "j-old"}], 0, 0))
        if kind == "renew":
            if sent:
                guard = sent[0][3]
                self.assertEqual((guard["source"], guard["phase"]), ("renew", "submitting"))
            self.assertEqual(sid in FO.auto_recover_state()["tried"], isinstance(error, P.TransientError))
        else:
            self.assertEqual(count, 1)
            self.assertEqual(FO.platform_state()["running"], [])
            self.assertEqual(hosts["return_mine"].call_count, int(mine))
            if failed:
                self.assertEqual(hosts["remove"].call_count, int(not mine))

    def test_swap_atomic_handoff_and_cleanup(self):
        for mine in (False, True):
            for error in (None, P.Refused("资源不足"), P.TransientError("响应丢失")):
                with self.subTest(mine=mine, error=error):
                    self._check_handoff("swap", mine, error)

    def test_renew_atomic_handoff_and_guard(self):
        for error in (None, P.Refused("资源不足"), P.TransientError("响应丢失")):
            with self.subTest(error=error):
                self._check_handoff("renew", error=error)

    def test_lost_lease_before_submit_records_stop(self):
        for kind in ("swap", "renew"):
            with self.subTest(kind=kind):
                self._check_handoff(kind, lose_lease=True)

    def test_fast_submit_capacity_retry_and_hard_trip_invariants(self) -> None:
        new_row = {"id": "j-retry-ok", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "createTime": "2026-11-06 10:00:02"}
        base_inv = P.JobInventory(rows=[{"id": "j-old", "taskName": "ALICE", "poolName": "pool-a", "createTime": "2026-11-05 09:00:00"}],
                                  history_complete=True, pages_read=1)
        # 1) 首次明确容量拒绝 -> 短窗乐观重试成功：on_before_submit 1 次，on_refused 0 次
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "servers": {"s1": {}}, "steps": [{"name": "提交", "state": "run", "note": None}]})
        cli1, before_cb, refused_cb = Mock(), Mock(), Mock()
        cli1.submit.side_effect = [P.Refused("资源规格容量已超出可用数量"), {"id": "j-retry-ok"}]
        cli1.roles.return_value = [{"status": "1", "portMap": {"22": self.port}}]
        cli1.jobs.return_value = P.JobPage({"workManageVOList": [new_row], "total": 1})
        got = FO.submit_job(FO._Run(0), cli1, "s1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0,
                            old_jid="j-old", port=self.port, before_inv=base_inv, retry_capacity_s=0.8,
                            retry_interval_s=0.0, on_before_submit=before_cb, on_refused=refused_cb)
        self.assertEqual((got["id"], cli1.submit.call_count, before_cb.call_count, refused_cb.call_count), ("j-retry-ok", 2, 1, 0))
        self.assertTrue(FO.op()["servers"]["s1"]["up"])
        # 2) 持续容量拒绝超出短窗重试上限 -> 撤回 submit_sent 与 1 次 on_refused 后上抛 P.Refused
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "servers": {"s1": {}}, "steps": [{"name": "提交", "state": "run", "note": None}]})
        cli_ex, r_ex = Mock(), Mock()
        cli_ex.submit.side_effect = P.Refused("资源不足")
        with self.assertRaises(P.Refused):
            FO.submit_job(FO._Run(0), cli_ex, "s1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0,
                          old_jid="j-old", port=self.port, before_inv=base_inv, retry_capacity_s=0.8,
                          retry_interval_s=0.0, on_refused=r_ex)
        # 关闭实际休眠时仍按默认间隔限次，0.8 秒内最多追加 6 次。
        self.assertEqual(FO.FAST_CAPACITY_RETRY_INTERVAL_S, 0.15)
        self.assertEqual((cli_ex.submit.call_count, FO.op()["servers"]["s1"]["submit_sent"], r_ex.call_count), (7, False, 1))
        # 3) 非容量 Refused 与 TransientError 绝不重试；TransientError 必须保留 submit_sent=True 硬熔断
        for err, want_sent, want_ref in (
            ([P.Refused("配额已满")], False, 1),
            ([P.Refused("insufficient permissions")], False, 1),
            ([P.TransientError("read timed out")], True, 0),
            ([P.Refused("资源不足"), P.TransientError("connection reset")], True, 0),
        ):
            save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "servers": {"s1": {}}, "steps": [{"name": "提交", "state": "run", "note": None}]})
            cli_e, r_cb = Mock(), Mock()
            cli_e.submit.side_effect = err
            with self.assertRaises(type(err[-1])):
                FO.submit_job(FO._Run(0), cli_e, "s1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0,
                              old_jid="j-old", port=self.port, before_inv=base_inv, retry_capacity_s=0.8,
                              retry_interval_s=0.0, on_refused=r_cb)
            self.assertEqual((cli_e.submit.call_count, FO.op()["servers"]["s1"]["submit_sent"], r_cb.call_count),
                             (len(err), want_sent, want_ref))
        # 4) 重试前失去主租约：立即中止且撤回 submit_sent 与 on_refused（绝不残留假硬熔断）
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "servers": {"s1": {}}, "steps": [{"name": "提交", "state": "run", "note": None}]})
        cli_ls, r_ls = Mock(), Mock()
        cli_ls.submit.side_effect = [P.Refused("资源不足"), {"id": "never"}]
        with patch.object(LS, "primary", side_effect=[True, True, False]):
            with self.assertRaisesRegex(P.PlatformError, "提交新作业中止"):
                FO.submit_job(FO._Run(0), cli_ls, "s1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0,
                              old_jid="j-old", port=self.port, before_inv=base_inv, retry_capacity_s=0.8,
                              retry_interval_s=0.0, on_refused=r_ls)
        self.assertEqual((cli_ls.submit.call_count, FO.op()["servers"]["s1"]["submit_sent"], r_ls.call_count), (1, False, 1))

    def test_pre_sampled_before_inv_preserves_max_before_ts_and_history_complete(self) -> None:
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["s1"], "servers": {"s1": {}}, "steps": [{"name": "提交", "state": "run", "note": None}]})
        hist = {"id": "j-hist", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 0,
                "createTime": C.fmt_time(self.now - 100, year=True, sec=True)}
        # 1) max_before_ts 下界（now - 100 - 60 = now - 160）：更早的 now - 180 候选即使在 submit_t - 300 内也必须拒绝
        stale_cand = {"id": "j-stale", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1,
                      "createTime": C.fmt_time(self.now - 180, year=True, sec=True)}
        pre_full = P.JobInventory(rows=[hist], history_complete=True, pages_read=1, task_name="ALICE", pool_name="pool-a")
        cli1 = Mock()
        cli1.submit.return_value = None
        cli1.jobs.return_value = P.JobPage({"workManageVOList": [stale_cand, hist], "total": 2})
        cli1.roles.return_value = [{"status": "1", "portMap": {"22": self.port}}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli1, "s1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0,
                          old_jid="j-old", port=self.port, before_inv=pre_full)
        self.assertEqual(cli1.jobs.call_count, 1)  # 仅提交后轮询 1 次，提交前零翻页
        # 2) history_complete=False 截断语义完整保留：缺 createTime 的运行诱饵在 strict 模式下被拒绝
        notime = {"id": "j-notime", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1}
        pre_trunc = P.JobInventory(rows=[hist], history_complete=False, pages_read=2, task_name="ALICE", pool_name="pool-a")
        cli2 = Mock()
        cli2.submit.return_value = None
        cli2.jobs.return_value = P.JobPage({"workManageVOList": [notime, hist], "total": 2})
        cli2.roles.return_value = [{"status": "1", "portMap": {"22": self.port}}]
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli2, "s1", self.clone, "ALICE", "pool-a", wait_s=0, poll=0,
                          old_jid="j-old", port=self.port, before_inv=pre_trunc)
        # 3) 预采基线已命中 pool_fallback_used=True 时，提交后轮询直接复用 skip_pool_filter（不再按 pool-a 过滤）
        pre_fb = P.JobInventory(rows=[hist], history_complete=True, pages_read=1,
                                task_name="ALICE", pool_name="pool-a", pool_fallback_used=True)
        fresh = {"id": "j-fresh", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1,
                 "createTime": C.fmt_time(self.now + 2, year=True, sec=True)}
        cli3 = Mock()
        cli3.submit.return_value = None
        cli3.jobs.return_value = P.JobPage({"workManageVOList": [fresh, hist], "total": 2})
        cli3.roles.return_value = [{"status": "1", "portMap": {"22": self.port}}]
        got = FO.submit_job(FO._Run(0), cli3, "s1", self.clone, "ALICE", "pool-a", wait_s=5, poll=0,
                            old_jid="j-old", port=self.port, before_inv=pre_fb)
        self.assertEqual(got["id"], "j-fresh")
        self.assertEqual(cli3.jobs.call_count, 1)
        self.assertFalse(cli3.jobs.call_args.kwargs.get("pool_name"))
