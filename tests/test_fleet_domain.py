"""用合成快照固定平台作业、交接与续租恢复的判定边界。"""

from copy import deepcopy
from types import MappingProxyType, ModuleType
from unittest.mock import patch

from labmon import fleetops as FO
from labmon.domain import fleet_jobs as jobs, fleet_lifecycle as life
from tests.sizes import SmallTest


class FleetJobStatusTest(SmallTest):
    def test_status_and_counts(self):
        self.assertEqual(jobs._all_raw_statuses(dict(status=0, taskStatus=" 1 ")), ["0", "1"])
        self.assertEqual(jobs._all_raw_statuses(dict(status=True, taskStatus=" ")), [])
        for key in ("runningCount", "waitingCount", "pendingCount", "queueCount", "startingCount", "creatingCount"):
            self.assertTrue(jobs._job_active({key: "1"}), key)
        row = dict(status="stopped", taskStatus="running")
        self.assertTrue(jobs._job_active(row))
        self.assertFalse(jobs._row_confirmed_stopped(row))

    def test_confirmed_stopped(self):
        for row in (dict(status="stopped"), dict(status=5), dict(runningCount="0")):
            self.assertTrue(jobs._row_confirmed_stopped(row))
        for row in (dict(waitingCount=0), dict(runningCount=False), dict(runningCount=0, pendingCount="?"),
                    dict(status=5, taskStatus="?", runningCount=0)):
            self.assertFalse(jobs._row_confirmed_stopped(row))
        with self.assertRaises(ValueError):
            jobs._row_confirmed_stopped(dict(runningCount="?"))

    def test_roles(self):
        self.assertEqual(jobs._roles_state([]), ("unknown", False))
        self.assertEqual(jobs._roles_state([dict(status="stopped")]), ("unknown", True))
        self.assertEqual(jobs._roles_state([dict(status=5), {}]), ("unknown", False))
        self.assertEqual(jobs._roles_state([dict(status=x) for x in (2, 3, 4, 5)]), ("terminal", False))
        for code in (0, 1, 6):
            roles = [dict(status="?"), dict(status=code)]
            self.assertEqual(jobs._roles_state(roles), ("active", False))
            self.assertEqual(jobs._roles_running(roles), code == 1)

    def test_failure_priority(self):
        roles = [dict(status=2), dict(status=3, remark="合成错误")]
        self.assertIsNone(jobs._job_failed(dict(status=1), roles))
        self.assertEqual(jobs._job_failed({}, roles), "平台新作业进入失败终态（失败）：合成错误")
        self.assertEqual(jobs._job_failed({}, roles[:1]), "平台新作业未进入运行态（已结束），请到平台查看作业日志")
        self.assertEqual(jobs._fail_detail(dict(errorMsg=" " + "错" * 251, remark="后")), "错" * 250 + "…")
        self.assertEqual(jobs._fail_detail(dict(errorMsg=" ", message="")), "")


