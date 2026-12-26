"""故障恢复全链路。平台和 SSH 只用内存，登记、租约、队列与 HTTP 路由走隔离实现。"""
import json
import os
import threading
from unittest.mock import patch

from labmon import fleet as F, fleetboot as FB, fleetgrab as FG, fleetops as FO
from labmon import i18n, lease, platform as P, serve, users, util
from labmon.state import save_json
from tests.fixtures import isolated, make_token, memory_request
from tests.sizes import MediumTest, SmallTest
from tests.test_fleetgrab import _clone

NOW = 1_800_000_000
ORIGIN = "pool-main"
BACKUP = "pool-spare"
TARGET = {"pool": BACKUP, "spec": "second"}
SETTINGS = {"sid": "slot-a", "enabled": True, "fallback_targets": [TARGET]}
CONFIG = """
[fleet]
platform = "https://example.invalid"
platform_user = "tester"
auto_recover = true
public_max = 8
""" + "".join(f"""
[[fleet.servers]]
id = "slot-{key}"
holder = "user-{key}"
ssh = "root@192.0.2.10"
port = {16000 + idx}
pool = "{ORIGIN}"
""" for idx, key in enumerate("ab", 1))


class _RecoveryFixture:
    def setUp(self):
        self.clock = self.enterContext(util.freeze_clock(NOW))
        self._init_board()

    def _init_board(self, config=CONFIG):
        self.hosts_file = isolated(self, lan="on", primary=True) / "hosts.toml"
        self.hosts_file.write_text(config)
        self.cfg = F.conf()
        self.slots = FB.slots(self.cfg)
        self.events = []
        self.jobs = {}
        self.refused = set()
        self.active = False
        self.rows = [
            {"poolName": pool, "poolId": pool, "host": f"192.0.2.{idx}", "specificationId": spec,
             "quantityAvailable": 4, "specificationAmount": 4, "queueNum": 0, "isSchedule": 0}
            for idx, (pool, spec) in enumerate(((ORIGIN, "first"), (BACKUP, "second"), ("pool-last", "third")), 10)]
        save_json(F.state_file("pools.json"), {"t": NOW, "pools": {
            r["poolName"]: {"id": r["poolId"], "hosts": [r["host"]], "specs": [r]} for r in self.rows}})
        save_json(F.state_file("boot.json"), {s["id"]: {
            "holder": s["holder"], "job": s["job"], "pool": ORIGIN, "job_id": "old-" + s["id"],
            "ip": self.rows[0]["host"], "clone": _clone(s["job"], s["port"], ORIGIN, gpus=1, spec="first")
        } for s in self.slots})
        F._save_state({s["id"]: {"fails": 3, "since": NOW - 300, "down": "offline"} for s in self.slots})
        self.cli = P.Client(self.cfg["platform"])
        self.cli.call = self.platform
        self.enterContext(patch.dict(FO.SESS, cli=self.cli, at=NOW, tried=True))
        self.enterContext(patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}))
        self.enterContext(patch.object(FO, "notify", lambda *args, **kwargs: None))

    def platform(self, method, path, body=None):
        if path.endswith("/addWorkTask"):
            pool = body["poolId"]
            self.events.append(("send", pool))
            if pool in self.refused:
                raise P.Refused("capacity")
            jid = f"receipt-{len(self.jobs)}"
            role = body["taskRoleAddDTOList"][0]
            self.jobs[jid] = {"id": jid, "taskName": body["taskName"], "poolName": pool,
                              "port": role["taskHostPortAddDTOList"][0]["hostPort"], "runningCount": 1}
            return {"id": jid}
        self.events.append(("read", path))
        if path.endswith("/list"):
            rows = [x for x in self.jobs.values() if not body.get("taskName") or x["taskName"] == body["taskName"]]
            return {"workManageVOList": rows, "total": len(rows)}
        if "/getWorkTaskInfo/" in path:
            jid = path.split("/")[-1]
            if jid in self.jobs:
                row = self.jobs[jid]
                ip = next(p["host"] for p in self.rows if p["poolName"] == row["poolName"])
                role = {"status": "1", "portMap": {"22": row["port"]}, "ipAddress": ip, "gpuTotal": 1}
            else:
                old = next(s for s in self.slots if "old-" + s["id"] == jid)
                role = {"status": "1" if self.active else "5", "portMap": {"22": old["port"]}}
            return {"workTaskRoleVOList": [role]}
        if path.endswith("/getResourcePool/1"):
            return self.rows
        self.fail(path)

    def ssh(self, s, *_args, **_kw):
        self.events.append(("ssh", s["id"]))
        return 0, "", ""

    def recover(self, ids=("slot-a",), **kw):
        save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "ids": ids, "servers": {},
                  "steps": [{"name": n} for n in FO.steps_of("recover", self.cfg, list(ids))]})
        FO.run_recover(self.cfg, self.cli, list(ids), pace=0, poll=0, wait_s=0, ssh_wait_s=0,
                       ssh_fn=self.ssh, probe=lambda _: ("idle", ""), forget_fn=lambda _: None,
                       down_since=NOW - 300, **kw)
        return FO.auto_recover_state()["tried"]


