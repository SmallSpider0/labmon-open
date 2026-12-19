"""平台列表、续租善后与纳管写后失败的离线回归。"""
from __future__ import annotations

import sqlite3
from unittest.mock import Mock, patch

from labmon import config as C, fleet as F, fleetops as FO, overview as O, platform as P, renew as R, util as UT
from labmon.state import save_json, write_atomic
from tests.fixtures import fake_status, host_entry, isolated
from tests.sizes import MediumTest, SmallTest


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
        new_roles = {"workTaskRoleVOList": [{"status": "1", "portMap": {"22": str(port)}}]}
        self.call.side_effect = [first, {"taskName": name, "cloneTaskRoleVOList": [role]},
                                 page or first, first, {"workManageVOList": [new, old]}, new_roles]

    def test_truncated_quota_allows_verified_active_and_blocks_over(self) -> None:
        rows = [{"id": str(i), "poolName": "P", "runningCount": int(i == 0), "gpuTotal": 1} for i in range(50)]
        page = {"workManageVOList": rows, "total": 51}
        self._stopped("a", page)
        self.call.side_effect = [
            {"workManageVOList": [{"taskName": "AA", "poolName": "P", "id": "old", "runningCount": 0}]},
            {"taskName": "AA", "cloneTaskRoleVOList": [{"cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": 15155}]}]},
            page,
            {"workManageVOList": [{"id": "50", "poolName": "P", "runningCount": 0}], "total": 51},
            {"workManageVOList": [{"taskName": "AA", "poolName": "P", "id": "old", "runningCount": 0}]},
            {"workManageVOList": [{"taskName": "AA", "poolName": "P", "id": "new", "runningCount": 1, "createTime": "2026-11-07 10:00:00"}]},
            {"workTaskRoleVOList": [{"status": "1", "portMap": {"22": "15155"}}]},
        ]
        op = self._run("a")
        self.submit.assert_called_once()
        self.assertIsNone(op.get("error"), op)
        self.call.side_effect = None
        self.call.return_value = page
        jobs = self.cli.jobs()
        self.assertEqual(jobs, rows)
        self.assertTrue(jobs.truncated)
        notes: list[str] = []
        self.assertEqual(FO._enforce_pool_quota(self.cli, self.cfg, "P", 1, jobs=jobs, note_out=notes)[0], 1)
        self.assertTrue(any("历史未全读" in m for m in notes))
        self.assertEqual(FO._quota(jobs, self.cfg, "P", return_map=True)[0], 1)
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
                inv = P.job_inventory(self.cli, max_pages=1)
                self.assertEqual(inv.history_complete, not expected)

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
        hist1 = [{"taskName": "BB", "poolName": "P", "id": f"past-{i}"} for i in range(50)]
        hist2 = [{"taskName": "BB", "poolName": "P", "id": f"past-{50 + i}"} for i in range(50)]
        self.call.side_effect = [{"workManageVOList": hist1, "total": 120},
                                 {"workManageVOList": hist2, "total": 120}]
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
        with patch.object(self.cli, "roles", return_value=[]) as roles:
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
        # job-b 查过 1 次后命中 roles_by_id 缓存不重复查，未登记的 extra 也会补查 1 次连接详情
        self.assertEqual([c.args for c in roles.call_args_list], [("job-b",), ("extra",)])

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
        self.call.side_effect = [{"workManageVOList": []}, {"workManageVOList": []},
                                 {"workManageVOList": [row], "total": "2"}, {"workManageVOList": [row], "total": "2"}]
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

    def test_register_unlisted_uses_roster_spelling(self) -> None:
        self._unlisted()
        FO.FB.set_person("Alice", roster_only=True)
        out = FO.register_unlisted_server("extra", "alice", holder="ALICE", server_id="demo", forget_fn=lambda _: None)
        self.assertEqual((out["holder"], out["person_added"]), ("Alice", False))
        self.assertEqual(FO.boot()["demo"]["holder"], "Alice")
        self.assertEqual(next(s["holder"] for s in F.conf()["servers"] if s["id"] == "demo"), "Alice")
        self.assertNotIn("ALICE", F.registered_people())

    def test_register_unlisted_failure_restores_hosts_boot_and_people(self) -> None:
        """#1100：一键登记为组内服务器任一步失败须完整回滚 hosts.toml、boot.json、people.json 与 platform.json。"""
        row = self._unlisted()
        forget = Mock()
        before_boot = FO.boot()
        before_people = F.registered_people()
        with patch.object(FO, "_forget_id", side_effect=OSError("清理失败")):
            with self.assertRaisesRegex(OSError, "清理失败"):
                FO.register_unlisted_server("extra", "aa", holder="NEWMEM", server_id="20-15160", forget_fn=forget)
        self.assertEqual(self.path.read_bytes(), HOSTS.encode())
        self.assertEqual(FO.boot(), before_boot)
        self.assertEqual(F.registered_people(), before_people)
        self.assertEqual(FO.platform_state()["running"], [row])
        forget.assert_not_called()
        out = FO.register_unlisted_server("extra", "aa", holder="NEWMEM", server_id="20-15160", forget_fn=forget)
        self.assertEqual((out["id"], out["holder"], out["person_added"]), ("20-15160", "NEWMEM", True))
        self.assertIn("NEWMEM", F.registered_people())
        self.assertEqual(FO.boot()["20-15160"]["src"], "平台登记")
        forget.assert_called_once()

    def test_register_unlisted_set_person_log_failure_rolls_back_roster(self) -> None:
        """#1100 P2 回归：set_person 写完 people.json 后在 log_events 抛错时，名册与 hosts.toml 必须完整回滚。"""
        row = self._unlisted()
        forget = Mock()
        before_boot = FO.boot()
        before_people = F.registered_people()

        def fail_after_roster(*_a, **_kw) -> None:
            self.assertIn("NEWMEM2", F.registered_people())
            raise sqlite3.OperationalError("database is locked")

        with patch.object(FO.FB, "log_events", side_effect=fail_after_roster):
            with self.assertRaises(sqlite3.OperationalError):
                FO.register_unlisted_server("extra", "aa", holder="NEWMEM2", server_id="20-15161", forget_fn=forget)
        self.assertEqual(self.path.read_bytes(), HOSTS.encode())
        self.assertEqual(F.registered_people(), before_people)
        self.assertEqual(FO.boot(), before_boot)
        self.assertEqual(FO.platform_state()["running"], [row])
        forget.assert_not_called()


