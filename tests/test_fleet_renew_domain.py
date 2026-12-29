"""用合成记录固定续租、配额和恢复的纯计算边界。"""

import ast
from copy import deepcopy
from functools import partial
import inspect
from types import ModuleType

from labmon.platform import job_id, unique_jobs
from labmon.domain import fleet_quota as quota, fleet_recovery as recovery, fleet_renew as renew
from tests.sizes import SmallTest


class DomainContractTest(SmallTest):
    def test_dependencies_and_globals(self):
        allowed = {"__future__", "typing", "math", "fleet_jobs", "fleet_lifecycle"}
        forbidden = {"open", "now", "time", "today", "utcnow", "getenv", "environ", "random", "lru_cache",
                     "cache", "eval", "exec", "__import__", "read_text", "write_text", "print", "log", "notice",
                     "parse_time", "fleet_host_id", "is_scm_slot", "is_fleet_worker_managed"}
        for module in (renew, recovery, quota):
            tree = ast.parse(inspect.getsource(module))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertIn(alias.name, allowed)
                elif isinstance(node, ast.ImportFrom):
                    self.assertLessEqual(node.level, 1)
                    for alias in node.names:
                        self.assertIn(node.module or alias.name, allowed)
                        self.assertNotIn(alias.name, forbidden)
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, forbidden)
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, forbidden)
            for name, value in vars(module).items():
                if not name.startswith("__"):
                    self.assertNotIsInstance(value, (list, set, dict), name)
                if isinstance(value, ModuleType):
                    self.assertIn(value.__name__.split(".")[-1], allowed)

    def test_inputs_unchanged_and_deterministic(self):
        old = dict(lease_end=1200, gentle=dict(t=30, ok=None))
        jobs = dict(running=[dict(name="甲", stop="term", pid=4)])
        guard = dict(phase="submitting", source="renew", submit_sent=True, submit_t=1.125)
        state = dict(tried={"s": guard}, retry={"s": dict(next_at=9)})
        rows = [dict(id="1", runningCount=1, gpuTotal=3)]
        args = old, jobs, state, rows, {"x"}
        before = deepcopy(args)

        def run():
            plan = renew.grace_plan(jobs, {}, "s", "h", 1200)
            return (renew.try_record(old, 1200, "gentle", 50, ok=True), renew.unmark(old, 1200, "gentle"),
                    renew.grace_result(plan, 1200, 10, sent=["甲"], keys=args[-1]),
                    recovery.submitting(state, "s", guard, None, 2, 2.125, "renew", "b", None, lambda _: 1),
                    recovery.reset_gate(state, "s", True, True, True), usage(rows))

        first = run()
        self.assertEqual(args, before)
        self.assertEqual(first, run())
        self.assertEqual(args, before)