class RecoveryTest(_RecoveryFixture, SmallTest):
    def test_batch_submits_all_before_poll_or_ssh(self):
        with patch.object(FO._Run, "human", lambda _: self.events.append(("pause", ""))):
            state = self.recover(("slot-a", "slot-b"))
        self.assertEqual([k for k, _ in self.events[:4]], ["read", "read", "send", "send"])
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN] * 2)
        self.assertTrue(all(x["ok"] for x in state.values()), FO.op())
        self.assertEqual([x[1] for x in self.events if x[0] == "ssh"], ["slot-a", "slot-b"])
        self.assertEqual(len({r["port"] for r in self.jobs.values()}), 2)
        self.assertEqual(set(FO.op()["done_at"]), set(state))
        self.assertFalse(FO.op()["active"])

    def test_uncertain_after_send_never_retries_even_after_new_drop(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        def timeout(c):
            self.assertTrue(FO.auto_recover_state()["tried"]["slot-a"]["submit_sent"])
            self.events.append(("send", c["poolId"]))
            raise TimeoutError()
        self.cli.submit = timeout
        tr = self.recover()["slot-a"]
        self.assertEqual((tr["phase"], tr["submit_sent"]), ("uncertain", True))
        self.assertFalse(FO._mark_recover_try("slot-a", NOW + 100, NOW + 500))
        self.recover()
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN])
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"]["slot-a"]))

    def test_failed_ssh_does_not_undo_other_receipt(self):
        self.ssh = lambda s, *a, **kw: (255 if s["id"] == "slot-a" else 0, "", "")
        tr = self.recover(("slot-a", "slot-b"))
        self.assertTrue(FO._is_unresolved_submit(tr["slot-a"]), tr)
        self.assertTrue(tr["slot-b"]["ok"])
        self.assertEqual(FO.boot()["slot-b"]["job_id"], "receipt-1")
        self.assertEqual(len(self.jobs), 2)

    def test_full_then_fallback_and_idempotent_return(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        self.refused.add(ORIGIN)
        self.recover()
        self.assertIsNone(FO.op().get("error"), FO.op())
        task, = FG.load_state()["tasks"]
        self.assertFalse(task["force_ack"])
        self.assertTrue(task["continue_upgrade"])
        self.assertIsNone(task["expires_at"])
        self.assertEqual(task["targets"], [{"pool": ORIGIN, "spec": "first"}])
        self.assertEqual(task["source_job_id"], "receipt-0")
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        current = next(s for s in FB.slots(F.conf()) if s["id"] == task["sid"])
        attempt = FO._RecoverAttempt(self.slots[0], NOW - 300, False, old_id="old-slot-a",
                                     policy={"targets": [*task["targets"], TARGET], "force_ack": False}, plan={"tier": 2})
        self.assertEqual(FO._recover_upgrade(attempt, F.conf(), current, "receipt-0", NOW)["id"], task["id"])
        self.assertEqual(len(FG.load_state()["tasks"]), 1)

    def test_all_full_keeps_waiting(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        self.refused.update((ORIGIN, BACKUP))
        for delay in (15,) * 5:
            self.assertFalse(self.recover())
            view = FO.recover_view(self.cfg)
            st = view["progress"]["slot-a"]
            self.assertEqual(st["phase"], "watching")
            self.assertEqual(st["next_check_at"], view["server_time"] + delay)
            self.clock.advance(delay)
        self.assertFalse(self.jobs)

    def test_timeout_only_uses_fallback_and_keeps_live_source(self):
        self.active = True
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        FO._mark_host_fault("slot-a", NOW - 300, NOW)
        FO._cool_recover("slot-b", NOW, 600, "")
        launches = []
        def capture(kind, cfg, **kw):
            launches.append(kw)
        for t in (NOW, NOW + 14, NOW + 165):
            FO.auto_recover_tick(self.cfg, [], t=t, start_fn=capture)
        self.assertEqual(FO.next_recover_due_at(NOW + 165), NOW + 180)
        self.assertEqual(FO.recover_view(self.cfg, t=NOW + 165)["progress"]["slot-a"]["remaining_s"], 15)
        self.assertFalse(launches)
        FO.auto_recover_tick(self.cfg, [], t=NOW + 180, start_fn=capture)
        self.assertEqual(launches[0]["live_sources"], {"slot-a"})
        self.clock.advance(180)
        self.recover(live_sources=launches[0]["live_sources"])
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP])
        self.assertIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        self.assertEqual(len(FG.load_state()["tasks"]), 1, FO.op())

    def test_scheduler_and_lock(self):
        self.active = True
        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        scheduler = serve._GrabScheduler(threading.Event(), now_fn=lambda: NOW, colab_due_fn=lambda _: None)
        with FO._platform_slot():
            scheduler.step()
            self.assertFalse(self.events)
        with patch.object(FO._Run, "human") as human:
            self.assertEqual(scheduler.step(), 15)
        human.assert_called_once()
        self.assertEqual(len(self.events), 2)
        scheduler.step()
        self.assertEqual(len(self.events), 2)

    def test_admin_routes_public_ops_lease_and_errors(self):
        admin = make_token()
        for token in (make_token("reader", "user", ("read",)), make_token(scopes=("read",))):
            self.assertEqual(memory_request("/fleet/recover.json", token)[0], 403)
            self.assertEqual(memory_request("/fleet/recover/settings", token, body=SETTINGS)[0], 403)
        self.assertEqual(memory_request("/fleet/recover.json", admin, entry="public")[0], 403)
        users.set_public_ops("boss", True, "boss")
        code, _, data = memory_request("/fleet/recover/settings", admin, body=SETTINGS, entry="public")
        self.assertEqual(code, 200, data)
        policy = json.loads(data)["policies"]["slot-a"]
        self.assertEqual(policy["wait_s"], 180)
        self.assertEqual(policy["targets"], [{"pool": ORIGIN, "spec": "first"}, TARGET])
        self.assertEqual(json.loads(memory_request("/fleet/recover.json", admin)[2])["policies"]["slot-a"], policy)
        for change in ({"wait_s": True}, {"wait_s": 1801}, {"fallback_targets": [TARGET, TARGET]},
                       {"fallback_targets": [{"pool": ORIGIN}]}, {"force_ack": 1}, {"targets": []}):
            code, _, data = memory_request("/fleet/recover/settings", admin, body={**SETTINGS, **change},
                                           headers={"Accept-Language": "en"})
            self.assertEqual(code, 400)
            self.assertTrue(json.loads(data)["error"].isascii(), data)
        with patch.object(lease, "primary", return_value=False):
            self.assertEqual(memory_request("/fleet/recover/settings", admin, body=SETTINGS)[0], 409)
            self.recover()
            self.assertFalse(self.events)
        self.assertNotEqual(i18n.notice("recover_full", label="test").render("en"), i18n.notice("recover_full", label="test"))

    def test_batch_detects_terminal_and_rechecks_identity_before_sending(self):
        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        calls = []
        FO.auto_recover_tick(self.cfg, [], t=NOW, start_fn=lambda *a, **kw: calls.append(kw),
                             human=lambda: self.events.append(("pause", "")))
        self.assertEqual([k for k, _ in self.events], ["read", "pause"] * 5 + ["read"])
        call, = calls
        self.assertEqual(call["ids"], ["slot-a", "slot-b"])
        self.assertEqual(call["down_since"], dict.fromkeys(call["ids"], NOW - 300))
        boots = FO.boot()
        boots["slot-a"]["job_id"] = "other-job"
        save_json(F.state_file("boot.json"), boots)
        tr = self.recover(call["ids"])
        self.assertNotIn("slot-a", tr)
        self.assertTrue(tr["slot-b"]["ok"])
        self.assertEqual(len(self.jobs), 1)

    def test_lease_lost_between_intent_and_send(self):
        mark = FO._mark_recover_submitting
        def switch(*args, **kwargs):
            mark(*args, **kwargs)
            lease.set_marker(False, "测试切主")
        with patch.object(FO, "_mark_recover_submitting", switch):
            self.assertFalse(self.recover(("slot-a", "slot-b")))
        self.assertFalse(any(k == "send" for k, _ in self.events))

    def test_lease_lost_after_receipt_preserves_guard(self):
        submit = self.cli.submit
        def switch(c):
            receipt = submit(c)
            lease.set_marker(False, "测试切主")
            return receipt
        self.cli.submit = switch
        tr = self.recover(("slot-a", "slot-b"))
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN])
        self.assertTrue(FO._is_unresolved_submit(tr["slot-a"]))
        self.assertEqual(tr["slot-a"]["new_job_id"], "receipt-0")
        self.assertNotIn("slot-b", tr)

    def test_multi_fallback_batch_preserves_order_ports_and_explicit_ack(self):
        for sid in ("slot-a", "slot-b"):
            FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": sid, "force_ack": sid == "slot-a",
                                            "fallback_targets": [TARGET, {"pool": "pool-last", "spec": "third"}]}, "admin")
        self.refused.update((ORIGIN, BACKUP))
        self.recover(("slot-a", "slot-b"))
        self.assertEqual([p for k, p in self.events[:8] if k == "send"], [ORIGIN, BACKUP, "pool-last"] * 2)
        self.assertEqual(len({r["port"] for r in self.jobs.values()}), 2)
        view = FO.recover_view(F.conf())
        tasks = FG.view(F.conf())["tasks"]
        self.assertEqual(len(tasks), 2, FO.op())
        for task in tasks:
            self.assertEqual(task["targets"], [{"pool": ORIGIN, "spec": "first"}, TARGET])
            self.assertEqual(task["force_ack"], task["recovery"]["sid"] == "slot-a")
            progress = view["progress"][task["sid"]]
            self.assertEqual((progress["tier"], progress["followup_task_id"]), (3, task["id"]))

    def test_query_timeout_backs_off_whole_batch_and_respects_manual_op(self):
        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        def timeout(*args):
            self.events.append(("timeout", ""))
            raise P.TransientError("offline")
        self.cli.roles = timeout
        with FO._platform_slot():
            save_json(F.state_file("op.json"), {"active": True, "pid": os.getpid(), "sync_op": True,
                                                "kind": "swap", "ids": ["slot-a"]})
            self.assertTrue(FO.op()["active"])
            FO.auto_recover_tick(self.cfg, [], t=NOW)
            self.assertFalse(self.events)
        save_json(F.state_file("op.json"), {})
        for offset in (0, 15, 30):
            FO.auto_recover_tick(self.cfg, [], t=NOW + offset)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(FO.next_recover_due_at(NOW), NOW + FO.RECOVER_ERR_COOL_S)

    def test_non_capacity_refusal_and_disable_policy(self):
        FO.set_recover_policy(self.cfg, {**SETTINGS, "wait_s": 0}, "admin")
        def refuse(c):
            self.events.append(("send", c["poolId"]))
            raise P.Refused("invalid template")
        self.cli.submit = refuse
        tr = self.recover()["slot-a"]
        self.assertEqual((tr["phase"], tr["submit_sent"]), ("refused", False))
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN])
        view = FO.set_recover_policy(self.cfg, {"sid": "slot-a", "enabled": False}, "admin")
        self.assertFalse(view["policies"]["slot-a"]["enabled"])
        self.assertTrue(view["enabled"])
        self.assertNotIn("policies", FO.view()["auto_recover"])

    def test_first_inspection_batches_stopped_jobs_before_fault_marker(self):
        batches = []
        FO.auto_recover_tick(self.cfg, [], t=NOW, start_fn=lambda kind, cfg, **kw: batches.append(kw["ids"]),
                             human=lambda: self.events.append(("pause", "")))
        self.assertEqual([k for k, _ in self.events], ["read", "pause"] * 5 + ["read"])
        self.assertEqual(batches, [["slot-a", "slot-b"]])

    def test_interrupted_batch_releases_only_unsubmitted_slots(self):
        for sid in ("slot-a", "slot-b"):
            self.assertTrue(FO._mark_recover_try(sid, NOW - 300, NOW))
        FO._mark_recover_submitting("slot-a", NOW - 300, NOW)
        save_json(F.state_file("op.json"), {"active": True, "kind": "recover", "ids": ["slot-a", "slot-b"]})
        with patch.object(lease, "primary", return_value=False):
            self.assertFalse(FO.op()["active"])
            self.assertEqual(len(FO.auto_recover_state()["tried"]), 2)
        self.assertFalse(FO.op()["active"])
        tr = FO.auto_recover_state()["tried"]
        self.assertEqual(tr["slot-a"]["phase"], "uncertain")
        self.assertTrue(FO._is_unresolved_submit(tr["slot-a"]))
        self.assertNotIn("slot-b", tr)
        self.assertFalse(FO._mark_recover_try("slot-a", NOW + 900, NOW + 1200))
        self.assertTrue(FO._mark_recover_try("slot-b", NOW - 300, NOW + 1200))

    def test_missing_roles_needs_complete_inventory_without_replacement(self):
        def missing(_jid):
            raise P.PlatformError("missing", http_status=404)
        self.cli.roles = missing
        s = self.slots[0]
        self.jobs["replacement"] = {"id": "replacement", "taskName": s["job"], "poolName": ORIGIN, "runningCount": 1}
        self.assertTrue(FO._check_recover_slot(self.cli, s, self.slots, FO.boot()[s["id"]])[2])
        self.jobs.clear()
        self.assertEqual(FO._check_recover_slot(self.cli, s, self.slots, FO.boot()[s["id"]])[1:], (False, False, False))

    def test_failed_fallback_preserves_registered_pair_and_peer(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        self.refused.add(ORIGIN)
        self.ssh = lambda s, *_a, **_k: (255, "", "")
        tr = self.recover()
        sid = tr["slot-a"]["new_sid"]
        self.assertTrue(FO._is_unresolved_submit(tr["slot-a"]))
        self.assertTrue(FO._is_unresolved_submit(tr[sid]))
        self.assertEqual({s["id"] for s in FB.slots(F.conf())}, {sid, "slot-a", "slot-b"})
        self.assertEqual(FO.boot()[sid]["job_id"], "receipt-0")
        self.assertFalse(FG.load_state()["tasks"])
        FO._clear_recover_host("slot-a", online_at=NOW + 100)
        self.assertFalse(FO._mark_recover_try("slot-a", NOW + 300, NOW + 600))
        self.assertFalse(FO._mark_recover_try(sid, NOW + 300, NOW + 600))

    def test_guard_blocks_grab_and_waiting_grab_takes_precedence(self):
        task, _ = FG.create_task(self.cfg, {"mode": "migrate", "sid": "slot-a", "targets": [TARGET]},
                                 account="admin", t=NOW)
        FO._mark_host_fault("slot-a", NOW - 300, NOW)
        launched = []
        FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True, pace=0,
                             start_fn=lambda kind, cfg, **kw: launched.append((kind, kw["task_id"])))
        self.assertEqual(launched, [("grab", task["id"])])
        FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True, start_fn=lambda *_a, **_k: self.fail())
        self.assertNotIn("slot-a", FO.auto_recover_state()["tried"])
        FO._mark_recover_submitting("slot-a", NOW - 300, NOW)
        with self.assertRaises(FO._GrabSkipBusy):
            FO._grab_check_source_and_old_job(self.cfg, task, self.slots[0], now=NOW, confirmed_stopped=True,
                                              probe=FO._probe, probe_mine=FO._probe)

    def test_inventory_full_does_not_resubmit_until_capacity_returns(self):
        self.refused.add(ORIGIN)
        self.recover()
        self.rows[0]["quantityAvailable"] = 0
        self.refused.clear()
        self.clock.advance(2000)
        self.recover()
        self.assertEqual([e for e in self.events if e[0] == "send"], [("send", ORIGIN)])
        self.assertEqual(FO.recover_view(self.cfg)["progress"]["slot-a"]["phase"], "watching")
        self.rows[0]["quantityAvailable"] = 1
        self.clock.advance(60)
        self.assertTrue(self.recover()["slot-a"]["ok"])
        self.assertEqual(len(self.jobs), 1)

    def test_bilingual_failure_notification_and_unknown_sid(self):
        boots = FO.boot()
        boots["slot-a"]["clone"]["taskName"] = "changed"
        save_json(F.state_file("boot.json"), boots)
        sent = []
        with patch.object(FO, "notify", lambda messages, **kw: sent.extend(messages)):
            self.recover()
        self.assertTrue(sent)
        self.assertIn("模板", sent[0])
        self.assertIn("template", sent[0].render("en"))
        self.assertNotRegex(sent[0].render("en"), r"[一-龥]|\.\.")
        self.assertEqual(memory_request("/fleet/recover/settings", make_token(), body={**SETTINGS, "sid": "gone"})[0], 404)
        self.assertEqual(memory_request("/fleet/recover.json", None)[0], 401)