class FleetJobParsingTest(SmallTest):
    def test_job_json(self):
        raw = r'{"a":["0": "a\"b", "1": 2,],}'
        self.assertEqual(jobs.parse_jobjson(raw), {"a": ['a"b', 2]})
        self.assertEqual(jobs.parse_jobjson('{"a":"[0]: x, y"}'), {"a": "[0]: x, y"})
        with self.assertRaises(ValueError):
            jobs.parse_jobjson("{")

    def test_gpu_parser(self):
        roles = [dict(gpuTotal="2"), dict(gpuTotal=1)]
        self.assertEqual(jobs.roles_gpu_total(roles, pos_gpus=lambda _: 4), 8)
        self.assertEqual(FO._roles_gpu_total(roles), 3)
        self.assertEqual(FO.from_detail(dict(workTaskRoleVOList=roles))["gpu"], 3)
        self.assertEqual(FO.from_detail(dict(workTaskRoleVOList=roles[:1]))["gpu"], "2")
        for bad in ({}, dict(gpuTotal=True), dict(gpuTotal=0)):
            self.assertIsNone(FO._roles_gpu_total(roles + [bad]))
            self.assertNotIn("gpu", FO.from_detail(dict(workTaskRoleVOList=roles + [bad])))

    def test_synthetic_row(self):
        roles = [dict(status=6, gpuTotal="2", createTime="早")]
        row = FO._synthetic_row_from_roles(dict(job="作业", pool="池"), "7", roles, dict(created="晚"))
        self.assertEqual(list(row.items()), [
            ("id", "7"), ("taskName", "作业"), ("poolName", "池"), ("runningCount", 0),
            ("waitingCount", 1), ("createTime", "早"), ("status", "6"), ("gpuTotal", 2),
        ])

    def test_ports_and_identity(self):
        for port in (22, "22"):
            role = dict(cloneTaskHostPortDTOList=[dict(containerPort=port, hostPort=10022)])
            self.assertEqual(jobs._clone_ssh_port(dict(cloneTaskRoleVOList=[role])), "10022")
        for pm in ({22: 10022}, '{"22":10022}', "{"):
            out = FO.from_detail(dict(workTaskRoleVOList=[dict(portMap=pm)]))
            self.assertEqual(out.get("ports"), None if pm == "{" else {"22": "10022"})
        self.assertTrue(jobs._is_unique_attempt_job("job-7", 7))
        self.assertFalse(jobs._is_unique_attempt_job("job-17", 7))
        self.assertTrue(jobs._is_capacity_refusal("库存不足"))
        for err in ("权限", "配额", "Quota"):
            self.assertFalse(jobs._is_capacity_refusal(err + " insufficient capacity"))

    def test_stopped_evidence(self):
        plat = dict(t=500, stopped=["s"])
        with patch.object(FO, "boot") as read:
            for kw in (dict(after=501), dict(down_since=801), dict(require_evidence=True)):
                self.assertEqual(FO.job_stopped("s", plat=plat, **kw), (False, None))
            read.assert_not_called()
            read.return_value = {}
            self.assertEqual(FO.job_stopped("s", plat=plat, after=500, down_since=800), (True, 500))
            read.assert_called_once_with()
        boots = {"s": dict(job_id=7, t=501)}
        self.assertEqual(FO.job_stopped("s", plat=plat, boots=boots), (False, None))
        for jid, identity, expected in (("7", True, True), (8, True, False), (7, False, False)):
            plat["stopped_evidence"] = {"s": dict(identity_ok=identity, job_id=jid)}
            self.assertEqual(FO.job_stopped("s", plat=plat, boots=boots), (expected, 500 if expected else None))


class FleetHandoffTest(SmallTest):
    def test_window(self):
        op = dict(kind="swap", done_at={"s": 1000}, error="批次失败", ended=1200)
        for offset, ok in ((-61, False), (-60, True), (239.999, True), (240, False)):
            hit, skip = life.current_grace(op, ["s"], 1000 + offset, 1000, {})
            self.assertFalse(skip)
            self.assertEqual(bool(hit), ok)
            if hit:
                self.assertEqual((hit["since"], hit["phase"], hit["allow_recover"]), (1000, "handoff", False))
        self.assertEqual(life.current_grace(op, ["s"], 1200, 1001, {}), (None, False))
        self.assertEqual(life.current_grace(dict(op, kind="sync"), ["s"], 1200, None, {}), (None, False))

    def test_interrupted(self):
        for flags, allow in (({}, True), (dict(submit_sent=True), False), (dict(up=True), False)):
            op = dict(kind="renew", extra_ids=["s"], ended=900, error="中断", servers={"s": dict(flags, stop_sent=True)})
            hit, skip = life.current_grace(op, ["h", "s"], 1000, None, {})
            self.assertEqual((hit["phase"], hit["allow_recover"], skip), ("interrupted", allow, False))
        self.assertEqual(FO.op_view("move", admin=False, label_override="详情"), dict(kind="maint", label="维护中"))
        self.assertEqual(FO.op_view("renew", admin=False), dict(kind="renew", label="续租中"))

    def test_snapshot_order(self):
        op = dict(kind="swap", ids=["s"], ended=900)
        with patch.object(FO.F, "state_file") as path, patch.object(FO, "cached_json") as archive, patch.object(FO.R, "state") as renew:
            self.assertEqual(FO.host_op_grace("s", now=1000, cur_op=op)["kind"], "swap")
            path.assert_not_called()
            archive.assert_not_called()
            renew.assert_not_called()
            archive.return_value = {"s": dict(since=900, until=1100)}
            self.assertEqual(FO.host_op_grace("s", now=1000, cur_op={}), archive.return_value["s"])
            renew.assert_not_called()
            op["servers"] = {"s": dict(no_handoff=True)}
            renew.return_value = dict(done={"s": dict(t=950)})
            self.assertEqual(FO.host_op_grace("s", now=1000, cur_op=op)["since"], 950)
            archive.assert_called_once()
            renew.assert_called_once_with()

    def test_last_ok(self):
        hosts = {"h": dict(health=dict(last_ok=20))}
        health = {"h": dict(last_ok=10)}
        fleet = {"s": dict(sample=dict(t=30))}
        self.assertEqual(life.host_last_ok("s", "h", True, hosts, fleet, health), 20)
        self.assertEqual(life.host_last_ok("s", "h", False, hosts, fleet, health), 30)
        for bad in (False, True, 0, -1, float("nan"), float("inf"), "2026-01-01"):
            hosts["h"]["health"]["last_ok"] = bad
            self.assertEqual(life.host_last_ok("s", "h", True, hosts, fleet, health), 10)
            self.assertIsNone(life.host_last_ok("s", "h", True, hosts, fleet, None))