class ScmEvidenceUnitTest(SmallTest):
    """#1096 PR 1 离线单测：分页去重防重复首页、多角色状态严格转换、反例防护、_roles_gpu_total 与 _job_gpus。"""

    def setUp(self) -> None:
        self.sd = isolated(self, lan="on", primary=True)
        self.slot = {"id": "20-15151", "holder": "ALICE", "job": "AB", "pool": "pool-pub", "port": 15151}
        self.clone = {
            "taskName": "AB", "poolId": "p2", "machineAmount": 1,
            "cloneTaskRoleVOList": [{"allocatedQuantity": 1, "cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": 15151}]}],
        }
        self.boot_rec = {"holder": "ALICE", "job": "AB", "pool": "pool-pub", "job_id": "j-ab",
                         "ports": {"22": "15151"}, "clone": self.clone, "clone_job": "j-ab"}

    def test_job_inventory_detects_repeated_first_page_and_exact_filter(self) -> None:
        p1 = P.JobPage({"workManageVOList": [{"id": f"h-{i}", "taskName": "AB-hist", "poolName": "pool-pub"} for i in range(50)],
                        "total": 120, "pages": 3, "pageNum": 1}, page_num=1)
        p2_dup = P.JobPage({"workManageVOList": [{"id": f"h-{i}", "taskName": "AB-hist", "poolName": "pool-pub"} for i in range(50)],
                            "total": 120, "pages": 3, "pageNum": 2}, page_num=2)
        cli = Mock()
        cli.jobs.side_effect = [p1, p2_dup]
        human = Mock()
        inv = P.job_inventory(cli, task_name="AB", pool_name="pool-pub", max_pages=3, human=human)
        self.assertFalse(inv.history_complete)
        self.assertEqual(inv.pages_read, 2)
        self.assertEqual(human.call_count, 1)
        self.assertEqual(inv.exact(), [])
        # 重复返回 pageNum=1 时立即停止
        p2_bad_num = P.JobPage({"workManageVOList": [{"id": "new-1"}], "total": 120, "pageNum": 1}, page_num=2)
        cli.jobs.side_effect = [p1, p2_bad_num]
        inv2 = P.job_inventory(cli, max_pages=3)
        self.assertFalse(inv2.history_complete)
        self.assertIn("页码", inv2.reason or "")

    def test_job_evidence_multi_role_transitions_and_counterexamples(self) -> None:
        cli = Mock()
        for active_roles in (
            [{"status": "0"}],
            [{"status": 1, "portMap": {"22": 15151}}],
            [{"status": "6"}],
            [{"status": "3"}, {"status": "1", "portMap": {"22": 15151}}],
        ):
            cli.roles.return_value = active_roles
            ev = FO._job_evidence(cli, self.slot, boot_rec=self.boot_rec)
            self.assertEqual(ev.state, "active", active_roles)
            self.assertTrue(ev.identity_ok)
        for term_roles in (
            [{"status": "2"}], [{"status": "3"}], [{"status": 4}], [{"status": "5"}],
            [{"status": "2"}, {"status": "5"}],
        ):
            cli.roles.return_value = term_roles
            ev = FO._job_evidence(cli, self.slot, boot_rec=self.boot_rec)
            self.assertEqual(ev.state, "terminal", term_roles)
            self.assertTrue(ev.identity_ok)
        for unk_roles in ([], [{"portMap": {"22": 15151}}], [{"status": "5"}, {"status": "99"}],
                          [{"status": "1", "portMap": {"22": 15999}}]):
            cli.roles.return_value = unk_roles
            ev = FO._job_evidence(cli, self.slot, boot_rec=self.boot_rec)
            self.assertEqual(ev.state, "unknown", unk_roles)
        cli.roles.side_effect = P.PlatformError("HTTP 404")
        self.assertEqual(FO._job_evidence(cli, self.slot, boot_rec=self.boot_rec).state, "unknown")

    def test_job_evidence_detects_replacement_active_job_after_old_terminal(self) -> None:
        cli = Mock()
        cli.roles.side_effect = lambda jid: (
            [{"status": "5"}] if jid == "j-ab" else [{"status": "1", "portMap": {"22": 15151}}]
        )
        inv = P.JobInventory(
            rows=[{"id": "j-ab-new", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1}],
            history_complete=False, pages_read=1, total=80,
        )
        ev = FO._job_evidence(cli, self.slot, boot_rec=self.boot_rec, inventory=inv)
        self.assertEqual(ev.state, "active")
        self.assertEqual(ev.job_id, "j-ab-new")
        self.assertTrue(ev.identity_ok)

    def test_roles_gpu_total_and_job_gpus_no_cross_id_leak(self) -> None:
        self.assertEqual(FO._roles_gpu_total([{"gpuTotal": 2}, {"gpuTotal": 2}]), 4)
        self.assertIsNone(FO._roles_gpu_total([{"gpuTotal": 2}, {"gpuTotal": None}]))
        self.assertIsNone(FO._roles_gpu_total([{"gpuTotal": 2}, {}]))
        self.assertIsNone(FO._roles_gpu_total([]))
        # _job_gpus 存在不同 job_id 时不得凭同名同池误套旧作业卡数
        g_same = FO._job_gpus({"id": "j-ab", "taskName": "AB", "poolName": "pool-pub"},
                              boot_rec=self.boot_rec, state_rec={"sample": {"gpus": [{"i": 0}]}}, default=None)
        self.assertEqual(g_same, 1)
        g_diff = FO._job_gpus({"id": "j-other", "taskName": "AB", "poolName": "pool-pub"},
                              boot_rec=self.boot_rec, state_rec={"sample": {"gpus": [{"i": 0}]}}, default=None)
        self.assertIsNone(g_diff)
        # 多角色缺卡在 _enforce_pool_quota 准确阻断
        cfg = {"private_pools": ["pool-priv"], "public_max": 2, "servers": [self.slot]}
        cli = Mock()
        cli.roles.return_value = [{"gpuTotal": 1}, {"gpuTotal": None}]
        save_json(F.state_file("boot.json"), {"20-15151": self.boot_rec})
        jobs = [{"id": "j-other", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1}]
        with self.assertRaisesRegex(P.PlatformError, "无法确认 GPU 卡数"):
            FO._enforce_pool_quota(cli, cfg, "pool-pub", 1, jobs=jobs)

    def test_human_pacing_on_submit_stop_and_recover_pagination(self) -> None:
        now_s = C.fmt_time(UT.now(), year=True, sec=True)
        p1 = P.JobPage({"workManageVOList": [{"id": f"h-{i}", "taskName": "AB", "poolName": "pool-pub"} for i in range(50)],
                        "total": 60, "pages": 2, "pageNum": 1}, page_num=1)
        p2 = P.JobPage({"workManageVOList": [{"id": f"h-{50 + i}", "taskName": "AB", "poolName": "pool-pub"} for i in range(10)],
                        "total": 60, "pages": 2, "pageNum": 2}, page_num=2)
        p_new = P.JobPage({"workManageVOList": [
            {"id": "j-new", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1, "createTime": now_s}
        ], "total": 61, "pages": 2, "pageNum": 1}, page_num=1)
        cli = Mock()
        cli.jobs.side_effect = [p1, p2, p_new]
        cli.submit.return_value = None
        cli.roles.return_value = [{"status": "1", "portMap": {"22": 15151}}]
        r = FO._Run(0)
        human_calls = 0
        def bump() -> None:
            nonlocal human_calls
            human_calls += 1
        r.human = bump  # type: ignore[method-assign]
        save_json(F.state_file("op.json"), {"kind": "recover", "servers": {"20-15151": {}}})
        nj = FO.submit_job(r, cli, "20-15151", self.clone, "AB", "pool-pub", 0, 0, old_jid="j-ab", port=15151)
        self.assertEqual(nj["id"], "j-new")
        self.assertGreaterEqual(human_calls, 2)  # before_inv 补页 + _poll_new 查端口各调一次 human
        # stop_job roles 为空回退分页列表时，同样调用 r.human
        human_calls = 0
        cli.roles.return_value = []
        cli.jobs.side_effect = [p1, p2]
        FO.stop_job(r, cli, "20-15151", {"id": "j-new", "poolName": "pool-pub"}, "AB", 0, 0)
        self.assertGreaterEqual(human_calls, 2)  # roles→list 间隔 + 补第 2 页间隔

    def test_submit_return_id_synthetic_row_preserves_valid_created_and_lease_end(self) -> None:
        cli = Mock()
        cli.jobs.return_value = P.JobPage({"workManageVOList": [], "total": 0})
        cli.submit.return_value = {"id": "j-ret-1"}
        cli.roles.return_value = [{"status": "1", "portMap": {"22": 15151}, "gpuTotal": 1}]
        save_json(F.state_file("op.json"), {"kind": "recover", "servers": {"20-15151": {}}})
        new_row = FO.submit_job(FO._Run(0), cli, "20-15151", self.clone, "AB", "pool-pub", 0, 0, port=15151)
        self.assertTrue(new_row.get("createTime"))
        self.assertIsNotNone(C.parse_time(new_row["createTime"]))
        now = 1_800_000_000.0
        FO._record_running(self.slot, new_row, self.clone, "自动拉起", now)
        saved_created = FO.boot()["20-15151"].get("created")
        self.assertTrue(saved_created)
        seen_ends: list[float | None] = []
        with patch.object(FO.R, "after", side_effect=lambda hid, lbl, end, **k: (seen_ends.append(end), "ok")[1]):
            FO._restore_worker(self.slot, lambda _: (0, ""), lambda *a: 0, 7, None)
        self.assertEqual(len(seen_ends), 1)
        self.assertIsNotNone(seen_ends[0])

    def test_local_online_supplement_unknown_gpus_resolves_roles_and_blocks(self) -> None:
        cfg = {"private_pools": ["pool-priv"], "public_max": 2, "servers": [self.slot]}
        F._save_state({"20-15151": {"fails": 0, "down": None, "last": 1_800_000_000}})
        trunc_empty = P.JobPage({"workManageVOList": [{"id": f"s-{i}", "poolName": "pool-pub", "runningCount": 0} for i in range(50)],
                                 "total": 100})
        # 1) 已知 job_id 在线但无本地卡数，实查 roles 返回 8 卡 → 准确阻断（上限 2 卡）
        save_json(F.state_file("boot.json"), {"20-15151": {"job_id": "j-8gpu", "job": "AB", "pool": "pool-pub"}})
        cli = Mock()
        cli.roles.return_value = [{"gpuTotal": 8}]
        with self.assertRaisesRegex(P.PlatformError, "会超"):
            FO._enforce_pool_quota(cli, cfg, "pool-pub", 1, jobs=trunc_empty)
        cli.roles.assert_called_once_with("j-8gpu")
        # 2) 无 job_id 且无本地卡数 → 无法实查，直接阻断
        save_json(F.state_file("boot.json"), {"20-15151": {"job": "AB", "pool": "pool-pub"}})
        cli2 = Mock()
        with self.assertRaisesRegex(P.PlatformError, "无法确认 GPU 卡数"):
            FO._enforce_pool_quota(cli2, cfg, "pool-pub", 1, jobs=trunc_empty)
        cli2.roles.assert_not_called()

    def test_roles_terminal_vs_list_active_conflict_blocks_recover_sync_and_find_old(self) -> None:
        now = 1_800_000_000.0
        cfg = {"private_pools": ["pool-priv"], "auto_recover": True, "auto_recover_min": 3,
               "auto_recover_cool_min": 30, "servers": [self.slot]}
        save_json(F.state_file("boot.json"), {"20-15151": self.boot_rec})
        F._save_state({"20-15151": {"fails": 3, "since": now - 300, "down": "ssh timeout"}})
        cli = Mock()
        cli.roles.return_value = [{"status": "5", "portMap": {"22": 15151}}]
        active_same_id = P.JobPage({"workManageVOList": [
            {"id": "j-ab", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1}
        ], "total": 1})
        cli.jobs.return_value = active_same_id
        # 1) auto_recover_tick 冲突时不触发拉起、走短冷却
        started = []
        with patch.dict(FO.SESS, {"cli": cli, "at": now}), \
             patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}):
            FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **k: started.append((a, k)), pace=0)
        self.assertEqual(started, [])
        cd = FO.auto_recover_state()["cooldown"]["20-15151"]
        self.assertEqual(cd["until"], round(now + FO.RECOVER_ERR_COOL_S))
        self.assertIn("暂不一致", cd["reason"])
        # 2) _lookup_job 不判 stopped
        j, _, why, is_stopped = FO._lookup_job(cli, [], self.slot, lambda: None, {}, boot_rec=self.boot_rec)
        self.assertIsNone(j)
        self.assertFalse(is_stopped)
        self.assertIn("暂不一致", why or "")
        # 3) find_old 不判已停重开
        j2, why2, stopped2 = FO.find_old(cli, self.slot, lambda: None)
        self.assertIsNone(j2)
        self.assertFalse(stopped2)
        self.assertIn("暂不一致", why2 or "")

    def test_truncated_submit_rejects_old_or_unmapped_candidate_and_waits(self) -> None:
        # 复现 R1 反例：提交前截断基线仅含模糊历史（无精确同名行）、submit 不返 ID
        submit_ts = C.parse_time("2026-11-06 10:00:00")
        assert submit_ts is not None
        self.enterContext(UT.freeze_clock(submit_ts))
        fuzzy_p1 = P.JobPage({"workManageVOList": [{"id": f"fh-{i}", "taskName": f"AB-hist-{i}", "poolName": "pool-pub"} for i in range(50)],
                              "total": 120, "pages": 3, "pageNum": 1}, page_num=1)
        fuzzy_p2 = P.JobPage({"workManageVOList": [{"id": f"fh-{50 + i}", "taskName": f"AB-hist-{50 + i}", "poolName": "pool-pub"} for i in range(50)],
                              "total": 120, "pages": 3, "pageNum": 2}, page_num=2)
        ancient = {"id": "j-ancient", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1, "createTime": "2026-08-01 09:00:00"}
        no_time = {"id": "j-notime", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1}
        fresh = {"id": "j-fresh", "taskName": "AB", "poolName": "pool-pub", "runningCount": 1, "createTime": "2026-11-06 10:00:05"}
        p_stale = P.JobPage({"workManageVOList": [ancient, no_time], "total": 122, "pages": 3, "pageNum": 1}, page_num=1)
        p_fresh = P.JobPage({"workManageVOList": [fresh, ancient], "total": 123, "pages": 3, "pageNum": 1}, page_num=1)
        cli = Mock()
        cli.submit.return_value = None
        # 1) 仅有数月前旧记录 + 缺 createTime 记录 → 绝不当作新作业返回
        cli.jobs.side_effect = [fuzzy_p1, fuzzy_p2, p_stale, fuzzy_p2]
        cli.roles.return_value = []
        save_json(F.state_file("op.json"), {"kind": "recover", "servers": {"20-15151": {}}})
        with self.assertRaisesRegex(P.PlatformError, "还没运行"):
            FO.submit_job(FO._Run(0), cli, "20-15151", self.clone, "AB", "pool-pub", 0, 0, old_jid="j-ab", port=15151)
        # 2) 新建窗口内作业首轮 roles=[]、次轮缺 portMap、第三轮补齐 22→15151 → 前两轮未证实端口不早停（补读第 2 页），第三轮证实端口后立即早停认领
        cli.jobs.side_effect = [fuzzy_p1, fuzzy_p2, p_fresh, fuzzy_p2, p_fresh, fuzzy_p2, p_fresh]
        cli.roles.side_effect = [[], [{"status": "1", "portMap": {}}], [{"status": "1", "portMap": {"22": 15151}}]]
        polls = iter([0, 1, 2])
        with patch.object(FO, "_until", side_effect=lambda fn, what, ws, pl: next(v for _ in polls if (v := fn()))):
            nj = FO.submit_job(FO._Run(0), cli, "20-15151", self.clone, "AB", "pool-pub", 10, 0, old_jid="j-ab", port=15151)
        self.assertEqual(nj["id"], "j-fresh")
        self.assertEqual(cli.roles.call_count, 3)