class RecoveryGuardTest(_RecoveryFixture, SmallTest):
    def test_takeover_ignores_returned_and_pending_drop(self):
        self.hosts_file.write_text(CONFIG + """
[[hosts]]
id = "retired"
ssh = "root@192.0.2.20"
platform_job = "old"
platform_pool = "pool-main"
returned = "2020-01-01 00:00"
""")
        F.edit_state("boot.json", lambda b: FO._mark_dropped(
            b, self.slots[1], {"t": NOW}, None, pending=True))
        for owner in (None, "previous", lease.ident()):
            paused = {"phase": "paused", "reason": "lease_changed", "t": NOW - 10}
            save_json(F.state_file("auto_recover.json"), {
                "lease_owner": owner, "paused": {"retired": paused, "slot-a": paused},
                "policies": {"slot-a": {"enabled": True}, "retired": {"enabled": True}},
                "retry": {"slot-b": {"kind": "pool_full"}}, "platform_fault": {"gone": {"t": NOW}}})
            cfg = F.conf()
            self.assertEqual(set(FO.recover_view(cfg)["progress"]), {"slot-a"})
            FO._check_recover_owner(NOW)
            self.assertEqual(set(FO.auto_recover_state()["paused"]), {"slot-a"})
            self.assertEqual(FO.recover_view()["progress"]["slot-a"]["reason"], "lease_changed")

    def test_unskip_confirms_only_one_slot_and_keeps_submit_guard(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        FO._mark_recover_submitting("slot-b", NOW - 300, NOW)
        for slot in self.slots:
            FO.set_skip_recover(slot["id"], True, cfg=self.cfg)
        before = FO.auto_recover_state()
        with patch.object(lease, "ident", return_value="successor"):
            FO.set_skip_recover("slot-a", False, cfg=self.cfg)
            self.assertTrue(FO._mark_recover_try("slot-a", NOW - 300, NOW))
            row = FO.recover_view(self.cfg)["progress"]["slot-b"]
            self.assertEqual((row["phase"], row["reason"]), ("paused", "lease_changed"))
            FO.set_skip_recover("slot-b", False, cfg=self.cfg)
            state = FO.auto_recover_state()
            self.assertFalse(state["paused"])
            self.assertFalse(state["skip"])
            self.assertEqual(state["policies"], before["policies"])
            self.assertEqual(state["tried"]["slot-b"], before["tried"]["slot-b"])
            self.assertFalse(FO._mark_recover_try("slot-b", NOW + 100, NOW + 500))

    def test_unfreeze_requires_explicit_boolean_and_preserves_policy(self):
        token = make_token()
        path = "/fleet/op/skip_recover"
        policy = FO.set_recover_policy(self.cfg, SETTINGS, "admin")["policies"]
        F.edit_state("auto_recover.json", lambda d: d.pop("lease_owner"))
        FO._check_recover_owner(NOW)
        for body in ({"id": "slot-a"}, {"id": "slot-a", "skip": 0}):
            self.assertEqual(memory_request(path, token, body=body)[0], 400)
        data = json.loads(memory_request("/fleet/recover.json", token)[2])
        self.assertEqual(data["progress"]["slot-a"]["reason"], "lease_changed")
        code, _, raw = memory_request(path, token, body={"id": "slot-a", "skip": False})
        self.assertEqual(code, 200)
        self.assertNotIn("slot-a", json.loads(raw)["auto_recover"]["progress"])
        self.assertEqual(FO.recover_view(self.cfg)["policies"], policy)

    def test_new_job_resets_reused_slot_only(self):
        slot = self.slots[0]
        plan = {"pool": ORIGIN, "job": slot["job"], "port": slot["port"], "nodes": [slot["ssh"]],
                "c": FO.boot()[slot["id"]]["clone"]}
        nj = {"id": "replacement", "port": slot["port"], "poolName": ORIGIN}
        self.jobs[nj["id"]] = nj
        hosts = FO._host_edits(lambda: NOW)
        grab = {"id": "grab-new", "port": slot["port"] + 10, "poolName": ORIGIN}
        self.jobs[grab["id"]] = grab
        target = {**plan, "port": grab["port"], "job": "new-job", "c": _clone("new-job", grab["port"], ORIGIN)}
        ep = FO._grab_resolve_new_endpoint(self.cli, self.cfg, target, grab, None, lambda: None)
        F.edit_state("boot.json", lambda b: b.update({ep["sid"]: {"dropped": {"t": NOW}, "job_id": "grab-old"}}))
        keys = ("paused", "skip", "platform_fault", "retry", "cooldown", "warned", "checked", "wake")
        for sid, job in ((slot["id"], nj), (ep["sid"], grab)):
            guard = {"submit_sent": True, "phase": "uncertain", "ok": False}
            detached = {sid: {**guard, "tier": 2, "target_pool": BACKUP}}
            save_json(F.state_file("auto_recover.json"), {
                **{k: {sid: {"t": NOW}, "slot-b": {"t": NOW}} for k in keys},
                "tried": {sid: guard}, "detached": detached})
            if sid == slot["id"]:
                FO._adopt(self.cli, self.cfg, "move", slot, [], plan, nj, slot["holder"], hosts, NOW, False)
            else:
                FO._grab_register_new(self.cfg, slot, target, grab, ep, hosts, False, NOW)
            self.assertEqual(FO.boot()[sid]["job_id"], job["id"])
            state = FO.auto_recover_state()
            for key in keys:
                self.assertEqual(set(state[key]), {"slot-b"}, key)
            self.assertEqual(state["tried"][sid], guard)
            self.assertEqual(state["detached"], detached)
            FO._forget_id(sid)
            state = FO.auto_recover_state()
            self.assertNotIn(sid, state["tried"])
            self.assertEqual(state["detached"], detached)

    def test_legacy_backup_freezes_once_before_new_fault(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        cold = FO.auto_recover_state()
        self.assertFalse(cold["paused"])
        FO._check_recover_owner(NOW)
        self.assertFalse(FO.auto_recover_state()["paused"])
        cold.pop("lease_owner")
        save_json(F.state_file("auto_recover.json"), cold)
        self.jobs["old"] = {"id": "old", "taskName": "previous-abcd", "poolName": BACKUP,
                            "runningCount": 1, "gpuTotal": 1}
        self.assertEqual(FO.next_recover_due_at(NOW), NOW)
        FO._mark_host_fault("slot-b", NOW - 300, NOW)
        self.recover()
        self.assertFalse(self.events)
        state = FO.auto_recover_state()
        self.assertEqual(state["lease_owner"], lease.ident())
        self.assertEqual(set(state["paused"]), {"slot-a"})
        FO._check_recover_owner(NOW + 60)
        self.assertEqual(FO.auto_recover_state()["paused"], state["paused"])

    def _sync(self):
        save_json(F.state_file("op.json"), {"kind": "sync", "active": True,
                  "steps": [{"name": n} for n in FO.steps_of("sync", self.cfg, [])]})
        with patch.object(FB, "read_pools", return_value={"pools": {}, "volumes": [], "images": {}}):
            FO.run_sync(self.cfg, self.cli, pace=0, t=NOW)
        self.assertFalse(FO.op().get("error"), FO.op())

    def _sync_stopped(self):
        self._sync()
        self.assertIn("slot-a", FO.platform_state()["stopped"], FO.op())

    def test_sync_clears_fault_but_only_manual_action_unfreezes(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        with patch.object(lease, "ident", return_value="successor"):
            FO._check_recover_owner(NOW)
            self._sync_stopped()
            FO._check_recover_owner(NOW + 15)
            state = FO.auto_recover_state()
            self.assertFalse(state["platform_fault"])
            self.assertEqual(set(state["paused"]), {"slot-a", "slot-b"})
            self.recover()
            self.assertFalse(self.jobs)
            FO.set_host_fault("slot-a", False, cfg=self.cfg)
            self.assertTrue(FO._mark_recover_try("slot-a", NOW - 300, NOW))

    def _lost_fallback(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        self.rows[0]["quantityAvailable"] = 0
        submit = self.cli.submit
        def lose_receipt(c):
            submit(c)
            raise TimeoutError()
        with patch.object(self.cli, "submit", lose_receipt):
            tr = self.recover()["slot-a"]
        self.assertTrue(tr["submit_sent"])
        self.assertFalse(tr.get("new_job_id"))
        self._sync_stopped()
        return tr

    def test_dropping_source_keeps_unconfirmed_fallback(self):
        tr = self._lost_fallback()
        FO.remove_stopped_server("slot-a", cfg=self.cfg, hosts=[], t=NOW)
        cfg = F.conf()
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(cfg)})
        FO._forget_id("slot-a")
        self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 1))
        nodes = FB.pool_nodes(cfg, BACKUP)
        self.assertTrue(nodes)
        for node in nodes:
            self.assertIn(tr["target_port"], FB.used_ports(cfg)[node])
        FO.register_unlisted_server("receipt-0", holder="user-a", client=self.cli, t=NOW,
                                    pace=0, forget_fn=lambda _: None)
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))
        self.assertFalse(FO.auto_recover_state()["detached"])

    def test_unlisted_registration_hands_over_lost_receipt(self):
        tr = self._lost_fallback()
        F.edit_state("auto_recover.json", lambda d: d["tried"].update(
            other=dict(tr, target_port=tr["target_port"] + 1)))
        FO.register_unlisted_server("receipt-0", holder="user-a", client=self.cli, t=NOW,
                                    pace=0, forget_fn=lambda _: None)
        tried = FO.auto_recover_state()["tried"]
        self.assertFalse(tried["other"].get("new_job_id"))
        self.assertEqual(tried["slot-a"].get("new_job_id"), "receipt-0")
        F.edit_state("auto_recover.json", lambda d: d["tried"].pop("other"))
        cfg = dict(F.conf(), private_pools=[ORIGIN], public_max=2)
        self.assertEqual(FG.grab_quota_usage(cfg)["public"], 1)
        self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 0))
        self.assertTrue(FG.quota_preview_for_pool(cfg, BACKUP, mode="open", sid=None, source_pool=None,
                                                  gpus=1, state=FG.load_state())["ok"])

    def test_detached_release_needs_bound_terminal_roles(self):
        self._prepare_spare_batch()
        roles = self.cli.roles
        def stopped(jid):
            return [{"status": "5"}] if jid == "receipt-0" else roles(jid)
        with patch.object(self.cli, "roles", stopped):
            tr = self.recover()["slot-a"]
        self.assertEqual(tr["new_job_id"], "receipt-0")
        self._sync_stopped()
        row = self.jobs.pop("receipt-0")
        FO.remove_stopped_server("slot-a", cfg=self.cfg, hosts=[], t=NOW)
        self.cfg = F.conf()
        node = FB.pool_nodes(self.cfg, BACKUP)[0]
        for result in (TimeoutError(), [], [{"status": "6"}], [{"status": "5"}, {"status": "1"}],
                       [{"status": "5", "portMap": {"22": tr["target_port"] + 1}}]):
            def check(jid):
                if jid != "receipt-0":
                    return roles(jid)
                if isinstance(result, Exception):
                    raise result
                return result
            with patch.object(self.cli, "roles", check):
                self._sync()
            self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
            self.assertIn(tr["target_port"], FB.used_ports(self.cfg)[node])
        with patch.object(self.cli, "roles", stopped):
            self.jobs["receipt-0"] = row
            self._sync()
            self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
            self.jobs.clear()
            self._sync()
            self._sync()
        self.assertFalse(FO.auto_recover_state()["detached"])
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 0))
        self.assertNotIn(tr["target_port"], FB.used_ports(self.cfg).get(node, set()))

    def test_terminal_receipt_releases_attached_reservation_but_keeps_guard(self):
        self._prepare_spare_batch()
        roles = self.cli.roles
        def stopped(jid):
            return [{"status": "5"}, {"status": "3"}] if jid == "receipt-0" else roles(jid)
        with patch.object(self.cli, "roles", stopped):
            tr = self.recover()["slot-a"]
            self._sync()
            self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
            self.jobs.clear()
            self._sync()
        self.assertFalse(list(FO.pending_recover_submits(self.cfg)))
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 0))
        for node in FB.pool_nodes(self.cfg, BACKUP):
            self.assertNotIn(tr["target_port"], FB.used_ports(self.cfg).get(node, set()))
        FO._clear_recover_host("slot-a", online_at=NOW + 1)
        self.assertTrue(FO._is_unresolved_submit(FO.auto_recover_state()["tried"]["slot-a"]))
        self.assertFalse(FO._mark_recover_try("slot-a", NOW + 100, NOW + 500))
        FO._forget_id("slot-a")
        self.assertFalse(FO.auto_recover_state()["detached"])

    def _legacy_registration(self, *, detached=False, mine=False):
        tr = self._lost_fallback()
        tr["target_job"] = tr.pop("job_name")
        tr.pop("attempt_id")
        tr.pop("target_gpus")
        if mine:
            self.hosts_file.write_text(CONFIG + '\n[[hosts]]\nid = "old"\nssh = "root@192.0.2.20"\n'
                                       'platform_job = "old"\nplatform_pool = "other"\nreturned = "2026-01-01 00:00"\n')
            with patch.object(FO, "person_of", return_value=("user-a", None)):
                FO.adopt_unlisted("receipt-0", "admin", client=self.cli, t=NOW, pace=0, forget_fn=lambda _: None,
                                  ssh_fn=self.ssh, clear_ovr=lambda *args, **kwargs: (True, ""))
        else:
            FO.register_unlisted_server("receipt-0", holder="user-a", client=self.cli, t=NOW,
                                        pace=0, forget_fn=lambda _: None)
        self.cfg = F.conf()
        path = F.state_file("auto_recover.json")
        save_json(path, {"detached" if detached else "tried": {"slot-a": tr}})
        before = path.read_bytes()
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 0))
        self.assertEqual(path.read_bytes(), before)
        return next(s for s in FB.slots(self.cfg) if s["pool"] == BACKUP)

    def test_legacy_registration_handed_off_before_target_removal(self):
        target = self._legacy_registration()
        self.jobs.clear()
        F._save_state({target["id"]: {"fails": 3, "since": NOW - 300, "down": "offline"}})
        F.edit_state("platform.json", lambda d: d.update(stopped=[target["id"]], stopped_evidence={
            target["id"]: {"identity_ok": True, "job_id": "receipt-0"}}))
        FO.remove_stopped_server(target["id"], cfg=self.cfg, hosts=[], t=NOW)
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))
        tr = FO.auto_recover_state()["tried"]["slot-a"]
        self.assertEqual((tr["new_sid"], tr["new_job_id"]), (target["id"], "receipt-0"))
        self.assertTrue(FO._is_unresolved_submit(tr))

    def test_sync_hands_off_legacy_registration_before_target_disappears(self):
        target = self._legacy_registration(detached=True)
        self.jobs.clear()
        with patch.object(self.cli, "roles", return_value=[{"status": "5"}]):
            self._sync()
        self.assertFalse(FO.auto_recover_state()["detached"])
        FO.C.remove_fleet_server(target["id"])
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))

    def test_tick_hands_off_only_bound_legacy_registration_on_primary(self):
        target = self._legacy_registration()
        def tick():
            FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True, pace=0)
            return FO.auto_recover_state()["tried"]["slot-a"].get("new_sid")
        with patch.object(lease, "primary", return_value=False):
            self.assertIsNone(tick())
        F.edit_state("boot.json", lambda b: b[target["id"]].update(holder="other"))
        self.assertIsNone(tick())
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 8))
        F.edit_state("boot.json", lambda b: b[target["id"]].update(holder=target["holder"]))
        self.assertEqual(tick(), target["id"])

    def test_legacy_registration_handed_off_before_returning_mine(self):
        target = self._legacy_registration(mine=True)
        FO._mark_off(FO._host_edits(lambda: NOW), target, None, NOW)
        self.assertNotIn(target["id"], {s["id"] for s in FB.slots(F.conf())})
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))

    def test_manual_return_hands_off_legacy_registration(self):
        from labmon import api
        target = self._legacy_registration(mine=True)
        api.host("return", target["id"], at=NOW)
        self.assertNotIn(target["id"], {s["id"] for s in FB.slots(F.conf())})
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))

    def test_legacy_pending_drop_hands_off_before_retry(self):
        target = self._legacy_registration()
        F.edit_state("boot.json", lambda b: FO._mark_dropped(
            b, target, {"holder": target["holder"], "t": NOW}, None, pending=True))
        self.assertTrue(FO.finish_drops())
        self.assertEqual(FG.reserved_gpus_by_class(F.conf()), (0, 0))

    def test_legacy_target_job_handoff_before_and_after_removal(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                if remove:
                    self._init_board()
                tr = self._lost_fallback()
                tr["target_job"] = tr.pop("job_name")
                attempt = tr.pop("attempt_id")
                tr.pop("target_gpus")
                F.edit_state("auto_recover.json", lambda d: d["tried"].update({"slot-a": tr}))
                if remove:
                    FO.remove_stopped_server("slot-a", cfg=self.cfg, hosts=[], t=NOW)
                cfg = dict(F.conf(), private_pools=[ORIGIN], public_max=2)
                self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 2))
                FO.register_unlisted_server("receipt-0", holder="user-a", client=self.cli, t=NOW,
                                            pace=0, forget_fn=lambda _: None)
                cfg = dict(F.conf(), private_pools=[ORIGIN], public_max=2)
                self.assertEqual(FG.grab_quota_usage(cfg)["public"], 1)
                self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 0))
                self.assertTrue(FG.quota_preview_for_pool(cfg, BACKUP, mode="open", sid=None, source_pool=None,
                                                          gpus=1, state=FG.load_state())["ok"])
                self.assertFalse(FO.auto_recover_state()["detached"])
                if not remove:
                    bound = FO.auto_recover_state()["tried"]["slot-a"]
                    self.assertEqual((bound["new_job_id"], bound["attempt_id"]), ("receipt-0", attempt))
                # 已由旧版登记，未写交接回执。仍须核实登记详情，不能仅凭同名释放。
                bucket = "detached" if remove else "tried"
                save_json(F.state_file("auto_recover.json"), {bucket: {"slot-a": tr}})
                self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 0))
                tr["target_port"] += 1
                save_json(F.state_file("auto_recover.json"), {bucket: {"slot-a": tr}})
                self.assertEqual(FG.reserved_gpus_by_class(cfg), (0, 2))

    def test_return_checks_replacement_on_second_history_page(self):
        task = self._live_fallback()
        self.active = False
        s = self.slots[0]
        rows = [{"id": str(i), "taskName": s["job"], "poolName": ORIGIN, "runningCount": 0}
                for i in range(51)]
        rows[-1].update(runningCount=1, port=s["port"])
        self.jobs["50"] = rows[-1]
        pages = []
        def history(task_name, *, pool_name, page_num=1, page_size=P.JOB_PAGE_SIZE):
            pages.append(page_num)
            start = (page_num - 1) * page_size
            return P.JobPage({"workManageVOList": rows[start:start + page_size], "total": 51}, page_num, page_size)
        with patch.object(self.cli, "jobs", history):
            self.assertFalse(FO._retire_recovery_origin(F.conf(), self.cli, task, NOW))
            rows[-1]["runningCount"] = 0
            self.assertTrue(FO._retire_recovery_origin(F.conf(), self.cli, task, NOW))
        self.assertEqual(pages, [1, 2, 1, 2])
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(F.conf())})

    def test_original_missing_queue_fetches_detail_once_per_batch(self):
        detail = dict(self.rows[0], quantityAvailable=3)
        self.rows[0].pop("queueNum")
        with patch.object(self.cli, "specs", return_value=[detail]) as specs:
            self.recover(("slot-a", "slot-b"))
        specs.assert_called_once_with(ORIGIN)
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN, ORIGIN])

    def _prepare_stopped_origin(self):
        self._single_origin()
        self.rows[0]["quantityAvailable"] = 0
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")

    def _origin_roles(self, error):
        roles = self.cli.roles
        def lookup(jid):
            if jid != "old-slot-a":
                return roles(jid)
            if error is not None:
                raise error
            return []
        return patch.object(self.cli, "roles", side_effect=lookup)

    def _resume_origin(self):
        started = []
        self.rows[0]["quantityAvailable"] = 1
        self.clock.advance(120)
        FO.auto_grab_tick(F.conf(), [], client=self.cli, pace=0, start_fn=lambda *a, **kw: started.append(kw))
        self.assertEqual([x["target_pool"] for x in started], [ORIGIN])
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP])

    def test_first_origin_lookup_failure_preserves_success_and_receipt(self):
        for error in (TimeoutError("timeout"), P.AuthError("expired"), P.PlatformError("unavailable")):
            with self.subTest(error=error):
                self._init_board()
                self._prepare_stopped_origin()
                with self._origin_roles(error):
                    tr = self.recover()["slot-a"]
                self.assertEqual((tr["phase"], tr["ok"], tr["new_job_id"]), ("succeeded", True, "receipt-0"))
                self.assertFalse(FO.op().get("error"), FO.op())
                task, = FG.load_state()["tasks"]
                self.assertEqual((task["id"], task["source_job_id"]), (tr["followup_task_id"], tr["new_job_id"]))
                self.assertIn("slot-a", {slot["id"] for slot in FB.slots(F.conf())})
                self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 1)
                self.assertEqual(FO.SESS["cli"] is None, isinstance(error, P.AuthError))
                if isinstance(error, P.AuthError):
                    self.assertEqual(FO._probe_state()["lost_why"], str(error))
                with patch.dict(FO.SESS, cli=self.cli, at=NOW):
                    self._resume_origin()
                self.assertNotIn("slot-a", {slot["id"] for slot in FB.slots(F.conf())})
                self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 0)

    def test_stopped_origin_continues_finish_history_before_return_quota(self):
        self._check_origin_history(251)

    def test_missing_origin_roles_use_complete_history(self):
        for error in (P.PlatformError("missing", http_status=404), None):
            for count in (1, 251):
                with self.subTest(error=error, count=count):
                    self._init_board()
                    with self._origin_roles(error) as roles:
                        self._check_origin_history(count)
                    self.assertEqual(sum(c.args == ("old-slot-a",) for c in roles.call_args_list), 1 if count == 1 else 2)

    def test_missing_origin_roles_block_conflict_and_replacement(self):
        task = self._live_fallback()
        s = self.slots[0]
        row = {"id": "old-slot-a", "taskName": s["job"], "poolName": ORIGIN, "runningCount": 0}
        self.jobs[row["id"]] = dict(row, status="5", taskStatus="UNKNOWN")
        with self._origin_roles(None):
            self.assertFalse(FO._retire_recovery_origin(F.conf(), self.cli, task, NOW))
            self.jobs[row["id"]] = row
            self.jobs["other"] = dict(row, id="other", runningCount=1, port=s["port"])
            self.assertFalse(FO._retire_recovery_origin(F.conf(), self.cli, task, NOW))
            self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 1)

    def _check_origin_history(self, count):
        self._prepare_stopped_origin()
        s = self.slots[0]
        rows = [{"id": str(i), "taskName": s["job"], "poolName": ORIGIN, "runningCount": 0}
                for i in range(count)]
        rows[-1]["id"] = "old-slot-a"
        pages = []
        jobs = self.cli.jobs
        def history(task_name="", *, pool_name="", page_num=1, page_size=P.JOB_PAGE_SIZE):
            if task_name != s["job"]:
                return jobs(task_name, pool_name=pool_name, page_num=page_num, page_size=page_size)
            pages.append(page_num)
            start = (page_num - 1) * page_size
            return P.JobPage({"workManageVOList": rows[start:start + page_size], "total": len(rows)}, page_num, page_size)
        with patch.object(self.cli, "jobs", history):
            self.recover()
            self.assertEqual(pages, [1] if count == 1 else [1, 2, 3, 4, 5])
            self.assertFalse(FO.op().get("error"), FO.op())
            task, = FG.load_state()["tasks"]
            rec = task["recovery"]
            self.assertFalse(rec["live_source"])
            self.assertEqual(rec["original_job_id"], "old-slot-a")
            self.assertEqual(rec["original_source"], FG.source_identity(s))
            if count > 1:
                self.assertIn("slot-a", FO.auto_recover_state()["origin_checks"])
                self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 1)
                self._resume_origin()
                self.assertEqual(pages[5:], [1, 6])
        self.assertFalse(FO.auto_recover_state()["origin_checks"])
        self.assertNotIn("slot-a", {slot["id"] for slot in FB.slots(F.conf())})
        self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 0)

    def test_return_resumes_long_history_and_checks_replacement(self):
        self._live_fallback()
        self.active = False
        s = self.slots[0]
        rows = [{"id": str(i), "taskName": s["job"] + "-other", "poolName": ORIGIN, "runningCount": 0}
                for i in range(251)]
        rows[-1].update(taskName=s["job"], runningCount=1, port=s["port"])
        self.jobs["250"] = rows[-1]
        pages, started = [], []
        def history(task_name="", *, pool_name="", page_num=1, page_size=P.JOB_PAGE_SIZE):
            pages[-1].append(page_num)
            start = (page_num - 1) * page_size
            return P.JobPage({"workManageVOList": rows[start:start + page_size], "total": len(rows)}, page_num, page_size)
        def tick():
            pages.append([])
            self.clock.advance(120)
            FO.auto_grab_tick(F.conf(), [], client=self.cli, pace=0, start_fn=lambda *a, **kw: started.append(kw))
            self.assertLessEqual(len(pages[-1]), 5)
        with patch.object(self.cli, "jobs", history):
            tick()
            tick()
            self.assertIn(6, pages[-1])
            self.assertFalse(started)
            self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 1)
            rows[-1]["runningCount"] = 0
            tick()
            rows[0] = dict(rows[-1], id="replacement", runningCount=1)
            self.jobs["replacement"] = rows[0]
            tick()
            self.assertFalse(started)
            self.assertEqual(pages[-1][0], 1)
            rows[0]["runningCount"] = 0
            tick()
            tick()
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 0)
        self.assertEqual([x["target_pool"] for x in started], [ORIGIN])

    def test_filled_specs_upgrade_for_multi_and_original_keeps_batch_charge(self):
        for original, queue, left in ((False, 1, 4), (True, 1, 4), (False, 0, 2), (True, 0, 1), (False, 0, 3), (True, 0, 2)):
            with self.subTest(original=original, queue=queue, left=left):
                self._init_board(BACKUP.join(CONFIG.rsplit(ORIGIN, 1)) if original else CONFIG)
                b = self.slots[1]
                need = 1 if original else 2
                c = _clone(b["job"], b["port"], b["pool"], gpus=need, spec="second" if original else "first")
                F.edit_state("boot.json", lambda d: d["slot-b"].update(pool=b["pool"], clone=c))
                FO.set_recover_policy(self.cfg, SETTINGS, "admin")
                if not original:
                    FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": "slot-b"}, "admin")
                self.rows[0]["quantityAvailable"] = 0
                detail = dict(self.rows[1], quantityAvailable=left, queueNum=queue)
                self.rows[1].pop("queueNum")
                with patch.object(self.cli, "specs", return_value=[detail]) as specs:
                    self.recover(("slot-a", "slot-b"))
                specs.assert_called_once_with(BACKUP)
                expected = 2 if queue == 0 and left >= need + 1 else 1
                self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP] * expected, FO.op())

    def _prepare_spare_batch(self):
        for s in self.slots:
            FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": s["id"]}, "admin")
        self.rows[0]["quantityAvailable"] = 0

    def test_single_fallback_rechecks_incomplete_shared_original_pool(self):
        for age in (FB.GRAB_SPEC_TTL - 1, FB.GRAB_SPEC_TTL):
            with self.subTest(age=age):
                self._init_board(BACKUP.join(CONFIG.rsplit(ORIGIN, 1)))
                b = self.slots[1]
                clone = _clone(b["job"], b["port"], BACKUP, gpus=1, spec="second")
                F.edit_state("boot.json", lambda d: d["slot-b"].update(pool=BACKUP, clone=clone))
                detail = dict(self.rows[0], specificationId="spare", quantityAvailable=1)
                self.rows.append(detail.copy())
                FB.merge_pool_rows(self.rows, NOW)
                FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": "slot-b",
                                                "fallback_targets": [{"pool": ORIGIN, "spec": "spare"}]}, "admin")
                self.rows[0]["quantityAvailable"] = self.rows[1]["quantityAvailable"] = 0
                self.rows[-1].pop("queueNum")
                self.clock.set(NOW + age)
                with patch.object(self.cli, "specs", return_value=[self.rows[0], detail]) as specs:
                    self.recover(("slot-a", "slot-b"))
                checked_at = FB.pools_info()["pools"][ORIGIN]["specs_at"]
                if age == FB.GRAB_SPEC_TTL:
                    specs.assert_called_once_with(ORIGIN)
                    self.assertEqual(checked_at, NOW + age)
                else:
                    specs.assert_not_called()
                    self.assertEqual(checked_at, NOW)
                self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN], FO.op())

    def test_fallback_probe_tracks_pool_separately_from_unknown_job(self):
        self._prepare_spare_batch()
        self.jobs["outside"] = {"id": "outside", "taskName": "other", "poolName": ORIGIN,
                                "runningCount": 1, "port": 16111}
        detail = dict(self.rows[1])
        self.rows[1].pop("queueNum")
        self.clock.advance(FB.GRAB_SPEC_TTL)
        with patch.object(self.cli, "specs", return_value=[detail]) as specs:
            self.recover(("slot-a", "slot-b"))
        specs.assert_called_once_with(BACKUP)
        self.assertEqual(FG.load_state()["pool_probed_at"], {BACKUP: NOW + FB.GRAB_SPEC_TTL})
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP, BACKUP])

    def test_cached_spec_without_id_charges_last_gpu_once(self):
        self._prepare_spare_batch()
        self.rows[1].pop("specificationId")
        self.rows[1]["quantityAvailable"] = 1
        with patch.object(self.cli, "specs", side_effect=AssertionError) as specs:
            self.recover(("slot-a", "slot-b"))
        specs.assert_not_called()
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP])
        self.assertEqual(FO.auto_recover_state()["retry"]["slot-b"]["kind"], "pool_full")

    def test_cold_backup_with_policy_only_freezes_on_takeover(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        cold = FO.auto_recover_state()
        self.assertEqual(cold["lease_owner"], lease.ident())
        self.assertTrue(FO._mark_recover_try("slot-a", NOW - 300, NOW))
        FO._mark_recover_submitting("slot-a", NOW - 300, NOW)
        save_json(F.state_file("auto_recover.json"), cold)
        alerts = []
        with patch.object(lease, "ident", return_value="successor"):
            for _ in range(2):
                FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True,
                                     notify_fn=lambda ms, **kw: alerts.extend(ms))
                self.assertFalse(FO._mark_recover_try("slot-a", NOW - 300, NOW))
            self.assertFalse(self.recover())
            self.assertFalse(self.events)
            self.assertEqual(len(alerts), 1)
            self.assertTrue(alerts[0].render("en").isascii())
            for data in (FO.view()["auto_recover"], FO.recover_view(self.cfg)):
                row = data["progress"]["slot-a"]
                self.assertEqual((row["phase"], row["reason"]), ("paused", "lease_changed"))
                self.assertNotIn("lease_owner", data)
            FO.set_recover_policy(self.cfg, SETTINGS, "admin")
            self.assertTrue(FO._mark_recover_try("slot-a", NOW - 300, NOW))

    def test_switch_keeps_unresolved_intent_after_manual_reset(self):
        FO._mark_recover_try("slot-a", NOW - 300, NOW)
        FO._mark_recover_submitting("slot-a", NOW - 300, NOW)
        with patch.object(lease, "ident", return_value="successor"):
            FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True)
            self.assertIn("slot-a", FO.auto_recover_state()["paused"])
            FO._reset_recover_gate("slot-a", clear_fault=True)
            self.assertFalse(FO._mark_recover_try("slot-a", NOW + 10, NOW + 500))
            self.assertTrue(FO.auto_recover_state()["tried"]["slot-a"]["submit_sent"])

    def test_waiting_grab_checks_owner_before_claim(self):
        task, _ = FG.create_task(self.cfg, {"mode": "migrate", "sid": "slot-a", "targets": [TARGET]},
                                 account="admin", t=NOW)
        with patch.object(lease, "ident", return_value="successor"):
            FO._try_grab_before_recover(self.cfg, self.slots[0], task, self.cli, NOW,
                                        start_fn=lambda *a, **kw: self.fail())
        self.assertEqual(FG.load_state()["tasks"][0]["status"], "paused")
        self.assertFalse(self.events)

    def _single_origin(self):
        self.hosts_file.write_text(CONFIG.rsplit("[[fleet.servers]]", 1)[0].replace(
            "public_max = 8", f'private_pools = ["{ORIGIN}"]\nprivate_max = 1\npublic_max = 1'))
        self.cfg = F.conf()

    def _live_fallback(self):
        self._single_origin()
        self.active = True
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        FO._mark_host_fault("slot-a", NOW - 300, NOW)
        self.assertTrue(self.recover(live_sources={"slot-a"})["slot-a"]["ok"], FO.op())
        task, = FG.load_state()["tasks"]
        return task

    def test_return_paces_only_between_origin_requests_and_pools(self):
        self.active = True
        ids = [s["id"] for s in self.slots]
        for sid in ids:
            FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": sid}, "admin")
            FO._mark_host_fault(sid, NOW - 300, NOW)
        self.recover(ids, live_sources=set(ids))
        self.assertEqual(len(FG.load_state()["tasks"]), 2, FO.op())
        self.events.clear()
        self.clock.advance(120)
        FO.auto_grab_tick(F.conf(), [], client=self.cli, human=lambda: self.events.append(("pause", "")),
                          start_fn=lambda *a, **kw: self.fail())
        self.assertEqual([k for k, _ in self.events], ["read", "pause", "read", "pause", "read"])
        self.assertEqual({path.split("/")[-1] for _, path in self.events[:3:2]}, {"old-" + sid for sid in ids})
        self.assertTrue(self.events[-1][1].endswith("/getResourcePool/1"))

    def test_return_lookup_error_does_not_trip_manual_grab(self):
        for error in (TimeoutError, P.TransientError, P.PlatformError, OSError, P.Refused):
            with self.subTest(error=error):
                self._init_board()
                task = self._live_fallback()
                self.hosts_file.write_text(self.hosts_file.read_text().replace("_max = 1", "_max = 2"))
                manual, _ = FG.create_task(F.conf(), {"mode": "open", "holder": "user-c", "targets": [TARGET],
                                                      "priority": 51}, t=NOW)
                FG.edit_state(lambda d: d.update(error_streak=FG.MAX_ERR_STREAK - 1))
                self.clock.advance(120)
                started = []
                with self._origin_roles(error("lookup")) as roles, patch.object(FO, "log") as log:
                    FO.auto_grab_tick(F.conf(), [], client=self.cli, pace=0,
                                      start_fn=lambda *a, **kw: started.append(kw["task_id"]))
                roles.assert_any_call("old-slot-a")
                self.assertEqual(started, [manual["id"]])
                state = FG.load_state()
                self.assertEqual(state["error_streak"], 0)
                self.assertEqual({x["id"]: x["status"] for x in state["tasks"]},
                                 {task["id"]: "waiting", manual["id"]: "running"})
                self.assertIn("slot-a", str(log.call_args_list))

    def test_return_auth_error_invalidates_session(self):
        self._live_fallback()
        self.clock.advance(120)
        with self._origin_roles(P.AuthError("expired")), patch.object(self.cli, "pools") as pools:
            FO.auto_grab_tick(F.conf(), [], client=self.cli, pace=0)
        pools.assert_not_called()
        self.assertIsNone(FO.SESS["cli"])
        self.assertEqual(FG.load_state()["last_check"]["result"], "auth_failed")

    def test_legacy_return_requires_bound_origin_before_cleanup(self):
        self._live_fallback()
        def legacy(d):
            recovery = d["tasks"][0]["recovery"]
            del recovery["original_job_id"], recovery["original_source"]
        FG.edit_state(legacy)
        self.active = False
        F.edit_state("boot.json", lambda d: d["slot-a"].update(holder="other"))
        self.clock.advance(120)
        with patch.object(FO, "log") as log, patch.object(self.cli, "roles") as roles:
            FO.auto_grab_tick(F.conf(), [], client=self.cli, human=lambda: self.fail(), start_fn=lambda *a, **kw: self.fail())
        roles.assert_not_called()
        self.assertIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        F.edit_state("boot.json", lambda d: d["slot-a"].update(holder=self.slots[0]["holder"]))
        with patch.object(self.cli, "roles", wraps=self.cli.roles) as roles:
            self._resume_origin()
        roles.assert_called_once_with("old-slot-a")
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        self.assertIn("slot-a", str(log.call_args_list))

    def test_return_rechecks_lease_after_callback_and_rolls_back(self):
        task = self._live_fallback()
        self.active = False
        mark = FG.mark_submitting
        def switch(*args, **kw):
            result = mark(*args, **kw)
            lease.set_marker(False, "模拟失租")
            return result
        save_json(F.state_file("op.json"), {"kind": "grab", "servers": {}, "steps": []})
        with patch.object(FG, "mark_submitting", side_effect=switch) as sent:
            FO.run_grab(F.conf(), self.cli, task["id"], confirmed_stopped=True, pace=0, wait_s=0,
                        pool_rows=self.rows, pool_specs=self.rows[:1], t=NOW)
        sent.assert_called_once()
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP])
        self.assertFalse(FO.op()["servers"][task["sid"]]["submit_sent"])
        task, = FG.load_state()["tasks"]
        self.assertFalse((task.get("attempt") or {}).get("submit_sent"))
        self.assertNotIn(task["status"], ("submitting", "needs_reconcile"))

    def test_unresolved_fallback_reserves_across_batches(self):
        self.cfg.update(private_pools=[ORIGIN], public_max=1)
        for s in self.slots:
            FO.set_recover_policy(self.cfg, {**SETTINGS, "sid": s["id"]}, "admin")
        self.rows[0]["quantityAvailable"] = 0
        with patch.object(self.cli, "submit", side_effect=TimeoutError()) as submit:
            tr = self.recover()["slot-a"]
            self.assertEqual(tr["target_pool"], BACKUP)
            self.assertEqual(tr["target_gpus"], 1)
            self.assertIn(tr["attempt_id"], tr["job_name"])
            self.assertTrue(tr["submit_sent"])
            self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
            nodes = FB.pool_nodes(self.cfg, BACKUP)
            port, _ = FB.pick_port(self.cfg, nodes, FB.used_ports(self.cfg), prefer=tr["target_port"], tcp=None)
            self.assertNotEqual(port, tr["target_port"])
            self.recover(("slot-b",))
            submit.assert_called_once()
        self.assertEqual(FO.auto_recover_state()["retry"]["slot-b"]["kind"], "pool_full")
        tr["new_job_id"] = "pending"
        save_json(F.state_file("auto_recover.json"), {"tried": {"slot-a": tr, "copy": tr}})
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg, active_job_ids={"pending"}), (0, 0))
        F.edit_state("boot.json", lambda b: b.update(adopted={"job_id": "pending"}))
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 1))
        self.cfg["servers"].append(dict(self.slots[0], id="adopted", pool=BACKUP, job=tr["job_name"],
                                        ssh=nodes[0], port=tr["target_port"]))
        self.assertEqual(FG.reserved_gpus_by_class(self.cfg), (0, 0))
        self.assertEqual(FG.grab_quota_usage(self.cfg)["public"], 1)
        self.assertIn(tr["target_port"], FB.used_ports(self.cfg)[nodes[0]])

    def test_return_cleans_terminal_origin_before_quota(self):
        self._live_fallback()
        started = []
        def tick():
            self.clock.advance(120)
            FO.auto_grab_tick(F.conf(), [], client=self.cli, pace=0, start_fn=lambda *a, **kw: started.append(kw))
        tick()
        self.assertFalse(started)
        self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 1)
        self.active = False
        self.jobs["replacement"] = {"id": "replacement", "taskName": self.slots[0]["job"], "poolName": ORIGIN,
                                    "runningCount": 1, "port": self.slots[0]["port"]}
        tick()
        self.assertFalse(started)
        self.assertIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        self.jobs.pop("replacement")
        tick()
        self.assertNotIn("slot-a", {s["id"] for s in FB.slots(F.conf())})
        self.assertEqual(FG.grab_quota_usage(F.conf())["private"], 0)
        self.assertEqual([s["target_pool"] for s in started], [ORIGIN], FG.load_state())

    def test_job_refusal_only_cools_one_candidate(self):
        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        roles = self.cli.roles
        def refused(jid):
            if jid == "old-slot-b":
                raise P.Refused("denied")
            return roles(jid)
        self.cli.roles = refused
        batches = []
        FO.auto_recover_tick(self.cfg, [], t=NOW, pace=0, start_fn=lambda *a, **kw: batches.append(kw["ids"]))
        self.assertEqual(batches, [["slot-a"]])
        self.assertEqual(set(FO.auto_recover_state()["cooldown"]), {"slot-b"})

    def test_first_round_full_skips_queue_and_uses_spare(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        self.rows[0].update(quantityAvailable=0, isSchedule=1)
        self.assertFalse(self.recover(), FO.op())
        self.assertEqual([v for k, v in self.events if k == "send"], [BACKUP])
        self.assertEqual(len(FG.load_state()["tasks"]), 1)

    def test_accepted_queue_is_not_a_refusal(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        with patch.object(self.cli, "roles", return_value=[{"status": "6", "portMap": {"22": self.slots[0]["port"]}}]):
            tr = self.recover()["slot-a"]
        self.assertTrue(FO._is_unresolved_submit(tr))
        self.assertEqual(tr["new_job_id"], "receipt-0")
        self.recover()
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN])

    def test_live_source_missing_from_list_still_occupies_quota(self):
        FO.set_recover_policy(self.cfg, SETTINGS, "admin")
        FO._mark_host_fault("slot-a", NOW - 300, NOW)
        self.cfg["public_max"] = 1
        self.assertFalse(self.recover(live_sources={"slot-a"}))
        self.assertFalse(self.jobs)
        self.assertEqual(FO.auto_recover_state()["retry"]["slot-a"]["kind"], "pool_full")

    def test_first_round_accounts_for_external_job_and_batch_capacity(self):
        self.cfg["public_max"] = 2
        self.jobs["outside"] = {"id": "outside", "taskName": "other", "poolName": ORIGIN,
                                "runningCount": 1, "gpuTotal": 2}
        self.recover()
        self.assertFalse(any(k == "send" for k, _ in self.events))
        self.jobs.clear()
        self.rows[0].update(quantityAvailable=1)
        self.recover(("slot-a", "slot-b"))
        self.assertEqual([v for k, v in self.events if k == "send"], [ORIGIN])
        self.assertEqual(FO.auto_recover_state()["retry"]["slot-b"]["kind"], "pool_full")

    def test_orphan_preflight_recovered_without_op(self):
        FO._mark_recover_try("slot-a", NOW - 300, NOW)
        FO._mark_recover_try("slot-b", NOW - 300, NOW)
        FO._mark_recover_submitting("slot-b", NOW - 300, NOW)
        with FO._platform_slot():
            save_json(F.state_file("op.json"), {"active": True, "kind": "recover", "pid": os.getpid(),
                                                "sync_op": True, "ids": ["slot-a"]})
            FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True)
            self.assertIn("slot-a", FO.auto_recover_state()["tried"])
        save_json(F.state_file("op.json"), {})
        self.assertEqual(FO.next_recover_due_at(NOW), NOW)
        FO.auto_recover_tick(self.cfg, [], t=NOW, fast_only=True)
        self.assertEqual(set(FO.auto_recover_state()["tried"]), {"slot-b"})
        self.assertTrue(FO._mark_recover_try("slot-a", NOW - 300, NOW))

    def test_new_server_is_busy_until_its_own_completion(self):
        with FO._platform_slot():
            save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "pid": os.getpid(),
                      "sync_op": True, "ids": ["slot-a", "slot-b"], "extra_ids": ["new", "done"],
                      "done_at": {"slot-a": NOW, "done": NOW}})
            self.assertEqual(FO.busy(), {"slot-b": "recover", "new": "recover"})
            FO._mark_op_done_host("new", NOW)
            self.assertEqual(FO.busy(), {"slot-b": "recover"})


