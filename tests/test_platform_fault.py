"""用内存平台与隔离状态验证故障待修，测试不需创建套接字。"""
from __future__ import annotations

from unittest import mock

from labmon import caps, collect, config, fleet, fleetops, lease, overview, records, serve
from labmon import platform as platform_api
from labmon.state import save_json
from tests.fixtures import NO_HOSTS, isolated
from tests.sizes import SmallTest


class PlatformFaultTest(SmallTest):
    def setUp(self):
        self.sd = isolated(self, lan="on", hosts_toml=NO_HOSTS)
        self.now = 1_800_000_000
        self.slots = [
            {"id": f"srv-{n}", "holder": "alice", "label": f"srv-{n}", "job": f"job-{n}",
             "pool": "pool-pub", "port": 15001 + i}
            for i, n in enumerate(("a", "b"))
        ]
        self.cfg = {"servers": self.slots, "auto_recover": True}
        fleet._save_state({s["id"]: {"fails": 3, "since": self.now - 300} for s in self.slots})
        self.cli = mock.Mock(spec=platform_api.Client)
        self.enterContext(mock.patch.dict(fleetops.SESS, {"cli": self.cli, "at": self.now}))
        self.enterContext(mock.patch.object(fleetops, "session", return_value={"logged_in": True, "state": "ok"}))
        self.enterContext(mock.patch.object(lease, "primary", return_value=True))

    def tick(self, now, start):
        fleetops.auto_recover_tick(self.cfg, hosts=[], t=now, start_fn=start, notify_fn=mock.Mock(), pace=0)

    def _save_clone(self, *, known_id=None):
        clone = {"taskName": "job-a", "cloneTaskRoleVOList": [
            {"cloneTaskHostPortDTOList": [{"hostPort": 15001, "containerPort": 22}]}
        ]}
        rec = {"clone": clone}
        if known_id is not None:
            rec["job_id"] = known_id
        save_json(fleet.state_file("boot.json"), {"srv-a": rec})

    def _job_page(self, *active):
        history = [{"id": f"past-{i}", "taskName": "job-a", "poolName": "pool-pub", "status": "stopped"}
                   for i in range(platform_api.JOB_PAGE_SIZE - len(active))]
        return platform_api.JobPage({"workManageVOList": [*active, *history], "total": 80})

    def _active_job(self, jid="job-id-a"):
        return {"id": jid, "taskName": "job-a", "poolName": "pool-pub", "status": "waiting"}

    def test_truncated_named_page_only_uses_positive_evidence(self):
        self.cfg["servers"] = self.slots[:1]
        start = mock.Mock()
        a, other = self._active_job(), self._active_job("job-id-other")
        for known_id, visible, fault, read_ids in (
            ("job-id-a", [a, other], True, ["job-id-a"]),
            (None, [a, a], True, ["job-id-a"]),
            (None, [a, self._active_job("job-id-b")], True, ["job-id-a", "job-id-b"]),
            (None, [a, other], False, ["job-id-a", "job-id-other"]),
            (None, [a, other, self._active_job("job-id-b"), self._active_job("job-id-c")], False, []),
            (None, [dict(a, id=None)], False, []),
            ("job-id-other", [a], False, ["job-id-other"]),
            ("job-id-a", [dict(a, poolName="pool-private")], False, ["job-id-a"]),
            ("job-id-a", [], False, ["job-id-a"]),
        ):
            with self.subTest(known_id=known_id, visible=visible):
                save_json(fleet.state_file("auto_recover.json"), {})
                self._save_clone(known_id=known_id)
                self.cli.reset_mock()
                self.cli.jobs.return_value = self._job_page(*visible)
                self.cli.roles.side_effect = lambda jid: [
                    {"portMap": '{"22": 15999}' if jid == "job-id-b" else '{"22": 15001}'}
                ]
                with mock.patch.object(fleetops, "log") as log:
                    self.tick(self.now, start)
                self.cli.jobs.assert_called_once_with("job-a", pool_name="pool-pub")
                self.assertEqual(self.cli.roles.call_args_list, [mock.call(jid) for jid in read_ids])
                self.assertEqual(bool(fleetops.host_fault("srv-a")), fault)
                cd = fleetops.auto_recover_state()["cooldown"]["srv-a"]
                cool = 1800 if fault else fleetops.RECOVER_ERR_COOL_S
                self.assertEqual(cd["until"], self.now + cool)
                if cool == fleetops.RECOVER_ERR_COOL_S:
                    self.assertIn("截断", cd["reason"])
                    self.assertIn("截断", log.call_args.args[0])
        start.assert_not_called()

    def test_truncated_other_port_stays_unmuted_and_is_checked_again(self):
        self.cfg.update(servers=self.slots[:1], auto_recover=False)
        self._save_clone()
        self.cli.jobs.return_value = self._job_page(self._active_job())
        self.cli.roles.return_value = [{"portMap": {"22": 15999, "8888": 15001}}]
        start = mock.Mock()
        retry_at = self.now + fleetops.RECOVER_ERR_COOL_S
        self.tick(self.now, start)
        self.assertIsNone(fleetops.host_fault("srv-a"))
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], retry_at)
        self.tick(retry_at - 1, start)
        self.cli.jobs.assert_called_once_with("job-a", pool_name="pool-pub")
        self.tick(retry_at, start)
        self.assertEqual(self.cli.jobs.call_args_list, [mock.call("job-a", pool_name="pool-pub")] * 2)
        self.assertEqual(self.cli.roles.call_args_list, [mock.call("job-id-a")] * 2)
        self.assertIsNone(fleetops.host_fault("srv-a"))
        start.assert_not_called()

    def test_truncated_roles_errors_follow_query_error_handling(self):
        self._save_clone()
        self.cli.jobs.return_value = self._job_page(self._active_job())
        for err in (platform_api.AuthError("会话已失效"), platform_api.PlatformError("查询失败"), OSError("超时")):
            with self.subTest(error=err):
                save_json(fleet.state_file("auto_recover.json"), {})
                self.cli.reset_mock()
                start = mock.Mock()

                def roles(jid):
                    self.assertTrue(fleetops._platform_busy())
                    raise err

                self.cli.roles.side_effect = roles
                with mock.patch.object(fleetops, "logout") as logout:
                    self.tick(self.now, start)
                self.cli.jobs.assert_called_once_with("job-a", pool_name="pool-pub")
                self.cli.roles.assert_called_once_with("job-id-a")
                self.assertIsNone(fleetops.host_fault("srv-a"))
                ar = fleetops.auto_recover_state()
                if isinstance(err, platform_api.AuthError):
                    logout.assert_called_once()
                    self.assertIs(logout.call_args.kwargs["expect_cli"], self.cli)
                    self.assertTrue(logout.call_args.kwargs["mark_expired"])
                    self.assertEqual(ar["warned"]["srv-a"]["kind"], "auth_lost")
                else:
                    logout.assert_not_called()
                    self.assertEqual(ar["cooldown"]["srv-a"]["until"], self.now + fleetops.RECOVER_ERR_COOL_S)
                start.assert_not_called()

    def test_complete_page_with_unattributed_active_jobs_keeps_normal_cooldown(self):
        self.cfg["servers"] = self.slots[:1]
        job, other = self._active_job(), self._active_job("job-id-other")
        for known_id, rows in ((None, [job, other]), ("job-id-other", [job])):
            with self.subTest(known_id=known_id):
                save_json(fleet.state_file("auto_recover.json"), {})
                self._save_clone(known_id=known_id)
                self.cli.reset_mock()
                self.cli.roles.return_value = []
                self.cli.jobs.return_value = platform_api.JobPage({"workManageVOList": rows, "total": len(rows)})
                start = mock.Mock()
                self.tick(self.now, start)
                self.assertIsNone(fleetops.host_fault("srv-a"))
                cd = fleetops.auto_recover_state()["cooldown"]["srv-a"]
                self.assertEqual(cd["until"], self.now + 1800)
                if known_id is None:
                    self.cli.roles.assert_not_called()
                else:
                    self.cli.roles.assert_called_once_with(known_id)
                start.assert_not_called()

    def test_read_only_marks_once_until_ssh_recovers(self):
        self.cfg["servers"] = self.slots[:1]
        self._save_clone()
        a = {"id": "job-id-a", "taskName": "job-a", "poolName": "pool-pub", "runningCount": 1}
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.cfg["auto_recover"] = enabled
                save_json(fleet.state_file("auto_recover.json"), {"skip": {"srv-a": True} if enabled else {}})
                fleet._save_state({"srv-a": {"fails": 3, "since": self.now - 300}})
                self.cli.jobs.reset_mock()
                self.cli.jobs.side_effect = [[], self._job_page(), self._job_page(a)]
                self.cli.roles.return_value = [{"portMap": {"22": 15001}}]
                start = mock.Mock()
                self.tick(self.now, start)
                self.assertIsNone(fleetops.host_fault("srv-a"))
                self.tick(self.now + 1799, start)
                self.cli.jobs.assert_called_once_with("job-a", pool_name="pool-pub")
                self.tick(self.now + 1800, start)
                retry_at = self.now + 1800 + fleetops.RECOVER_ERR_COOL_S
                self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], retry_at)
                self.assertIsNone(fleetops.host_fault("srv-a"))
                self.tick(retry_at, start)
                self.assertIsNotNone(fleetops.host_fault("srv-a"))
                self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], retry_at + 1800)
                self.tick(retry_at + 1800, start)
                self.assertEqual(self.cli.jobs.call_args_list, [mock.call("job-a", pool_name="pool-pub")] * 3)
                fleet._save_state({"srv-a": {"fails": 0, "last": retry_at + 1800}})
                self.tick(retry_at + 1801, start)
                self.assertIsNone(fleetops.host_fault("srv-a"))
                start.assert_not_called()

    def test_read_only_auth_loss_never_warns(self):
        self.cfg["servers"] = self.slots[:1]
        self._save_clone()
        start, notify = mock.Mock(), mock.Mock()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.cfg["auto_recover"] = enabled
                save_json(fleet.state_file("auto_recover.json"), {"skip": {"srv-a": True} if enabled else {}})
                self.cli.jobs.reset_mock()
                self.cli.jobs.side_effect = platform_api.AuthError("会话已失效")
                with mock.patch.object(fleetops, "session", return_value={"logged_in": False, "state": "expired"}):
                    self.assertEqual(fleetops.auto_recover_tick(self.cfg, hosts=[], t=self.now,
                                                               start_fn=start, notify_fn=notify), [])
                with mock.patch.dict(fleetops.SESS, {"cli": None}):
                    self.assertEqual(fleetops.auto_recover_tick(self.cfg, hosts=[], t=self.now,
                                                               start_fn=start, notify_fn=notify), [])
                self.cli.jobs.assert_not_called()
                with mock.patch.object(fleetops, "logout") as logout:
                    self.assertEqual(fleetops.auto_recover_tick(self.cfg, hosts=[], t=self.now,
                                                               start_fn=start, notify_fn=notify), [])
                self.cli.jobs.assert_called_once_with("job-a", pool_name="pool-pub")
                logout.assert_called_once()
                self.assertEqual(fleetops.auto_recover_state()["warned"], {})
        start.assert_not_called()
        notify.assert_not_called()

    def test_faults_take_turns_and_stopped_job_starts_at_cooldown_expiry(self):
        self.cfg["auto_recover_cool_min"] = 5
        cool_s = 5 * 60
        self._save_clone(known_id="job-id-a")
        a = {"id": "job-id-a", "taskName": "job-a", "poolName": "pool-pub", "status": "pending"}
        b = {"id": "job-id-b", "taskName": "job-b", "poolName": "pool-pub", "runningCount": 1}
        role_st = {"a": "6"}
        self.cli.roles.side_effect = lambda jid: [{"status": role_st["a"], "portMap": {"22": 15001}}] if jid == "job-id-a" else []
        self.cli.jobs.side_effect = lambda name, **kw: {"job-a": [a], "job-b": [b]}[name]
        start = mock.Mock()

        self.tick(self.now, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.roles("job-id-a")])
        self.assertEqual(fleetops.host_fault("srv-a")["src"], "auto")
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], self.now + cool_s)
        self.assertIsNone(fleetops.host_fault("srv-b"))

        self.cli.reset_mock()
        self.tick(self.now + 60, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.jobs("job-b", pool_name="pool-pub")])
        self.assertEqual(fleetops.host_fault("srv-b")["src"], "auto")

        self.cli.reset_mock()
        self.tick(self.now + cool_s - 1, start)
        self.cli.jobs.assert_not_called()
        self.cli.roles.assert_not_called()
        self.tick(self.now + cool_s, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.roles("job-id-a")])
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], self.now + 2 * cool_s)
        self.assertEqual([r["kind"] for r in records.records(host="srv-a", limit=10)], ["platform_fault"])

        a["status"] = "stopped"
        role_st["a"] = "5"
        b["runningCount"] = 0
        self.cli.reset_mock()
        self.tick(self.now + 2 * cool_s - 1, start)
        # 第二台可先巡检，第一台须等到自己的冷却到期。
        self.assertEqual(self.cli.mock_calls, [mock.call.jobs("job-b", pool_name="pool-pub")])
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-b"]["until"], self.now + 3 * cool_s - 1)
        start.assert_not_called()
        self.cli.reset_mock()
        self.tick(self.now + 2 * cool_s, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.roles("job-id-a"), mock.call.jobs("job-a", pool_name="pool-pub")])
        start.assert_called_once_with("recover", self.cfg, ids=["srv-a"], down_since=self.now - 300)

    def test_fault_query_errors_cool_down_and_stop_the_round(self):
        fleetops._mark_host_fault("srv-a", self.now - 300, self.now)
        b = {"id": "job-id-b", "taskName": "job-b", "poolName": "pool-pub", "runningCount": 1}
        self.cli.jobs.side_effect = [platform_api.PlatformError("查询失败"), [b], OSError("连接超时")]
        start = mock.Mock()
        retry_at = self.now + fleetops.RECOVER_ERR_COOL_S

        self.tick(self.now, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.jobs("job-a", pool_name="pool-pub")])
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], retry_at)

        self.cli.reset_mock()
        self.tick(self.now + 60, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.jobs("job-b", pool_name="pool-pub")])
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-b"]["until"], self.now + 60 + 30 * 60)
        self.cli.reset_mock()
        self.tick(retry_at - 1, start)
        self.cli.jobs.assert_not_called()
        self.tick(retry_at, start)
        self.assertEqual(self.cli.mock_calls, [mock.call.jobs("job-a", pool_name="pool-pub")])
        self.assertEqual(fleetops.auto_recover_state()["cooldown"]["srv-a"]["until"], retry_at + fleetops.RECOVER_ERR_COOL_S)
        self.assertEqual(fleetops.host_fault("srv-a")["src"], "auto")
        start.assert_not_called()

    def test_real_host_entry_mutes_drop_and_restores_on_ssh_recovery(self):
        h = {"id": "srv-a", "label": "srv-a", "platform_kind": "scm",
             "platform": "https://scm.example", "platform_job": "job-a",
             "ssh": "root@192.0.2.1", "worker_home": "/data/worker"}
        fleetops.set_host_fault("srv-a", True, cfg=self.cfg)
        per_host = {}
        for t in (self.now, self.now + 240):
            e = overview._host_entry(h, None, "连接超时", False, None, self.sd, t)
            self.assertEqual(caps.host_caps(h), caps.caps_of_entry(e))
            self.assertEqual(overview.health([e], {"srv-a": h}, t, probe=lambda _: True, per_host=per_host), [])
            self.assertEqual(e["platform_fault"]["src"], "manual")
        self.assertEqual(per_host, {})
        self.assert_project_snapshot_mutes_drop(h, e)
        e = overview._host_entry(h, {}, None, False, None, self.sd, self.now + 300)
        overview.health([e], {"srv-a": h}, self.now + 300, per_host=per_host)
        self.assertIsNone(fleetops.host_fault("srv-a"))
        self.assertNotIn("platform_fault", e)
        self.assertIn("恢复连接", per_host["srv-a"][0])

    def assert_project_snapshot_mutes_drop(self, h, e):
        h = {**h, "returned": None}
        cfg = {"id": "proj-a", "hosts": [h]}
        state = {"hosts": {"srv-a": {"fails": 3, "since": self.now, "down": "连接超时"}}}
        snapshot = {"hosts": [], "alerts": []}
        collect._hosts(cfg, {"srv-a": (None, "连接超时")}, False, {"hosts": [e]}, snapshot,
                       state, [], self.sd, self.now + 240)
        self.assertEqual(snapshot["alerts"], [])
        self.assertEqual(snapshot["hosts"][0]["platform_fault"], e["platform_fault"])
        self.assertFalse(snapshot["hosts"][0]["ok"])

    def test_manual_route_requires_lan_admin_and_primary(self):
        r = serve.route_of("POST", "/fleet/op/platform_fault")
        self.assertTrue(r.admin and r.lan and r.ops)
        with mock.patch.object(lease, "primary", return_value=False):
            with self.assertRaises(config.ConfigError):
                fleetops.set_host_fault("srv-a", True, cfg=self.cfg)
        self.assertIsNone(fleetops.host_fault("srv-a"))
        fleetops.set_host_fault("srv-a", True, cfg=self.cfg)
        self.assertEqual(fleetops.host_fault("srv-a")["src"], "manual")
        fleetops.set_host_fault("srv-a", False, cfg=self.cfg)
        self.assertIsNone(fleetops.host_fault("srv-a"))