class RenewTest(SmallTest):
    def test_lease_window_and_attempts(self):
        ar = dict(force_renew_min=30, force_warn_min=60)
        window = partial(renew.task_window, {}, "s", "h", 1, 9000, boot_rec={}, status={}, ar=ar,
                         enabled={"s": True}, generated=100, t=110, stale_s=60)
        self.assertEqual(window(8401, 9599), (9000, 86400, 1800, 3600))
        self.assertIsNone(window(8400, 9000))
        self.assertIsNone(window(9000, 9600))
        self.assertIsNone(window(None, None, status=dict(t=50)))
        self.assertIsNone(window(None, None, boot_rec=dict(needs_ka=True)))
        ar["skip"] = {"h": dict(lease_end=9000)}
        self.assertEqual(window(None, None)[2:], (0, 0))
        ar.pop("skip")
        rec = renew.try_record(None, 9000, "force", 8000)
        ar["tried"] = {"s": rec}
        self.assertEqual(window(None, None)[2:], (0, 0))
        self.assertTrue(renew.candidate_ready(ar, "s", "h", 9000, 8000, 1000))
        self.assertFalse(renew.block_attempt(ar, "s", "h", 9000)[0])
        rec["force"]["ok"] = False
        self.assertFalse(renew.candidate_ready(ar, "s", "h", 9000, 8000, 1000))
        rec["force"]["ok"] = True
        self.assertIsNone(window(None, None))

    def test_worker_boundaries_and_probes(self):
        self.assertEqual(renew.worker_end(True, 1000, 1600, True), 1000)
        self.assertEqual(renew.worker_end(True, 1000, 1601, False), 1601)
        self.assertEqual(renew.worker_end(False, 1060, 1000, True), 1000)
        self.assertEqual(renew.worker_end(False, 1061, 1000, False), 1000)
        self.assertEqual(renew.worker_end(False, 1061, 1000, True), 1061)
        self.assertTrue(renew.probe_due(1800, 0))
        self.assertFalse(renew.probe_due(1799, 0))
        self.assertEqual(renew.probe_target(21700, 0, 100, {}, {"id": "s"}), 21700)
        self.assertIsNone(renew.probe_target(21700, 0, 100, {"s": 21700}, {"id": "s"}))
        self.assertFalse(renew.session_due(0, 0))
        self.assertTrue(renew.session_due(86400, 0))
        self.assertFalse(renew.already_notified({"key": "a", "t": 1}, "a", 43201))
        self.assertTrue(renew.already_notified({"key": "a", "t": 1}, "a", 43200))

    def test_stages(self):
        decide = partial(renew.decision, is_scm=True, pid="p", logged_in=True, gentle_rec=None, force_rec=None,
                         same_warn=False, warned={}, win_s=100, drain_s=40, warn_s=60, grace_s=50, force_s=30)
        self.assertEqual(decide(30, False), (True, False, False, False, False))
        self.assertFalse(any(decide(30, True, force_rec={"ok": None})))
        self.assertEqual(decide(50, False), (False, True, True, False, False))
        self.assertEqual(decide(60, True), (False, True, False, True, False))
        self.assertTrue(decide(61, True).check_pool_drain)
        self.assertFalse(decide(50, False, win_s=49).grace_stop)
        self.assertFalse(decide(50, False, same_warn=True, warned={"kind": "auth_lost"}).warn)

    def test_aliases_blocking_and_quiet(self):
        ids = renew.blocking_ids(dict(active=True, ids=["s", "a"], extra_ids=["b"], done_at={"a": 1}))
        self.assertEqual(ids, {"s"})
        aliases = renew.pool_aliases({"hosts": ["h", "b"]}, {"h": {"fleet_server": "s"}})
        self.assertEqual(renew.draining(aliases, ids, {"b": dict(mode="drain", state="held")}), ["h"])
        self.assertEqual(renew.enabled_map({}, [("s", "h", True)]), ({"h": True, "s": True}, True))
        self.assertTrue(renew.waiting_jobs("fleet.renew_blk_jobs_fit"))
        self.assertFalse(renew.waiting_jobs("fleet.renew_blk_jobs_late"))
        self.assertFalse(renew.quiet_safe({}, {}, None, {}, {}, {"risk": True}))
        self.assertTrue(renew.quiet_safe({}, {}, "p", {}, {}, {"risk": True}))
        self.assertFalse(renew.quiet_safe({}, {}, "p", {"interrupt": ["甲"]}, {}, None))
        self.assertFalse(renew.quiet_safe({}, {}, "p", {}, {"gpu_procs": [{}]}, None))
        self.assertEqual(renew.block_reason(False, {"tried": {"h": {"ok": False}}}, "s", "h", False, {}, None),
                         "上次提交结果未确认，已自动停用待核对")
        self.assertEqual(renew.fatal({"fatal": []}, {"loss": {"s": {"fatal": ["甲"]}}}, "s"), [])

    def test_job_eta_and_period(self):
        res = dict(deadline=70, stage="deadline", state="waiting", late=[dict(name="甲", eta=110)])
        self.assertIs(renew.period_record(res, 100, 30), res)
        self.assertIsNone(renew.period_record(res, 700, 30))
        status = dict(t=10, running=[dict(name="甲", eta=90)])
        block = partial(renew.job_block, ["甲"], status, 100, res, lambda j: j["eta"])
        self.assertEqual(block().kind, "fit")
        status["running"][0]["eta"] = 100
        self.assertEqual(block().kind, "list")
        status["running"][0]["eta"] = 101
        res["interrupt"] = ["甲", "甲", "乙"]
        self.assertEqual(block(), ("late", 1, ["甲"]))

    def test_grace_merge_and_rollback(self):
        status = dict(running=[dict(name="甲"), dict(name="乙", stop="term")])
        old = dict(grace_stop={"h": dict(lease_end=1000)})
        self.assertIsNone(renew.grace_plan(status, old, "s", "h", 1000))
        plan = renew.grace_plan(status, {}, "s", "h", 1000)
        key = plan.pending[0][0]
        self.assertEqual(renew.grace_result(plan, 1000, 1, sent=[], locked=True, left=21, drain_s=20), (None, True))
        self.assertEqual(renew.grace_result(plan, 1000, 1, sent=[], locked=True, left=20, drain_s=20), (None, False))
        rec, rollback = renew.grace_result(plan, 1000, 1, sent=["乙"], keys={key})
        self.assertFalse(rollback)
        self.assertEqual(rec, dict(lease_end=1000, t=1, jobs=["乙"], sent_keys=[key], skipped=["甲"]))
        self.assertEqual(renew.grace_result(plan, 1000, 1)[0]["sent_keys"], [key])
        plan = renew.grace_plan(dict(running=[dict(name="甲")]), {}, "s", "h", 1000)
        self.assertEqual(renew.grace_result(plan, 1000, 1)[0]["jobs"], [])