class RecoveryThreadTest(_RecoveryFixture, MediumTest):
    def test_start_reserves_batch_while_first_ssh_waits(self):
        entered, release = threading.Event(), threading.Event()
        def ssh(*args, **kw):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return self.ssh(*args, **kw)

        def launch(kind, cfg, **kw):
            FO.start(kind, cfg, pace=0, wait_s=0, ssh_wait_s=0, ssh_fn=ssh, forget_fn=lambda _: None,
                     probe=lambda _: ("idle", ""), **kw)

        for s in self.slots:
            FO._mark_host_fault(s["id"], NOW - 300, NOW)
        FO.auto_recover_tick(self.cfg, [], t=NOW, pace=0, start_fn=launch)
        try:
            self.assertTrue(entered.wait(3), FO.op())
            self.assertTrue(FO.op()["active"])
            self.assertEqual(len(self.jobs), 2)
            tried = FO.auto_recover_state()["tried"]
            self.assertEqual(tried["slot-a"]["phase"], "restoring")
            self.assertEqual(tried["slot-b"]["phase"], "submitted")
            with self.assertRaises(FO.TransientBusyError):
                FO.start("sync", self.cfg)
            with self.assertRaises(FG.GrabError):
                FO.set_recover_policy(self.cfg, SETTINGS, "admin")
            FO.auto_recover_tick(self.cfg, [], t=NOW + 30, start_fn=lambda *a, **kw: self.fail())
        finally:
            release.set()
            for worker in threading.enumerate():
                if worker.name == "fleet-recover":
                    worker.join(3)
        self.assertFalse(FO.op()["active"])
        self.assertEqual(set(FO.op()["done_at"]), {"slot-a", "slot-b"})
        self.assertTrue(all(x["ok"] for x in FO.auto_recover_state()["tried"].values()))
