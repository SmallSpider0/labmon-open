"""热卡转移表、冻结原因覆盖与资格判定。"""
import ast
from pathlib import Path

from labmon import colab_host_guard, colab_vm_guard
from labmon.colab_pool import card_lifecycle as lifecycle, schedule
from tests import _repo_scan
from tests.sizes import SmallTest


ROOT = Path(__file__).resolve().parents[1]


def _literal(node, text):
    return isinstance(node, ast.Constant) and node.value == text


def _hold_values(tree):
    """整包检查调用、关键字、字典和下标赋值，动态原因不能静默跳过。"""
    aliases = {"freeze_card"}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and node.name == "freeze_card" and node.asname:
            aliases.add(node.asname)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in aliases:
                yield node.args[1] if len(node.args) > 1 else next(
                    kw.value for kw in node.keywords if kw.arg in ("cause", "hold_from"))
            elif name == "setdefault" and node.args and _literal(node.args[0], "hold_from"):
                yield node.args[1]
            for kw in node.keywords:
                if kw.arg == "hold_from":
                    yield kw.value
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if _literal(key, "hold_from"):
                    yield value
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Subscript) and _literal(target.slice, "hold_from"):
                    yield node.value


class Lifecycle(SmallTest):
    def test_cancel_progress_migration_and_immediate_diagnostics(self):
        from labmon.colab_pool import model, sync
        raw = dict(retry_count=24, last_error_code="guard_auth_error")
        progress = model.cancel_progress(100, {}, 0, raw)
        self.assertEqual((progress["compat_attempts"], progress["cancel_mode"]), (0, "normal"))
        self.assertIn("授权失效", sync.cancel_message(progress))
        progress.update(compat_attempts=3, cancel_mode="probe_only", cancel_protocol=1, last_step="guard_compat")
        self.assertEqual(model.cancel_progress(100, {}, 0, progress), progress)

    def test_recovery_protection_is_shared(self):
        protected = lifecycle.recovery_protected
        self.assertIs(protected, colab_host_guard.recovery_protected)
        self.assertIs(protected, colab_vm_guard.recovery_protected)
        self.assertFalse(protected({"recovery": {}}, {"recovery_keep": False}))
        for record in ({"recovery": {"phase": "handoff_pending"}}, {"recovery_keep": "attempt"}):
            self.assertTrue(protected(record))
            self.assertTrue(protected({}, record))
            self.assertTrue(protected(record, {}))

    def test_recovery_never_grants_idle_stop(self):
        for flag in ("recovery", "recovery_keep"):
            card = dict(state="warm_idle", idle_since=1, **{flag: True})
            self.assertFalse(lifecycle.transition(card, "idle_stop", policy="idle", now=5000).actions)

    def test_every_hold_has_a_recovery_path(self):
        used = set()
        for _, rel in _repo_scan.iter_files(ROOT, "labmon/colab_pool"):
            tree = _repo_scan.parse_ast(ROOT, rel)
            checked = {node for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.name == "freeze_card"
                       for node in ast.walk(fn) if isinstance(node, ast.Name) and node.id == "cause"}
            for value in _hold_values(tree):
                # 唯一受控动态写入由 freeze_card 核对登记表，原原因或字面量只需检查后者。
                if rel.endswith("/guard.py") and value in checked:
                    continue
                if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                    original, value = value.values
                    self.assertIsInstance(original, ast.Call)
                    self.assertTrue(_literal(original.args[0], "hold_from"))
                self.assertIsInstance(value, ast.Constant, f"{rel} 的冻结原因必须显式登记")
                used.add(value.value)
        self.assertEqual(used, set(lifecycle.HOLD_RULES))
        for cause, rule in lifecycle.HOLD_RULES.items():
            with self.subTest(cause=cause):
                self.assertTrue(rule.recovery_path.strip())
                self.assertIn("instance_gone", rule.allow_evidence)
                self.assertFalse(rule.allow_evidence & rule.forbidden_events)
                self.assertIn("dispatch", rule.forbidden_events)
                self.assertTrue(rule.occupies_capacity)
                self.assertFalse(rule.allow_dispatch)
                self.assertIsInstance(rule.needs_manual, bool)
                if cause not in lifecycle.CHANNEL_HOLDS:
                    self.assertIn("channel_idle", rule.forbidden_events)

    def test_prepare_cancelled_requires_both_proofs_and_only_thaws_its_own_hold(self):
        for cause, rule in lifecycle.HOLD_RULES.items():
            card = dict(state="reconcile_hold", hold_from=cause, cancel_prepare=dict(attempt_id="old"))
            event = "prepare_cancelled"
            for evidence in (dict(idle_verified=True), dict(cancel_verified=True)):
                self.assertFalse(lifecycle.transition(card, event, evidence=evidence).allowed)
            proof = dict(idle_verified=True, cancel_verified=True)
            result = lifecycle.transition(card, event, evidence=proof)
            self.assertEqual(result.allowed, event in rule.allow_evidence)
            self.assertEqual(result.state, "warm_idle" if cause == "cancel_prepare" else "reconcile_hold")
            self.assertFalse(lifecycle.transition(dict(card, result_held=True), event, evidence=proof).allowed)
            self.assertIn("cancel_prepare", card)

    def test_edges_are_pure_and_rejections_have_no_side_effects(self):
        card = dict(state="warm_idle", idle_since=10)
        result = lifecycle.transition(card, "idle_stop", policy="idle", now=40)
        self.assertTrue(result.allowed)
        self.assertEqual((result.state, result.actions), ("releasing", ("enqueue_stop",)))
        self.assertEqual(card, dict(state="warm_idle", idle_since=10))
        for state in ("launching", "start_pending", "busy", "resetting", "draining_release", "reconcile_hold"):
            with self.subTest(state=state):
                denied = lifecycle.transition(dict(card, state=state), "idle_stop", policy="idle", now=40)
                self.assertFalse(denied.allowed)
                self.assertEqual((denied.state, denied.reason, denied.actions), (state, "illegal_edge", ()))
        self.assertFalse(lifecycle.transition(card, "freeze", evidence=dict(cause="unregistered")).allowed)
        held = dict(state="reconcile_hold", hold_from="reset_timeout", reset_gen=3)
        self.assertEqual(lifecycle.transition(held, "reset_retry", evidence=dict(ready=True)).state, "resetting")
        self.assertFalse(lifecycle.transition(held, "channel_idle", evidence=dict(idle_verified=True)).allowed)

    def test_running_requires_matching_evidence_and_cannot_thaw_stop(self):
        for state, cause in (("start_pending", None), ("reconcile_hold", "start_uncertain")):
            card = dict(state=state, hold_from=cause)
            self.assertFalse(lifecycle.transition(card, "running").allowed)
            self.assertEqual(lifecycle.transition(card, "running", evidence=dict(lease_matched=True)).state, "busy")
        held = dict(state="reconcile_hold", hold_from="stop_revalidate")
        self.assertFalse(lifecycle.transition(held, "running", evidence=dict(lease_matched=True)).allowed)
        self.assertFalse(lifecycle.transition(held, "freeze", evidence=dict(cause="agent_offline"), now=42).allowed)

    def test_cancellation_proof_is_specific_to_idle_stops(self):
        card = dict(state="reconcile_hold", hold_from="stop_revalidate", release_kind="idle",
                    idle_since=1, cancelled_stop_op_id="stop-one", stop_delivered=False)
        evidence = dict(idle_verified=True)
        self.assertFalse(lifecycle.transition(card, "channel_idle", evidence=evidence).allowed)
        for state in ("releasing", "reconcile_hold"):
            base = dict(card, state=state)
            allowed = lifecycle.transition(base, "cancelled_idle", evidence=evidence)
            self.assertEqual((allowed.allowed, allowed.state, allowed.actions), (True, "warm_idle", ("clear_stop",)))
            self.assertFalse(lifecycle.transition(base, "cancelled_idle").allowed)
            for fields in (dict(stop_delivered=True), dict(stop_delivered=None), dict(cancelled_stop_op_id=None),
                           dict(stop_op_id="stop-two"), dict(release_kind="manual"), dict(slot_states=[{}]),
                           dict(result_state="pending"), dict(rescue_owner="member"), dict(release_claimed=True),
                           dict(attempt_id="active"), dict(stop_fail_count=1), dict(idle_since=None)):
                with self.subTest(state=state, fields=fields):
                    result = lifecycle.transition(dict(base, **fields), "cancelled_idle", evidence=evidence)
                    self.assertEqual((result.allowed, result.actions, result.state), (False, (), state))
        for cause in lifecycle.HOLD_RULES.keys() - {"stop_revalidate"}:
            self.assertFalse(lifecycle.transition(dict(card, hold_from=cause), "cancelled_idle", evidence=evidence).allowed)

    def test_matching_and_retention_share_hard_constraints(self):
        now = 1796000000.
        card = dict(state="warm_idle", accel="A100", born_at=now)
        job = dict(submitted_by="member", hints=dict(gpu="A100"), est_min=10)
        self.assertEqual(schedule.job_eligibility(job, card, now).outcome, "dispatchable")
        for extra, outcome, reason in (
                (dict(disk_block="low"), "releasable", "disk_block"),
                (dict(disk_block="unknown", result_state="pending"), "hold", "result"),
                (dict(rescue_owner="another"), "hold", "rescue_owner"),
                (dict(append_cancel={}), "hold", "occupied"),
                (dict(identity_conflict=True), "hold", "identity"),
                (dict(warm_agent_ready=True), "keep_idle", "await_identity"),
                (dict(accel="T4"), "releasable", "hardware"),
                (dict(born_at=now-86400), "releasable", "lifetime")):
            candidate = dict(card, **extra)
            result = schedule.job_eligibility(job, candidate, now)
            self.assertEqual((result.outcome, result.reason), (outcome, reason))
            self.assertFalse(schedule._job_matches_card(job, candidate, now))
        self.assertTrue(schedule._job_matches_card(job, dict(card, rescue_owner="member"), now))
        self.assertEqual(schedule.job_eligibility(job, card, now, queue_full=True).reason, "queue_full")
        self.assertEqual(schedule.job_eligibility(job, card, now, budget_ok=False).reason, "budget")
        self.assertEqual(schedule.job_eligibility(dict(job, eligible=False), card, now).reason, "job_ineligible")