class FleetRenewRecoveryTest(SmallTest):
    def test_period_and_attempts(self):
        self.assertTrue(life._same_period(1000, 1599.999))
        self.assertFalse(life._same_period(1000, 1600))
        self.assertTrue(life._same_down(dict(since=1000), 1059.999))
        self.assertFalse(life._same_down(dict(since=1000), 1060))
        for key in ("s", "h"):
            self.assertTrue(life._renew_skipped(dict(skip={key: dict(lease_end="1000")}), "s", "h", 1000))
        for mode in ("gentle", "force"):
            for result in (True, False, None):
                rec = dict(ok=result)
                ar = dict(tried={"s": {"lease_end": 1000, mode: rec}})
                self.assertEqual(life._tried_mode(ar, "s", 1000, mode), rec)
                self.assertIsNone(life._tried_mode(ar, "s", 1600, mode))

    def test_load_and_overrides(self):
        sample = dict(cpu_quota=10, mem_limit=10, mem_real=3)
        self.assertFalse(life._fleet_low_load(sample, {}))
        self.assertTrue(life._fleet_low_load(dict(sample, mem_anon=2), {}))
        self.assertFalse(life._fleet_low_load(dict(sample, mem_anon=2, cpu_real=3), {}))
        pools = {"p": dict(auto_renew=False)}
        self.assertEqual(life.renew_enabled({}, "p", pools, dict(auto_renew=True)), (True, "p"))
        self.assertEqual(life.renew_enabled({}, "p", pools, None), (False, "p"))
        self.assertEqual(life.renew_enabled({}, "p", {}, None), (True, "p"))
        self.assertEqual(life.renew_enabled(dict(pool_auto_renew=False), "p", {}, None), (False, "p"))
        self.assertEqual(life.renew_enabled({}, None, {}, dict(auto_renew=True)), (False, None))
        self.assertEqual(life.renew_enabled(dict(auto_renew=True), None, {}, dict(auto_renew=False)), (False, None))
        self.assertEqual(life.renew_enabled(dict(auto_renew=True), None, {}, None), (True, None))

    def test_pending_jobs(self):
        term = dict(name="a", project="p", stop="term", pid=7, t0=123.6)
        for t in ("2026-01-01", True, float("nan"), float("inf")):
            file = dict(term, name="b", stop="file:end", t0=t)
            rows = [term, file, dict(name="c", stop="boundary")]
            self.assertEqual(life._pending_grace_jobs(rows, {"p/a:7:124"}), ([("p/b:7:", file)], ["c"]))

    def test_submit_gate(self):
        pre = dict(phase="preflight", submit_sent=False)
        self.assertTrue(life._unsent_preflight(pre))
        self.assertFalse(life._is_submit_hard_tripped(pre))
        self.assertTrue(life._is_submit_hard_tripped(dict(ok=False)))
        tr = dict(ok=False, submit_sent=True, tier=2, target_pool="p")
        self.assertTrue(life._is_unresolved_submit(tr))
        self.assertFalse(life._is_unresolved_submit(dict(tr, ok=True)))
        self.assertTrue(life._pending_fallback(tr))
        self.assertFalse(life._pending_fallback(dict(tr, new_sid="s", new_job_id="7")))


