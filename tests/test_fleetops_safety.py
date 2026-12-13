"""平台列表、续租善后与纳管写后失败的离线回归。"""
from __future__ import annotations

import sqlite3
from unittest.mock import Mock, patch

from labmon import config as C, fleet as F, fleetops as FO, overview as O, platform as P, renew as R
from labmon.state import save_json, write_atomic
from tests.fixtures import fake_status, host_entry, isolated
from tests.sizes import SmallTest


HOSTS = """# 回滚时连注释也要保留
[[hosts]]
id = "a"
ssh = "root@198.51.100.29"
port = 15155
platform_job = "AA"
platform_pool = "P"
worker = "auto"

[fleet]
platform = "https://scm.invalid"
platform_user = "u"
private_pools = ["P"]
private_max = 4

[[fleet.servers]]
id = "b"
holder = "BB"
ssh = "root@198.51.100.27"
port = 15002
pool = "P"
borrow_since = "2026-11-06 10:00"
borrow_until = "2026-11-12 18:00"
"""


class FleetSafetyTest(SmallTest):
    def setUp(self) -> None:
        self.path = isolated(self, lan="on", primary=True) / "hosts.toml"
        write_atomic(self.path, HOSTS)
        self.cfg = F.conf()
        assert self.cfg
        self.cli = P.Client(self.cfg["platform"])
        self.call = self.enterContext(patch.object(self.cli, "call"))
        self.submit = self.enterContext(patch.object(self.cli, "submit"))
        self.worker = Mock(return_value=(0, ""))
        self.ovr = Mock(return_value=0)
        self.ssh = Mock(return_value=(0, "", ""))
        self.enterContext(patch.object(FO, "notify"))

    def _run(self, sid: str, kind: str = "renew") -> dict:
        save_json(F.state_file("op.json"), {"kind": kind, "ids": [sid], "steps": []})
        kw = dict(start_worker=self.worker, ovr=self.ovr, ssh_fn=self.ssh, forget_fn=Mock())
        if kind == "ka":
            FO.run_ka(self.cfg, None, [sid], **kw)
        else:
            FO.run_renew(self.cfg, self.cli, [sid], pace=0, poll=0, wait_s=0, probe_mine=lambda _: ("idle", ""), **kw)
        return FO.op()

    def _stopped(self, sid: str, page: dict | None = None) -> None:
        name, port = ("AA", 15155) if sid == "a" else ("BB", 15002)
        old = {"taskName": name, "poolName": "P", "id": "old", "runningCount": 0}
        new = dict(old, id="new", runningCount=1, createTime="2026-11-07 10:00:00")
        role = {"cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": port}]}
        first = {"workManageVOList": [old]}
        self.call.side_effect = [first, {"taskName": name, "cloneTaskRoleVOList": [role]},
                                 page or first, first, {"workManageVOList": [new, old]}]

    def test_truncated_quota_stops_before_submit(self) -> None:
        rows = [{"id": str(i), "poolName": "P", "runningCount": int(i == 0), "gpuTotal": 1} for i in range(50)]
        page = {"workManageVOList": rows, "total": 51}
        self._stopped("a", page)
        op = self._run("a")
        self.submit.assert_not_called()
        self.assertIn("截断", op["error"])
        self.assertNotIn("a", R.state()["renewing"])
        self.call.side_effect = None
        self.call.return_value = page
        jobs = self.cli.jobs()
        self.assertEqual(jobs, rows)
        self.assertTrue(jobs.truncated)
        with self.assertRaisesRegex(P.PlatformError, "截断"):
            FO._enforce_pool_quota(self.cli, self.cfg, "P", 1, jobs=jobs)
        with self.assertRaisesRegex(P.PlatformError, "截断"):
            FO._quota(jobs, self.cfg, "P", return_map=True)
        self.call.return_value = dict(page, total=50)
        self.assertEqual(FO._enforce_pool_quota(self.cli, self.cfg, "P", 1, jobs=self.cli.jobs())[0], 1)
        full = rows + [dict(rows[0], id="last", gpuTotal=3)]
        self.call.return_value = dict(page, workManageVOList=full)
        with self.assertRaisesRegex(P.PlatformError, "会超"):
            FO._enforce_pool_quota(self.cli, self.cfg, "P", 1, jobs=self.cli.jobs())

    def test_ambiguous_page_and_unlimited_pool(self) -> None:
        rows = [{"id": i} for i in range(50)]
        for meta in ({}, {"total": "坏数据"}, {"total": "50", "pages": 2}):
            self.call.return_value = {"workManageVOList": rows, **meta}
            jobs = self.cli.jobs()
            self.assertTrue(jobs.truncated)
            self.assertIsNone(FO._enforce_pool_quota(self.cli, self.cfg, "Q", 1, jobs=jobs)[1])

    def test_truncated_name_cannot_prove_stopped_or_new(self) -> None:
        s = self.cfg["servers"][0]
        self.call.return_value = {"workManageVOList": [], "pages": 2}
        with self.assertRaisesRegex(P.PlatformError, "截断"):
            FO.find_old(self.cli, s, lambda: None)
        with self.assertRaisesRegex(P.PlatformError, "截断"):
            FO.submit_job(FO._Run(0), self.cli, "b", {}, "BB", "P", 0, 0)
        self.submit.assert_not_called()
        with patch.object(self.cli, "stop"):
            with self.assertRaisesRegex(P.PlatformError, "截断"):
                FO.stop_job(FO._Run(0), self.cli, "b", {"id": "old"}, "BB", 0, 0)
        self.assertFalse(FO.op()["servers"]["b"].get("stopped"))

    def test_sync_matches_visible_job_on_truncated_page(self) -> None:
        s = self.cfg["servers"][0]
        row = {"taskName": "BB", "poolName": "P", "id": "old", "runningCount": 1}
        self.call.return_value = {"workManageVOList": [row], "total": 51}
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15002}}]) as roles:
            job, _, why, stopped = FO._find_job(self.cli, self.cli.jobs(), s, lambda: None)
            self.assertEqual((job, why, stopped), (row, None, False))
            roles.assert_called_once_with("old")
            self.call.assert_called_once()

    def test_nested_pagination_preserves_quota_evidence(self) -> None:
        rows = [{"id": i} for i in range(50)]
        for data, expected in (
            ({"workManageVOList": rows, "page": {"total": "50"}}, False),
            ({"page": {"list": rows, "total": 50, "pages": 1}}, False),
            ({"page": {"list": rows, "pages": 1}}, True),
            ({"workManageVOList": rows[:1], "page": {"total": 51}}, True),
            ({"workManageVOList": rows, "total": 50, "page": {"pages": 2}}, True),
            ({"workManageVOList": rows, "total": 51, "page": {"total": 50}}, True),
        ):
            with self.subTest(data=data):
                self.call.return_value = data
                jobs = self.cli.jobs()
                self.assertEqual(len(jobs), len(data.get("workManageVOList", rows)))
                self.assertEqual(jobs.truncated, expected)
                if expected:
                    with self.assertRaisesRegex(P.PlatformError, "截断"):
                        FO._quota(jobs, self.cfg, "P")

    def test_sync_reads_one_more_named_page_when_no_port_hit(self) -> None:
        s = self.cfg["servers"][0]
        hist = [{"taskName": "BB", "poolName": "P", "id": f"past-{i}"} for i in range(50)]
        row = dict(hist[0], id="live", runningCount=1)
        self.call.side_effect = [{"workManageVOList": hist, "total": 101},
                                 {"workManageVOList": [row], "total": 101}]
        human = Mock()
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15002}}]) as roles:
            job, _, why, stopped = FO._find_job(self.cli, [], s, human)
        self.assertEqual((job, why, stopped), (row, None, False))
        self.assertEqual([(c.args[2]["taskName"], c.args[2]["pageReq"]["pageNum"])
                          for c in self.call.call_args_list], [("BB", 1), ("BB", 2)])
        self.assertEqual(human.call_count, 3)
        roles.assert_called_once_with("live")

    def test_sync_accepts_named_page_hit_without_reading_history(self) -> None:
        s = self.cfg["servers"][0]
        row = {"id": "live", "taskName": "BB", "poolName": "P", "runningCount": 1}
        history = [dict(row, id=f"past-{i}", runningCount=0) for i in range(49)]
        self.call.return_value = {"workManageVOList": [*history, row], "total": 251}
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15002}}]) as roles:
            job, _, why, stopped = FO._find_job(self.cli, [], s, lambda: None)
        self.assertEqual((job, why, stopped), (row, None, False))
        self.call.assert_called_once()
        roles.assert_called_once_with("live")

    def test_sync_bounds_named_pages_and_does_not_infer_stopped(self) -> None:
        s = self.cfg["servers"][0]
        hist = [{"taskName": "BB", "poolName": "P", "id": f"past-{i}"} for i in range(50)]
        self.call.side_effect = [{"workManageVOList": hist, "total": 51},
                                 {"workManageVOList": [dict(hist[0], id="old")], "total": 51}]
        with patch.object(self.cli, "roles") as roles:
            job, _, why, stopped = FO._find_job(self.cli, [], s, lambda: None)
        self.assertIsNone(job)
        self.assertIn("截断", why)
        self.assertFalse(stopped)
        self.assertEqual(self.call.call_count, 2)
        roles.assert_not_called()

    def test_sync_does_not_choose_between_two_visible_port_matches(self) -> None:
        s = self.cfg["servers"][0]
        row = {"id": "one", "taskName": "BB", "poolName": "P", "runningCount": 1}
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15002}}]):
            found, _, why, stopped = FO._find_job(self.cli, [row, dict(row, id="two")], s, lambda: None)
        self.assertIsNone(found)
        self.assertIn("多个作业", why)
        self.assertFalse(stopped)

    def _sync(self) -> dict:
        save_json(F.state_file("op.json"), {"kind": "sync", "steps": []})
        with patch.object(FO.FB, "read_pools", return_value={"pools": [], "volumes": [], "images": {}}):
            FO.run_sync(self.cfg, self.cli, pace=0)
        self.assertIsNone(FO.op().get("error"))
        return FO.platform_state()

    def test_sync_does_not_offer_truncated_slot_as_unlisted(self) -> None:
        self.cfg.update(public_max=4, private_pools=[])
        row = {"id": "job-b", "taskName": "BB", "poolName": "P", "runningCount": 1}
        other = dict(row, id="extra", taskName="alice-extra", poolName="pool-pub")
        different_pool = dict(row, id="job-c", poolName="pool-pub")
        first = {"workManageVOList": [row, other, different_pool], "total": 101}
        named = {"workManageVOList": [row], "total": 101}
        pages = {"": first, "BB": named, "AA": {"workManageVOList": []}}
        self.call.side_effect = lambda method, path, body=None: (
            pages[body["taskName"]] if body["pageReq"]["pageNum"] == 1 else {"workManageVOList": [], "total": 101})
        with patch.object(self.cli, "roles", return_value=[]) as roles, \
                patch.object(FO.FB, "own_candidate_people", return_value=["BB"]):
            plat = self._sync()
        self.assertEqual([x["id"] for x in plat["running"]], ["extra", "job-c"])
        self.assertTrue(any("（b）" in x and "截断" in x for x in plat["issues"]))
        self.assertEqual(sum("看板没登记" in x for x in plat["issues"]), 2)
        self.assertTrue(plat["partial"])
        self.assertFalse(any("统计可能不全" in x for x in plat["issues"]))
        self.assertNotIn("b", plat["stopped"])
        self.assertNotIn("b", FO.boot())
        self.assertEqual(sum(c.args == ("job-b",) for c in roles.call_args_list), 1)

    def test_sync_keeps_partial_regardless_of_job_order(self) -> None:
        live = {"id": "job-b", "taskName": "BB", "poolName": "P", "runningCount": 1, "gpuTotal": 2}
        other = dict(live, id="job-a", taskName="AA", gpuTotal=1)
        stopped = {"id": "past", "status": "stopped"}
        self.cfg.update(public_max=1, private_pools=[])
        for rows, total, pending in (
            ([live, stopped], 51, False),
            ([stopped, live, dict(stopped, id="past-2"), other], 51, False),
            ([], 51, False),
            ([live, stopped], 2, True),
            ([live, stopped], 2, False),
        ):
            with self.subTest(rows=rows, total=total, pending=pending):
                first = {"workManageVOList": rows, "total": total}
                named_a = ({"workManageVOList": [], "total": 51} if pending else
                           {"workManageVOList": [other]})
                pages = {"": first, "AA": named_a, "BB": {"workManageVOList": [live]}}
                self.call.side_effect = lambda method, path, body: pages[body["taskName"]]
                with patch.object(self.cli, "roles", side_effect=lambda jid: [
                        {"portMap": {"22": 15155 if jid == "job-a" else 15002}}]), \
                        patch.object(FO, "_sync_clones"):
                    plat = self._sync()
                risk = total > len(rows) or pending
                self.assertIs(plat["partial"], risk)
                self.assertFalse(any("统计可能不全" in x for x in plat["issues"]))
                quota = [x for x in plat["issues"] if "超过全组上限" in x]
                self.assertEqual(quota, [f"{'已查到' if risk else ''}公用池运行中 {2 if pending else 3} 卡，超过全组上限 1 卡"])
                self.assertEqual(any("截断" in x for x in plat["issues"]), pending)

    def test_reconcile_keeps_partial_risk_without_full_page(self) -> None:
        self.cfg.update(public_max=1, private_pools=[])
        for details in ({"partial": True}, {"pending": {("alice", "pool-pub"): {"15001"}}}, {}):
            with self.subTest(details=details):
                rec = FO.reconcile(self.cfg, [], [], {}, {}, {}, **details)
                self.assertIs(rec["partial"], bool(details))
                self.assertEqual(rec["issues"], [])
                row = {"id": "job-a", "taskName": "alice", "poolName": "pool-pub", "gpuTotal": 2}
                rec = FO.reconcile(self.cfg, [], [row], {}, {}, {"alice": "srv-a"}, **details)
                prefix = "已查到" if details else ""
                self.assertEqual(rec["issues"], [f"{prefix}公用池运行中 2 卡，超过全组上限 1 卡"])

    def test_sync_reports_port_mismatch_and_one_row_per_job(self) -> None:
        self.cfg.update(public_max=2, private_pools=[])
        row = {"id": "job-b", "taskName": "BB", "poolName": "P", "runningCount": 1, "unusedTime": "6s"}
        other = dict(row, id="extra", taskName="alice-extra")
        rows = [row, dict(row, unusedTime="5s"), other]
        self.call.side_effect = lambda method, path, body=None: {
            "workManageVOList": [] if body["taskName"] == "AA" else rows,
        }
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15003}}]) as roles:
            plat = self._sync()
        self.assertEqual([(x["id"], x["left"]) for x in plat["running"]], [("job-b", "5s"), ("extra", "6s")])
        self.assertTrue(any("端口映射" in x for x in plat["issues"]))
        self.assertEqual(sum("看板没登记" in x for x in plat["issues"]), 2)
        self.assertFalse(any("超" in x or "截断" in x for x in plat["issues"]))
        roles.assert_called_once_with("job-b")

    def test_reconcile_and_quota_count_latest_row_once(self) -> None:
        self.cfg.update(public_max=4, private_pools=[])
        row = {"id": "job-b", "taskName": "BB", "poolName": "P", "runningCount": 1, "gpuTotal": 1}
        running = [row, dict(row, gpuTotal=2, unusedTime="5s"),
                   dict(row, id=None), dict(row, id="")]
        rec = FO.reconcile(self.cfg, FO.FB.slots(self.cfg), running, {"b": (row, {})}, {}, {})
        self.assertEqual((rec["pools"], rec["public"]), ({"P": 4}, 4))
        self.assertEqual([(x["id"], x["left"]) for x in rec["rows"]], [("job-b", "5s"), (None, None), ("", None)])
        self.assertFalse(any("超" in x for x in rec["issues"]))
        self.assertEqual(FO._quota(running, self.cfg, "P")[0], 4)

    def test_truncated_after_submission_cannot_identify_new_job(self) -> None:
        row = {"id": "new", "taskName": "AA", "poolName": "P", "runningCount": 1}
        self.call.side_effect = [{"workManageVOList": []}, {"workManageVOList": [row], "total": "2"}]
        with self.assertRaisesRegex(P.PlatformError, "截断"):
            FO.submit_job(FO._Run(0), self.cli, "a", {}, "AA", "P", 0, 0)
        self.submit.assert_called_once()
        self.assertNotIn("up", FO.op()["servers"]["a"])

    def test_second_renew_held_needs_real_worker_before_clear(self) -> None:
        loss = {"fatal": ["train"], "dirs": ["/tmp/data"]}
        R._update(lambda st: st["res"].update(a={"state": "held", "mode": "drain", "loss": loss}))
        self._stopped("a")
        self.worker.return_value = (3, "失败")
        self.assertIn("worker 拉起失败", self._run("a")["error"])
        marker = FO.boot()["a"]["pending_ka"]
        self.assertEqual(marker["job_id"], "new")
        summary = FO.view(self.cfg)["boot"]["a"]
        self.assertTrue(summary["needs_ka"])
        self.assertNotIn("pending_ka", summary)
        with self.assertRaisesRegex(P.PlatformError, "远端恢复"):
            FO._check_start("recover", self.cfg, ["a"], {})
        self.assertIn("worker 拉起失败", self._run("a", "ka")["error"])
        self.assertEqual(FO.boot()["a"]["pending_ka"], marker)
        self.assertIn("a", R.state()["renewing"])
        FO.dismiss()
        self.assertFalse(FO.op())
        FO._check_start("ka", self.cfg, ["a"], {})
        self.worker.return_value = (0, "")
        self.assertFalse(self._run("a", "ka").get("error"))
        self.assertEqual(self.worker.call_count, 3)
        self.assertNotIn("pending_ka", FO.boot()["a"])
        self.assertNotIn("a", R.state()["renewing"])
        self.assertFalse(FO.view(self.cfg)["boot"]["a"]["needs_ka"])
        self.assertEqual(R.state()["res"]["a"]["state"], "held")
        self.assertFalse(R.state()["wakes"])
        self.assertTrue(all(c.args[:2] == ("add", "drain") for c in self.ovr.call_args_list))

    def _promote(self) -> None:
        # 历史配置里常驻主机与平台登记异名，按地址、端口关联。
        write_atomic(self.path, HOSTS.split("borrow_since")[0] + """
[[hosts]]
id = "resident"
ssh = "root@198.51.100.27"
port = 15002
worker = "auto"
""")
        self.cfg = F.conf()

    def _failed_managed(self, sid: str, hid: str) -> dict:
        self._stopped(sid)
        self.worker.return_value = (1, "失败")
        self.assertIn("worker 拉起失败", self._run(sid)["error"])
        FO.dismiss()
        self.assertFalse(FO.op())
        self.assertTrue(FO.view(self.cfg)["boot"][sid]["needs_ka"])
        self.worker.return_value = (0, "")
        h = next(x for x in C.active_hosts() if x["id"] == hid)
        self.assertTrue(C.is_scm_managed_host(h))
        self.assertTrue(C.is_scm_managed_host(host_entry(h)))
        return h

    def test_promoted_continue_after_dismiss(self) -> None:
        self._promote()
        self._failed_managed("b", "resident")
        FO._check_start("ka", self.cfg, ["b"], {})
        self.assertFalse(self._run("b", "ka").get("error"))
        self.worker.assert_called_with("resident")
        self.assertNotIn("pending_ka", FO.boot()["b"])
        self.assertNotIn("resident", R.state()["renewing"])
        self.assertIn("resident", R.state()["done"])

    def test_collect_relaunch_preserves_held_before_worker(self) -> None:
        self._promote()
        for sid, hid in (("a", "a"), ("b", "resident")):
            with self.subTest(sid=sid):
                loss = {"fatal": ["train"], "dirs": ["/tmp/data"]}
                R._update(lambda st: st["res"].update({hid: {"state": "held", "mode": "drain", "loss": loss}}))
                h = self._failed_managed(sid, hid)
                calls = []

                def override(action, kind, host, *args):
                    calls.append((action, kind, host))
                    return 0

                with patch.object(R, "_ovr", override):
                    O.relaunch({"hosts": [host_entry(h)]}, lambda host: (calls.append(host) or (0, "")))
                self.assertEqual(calls, [("add", "drain", hid), hid])
                self.assertNotIn("pending_ka", FO.boot()[sid])
                self.assertNotIn(hid, R.state()["renewing"])
                self.assertEqual(R.state()["res"][hid]["state"], "held")
                self.assertEqual(R.state()["res"][hid]["loss"], loss)
                self.assertFalse(R.state()["wakes"])
                FO._check_start("renew", self.cfg, [sid], {})

    def test_collect_after_held_saved_before_marker_clear(self) -> None:
        # renew.json 的善后已写完，boot.json 的标记还没删，下一轮不能误解除 held。
        loss = {"fatal": ["train"], "dirs": ["/tmp/data"]}
        R._update(lambda st: st["loss"].update(a=loss))
        self._stopped("a")
        with patch.object(FO, "_finish_service", side_effect=OSError("写入中断")):
            self.assertIn("写入中断", self._run("a")["error"])
        self.assertNotIn("a", R.state()["renewing"])
        self.assertIn("pending_ka", FO.boot()["a"])
        now = FO.boot()["a"]["t"] + 10
        h = next(x for x in C.active_hosts() if x["id"] == "a")
        e = host_entry(h, fake_status(host="a", t=now), now=now)
        O._annotate(e, h, [], {}, {}, now)
        with patch.object(R, "_ovr", self.ovr):
            O.relaunch({"hosts": [e]}, self.worker)
        self.worker.assert_called_once_with("a")
        self.assertNotIn("pending_ka", FO.boot()["a"])
        self.assertEqual(R.state()["res"]["a"]["loss"], loss)
        self.assertEqual(R.state()["res"]["a"]["state"], "held")
        self.assertTrue(all(c.args[:2] == ("add", "drain") for c in self.ovr.call_args_list))
        self.assertFalse(R.state()["wakes"])

    def test_collect_online_checks_identity_and_finishes_once(self) -> None:
        h = self._failed_managed("a", "a")
        now = FO.boot()["a"]["t"] + 10
        for host, offset in (("other", 0), ("a", -10), ("a", 0)):
            e = host_entry(h, fake_status(host=host, t=now + offset), now=now)
            O._annotate(e, h, [], {}, {}, now)
            O.relaunch({"hosts": [e]}, self.worker)
            self.assertEqual("pending_ka" in FO.boot()["a"], bool(offset or host != "a"))
        O.relaunch({"hosts": [e]}, self.worker)
        self.worker.assert_called_once_with("a")
        self.assertNotIn("a", R.state()["renewing"])
        self.assertEqual(len(R.state()["wakes"]), 1)

    def test_collect_drain_failure_keeps_frozen_loss(self) -> None:
        R._update(lambda st: st["loss"].update(a={"fatal": ["train"], "dirs": ["/tmp/data"]}))
        h = self._failed_managed("a", "a")
        with patch.object(R, "_ovr", return_value=1):
            O.relaunch({"hosts": [host_entry(h)]}, self.worker)
        self.worker.assert_called_once_with("a")
        self.assertTrue(FO.boot()["a"].get("pending_ka"))
        self.assertIn("a", R.state()["renewing"])
        self.assertFalse(R.state()["wakes"])

    def test_collect_does_not_release_held_added_during_start(self) -> None:
        h = self._failed_managed("a", "a")
        held = {"state": "held", "mode": "drain", "loss": {"fatal": ["train"], "dirs": ["/tmp/data"]}}

        def start(hid):
            R._update(lambda st: st["res"].update({hid: held}))
            return 0, ""

        with patch.object(R, "_ovr", self.ovr):
            O.relaunch({"hosts": [host_entry(h)]}, start)
        self.ovr.assert_not_called()
        self.assertEqual(R.state()["res"]["a"], held)
        self.assertIn("pending_ka", FO.boot()["a"])
        self.assertIn("a", R.state()["renewing"])
        self.assertFalse(R.state()["wakes"])

    def test_new_lease_waits_for_release_before_waking(self) -> None:
        R._update(lambda st: st["res"].update(a={"mode": "drain", "state": "ready", "end": 100}))
        h = self._failed_managed("a", "a")
        now = FO.boot()["a"]["t"] + 10
        e = host_entry(h, fake_status(host="a", t=now), now=now)
        O._annotate(e, h, [], {}, {}, now)
        e["lease_end"] = now + 86400
        R.check([e], {"a": h}, now, ovr=self.ovr)
        self.ovr.assert_not_called()
        with patch.object(R, "_ovr", self.ovr):
            self.ovr.return_value = 1
            O.relaunch({"hosts": [e]}, self.worker)
            self.assertTrue(FO.boot()["a"].get("pending_ka"))
            self.assertIn("a", R.state()["renewing"])
            self.assertIn("a", R.state()["res"])
            self.assertFalse(R.state()["wakes"])
            self.ovr.return_value = 0
            O.relaunch({"hosts": [e]}, self.worker)
        self.worker.assert_called_once_with("a")
        self.assertNotIn("pending_ka", FO.boot()["a"])
        self.assertNotIn("a", R.state()["res"])
        self.assertEqual(len(R.state()["wakes"]), 1)

    def test_stale_pending_marker_does_not_block_normal_relaunch(self) -> None:
        h = self._failed_managed("a", "a")
        F.edit_state("boot.json", lambda b: b["a"].update(dropped=True))
        start = Mock(return_value=(0, "ok"))
        O.relaunch({"hosts": [host_entry(h)]}, start)
        start.assert_called_once_with("a")

    def test_collect_ignores_other_job_and_inflight_operation(self) -> None:
        self._promote()
        h = self._failed_managed("b", "resident")
        now = FO.boot()["b"]["t"] + 10
        e = host_entry(h, fake_status(host="resident", t=now), now=now)
        O._annotate(e, h, [], {}, {}, now)
        with patch.object(FO, "busy", return_value={"b": "ka"}):
            O.relaunch({"hosts": [e]}, self.worker)
        self.assertIn("pending_ka", FO.boot()["b"])
        e["platform"]["job"] = "old"
        O.relaunch({"hosts": [e]}, self.worker)
        self.assertIn("pending_ka", FO.boot()["b"])
        self.assertIn("resident", R.state()["renewing"])
        self.assertFalse(R.state()["wakes"])

    def test_plain_group_worker_cannot_clear_pending(self) -> None:
        h = self._failed_guest()
        write_atomic(self.path, HOSTS.split("borrow_since")[0])
        s = F.conf()["servers"][0]
        self.assertFalse(C.is_fleet_worker_managed(s))
        # 归还后同名组内机器走 ka.sh，旧借用快照和组员自动接入均不能替它结清。
        self.worker.return_value = (0, "")
        O.relaunch({"hosts": [h]}, self.worker)
        self.worker.assert_called_once_with("b")
        member = C.member_host(s, [], "demo", F.conf())
        O.relaunch({"hosts": [host_entry(member)]}, self.worker)
        self.assertEqual(self.worker.call_count, 2)
        self.assertTrue(FO.boot()["b"].get("pending_ka"))

    def _failed_guest(self) -> dict:
        self._stopped("b")
        self.worker.return_value = (1, "失败")
        self.assertIn("worker 拉起失败", self._run("b")["error"])
        self.assertTrue(FO.boot()["b"].get("pending_ka"))
        return host_entry(next(h for h in C.active_hosts() if h["id"] == "b"))

    def test_guest_relaunch_clears_only_on_success(self) -> None:
        h = self._failed_guest()
        with self.assertRaisesRegex(P.PlatformError, "远端恢复"):
            FO._check_start("renew", self.cfg, ["b"], {})
        with self.assertRaisesRegex(P.PlatformError, "正借来"):
            FO._check_start("ka", self.cfg, ["b"], {})
        O.relaunch({"hosts": [h]}, self.worker)
        self.assertTrue(FO.boot()["b"].get("pending_ka"))
        O.clear_relaunch("b")
        self.worker.return_value = (0, "")
        O.relaunch({"hosts": [h]}, self.worker)
        self.assertEqual(self.worker.call_count, 3)
        self.assertNotIn("pending_ka", FO.boot()["b"])
        FO._check_start("renew", self.cfg, ["b"], {})
        self.assertTrue(F.borrowed(F.conf()["servers"][0]))

    def test_fresh_worker_after_manual_guest_recovery(self) -> None:
        self._failed_guest()
        h = next(x for x in C.active_hosts() if x["id"] == "b")
        now = FO.boot()["b"]["t"] + 10
        for offset in (-20, 0):
            status = fake_status(host="b", t=now + offset)
            e = host_entry(h, status, now=now)
            O._annotate(e, h, [], {}, {}, now)
            O.relaunch({"hosts": [e]}, self.worker)
            self.assertEqual(bool(FO.boot()["b"].get("pending_ka")), offset < 0)
        self.worker.assert_called_once_with("b")

    def test_guest_changed_during_start_keeps_marker(self) -> None:
        h = self._failed_guest()

        def change_job(_: str) -> tuple[int, str]:
            F.edit_state("boot.json", lambda b: b["b"].update(job_id="another"))
            return 0, ""

        O.relaunch({"hosts": [h]}, change_job)
        self.assertTrue(FO.boot()["b"].get("pending_ka"))
        F.edit_state("boot.json", lambda b: b["b"].update(job_id="new"))
        O.clear_relaunch("b")
        write_atomic(self.path, HOSTS.replace("15002", "15003"))
        O.relaunch({"hosts": [h]}, lambda _: (0, ""))
        self.assertTrue(FO.boot()["b"].get("pending_ka"))

    def _unlisted(self) -> dict:
        row = {"name": "AA-extra", "id": "extra", "pool": "P", "ip": "192.0.2.29", "port": 15160}
        save_json(F.state_file("platform.json"), {"running": [row]})
        save_json(F.state_file("boot.json"), {"a": {"ip": row["ip"]}})
        self.enterContext(patch.object(FO, "person_of", return_value=("AA", None)))
        self.enterContext(patch.object(FO, "_restore"))
        self.enterContext(patch.dict(FO.SESS, cli=None))
        return row

    def test_restore_adoption_rolls_back_boot_on_late_failure(self) -> None:
        row = self._unlisted()
        original = HOSTS.replace("[fleet]", """[[hosts]]
id = "extra"
ssh = "root@198.51.100.29"
port = 15160
returned = "2026-11-01 10:00"
platform_job = "AA-old"
platform_pool = "P"

[fleet]""")
        write_atomic(self.path, original)
        F.edit_state("boot.json", lambda b: b.update(extra={"job_id": "old"}))
        before = FO.boot()
        with patch.object(FO, "_forget_id", side_effect=OSError("清理失败")):
            with self.assertRaisesRegex(OSError, "清理失败"):
                FO.adopt_unlisted("extra", "aa", forget_fn=Mock(), clear_ovr=Mock())
        self.assertEqual(self.path.read_bytes(), original.encode())
        self.assertEqual(FO.boot(), before)
        self.assertEqual(FO.platform_state()["running"], [row])

    def test_adopt_audit_failure_restores_file_and_retry(self) -> None:
        row = self._unlisted()
        forget = Mock()
        clear = Mock(return_value=(True, ""))

        def fail_after_write(_: list[dict]) -> None:
            self.assertIn('id = "extra"', self.path.read_text())
            raise sqlite3.OperationalError("database is locked")

        with patch.object(C, "log_events", side_effect=fail_after_write):
            with self.assertRaises(sqlite3.OperationalError):
                FO.adopt_unlisted("extra", "aa", host_id="extra", forget_fn=forget, clear_ovr=clear)
        self.assertEqual(self.path.read_bytes(), HOSTS.encode())
        self.assertEqual(FO.boot(), {"a": {"ip": row["ip"]}})
        self.assertEqual(FO.platform_state()["running"], [row])
        forget.assert_not_called()
        clear.assert_not_called()
        result = FO.adopt_unlisted("extra", "aa", host_id="extra", forget_fn=forget, clear_ovr=clear)
        self.assertEqual(result["id"], "extra")
        self.assertEqual(FO.boot()["extra"]["job_id"], "extra")