def gpus(row, **kwargs):
    return quota.job_gpus(row, job_id=job_id, pos_gpus=lambda v: v if v and v > 0 else None,
                          worker_fresh=lambda host: bool(host.get("live")),
                          server_gpus=lambda **parts: 4 if parts["host"] else None, **kwargs)


def usage(rows):
    ctx = dict(by_jid={}, by_name_pool={}, plat_gpu={})
    return quota.active_usage(rows, {}, False, ctx, {}, unique_jobs=unique_jobs, job_id=job_id, is_private=lambda *_: False, gpus=gpus)


class QuotaTest(SmallTest):
    def test_sources_and_unknown(self):
        row = dict(id="j", gpuTotal=3, gpu=2)
        self.assertEqual(gpus(row, detail={"gpu": 5}), 5)
        self.assertEqual(gpus(row), 3)
        self.assertEqual(gpus({"id": "j"}, host={"live": True}, cached_gpu=6), 4)
        self.assertEqual(gpus({"id": "j"}, host={"live": True}, boot_rec={"job_id": "old"}, cached_gpu=6), 6)
        self.assertIsNone(gpus({}, default=None))
        unknown = dict(id="u", waitingCount=1)
        counted = usage([dict(row, runningCount=1, gpuTotal=8), dict(row, runningCount=1), unknown, dict(id="z", status="stopped")])
        self.assertEqual(counted, (4, {"j": 3, "u": 1}, [unknown], {"j", "u", "z"}, set()))
        ctx = dict(slots=[dict(id=x) for x in "abc"], boots={"a": {"job_id": "z"}})
        missing = quota.missing_slots(counted, {}, False, ctx, {"b": "j"}, job_id, lambda *_: False)
        self.assertEqual(list(missing), [({"id": "c"}, None, None)])

    def test_local_evidence_and_indexes(self):
        slots = [dict(id="s", job="甲", pool="p")]
        boots = {"old": dict(job_id="j"), "s": dict(job_id="j")}
        by_id, by_name = quota.slot_indexes(slots, boots, {"s"})
        self.assertEqual(by_id["j"], ("s", boots["s"]))
        self.assertEqual(by_name[("甲", "p")], "s")
        ctx = {"sts": {"s": dict(fails=0, sample={"gpus": [0]})}}
        self.assertTrue(quota.local_online(False, None, ctx, "s", lambda _: False))
        self.assertFalse(quota.local_online(True, {"health": {"state": "ok"}}, ctx, "s", lambda _: False))
        self.assertTrue(quota.local_online(True, {"health": {"state": "ok"}}, ctx, "s", lambda _: True))
        ctx.update(hosts={}, host_id_by_sid={}, plat_gpu={})
        self.assertEqual(quota.local_usage(slots[0], "j", boots["s"], ctx, {}, gpus),
                         (1, dict(id="j", taskName="甲", poolName="p")))

    def test_deduct(self):
        old = dict(old_jid="j", old_pool="p", old_gpus=3)
        calc = partial(quota.calc_deduct, replacement=old, claimed_old=set(), cfg={}, priv=True,
                       old_jid="j", old_fallback_gpus=7, job_id=job_id, is_private=lambda _, p: p == "p")
        self.assertEqual(calc({"j": 5}), (3, "j"))
        self.assertEqual(calc({"j": 2}), (2, "j"))
        self.assertEqual(calc({"j": 5}, claimed_old={"j"}), (0, None))
        self.assertEqual(calc({"j": 5}, priv=False), (0, None))
        self.assertEqual(calc({}), (0, None))
        self.assertEqual(calc({}, replacement=None), (7, "j"))
        self.assertEqual(quota.net_usage(2, 7, 3, 4), 7)