class ScmHistoryOver50E2ETest(MediumTest):
    """#1096 PR 1 端到端回归：>60 条历史 + 短名 AB 模糊匹配 + 选项 A 配额 + 全链路操作。"""

    def setUp(self) -> None:
        from tests.test_fleetops import FleetPlat, IP, PID, PRIV, PUB, REG, RUN
        self.PRIV, self.PUB, self.REG, self.RUN = PRIV, PUB, REG, RUN
        self.d = isolated(self, lan="on", primary=True)
        sim_now = C.parse_time("2026-11-06 01:00:00")
        assert sim_now is not None
        self.enterContext(UT.freeze_clock(sim_now))
        self.plat = FleetPlat(page=50, lag=0, fuzzy_name=True, pool_filter=True, real_paging=True)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.hist_jobs = [
            {"id": f"hist-{i}", "taskName": f"AB-hist-{i}", "poolName": PUB,
             "createTime": f"2026-10-{(i % 28) + 1:02d} 08:00:00", "runningCount": 0,
             "status": "5", "port": "15900", "image": REG + "ubuntu:aa", "gpu": 1}
            for i in range(60)
        ]
        self.priv4 = {"id": "j-priv4", "taskName": "PRIV4", "poolName": PRIV,
                      "createTime": "2026-11-05 09:00:00", "runningCount": 1, "status": "1",
                      "port": "15152", "image": REG + "ubuntu:aa", "gpu": 4}
        self.ab_job = {"id": "j-ab", "taskName": "AB", "poolName": PUB,
                       "createTime": "2026-11-05 10:00:00", "runningCount": 0, "status": "5",
                       "port": "15151", "image": REG + "ubuntu:bb", "gpu": 1}
        self.plat.jobs = [*self.hist_jobs, self.priv4, self.ab_job]
        self.cfg = {
            "platform": self.plat.url, "platform_user": "u",
            "private_pools": [PRIV], "private_max": 4, "public_max": 2,
            "auto_recover": True, "auto_recover_min": 3, "auto_recover_cool_min": 30,
            "keepalive_cmd": "bash /x/ka.sh", "port_range": [15151, 15199],
            "servers": [
                {"id": "20-15151", "holder": "ALICE", "job": "AB", "ssh": "root@198.51.100.27", "port": 15151, "pool": PUB},
                {"id": "29-15152", "holder": "PRIV4", "job": "PRIV4", "ssh": "root@198.51.100.29", "port": 15152, "pool": PRIV},
            ],
        }
        self.cli = self._login()
        self.clone_ab = {
            "taskName": "AB", "poolId": PID[PUB], "machineAmount": 1, "envMap": {},
            "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
            "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "specificationId": "s", "allocatedQuantity": 1,
                                     "imageName": REG + "ubuntu:bb", "runCmd": RUN,
                                     "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15151"}]}],
        }
        save_json(F.state_file("boot.json"), {
            "20-15151": {"holder": "ALICE", "job": "AB", "pool": PUB, "job_id": "j-ab",
                         "ports": {"22": "15151"}, "clone": self.clone_ab, "clone_job": "j-ab", "ip": IP[PUB]},
            "29-15152": {"holder": "PRIV4", "job": "PRIV4", "pool": PRIV, "job_id": "j-priv4",
                         "ports": {"22": "15152"}, "ip": IP[PRIV]},
        })
        self.enterContext(patch.object(FO, "notify"))

    def _login(self) -> P.Client:
        cli = P.Client(self.plat.url)
        cli.login("u", "pw", cli.captcha())
        return cli

    def test_quota_option_a_allows_under_limit_and_blocks_full_over_60_history(self) -> None:
        # 60 条已停 + 1 条 4 卡专用运行 + 公用池 0 卡（上限 2）：run_recover / run_renew / _new_job 全放行
        save_json(F.state_file("op.json"), {"kind": "recover", "ids": ["20-15151"], "steps": []})
        with patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_recover(self.cfg, self.cli, ["20-15151"], pace=0, poll=0.01, ssh_poll=0.01,
                           probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        self.assertIsNone(FO.op().get("error"), FO.op())
        # 停掉新作业后验证 run_renew 同样放行
        self.plat.jobs[0].update(runningCount=0, status="5")
        save_json(F.state_file("op.json"), {"kind": "renew", "ids": ["20-15151"], "steps": []})
        with patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_renew(self.cfg, self.cli, ["20-15151"], pace=0, poll=0.01, ssh_poll=0.01,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None)
        self.assertIsNone(FO.op().get("error"), FO.op())
        # _new_job 开新（公用池已占 1 卡 < 上限 2）放行
        plan = FO._new_job(FO._Run(0), self.cli, self.cfg, None, None, None, self.PUB, "BOB", lambda *a: False, kind="open")
        self.assertEqual(plan["pool"], self.PUB)
        # 公用池真满 2/2 卡时准确阻断
        self.plat.jobs.insert(0, {"id": "j-pub2", "taskName": "EXTRA", "poolName": self.PUB,
                                  "createTime": "2026-11-06 00:00:00", "runningCount": 1, "status": "1",
                                  "port": "15166", "image": self.REG + "ubuntu:aa", "gpu": 1})
        with self.assertRaisesRegex(P.PlatformError, "会超"):
            FO._new_job(FO._Run(0), self.cli, self.cfg, None, None, None, self.PUB, "CAROL", lambda *a: False, kind="open")

    def test_short_name_ab_sync_recover_stop_find_submit_over_60_history(self) -> None:
        # 1) run_sync 在 60 条模糊历史下精准确认 AB 已停并写入 stopped + stopped_evidence，无假截断告警
        save_json(F.state_file("op.json"), {"kind": "sync", "steps": []})
        FO.run_sync(self.cfg, self.cli, pace=0)
        plat = FO.platform_state()
        self.assertIn("20-15151", plat["stopped"])
        self.assertEqual(plat["stopped_evidence"]["20-15151"]["source"], "roles")
        self.assertFalse(any("20-15151" in m and "截断" in m for m in plat["issues"]))
        # 2) auto_recover_tick 触发拉起而非截断循环
        now = 1_800_000_000.0
        F._save_state({"20-15151": {"fails": 3, "since": now - 300, "down": "ssh timeout"}})
        started = []
        with patch.dict(FO.SESS, {"cli": self.cli, "at": now}), \
             patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}):
            FO.auto_recover_tick(self.cfg, hosts=[], t=now, start_fn=lambda *a, **k: started.append((a, k)))
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][1]["ids"], ["20-15151"])
        # 3) find_old / submit_job（含 submit 返回新 ID）/ stop_job 在 >60 历史下全部通过
        self.plat.submit_return_id = True
        j_old, why, is_stopped = FO.find_old(self.cli, self.cfg["servers"][0], lambda: None)
        self.assertEqual((j_old["id"], why, is_stopped), ("j-ab", None, True))
        save_json(F.state_file("op.json"), {"kind": "recover", "servers": {"20-15151": {}}})
        nj = FO.submit_job(FO._Run(0), self.cli, "20-15151", self.clone_ab, "AB", self.PUB, 10, 0.01, old_jid="j-ab", port=15151)
        self.assertEqual(nj["taskName"], "AB")
        FO._clear_stopped("20-15151")
        self.assertNotIn("20-15151", FO.platform_state().get("stopped_evidence") or {})
        FO.stop_job(FO._Run(0), self.cli, "20-15151", nj, "AB", 10, 0.01, pool=self.PUB)
        self.assertTrue(FO.op()["servers"]["20-15151"]["stopped"])

    def test_old_job_and_submit_without_return_id_over_60_history(self) -> None:
        # 1) submit_job 在 addWorkTask 不返回 ID + >60 模糊历史时，凭精确名+池+新 ID+端口确认新作业
        self.plat.submit_return_id = False
        save_json(F.state_file("op.json"), {"kind": "recover", "servers": {"20-15151": {}}})
        nj = FO.submit_job(FO._Run(0), self.cli, "20-15151", self.clone_ab, "AB", self.PUB, 10, 0.01, old_jid="j-ab", port=15151)
        self.assertEqual((nj["taskName"], nj["poolName"]), ("AB", self.PUB))
        self.assertNotEqual(nj["id"], "j-ab")
        # 2) _old_job 在 >60 模糊历史下通过四项核验找到运行中作业
        F.edit_state("boot.json", lambda b: b["20-15151"].update(job_id=nj["id"], clone_job=nj["id"]))
        oj, roles, st = FO._old_job(FO._Run(0), self.cli, "swap", self.cfg["servers"][0], (), lambda _: ("keepalive", ""), lambda _: ("idle", ""))
        self.assertEqual((oj["id"], st), (nj["id"], "keepalive"))
        self.assertTrue(P.roles_port_ok(roles, 15151))

    def test_auto_recover_tick_blocks_duplicate_submit_when_manual_replacement_exists(self) -> None:
        now = 1_800_000_000.0
        F._save_state({"20-15151": {"fails": 3, "since": now - 300, "down": "ssh timeout"}})
        # 旧作业 j-ab 已停，但运维手动新开了同名同池同端口的新活跃作业
        self.plat.jobs.insert(0, {
            "id": "j-ab-manual", "taskName": "AB", "poolName": self.PUB,
            "createTime": "2026-11-06 02:00:00", "runningCount": 1, "status": "1",
            "port": "15151", "image": self.REG + "ubuntu:bb", "gpu": 1,
        })
        started = []
        with patch.dict(FO.SESS, {"cli": self.cli, "at": now}), \
             patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}):
            FO.auto_recover_tick(self.cfg, hosts=[], t=now, start_fn=lambda *a, **k: started.append((a, k)))
        self.assertEqual(started, [])
        self.assertIsNotNone(FO.host_fault("20-15151"))
        # run_sync 同样识别新作业并重新绑定到 boot.json
        save_json(F.state_file("op.json"), {"kind": "sync", "steps": []})
        FO.run_sync(self.cfg, self.cli, pace=0)
        self.assertEqual(FO.boot()["20-15151"]["job_id"], "j-ab-manual")
        self.assertNotIn("20-15151", FO.platform_state()["stopped"])

    def test_run_sync_stopped_resets_gate_and_triggers_wake(self) -> None:
        now = 1_800_000_000.0
        save_json(F.state_file("auto_recover.json"), {
            "platform_fault": {"20-15151": {"since": now - 300, "t": now, "src": "auto"}},
            "cooldown": {"20-15151": {"until": now + 1800, "t": now, "reason": "wait"}},
            "tried": {"20-15151": {"since": now - 300, "ok": False, "submit_sent": False, "phase": "blocked"}},
        })
        wake_active_states: list[object] = []
        wake = lambda: wake_active_states.append(FO.op().get("active"))  # noqa: E731
        FO.set_wake_hook(wake)
        self.addCleanup(FO.clear_wake_hook, wake)
        save_json(F.state_file("op.json"), {"kind": "sync", "active": True, "steps": [
            {"name": n, "state": "wait", "note": None} for n in FO.steps_of("sync", self.cfg, [])
        ]})
        FO.run_sync(self.cfg, self.cli, pace=0, t=now)
        self.assertIn("20-15151", FO.platform_state()["stopped"])
        ar = FO.auto_recover_state()
        self.assertNotIn("20-15151", ar["platform_fault"])
        self.assertNotIn("20-15151", ar["cooldown"])
        self.assertNotIn("20-15151", ar["tried"])
        self.assertIn("20-15151", ar["wake"])
        self.assertEqual(wake_active_states, [False])

    def test_check_spec_strict_mode_rejects_missing_avail_or_shortage(self) -> None:
        from labmon import fleetboot as FB
        self.assertIs(FB.check_spec([], "s", strict=True)[0], False)
        self.assertIs(FB.check_spec([{"foo": 1}], "s", strict=True)[0], False)
        self.assertIs(FB.check_spec([{"specificationId": "s", "specificationAmount": 4}], "s", strict=True)[0], False)
        self.assertIs(FB.check_spec([{"specificationId": "s", "quantityAvailable": 1, "specificationAmount": 4}],
                                    "s", gpus=2, strict=True)[0], False)
        self.assertIs(FB.check_spec([{"specificationId": "s", "quantityAvailable": 2, "specificationAmount": 4,
                                      "isSchedule": False}], "s", gpus=1, strict=True)[0], False)
        self.assertIs(FB.check_spec([{"specificationId": "s", "quantityAvailable": 2, "specificationAmount": 4,
                                      "isSchedule": 0}], "s", gpus=2, strict=True)[0], True)
