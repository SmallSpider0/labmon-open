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

    def test_sync_rechecks_even_visible_job_on_truncated_page(self) -> None:
        s = self.cfg["servers"][0]
        row = {"taskName": "BB", "poolName": "P", "id": "old", "runningCount": 1}
        self.call.return_value = {"workManageVOList": [row], "total": 51}
        with patch.object(self.cli, "roles", return_value=[{"portMap": {"22": 15002}}]) as roles:
            job, _, why, stopped = FO._find_job(self.cli, self.cli.jobs(), s, lambda: None)
            self.assertIsNone(job)
            self.assertFalse(stopped)
            self.assertIn("截断", why)
            roles.assert_not_called()
            self.assertEqual(self.call.call_args.args[2]["taskName"], "BB")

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
        self.worker.return_value = (0, "")
        self.assertFalse(self._run("a", "ka").get("error"))
        self.assertEqual(self.worker.call_count, 3)
        self.assertNotIn("pending_ka", FO.boot()["a"])
        self.assertNotIn("a", R.state()["renewing"])
        self.assertFalse(FO.view(self.cfg)["boot"]["a"]["needs_ka"])
        self.assertEqual(R.state()["res"]["a"]["state"], "held")
        self.assertFalse(R.state()["wakes"])
        self.assertTrue(all(c.args[:2] == ("add", "drain") for c in self.ovr.call_args_list))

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