class RecoveryTest(SmallTest):
    def test_down_and_rank(self):
        ar = {k: {} for k in ("tried", "retry", "warned", "cooldown", "platform_fault", "wake", "checked", "skip")}
        ar["wake"]["a"] = 1
        ar["platform_fault"]["b"] = {"t": 10}
        slots = [dict(id=x, job=x) for x in "abc"]
        sample, health = recovery.down_sample(dict(health=dict(state="down", fails=2, since=10)), False, {}, "a")
        self.assertEqual(recovery.down_info(sample, health, {}), (False, 0, None))
        self.assertEqual(recovery.down_info(sample, health, {"allow_recover": True}), sample)
        self.assertEqual(recovery.down_candidate(slots[0], sample, ar, 60, 50), (10, []))
        self.assertEqual(recovery.down_candidate(slots[0], (True, 0, None), ar, 60, 50), (None, ["a"]))
        ranked = [recovery.rank_candidate(s, 10, ar, {"a": 20}, 60, True, {}, lambda *_: False) for s in slots]
        self.assertEqual([r[0] for r in ranked], [(20, 0, 10), (-1, 1, 10), (-1, 3, 10)])
        self.assertEqual([s["id"] for _, s, _, _ in recovery.ordered(ranked)], ["b", "c", "a"])
        ar["cooldown"]["b"] = {"until": 80}
        self.assertEqual(recovery.next_due(ar, slots, {"b"}, {}, 60, lambda *_: True), 80)
        self.assertIsNone(recovery.next_due(ar, slots, {"b"}, {}, 60, lambda *_: False))

    def test_backoff(self):
        prev = {"since": 10, "attempts": 3, "pool_attempts": 9, "first_at": 20}
        transient = partial(recovery.backoff, kind="transient", reason="合成", delays=recovery.RECOVER_RETRY_DELAYS_S)
        self.assertEqual(transient(prev, 10, 100), ((False, 0, 0, 3, 3), None))
        self.assertEqual(transient(prev, 90, 100)[0], (True, 220, 120, 1, 3))
        result, rec = recovery.backoff(prev, 10, 100, "pool_full", "合成", (17,))
        self.assertEqual(result, (True, 117, 17, 10, 1))
        self.assertEqual((rec["first_at"], rec["attempts"]), (20, 3))

    def test_submit_guard(self):
        prev = dict(phase="submitting", submit_sent=True, source="recover", submit_t=10.123)
        rec, created = recovery.submitting({}, "s", prev, None, 10, 10.987, "renew", "b", None, lambda _: 1)
        self.assertFalse(created)
        self.assertEqual(rec["submit_t"], 10.987)
        self.assertEqual(recovery.clear_guard(rec, "b", False), (True, prev))
        self.assertEqual(recovery.clear_guard(rec, "x", False), (False, rec))
        self.assertEqual(recovery.clear_guard(rec, None, True), (False, rec))
        self.assertFalse(recovery.can_clear_try(rec, False, 10.987))
        self.assertTrue(recovery.can_clear_try(rec, False, 10.988))
        self.assertFalse(recovery.can_clear_try(dict(rec, tier=2), False, 20))
        self.assertFalse(recovery.can_clear_try(rec, True, 20))
        legacy = {"tried": {"s": {"ok": False}}}
        self.assertEqual(recovery.reset_gate(legacy, "s", True, True, True), ([], None))
        self.assertFalse(recovery.defer_borrow("s", legacy, 100))
        self.assertIsNone(recovery.refused({"attempt_id": "a"}, "b", None, 20))

    def test_borrow_and_fallback(self):
        self.assertTrue(recovery.before_cutoff(None, 0))
        self.assertFalse(recovery.before_cutoff(0, 0))
        self.assertTrue(recovery.before_cutoff(0, 1))
        self.assertTrue(recovery.defer_borrow("s", {}, 100))
        self.assertFalse(recovery.defer_borrow("s", {"paused": {"s": {}}}, 100))
        tr = dict(attempt_id="a", job_name="job-a", target_pool="p", target_port=2000, target_gpus=2)
        pending = [("s", tr)]
        match = partial(recovery.fallback_index, job="job-a", jid="j", pool="p", port="2000", gpus=2)
        self.assertEqual(match(pending), 0)
        self.assertIsNone(match(pending * 2))
        self.assertIsNone(match(pending, gpus=3))
        self.assertIsNone(match(pending, port=2001))
        pending.extend([("t", dict(tr, new_job_id="j")), ("u", dict(attempt_id="b", new_job_id="k")),
                        ("v", dict(attempt_id="c", new_job_id="k"))])
        self.assertEqual(list(recovery.pending_indices(pending, [])), [0, 2])
        self.assertEqual(list(recovery.pending_indices(pending, [("x", "k", {}, "a")])), [])