class FleetSessionSummaryTest(SmallTest):
    def summary(self, **changes):
        args = dict(now=1000, logged_in=False, at=None, until=None, ps={}, rl={}, auto_relogin=True,
                    lead_h=24, cool_min=30, mem_manual_out=False, max_attempts=4)
        return life.session_summary(**(args | changes))

    def test_expiry(self):
        self.assertEqual(self.summary()["state"], "none")
        lost = self.summary(ps=dict(lost_at=900, lost_why="失效"))
        self.assertEqual((lost["state"], lost["lost_why"]), ("expired", "失效"))
        for until, expected in ((1600, "expired"), (1601, "expiring"), (1900, "expiring"), (1901, "ok")):
            result = self.summary(logged_in=True, at=100, until=until, mem_manual_out=True)
            self.assertEqual(result["state"], expected)
            self.assertFalse(result["manual_logout"])

    def test_relogin_priority(self):
        bo = dict(attempts=4, next_retry_at=1200.7, at=999, last_error="重试")
        rl = dict(tripped=True, cooldown_until=1001, manual_logout=True, backoff=bo)
        self.assertEqual(self.summary(rl=rl)["relogin_state"], "tripped")
        rl["tripped"] = False
        self.assertEqual(self.summary(rl=rl)["relogin_state"], "cooldown")
        rl["cooldown_until"] = 1000
        self.assertEqual(self.summary(rl=rl)["relogin_state"], "manual_logout")
        rl["manual_logout"] = False
        result = self.summary(rl=rl, ps=dict(token="合成", cli=object()))
        self.assertEqual(result["relogin_state"], "backoff")
        self.assertEqual(result["backoff"], dict(bo, next_retry_at=1201, max_attempts=4))
        self.assertTrue({"token", "cli"}.isdisjoint(result))
        self.assertEqual(self.summary(rl=rl, auto_relogin=False)["relogin_state"], "off")
        self.assertEqual(self.summary()["relogin_state"], "ok")


class FleetDomainContractTest(SmallTest):
    def test_inputs_unchanged(self):
        row = dict(runningCount=0, status=3)
        roles = [dict(status=3, remark="合成错误")]
        op = dict(kind="swap", ids=["s"], ended=900)
        before = deepcopy((row, roles, op))
        for _ in range(2):
            self.assertEqual(jobs._job_failed(row, roles), "平台新作业进入失败终态（失败），请到平台查看作业日志")
            self.assertEqual(life.current_grace(op, ["s"], 1000, None, {})[0]["since"], 900)
        self.assertEqual((row, roles, op), before)

    def test_exports(self):
        for module, names in ((jobs, ("parse_jobjson", "_ACTIVE_COUNT_KEYS", "_job_active", "_job_failed", "drop_pending")),
                              (life, ("_busy_ids", "_tried_mode", "_same_period", "_is_unresolved_submit"))):
            for name in names:
                self.assertIs(getattr(FO, name), getattr(module, name))
        self.assertEqual(FO.OP_GRACE_S, 240)
        self.assertIsInstance(jobs._ROLE_STATUS_NAMES, MappingProxyType)

    def test_globals(self):
        for module in (jobs, life):
            for key, value in vars(module).items():
                if key.startswith("__"):
                    continue
                self.assertNotIsInstance(value, (dict, list, set), key)
                if isinstance(value, ModuleType):
                    self.assertIn(value.__name__, {"json", "math", "re"})
                self.assertFalse(getattr(value, "__module__", "").startswith("labmon.") and
                                 value.__module__ != module.__name__, key)
