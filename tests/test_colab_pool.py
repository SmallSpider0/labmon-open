"""Issue #1169：统一 Colab 池模型、SQLite Schema v5、任意多成员权限、Drive 按人摘要、CU 守恒拆账与 0 VM 原生队列单测。"""
from __future__ import annotations

import datetime
import http.client
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from labmon import records
from labmon import agent as AG
from labmon import backup as BK
from labmon import caps as CP
from labmon import colabpool as CLP
from labmon import collect as CL
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import overview as OV
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import serve as S
from labmon import service as SV
from labmon import store as DB
from labmon import users as U
from labmon import waits as WT
from labmon.state import load_json, save_json, state_dir, write_atomic
from tests.fixtures import join_colab_pool
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

T0 = 1_795_000_000.0


def _ident(name: str, role: str = "user") -> U.Ident:
    scopes = frozenset({"read", "project", "admin"} if role == "admin" else {"read", "project"})
    return U.Ident(name, role, scopes, "token", f"tok-{name}")


def _http_json(port: int, method: str, path: str, payload: dict | None = None, *, token: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = {"Authorization": f"Bearer {token}"}
    body = None
    if method != "GET":
        hdrs["Content-Type"] = "application/json"
        body = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def _seed_accounts_and_projects(tc) -> None:
    tc.tmp = fixtures.isolated(tc, reset_overview=True)
    fixtures.add_account("boss", "admin", t=T0)
    for nm in ("alice", "bob", "carol", "dave", "eve", "frank"):
        fixtures.add_account(nm, "user", t=T0)
    write_atomic(CF.hosts_file(), '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\nusers = ["alice", "bob"]\n')
    PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n', owner="alice")
    PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "项目 B"\n', owner="bob")


class MonthlyResetTest(MediumTest):
    sub = {"grant_day": 31, "monthly_cu": 100, "expiry_mode": "monthly"}

    def setUp(self):
        fixtures.isolated(self, reset_overview=True)
        self.t = datetime.datetime(2028, 2, 29).timestamp()
        self.owner = "fixture0"
        fixtures.add_account(self.owner, "admin", t=self.t)

    def test_default_subscription_and_validation(self):
        token = fixtures.make_token(self.owner, "admin", ("read", "project"))
        path = "/api/ephemeral/colab"
        for mode, field in (("90d", "monthly_cu"), (None, "expiry_mode"), ("invalid", "expiry_mode")):
            patch = {"grant_day": 31, "expiry_mode": mode}
            code, _, data = fixtures.memory_request(path, token, body={"subscription": patch})
            self.assertEqual(code, 400)
            self.assertIn(field, json.loads(data)["error"])
        code, _, data = fixtures.memory_request(path, token, body={"subscription": {"grant_day": 31}})
        self.assertEqual(code, 200)
        sub = json.loads(data)["colab"]["subscription"]
        self.assertEqual(sub, {"grant_day": 31, "monthly_cu": None, "start_date": None})
        self.assertEqual(EP.get_colab(self.owner)["subscription"], sub)

    def test_legacy_subscription_reset(self):
        ps = {"subscription": {"grant_day": 31, "monthly_cu": 100}, "balance": 90}
        self.assertTrue(EP.apply_monthly_reset(ps, 180, 1, self.t - 3600, self.t))
        self.assertEqual(ps["monthly_reset_date"], "2028-02-29")

    def test_subscription_http_patch(self):
        token = fixtures.make_token(self.owner, "admin", ("read", "project"))
        path = "/api/ephemeral/colab"
        for patch in (self.sub, {"monthly_cu": 150}):
            code, _, data = fixtures.memory_request(path, token, body={"subscription": patch})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(data)["colab"]["subscription"]["expiry_mode"], "monthly")
        code, _, data = fixtures.memory_request(path, token, body={"subscription": {"expiry_mode": None}})
        self.assertEqual(code, 400)
        self.assertIn("expiry_mode", json.loads(data)["error"])
        code, _, data = fixtures.memory_request(path, token)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["subscription"], dict(self.sub, monthly_cu=150, start_date=None))

    def test_owner_subscription_patch_and_projection(self):
        EP.save_colab(self.owner, {"subscription": self.sub, "balance": 90}, t=self.t)
        for patch in ({"monthly_cu": 120}, {"grant_day": 31, "monthly_cu": 120}):
            got = EP.save_colab(self.owner, {"subscription": patch}, t=self.t + 1)
            self.assertEqual(got["subscription"]["expiry_mode"], "monthly")
        with self.assertRaisesRegex(EP.EphemeralError, "expiry_mode") as caught:
            EP.save_colab(self.owner, {"subscription": {"expiry_mode": "invalid"}}, t=self.t + 2)
        self.assertEqual(caught.exception.code, 400)
        who = _ident(self.owner)
        pool = CLP.get_pool(CLP.colab_pool_id(self.owner), for_viewer=who)
        self.assertEqual(pool["provider_state"]["subscription"], got["subscription"])
        view = CLP.overview_pools_for_user(who, snap={"generated": self.t + 3})[0]
        self.assertEqual(view["subscription"], got["subscription"])
        self.assertEqual(view["next_lot"]["exp_date"], "2028-03-31")
        back = EP.save_colab(self.owner, {"subscription": {"expiry_mode": "90d"}}, t=self.t + 4)
        expected = dict(self.sub, expiry_mode="90d", monthly_cu=120, start_date=None)
        self.assertEqual(back["subscription"], expected)
        self.assertEqual(EP.get_colab(self.owner)["subscription"], expected)
        for patch in ({"grant_day": 15}, {"monthly_cu": 150}, {"start_date": "2028-02-15"}):
            EP.save_colab(self.owner, {"subscription": patch}, t=self.t + 5)
            expected.update(patch)
            self.assertEqual(EP.get_colab(self.owner)["subscription"], expected)

    def test_reset_rebases_fifo_once_and_logs(self):
        EP.save_colab(self.owner, {"subscription": self.sub, "balance": 200, "rate": 1}, t=self.t - 60)
        for offset in (0, 0, 1):
            EP.save_colab(self.owner, {"balance": 100}, t=self.t + offset)
        ps = CLP.get_provider_state(self.owner)
        self.assertEqual(ps["ledger"]["lots"], [{"cu": 100, "t": self.t, "pre": False}])
        self.assertEqual(ps["balance_updated"], self.t + 1)
        pid = CLP.colab_pool_id(self.owner)
        self.assertEqual(CLP.cu_ledger(pid, who=_ident(self.owner))["rows"], [])
        for offset, bal in enumerate((99, 98, 50), 2):
            EP.save_colab(self.owner, {"balance": bal}, t=self.t + offset)
        self.assertEqual(CLP.cu_ledger(pid, who=_ident(self.owner))["by_kind"]["external"], 50)
        events = records.records(q="按月重置")
        self.assertEqual([(e["kind"], e.get("host")) for e in events], [("pool", pid)])

    def test_start_date_and_new_period(self):
        sub = dict(self.sub, start_date="2028-03-31")
        EP.save_colab(self.owner, {"subscription": sub, "balance": 200}, t=self.t - 60)
        EP.save_colab(self.owner, {"balance": 90}, t=self.t)
        for month, day in ((3, 31), (4, 30)):
            t = datetime.datetime(2028, month, day).timestamp()
            EP.save_colab(self.owner, {"balance": 180}, t=t - 60)
            EP.save_colab(self.owner, {"balance": 0}, t=t)
            self.assertEqual(CLP.get_provider_state(self.owner)["ledger"]["lots"], [])
        self.assertEqual(len(records.records(q="按月重置")), 2)
        ledger = CLP.cu_ledger(CLP.colab_pool_id(self.owner), who=_ident(self.owner))
        self.assertEqual(ledger["by_kind"]["external"], 110)

    def test_reset_boundaries(self):
        for i, (days, mode, old, new, rate, expected, has_mcu) in enumerate((
            (3, "monthly", 180, 90, 1, 0, True),
            (4, "monthly", 180, 90, 1, 90, True),
            (1, "monthly", 180, 101, 1, 79, True),
            (1, "monthly", 100, 80, 18, 20, True),
            (1, "monthly", 100, 99, 0, 1, True),
            (1, "monthly", 100, 90, 0, 10, True),
            (1, "monthly", 100, 70, 10, 30, True),
            (1, "monthly", 90, 100, 0, 0, True),
            (1, "monthly", 180, 90, 1, 90, False),
            (1, "90d", 180, 90, 1, 90, True),
            (1, None, 180, 90, 1, 90, True),
        )):
            with self.subTest(i=i):
                owner = f"sample{i}"
                fixtures.add_account(owner, "user", t=self.t)
                t = self.t + days * 86400
                sub = dict(self.sub, expiry_mode=mode, monthly_cu=100 if has_mcu else None) if mode else None
                EP.save_colab(owner, {"subscription": sub, "balance": old, "rate": rate}, t=t - 3600)
                EP.save_colab(owner, {"balance": new, "rate": 0}, t=t)
                ledger = CLP.cu_ledger(CLP.colab_pool_id(owner), who=_ident(owner))
                self.assertEqual(ledger["by_kind"]["external"], expected)
                self.assertEqual("monthly_reset_date" in CLP.get_provider_state(owner), i == 0)


class ProviderCommitTest(MediumTest):
    pid = "colab:pool1"

    def setUp(self):
        fixtures.isolated(self)
        self.beat(1)

    def beat(self, seq, *, pid=None, boot="a", **fields):
        body = dict(sessions=[], sample_id=f"{boot}-{seq}", sample_seq=seq, boot_id=boot,
                    observed_at=T0 + seq, inflight_ops=["launch"] if seq == 3 else [])
        return AG.provider_record_heartbeat(pid or self.pid, {**body, **fields}, provider_id="p", t=T0 + seq)

    def race(self, first, second):
        """阻塞首次原子替换。另一池须先完成，同池第二次写须看到首次提交。"""
        paused, resume, entered = threading.Event(), threading.Event(), threading.Event()
        path = AG._provider_state_file(self.pid)

        def save(target, value):
            if target == path and not paused.is_set():
                paused.set()
                self.assertTrue(resume.wait(5))
            save_json(target, value)

        def overlap():
            entered.set()
            return self.beat(second)

        with mock.patch.object(AG, "save_json", save), ThreadPoolExecutor(max_workers=3) as pool:
            early = pool.submit(self.beat, first)
            try:
                self.assertTrue(paused.wait(3))
                late = pool.submit(overlap)
                self.assertTrue(entered.wait(3))
                other = pool.submit(self.beat, 1, pid="colab:pool2")
                self.assertEqual(other.result(timeout=3)["snapshot_seq"], 1)
            finally:
                resume.set()
            records = early.result(), late.result()
        current = AG.provider_status(self.pid, t=T0 + 4, strict_read=True)
        self.assertEqual((current["sample_seq"], current["inflight_ops"]), (3, ["launch"]))
        self.assertEqual(current["snapshot_seq"], records[1]["snapshot_seq"])
        return records

    def test_late_sample_cannot_replace_newer_inflight(self):
        new, late = self.race(3, 2)
        self.assertTrue(late["stale_sample"])
        self.assertEqual((new["snapshot_seq"], late["snapshot_seq"]), (2, 2))

    def test_concurrent_replay_counts_once(self):
        new, replay = self.race(3, 3)
        self.assertTrue(replay["duplicate_sample"])
        self.assertEqual((new["snapshot_seq"], replay["snapshot_seq"]), (2, 2))

    def test_online_refresh_cannot_replace_new_sample(self):
        replay, new = self.race(1, 3)
        self.assertTrue(replay["duplicate_sample"])
        self.assertEqual((replay["snapshot_seq"], new["snapshot_seq"]), (1, 2))

    def test_distinct_samples_advance_snapshot_once_each(self):
        old, new = self.race(2, 3)
        self.assertEqual((old["snapshot_seq"], new["snapshot_seq"]), (2, 3))

    def test_unconfirmed_sample_cannot_erase_inflight(self):
        self.beat(3)
        missing = self.beat(4, sample_id=None)
        self.assertEqual((missing["sample_seq"], missing["inflight_ops"]), (3, ["launch"]))
        failed = self.beat(5, sessions_ok=False, sessions_complete=False)
        self.assertEqual((failed["snapshot_seq"], failed["inflight_ops"]), (2, ["launch"]))
        pending = self.beat(6, reconciled=False, inflight_ops=["stop"])
        self.assertEqual(set(pending["inflight_ops"]), {"launch", "stop"})
        self.assertEqual(self.beat(7)["inflight_ops"], [])

    def test_restart_resets_clock_and_rejects_retired_boot(self):
        self.beat(3)
        fresh = self.beat(1, boot="b", observed_at=T0 - 60, inflight_ops=["stop"])
        self.assertEqual((fresh["sample_seq"], fresh["snapshot_seq"]), (1, 3))
        late = self.beat(4)
        self.assertTrue(late["stale_sample"])
        self.assertEqual((late["boot_id"], late["inflight_ops"]), ("b", ["stop"]))
        self.assertEqual(self.beat(2, boot="b")["snapshot_seq"], 4)


class ProviderEpochTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        self.owner = "pool1"
        self.pid = CLP.ensure_pool(self.owner, t=T0)["pool_id"]
        self.name = "labmon-pool-pool1-test"
        self.live = [dict(name=self.name, endpoint="ep-demo", accel="T4")]
        self.register()

    def register(self):
        token, info = AG.issue_provider_token(self.pid, self.owner, t=T0)
        self.token = token
        self.provider = AG.auth_provider({"Authorization": "Bearer " + token}, t=T0).provider_id
        self.epoch = info.get("provider_epoch")

    def beat(self, seq, sessions, *, provider=None, **extra):
        body = dict(sample_id=f"s-{seq}", sample_seq=seq, observed_at=T0+seq,
                    boot_id="boot", reconciled=True, sessions=sessions)
        return CLP.handle_provider_heartbeat(self.pid, {**body, **extra}, provider_id=provider or self.provider, t=T0+seq)

    def grab(self):
        return CLP.get_provider_state(self.owner)["grab"]

    def test_reissued_first_two_snapshots_and_late_empty(self):
        from tests.test_colab_host import _seed_created_card
        self.beat(1, self.live)
        _seed_created_card(self.pid, self.name, t=T0)
        for seq in range(2, 9):
            self.beat(seq, self.live)
        self.beat(9, [])
        self.assertGreaterEqual(self.grab()["last_consumed_snapshot_seq"], 9)
        old, epoch = self.provider, self.epoch
        self.assertTrue(AG.revoke_provider_token(self.pid, t=T0+10))
        AG.clear_provider(self.pid)
        self.register()
        first = self.beat(1, self.live)
        self.assertTrue(first["reconcile_accepted"])
        self.assertFalse(self.grab()["warm_cards"][self.name].get("missing_count"))
        self.assertGreater(first["provider_epoch"], epoch)
        self.assertEqual(self.grab()["last_consumed_snapshot_seq"], 1)
        second = self.beat(2, [], provider_epoch=self.epoch)
        self.assertTrue(second["reconcile_accepted"])
        self.assertEqual(self.grab()["warm_cards"][self.name]["missing_count"], 1)
        self.assertEqual(self.grab()["last_consumed_snapshot_seq"], 2)
        before = AG.provider_status(self.pid, t=T0+10)
        for fields in (dict(provider=old), dict(provider_epoch=epoch), dict(provider_epoch=self.epoch+1)):
            reply = self.beat(30, [], **fields)
            self.assertTrue(reply["stale_sample"])
            self.assertFalse(reply["reconcile_accepted"])
        self.assertEqual(AG.provider_status(self.pid, t=T0+10), before)
        self.assertTrue(self.beat(1, [])["duplicate_sample"])
        self.assertEqual(self.grab()["warm_cards"][self.name]["missing_count"], 1)
        self.assertTrue(self.beat(3, [])["reconcile_accepted"])
        self.assertNotIn(self.name, self.grab()["warm_cards"])

    def test_new_epoch_reuses_boot_and_precedes_old_creation_clock(self):
        from tests.test_colab_host import _seed_created_card
        from labmon.colab_pool import model
        self.beat(90, self.live)
        _seed_created_card(self.pid, self.name, t=T0)
        with DB.colab_write_tx("绑定旧代创建采样") as conn:
            state = json.loads(model._provider_row(conn, self.pid)[0])
            grab = state["grab"]
            grab["warm_cards"][self.name]["created_prov_base"] = model._provider_sample_baseline(self.pid, grab)
            model._save_grab_in_tx(conn, self.pid, state, grab, T0+90)
        old = self.provider
        self.register()
        self.assertTrue(self.beat(1, [])["reconcile_accepted"])
        self.assertEqual(self.grab()["warm_cards"][self.name]["missing_count"], 1)
        self.assertTrue(self.beat(1, [], sample_id="diff")["stale_sample"])
        with self.assertRaises(CLP.ColabPoolError):
            CLP.handle_provider_ack(self.pid, dict(op="sessions", op_id="late", sample_id="late",
                                    observed_at=T0+100, sessions=[]), provider_id=old, t=T0+100)
        self.assertEqual(model._mem_watermark(self.pid)["provider_epoch"], self.epoch)
        self.assertEqual(model._mem_watermark(self.pid)["last_consumed_snapshot_seq"], 1)
        self.assertTrue(self.beat(2, [])["reconcile_accepted"])
        self.assertNotIn(self.name, self.grab()["warm_cards"])

    def test_old_token_http_binding_and_revocation(self):
        with AG._edit_tokens() as state:
            state.pop("provider_epochs")
            state["tokens"][AG._h(self.token)].pop("provider_epoch")
        path = "/api/colab/provider/heartbeat"
        def post(seq, **extra):
            code, _, raw = fixtures.memory_request(path, self.token, body=dict(
                sample_id=str(seq), observed_at=T0+seq, sessions=self.live, reconciled=True, **extra))
            self.assertEqual(code, 200)
            return json.loads(raw)
        self.assertEqual(post(1)["provider_epoch"], 0)
        self.assertTrue(post(2, provider_epoch=0)["reconcile_accepted"])
        self.assertFalse(post(3, provider_epoch=True)["reconcile_accepted"])
        self.assertTrue(AG.revoke_provider_token(self.pid))
        self.assertTrue(self.beat(100, [])["stale_sample"])
        self.assertFalse(AG._provider_state_file(self.pid).exists())
        self.register()
        self.assertEqual(post(1)["provider_epoch"], 1)

    def test_list_ack_cannot_carry_missing_evidence_across_registration_or_presence(self):
        """列表回执先切代或中途看见原卡，都须重新收集缺失证据。"""
        from labmon.colab_pool.model import missing_identity
        proofs = {self.name: missing_identity(self.live[0], 1, "first")}

        def ack(seq, sessions):
            body = dict(op="sessions", op_id=f"list-{seq}", sample_id=f"ack-{seq}", sample_seq=seq,
                        boot_id="boot", observed_at=T0+seq, sessions=sessions, ok=True)
            CLP.handle_provider_ack(self.pid, body, provider_id=self.provider, t=T0+seq)

        def missing(seq):
            reply = self.beat(seq, [], missing_sessions=proofs)
            self.assertTrue(reply["reconcile_accepted"])
            return reply["confirmed_gone"]

        self.assertFalse(missing(1))
        self.register()
        ack(2, [])
        self.assertEqual(self.grab()["provider_epoch"], self.epoch)
        self.assertFalse(missing(3))
        ack(4, self.live)
        self.assertFalse(missing(5))
        self.assertEqual(missing(6), proofs)

    def test_rotation_and_legacy_body(self):
        self.assertTrue(self.beat(1, self.live)["reconcile_accepted"])
        old = self.epoch
        self.register()
        self.assertGreater(self.epoch, old)
        self.assertTrue(self.beat(1, self.live)["reconcile_accepted"])
        self.assertEqual(AG.provider_status(self.pid)["snapshot_seq"], 1)
        self.assertEqual(self.beat(2, self.live)["provider_epoch"], self.epoch)


class SessionIdentityTest(MediumTest):
    def sources(self):
        endpoint = "ep-full"
        for name, adopted, via in ((CLP.model.managed_session_prefix("demo") + "test", False, "name"),
                                   ("manual", True, "name"), (CLP.model.web_session_key(endpoint), True, "endpoint")):
            yield name, dict(session_name=name, endpoint=endpoint, instance_id="vm", adopted=adopted, attach_by=via)

    def test_identity_does_not_grant_ownership(self):
        for name, card in self.sources():
            with self.subTest(name=name):
                cards = {name: card}
                grab = dict(warm_cards=cards)
                row = dict(name="?", endpoint=card["endpoint"])
                self.assertEqual(CLP.model.session_key(row, cards), name)
                self.assertEqual(CLP.model.unnamed_session_count([row], cards), 0)
                self.assertFalse(CLP.model.is_pool_owned_session(name, grab, pool_id="colab:demo"))
                status = dict(sessions=[row])
                self.assertTrue(CLP.model.session_changes_blocked(status, grab, "colab:demo"))
                if card["adopted"]:
                    grab["adopted_sessions"] = {name: dict(card, endpoint="other")}
                    self.assertFalse(CLP.model.is_pool_owned_session(name, grab, pool_id="colab:demo"))
                    grab["adopted_sessions"][name] = dict(card)
                else:
                    card["origin_op_id"] = "create"
                self.assertTrue(CLP.model.is_pool_owned_session(name, grab, pool_id="colab:demo"))
                self.assertFalse(CLP.model.session_changes_blocked(status, grab, "colab:demo"))
                card["pool_id"] = "colab:other"
                self.assertFalse(CLP.model.is_pool_owned_session(name, grab, pool_id="colab:demo"))

    def test_partial_sample_only_confirms_existing_endpoint(self):
        fixtures.isolated(self)
        for name, card in self.sources():
            with self.subTest(name=name):
                card.update(state="releasing", missing_count=1, accel="T4")
                grab = CLP._norm_colab_grab({})
                grab["warm_cards"][name] = card
                if card["adopted"]:
                    grab["adopted_sessions"][name] = dict(card)
                else:
                    card.update(origin_op_id="created")
                known = dict(name="?", endpoint=card["endpoint"])
                outside = dict(name="?", endpoint="external")
                grab["tasks"] = [dict(status="submitting", attempt=dict(op_id="pending"))]
                self.assertFalse(CLP._sessions_snapshot_trustworthy(True, [known, outside], grab=grab)[0])
                self.assertTrue(CLP.model.session_changes_blocked(dict(sessions=[known, outside]), grab, "colab:demo"))
                live, changed, gone = CLP.sessions._sync_warm_cards_from_sessions(
                    grab, [known, outside], 100, pid="colab:demo", sample_key="probe-" + name,
                    observed_at=100, sample_seq=1, boot_id=name, defer_watermark=True)
                self.assertTrue(changed)
                self.assertEqual([s["name"] for s in live], [name])
                self.assertFalse(gone or card.get("missing_count"))
                self.assertEqual((card["state"], card["accel"], card["instance_id"]), ("releasing", "T4", "vm"))

    def test_snapshot_identity_matrix(self):
        for name, card in self.sources():
            with self.subTest(name=name):
                cards = {name: card}

                def trusted(*items):
                    return CLP._sessions_snapshot_trustworthy(True, items, grab=dict(warm_cards=cards))[0]
                anon = dict(name="?", endpoint=card["endpoint"])
                named = dict(anon, name=name)
                self.assertTrue(trusted(named))
                self.assertTrue(trusted(anon))
                self.assertFalse(trusted(anon, dict(anon, name="duplicate")))
                self.assertFalse(trusted(anon, dict(named, endpoint="replacement")))
                self.assertFalse(trusted(dict(named, endpoint="replacement")))
                self.assertFalse(trusted(dict(named, instance_id="other")))
                self.assertFalse(trusted(dict(anon, instance_id="other")))
                self.assertEqual(CLP.model.session_key(dict(anon, endpoint="ep"), cards), "?")
                cards["duplicate"] = dict(card)
                self.assertFalse(trusted(anon))


class ColabPoolMigrationAndStandbyTest(MediumTest):
    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_lossless_migration_legacy_my_colab_and_backup_restore(self) -> None:
        legacy = {
            "balance": 120.5,
            "rate": 4.2,
            "active": 1,
            "updated": T0 - 60,
            "expire_at": "2027-03-01",
            "subscription": {"grant_day": 15, "monthly_cu": 100.0, "start_date": "2026-10-15"},
            "ledger": {"since": T0 - 3600, "bal": 120.5, "at": T0 - 60, "lots": [{"t": None, "cu": 120.5, "pre": True}]},
            "drive": {
                "remote": "gdrive", "total_gb": 200.0, "used_gb": 50.0, "trash_gb": 2.5, "free_gb": 150.0,
                "at": T0 - 60, "scan": {"at": T0 - 60, "scope": "full", "projects": {"proj-a": 12.0}, "shared": {"datasets": 5.0}},
            },
        }
        lf = state_dir() / "ephemeral" / "users" / "alice.json"
        save_json(lf, legacy)

        pool = CLP.get_pool("colab:alice")
        self.assertIsNotNone(pool)
        assert pool is not None
        self.assertEqual(pool["pool_id"], "colab:alice")
        self.assertEqual(pool["owner"], "alice")
        self.assertEqual(pool["members"], ["alice"])
        self.assertFalse(pool["shared"])
        self.assertFalse(lf.exists())
        self.assertTrue((lf.parent / "alice.json.migrated").is_file())

        got = EP.get_colab("alice")
        self.assertEqual(got["balance"], 120.5)
        self.assertEqual(got["subscription"]["monthly_cu"], 100.0)
        self.assertEqual(got["drive"]["trash_gb"], 2.5)
        self.assertEqual(pool["drive_summary"]["trash"], int(round(2.5 * CF.GIB)))

        # SQLite v5 随 backup_to / restore_from 完整一致冷备恢复
        bak = Path(self.tmp) / "v5.db"
        self.assertTrue(DB.backup_to(bak))
        restored = Path(self.tmp) / "restored.db"
        DB.restore_from(bak, restored)
        with closing(sqlite3.connect(restored)) as conn:
            row = conn.execute("SELECT owner FROM colab_pools WHERE pool_id='colab:alice'").fetchone()
            self.assertEqual(row, ("alice",))

    def test_standby_readonly_never_upgrades_or_writes(self) -> None:
        lf = state_dir() / "ephemeral" / "users" / "alice.json"
        save_json(lf, {"balance": 50.0, "rate": 0.0, "active": 0, "updated": T0 - 10})
        with mock.patch("labmon.lease.primary", return_value=False):
            pool = CLP.get_pool("colab:alice")
            self.assertIsNotNone(pool)
            assert pool is not None
            self.assertEqual(pool["provider_state"]["balance"], 50.0)
            self.assertTrue(lf.is_file(), "备机只读绝不能改名旧文件或写库")
            self.assertEqual(CLP.queue_ls(_ident("alice"), "proj-a", pool_id="colab:alice"), [])
            with self.assertRaises(CF.ConfigError):
                CLP.ensure_pool("alice", t=T0)
            with self.assertRaises(QCTL.QueueError) as ctx:
                QCTL.new_queue(_ident("alice"), "proj-a", "colab:alice", "jobs.txt")
            self.assertEqual(ctx.exception.code, 409)


class ColabPoolMembersDriveAndLedgerTest(MediumTest):
    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_arbitrary_multi_member_no_cap_revocation_and_user_delete(self) -> None:
        alice, bob, carol, frank, boss = (
            _ident("alice"), _ident("bob"), _ident("carol"), _ident("frank"), _ident("boss", "admin"),
        )
        CLP.ensure_pool("alice", t=T0)
        for nm in ("bob", "carol", "dave", "eve"):
            pool = join_colab_pool("colab:alice", nm, who=alice, t=T0)
        self.assertEqual(set(pool["members"]), {"alice", "bob", "carol", "dave", "eve"})
        self.assertTrue(pool["shared"])
        self.assertTrue(CLP.is_member("colab:alice", bob))
        self.assertFalse(CLP.is_member("colab:alice", frank))
        self.assertFalse(CLP.is_member("colab:alice", boss))

        # 非池主成员与非成员管理员改配置/加人一律 403
        for caller in (bob, frank, boss):
            with self.assertRaises(CLP.ColabPoolError) as c1:
                CLP.update_pool_config("colab:alice", {"max_concurrent": 3}, who=caller, t=T0)
            self.assertEqual(c1.exception.code, 403)
        # 池主不可移除自己
        with self.assertRaises(CLP.ColabPoolError) as c_self:
            CLP.remove_member("colab:alice", "alice", who=alice, t=T0)
        self.assertEqual(c_self.exception.code, 409)

        # 移除 bob 即时失效
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 1)
        self.assertFalse(CLP.is_member("colab:alice", bob))
        with self.assertRaises(CLP.ColabPoolError) as c_rev:
            CLP.need_pool_member("colab:alice", bob)
        self.assertEqual(c_rev.exception.code, 403)

        # 删除用户 carol 时同步清理成员授权并删除其自有池
        CLP.ensure_pool("carol", t=T0)
        U.remove("carol", "boss")
        self.assertFalse(CLP.is_member("colab:alice", carol))
        self.assertIsNone(CLP.get_pool("colab:carol"))

    def test_pool_drive_summary_shared_by_user_trash_and_in_pool_flag(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        join_colab_pool("colab:alice", "carol", who=alice, t=T0)
        saved = CLP.save_drive_summary(
            "colab:alice",
            {
                "shared": 10 * 1024**3,
                "by_user": {
                    "alice": {"bytes": 4 * 1024**3},
                    "bob": 6 * 1024**3,
                    "carol": {"bytes": 2 * 1024**3},
                },
                "trash": 512 * 1024**2,
            },
            who=alice,
            t=T0 + 5,
        )
        self.assertEqual(saved["shared"], 10 * 1024**3)
        self.assertEqual(saved["trash"], 512 * 1024**2)
        self.assertTrue(saved["by_user"]["bob"]["in_pool"])

        # 移出 bob 后离池残留标记立即变为 False
        pool = CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 10)
        ds = pool["drive_summary"]
        self.assertTrue(ds["by_user"]["alice"]["in_pool"])
        self.assertFalse(ds["by_user"]["bob"]["in_pool"])
        self.assertTrue(ds["by_user"]["carol"]["in_pool"])

    def test_drive_storage_owner_and_member_isolation(self):
        alice, bob = _ident("alice"), _ident("bob")
        pid = "colab:alice"
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool(pid, "bob", who=alice, t=T0)
        join_colab_pool(pid, "carol", who=alice, t=T0)
        entries = [
            dict(Path=f"labmon/p/users/{user}/projects/{user}proj/{user}dir/f", Size=size)
            for user, size in (("alice", 17), ("bob", 21), ("carol", 33))
        ] + [dict(Path="labmon/p/shared/cache/wheels/f", Size=42), dict(Path="labmon/p/shared/datasets/set1/f", Size=8)]
        with DB.colab_write_tx("模拟已确认共享") as conn:
            conn.execute("UPDATE colab_drive_shares SET state='shared',folder_id='dir1' WHERE pool_id=? AND user='bob'", (pid,))
        entries.append(dict(Path="labmon/p/users/bob", IsDir=True, ID="dir1"))
        scan = EP.aggregate_drive_entries(entries, pool_root="labmon/p", at=T0)
        drive = dict(remote="drive", total_gb=100, used_gb=93, trash_gb=1, scan=scan)
        saved = EP.save_colab("alice", {"drive": drive}, t=T0)
        self.assertNotIn("bobproj", json.dumps(saved))
        CLP.remove_member(pid, "carol", who=alice, t=T0 + 1)
        snap = {"generated": T0, "hosts": [], "projects": {}}
        owner = U.view(alice, snap)
        own = owner["colab_pools"][0]["drive_storage"]
        self.assertEqual(own["projects"][0]["subdirs"], [dict(name="alicedir", bytes=17, files=1)])
        self.assertEqual({m["user"]: m["in_pool"] for m in own["members"]}, {"bob": True, "carol": False})
        self.assertEqual(own["members_bytes"], 54)
        self.assertEqual(own["other_bytes"], 92 * CF.GIB - 121)
        self.assertEqual(len(own["history"]), 1)
        for response in (owner, CLP.get_pool(pid, for_viewer=alice)):
            for hidden in ("bobproj", "bobdir", "carolproj", "caroldir"):
                self.assertNotIn(hidden, json.dumps(response))
        rows = U.view(bob, snap)["colab_pools"]
        self.assertIsNone(rows[0]["drive_storage"])
        member = rows[1]["drive_storage"]
        self.assertEqual(set(member), {"projects", "shared_dirs", "space_low"})
        self.assertTrue(member["space_low"])
        self.assertEqual(member["projects"][0]["subdirs"], [dict(name="bobdir", bytes=21, files=1)])
        self.assertEqual([r["subdirs"][0]["name"] for r in member["shared_dirs"]], ["wheels", "set1"])
        for response in (rows[1], CLP.get_pool(pid, for_viewer=bob)):
            self.assertEqual(set(response["drive_summary"]), {"at"})
            for hidden in ("aliceproj", "alicedir", "carolproj", "caroldir", "other_bytes", "trash_gb", "total_gb"):
                self.assertNotIn(hidden, json.dumps(response))
        self.assertNotIn(pid, {p["pool_id"] for p in CLP.overview_pools_for_user(_ident("carol"))})
        with self.assertRaises(CLP.ColabPoolError):
            CLP.get_pool(pid, for_viewer=_ident("carol"))
        with self.assertRaises(CLP.ColabPoolError):
            CLP.save_drive_summary(pid, {}, who=bob)

    def test_drive_totals_survive_row_budget(self):
        from labmon import colab_drive as CD
        entries = [dict(Path=f"labmon/projects/{'x'*60}{i}/dir/f", Size=i) for i in range(1, 81)]
        entries.append(dict(Path="labmon/cache/pip/f", Size=23))
        entries.extend(dict(Path=f"labmon/p/users/bob{i}/projects/demo/f", Size=1) for i in range(10))
        scan = EP.aggregate_drive_entries(entries, pool_root="labmon/p", at=T0)
        drive = dict(total_gb=1, used_bytes=4000, trash_bytes=5, scan=scan)
        fitted = CD.fit_colab_payload_budget(dict(drive=drive))
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=False).encode()), 8192)
        EP.save_colab("alice", fitted, t=T0)
        view = CLP.get_pool("colab:alice", for_viewer="alice")["drive_storage"]
        self.assertTrue(view["truncated"])
        self.assertTrue(0 < len(view["projects"]) < 64)
        self.assertEqual(view["projects"][0]["bytes"], 80)
        self.assertEqual((view["projects_bytes"], view["shared_bytes"], view["members_bytes"]), (3240, 23, 10))
        self.assertEqual(view["other_bytes"], 722)

    def test_drive_user_overflow_keeps_owner_and_totals_after_reload(self):
        pid = CLP.ensure_pool("alice", t=T0)["pool_id"]
        users = {f"u{n}": dict(bytes=10) for n in range(400)}
        users["alice"] = dict(bytes=1)
        CLP.save_drive_summary(pid, dict(by_user=users, shared=9), who="alice", t=T0)
        view = CLP.get_pool(pid, for_viewer="alice")["drive_storage"]
        self.assertTrue(view["truncated"])
        self.assertLess(len(view["members"]), 400)
        self.assertEqual((view["projects_bytes"], view["members_bytes"], view["shared_bytes"]), (1, 4000, 9))

    def test_explicit_empty_scan_discards_old_personal_and_pool_data(self):
        entries = [dict(Path="labmon/projects/previous/d/f", Size=9),
                   dict(Path="labmon/p/shared/cache/old_cache/f", Size=3)]
        scan = EP.aggregate_drive_entries(entries, pool_root="labmon/p", at=T0)
        dr = dict(remote="drive", total_gb=5, scan=scan)
        EP.save_colab("alice", dict(drive=dr), t=T0)
        EP.save_colab("alice", dict(drive=dict(dr, scan=None)), t=T0+1)
        view = CLP.get_pool("colab:alice", for_viewer="alice")["drive_storage"]
        self.assertEqual((view["projects"], view["shared_dirs"]), ([], []))

    def test_drive_rank_after_merging_both_trees(self):
        from labmon import colab_drive as CD
        entries = []
        for root, key in (("labmon", "local"), ("labmon/p/users/alice", "pool")):
            prefix = root + "/projects/demo/"
            entries.extend(dict(Path=f"{prefix}{key}{i}/f", Size=10) for i in range(100))
            entries.append(dict(Path=prefix+"both/f", Size=9))
        scan = EP.aggregate_drive_entries(entries, pool_root="labmon/p", at=T0)
        payload = CD.fit_colab_payload_budget(dict(drive=dict(total_gb=5, scan=scan)), owner="alice")
        EP.save_colab("alice", payload, t=T0)
        view = CLP.get_pool("colab:alice", for_viewer="alice")["drive_storage"]
        parts = view["projects"][0]["subdirs"]
        self.assertEqual(len(parts), 21)
        self.assertEqual(parts[0], dict(name="both", bytes=18, files=2))
        self.assertEqual(parts[-1], dict(name="其他", bytes=1810, files=181))

    def test_drive_heartbeat_without_usage_keeps_exact_bytes_and_filters_paths(self):
        from labmon.colab_pool.grab import _save_heartbeat_metrics
        pid = CLP.ensure_pool("alice", t=T0)["pool_id"]
        EP.save_colab("alice", {"balance": 100}, t=T0)
        bad = dict(name="/private/secret", bytes=8, files=1, path="secret")
        valid = dict(name="demo", bytes=8, files=1, subdirs=[bad])
        ds = dict(by_user={"alice": dict(bytes=8, project_dirs=[valid, bad])}, shared_dirs=[valid, bad])
        body = dict(observed_at=T0 + 10, drive_summary=ds,
                    drive=dict(remote="drive", total_gb=10, used_gb=0, used_bytes=23, trash_bytes=1))
        self.assertEqual(_save_heartbeat_metrics(pid, "alice", T0 + 10, body), (None, True))
        pool = CLP.get_pool(pid, for_viewer="alice")
        self.assertNotIn("secret", json.dumps(pool))
        storage = pool["drive_storage"]
        self.assertEqual(storage["other_bytes"], 14)
        self.assertEqual(storage["shared_dirs"], [])
        self.assertEqual(storage["projects"][0]["subdirs"], [dict(name="其他", bytes=8, files=1)])
        self.assertEqual(EP.get_colab("alice")["updated"], T0)

    def test_drive_write_route_only_accepts_owner(self):
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=_ident("alice"), t=T0)
        path = "/api/colab/pools/colab:alice/drive"
        route = S.route_of("POST", path)
        self.assertEqual(route.own, "colab_pool_owner")
        self.assertTrue(S.Handler._own_colab_pool_owner(None, route, path, _ident("alice")))
        with self.assertRaises(U.Denied):
            S.Handler._own_colab_pool_owner(None, route, path, _ident("bob"))

    def test_drive_legacy_personal_and_multiple_shared_pools(self):
        bob = _ident("bob")
        scan = dict(at=T0, scope="full", projects={"legacy": 2}, shared={"datasets": 1})
        EP.save_colab("bob", {"drive": dict(total_gb=20, used_gb=10, scan=scan)}, t=T0)
        for user in ("alice", "carol"):
            pid = CLP.ensure_pool(user, t=T0)["pool_id"]
            join_colab_pool(pid, "bob", who=_ident(user), t=T0)
            CLP.save_drive_summary(pid, {"by_user": {"bob": 10}, "shared": 12}, who=user, t=T0)
        rows = CLP.overview_pools_for_user(bob)
        self.assertEqual(len(rows), 3)
        own = rows[0]["drive_storage"]
        self.assertEqual(own["projects"], [dict(name="legacy", bytes=2 * CF.GIB, files=0, subdirs=[])])
        self.assertNotIn("members", own)
        for row in rows[1:]:
            self.assertEqual(row["drive_storage"], dict(projects=[], shared_dirs=[], space_low=False))

    def test_multi_member_cu_ledger_conservation_and_no_usage_double_count(self) -> None:
        alice, bob, carol = _ident("alice"), _ident("bob"), _ident("carol")
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        join_colab_pool("colab:alice", "carol", who=alice, t=T0)
        PJ.put_config("proj-c", 'id = "proj-c"\n', owner="carol")
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "active": 2, "updated": T0}, t=T0)

        QCTL.new_queue(bob, "proj-b", "colab:alice", "b.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "b.txt", ["b1 | echo b"])
        QCTL.new_queue(carol, "proj-c", "colab:alice", "c.txt")
        QCTL.add_jobs(carol, "proj-c", "colab:alice", "c.txt", ["c1 | echo c"])

        a1 = CLP.record_attempt_start("colab:alice", "proj-b", "b.txt", "b1", host_id="vm-b", rate_delta=6.0, t=T0)
        a2 = CLP.record_attempt_start("colab:alice", "proj-c", "c.txt", "c1", host_id="vm-c", rate_delta=4.0, t=T0)
        CLP.record_attempt_finish(a1["attempt_id"], status="done", rc=0, t=T0 + 1800)
        CLP.record_attempt_finish(a2["attempt_id"], status="done", rc=0, t=T0 + 3600)
        # 余额下降 25.0 CU，区间内含 pool_job（bob、carol）与额外 external 会话（active=3 > 2）
        EP.save_colab("alice", {"balance": 75.0, "rate": 10.0, "active": 3, "updated": T0 + 3600}, t=T0 + 3600)

        led = CLP.cu_ledger("colab:alice", who=bob)
        self.assertTrue(led["estimated"])
        self.assertAlmostEqual(led["total_cu"], 25.0, places=3)
        self.assertAlmostEqual(sum(r["cu"] for r in led["rows"]), 25.0, places=3)
        self.assertGreater(led["by_user"]["bob"]["pool_job"], 0.0)
        self.assertGreater(led["by_user"]["carol"]["pool_job"], 0.0)
        self.assertGreater(led["by_kind"]["external"], 0.0)
        pool = CLP.get_pool("colab:alice", include_ledger=True, for_viewer=bob)
        for summary in (led, pool["cu_summary"]):
            rows = {r["user"]: r for r in summary["rows"] if r["kind"] == "pool_job"}
            self.assertEqual(rows["bob"]["attempt_id"], a1["attempt_id"])
            for key in ("project", "job_name", "attempt_id"):
                self.assertIsNone(rows["carol"][key])
        # 绝不向 usage 表重复累计
        self.assertEqual(DB.query_usage(), [])

    def test_unmonitored_colab_counts_pool_vm_and_budget_lookup(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        # bob 的项目运行在 colab:alice 托管的临时 Agent VM 上
        EP.register_agent({
            "host_id": "colab-pool-1", "instance_id": "i-pool-1", "project": "proj-b",
            "colab_pool": "colab:alice", "accel": "A100", "cu_rate": 11.77, "started_at": T0,
        }, who="bob", t=T0)
        EP.save_colab("alice", {"balance": 80.0, "rate": 11.77, "active": 1, "updated": T0 + 10}, t=T0 + 10)
        EP.save_colab("alice", {"balance": 78.0, "rate": 11.77, "active": 1, "updated": T0 + 700}, t=T0 + 700)
        # alice 的 1 台计费 VM 正由 colab:alice 纳管，不误报 unmonitored_colab
        self.assertEqual(EP.unmonitored_colab("proj-a", T0 + 710), [])
        self.assertEqual(EP.unmonitored_colab("proj-b", T0 + 710), [])
        # colab_budget 关联查询 colab:alice 额度
        snap = {"hosts": [{"id": "colab:alice", "colab_pool": "colab:alice", "ok": True}], "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice", "type": "colab_pool"}], "jobs": []}
        cb = EP.colab_budget("proj-b", snap, T0 + 710, rates=False)
        self.assertIsNotNone(cb)
        assert cb is not None
        self.assertEqual(cb["pool_id"], "colab:alice")
        self.assertEqual(cb["balance"], 78.0)


class ColabPoolZeroVmQueueAndProjectionTest(MediumTest):
    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_move_preserves_submitter_and_requires_both_memberships(self):
        src, dst = "colab:orion", "colab:nova"
        for name in ("orion", "luna", "nova"):
            fixtures.add_account(name, "user", t=T0)
        PJ.put_config("atlas", 'id = "atlas"\ntitle = "星图"\n', owner="orion")
        for user, pid in (("orion", src), ("nova", dst)):
            CLP.ensure_pool(user)
            QCTL.new_queue(_ident(user), "atlas", pid, "jobs.txt")
        join_colab_pool(src, "luna", who="orion")
        join_colab_pool(dst, "orion", who="nova")
        for user in ("orion", "luna"):
            QCTL.add_jobs(_ident(user), "atlas", src, "jobs.txt", [user + " | echo ok"])

        def move(user, names):
            return QCTL.move_jobs(_ident(user), "atlas", src, "jobs.txt", dst, "jobs.txt", names, snap={})

        for user, names in (("orion", ["orion", "luna"]), ("luna", ["luna"])):
            with self.assertRaises(QCTL.QueueError) as caught:
                move(user, names)
            self.assertEqual(caught.exception.code, 403)
        join_colab_pool(dst, "luna", who="nova")
        CLP.record_attempt_start(src, "atlas", "jobs.txt", "luna", host_id="orion", attempt_id="past")
        with DB.colab_write_tx("模拟停单后重排") as conn:
            conn.execute("UPDATE colab_jobs SET status='stopping', requeue_on_stop=1 WHERE current_attempt_id='past'")
            conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id='past'",
                         ('{"stop_op_id":"stop","kill_stage":"accepted"}',))
        CLP.record_attempt_finish("past", status="killed")
        rows = CLP.queue_ls(_ident("luna"), "atlas", pool_id=src)[0]["rows"]
        self.assertEqual(rows[1]["stop_op_id"], "stop")
        result = move("luna", ["luna"])
        moved = CLP.queue_ls(_ident("luna"), "atlas", pool_id=dst)[0]["rows"][0]
        self.assertNotIn("stop_op_id", moved)
        self.assertIn("单独准备源码", result["out"])
        self.assertIn("历史断点", result["out"])
        with DB.colab_read_conn() as conn:
            self.assertEqual(dict(conn.execute("SELECT submitted_by,pool_id FROM colab_jobs WHERE project='atlas'")),
                             {"orion": src, "luna": dst})

    def test_zero_vm_queue_full_operations(self) -> None:
        alice = _ident("alice")
        self.assertTrue(CF.is_entry("colab:alice"))
        self.assertEqual(QCTL.parse_queue_target("colab:alice:jobs.txt"), ("colab:alice", "jobs.txt"))
        with self.assertRaises(ValueError):
            QCTL.parse_queue_target("colab:alice")

        # 0 台在线 VM 完整执行 new / add / ls / par / move / rm / kill / retry / log
        r_new = QCTL.new_queue(alice, "proj-a", "colab:alice", "q1.txt", par=2)
        self.assertTrue(r_new["ok"])
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q2.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["s1 | echo 1 # est_min=10", "s2 | echo 2 # after=s1", "s3 | echo 3"])
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["s0 | echo 0"], before="s1")

        ls_res = QCTL.ls_queues(alice, "proj-a", host="colab:alice")
        names = [r["name"] for r in ls_res["queues"][0]["rows"]]
        self.assertEqual(names, ["s0", "s1", "s2", "s3"])

        # 防环校验复用 worker.ops.check_cycle
        with self.assertRaises(QCTL.QueueError) as c_cyc:
            QCTL.add_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["c1 | echo 1 # after=c2", "c2 | echo 2 # after=c1"])
        self.assertEqual(c_cyc.exception.code, 400)

        # par / move / rm --dry-run & --cascade-after
        self.assertEqual(QCTL.set_par(alice, "proj-a", "colab:alice", "q1.txt", 3)["par"], 3)
        QCTL.move_jobs(alice, "proj-a", "colab:alice", "q1.txt", "colab:alice", "q2.txt", ["s3"])
        self.assertEqual([r["name"] for r in QCTL.ls_queues(alice, "proj-a", host="colab:alice", jobs="q2.txt")["queues"][0]["rows"]], ["s3"])
        dr = QCTL.rm_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["s1"], cascade_after=True, dry_run=True)
        self.assertEqual(dr["removed"], ["s1", "s2"])
        QCTL.rm_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["s1"], cascade_after=True)

        # attempt + kill（实例确认下线后落终态并释放租约）+ retry + log（0 VM 可读日志）
        from labmon import util as UTL
        now_t = UTL.now()
        EP.push({"host_id": "vm-0", "instance_id": "i-vm0", "project": "proj-a", "jobs": [{"id": "s0", "status": "running", "start_ts": now_t}]}, who="alice", who_role="user", t=now_t)
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q1.txt", "s0", host_id="vm-0", instance_id="i-vm0", t=now_t)
        k_res = QCTL.kill_job(alice, "proj-a", "colab:alice", "s0")
        self.assertEqual(k_res["status"], "stopping")
        CLP.record_attempt_finish(att["attempt_id"], status="failed", rc=143, log_text="line1\nline2\n", t=now_t + 5)
        log_res = QCTL.read_job_log(alice, "proj-a", "colab:alice", "q1.txt", "s0", lines=10)
        self.assertIn("line2", log_res["text"])
        ret = QCTL.retry_jobs(alice, "proj-a", "colab:alice", "q1.txt", all_failed=True)
        self.assertEqual(ret["retried"], ["s0"])

    def test_retry_committed_before_audit_error(self):
        import sqlite3
        from labmon.colab_pool import queue

        alice = _ident("alice")
        args = (alice, "proj-a", "colab:alice", "q.txt")
        QCTL.new_queue(*args)
        QCTL.add_jobs(*args, ["task | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "task", host_id="vm-1", instance_id="i-1", t=T0)
        CLP.record_attempt_finish(att["attempt_id"], status="failed", rc=1, t=T0 + 1)
        with mock.patch("labmon.service.log") as log, mock.patch.object(queue, "log_events", side_effect=sqlite3.OperationalError("忙")):
            result = QCTL.retry_jobs(*args, all_failed=True)
        log.assert_called_once()
        self.assertTrue(result["audit_warning"])
        self.assertEqual(result["retried"], ["task"])
        self.assertEqual(result["retried_attempts"], {"task": {"attempt_id": att["attempt_id"], "end_ts": T0 + 1}})
        self.assertTrue(QCTL.LK.valid_retry_success({"all_failed": True}, result, http=True))
        empty = QCTL.retry_jobs(*args, all_failed=True)
        self.assertEqual((empty["retried"], empty["retried_attempts"]), ([], {}))
        self.assertTrue(QCTL.LK.valid_retry_success({"all_failed": True}, empty, http=True))

    def test_native_retry_retires_only_the_previous_attempt(self):
        actor, pid, pool, jobs = args = (_ident("alice"), "proj-a", "colab:alice", "q.txt")
        cfg, out = CF.load(PJ.cfg_file(pid)), PJ.out_dir(pid)
        sf = WT.state_file(out)
        QCTL.new_queue(*args)
        QCTL.add_jobs(*args, ["task | echo 1"])

        def fail(t):
            att = CLP.record_attempt_start(pool, pid, jobs, "task", host_id="vm", t=t)
            CLP.record_attempt_finish(att["attempt_id"], status="failed", rc=1, t=t + 1)
            snap = CL.build(cfg, {}, out, t=t + 2)
            WT.publish_snapshot(out, snap)
            key, = [a["key"] for a in snap["alerts"] if a.get("pool_id") == pool]
            return key

        def poll():
            res = WT.wait_check(cfg, out, sf, viewer=actor.name)
            return [key for key in res if key.startswith("failed:")]

        def both(key, t):
            self.assertEqual(poll(), [key])
            WT.record_escalated_pushed(pid, out, [key], t, 3600)

        a = fail(T0)
        handler = mock.Mock()
        project = S.Project(pid)
        handler.board.projects = {pid: project}
        body = dict(project=pid, host=pool, jobs=jobs, names=["task"])
        with mock.patch.object(S, "log"):
            S.Handler._api_queue_retry(handler, "", body, actor)
        self.assertEqual(handler._json.call_args.args[0], 200)
        self.assertTrue(project.wake.is_set())
        self.assertEqual(poll(), [], "重跑已成功，快照仍是旧失败时不能领取")
        WT.commit_delivery(pid, sf, [a])
        WT.record_escalated_pushed(pid, out, [a], T0 + 3, 3600)
        for field in ("reported", "escalated_pushed"):
            self.assertNotIn(a, load_json(sf, {})[field])
        b = fail(T0 + 10)
        both(b, T0 + 13)
        save_json(sf, dict(load_json(sf, {}), failure_verify=True))
        receipt = QCTL.retry_jobs(*args, ["task"])
        WT.reset_retried(out, receipt)
        for field in ("reported", "escalated_pushed"):
            self.assertFalse({a, b}.intersection(load_json(sf, {})[field]))
        self.assertEqual(poll(), [], "回收历史后仍须挡住重跑前的快照")
        c = fail(T0 + 20)
        both(c, T0 + 23)
        WT.reset_retried(out, receipt)
        for field in ("reported", "escalated_pushed"):
            self.assertIn(c, load_json(sf, {})[field])
        self.assertEqual(poll(), [])

    def test_retry_cancelled_queue_row_without_attempt(self):
        alice, pool, pid = _ident("alice"), "colab:alice", "proj-b"
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool(pool, "bob", who=alice, t=T0)
        args = (_ident("bob"), pid, pool, "q.txt")
        QCTL.new_queue(*args)
        QCTL.add_jobs(*args, ["trial | echo 1"])
        cfg, out = CF.load(PJ.cfg_file(pid)), PJ.out_dir(pid)
        sf = WT.state_file(out)
        for t in (T0 + 0.25, T0 + 0.75):
            CLP.remove_member(pool, "bob", who=alice, t=t)
            join_colab_pool(pool, "bob", who=alice, t=t + 0.1)
            snap = CL.build(cfg, {}, out, t=t + 0.2)
            WT.publish_snapshot(out, snap)
            key, = [a["key"] for a in snap["alerts"] if a.get("pool_id") == pool]
            self.assertIn(key, WT.wait_check(cfg, out, sf, viewer="bob", commit=False))
            result = QCTL.retry_jobs(*args, all_failed=True)
            self.assertEqual(result["retried_attempts"], {"trial": {"attempt_id": None, "end_ts": t}})
            self.assertTrue(QCTL.LK.valid_retry_success({"all_failed": True}, result, http=True))
            WT.reset_retried(out, result)
            self.assertNotIn(key, WT.wait_check(cfg, out, sf, viewer="bob"))

    def test_active_pool_failures_do_not_count_as_history(self):
        actor, pid, pool, jobs = args = (_ident("alice"), "proj-a", "colab:alice", "q.txt")
        cfg, out = CF.load(PJ.cfg_file(pid)), PJ.out_dir(pid)
        QCTL.new_queue(*args)
        names = ["a", "b", "c"]
        QCTL.add_jobs(*args, [f"{name} | echo 1" for name in names])
        for i, name in enumerate(names):
            att = CLP.record_attempt_start(pool, pid, jobs, name, host_id="vm", t=T0 + i * 2)
            CLP.record_attempt_finish(att["attempt_id"], status="failed", rc=1, t=T0 + i * 2 + 1)
        with mock.patch.object(CL.F, "_HISTORY_LIMIT", 2):
            snap = CL.build(cfg, {}, out, t=T0 + 10)
            keys = {a["key"] for a in snap["alerts"] if a.get("pool_id") == pool}
            self.assertEqual(len(keys), len(names))
            WT.publish_snapshot(out, snap)
            for expected in (keys, set(), set()):
                res = WT.wait_check(cfg, out, WT.state_file(out), viewer=actor.name)
                self.assertEqual(keys.intersection(res), expected)
            with mock.patch.object(U, "owner_of", return_value=None):
                hidden = CL.build(cfg, {}, out, t=T0 + 11)
            self.assertFalse(hidden["lanes"])
            WT.publish_snapshot(out, hidden)
            res = WT.wait_check(cfg, out, WT.state_file(out), viewer=actor.name)
            self.assertFalse(keys.intersection(res), "无主项目的预生成快照不包含成员池，不能据此淘汰已领取的尝试")
            WT.publish_snapshot(out, snap)
            WT.reset_retried(out, QCTL.retry_jobs(*args, all_failed=True))
            res = WT.wait_check(cfg, out, WT.state_file(out), viewer=actor.name)
            self.assertFalse(keys.intersection(res), "批量重跑触发历史回收时，旧快照不能重新证明旧失败")

    def test_unsupported_gang_env_from_and_cross_backend_move_rejected(self) -> None:
        alice = _ident("alice")
        with self.assertRaises(QCTL.QueueError) as c_ef:
            QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt", env_from="h1:other.txt")
        self.assertEqual(c_ef.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as c_ef2:
            QCTL.new_queue(alice, "proj-a", "h1", "local.txt", env_from="colab:alice:q.txt")
        self.assertEqual(c_ef2.exception.code, 400)

        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        with self.assertRaises(QCTL.QueueError) as c_gang:
            QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["g1 | echo hi # gang=grp:2"])
        self.assertEqual(c_gang.exception.code, 400)

        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo hi"])
        with self.assertRaises(QCTL.QueueError) as c_mv:
            QCTL.move_jobs(alice, "proj-a", "colab:alice", "q.txt", "h1", "jobs.txt", ["j1"])
        self.assertEqual(c_mv.exception.code, 400)

    def test_native_failure_without_vm_and_with_materialized_copy(self):
        actor, pool, pid, hid = _ident("alice"), "colab:alice", "proj-a", "vm-demo"
        cfg, out = CF.load(PJ.cfg_file(pid)), PJ.out_dir(pid)
        QCTL.new_queue(actor, pid, pool, "jobs.txt")
        QCTL.add_jobs(actor, pid, pool, "jobs.txt", ["trial | echo 1"])
        for i in range(2):
            aid = CLP.record_attempt_start(pool, pid, "jobs.txt", "trial", host_id=hid, instance_id="vm1", t=T0 + i * 10)["attempt_id"]
            CLP.record_attempt_finish(aid, status="failed", rc=1, t=T0 + i * 10 + 2)
            snap = CL.build(cfg, {}, out, t=T0 + i * 10 + 3)
            lane, = snap["lanes"]
            row, = snap["jobs"]
            self.assertEqual((lane["failed"], row["attempt_id"]), (1, aid))
            key = CL.F.alert_key(row, lane, {})
            self.assertEqual([a["key"] for a in snap["alerts"] if a["key"].startswith("failed:")], [key])
            WT.publish_snapshot(out, snap)
            def poll(user):
                result = WT.wait_check(cfg, out, WT.state_file(out), state_dir() / "overview.json", viewer=user)
                return [k for k in result if k.startswith("failed:")]
            self.assertEqual(poll("bob"), [])
            self.assertEqual(poll("alice"), [key])
            self.assertEqual(poll("alice"), [])
            if not i:
                QCTL.retry_jobs(actor, pid, pool, "jobs.txt", ["trial"])
                # 未能提交重跑回执时，数据库回读的重新排队状态也能回收上一尝试。
                queued = CL.build(cfg, {}, out, t=T0 + 4)
                self.assertEqual(queued["jobs"][0]["status"], "queued")
                WT.publish_snapshot(out, queued)
                self.assertNotIn(key, load_json(WT.state_file(out), {})["reported"])
        rec = {"host_id": hid, "project": pid, "instance_id": "vm1", "colab_pool": pool, "state": "online"}
        host = EP._agent_host_cfg(rec)
        q = dict(id="q", host=hid, root=f"/tmp/labmon/leases/{aid}/work", jobs="jobs.txt", type="gpu_queue",
                 discover=False, reg=True, reg_live=True, hide_done_hours=24, read_via=None, label="")
        raw = {"jobs": [{"name": "trial"}], "marks": {"trial.failed": T0 + 12}}
        probe = {"t": T0 + 13, "queues": {"q": raw}, "gpus": [], "mounts": [], "checks": []}
        snap = CL.build(dict(cfg, hosts=[host], queues=[q]), {hid: (probe, None)}, out, t=T0 + 13, ephs=[rec])
        self.assertEqual([a["key"] for a in snap["alerts"] if a["key"].startswith("failed:")], [key])
        WT.publish_snapshot(out, snap)
        self.assertEqual(poll("alice"), [])

    def test_failure_visibility_after_revocation_and_view_rebuild(self):
        alice, pool, pid = _ident("alice"), "colab:alice", "proj-b"
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool(pool, "bob", who=alice, t=T0)
        QCTL.new_queue(_ident("bob"), pid, pool, "q.txt")
        QCTL.add_jobs(_ident("bob"), pid, pool, "q.txt", ["trial | echo 1"])
        aid = CLP.record_attempt_start(pool, pid, "q.txt", "trial", host_id="vm", t=T0)["attempt_id"]
        CLP.record_attempt_finish(aid, status="failed", rc=1, t=T0 + 1)
        cfg, out = CF.load(PJ.cfg_file(pid)), PJ.out_dir(pid)
        snap = CL.build(cfg, {}, out, t=T0 + 2)
        failure, = [a for a in snap["alerts"] if a.get("pool_id") == pool]
        summary = S._project_alert_summary([dict(failure, to="both")])
        visible = U._clean_proj_compute(summary, my_colab_pools={pool})
        self.assertEqual(visible["alert_msgs"], [failure["msg"]])
        self.assertEqual(visible["alerts"], 1)
        CLP.remove_member(pool, "bob", who=alice, t=T0 + 3)
        self.assertEqual(U._clean_proj_compute(summary, my_colab_pools=set()), {"alerts": 0, "alert_msgs": []})
        self.assertNotIn(failure, CLP.filter_project_snapshot_for_viewer(snap, "bob")["alerts"])
        project = S.Project(pid)
        project.push_owner([])
        with mock.patch.object(S, "notify") as send:
            self.assertEqual(project.push_owner([dict(failure, to="both")]), [])
            send.assert_not_called()
        rebuilt = CLP.filter_project_snapshot_for_viewer(dict(snap, hosts=[], lanes=[], jobs=[], alerts=[]), "alice")
        self.assertEqual([a["key"] for a in rebuilt["alerts"] if a.get("pool_id")], [failure["key"]])
        # 回收历史后，预生成快照按项目所有者裁剪，另一个成员仍可通过池视图领取。
        sf = WT.state_file(out)
        save_json(sf, {"failure_verify": True})
        hidden = CL.build(cfg, {}, out, t=T0 + 4)
        self.assertFalse(hidden["lanes"])
        WT.publish_snapshot(out, hidden)
        for viewer, expected in (("bob", []), ("alice", [failure["key"]]), ("bob", []), ("alice", [])):
            res = WT.wait_check(cfg, out, sf, viewer=viewer)
            self.assertEqual([k for k in res if k.startswith("failed:")], expected)

    def test_collect_projection_privacy_and_no_duplicate_materialized_lane(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["j1 | echo 1"])
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "j1", host_id="colab-vm-1", t=T0)
        EP.register_agent({
            "host_id": "colab-vm-1", "instance_id": "i-1", "project": "proj-b",
            "colab_pool": "colab:alice", "materialized_job": True, "accel": "L4", "started_at": T0,
        }, who="bob", t=T0)

        cfg = CF.load(PJ.cfg_file("proj-b"))
        cfg = dict(cfg, hosts=[{"id": "colab-vm-1", "label": "VM1", "ephemeral": True, "colab_pool": "colab:alice", "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}],
                   queues=[{"id": "ephemeral:colab-vm-1", "host": "colab-vm-1", "root": "ephemeral/colab-vm-1", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""}])
        snap = CL.build(cfg, {"colab-vm-1": EP.as_probe("colab-vm-1", T0 + 1)}, PJ.out_dir("proj-b"), t=T0 + 1)
        # 仅保留统一 Colab 池车道，物化清单不重复展示为第二条车道
        self.assertEqual([ln["type"] for ln in snap["lanes"]], ["colab_pool"])
        self.assertEqual(snap["lanes"][0]["host"], "colab:alice")

        # 撤权后不再把未授权池明细写入 bob 的预生成项目快照
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 2)
        snap2 = CL.build(CF.load(PJ.cfg_file("proj-b")), {}, PJ.out_dir("proj-b"), t=T0 + 3)
        self.assertEqual([ln for ln in snap2["lanes"] if ln.get("host") == "colab:alice"], [])
        self.assertNotIn("colab:alice", json.dumps(snap2, ensure_ascii=False))

    def test_agent_lease_lane_and_old_snapshot_project_once(self) -> None:
        actor, pool, hid = _ident("alice"), "colab:alice", "labmon-pool-demo"
        QCTL.new_queue(actor, "proj-a", pool, "jobs.txt")
        QCTL.add_jobs(actor, "proj-a", pool, "jobs.txt", ["trial | echo 1"])
        aid = CLP.record_attempt_start(pool, "proj-a", "jobs.txt", "trial", host_id=hid, instance_id="vm1", t=T0)["attempt_id"]
        rec = {"host_id": hid, "project": "proj-a", "instance_id": "vm1", "colab_pool": pool, "state": "online"}
        host = EP._agent_host_cfg(rec)
        root = f"/tmp/labmon/leases/{aid}/work"
        cfg = dict(CF.load(PJ.cfg_file("proj-a")), hosts=[host], queues=[{
            "id": "lane1", "host": hid, "root": root, "jobs": "jobs.txt", "type": "gpu_queue",
            "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": "",
        }])
        q = {"jobs": [{"name": "trial"}], "current": [{"name": "trial", "alive": True, "t0": T0}]}
        probe = {"t": T0, "queues": {"lane1": q}, "gpus": [], "mounts": [], "checks": []}
        for finished in (False, True):
            if finished:
                CLP.record_attempt_finish(aid, status="done", rc=0, t=T0 + 5)
                q.update(current=[], marks={"trial.done": T0 + 5})
                DB.keep_usage(hid, [{"p": "proj-a", "s": T0, "t": T0 + 5, "n": "trial", "st": "done",
                                     "root": root, "queue": "jobs.txt", "attempt_id": aid}], t=T0 + 6)
            snap = CL.build(cfg, {hid: (probe, None)}, PJ.out_dir("proj-a"), t=T0 + 6, ephs=[rec])
            self.assertEqual([ln["host"] for ln in snap["lanes"]], [pool])
            self.assertEqual(len(snap["jobs"]), 1)
        # 旧快照已含逻辑池时也要归并，无需临时机仍在或再采集一次。
        snap["jobs"][0].pop("instance_id", None)
        snap["lanes"].append({"id": "old", "host": hid, "root": root, "type": "gpu_queue", "queue": "jobs.txt"})
        snap["jobs"].append({"id": "trial", "lane": "old", "status": "done", "end_ts": T0 + 5})
        snap["attempts"] = [{"lane": "old", "name": "trial", "t0": T0, "t1": T0 + 3}]
        view = CLP.filter_project_snapshot_for_viewer(snap, actor)
        self.assertEqual([ln["host"] for ln in view["lanes"]], [pool])
        self.assertEqual(len(view["jobs"]), 1)
        self.assertFalse(any(a["lane"] == "old" for a in view["attempts"]))
        self.assertEqual(len(snap["lanes"]), 2)

    def test_waits_cross_host_after_deps_and_archive_delete_lease_guards(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["upstream | echo 1", "downstream | echo 2 # after=proj-b/prep"])

        # 0 VM 下 board_deps_snapshot 含跨机 after= 依赖状态与车道拓扑
        deps_snap = WT.board_deps_snapshot({}, projects={"proj-a"}, t=T0)
        self.assertEqual(deps_snap["jobs"][("proj-a", "upstream")]["st"], "pending")
        self.assertEqual(deps_snap["jobs"][("proj-a", "upstream")]["home"], ("colab_pool", "colab:alice"))
        self.assertEqual(deps_snap["lanes"][0]["deps"]["downstream"], [["proj-b", "prep"]])

        # JobWatch 跟踪 queued -> running(attempt_id) -> done
        cfg = CF.load(PJ.cfg_file("proj-a"))
        jw = WT.JobWatch(cfg, PJ.out_dir("proj-a"), ["upstream"])
        self.assertEqual(jw.check()[("proj-a", "upstream")]["st"], "queued")
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "upstream", host_id="vm-u", attempt_id="att-u1", t=T0)
        self.assertEqual(jw.check()[("proj-a", "upstream")]["st"], "running")
        self.assertEqual(jw.attempts[("proj-a", "upstream")], "att-u1")
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 10)
        fin = jw.check()[("proj-a", "upstream")]
        self.assertEqual((fin["st"], fin["final"]), ("done", True))

        # 仍有未完成下游任务时归档与删项目均阻断
        psnap = {"generated": T0 + 10, "lanes": [], "no_work_since": T0 + 10}
        glob = {"generated": T0 + 10, "hosts": [], "regs": []}
        self.assertIn("Colab 池", PJ.archive_block("proj-a", psnap, glob, t=T0 + 10) or "")
        with self.assertRaises(CF.ConfigError):
            OV.check_project_idle("proj-a", {"regs": []}, cfg, {}, glob)
        QCTL.rm_jobs(alice, "proj-a", "colab:alice", "q.txt", ["downstream"])
        self.assertIsNone(PJ.archive_block("proj-a", psnap, glob, t=T0 + 10))

        # 存在活跃卡槽租约时同样阻断归档与删项目
        ls_rec = CLP.acquire_lease("colab:alice", "proj-a", "vm-lease", t=T0 + 11)
        self.assertIn("租约", PJ.archive_block("proj-a", psnap, glob, t=T0 + 11) or "")
        with self.assertRaises(CF.ConfigError):
            OV.check_project_idle("proj-a", {"regs": []}, cfg, {}, glob)
        CLP.release_lease(ls_rec["lease_id"], t=T0 + 12)
        self.assertIsNone(PJ.archive_block("proj-a", psnap, glob, t=T0 + 12))


class ColabPoolCapsScopeAndHttpTest(MediumTest):
    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_idle_release_default_and_saved_value(self):
        pool = CLP.ensure_pool("alice", t=T0)
        self.assertEqual(pool["idle_release_s"], 3600)
        owner = _ident("alice")
        CLP.update_pool_config(pool["pool_id"], {"idle_release_s": 300}, who=owner, t=T0 + 1)
        CLP.update_pool_config(pool["pool_id"], {"max_concurrent": 2}, who=owner, t=T0 + 2)
        self.assertEqual(CLP.ensure_pool("alice", t=T0 + 3)["idle_release_s"], 300)

    def test_idle_release_limit_http(self):
        pool = CLP.ensure_pool("alice", t=T0)
        token = fixtures.make_token("alice", "user", ("read", "project"))
        path = f"/api/colab/pools/{pool['pool_id']}/config"
        status, _, body = fixtures.memory_request(path, token, body={"idle_release_s": 86400})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["pool"]["idle_release_s"], 86400)
        self.assertEqual(fixtures.memory_request(path, token, body={"idle_release_s": 86401})[0], 400)
        self.assertEqual(CLP.ensure_pool("alice")["idle_release_s"], 86400)

    def test_colab_pool_caps_fleet_usage_exclusion_and_projection_equivalence(self) -> None:
        EP.register_agent({
            "host_id": "colab-p-1", "instance_id": "i-cp-1", "project": "proj-a",
            "colab_pool": "colab:alice", "accel": "A100", "cu_rate": 11.77, "started_at": T0,
        }, who="alice", t=T0)
        cfg = EP.active_agent_host("colab-p-1", T0 + 1)
        self.assertIsNotNone(cfg)
        assert cfg is not None
        entries, _ = EP.overview_hosts([{"id": "proj-a"}], {}, {}, T0 + 1)
        entry = next(e for e in entries if e["id"] == "colab-p-1")
        recs = {r["host_id"]: r for r in EP.tick(T0 + 1)}
        closed = EP._ended_entry(recs["colab-p-1"], {"proj-a"})

        c = CP.host_caps(cfg)
        self.assertEqual(c.tenancy, "colab_pool")
        self.assertEqual(CP.caps_of_entry(entry), c)
        self.assertEqual(CP.caps_of_entry(closed), c)
        self.assertLessEqual(len(entry["tags"]), CP.MAX_HOST_TAGS)
        self.assertFalse(CP.supports(c, "fleet_usage")[0])
        self.assertFalse(CP.supports(c, "fair_share")[0])
        self.assertFalse(entry.keys() - CP.HostEntry.__annotations__.keys())
        self.assertFalse(U._clean_host(entry, {"proj-a"}).keys() - U.HostView.__annotations__.keys())

    def test_compute_scope_and_http_routes_anti_enumeration(self) -> None:
        alice, bob, frank, boss = _ident("alice"), _ident("bob"), _ident("frank"), _ident("boss", "admin")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)

        PJ.set_compute("proj-b", ["colab:alice"], "bob", who=bob)
        sc_bob = PJ.compute_scope("proj-b", who=bob)
        self.assertEqual(sc_bob["colab_pools"], ["colab:alice"])
        self.assertIsNone(PJ.check_compute_target("proj-b", "colab:alice", who=bob))
        self.assertIsNotNone(PJ.check_compute_target("proj-b", "colab:alice", who=frank))

        # 走真实 HTTP Handler 路由验证对象权限与防枚举 403，且不放宽原有共有池限制
        srv = fixtures.board(self)
        port = srv.server_address[1]
        tok_alice = fixtures.make_token("alice", "user", ("read", "project"))
        tok_bob = fixtures.make_token("bob", "user", ("read", "project"))
        tok_frank = fixtures.make_token("frank", "user", ("read", "project"))
        tok_boss = fixtures.make_token("boss", "admin", ("read", "project", "admin"))
        self.assertEqual(_http_json(port, "GET", "/api/colab/pools/colab:alice", token=tok_alice)[0], 200)
        self.assertEqual(_http_json(port, "GET", "/api/colab/pools/colab:alice", token=tok_bob)[0], 200)
        self.assertEqual(_http_json(port, "GET", "/api/colab/pools/colab:alice", token=tok_frank)[0], 403)
        self.assertEqual(_http_json(port, "GET", "/api/colab/pools/colab:alice", token=tok_boss)[0], 403)
        self.assertEqual(_http_json(port, "POST", "/api/colab/pools/colab:alice/members/add", {"user": "carol"}, token=tok_bob)[0], 403)
        self.assertEqual(_http_json(port, "POST", "/api/colab/pools/colab:alice/members/add", {"user": "carol"}, token=tok_alice)[0], 200)
        self.assertEqual(_http_json(port, "POST", "/api/queue/new", {"project": "proj-b", "host": "colab:alice", "jobs": "net.txt"}, token=tok_bob)[0], 200)
        self.assertEqual(_http_json(port, "POST", "/api/queue/new", {"project": "proj-a", "host": "colab:alice", "jobs": "bad.txt"}, token=tok_boss)[0], 403)
        # 原有共有算力池仍维持 admin=True, lan=True
        r_pub = S.route_of("POST", "/api/pools/save")
        self.assertTrue(r_pub.admin and r_pub.lan)


class ColabPoolSmallUnitTest(SmallTest):
    def test_budget_wait_at_retry_cap_keeps_round_and_delay(self):
        from labmon.colab_pool.provider import launch_followup
        identity = dict(session_name="demo", instance_id="vm", endpoint="ep", host_id="host",
                        pool_id="pool", launch_retry=2, launch_probe_seq=3)
        cmd = dict(op="launch_worker", op_id="first", payload=dict(identity, project="demo"))
        ack = dict(identity, error_kind="probe_error", retryable=True, probe_stage="kernel_budget",
                   probe_cause="cooldown", exec_state="not_sent", probe_wait_s=37)
        next_cmd = launch_followup(cmd, ack, T0)
        self.assertEqual(next_cmd["retry_at"], T0 + 37)
        self.assertEqual(next_cmd["payload"], dict(cmd["payload"], launch_probe_seq=4, probe_only=False))
        self.assertIs(launch_followup(next_cmd, ack, T0 + 1), next_cmd)

    def test_launch_followup_replay_and_cap(self):
        from labmon.colab_pool.provider import launch_followup
        identity = dict(session_name="demo", instance_id="vm")
        cmd = dict(op="launch_worker", op_id="first", payload=identity)
        ack = dict(identity, error_kind="probe_error", retryable=True, exec_state="not_sent", probe_stage="upload_env")
        first = launch_followup(cmd, ack, T0)
        self.assertEqual(first["retry_at"], T0+5)
        self.assertIs(launch_followup(first, ack, T0+1), first)
        self.assertIs(launch_followup(cmd, dict(ack, instance_id="wrong"), T0), cmd)
        second = launch_followup(first, dict(ack, launch_retry=1), T0+6)
        self.assertIsNone(launch_followup(second, dict(ack, launch_retry=2), T0+12))
        probe = launch_followup(second, dict(ack, launch_retry=2, retryable=False), T0+12)
        self.assertTrue(probe["payload"]["probe_only"])

    def test_accel_specs_drive_host_and_history(self):
        from labmon import colab_host
        specs = CLP.model.COLAB_ACCEL_SPECS
        self.assertEqual(tuple(specs), CLP.VALID_COLAB_ACCELS)
        self.assertEqual(colab_host.SINGLE_SHAPE_ACCELS, {"L4", "G4", "H100", "V5E1", "V6E1"})
        for name, spec in specs.items():
            self.assertEqual(spec["fixed_high_mem"], name.upper() in colab_host.SINGLE_SHAPE_ACCELS)
            argv = colab_host.build_colab_new_argv("colab", "sample", accel=name, high_mem=True)
            self.assertEqual("--high-mem" in argv, spec["supports_high_mem"])
            if spec["type"] == "GPU":
                self.assertEqual(CLP.views._infer_vram_total_gib({"accel": name}), spec["vram_gb"])
        infer = CLP.views._infer_vram_total_gib
        self.assertEqual(infer({"accel": "G4"}), 96.0)
        self.assertEqual(infer({"gpu_models": ["RTX PRO 6000"]}), 96.0)
        self.assertEqual(infer({"accel": "G4", "vram_total": 92}), 92)
        self.assertEqual(infer({"accel": "A100-80GB"}), 80)
        self.assertEqual(infer({"gpu_models": ["V100"]}), 16)
        self.assertIsNone(infer({"accel": "CPU"}))

    def test_fixed_high_mem_targets(self):
        job = {"hints": {"high_mem": True}}
        for name in ("L4", "G4", "H100", "v5e1", "v6e1"):
            legacy = {"accel": name.upper(), "high_mem": True}
            fixed = {"accel": name, "high_mem": False}
            for strict in (True, False):
                self.assertEqual(CLP.normalize_colab_targets([legacy, fixed], strict=strict), [fixed])
                self.assertEqual(CLP.normalize_colab_targets([fixed, legacy], strict=strict), [fixed])
            self.assertEqual(CLP.normalize_colab_targets([f"{name}-hm"]), [fixed])
            self.assertEqual(CLP.colab_tier_key(legacy), CLP.colab_tier_key(dict(legacy, high_mem=False)))
            self.assertTrue(CLP.schedule._job_matches_card(job, fixed))
        for name in ("A100", "T4", "CPU"):
            high = {"accel": name, "high_mem": True}
            self.assertEqual(CLP.normalize_colab_targets([high]), [high])
        self.assertFalse(CLP.schedule._job_matches_card(job, {"accel": "T4", "high_mem": False}))
        with self.assertRaises(CLP.ColabPoolError):
            CLP.normalize_colab_targets(["T4", "T4"])
        self.assertEqual(len(CLP.normalize_colab_targets(["T4", {"accel": "T4", "high_mem": True}])), 2)

    def test_fixed_targets_retain_cooldown_and_ineligibility(self):
        grab = CLP.model._norm_colab_grab({
            "tier_cool": {"L4:std": 70, "L4:hm": 80, "T4:hm": 90},
            "ineligible_tiers": {"v5e1:hm": {"reason": "400"}},
        })
        self.assertEqual(grab["tier_cool"], {"L4:std": 80, "T4:hm": 90})
        self.assertEqual(grab["ineligible_tiers"], {"v5e1:std": {"reason": "400"}})
        self.assertEqual(CLP.colab_tier_key({"accel": "L4", "high_mem": True}), "L4:std")
        targets = CLP.normalize_colab_targets(["v5e1", "L4"])
        self.assertIsNone(CLP.grab._select_next_colab_tier(targets, grab, 75)[1])
        self.assertEqual(CLP.grab._select_next_colab_tier(targets, grab, 80)[1], targets[1])

    def test_invalid_high_mem_failures_do_not_block_standard_targets(self):
        targets = CLP.normalize_colab_targets(["G4", "H100"])
        for suffix in (":hm", "-hm"):
            with self.subTest(suffix=suffix):
                old = ["G4" + suffix, "H100" + suffix]
                grab = CLP.model._norm_colab_grab({
                    "ineligible_tiers": {k: {"reason": "400"} for k in [*old, "G4:std", "v5e1:hm"]},
                    "tier_cool": {old[0]: 100, old[1]: 100, "G4:std": 80, "v5e1:hm": 90},
                    "tier_transient_streak": {old[0]: 3, old[1]: 3, "G4:std": 1, "v5e1:hm": 2},
                })
                self.assertEqual(CLP.grab._select_next_colab_tier(targets, grab, 75), (2, targets[1], None))
                self.assertEqual(grab["ineligible_tiers"], {"G4:std": {"reason": "400"}, "v5e1:std": {"reason": "400"}})
                self.assertEqual(grab["tier_cool"], {"G4:std": 80, "v5e1:std": 90})
                self.assertEqual(grab["tier_transient_streak"], {"G4:std": 1, "v5e1:std": 2})

    def test_id_parsing_and_drive_summary_validation(self) -> None:
        self.assertEqual(CLP.colab_pool_id("Alice"), "colab:alice")
        self.assertTrue(CLP.is_colab_pool_id("colab:alice"))
        self.assertFalse(CLP.is_colab_pool_id("colab:"))
        self.assertFalse(CLP.is_colab_pool_id("pool:main"))
        self.assertEqual(CLP.colab_pool_owner("colab:alice"), "alice")
        ds = CLP.normalize_drive_summary(
            {"shared": 100, "by_user": [{"user": "alice", "bytes": 200}, {"user": "ghost", "bytes": 50}], "trash": 10},
            ["alice"],
        )
        self.assertEqual(ds["shared"], 100)
        self.assertEqual(ds["trash"], 10)
        self.assertTrue(ds["by_user"]["alice"]["in_pool"])
        self.assertFalse(ds["by_user"]["ghost"]["in_pool"])
        with self.assertRaises(CLP.ColabPoolError):
            CLP.normalize_drive_summary({"shared": -1}, ["alice"])


class ColabPoolRedTeamLifecycleAndMigrationTest(MediumTest):
    """覆盖红队报告第七节 P1-01/02/06/07/08/09/18 生命周期与迁移回归用例。"""

    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_delete_owner_blocked_with_member_work_and_preserves_ledger(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        EP.save_colab("alice", {"balance": 50.0, "rate": 5.0, "active": 1, "updated": T0}, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["b1 | echo 1"])
        ls = CLP.acquire_lease("colab:alice", "proj-b", "vm-del", holder="bob", t=T0)
        EP.save_colab("alice", {"balance": 45.0, "rate": 5.0, "active": 1, "updated": T0 + 3600}, t=T0 + 3600)

        with self.assertRaises(U.Denied) as ctx:
            U.remove("alice", "boss")
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(len(QCTL.ls_queues(bob, "proj-b", host="colab:alice")["queues"][0]["rows"]), 1)

        # 清空未完成任务与租约后允许删除池主，但历史账本独立保留不级联销毁
        CLP.release_lease(ls["lease_id"], t=T0 + 3610)
        QCTL.rm_jobs(bob, "proj-b", "colab:alice", "q.txt", ["b1"])
        U.remove("alice", "boss")
        with DB.colab_read_conn() as conn:
            assert conn is not None
            cnt = conn.execute("SELECT COUNT(*) FROM colab_cu_ledger WHERE pool_id = 'colab:alice'").fetchone()[0]
        self.assertGreater(cnt, 0)

    def test_revoke_member_cancels_queued_and_blocks_start_and_add(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["b_q | echo q", "b_r | echo r"])
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "b_r", host_id="vm-br", t=T0)

        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 5)
        with self.assertRaises(CLP.ColabPoolError) as c1:
            CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "b_q", host_id="vm-bq", submitted_by="bob", t=T0 + 6)
        self.assertEqual(c1.exception.code, 403)
        with self.assertRaises(QCTL.QueueError) as c2:
            QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["b_new | echo n"])
        self.assertEqual(c2.exception.code, 403)
        # 待跑任务被取消，在跑任务转 stopping
        with DB.colab_read_conn() as conn:
            assert conn is not None
            sts = dict(conn.execute("SELECT name, status FROM colab_jobs WHERE project = 'proj-b'").fetchall())
        self.assertEqual(sts["b_q"], "killed")
        self.assertEqual(sts["b_r"], "stopping")

    def test_kill_failure_blocks_retry_until_confirmed_and_requeue(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-miss", instance_id="i-m1", t=T0)

        # 找不到实例时停机失败：返回 409，保持 stopping 与 releasing，绝不允许直接重跑
        with self.assertRaises(QCTL.QueueError) as c_kill:
            QCTL.kill_job(alice, "proj-a", "colab:alice", "j1", requeue=True)
        self.assertEqual(c_kill.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as c_ret:
            QCTL.retry_jobs(alice, "proj-a", "colab:alice", "q.txt", job_names=["j1"])
        self.assertEqual(c_ret.exception.code, 409)

        # 实例退出确认后自动按 requeue=True 回到 queued 并释放旧租约
        self.assertEqual(CLP.confirm_instance_stopped("vm-miss", "i-m1", t=T0 + 10), 1)
        rows = QCTL.ls_queues(alice, "proj-a", host="colab:alice")["queues"][0]["rows"]
        self.assertEqual(rows[0]["raw_status"], "queued")
        self.assertNotEqual(att["attempt_id"], rows[0]["attempt_id"])

    def test_attempt_and_lease_cas_idempotency_and_capacity(self) -> None:
        alice = _ident("alice")
        CLP.update_pool_config("colab:alice", {"max_concurrent": 1}, who=alice, t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2"])
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-1", t=T0)
        # 同任务禁止重复启动；max_concurrent=1 禁止第二任务并发占槽
        with self.assertRaises(CLP.ColabPoolError):
            CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-2", t=T0 + 1)
        with self.assertRaises(CLP.ColabPoolError):
            CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-2", t=T0 + 1)

        # 终态不可逆：done 后再次调用 failed 幂等不改写
        f1 = CLP.record_attempt_finish(a1["attempt_id"], status="done", rc=0, t=T0 + 10)
        f2 = CLP.record_attempt_finish(a1["attempt_id"], status="failed", rc=1, t=T0 + 12)
        self.assertFalse(f1["already_finished"])
        self.assertTrue(f2["already_finished"])
        self.assertEqual(f2["status"], "done")
        # 已释放租约不可逆回 releasing；已过期租约自动回收不占槽
        self.assertFalse(CLP.release_lease(a1["lease_id"], state="releasing", t=T0 + 13))
        CLP.acquire_lease("colab:alice", "proj-a", "vm-exp", expires_at=T0 + 20, t=T0 + 15)
        l_ok = CLP.acquire_lease("colab:alice", "proj-a", "vm-new", t=T0 + 25)
        self.assertEqual(l_ok["state"], "active")

    def test_migration_crash_before_rename_idempotent_and_migrated_username(self) -> None:
        tmp = state_dir().parent.parent
        udir = state_dir() / "ephemeral" / "users"
        udir.mkdir(parents=True, exist_ok=True)
        # 1) 模拟提交后改名前崩溃：保留原文件并用户清空 drive，重启重迁仅改名不复活 drive
        legacy_p = udir / "alice.json"
        save_json(legacy_p, {"balance": 50.0, "updated": T0, "drive": {"remote": "gd", "total_gb": 100.0, "used_gb": 10.0, "free_gb": 90.0}})
        with mock.patch.object(CLP, "_rename_migrated_file", return_value=False):
            CLP.ensure_migrated()
        self.assertTrue(legacy_p.exists())
        EP.save_colab("alice", {"drive": None}, t=T0 + 5)
        self.assertIsNone(EP.get_colab("alice")["drive"])
        CLP.ensure_migrated()
        self.assertFalse(legacy_p.exists())
        self.assertIsNone(EP.get_colab("alice")["drive"])

        # 2) 合法用户名 a.migrated 不被 is_migrated_file 误判，正常迁移并冷备往返
        self.assertFalse(DB.is_migrated_file("a.migrated.json"))
        self.assertTrue(DB.is_migrated_file("a.migrated.json.migrated"))
        self.assertTrue(DB.is_migrated_file("a.migrated.json.migrated.1795000000"))
        save_json(udir / "a.migrated.json", {"balance": 33.5, "updated": T0})
        CLP._MIGRATED_DIR_SIG.clear()
        with mock.patch.dict(BK.DP.RUNNING, commit="test"):
            arc = BK.make(str(tmp))
        with mock.patch.object(SV, "installed", return_value=False):
            BK.restore(arc)
        self.assertEqual(EP.get_colab("a.migrated")["balance"], 33.5)

    def test_archive_rejects_new_work_and_delete_preserves_entry_on_active_lease(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        a = PJ.archived()
        a["proj-a"] = {"id": "proj-a", "title": "A", "t": int(T0), "revision": "r1", "by": "test", "regs": [], "skipped": []}
        PJ._save(a)
        with self.assertRaises(QCTL.QueueError) as c_add:
            QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["x | echo 1"])
        self.assertEqual(c_add.exception.code, 409)
        with self.assertRaises(CLP.ColabPoolError) as c_ls:
            CLP.acquire_lease("colab:alice", "proj-a", "vm-arch", t=T0 + 1)
        self.assertEqual(c_ls.exception.code, 409)


class ColabPoolRedTeamBillingQueueAndViewTest(MediumTest):
    """覆盖红队报告第七节 P1-03/04/10/11/12/13/14/15/16/17 与 P2-02/03/05/06 回归用例。"""

    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_out_of_order_balance_and_16_bucket_exact_conservation(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        # 1) 乱序余额及重复同步：100 -> 90 -> 95(旧) -> 90(重)，总计严格 10.0 CU
        EP.save_colab("alice", {"balance": 100.0, "rate": 5.0, "active": 1, "updated": T0 + 100}, t=T0 + 100)
        EP.save_colab("alice", {"balance": 90.0, "rate": 5.0, "active": 1, "updated": T0 + 200}, t=T0 + 200)
        EP.save_colab("alice", {"balance": 95.0, "rate": 5.0, "active": 1, "updated": T0 + 150}, t=T0 + 150)
        EP.save_colab("alice", {"balance": 90.0, "rate": 5.0, "active": 1, "updated": T0 + 200}, t=T0 + 200)
        self.assertAlmostEqual(CLP.cu_ledger("colab:alice", who=alice)["total_cu"], 10.0, places=4)
        self.assertEqual(EP.get_colab("alice")["balance"], 90.0)

        # 2) 16 桶等权微小消耗 0.0010 CU（充值跳变 0.06 CU/hr × 60s = 0.0010 CU）：万分之一 CU 整数严格守恒
        CLP.ensure_pool("bob", t=T0)
        CLP.update_pool_config("colab:bob", {"max_concurrent": 16}, who=_ident("bob"), t=T0)
        for i in range(16):
            CLP.acquire_lease("colab:bob", "proj-b", f"vm-b{i}", holder="bob", t=T0)
        EP.save_colab("bob", {"balance": 10.0, "rate": 0.06, "active": 16, "updated": T0}, t=T0)
        EP.save_colab("bob", {"balance": 20.0, "rate": 0.06, "active": 16, "updated": T0 + 60}, t=T0 + 60)
        led_b = CLP.cu_ledger("colab:bob", who=_ident("bob"))
        units = sum(int(round(r["cu"] * 10000)) for r in led_b["rows"])
        self.assertEqual(units, 10)
        self.assertTrue(all(r["cu"] >= 0 for r in led_b["rows"]))

    def test_ended_manual_instance_four_way_split_and_non_empty_usage(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        # 写入非空历史 usage 记录验证不重复累计
        DB.keep_usage("colab-old", [{"p": "proj-a", "q": EP.EPHEMERAL_QUEUE, "n": "old1", "t0": T0 - 3600, "t": T0 - 1800, "min": 30.0, "rc": 0, "cu_rate": 2.0}], t=T0)
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "active": 2, "updated": T0}, t=T0)
        # 手动实例区间内启动并结束（personal），池内同时有 pool_job、pool_idle 与 external（active=3 > 1）
        EP.push({"host_id": "colab-man", "instance_id": "i-m", "project": "proj-a", "cu_rate": 2.0, "started_at": T0, "jobs": [{"id": "m1", "status": "running", "start_ts": T0}]}, who="alice", who_role="user", t=T0 + 10)
        EP.push({"host_id": "colab-man", "instance_id": "i-m", "project": "proj-a", "closing": True, "jobs": [{"id": "m1", "status": "done", "start_ts": T0, "end_ts": T0 + 1800, "rc": 0}]}, who="alice", who_role="user", t=T0 + 1800)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["bj1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "bj1", host_id="vm-pj", cu_rate=4.0, t=T0)
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 1800)
        CLP.acquire_lease("colab:alice", "proj-a", "vm-idle", holder="alice", cu_rate=2.0, t=T0)

        EP.save_colab("alice", {"balance": 80.0, "rate": 10.0, "active": 3, "updated": T0 + 3600}, t=T0 + 3600)
        led = CLP.cu_ledger("colab:alice", who=alice)
        self.assertAlmostEqual(led["total_cu"], 20.0, places=4)
        for k in ("pool_job", "pool_idle", "personal", "external"):
            self.assertGreater(led["by_kind"][k], 0.0, k)
        # usage 表仅保留原有历史与手动任务，不含 colab_cu_ledger 拆账行
        u_names = {r["n"] for _h, r in DB.query_usage()}
        self.assertNotIn("bj1", u_names)
        self.assertIn("old1", u_names)

    def test_multi_pool_and_zero_vm_budget(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        CLP.ensure_pool("bob", t=T0)
        join_colab_pool("colab:bob", "alice", who=bob, t=T0)
        EP.save_colab("alice", {"balance": 60.0, "rate": 4.0, "active": 0, "updated": T0}, t=T0)
        EP.save_colab("bob", {"balance": 15.0, "rate": 0.0, "active": 0, "updated": T0}, t=T0)
        snap = {
            "hosts": [
                {"id": "colab:alice", "pool": True, "ephemeral": True, "colab_pool": "colab:alice", "ok": True},
                {"id": "colab:bob", "pool": True, "ephemeral": True, "colab_pool": "colab:bob", "ok": True},
            ],
            "lanes": [
                {"id": "colab:alice:q1.txt", "host": "colab:alice", "type": "colab_pool"},
                {"id": "colab:bob:q2.txt", "host": "colab:bob", "type": "colab_pool"},
            ],
            "jobs": [
                {"id": "a1", "lane": "colab:alice:q1.txt", "status": "queued", "est_min": 60},
                {"id": "b1", "lane": "colab:bob:q2.txt", "status": "queued", "est_min": 30},
            ],
        }
        cb = EP.colab_budget("proj-a", snap, T0 + 10, rates=False)
        self.assertIsNotNone(cb)
        assert cb is not None
        self.assertEqual(cb["queued_n"], 2)
        self.assertEqual(len(cb["pools"]), 2)
        by_p = {p["pool_id"]: p for p in cb["pools"]}
        self.assertEqual(by_p["colab:alice"]["queued_cu"], 4.0)
        self.assertEqual(by_p["colab:bob"]["queued_unknown"], ["b1"])

    def test_rm_strong_vs_afterany_and_par_window_retry_cycle_guards(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt", par=2)
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["a | echo a", "b | echo b # after=a", "cleanup | echo c # afterany=a"])
        # 普通 rm 强依赖阻断 409；级联只删强依赖保留 afterany
        with self.assertRaises(QCTL.QueueError) as c_rm:
            QCTL.rm_jobs(alice, "proj-a", "colab:alice", "q.txt", ["a"])
        self.assertEqual(c_rm.exception.code, 409)
        res = QCTL.rm_jobs(alice, "proj-a", "colab:alice", "q.txt", ["a"], cascade_after=True)
        self.assertEqual(res["removed"], ["a", "b"])
        self.assertEqual([r["name"] for r in QCTL.ls_queues(alice, "proj-a", host="colab:alice")["queues"][0]["rows"]], ["cleanup"])

        # par=2 允许两行都等后面的 y
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["x | echo x # after=y", "z1 | echo z1 # afterany=y", "y | echo y"])
        # 失败任务 a(after=z) 在补入 z(after=a) 后重跑制造环必须被拒 400
        QCTL.new_queue(alice, "proj-a", "colab:alice", "cyc.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "cyc.txt", ["a | echo a # after=z"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "cyc.txt", "a", host_id="vm-c1", t=T0)
        CLP.record_attempt_finish(att["attempt_id"], status="failed", rc=1, t=T0 + 5)
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "cyc.txt", ["z | echo z # after=a"])
        with self.assertRaises(QCTL.QueueError) as c_ret:
            QCTL.retry_jobs(alice, "proj-a", "colab:alice", "cyc.txt", job_names=["a"])
        self.assertEqual(c_ret.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as c_fa:
            QCTL.retry_jobs(alice, "proj-a", "colab:alice", "cyc.txt", all_failed=True, force=True)
        self.assertEqual(c_fa.exception.code, 400)

    def test_progress_overwrites_before_log_tail(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-1", attempt_id="att-1", t=T0)
        text = "old\nerror\r\n" + "10%\r" * 300 + "100%\r\n"
        CLP.record_attempt_finish("att-1", status="failed", rc=2, log_text=text, t=T0 + 5)
        result = QCTL.read_job_log(alice, "proj-a", "colab:alice", "q.txt", "j1", lines=2)
        self.assertEqual(result["text"], "error\n100%")
        self.assertTrue(result["truncated"])

    def test_attempt_history_isolation_log_truncation_and_sqlite_deps_precedence(self) -> None:
        alice = _ident("alice")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2 # afterany=j1"])
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-1", attempt_id="att-1", t=T0)
        CLP.record_attempt_finish(a1["attempt_id"], status="failed", rc=2, log_text="first\n" + "X" * 70000, t=T0 + 5)

        # 重跑后启动 A2（无日志）：A2 日志绝不返回 A1 的 "first"；A1 按 attempt_id 仍可查终态与截断日志
        QCTL.retry_jobs(alice, "proj-a", "colab:alice", "q.txt", job_names=["j1"])
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-2", attempt_id="att-2", t=T0 + 10)
        log2 = QCTL.read_job_log(alice, "proj-a", "colab:alice", "q.txt", "j1")
        self.assertNotIn("first", log2["text"])
        log1 = QCTL.read_job_log(alice, "proj-a", "colab:alice", "q.txt", "j1", attempt_id="att-1")
        self.assertTrue(log1["truncated"])
        cfg = CF.load(PJ.cfg_file("proj-a"))
        jw = WT.JobWatch(cfg, PJ.out_dir("proj-a"), ["j1"], viewer="alice")
        jw.attempts[("proj-a", "j1")] = "att-1"
        self.assertEqual(jw.check()[("proj-a", "j1")]["st"], "failed")

        # 软依赖 deps/deps_any 对齐 worker 契约，且 SQLite done 优先于旧项目快照 pending
        CLP.record_attempt_finish("att-2", status="done", rc=0, t=T0 + 20)
        save_json(PJ.out_dir("proj-a") / "snapshot.json", {
            "id": "proj-a", "generated": T0 + 12,
            "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice", "type": "colab_pool"}],
            "jobs": [{"id": "j1", "lane": "colab:alice:q.txt", "host": "colab:alice", "status": "queued"}],
        })
        ds = WT.board_deps_snapshot({}, projects={"proj-a"}, t=T0 + 25)
        self.assertEqual(ds["jobs"][("proj-a", "j1")]["st"], "done")
        self.assertEqual(ds["lanes"][0]["deps"]["j2"], [["proj-a", "j1"]])
        self.assertEqual(ds["lanes"][0]["deps_any"]["j2"], [["proj-a", "j1"]])

    def test_snapshot_viewer_filter_precise_dedup_virtual_caps_and_drive_strict(self) -> None:
        alice, bob, boss = _ident("alice"), _ident("bob"), _ident("boss", "admin")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["mat1 | echo m"])
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "mat1", host_id="vm-mix", instance_id="i-mix", t=T0)
        EP.push({"host_id": "vm-mix", "instance_id": "i-mix", "project": "proj-b", "jobs": [
            {"id": "mat1", "status": "running", "start_ts": T0},
            {"id": "normal1", "status": "running", "start_ts": T0},
        ]}, who="bob", who_role="user", t=T0 + 1)

        # 精准去重：仅移除 mat1，保留同机普通任务 normal1
        cfg = dict(CF.load(PJ.cfg_file("proj-b")), hosts=[{"id": "vm-mix", "label": "Mix", "ephemeral": True, "colab_pool": "colab:alice", "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}],
                   queues=[{"id": "ephemeral:vm-mix", "host": "vm-mix", "root": "ephemeral/vm-mix", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""}])
        snap = CL.build(cfg, {"vm-mix": EP.as_probe("vm-mix", T0 + 2)}, PJ.out_dir("proj-b"), t=T0 + 2)
        self.assertIn("normal1", [j["id"] for j in snap["jobs"] if j["lane"] == "ephemeral:vm-mix"])
        self.assertEqual([j["id"] for j in snap["jobs"] if j["lane"] == "colab:alice:q.txt"], ["mat1"])

        # 虚拟池主机能力等价且隔离 fleet_usage
        v_host = next(h for h in snap["hosts"] if h["id"] == "colab:alice")
        vc = CP.caps_of_entry(v_host)
        self.assertEqual(vc.tenancy, "colab_pool")
        self.assertFalse(CP.supports(vc, "fleet_usage")[0])

        # 读取时按当前查看者裁剪：非成员管理员与被撤权成员均看不到 colab:alice
        self.assertEqual([ln for ln in CLP.filter_project_snapshot_for_viewer(snap, boss)["lanes"] if ln.get("host") == "colab:alice"], [])
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 3)
        self.assertEqual([ln for ln in CLP.filter_project_snapshot_for_viewer(snap, bob)["lanes"] if ln.get("host") == "colab:alice"], [])

        # Drive 严格校验（拒浮点/缺 bytes/大小写重名）且余额与 Drive 增量合并互不覆盖
        for bad in ({"shared": 1.5}, {"by_user": {"alice": {}}}, {"by_user": {"Alice": 1, "alice": 2}}):
            with self.assertRaises(CLP.ColabPoolError):
                CLP.normalize_drive_summary(bad, ["alice"])
        CLP.save_drive_summary("colab:alice", {"shared": 50, "by_user": {"bob": {"bytes": 10}}, "trash": 5}, who=alice, t=T0 + 4)
        EP.save_colab("alice", {"balance": 77.0, "updated": T0 + 5}, t=T0 + 5)
        st = EP.get_colab("alice")
        self.assertEqual(st["balance"], 77.0)
        self.assertEqual(st["drive_summary"]["shared"], 50)
        self.assertFalse(st["drive_summary"]["by_user"]["bob"]["in_pool"])


class ColabPoolRecheckRegressionTest(MediumTest):
    """覆盖二轮独立审计全部 9 项 P1 与 7 项 P2 的回归单测。"""

    def setUp(self) -> None:
        _seed_accounts_and_projects(self)

    def test_redelivery_refreshes_batch_after_restart(self):
        pid = "colab:alice"
        CLP.ensure_pool("alice", t=T0)
        for gen in (2, 3):
            AG.provider_enqueue(pid, "ping", {}, op_id=str(gen), control_gen=gen, t=T0)
        first = AG.provider_poll(pid, timeout=0, t=T0)["commands"]
        self.assertEqual([cmd["control_gen"] for cmd in first], [2, 3])
        AG.provider_ack(pid, dict(op="ping", op_id="3", ok=True), provider_id="p1", t=T0+1)
        AG._PROV_HUBS.clear()
        AG.provider_enqueue(pid, "ping", {}, op_id="4", control_gen=4, t=T0+2)
        batch = AG.provider_poll(pid, timeout=0, redeliver_s=30, t=T0+31)["commands"]
        self.assertEqual([cmd["op_id"] for cmd in batch], ["2", "4"])
        low, high = [cmd["control_gen"] for cmd in batch]
        self.assertGreater(low, 3)
        self.assertGreater(high, low)
        saved = load_json(AG._provider_outbox_file(pid), {})
        self.assertEqual(saved["max_delivered_gen"], high)
        self.assertEqual(saved["items"]["2"]["control_gen"], low)

    def test_p1_1_3_remove_user_no_deadlock_and_single_lock_stop(self) -> None:
        from labmon import util as UT
        now_t = UT.now()
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=now_t)
        join_colab_pool("colab:alice", "bob", who=alice, t=now_t)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["run1 | echo r"])
        EP.push({"host_id": "vm-dl", "instance_id": "i-dl", "project": "proj-b",
                 "jobs": [{"id": "run1", "status": "running", "start_ts": now_t}]}, who="bob", who_role="user", t=now_t)
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "run1", host_id="vm-dl", instance_id="i-dl", t=now_t)
        # P1-1：删除仍在池内跑任务的成员不与 EP._LOCK 嵌套死锁，且下发 want_stop
        EP.remove_user_colab("bob")
        self.assertNotIn("bob", CLP.get_pool("colab:alice", for_viewer=alice)["members"])
        rec = next(r for r in EP._load_all_cached() if r["host_id"] == "vm-dl")
        self.assertTrue(rec.get("want_stop"))

        # P1-3：request_stop_for_attempt 在单次 _LOCK 内完成核对与写停机，且实例换新时绝不误停
        EP.push({"host_id": "vm-sw", "instance_id": "i1", "project": "proj-a",
                 "jobs": [{"id": "a1", "status": "running", "start_ts": T0}]}, who="alice", who_role="user", t=T0 + 1)
        lock_entries = {"n": 0}
        orig_locked = EP._locked

        from contextlib import contextmanager

        @contextmanager
        def _count_lock():
            lock_entries["n"] += 1
            with orig_locked():
                yield

        with mock.patch.object(EP, "_locked", side_effect=_count_lock):
            r_ok = EP.request_stop_for_attempt("vm-sw", instance_id="i1", who="alice", t=T0 + 2)
        self.assertEqual(lock_entries["n"], 1)
        self.assertTrue(r_ok["sent"])
        # 换为新实例 i2 后再用旧 i1 请求停止，必须拒绝且不写 want_stop
        EP.push({"host_id": "vm-sw", "instance_id": "i2", "project": "proj-a",
                 "jobs": [{"id": "a2", "status": "running", "start_ts": T0 + 3}]}, who="alice", who_role="user", t=T0 + 3)
        r_bad = EP.request_stop_for_attempt("vm-sw", instance_id="i1", who="alice", t=T0 + 4)
        self.assertIn("error", r_bad)
        rec2 = next(r for r in EP._load_all_cached() if r["host_id"] == "vm-sw")
        self.assertFalse(rec2.get("want_stop"))

    def test_p1_2_revoke_clears_requeue_and_blocks_retry(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["j_req | echo 1", "j_fail | echo 2"])
        a_req = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "j_req", host_id="vm-r1", instance_id="i-r1", t=T0)
        a_fail = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "j_fail", host_id="vm-r2", instance_id="i-r2", t=T0)
        CLP.record_attempt_finish(a_fail["attempt_id"], status="failed", rc=1, t=T0 + 2)
        # j_req 带 requeue=True 进入 stopping（未确认），随后撤权 bob
        CLP.queue_kill(
            bob, "proj-b", "colab:alice", "j_req", requeue=True,
            stop_fn=lambda *a, **kw: {"confirmed": False, "sent": True}, t=T0 + 3,
        )
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 4)
        # 停机确认后不得回到 queued，必须落终态 killed
        CLP.record_attempt_finish(a_req["attempt_id"], status="killed", rc=143, t=T0 + 5)
        rows = {j["name"]: j for j in CLP.queue_ls(alice, "proj-b", pool_id="colab:alice")[0]["rows"]}
        self.assertEqual(rows["j_req"]["status"], "failed")
        self.assertEqual(rows["j_req"]["rc"], 143)
        # 批量 --all-failed 跳过原提交者已撤权的任务，显式 --job 拒绝 409
        res_all = CLP.queue_retry(alice, "proj-b", "colab:alice", "q.txt", all_failed=True, t=T0 + 6)
        self.assertEqual(res_all["retried"], [])
        with self.assertRaises(CLP.ColabPoolError) as cm:
            CLP.queue_retry(alice, "proj-b", "colab:alice", "q.txt", job_names=["j_fail"], t=T0 + 7)
        self.assertEqual(cm.exception.code, 409)

    def test_p1_4_5_expired_lease_holds_slot_and_fair_cu_split(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 1}, who=alice, t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2"])
        # P1-4：j1 租约到期但尝试未确认结束前继续占槽，不能启动 j2
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-1", expires_at=T0 + 30, t=T0)
        with self.assertRaises(CLP.ColabPoolError) as cm:
            CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-2", t=T0 + 60)
        self.assertEqual(cm.exception.code, 409)
        CLP.record_attempt_finish(a1["attempt_id"], status="killed", rc=143, t=T0 + 65)
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-2", t=T0 + 66)
        CLP.record_attempt_finish(a2["attempt_id"], status="done", rc=0, t=T0 + 70)

        # P1-5：两台等速实例各占 30 秒，延迟回收到期租约仍按真实到期边界严格 5.0 / 5.0 拆账
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=T0 + 100)
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "updated": T0 + 100}, t=T0 + 100)
        l1 = CLP.acquire_lease("colab:alice", "proj-a", "vm-c1", holder="alice", cu_rate=5.0, expires_at=T0 + 130, t=T0 + 100)
        l2 = CLP.acquire_lease("colab:alice", "proj-a", "vm-c2", holder="alice", cu_rate=5.0, expires_at=T0 + 160, t=T0 + 130)
        CLP.release_lease(l1["lease_id"], state="expired", t=T0 + 190)
        CLP.release_lease(l2["lease_id"], state="released", t=T0 + 160)
        EP.save_colab("alice", {"balance": 90.0, "rate": 0.0, "updated": T0 + 190}, t=T0 + 190)
        led = CLP.cu_ledger("colab:alice", who=alice, since=T0 + 100)
        by_host = {r["host_id"]: r["cu"] for r in led["rows"] if r["host_id"]}
        self.assertAlmostEqual(by_host["vm-c1"], 5.0, places=3)
        self.assertAlmostEqual(by_host["vm-c2"], 5.0, places=3)

    def test_p1_6_8_reused_host_isolation_and_deleted_project_guard(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["mat1 | echo m"])
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "mat1", host_id="vm-re", instance_id="i-old", t=T0)
        # P1-6：同名 vm-re 复用为新实例 i-new 后，不得被旧租约认领到 colab:alice 或去重删掉普通任务 mat1
        EP.push({"host_id": "vm-re", "instance_id": "i-new", "project": "proj-b",
                 "jobs": [{"id": "mat1", "status": "running", "start_ts": T0 + 1}]}, who="bob", who_role="user", t=T0 + 1)
        rec_new = next(r for r in EP._load_all_cached() if r["host_id"] == "vm-re")
        from labmon.colab_pool import ownership
        lease = ownership.matching_lease(rec_new, CLP.active_pool_hosts_map(t=T0 + 1))
        self.assertIsNone(lease)
        self.assertEqual(ownership.instance_pool(rec_new, lease, U.owner_of), "colab:bob")
        self.assertFalse(ownership.is_colab_instance(rec_new, lease))
        cfg = dict(CF.load(PJ.cfg_file("proj-b")), hosts=[{"id": "vm-re", "label": "Re", "ephemeral": True, "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}],
                   queues=[{"id": "ephemeral:vm-re", "host": "vm-re", "root": "ephemeral/vm-re", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""}])
        snap = CL.build(cfg, {"vm-re": EP.as_probe("vm-re", T0 + 2)}, PJ.out_dir("proj-b"), t=T0 + 2)
        self.assertIn("mat1", [j["id"] for j in snap["jobs"] if j["lane"] == "ephemeral:vm-re"])

        # P1-8：项目永久删除后禁止再签新租约
        PJ.put_config("proj-del", 'id = "proj-del"\ntitle = "待删"\n', owner="alice")
        arch_d = PJ.archived()
        arch_d["proj-del"] = {"id": "proj-del", "title": "待删", "t": int(T0), "revision": "r1", "by": "boss", "regs": [], "skipped": []}
        PJ._save(arch_d)
        PJ.delete("proj-del", "r1", "boss", lambda: None)
        with self.assertRaises(CLP.ColabPoolError) as cm:
            CLP.acquire_lease("colab:alice", "proj-del", "vm-ghost", holder="alice", t=T0 + 5)
        self.assertIn(cm.exception.code, (404, 409))

    def test_p1_7_9_cross_host_dep_and_full_revocation_convergence(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-1", t=T0)
        CLP.record_attempt_finish(a1["attempt_id"], status="done", rc=0, t=T0 + 5)
        # P1-7：另一台主机 h1 上存在更新鲜的同名 running 任务时，SQLite 旧 done 不得覆盖它
        ov_snap = {"generated": T0 + 20, "hosts": [{
            "id": "h1", "ok": True, "worker_up": True,
            "status": {"t": T0 + 20, "todo": [{"project": "proj-a", "jobs": ["j1"], "deps": {}, "par": 1}]},
        }]}
        ds = WT.board_deps_snapshot(ov_snap, projects={"proj-a"}, t=T0 + 20)
        self.assertEqual(ds["jobs"][("proj-a", "j1")]["st"], "pending")
        self.assertEqual(ds["jobs"][("proj-a", "j1")]["host"], "h1")

        # P1-9a：撤权后总览 _clean_proj_compute 清理旧池 lanes/quiet/compute.stale
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 21)
        p_raw = {
            "id": "proj-b",
            "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice"}, {"id": "h1:q.txt", "host": "h1"}],
            "quiet": [{"id": "colab:alice:q.txt", "host": "colab:alice"}],
            "compute": {"colab_pools": ["colab:alice"], "stale": ["colab:alice", "h1"], "configured": ["colab:alice", "h1"]},
        }
        cleaned = U._clean_proj_compute(p_raw, my_colab_pools=CLP.user_pool_ids(bob))
        self.assertEqual([ln["host"] for ln in cleaned["lanes"]], ["h1"])
        self.assertEqual(cleaned["quiet"], [])
        self.assertEqual(cleaned["compute"]["stale"], ["h1"])

        # P1-9b：普通 wait_check 按 viewer 过滤未授权 Colab 告警；无主项目对合法成员重建池任务
        save_json(PJ.out_dir("proj-b") / "snapshot.json", {
            "id": "proj-b", "generated": T0 + 25, "hosts": [{"id": "colab:alice", "colab_pool": "colab:alice"}],
            "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice", "type": "colab_pool"}],
            "alerts": [{"key": "colab_budget:alice:short", "msg": "预算不足", "to": "both"}],
        })
        cfg_b = CF.load(PJ.cfg_file("proj-b"))
        al_bob = WT.wait_check(cfg_b, PJ.out_dir("proj-b"), WT.state_file(PJ.out_dir("proj-b")), commit=False, viewer="bob")
        self.assertNotIn("colab_budget:alice:short", al_bob)
        PJ.put_config("proj-free", 'id = "proj-free"\ntitle = "无主"\n', owner=None)
        QCTL.new_queue(alice, "proj-free", "colab:alice", "f.txt")
        QCTL.add_jobs(alice, "proj-free", "colab:alice", "f.txt", ["fj1 | echo f"])
        empty_snap = {"id": "proj-free", "generated": T0 + 30, "hosts": [], "lanes": [], "jobs": [], "summary": {"total": 0, "queued": 0}}
        v_alice = CLP.filter_project_snapshot_for_viewer(empty_snap, alice)
        v_bob = CLP.filter_project_snapshot_for_viewer(empty_snap, bob)
        self.assertEqual([j["id"] for j in v_alice["jobs"]], ["fj1"])
        self.assertEqual(v_bob["jobs"], [])

    def test_p2_metrics_log_target_budget_drive_and_before_deps(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        CLP.ensure_pool("bob", t=T0)
        # P2-1：按 metrics_updated 独立拒绝乱序旧 rate 样本
        EP.save_colab("alice", {"balance": 50.0, "rate": 2.0, "updated": T0 + 100}, t=T0 + 100)
        EP.save_colab("alice", {"rate": 8.0, "updated": T0 + 300}, t=T0 + 300)
        EP.save_colab("alice", {"rate": 3.0, "updated": T0 + 200}, t=T0 + 200)
        self.assertEqual(EP.get_colab("alice")["rate"], 8.0)

        # P2-2 & P2-3：跨清单日志隔离 + HTTP 透传 attempt_id + colab:<owner>:<jobs> HTTP 放行
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q1.txt")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q2.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["same | echo 1"])
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q2.txt", ["same | echo 2"])
        a_q1 = CLP.record_attempt_start("colab:alice", "proj-a", "q1.txt", "same", host_id="vm-q1", attempt_id="att-q1", t=T0)
        CLP.record_attempt_finish(a_q1["attempt_id"], status="done", rc=0, log_text="log-from-q1", t=T0 + 5)
        with self.assertRaises(CLP.ColabPoolError) as cm:
            CLP.queue_log(alice, "proj-a", "colab:alice", "q2.txt", "same", attempt_id="att-q1")
        self.assertEqual(cm.exception.code, 404)
        a_q2 = CLP.record_attempt_start("colab:alice", "proj-a", "q2.txt", "same", host_id="vm-q2", attempt_id="att-q2", t=T0 + 6)
        self.assertEqual(a_q2["attempt_id"], "att-q2")

        alice_tok = U.token_add("alice", "cli", ["read", "project"])[0]
        srv = fixtures.board(self)
        port = srv.server_port
        code, res_log = _http_json(port, "GET", "/api/queue/log?project=proj-a&host=colab:alice&jobs=q1.txt&job=same&attempt_id=att-q1", token=alice_tok)
        self.assertEqual(code, 200)
        self.assertIn("log-from-q1", res_log["text"])
        code_k, res_k = _http_json(port, "POST", "/api/queue/kill", {"project": "proj-a", "host": "colab:alice:q2.txt", "job": "same"}, token=alice_tok)
        # 停机因 vm-q2 未上线返回 409，证明已通过 HTTP 前置 colab:<owner>:<jobs> 鉴权与分发
        self.assertEqual(code_k, 409)
        self.assertIn("stopping", res_k.get("error", ""))

        # P2-4：多池同名未知估时任务不丢计数；P2-5：Drive 8 KiB 预算截断；P2-6：删除旧路径函数且复用跨机终态
        s_bud = EP.summarize_colab_budget_pools([
            {"pool_id": "colab:alice", "queued_n": 1, "queued_cu": 0.0, "queued_unknown": ["same"]},
            {"pool_id": "colab:bob", "queued_n": 1, "queued_cu": 0.0, "queued_unknown": ["same"]},
        ])
        self.assertEqual(s_bud["queued_n"], 2)
        self.assertEqual(len(s_bud["queued_unknown"]), 2)
        big_users = {f"u{i:03d}": {"bytes": (i + 1) * 10} for i in range(400)}
        ds_big = CLP.normalize_drive_summary({"shared": 1, "by_user": big_users, "trash": 0}, [f"u{i:03d}" for i in range(400)])
        self.assertTrue(ds_big.get("truncated"))
        self.assertLessEqual(len(json.dumps(ds_big, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), CLP.DRIVE_SUMMARY_MAX_BYTES)
        self.assertFalse(hasattr(EP, "_user_colab_file"))
        with mock.patch.object(WT, "board_deps_snapshot", return_value={"t": T0, "jobs": {("proj-a", "ext_ok"): {"st": "done"}}, "lanes": []}):
            CLP._check_before_deps_guard([{"name": "m1", "hints": {"deps": ["ext_ok"]}}], "proj-a", {"m1"}, set(), set(), "head")

    def test_final_p1_1_2_3_expired_commit_strict_id_and_instance_cu(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 1}, who=alice, t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2"])
        # 终审 P1-1：租约到期签第二单抛 409 时，到期收敛仍独立提交，随后退出确认返回 1 并释放槽位
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-e1", instance_id="i-e1", expires_at=T0 + 30, t=T0)
        with self.assertRaises(CLP.ColabPoolError) as cm:
            CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-e2", instance_id="i-e2", t=T0 + 60)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(CLP.confirm_instance_stopped("vm-e1", "i-e1", t=T0 + 65), 1)
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-e2", instance_id="i-e2", t=T0 + 66)
        CLP.record_attempt_finish(a2["attempt_id"], status="done", rc=0, t=T0 + 70)

        # 终审 P1-2：旧尝试未绑 instance_id 且新实例无 attempt_id 时，拒绝停机与拒绝去重
        EP.push({"host_id": "vm-id", "instance_id": "i-new", "project": "proj-a",
                 "jobs": [{"id": "same", "status": "running", "start_ts": T0 + 71}]}, who="alice", who_role="user", t=T0 + 71)
        r_stop = EP.request_stop_for_attempt("vm-id", instance_id=None, attempt_id="att-old", who="alice", t=T0 + 72)
        self.assertIn("error", r_stop)
        self.assertFalse(next(r for r in EP._load_all_cached() if r["host_id"] == "vm-id").get("want_stop"))
        fake_snap = {"hosts": [{"id": "vm-id", "instance_id": "i-new"}], "lanes": [{"id": "ephemeral:vm-id", "host": "vm-id", "type": "ephemeral"}],
                     "jobs": [{"id": "same", "lane": "ephemeral:vm-id", "host": "vm-id", "status": "running"}]}
        CLP.strip_materialized_lanes(fake_snap, {("vm-id", None, "same", "att-old")})
        self.assertEqual([j["id"] for j in fake_snap["jobs"]], ["same"])

        # 终审 P1-3：同 host_id 先后运行旧池任务与新个人实例各 30s，按 instance_id 严格拆成 5.0 / 5.0 CU
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["jp | echo p"])
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "updated": T0 + 100}, t=T0 + 100)
        ap = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "jp", host_id="vm-cu", instance_id="i-pool", cu_rate=5.0, t=T0 + 100)
        CLP.record_attempt_finish(ap["attempt_id"], status="done", rc=0, t=T0 + 130)
        from labmon.colab_pool.ownership import UsageSample
        pers_rec = {"colab_instance": True, "host_id": "vm-cu", "instance_id": "i-pers", "project": "proj-a", "billing_kind": "personal",
                    "state": "down", "started_at": T0 + 130, "ended_at": T0 + 160, "cu_rate": 5.0}
        CLP.save_provider_state("alice", {}, patch={"balance": 90.0, "rate": 0.0, "updated": T0 + 160}, explicit_updated=True, sample=UsageSample([pers_rec]), t=T0 + 160)
        led = CLP.cu_ledger("colab:alice", who=alice, since=T0 + 100)
        self.assertAlmostEqual(led["by_kind"]["pool_job"], 5.0, places=3)
        self.assertAlmostEqual(led["by_kind"]["personal"], 5.0, places=3)

    def test_final_p1_4_5_reused_host_dep_and_ownerless_budget_privacy(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-reuse", attempt_id="att-old", t=T0)
        CLP.record_attempt_finish(a1["attempt_id"], status="done", rc=0, t=T0 + 5)
        # 终审 P1-4：复用同一物理 host_id 的新 worker pending 不得被旧 SQLite done 覆盖
        ov_snap = {"generated": T0 + 20, "hosts": [{
            "id": "vm-reuse", "ok": True, "worker_up": True,
            "status": {"t": T0 + 20, "todo": [{"project": "proj-a", "jobs": ["j1"], "deps": {}, "par": 1}]},
        }]}
        ds = WT.board_deps_snapshot(ov_snap, projects={"proj-a"}, t=T0 + 20)
        self.assertEqual(ds["jobs"][("proj-a", "j1")]["st"], "pending")

        # 终审 P1-5：无主项目为普通池成员重建预算时，严格剥离池主个人 subscription/drive/next_lot/pre_open/waste
        EP.save_colab("alice", {
            "balance": 60.0, "rate": 4.0, "updated": T0 + 25,
            "subscription": {"grant_day": 10, "monthly_cu": 100.0},
            "drive": {"remote": "gdrive", "total_gb": 100.0, "used_gb": 20.0, "free_gb": 80.0},
        }, t=T0 + 25)
        PJ.put_config("proj-free2", 'id = "proj-free2"\ntitle = "无主2"\n', owner=None)
        QCTL.new_queue(alice, "proj-free2", "colab:alice", "f.txt")
        QCTL.add_jobs(alice, "proj-free2", "colab:alice", "f.txt", ["fj | echo f"])
        empty_snap = {"id": "proj-free2", "generated": T0 + 30, "hosts": [], "lanes": [], "jobs": [], "summary": {"total": 0}}
        v_bob = CLP.filter_project_snapshot_for_viewer(empty_snap, bob)
        cb_bob = v_bob["colab_budget"]
        self.assertEqual(cb_bob["balance"], 60.0)
        for priv_k in ("subscription", "drive", "next_lot", "pre_open", "waste"):
            self.assertNotIn(priv_k, cb_bob)
            self.assertNotIn(priv_k, cb_bob["pools"][0])
        v_alice = CLP.filter_project_snapshot_for_viewer(empty_snap, alice)
        self.assertIsNotNone(v_alice["colab_budget"].get("subscription"))
        self.assertIsNotNone(v_alice["colab_budget"].get("drive"))

    def test_final_p2_1_2_3_4_kill_result_ls_target_drive_trunc_and_move_snap(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["k1 | echo k"])
        CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "k1", host_id="vm-k", instance_id="i-k", t=T0)
        # 终审 P2-1：kill(requeue=True) 确认期间撤权后，接口与审计均反映真实落盘终态 killed
        def _revoke_then_confirm(*_a, **_kw):
            CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 2)
            return {"confirmed": True, "sent": True}

        kres = CLP.queue_kill(bob, "proj-b", "colab:alice", "k1", requeue=True, stop_fn=_revoke_then_confirm, t=T0 + 3)
        self.assertEqual(kres["status"], "killed")
        self.assertFalse(kres["requeue"])
        self.assertNotIn("重新排队", kres["out"])

        # 终审 P2-2：queue ls 支持 colab:<owner>:<jobs> 消歧格式
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q1.txt")
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q2.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q1.txt", ["dep_x | echo d", "head | echo h", "m1 | echo m # after=dep_x"])
        ls_res = QCTL.ls_queues(alice, "proj-a", host="colab:alice:q1.txt")
        self.assertEqual([q["jobs"] for q in ls_res["queues"]], ["q1.txt"])

        # 终审 P2-3：Drive 截断标记 truncated=True 持久化并在再次读取时保留
        big_u = {f"u{i:03d}": {"bytes": (i + 1) * 10} for i in range(400)}
        CLP.save_drive_summary("colab:alice", {"shared": 1, "by_user": big_u, "trash": 0}, who=alice, t=T0 + 5)
        self.assertTrue(CLP.get_provider_state("alice")["drive_summary"].get("truncated"))

        # 终审 P2-4：move --before 透传实时看板快照，另一主机活跃 pending 时拒绝插队
        from labmon import util as UT
        now_t = UT.now()
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q_mv.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q_mv.txt", ["head | echo h", "mv_j | echo m # after=dep_x"])
        ad = CLP.record_attempt_start("colab:alice", "proj-a", "q1.txt", "dep_x", host_id="vm-d", t=now_t - 20)
        CLP.record_attempt_finish(ad["attempt_id"], status="done", rc=0, t=now_t - 10)
        live_snap = {"generated": now_t, "hosts": [{
            "id": "h1", "ok": True, "worker_up": True,
            "status": {"t": now_t, "todo": [{"project": "proj-a", "jobs": ["dep_x"], "deps": {}, "par": 1}]},
        }]}
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(alice, "proj-a", "colab:alice", "q_mv.txt", "colab:alice", "q_mv.txt", ["mv_j"], before="head", snap=live_snap)
        self.assertEqual(cm.exception.code, 400)

    def test_r1_p1_1_overview_host_and_ended_visibility_enforces_pool_membership(self) -> None:
        alice, bob, boss = _ident("alice"), _ident("bob"), _ident("boss", "admin")
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 4}, who=alice, t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        PJ.put_config("proj-free3", 'id = "proj-free3"\ntitle = "无主3"\n', owner=None)
        CLP.acquire_lease("colab:alice", "proj-b", "vm-ov-1", holder="bob", instance_id="i-ov1", t=T0)
        CLP.acquire_lease("colab:alice", "proj-b", "vm-ov-end", holder="bob", instance_id="i-ove", t=T0)
        CLP.acquire_lease("colab:alice", "proj-free3", "vm-ov-free", holder="alice", instance_id="i-ovf", t=T0)
        EP.push({"host_id": "vm-ov-1", "instance_id": "i-ov1", "project": "proj-b",
                 "jobs": [{"id": "j1", "status": "running", "start_ts": T0}]}, who="bob", who_role="user", t=T0)
        EP.push({"host_id": "vm-ov-end", "instance_id": "i-ove", "project": "proj-b",
                 "closing": True, "released": True, "jobs": [{"id": "j2", "status": "done", "start_ts": T0, "end_ts": T0 + 1}]},
                who="bob", who_role="user", t=T0 + 1)
        EP.push({"host_id": "vm-ov-free", "instance_id": "i-ovf", "project": "proj-free3",
                 "jobs": [{"id": "j3", "status": "running", "start_ts": T0}]}, who="alice", who_role="user", t=T0)
        live_hs, ended_hs = EP.overview_hosts([], {}, {}, T0 + 2)
        ov_snap = {"generated": T0 + 2, "hosts": live_hs, "ephemeral_ended": ended_hs, "projects": [], "regs": [], "occ": {}}
        # 撤权前：bob 可见 vm-ov-1 与 vm-ov-end；非成员管理员 boss 不可见无主项目上绑定 colab:alice 的主机
        self.assertIn("vm-ov-1", [h["id"] for h in U.view(bob, ov_snap)["hosts"]])
        self.assertIn("vm-ov-end", [h["id"] for h in U.view(bob, ov_snap)["ephemeral_ended"]])
        self.assertNotIn("vm-ov-free", [h["id"] for h in U.view(boss, ov_snap)["hosts"]])
        # 撤权后：bob 总览主机、已结束列表、visible_ephemeral 与事件流全部立即收敛
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 3)
        v_bob = U.view(bob, ov_snap)
        self.assertNotIn("vm-ov-1", [h["id"] for h in v_bob["hosts"]])
        self.assertNotIn("vm-ov-end", [h["id"] for h in v_bob["ephemeral_ended"]])
        self.assertEqual([e["id"] for e in U.visible_ephemeral(bob, ov_snap)], [])
        see_bob = U.visible(bob, U.access(bob, ov_snap))
        self.assertFalse(see_bob({"kind": "queue_edit", "host": "colab:alice", "project": "proj-b"}))

    def test_r1_p1_2_real_collect_build_preserves_colab_pool_for_push_and_agent(self) -> None:
        alice, bob, boss = _ident("alice"), _ident("bob"), _ident("boss", "admin")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        EP.push({"host_id": "vm-push-cp", "instance_id": "i-p1", "project": "proj-b", "colab_pool": "colab:alice",
                 "jobs": [{"id": "jp", "status": "running", "start_ts": T0}]}, who="bob", who_role="user", t=T0)
        EP.register_agent({"host_id": "vm-ag-cp", "instance_id": "i-a1", "project": "proj-b",
                           "colab_pool": "colab:alice", "accel": "L4", "started_at": T0}, who="bob", t=T0)
        ag_rec = next(r for r in EP._load_all_cached() if r["host_id"] == "vm-ag-cp")
        push_h = {"id": "vm-push-cp", "label": "PushCP", "ephemeral": True, "colab_pool": "colab:alice",
                  "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        ag_h = dict(EP._agent_host_cfg(ag_rec))
        cfg = dict(CF.load(PJ.cfg_file("proj-b")), hosts=[push_h, ag_h], queues=[
            {"id": "ephemeral:vm-push-cp", "host": "vm-push-cp", "root": "ephemeral/vm-push-cp", "jobs": EP.EPHEMERAL_QUEUE,
             "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""},
        ])
        snap = CL.build(cfg, {"vm-push-cp": EP.as_probe("vm-push-cp", T0 + 1), "vm-ag-cp": ({"gpu": [], "mounts": {}, "checks": []}, None)},
                        PJ.out_dir("proj-b"), t=T0 + 1)
        by_id = {h["id"]: h for h in snap["hosts"]}
        self.assertEqual(by_id["vm-push-cp"].get("colab_pool"), "colab:alice")
        self.assertEqual(by_id["vm-ag-cp"].get("colab_pool"), "colab:alice")
        # 非成员管理员与被撤权成员经真实 collect.build() 产物过滤后均不可见物理主机与车道
        self.assertEqual([h["id"] for h in CLP.filter_project_snapshot_for_viewer(snap, boss)["hosts"]], [])
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 2)
        f_bob = CLP.filter_project_snapshot_for_viewer(snap, bob)
        self.assertEqual([h["id"] for h in f_bob["hosts"]], [])
        self.assertEqual(f_bob["lanes"], [])

    def test_r1_p2_1_real_collect_build_recomputes_groups_and_no_work_on_rebuild_and_trim(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        # 方向 1：无主项目真实 collect.build() 产出未排队/暂时没实验，alice 读取补建后同步更新 groups 与 no_work_since
        PJ.put_config("proj-free-g", 'id = "proj-free-g"\ntitle = "无主分组"\n[[groups]]\nid = "g1"\nlabel = "实验组"\nprefix = "exp"\n', owner=None)
        QCTL.new_queue(alice, "proj-free-g", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-free-g", "colab:alice", "q.txt", ["exp1 | echo 1"])
        snap_free = CL.build(CF.load(PJ.cfg_file("proj-free-g")), {}, PJ.out_dir("proj-free-g"), t=T0 + 5)
        self.assertEqual(snap_free["groups"][0]["status"], "未排队")
        self.assertIsNotNone(snap_free["no_work_since"])
        rebuilt = CLP.filter_project_snapshot_for_viewer(snap_free, alice)
        self.assertEqual(rebuilt["groups"][0]["status"], "排队中")
        self.assertEqual(rebuilt["groups"][0]["queued"], 1)
        self.assertIsNone(rebuilt["no_work_since"])
        self.assertFalse(any(a["key"].startswith("no_work:") for a in rebuilt["alerts"]))

        # 方向 2：撤权裁剪掉唯一池任务后，同步恢复 groups="未排队" 且设置 no_work_since
        PJ.put_config("proj-b-g", 'id = "proj-b-g"\ntitle = "分组B"\n[[groups]]\nid = "g1"\nlabel = "实验组"\nprefix = "exp"\n', owner="bob")
        QCTL.new_queue(bob, "proj-b-g", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b-g", "colab:alice", "q.txt", ["exp1 | echo 1"])
        snap_b = CL.build(CF.load(PJ.cfg_file("proj-b-g")), {}, PJ.out_dir("proj-b-g"), t=T0 + 6)
        self.assertEqual(snap_b["groups"][0]["status"], "排队中")
        self.assertIsNone(snap_b["no_work_since"])
        CLP.remove_member("colab:alice", "bob", who=alice, t=T0 + 7)
        trimmed = CLP.filter_project_snapshot_for_viewer(snap_b, bob)
        self.assertEqual(trimmed["groups"][0]["status"], "未排队")
        self.assertEqual(trimmed["groups"][0]["total"], 0)
        self.assertIsNotNone(trimmed["no_work_since"])

    def test_r1_p2_2_explicit_null_clears_balance_and_metrics_without_fake_ledger(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        EP.save_colab("alice", {"balance": 100.0, "rate": 5.0, "active": 1, "updated": T0}, t=T0)
        self.assertEqual(EP.get_colab("alice")["balance"], 100.0)
        res = EP.save_colab("alice", {"balance": None}, t=T0 + 10)
        self.assertIsNone(res["balance"])
        self.assertIsNone(EP.get_colab("alice")["balance"])
        self.assertEqual(EP.get_colab("alice")["rate"], 5.0)
        self.assertEqual(CLP.cu_ledger("colab:alice", who=alice)["rows"], [])
        res2 = EP.save_colab("alice", {"rate": None, "active": None}, t=T0 + 20)
        self.assertIsNone(res2["rate"])
        self.assertIsNone(res2["active"])

    def test_r2_p2_1_cu_ledger_interval_tail_after_lease_release(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start(
            "colab:alice", "proj-b", "q.txt", "j1",
            host_id="vm-tail", instance_id="inst-1", rate_delta=10.0, t=T0,
        )
        EP.push({
            "host_id": "vm-tail", "instance_id": "inst-1", "project": "proj-b",
            "colab_pool": "colab:alice", "cu_rate": 10.0, "started_at": T0,
            "jobs": [{"id": "j1", "status": "running", "start_ts": T0}],
        }, who="bob", who_role="user", t=T0)
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "active": 1, "updated": T0}, t=T0)
        # 运行 15 分钟后任务结束释放租约，同一实例继续在线发心跳空转 45 分钟到 T0+3600
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 900)
        EP.push({
            "host_id": "vm-tail", "instance_id": "inst-1", "project": "proj-b",
            "colab_pool": "colab:alice", "cu_rate": 10.0, "started_at": T0,
            "jobs": [{"id": "j1", "status": "done", "start_ts": T0, "end_ts": T0 + 900, "rc": 0}],
        }, who="bob", who_role="user", t=T0 + 3590)
        EP.save_colab("alice", {"balance": 90.0, "rate": 10.0, "active": 1, "updated": T0 + 3600}, t=T0 + 3600)
        led = CLP.cu_ledger("colab:alice", who=alice)
        self.assertAlmostEqual(led["total_cu"], 10.0, places=3)
        self.assertAlmostEqual(led["by_kind"]["pool_job"], 2.5, places=3)
        self.assertAlmostEqual(led["by_kind"]["pool_idle"], 7.5, places=3)
        self.assertAlmostEqual(led["by_kind"]["external"], 0.0, places=3)
        self.assertAlmostEqual(led["by_user"]["bob"]["pool_job"], 2.5, places=3)
        self.assertAlmostEqual(led["by_user"]["bob"]["pool_idle"], 7.5, places=3)
        self.assertNotIn("alice", led["by_user"])
        # 关闭 vm-tail 并验证同 host_id 换新 instance_id 跑池主个人手动任务仍独立归 personal，不被旧实例区间吞并
        EP.push({"host_id": "vm-tail", "instance_id": "inst-1", "project": "proj-b", "closing": True, "released": True},
                who="bob", who_role="user", t=T0 + 3600)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "qa.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "qa.txt", ["a1 | echo a"])
        att2 = CLP.record_attempt_start(
            "colab:alice", "proj-a", "qa.txt", "a1",
            host_id="vm-own", instance_id="inst-o1", rate_delta=10.0, t=T0 + 3600,
        )
        CLP.record_attempt_finish(att2["attempt_id"], status="done", rc=0, t=T0 + 4500)
        EP.push({
            "host_id": "vm-own", "instance_id": "inst-o2", "project": "proj-a", "kind": "colab",
            "cu_rate": 10.0, "started_at": T0 + 4500,
            "jobs": [{"id": "p1", "status": "running", "start_ts": T0 + 4500}],
        }, who="alice", who_role="user", t=T0 + 7190)
        EP.save_colab("alice", {"balance": 80.0, "rate": 10.0, "active": 1, "updated": T0 + 7200}, t=T0 + 7200)
        led2 = CLP.cu_ledger("colab:alice", who=alice, since=T0 + 3601)
        self.assertAlmostEqual(led2["by_kind"]["pool_job"], 2.5, places=3)
        self.assertAlmostEqual(led2["by_kind"]["personal"], 7.5, places=3)
        self.assertAlmostEqual(led2["by_kind"]["external"], 0.0, places=3)

    def test_r2_p2_2_virtual_default_pool_read_only_and_overview_known(self) -> None:
        newbie = _ident("newbie")
        # 备机只读态下：全新账号无 SQLite 行也无旧 JSON，仍稳定返回只读默认 1 人池且零写库
        with mock.patch("labmon.lease.primary", return_value=False):
            pools = CLP.list_pools_for_user(newbie, include_ledger=True)
        self.assertEqual([p["pool_id"] for p in pools], ["colab:newbie"])
        self.assertFalse(pools[0]["shared"])
        self.assertEqual(pools[0]["members"], ["newbie"])
        self.assertEqual(pools[0]["cu_summary"]["total_cu"], 0.0)
        self.assertIsNone(CLP.get_pool("colab:newbie"))
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT 1 FROM colab_pools WHERE pool_id = 'colab:newbie'").fetchone() if conn else None
            self.assertIsNone(row)
        # 与 user_pool_ids 及 /overview.json(U.view) 对齐，避免前端项目算力配置将其误判为失效项
        snap = {"generated": T0, "hosts": [], "projects": [{"id": "proj-n"}], "regs": [], "occ": {}}
        v = U.view(newbie, snap, U.Access({"proj-n"}, set(), set()))
        self.assertEqual([p["pool_id"] for p in v["colab_pools"]], sorted(CLP.user_pool_ids(newbie)))

    def test_r2_p2_3_materialized_dedup_persists_after_lease_release(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start(
            "colab:alice", "proj-a", "q.txt", "j1",
            host_id="vm-mat", instance_id="inst-m1", t=T0,
        )
        EP.push({
            "host_id": "vm-mat", "instance_id": "inst-m1", "project": "proj-a",
            "colab_pool": "colab:alice", "materialized_job": "j1", "attempt_id": att["attempt_id"],
            "jobs": [{"id": "j1", "status": "running", "start_ts": T0}],
        }, who="alice", who_role="user", t=T0)
        # 任务完结并释放租约后，临时实例仍保留终态任务，经真实 collect.build 不得回弹为第二条物理车道
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 60)
        EP.push({
            "host_id": "vm-mat", "instance_id": "inst-m1", "project": "proj-a",
            "colab_pool": "colab:alice", "materialized_job": "j1", "attempt_id": att["attempt_id"],
            "jobs": [{"id": "j1", "status": "done", "start_ts": T0, "end_ts": T0 + 60, "rc": 0}],
        }, who="alice", who_role="user", t=T0 + 61)
        eph_h = {"id": "vm-mat", "label": "VM-Mat", "ephemeral": True, "colab_pool": "colab:alice",
                 "instance_id": "inst-m1", "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        cfg = dict(CF.load(PJ.cfg_file("proj-a")), hosts=[eph_h], queues=[{
            "id": "ephemeral:vm-mat", "host": "vm-mat", "root": "ephemeral/vm-mat", "jobs": EP.EPHEMERAL_QUEUE,
            "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": "",
        }])
        snap = CL.build(cfg, {"vm-mat": EP.as_probe("vm-mat", T0 + 62)}, PJ.out_dir("proj-a"), t=T0 + 62)
        self.assertEqual([ln["id"] for ln in snap["lanes"]], ["colab:alice:q.txt"])
        self.assertEqual(snap["lanes"][0]["done"], 1)
        # 同 host_id 换新 instance_id 运行同名普通任务不被历史终态尝试误去重
        EP.push({
            "host_id": "vm-mat", "instance_id": "inst-m2", "project": "proj-a",
            "jobs": [{"id": "j1", "status": "running", "start_ts": T0 + 100}],
        }, who="alice", who_role="user", t=T0 + 100)
        eph_h2 = dict(eph_h, colab_pool=None, instance_id="inst-m2")
        cfg2 = dict(cfg, hosts=[eph_h2])
        snap2 = CL.build(cfg2, {"vm-mat": EP.as_probe("vm-mat", T0 + 101)}, PJ.out_dir("proj-a"), t=T0 + 101)
        self.assertEqual(sorted(ln["id"] for ln in snap2["lanes"]), ["colab:alice:q.txt", "ephemeral:vm-mat"])

    def test_r2_p2_3_same_instance_later_normal_job_not_stripped(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start(
            "colab:alice", "proj-a", "q.txt", "j1",
            host_id="vm-same", instance_id="inst-s1", t=T0,
        )
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 60)
        # 情况 1：同实例残留 materialized_job="j1"，但随后运行无 attempt_id 的同名普通 running 任务（start_ts > end_ts）
        EP.push({
            "host_id": "vm-same", "instance_id": "inst-s1", "project": "proj-a",
            "colab_pool": "colab:alice", "materialized_job": "j1",
            "jobs": [{"id": "j1", "status": "running", "start_ts": T0 + 100}],
        }, who="alice", who_role="user", t=T0 + 101)
        eph_h = {"id": "vm-same", "label": "VM-Same", "ephemeral": True, "colab_pool": "colab:alice",
                 "instance_id": "inst-s1", "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        cfg = dict(CF.load(PJ.cfg_file("proj-a")), hosts=[eph_h], queues=[{
            "id": "ephemeral:vm-same", "host": "vm-same", "root": "ephemeral/vm-same", "jobs": EP.EPHEMERAL_QUEUE,
            "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": "",
        }])
        snap_run = CL.build(cfg, {"vm-same": EP.as_probe("vm-same", T0 + 102)}, PJ.out_dir("proj-a"), t=T0 + 102)
        self.assertEqual(sorted(ln["id"] for ln in snap_run["lanes"]), ["colab:alice:q.txt", "ephemeral:vm-same"])
        # 情况 2：同实例残留 materialized_job="j1"，但普通任务带有不同 attempt_id="other" 且已完结，不被误删
        eph_recs = [r for r in EP._load_all_cached() if r.get("project") == "proj-a"]
        _, _, _, mat = CLP.project_lanes_and_jobs("proj-a", owner="alice", groups=[], auto_groups=False, eph_recs=eph_recs, t=T0 + 120)
        fake_snap = {
            "hosts": [{"id": "vm-same", "instance_id": "inst-s1"}],
            "lanes": [{"id": "ephemeral:vm-same", "host": "vm-same", "type": "ephemeral"}],
            "jobs": [{"id": "j1", "lane": "ephemeral:vm-same", "host": "vm-same", "status": "done",
                      "start_ts": T0, "end_ts": T0 + 60, "attempt_id": "other"}],
        }
        CLP.strip_materialized_lanes(fake_snap, mat, eph_recs=eph_recs)
        self.assertEqual(len(fake_snap["jobs"]), 1)
        self.assertEqual(len(fake_snap["lanes"]), 1)
        # 情况 3：同实例无 attempt_id 但更晚启动并完结的同名普通任务（start_ts=T0+100 > end_ts=T0+60），同样不被误删
        fake_snap2 = {
            "hosts": [{"id": "vm-same", "instance_id": "inst-s1"}],
            "lanes": [{"id": "ephemeral:vm-same", "host": "vm-same", "type": "ephemeral"}],
            "jobs": [{"id": "j1", "lane": "ephemeral:vm-same", "host": "vm-same", "status": "done",
                      "start_ts": T0 + 100, "end_ts": T0 + 120}],
        }
        CLP.strip_materialized_lanes(fake_snap2, mat, eph_recs=eph_recs)
        self.assertEqual(len(fake_snap2["jobs"]), 1)

    def test_r3_p1_1_push_unconfirmed_release_does_not_confirm_stop(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-pu", instance_id="inst-pu1", t=T0)
        EP.push({
            "host_id": "vm-pu", "instance_id": "inst-pu1", "project": "proj-a",
            "colab_pool": "colab:alice", "jobs": [{"id": "j1", "status": "running", "start_ts": T0}],
        }, who="alice", who_role="user", t=T0)
        kres = CLP.queue_kill(alice, "proj-a", "colab:alice", "j1", requeue=True,
                              stop_fn=lambda *_a, **_kw: {"sent": True, "confirmed": False}, t=T0 + 5)
        self.assertEqual(kres["status"], "stopping")
        # 推模式 closing=True, released=False：未确认释卡，绝不得提前释放租约或重排为 queued
        EP.push({
            "host_id": "vm-pu", "instance_id": "inst-pu1", "project": "proj-a",
            "colab_pool": "colab:alice", "closing": True, "released": False,
            "jobs": [{"id": "j1", "status": "done", "start_ts": T0, "end_ts": T0 + 10, "rc": 0}],
        }, who="alice", who_role="user", t=T0 + 10)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["stopping"], 1)
        self.assertIn("vm-pu", CLP.active_pool_hosts_map(t=T0 + 11))
        # 人工核实已停机并 --confirm-released 清理后，尝试与租约统一收敛并安全重排为 queued
        EP.cleanup("vm-pu", who="alice", who_role="user", owned_projects={"proj-a"},
                   confirm_released=True, instance_id="inst-pu1", t=T0 + 20)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["stopping"], 0)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["queued"], 1)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["status"], "pending")
        self.assertNotIn("vm-pu", CLP.active_pool_hosts_map(t=T0 + 21))
        self.assertTrue(att["attempt_id"])

    def test_r3_p2_1_agent_cleanup_confirm_released_converges_pool_lease(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        EP.register_agent({
            "host_id": "vm-ar", "instance_id": "inst-ar1", "project": "proj-a",
            "colab_pool": "colab:alice", "accel": "T4", "started_at": T0,
        }, who="alice", t=T0)
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-ar", instance_id="inst-ar1", t=T0)
        kres = CLP.queue_kill(alice, "proj-a", "colab:alice", "j1", requeue=True,
                              stop_fn=lambda *_a, **_kw: {"sent": True, "confirmed": False}, t=T0 + 5)
        self.assertEqual(kres["status"], "stopping")
        # Agent 收尾释卡未确认，实例滞留 releasing，任务与租约保持 stopping/releasing
        EP.sync_agent_state("vm-ar", status={}, meta={"closing": True, "released": False}, instance_id="inst-ar1", t=T0 + 8)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["stopping"], 1)
        self.assertIn("vm-ar", CLP.active_pool_hosts_map(t=T0 + 9))
        # 人工执行 cleanup --confirm-released 后，实例清理同时锁外触发池收尾回调，任务重排且可立即重新调度
        EP.cleanup("vm-ar", who="alice", who_role="user", owned_projects={"proj-a"},
                   confirm_released=True, instance_id="inst-ar1", t=T0 + 15)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["stopping"], 0)
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["queued"], 1)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["status"], "pending")
        self.assertNotIn("vm-ar", CLP.active_pool_hosts_map(t=T0 + 16))
        att2 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-ar2", instance_id="inst-ar2", t=T0 + 20)
        self.assertTrue(att2["attempt_id"])
        self.assertEqual(CLP.get_pool("colab:alice")["job_counts"]["running"], 1)

    def test_view_summary_coverage_after_filtering(self):
        lane = dict(id="batch", host="h1", unfinished=1, plan_version="v", eta_ts=T0 + 10)
        other = dict(lane, id="other", host="colab:bob")
        job = dict(id="a", lane="batch", status="queued")
        for hidden in ("空池", "同版车道", "仅待排行"):
            with self.subTest(hidden=hidden):
                jobs = [job]
                lanes = [lane]
                if hidden != "仅待排行":
                    lanes.append(dict(other, unfinished=int(hidden == "同版车道")))
                if hidden != "空池":
                    jobs.append(dict(job, id="b", host="colab:bob", lane=lanes[-1]["id"]))
                snap = dict(id="proj-a", generated=T0, lanes=lanes, jobs=jobs)
                CL._recompute_all_done_ts(snap, T0, {"v": (len(jobs), T0 + 500)})
                raw = json.loads(json.dumps(snap))
                view = S._project_projection(raw, _ident("alice"), "proj-a")
                self.assertEqual(view["all_done_ts"], T0 + 500 if hidden == "空池" else None)
                self.assertNotIn("colab:bob", json.dumps(view))
                self.assertNotIn("_project_ends", view)
                admin = S._project_projection(raw, _ident("boss", "admin"), "proj-a")
                self.assertEqual(admin["all_done_ts"], T0 + 500)
                self.assertNotIn("_project_ends", admin)
                self.assertEqual(raw, json.loads(json.dumps(snap)))

    def test_hidden_work_blocks_cached_proof_and_forecast_fallback(self):
        # 裁剪后恰好与旧摘要等数，或命中旧快照只覆盖联合行的证明。
        shared = dict(id="batch", host="h1", unfinished=2, plan_version="v")
        private = dict(shared, id="other", host="colab:bob", unfinished=1)
        jobs = [dict(id=n, lane="batch", status="queued") for n in ("a", "b")]
        jobs.append(dict(id="c", lane="other", status="queued"))
        snap = dict(id="proj-a", generated=T0, lanes=[shared, private], jobs=jobs, all_done_ts=T0 + 500)
        proof = CL.PV.protocol.digest(["a", "b"])
        for prior in ((2, T0 + 500), (3, T0 + 500, proof)):
            snap["_project_ends"] = {"v": prior}
            with mock.patch.object(U, "project_forecast", wraps=U.project_forecast) as fallback:
                view = S._project_projection(snap, _ident("alice"), "proj-a")
                self.assertIsNone(view["all_done_ts"])
                fallback.assert_not_called()
            self.assertEqual(snap["_project_ends"]["v"], prior)

    def test_summary_inputs_stay_in_base_snapshot(self):
        from labmon import api
        snap = dict(id="proj-a", generated=T0, lanes=[], jobs=[])
        CL._recompute_all_done_ts(snap, T0, {"v": (2, T0 + 500)})
        save_json(PJ.out_dir("proj-a") / "snapshot.json", snap)
        for viewer in (None, _ident("alice")):
            self.assertNotIn("_project_ends", api.status("proj-a", viewer=viewer)["data"])
        self.assertNotIn("_project_ends", CL.render_offline("page.html", snap))
        self.assertIn("_project_ends", snap)

    def test_view_without_summary_uses_lane_eta(self):
        snap = dict(lanes=[dict(id="a", unfinished=1, eta_ts=T0 + 20)], all_done_ts=None)
        CL.recompute_view_derived_state(snap, None, T0)
        self.assertEqual(snap["all_done_ts"], T0 + 20)
        self.assertNotIn("_project_ends", snap)

    def test_r3_p1_2_recompute_view_derived_state_delegates_to_canonical_helpers(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        PJ.put_config("proj-free-canon", 'id = "proj-free-canon"\ntitle = "单一实现"\n[[groups]]\nid = "g1"\nlabel = "实验组"\nprefix = "exp"\n', owner=None)
        QCTL.new_queue(alice, "proj-free-canon", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-free-canon", "colab:alice", "q.txt", ["exp1 | echo 1"])
        snap = CL.build(CF.load(PJ.cfg_file("proj-free-canon")), {}, PJ.out_dir("proj-free-canon"), t=T0 + 5)
        with (
            mock.patch.object(CL, "_groups", wraps=CL._groups) as m_grp,
            mock.patch.object(CL, "_recompute_all_done_ts", wraps=CL._recompute_all_done_ts) as m_eta,
            mock.patch.object(CL, "_no_work", wraps=CL._no_work) as m_nw,
        ):
            rebuilt = CLP.filter_project_snapshot_for_viewer(snap, alice)
        self.assertEqual(m_grp.call_count, 1)
        self.assertEqual(m_eta.call_count, 1)
        self.assertEqual(m_nw.call_count, 1)
        self.assertEqual(rebuilt["groups"][0]["status"], "排队中")
        self.assertEqual(rebuilt["groups"][0]["queued"], 1)
        self.assertIsNone(rebuilt["no_work_since"])
        self.assertFalse(any(a["key"].startswith("no_work:") for a in rebuilt["alerts"]))

    def test_r3_p2_2_cleanup_and_replace_preserve_unsettled_cu_billing_spans(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        EP.save_colab("alice", {"balance": 100.0, "rate": 10.0, "active": 1, "updated": T0}, t=T0)
        # alice 个人实例跑 30 分钟后正常收尾并立即 cleanup 删除文件（在下次余额同步前）
        EP.push({
            "host_id": "colab-p1", "instance_id": "inst-p1", "project": "proj-a",
            "cu_rate": 10.0, "started_at": T0,
            "jobs": [{"id": "pa", "status": "running", "start_ts": T0}],
        }, who="alice", who_role="user", t=T0)
        EP.push({
            "host_id": "colab-p1", "instance_id": "inst-p1", "project": "proj-a",
            "cu_rate": 10.0, "started_at": T0, "closing": True, "released": True,
            "jobs": [{"id": "pa", "status": "done", "start_ts": T0, "end_ts": T0 + 1800, "rc": 0}],
        }, who="alice", who_role="user", t=T0 + 1800)
        EP.cleanup("colab-p1", who="alice", who_role="user", owned_projects={"proj-a"}, t=T0 + 1805)
        # bob 在同一池跑 30 分钟同速率池任务
        QCTL.new_queue(bob, "proj-b", "colab:alice", "qb.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "qb.txt", ["b1 | echo b"])
        att = CLP.record_attempt_start("colab:alice", "proj-b", "qb.txt", "b1", host_id="vm-b", instance_id="inst-b1", rate_delta=10.0, t=T0 + 1800)
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 3600)
        # 余额同步结算：已清理的 alice 个人实例与 bob 池任务严格各拆 5.0 / 5.0 CU，且已结算区间自动裁剪
        EP.save_colab("alice", {"balance": 90.0, "rate": 10.0, "active": 0, "updated": T0 + 3600}, t=T0 + 3600)
        led = CLP.cu_ledger("colab:alice", who=alice)
        self.assertAlmostEqual(led["total_cu"], 10.0, places=3)
        self.assertAlmostEqual(led["by_kind"]["personal"], 5.0, places=3)
        self.assertAlmostEqual(led["by_kind"]["pool_job"], 5.0, places=3)
        self.assertAlmostEqual(led["by_kind"]["external"], 0.0, places=3)
        self.assertAlmostEqual(led["by_user"]["alice"]["personal"], 5.0, places=3)
        self.assertAlmostEqual(led["by_user"]["bob"]["pool_job"], 5.0, places=3)
        self.assertNotIn("pending_inst_spans", CLP.get_provider_state("alice"))
        # 同名 host_id 被新实例替换前（未调 cleanup）同样保留旧实例未结算区间，与新实例共同拆账
        EP.push({"host_id": "colab-rep", "instance_id": "r1", "project": "proj-a", "cu_rate": 10.0, "started_at": T0 + 3600,
                 "jobs": [{"id": "j_r1", "status": "running", "start_ts": T0 + 3600}]}, who="alice", who_role="user", t=T0 + 3600)
        EP.push({"host_id": "colab-rep", "instance_id": "r2", "project": "proj-a", "cu_rate": 10.0, "started_at": T0 + 5400,
                 "jobs": [{"id": "j_r2", "status": "running", "start_ts": T0 + 5400}]}, who="alice", who_role="user", t=T0 + 5400)
        EP.push({"host_id": "colab-rep", "instance_id": "r2", "project": "proj-a", "cu_rate": 10.0, "started_at": T0 + 5400,
                 "jobs": [{"id": "j_r2", "status": "running", "start_ts": T0 + 5400}]}, who="alice", who_role="user", t=T0 + 7190)
        EP.save_colab("alice", {"balance": 80.0, "rate": 10.0, "active": 1, "updated": T0 + 7200}, t=T0 + 7200)
        led2 = CLP.cu_ledger("colab:alice", who=alice, since=T0 + 3601)
        self.assertAlmostEqual(led2["by_kind"]["personal"], 10.0, places=3)
        self.assertAlmostEqual(led2["by_kind"]["external"], 0.0, places=3)

    def test_r4_p1_1_target_allowed_single_implementation_across_users_and_colabpool(self) -> None:
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        self.assertFalse(hasattr(U, "_colab_target_allowed"))
        self.assertTrue(CLP.target_allowed("h1", {"colab:bob"}))
        self.assertTrue(CLP.target_allowed("colab:alice", None))
        self.assertTrue(CLP.target_allowed("colab:alice:q.txt", {"colab:alice"}))
        self.assertFalse(CLP.target_allowed("colab:alice:q.txt", {"colab:bob"}))
        self.assertFalse(CLP.target_allowed("colab:", {"colab:alice"}))
        # users._clean_proj_compute、_related 与 colabpool.filter_project_snapshot_for_viewer 全部委派唯一 CLP.target_allowed
        with mock.patch.object(CLP, "target_allowed", wraps=CLP.target_allowed) as m_ta:
            cleaned = U._clean_proj_compute(
                {"id": "proj-b", "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice"}],
                 "compute": {"colab_pools": ["colab:alice", "colab:bob"], "configured": ["colab:alice", "h1"]}},
                my_colab_pools={"colab:bob"},
            )
            self.assertEqual(cleaned["lanes"], [])
            self.assertEqual(cleaned["compute"]["colab_pools"], ["colab:bob"])
            self.assertFalse(U._related({"kind": "queue_edit", "host": "colab:alice", "project": "proj-b"},
                                        U.Access({"proj-b"}, set(), set()), my_colab_pools={"colab:bob"}))
            filt = CLP.filter_project_snapshot_for_viewer(
                {"id": "proj-b", "hosts": [{"id": "colab:alice"}], "lanes": [{"id": "colab:alice:q.txt", "host": "colab:alice"}], "jobs": []},
                bob,
            )
            self.assertEqual(filt["hosts"], [])
            self.assertEqual(filt["lanes"], [])
            self.assertGreaterEqual(m_ta.call_count, 5)

    def test_r4_p1_2_direct_ephemeral_stop_converges_running_attempt_and_active_lease(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2"])
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-dir", instance_id="inst-d1", t=T0)
        EP.push({
            "host_id": "vm-dir", "instance_id": "inst-d1", "project": "proj-a",
            "colab_pool": "colab:alice", "jobs": [{"id": "j1", "status": "running", "start_ts": T0}],
        }, who="alice", who_role="user", t=T0)
        # 不经过 queue kill，直接经 EP.request_stop + closing=True, released=True 下线并 cleanup
        EP.request_stop("vm-dir", who="alice", t=T0 + 5)
        EP.push({
            "host_id": "vm-dir", "instance_id": "inst-d1", "project": "proj-a",
            "colab_pool": "colab:alice", "closing": True, "released": True,
            "jobs": [{"id": "j1", "status": "failed", "rc": 143, "start_ts": T0, "end_ts": T0 + 10}],
        }, who="alice", who_role="user", t=T0 + 10)
        EP.cleanup("vm-dir", who="alice", who_role="user", owned_projects={"proj-a"}, t=T0 + 12)
        p_after = CLP.get_pool("colab:alice")
        self.assertEqual(p_after["active_leases"], 0)
        self.assertEqual(p_after["job_counts"]["running"], 0)
        self.assertEqual(p_after["job_counts"]["failed"], 1)
        self.assertNotIn("vm-dir", CLP.active_pool_hosts_map(t=T0 + 13))
        # 默认并发上限 1 槽位已立即释放，j2 可无阻启动
        att2 = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j2", host_id="vm-dir2", instance_id="inst-d2", t=T0 + 15)
        self.assertTrue(att2["attempt_id"])

    def test_r4_p2_1_mixed_lane_partial_strip_recomputes_lane_counts(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-mix", instance_id="inst-mx1", t=T0)
        # 同一物理临时机混合车道同时含池物化任务 j1 与普通任务 normal_j
        EP.push({
            "host_id": "vm-mix", "instance_id": "inst-mx1", "project": "proj-a",
            "colab_pool": "colab:alice", "materialized_job": "j1", "attempt_id": att["attempt_id"],
            "jobs": [
                {"id": "j1", "status": "running", "start_ts": T0},
                {"id": "normal_j", "status": "running", "start_ts": T0 + 1},
            ],
        }, who="alice", who_role="user", t=T0 + 2)
        eph_h = {"id": "vm-mix", "label": "VM-Mix", "ephemeral": True, "colab_pool": "colab:alice",
                 "instance_id": "inst-mx1", "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        cfg = dict(CF.load(PJ.cfg_file("proj-a")), hosts=[eph_h], queues=[{
            "id": "ephemeral:vm-mix", "host": "vm-mix", "root": "ephemeral/vm-mix", "jobs": EP.EPHEMERAL_QUEUE,
            "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": "",
        }])
        snap = CL.build(cfg, {"vm-mix": EP.as_probe("vm-mix", T0 + 3)}, PJ.out_dir("proj-a"), t=T0 + 3)
        by_lid = {ln["id"]: ln for ln in snap["lanes"]}
        self.assertEqual(set(by_lid), {"colab:alice:q.txt", "ephemeral:vm-mix"})
        # 混合车道裁剪 j1 后，物理车道计数精确重算为 total=1, unfinished=1，全项目任务不重复计数
        self.assertEqual(by_lid["ephemeral:vm-mix"]["total"], 1)
        self.assertEqual(by_lid["ephemeral:vm-mix"]["unfinished"], 1)
        self.assertEqual(by_lid["ephemeral:vm-mix"]["done"], 0)
        self.assertEqual(by_lid["colab:alice:q.txt"]["total"], 1)
        self.assertEqual(sum(ln["total"] for ln in snap["lanes"]), 2)
        self.assertEqual(len(snap["jobs"]), 2)

    def test_1173_overview_pools_projection_and_series_auth(self) -> None:
        """#1173：overview_pools_for_user 只读投影含 waiting/member_stats，非池主不泄 subscription；colab_pool_series 支持 24h/7d/30d 且严防越权。"""
        alice, bob, carol = _ident("alice"), _ident("bob"), _ident("carol")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 + 1)
        EP.save_colab("alice", {"subscription": {"grant_day": 15, "monthly_cu": 500.0}, "balance": 120.0}, t=T0 + 2)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1", "j2 | echo 2"])
        with DB.colab_write_tx("写入测试账本") as conn:
            conn.executemany(
                "INSERT INTO colab_cu_ledger(pool_id, t0, t1, kind, user, project, job_name, cu, weight, estimated) "
                "VALUES(?, ?, ?, 'pool_job', ?, 'proj-a', ?, ?, 1.0, 1)",
                [("colab:alice", T0 - 3600, T0 - 1800, "alice", "j0", 4.5), ("colab:alice", T0 - 1800, T0 - 600, "bob", "j_bob", 2.5)],
            )
        own_view = CLP.overview_pools_for_user(alice)
        self.assertEqual((len(own_view), own_view[0]["waiting_total"], len(own_view[0]["member_stats"])), (1, 2, 2))
        self.assertIn("subscription", own_view[0])
        alice_p = next(p for p in CLP.overview_pools_for_user(bob) if p["pool_id"] == "colab:alice")
        self.assertFalse(alice_p["is_owner"])
        for priv_k in ("subscription", "lots", "next_lot", "pre_open", "drive"):
            self.assertNotIn(priv_k, alice_p)
        self.assertNotIn("configured", alice_p.get("provider_info") or {})
        for rk, exp_n in (("24h", 24), ("7d", 28), ("30d", 30)):
            ser = CLP.colab_pool_series("colab:alice", who=bob, range_key=rk, t=T0)
            self.assertEqual(len(ser["ts"]), exp_n)
            by_k = {m["key"]: m["total_cu"] for m in ser["members"]}
            self.assertAlmostEqual(by_k["alice"], 4.5, places=1)
            self.assertAlmostEqual(by_k["bob"], 2.5, places=1)
        for outsider in (carol, _ident("boss", role="admin")):
            for fn in (lambda u=outsider: CLP.colab_pool_series("colab:alice", who=u, range_key="24h", t=T0),
                       lambda u=outsider: CLP.get_pool_host_view("colab:alice", who=u, t=T0),
                       lambda u=outsider: CLP.cu_ledger("colab:alice", who=u)):
                with self.assertRaises(CLP.ColabPoolError) as cm:
                    fn()
                self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(CLP.ColabPoolError) as cm_bad:
            CLP.colab_pool_series("colab:alice", who=alice, range_key="99d", t=T0)
        self.assertEqual(cm_bad.exception.code, 400)

    def test_1173_series_gpu_vram_real_usage_and_zero_member(self) -> None:
        """#1173：colab_pool_series 消费真实 usage.u / vram_peak / accel 字段，按池租约窗过滤并保留零用量在池成员。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 + 1)
        join_colab_pool("colab:alice", "carol", who=alice, t=T0 + 2)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["j1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "j1", host_id="vm-ser-1", instance_id="inst-s1", t=T0 - 1800)
        # 写入真实上游字段 s/t/u（GPU 利用率）与 vram_peak（MiB，A100 的 20480 MiB 占 40 GiB 的一半）
        DB.keep_usage("vm-ser-1", [
            {"s": T0 - 1700, "t": T0 - 1200, "p": "proj-a", "n": "j1", "queue": "ephemeral", "u": 72.0, "vram_peak": 20480, "accel": "A100", "eph": 1, "attempt_id": att["attempt_id"]},
            # 同机但属于其他 attempt_id 的记录，即使时间落在租约窗内也绝不串入本池统计
            {"s": T0 - 1650, "t": T0 - 1500, "p": "proj-a", "n": "j_other_att", "queue": "ephemeral", "u": 5.0, "vram_peak": 2048, "accel": "A100", "eph": 1, "attempt_id": "att-foreign"},
            # 池租约窗外更早记录且无本池 attempt_id，不应串入本池统计
            {"s": T0 - 7800, "t": T0 - 7200, "p": "proj-a", "n": "j_old", "queue": "ephemeral", "u": 10.0, "vram_peak": 4096, "accel": "A100", "eph": 1},
        ], t=T0, keep_s=86400 * 30)
        ser = CLP.colab_pool_series("colab:alice", who=alice, range_key="24h", t=T0)
        self.assertEqual(ser["summary"]["gpu"]["avg"], 72.0)
        self.assertEqual(ser["summary"]["vram"]["avg_pct"], 50.0)
        keys = {m["key"] for m in ser["members"]}
        self.assertTrue({"alice", "bob", "carol"}.issubset(keys))

    def test_1173_warm_cards_preview_real_fields_and_locked_waiting(self) -> None:
        """#1173：热卡预览读取真实 project/jobs_name/job_name/submitted_by 并关联 attempt，排队预览标记预留锁与全量计数。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "colab.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "colab.txt", ["j_run | echo 1", "j_lock | echo 2", "j_wait | echo 3"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "colab.txt", "j_run", host_id="vm-wc1", instance_id="inst-wc1", t=T0)
        with DB.colab_read_conn() as conn:
            assert conn is not None
            j_lock_id = int(conn.execute("SELECT job_id FROM colab_jobs WHERE name = 'j_lock'").fetchone()[0])
            grab = {
                "warm_cards": {
                    "labmon-pool-alice-1": {
                        "host_id": "vm-wc1", "instance_id": "inst-wc1", "session_name": "labmon-pool-alice-1",
                        "accel": "A100", "high_mem": True, "state": "busy",
                        "project": "proj-a", "jobs_name": "colab.txt", "job_name": "j_run",
                        "submitted_by": "alice", "attempt_id": att["attempt_id"],
                    },
                    "labmon-pool-alice-2": {
                        "host_id": "vm-wc2", "instance_id": "inst-wc2", "session_name": "labmon-pool-alice-2",
                        "accel": "L4", "state": "launching",
                        "pending_job": {"job_id": j_lock_id, "project": "proj-a", "jobs_name": "colab.txt", "job_name": "j_lock", "submitted_by": "alice"},
                    },
                },
                "tasks": [],
            }
            wcs = CLP._pool_warm_cards_preview(conn, "colab:alice", grab)
            by_hid = {w["host_id"]: w for w in wcs}
            self.assertEqual(by_hid["vm-wc1"]["project"], "proj-a")
            self.assertEqual(by_hid["vm-wc1"]["jobs_name"], "colab.txt")
            self.assertEqual(by_hid["vm-wc1"]["job_name"], "j_run")
            self.assertEqual(by_hid["vm-wc1"]["submitted_by"], "alice")
            self.assertGreaterEqual(by_hid["vm-wc1"]["reuse_count"], 1)
            items, total, q_by_u = CLP._pool_waiting_preview(conn, "colab:alice", "alice 池", grab, limit=1)
            self.assertEqual(total, 2)
            self.assertEqual(q_by_u.get("alice"), 2)
            self.assertEqual(len(items), 1)
            self.assertTrue(items[0]["locked"])

    def test_1173_r2_http_403_and_projection_invariants(self) -> None:
        """#1173 R2：真实 HTTP /series /host /ledger 非成员与非成员管理员 403；effective_expire_at/effective_require_drive_sync 与 warm_idle 清洗。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 + 1)
        EP.save_colab("alice", {"subscription": {"grant_day": 15, "monthly_cu": 500.0}, "balance": 120.0}, t=T0 + 2)
        with DB.colab_write_tx("写入隐式 drive_sync") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            ps["drive_sync"] = True
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        p_own = CLP.overview_pools_for_user(alice, snap={"generated": T0 + 3})[0]
        self.assertIsNone(p_own["expire_at"])
        self.assertTrue(bool(p_own["effective_expire_at"]))
        self.assertIsNone(p_own["require_drive_sync"])
        self.assertTrue(p_own["effective_require_drive_sync"])
        with DB.colab_read_conn() as conn:
            assert conn is not None
            idle_grab = {"warm_cards": {"s1": {"host_id": "vm-i", "state": "warm_idle", "project": "proj-a", "job_name": "old_j", "attempt_id": "att-old"}}}
            wc_idle = CLP._pool_warm_cards_preview(conn, "colab:alice", idle_grab)[0]
            self.assertIsNone(wc_idle["project"])
            self.assertIsNone(wc_idle["job_name"])
            self.assertIsNone(wc_idle["attempt_id"])
        srv = fixtures.board(self)
        port = srv.server_address[1]
        tok_alice = fixtures.make_token("alice", "user", ("read", "project"))
        tok_carol = fixtures.make_token("carol", "user", ("read", "project"))
        tok_boss = fixtures.make_token("boss", "admin", ("read", "project", "admin"))
        for path in ("/api/colab/pools/colab:alice/series?range=24h", "/api/colab/pools/colab:alice/host", "/api/colab/pools/colab:alice/ledger"):
            self.assertEqual(_http_json(port, "GET", path, token=tok_alice)[0], 200, path)
            self.assertEqual(_http_json(port, "GET", path, token=tok_carol)[0], 403, path)
            self.assertEqual(_http_json(port, "GET", path, token=tok_boss)[0], 403, path)

    def test_1173_codex_p2_series_gpu_hours_and_targets_sync(self) -> None:
        """#1173 Codex P2 #1/#3：/series 成员 gpu_h 按真实占卡区间统计（排除纯 CPU、多单不重复累加）；grab/settings 支持同步与清空覆盖。"""
        alice, bob, carol = _ident("alice"), _ident("bob"), _ident("carol")
        PJ.put_config("proj-c", 'id = "proj-c"\ntitle = "项目 C"\n', owner="carol")
        CLP.ensure_pool("alice", t=T0 - 7200)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 4}, who=alice, t=T0 - 7200)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 - 7200)
        join_colab_pool("colab:alice", "carol", who=alice, t=T0 - 7200)
        QCTL.new_queue(bob, "proj-b", "colab:alice", "q.txt")
        QCTL.add_jobs(bob, "proj-b", "colab:alice", "q.txt", ["b30 | echo 1", "b15a | echo 2", "b15b | echo 3"])
        QCTL.new_queue(carol, "proj-c", "colab:alice", "q.txt")
        QCTL.add_jobs(carol, "proj-c", "colab:alice", "q.txt", ["c60 | echo 1", "c_cpu | echo 2"])
        # Bob 30min + Carol 60min 合并在同一个 1h 余额采样窗 [T0-3600, T0] 内结算；另加 Carol 1h 纯 CPU 任务与 Bob 同窗两单各 15min
        EP.save_colab("alice", {"balance": 100.0, "rate": 6.0, "active": 2, "updated": T0 - 7200}, t=T0 - 7200)
        a_b15a = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "b15a", host_id="vm-b1", submitted_by="bob", t=T0 - 7200)
        CLP.record_attempt_finish(a_b15a["attempt_id"], status="done", rc=0, t=T0 - 6300)
        a_b15b = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "b15b", host_id="vm-b1", submitted_by="bob", t=T0 - 6300)
        CLP.record_attempt_finish(a_b15b["attempt_id"], status="done", rc=0, t=T0 - 5400)
        EP.save_colab("alice", {"balance": 98.0, "rate": 4.0, "active": 1, "updated": T0 - 3600}, t=T0 - 3600)
        a_b30 = CLP.record_attempt_start("colab:alice", "proj-b", "q.txt", "b30", host_id="vm-b2", submitted_by="bob", t=T0 - 3600)
        a_c60 = CLP.record_attempt_start("colab:alice", "proj-c", "q.txt", "c60", host_id="vm-c1", submitted_by="carol", t=T0 - 3600)
        a_cpu = CLP.record_attempt_start("colab:alice", "proj-c", "q.txt", "c_cpu", host_id="vm-c2", submitted_by="carol", t=T0 - 3600)
        with DB.colab_write_tx("标记纯 CPU 尝试") as conn:
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (json.dumps({"accel": "CPU"}), a_cpu["attempt_id"]))
        CLP.record_attempt_finish(a_b30["attempt_id"], status="done", rc=0, t=T0 - 1800)
        CLP.record_attempt_finish(a_c60["attempt_id"], status="done", rc=0, t=T0)
        CLP.record_attempt_finish(a_cpu["attempt_id"], status="done", rc=0, t=T0)
        EP.save_colab("alice", {"balance": 92.0, "rate": 6.0, "active": 2, "updated": T0}, t=T0)
        ser = CLP.colab_pool_series("colab:alice", who=alice, range_key="24h", t=T0)
        gh = {m["key"]: m["total_gpu_h"] for m in ser["members"]}
        # Bob: 15m + 15m + 30m = 1.0h（绝非 3.0h）；Carol: 60m GPU（排除 60m CPU）= 1.0h
        self.assertAlmostEqual(gh["bob"], 1.0, places=2)
        self.assertAlmostEqual(gh["carol"], 1.0, places=2)
        # P2 #3 后端契约：显式 targets 同步与 targets=None 清回默认派生
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "T4", "high_mem": False}]}, who=alice, t=T0 + 1)
        CLP.update_pool_config("colab:alice", {"gpu_order": ["A100"], "high_mem": True}, who=alice, t=T0 + 2)
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "A100", "high_mem": True}]}, who=alice, t=T0 + 3)
        hv = CLP.get_pool_host_view("colab:alice", who=alice, t=T0 + 4)
        self.assertEqual(hv["targets"], [{"accel": "A100", "high_mem": True}])
        self.assertTrue(hv["grab"]["explicit_targets"])
        CLP.update_colab_grab_settings("colab:alice", {"targets": None}, who=alice, t=T0 + 5)
        hv2 = CLP.get_pool_host_view("colab:alice", who=alice, t=T0 + 6)
        self.assertFalse(hv2["grab"]["explicit_targets"])
        self.assertEqual(hv2["targets"], [{"accel": "A100", "high_mem": True}])

    def test_1173_codex_p2_manual_instances_sync_stale(self) -> None:
        """#1173 Codex P2 #5：overview_pools_for_user 将手工在线实例纳入 colab_sync_stale，双实例关一台不误判 ended。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        EP.save_colab("alice", {"balance": 80.0, "rate": 4.0, "active": 2, "updated": T0}, t=T0)
        EP.push({"host_id": "colab-man-1", "instance_id": "i-m1", "project": "proj-a", "accel": "T4", "cu_rate": 2.0, "started_at": T0}, who="alice", who_role="user", t=T0 + 10)
        EP.push({"host_id": "colab-man-2", "instance_id": "i-m2", "project": "proj-a", "accel": "T4", "cu_rate": 2.0, "started_at": T0}, who="alice", who_role="user", t=T0 + 12)
        EP.push({"host_id": "colab-man-1", "instance_id": "i-m1", "project": "proj-a", "accel": "T4", "closing": True, "released": True}, who="alice", who_role="user", t=T0 + 60)
        with mock.patch.object(CLP.util, "now", return_value=T0 + 120):
            p1 = CLP.overview_pools_for_user(alice)[0]
        self.assertIsNone(p1["sync_stale"])
        self.assertEqual(p1["rate"], 4.0)
        EP.push({"host_id": "colab-man-2", "instance_id": "i-m2", "project": "proj-a", "accel": "T4", "closing": True, "released": True}, who="alice", who_role="user", t=T0 + 180)
        with mock.patch.object(CLP.util, "now", return_value=T0 + 200):
            p2 = CLP.overview_pools_for_user(alice)[0]
        self.assertIsNotNone(p2["sync_stale"])
        self.assertEqual(p2["sync_stale"]["reason"], "ended")

    def test_1173_codex_r2_p2_personal_pool_and_paused_attention(self) -> None:
        """#1173 Codex R2 P2 #1/#3：overview_hosts 与 users.view 保留手工实例 personal_pool；paused 抢卡任务暴露温和恢复提示。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 + 1)
        EP.push({"host_id": "colab-man-p1", "instance_id": "i-mp1", "project": "proj-a", "accel": "T4", "cu_rate": 1.96, "started_at": T0}, who="alice", who_role="user", t=T0 + 10)
        hs, _ = EP.overview_hosts([{"id": "proj-a", "title": "项目 A"}], {}, {}, T0 + 12)
        h_man = next(x for x in hs if x["id"] == "colab-man-p1")
        self.assertEqual(h_man.get("personal_pool"), "colab:alice")
        self.assertNotIn("colab_pool", h_man)
        snap = {"generated": T0 + 12, "hosts": hs, "projects": [{"id": "proj-a", "title": "项目 A"}], "regs": [], "events": [], "alerts": []}
        view_a = U.view(alice, snap, U.access(alice, snap))
        vh = next(x for x in view_a["hosts"] if x["id"] == "colab-man-p1")
        self.assertEqual(vh.get("personal_pool"), "colab:alice")
        # P2 #3：paused 抢卡任务经 _grab_attention_view 输出温和提示（paused_only=True, tripped=False）
        with DB.colab_write_tx("写入 paused 抢卡任务") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            grab = CLP._norm_colab_grab(ps.get("grab"))
            grab["tasks"] = [{"id": "cg-p1", "status": "paused", "job_name": "j_wait", "accel": "A100", "reason": "当前全部档位暂不可用"}]
            CLP._save_grab_in_tx(conn, "colab:alice", ps, grab, T0 + 15)
        att = CLP.overview_pools_for_user(alice)[0]["grab_attention"]
        self.assertIsNotNone(att)
        self.assertTrue(att["paused_only"])
        self.assertFalse(att["tripped"])
        self.assertIn("自动申请已暂停", att["title"])

    def test_1173_codex_r2_p2_cold_start_cpu_and_shared_pool_log(self) -> None:
        """#1173 Codex R2 P2 #2/#4：真实冷启动 CPU 尝试不计入 gpu_h；普通算力池共享清单日志须走 pool:<id>。"""
        alice = _ident("alice")
        CLP.ensure_pool("alice", t=T0 - 7200)
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["cpu_cold | echo 1"])
        with DB.colab_write_tx("冷启动 CPU 任务") as conn:
            jid = int(conn.execute("SELECT job_id FROM colab_jobs WHERE name = 'cpu_cold'").fetchone()[0])
            card = {
                "host_id": "vm-cpu-cold", "instance_id": "i-cc1", "session_name": "labmon-pool-alice-cc",
                "accel": "CPU", "high_mem": False, "state": "launching",
                "pending_job": {"job_id": jid, "attempt_id": "att-cc1", "project": "proj-a", "jobs_name": "q.txt", "job_name": "cpu_cold", "submitted_by": "alice"},
            }
            res = CLP._commit_launching_card_running_in_tx(conn, "colab:alice", "alice", "labmon-pool-alice-cc", card, CLP._blank_colab_grab(), "op-cc1", T0 - 3600)
            self.assertTrue(res["launched"])
        live = mock.Mock(return_value={"lines": ["已运行"]})
        CLP.queue_log(alice, "proj-a", "colab:alice", "q.txt", "cpu_cold", live_log_fn=live, t=T0 - 1)
        self.assertEqual(live.call_args.args[1]["root"], "/tmp/labmon/leases/att-cc1/work")
        CLP.record_attempt_finish("att-cc1", status="done", rc=0, t=T0)
        ser = CLP.colab_pool_series("colab:alice", who=alice, range_key="24h", t=T0)
        gh = {m["key"]: m["total_gpu_h"] for m in ser["members"]}
        self.assertEqual(gh["alice"], 0.0)
        # P2 #4：共享清单登记在 pool:p1 下，read_job_log 传 pool:p1 返回 200，错传物理机 h1 返回 403
        write_atomic(CF.hosts_file(), '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\nusers = ["alice"]\n\n[[pools]]\nid = "p1"\nlabel = "P1"\nhosts = ["h1"]\n')
        sh_snap = {"regs": [{"host": "pool:p1", "home": None, "queues": [{"project": "proj-a", "root": "/r", "jobs": "sh.txt", "shared": "p1"}]}], "hosts": []}
        with mock.patch.object(QCTL, "_run_remote", return_value={"lines": ["ok"], "size": 3, "truncated": False}):
            out = QCTL.read_job_log(alice, "proj-a", "pool:p1", "sh.txt", "j1", root="/r", snap=sh_snap)
            self.assertTrue(out["ok"])
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.read_job_log(alice, "proj-a", "h1", "sh.txt", "j1", root="/r", snap=sh_snap)
            self.assertEqual(cm.exception.code, 403)

    def test_1173_recheck_personal_pool_strip_non_colab_cpu_hints_and_frozen_reconcile(self) -> None:
        """#1173 熔断复核 7 项：非成员管理员剥离 personal_pool、非 Colab 临时机不带 personal_pool、ngpu=0 排除与 paused+sent 对账。"""
        alice, bob, boss = _ident("alice"), _ident("bob"), _ident("boss", "admin")
        PJ.put_config("proj-unowned", 'id = "proj-unowned"\ntitle = "无主项目"\n')
        CLP.ensure_pool("alice", t=T0 - 7200)
        join_colab_pool("colab:alice", "bob", who=alice, t=T0 - 7200)
        # 1) 非成员管理员看无主项目的 Colab 手工实例：必须剥离 personal_pool，且普通非 Colab 临时机绝不带 personal_pool
        EP.push({"host_id": "colab-unowned", "instance_id": "i-u1", "project": "proj-unowned", "accel": "T4", "started_at": T0}, who="alice", who_role="user", t=T0 + 10)
        EP.push({"host_id": "tmp-worker-1", "instance_id": "i-t1", "project": "proj-a", "started_at": T0}, who="alice", who_role="user", t=T0 + 11)
        hs, _ = EP.overview_hosts([{"id": "proj-a", "title": "A"}, {"id": "proj-unowned", "title": "U"}], {}, {}, T0 + 12)
        h_u = next(x for x in hs if x["id"] == "colab-unowned")
        h_t = next(x for x in hs if x["id"] == "tmp-worker-1")
        self.assertEqual(h_u.get("personal_pool"), "colab:alice")
        self.assertNotIn("personal_pool", h_t)
        snap = {"generated": T0 + 12, "hosts": hs, "projects": [{"id": "proj-unowned", "title": "U"}], "regs": [], "events": [], "alerts": []}
        v_boss = U.view(boss, snap)
        vh_boss = next(x for x in v_boss["hosts"] if x["id"] == "colab-unowned")
        self.assertNotIn("personal_pool", vh_boss)
        self.assertNotIn("personal_pool", U.visible_ephemeral(boss, snap, "proj-unowned")[0])
        # 成员 bob 经池级脱敏 manual_online 可见手工实例，不暴露池主私有项目
        bob_p = next(p for p in CLP.overview_pools_for_user(bob) if p["pool_id"] == "colab:alice")
        self.assertTrue(any(m["host_id"] == "colab-unowned" for m in bob_p["manual_online"]))
        self.assertTrue(all("project" not in m for m in bob_p["manual_online"]))
        # 2) 真实 # gpus=0 声明（WP.job_hints -> ngpu=0，含历史行 meta 无 accel 走 j.hints_json 兜底）排除 GPU 时长
        QCTL.new_queue(alice, "proj-a", "colab:alice", "cpu.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "cpu.txt", ["j_ngpu0 | echo cpu # gpus=0"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "cpu.txt", "j_ngpu0", host_id="vm-ng0", t=T0 - 3600)
        with DB.colab_write_tx("清空历史 meta.accel 模拟存量行") as conn:
            conn.execute("UPDATE colab_attempts SET meta_json = '{}' WHERE attempt_id = ?", (att["attempt_id"],))
            conn.execute("UPDATE colab_leases SET meta_json = '{}' WHERE attempt_id = ?", (att["attempt_id"],))
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0)
        ser = CLP.colab_pool_series("colab:alice", who=alice, range_key="24h", t=T0)
        self.assertEqual({m["key"]: m["total_gpu_h"] for m in ser["members"]}["alice"], 0.0)
        # 3) 切主冻结 paused + submit_sent 任务：_grab_attention_view 透出 last_note 与 frozen，且允许发起 reconcile
        with DB.colab_write_tx("写入冻结暂停在途任务") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            grab = CLP._norm_colab_grab(ps.get("grab"))
            grab["lease_frozen"] = True
            grab["tasks"] = [{"id": "cg-frz", "status": "paused", "job_name": "j1", "last_note": "主备切换已冻结整池", "attempt": {"submit_sent": True, "refused": False}}]
            CLP._save_grab_in_tx(conn, "colab:alice", ps, grab, T0 + 20)
        att_v = CLP.overview_pools_for_user(alice)[0]["grab_attention"]
        self.assertTrue(att_v and att_v["frozen"] and "主备切换已冻结整池" in att_v["msg"])
        rec_out = CLP.control_colab_grab_task("colab:alice", "reconcile", "cg-frz", who=alice, t=T0 + 25)
        self.assertTrue(rec_out["ok"])

    def test_1173_codex_r3_p2_manual_series_and_pre_open_expire_gate(self) -> None:
        """#1173 Codex R3 P2 #1/#2：手工 T4 实例纳入 /series GPU/显存与 gpu_h（不与受管热卡双算）；0 余额+订阅+旧手填 expire_at 严守 pre_open 门控。"""
        alice, bob = _ident("alice"), _ident("bob")
        CLP.ensure_pool("alice", t=T0 - 7200)
        CLP.ensure_pool("bob", t=T0 - 7200)
        # 1) 真实 EP.push 上报 1 小时 T4 手工实例任务（结束落 SQLite usage）+ 另一池 bob 的手工实例（隔离）+ 纯 CPU 手工实例（不计 gpu_h）
        EP.push({
            "host_id": "colab-man-t4", "instance_id": "i-mt4", "project": "proj-a", "accel": "T4", "cu_rate": 1.96,
            "started_at": T0 - 3600, "closing": True, "released": True,
            "jobs": [{"id": "m_gpu", "status": "done", "start_ts": T0 - 3600, "end_ts": T0, "rc": 0, "util_mean": 76.0, "vram_peak": 8192}],
        }, who="alice", who_role="user", t=T0)
        EP.push({
            "host_id": "colab-man-cpu", "instance_id": "i-mcpu", "project": "proj-a", "accel": "CPU",
            "started_at": T0 - 3600, "closing": True, "released": True,
            "jobs": [{"id": "m_cpu", "status": "done", "start_ts": T0 - 3600, "end_ts": T0, "rc": 0}],
        }, who="alice", who_role="user", t=T0)
        EP.push({
            "host_id": "colab-bob-t4", "instance_id": "i-bt4", "project": "proj-b", "accel": "T4",
            "started_at": T0 - 3600, "closing": True, "released": True,
            "jobs": [{"id": "b_gpu", "status": "done", "start_ts": T0 - 3600, "end_ts": T0, "rc": 0, "util_mean": 10.0, "vram_peak": 1536}],
        }, who="bob", who_role="user", t=T0)
        # 同池另跑 1 小时受管热卡并同步推 EP.push，验证不重复累加（总计 1.0 手工 + 1.0 受管 = 2.0h，绝非 3.0h）
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["mng_1 | echo 1"])
        att = CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "mng_1", host_id="colab-mng-1", instance_id="i-mng1", accel="T4", t=T0 - 3600)
        EP.push({
            "host_id": "colab-mng-1", "instance_id": "i-mng1", "project": "proj-a", "colab_pool": "colab:alice", "accel": "T4",
            "started_at": T0 - 3600, "closing": True, "released": True,
            "jobs": [{"id": "mng_1", "status": "done", "start_ts": T0 - 3600, "end_ts": T0, "rc": 0, "util_mean": 76.0, "vram_peak": 8192}],
        }, who="alice", who_role="user", t=T0)
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0)
        ser = CLP.colab_pool_series("colab:alice", who=alice, range_key="24h", t=T0)
        self.assertIsNotNone(ser["summary"]["gpu"]["avg"])
        self.assertAlmostEqual(ser["summary"]["gpu"]["avg"], 76.0, places=1)
        self.assertAlmostEqual(ser["summary"]["vram"]["avg_pct"], 50.0, places=1)
        self.assertAlmostEqual({m["key"]: m["total_gpu_h"] for m in ser["members"]}["alice"], 2.0, places=2)
        # 2) 余额 0 + 月度订阅 + 历史过期手填 expire_at -> pre_open=False，effective_expire_at 必须为 None
        EP.save_colab("alice", {"subscription": {"grant_day": 15, "monthly_cu": 100.0}, "balance": 0.0, "expire_at": "2020-01-01"}, t=T0 + 5)
        with mock.patch.object(CLP.util, "now", return_value=T0 + 10):
            p_zero = CLP.overview_pools_for_user(alice)[0]
        self.assertFalse(p_zero["pre_open"])
        self.assertIsNone(p_zero["effective_expire_at"])


class ColabViewerPrivacyTest(MediumTest):
    pid = "colab:alice"

    def setUp(self):
        _seed_accounts_and_projects(self)
        self.owner = _ident("alice")
        self.member = _ident("bob")
        self.admin = U.read_viewer(_ident("boss", "admin"), "all")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool(self.pid, "bob", who=self.owner, t=T0)

    def overview(self, viewer):
        pools = CLP.overview_pools_for_user(viewer, snap={"generated": T0, "hosts": []})
        return next(p for p in pools if p["pool_id"] == self.pid)

    def test_role_endpoint_and_attention(self):
        name = "labmon-pool-alice-01"
        card = dict(session_name=name, host_id="vm-test", accel="T4", state="warm_idle",
                    attach_by="endpoint", endpoint="ep-test", origin_op_id="new-test", idle_since=T0)
        task = dict(id="cg-test", status="paused", submitted_by="bob", last_err="原始原因")
        with DB.colab_write_tx("写入合成热卡与暂停任务") as conn:
            grab = CLP._norm_colab_grab(None)
            grab.update(warm_cards={name: card}, tasks=[task])
            CLP._save_grab_in_tx(conn, self.pid, {}, grab, T0)
        own = self.overview(self.owner)
        self.assertEqual(own["role"], "owner")
        self.assertEqual(own["warm_cards"][0]["endpoint"], "ep-test")
        for viewer, role in [(self.member, "member"), (self.admin, "observer"), (self.admin, "member")]:
            if viewer is self.admin and role == "member":
                join_colab_pool(self.pid, viewer.name, who=self.owner, t=T0)
            pool = self.overview(viewer)
            self.assertEqual(pool["role"], role)
            self.assertFalse(pool["is_owner"])
            self.assertNotIn("endpoint", pool["warm_cards"][0])
            self.assertEqual(pool["grab_attention"]["msg"], "自动申请已暂停，等待池主核对处理")
            host = CLP.get_pool_host_view(self.pid, who=viewer)
            self.assertNotIn("endpoint", host["warm_cards"][0])

    def test_preview_requires_safe_endpoint_and_owner(self):
        card = dict(state="warm_idle", accel="T4", attach_by="endpoint", host_id="vm-test")
        grab = dict(warm_cards={"demo": card})
        with DB.colab_read_conn() as conn:
            for owner, attach, endpoint in [(True, "endpoint", None), (True, "endpoint", "bad?query"),
                                            (True, "name", "ep-test"), (False, "endpoint", "ep-test")]:
                card["attach_by"] = attach
                if endpoint is not None:
                    card["endpoint"] = endpoint
                preview, = CLP._pool_warm_cards_preview(conn, self.pid, grab, now=T0, is_owner_view=owner)
                self.assertNotIn("endpoint", preview)

    def test_effective_expiry_in_shared_budget(self):
        lane = dict(id="q", host=self.pid, type="colab_pool")
        snap = dict(id="proj-a", generated=T0, hosts=[], lanes=[lane], jobs=[], summary={})
        raw = "2020-01-01"
        for offset, balance in enumerate((60, 0)):
            EP.save_colab("alice", dict(balance=balance, expire_at=raw,
                                        subscription=dict(grant_day=10, monthly_cu=100)), t=T0 - 1 + offset)
            own = self.overview(self.owner)
            self.assertEqual(own["balance"], balance)
            expected = own["next_lot"]["exp_date"] if balance else None
            self.assertEqual(own["effective_expire_at"], expected)
            budget = EP.colab_budget("proj-a", snap, T0, rates=False)
            self.assertEqual(budget["expire_at"], raw)
            self.assertEqual(budget["effective_expire_at"], expected)
            for viewer in (self.member, self.admin):
                result = CLP.filter_project_snapshot_for_viewer(dict(snap, colab_budget=budget), viewer)
                shared = result["colab_budget"]
                for item in (shared, shared["pools"][0]):
                    self.assertNotIn("expire_at", item)
                    self.assertEqual(item["effective_expire_at"], expected)


class ColabViewFieldsTest(SmallTest):
    def test_manual_expiry_requires_open_balance(self):
        raw = "2030-01-01"
        self.assertEqual(EP.colab_effective_expire_at(None, raw, True), raw)
        self.assertIsNone(EP.colab_effective_expire_at(None, raw, False))
        self.assertEqual(EP.colab_effective_expire_at({"exp_date": "2029-01-01"}, raw, True), "2029-01-01")

    def test_strip_card_and_slot_endpoint(self):
        from labmon.colab_pool.views import _hide_other_jobs
        card = dict(endpoint="ep-card", slots=[dict(endpoint="ep-slot")])
        _hide_other_jobs([card], {"tasks": []}, "viewer", hide_others=False)
        self.assertEqual(card, {"slots": [{}]})

    def test_attention_defaults(self):
        from labmon.colab_pool.views import _grab_attention_view
        for status, frozen, action, hint in [
            ("paused", True, "核实后解冻", "主备切换后已暂缓自动申请，等待池主核实处理"),
            ("paused", False, "查看原因并恢复", "自动申请已暂停，等待池主核对处理"),
            ("tripped", False, "查看详情并恢复", "自动申请遇到异常，等待池主核对处理"),
        ]:
            task = dict(status=status)
            grab = dict(tasks=[task], lease_frozen=frozen)
            self.assertIn(action, _grab_attention_view(grab)["msg"])
            self.assertEqual(_grab_attention_view(grab, is_owner=False)["msg"], hint)
            task["last_note"] = "内部说明"
            self.assertEqual(_grab_attention_view(grab)["msg"], "内部说明")
            self.assertEqual(_grab_attention_view(grab, is_owner=False)["msg"], hint)


class ColabSeriesBoundaryTest(MediumTest):
    def setUp(self) -> None:
        _seed_accounts_and_projects(self)
        CLP.ensure_pool("alice", t=T0 - 7200)
        self.alice = _ident("alice")

    def series(self, now=T0):
        return CLP.colab_pool_series("colab:alice", who=self.alice, t=now)

    def test_resources_and_single_member(self):
        pool = CLP.overview_pools_for_user(self.alice)[0]
        row, = pool["member_stats"]
        self.assertEqual((row["fair_rank"], row["fair_state"], row["actual_share"]), (None, "ok", 0))
        self.assertEqual((pool["timeline"]["lanes"], pool["timeline"]["items"]), ([], []))
        for i in (1, 2):
            EP.push(dict(host_id=f"colab-demo-{i}", instance_id=f"demo-{i}", project="proj-a", accel="T4",
                         started_at=T0 - 1800, cpu_count=4 * i, cpu_pct=25 * i,
                         mem=dict(used_gb=2 * i, limit_gb=8 * i)), who=self.alice.name, who_role="user", t=T0)
        EP.overview_hosts([dict(id="proj-a")], {}, {}, T0)
        series = self.series()
        metrics = series["metrics"]
        self.assertEqual([metrics[k][-1] for k in ("cpu_used", "cpu_total", "cpu_pct")], [5, 12, 41.7])
        self.assertEqual([metrics[k][-1] for k in ("mem_used", "mem_total", "mem_pct")], [6, 24, 25])
        for key, value in (("cpu", 5), ("mem", 6)):
            summary = series["summary"][key]
            self.assertEqual(summary["peak_ts"], series["ts"][-1])
            self.assertEqual(summary["peak_abs"], value)
            self.assertEqual(summary["avg_pct"], summary["peak_pct"])

    def test_cpu_only_peak_and_missing_quota(self):
        args = self.alice, "proj-a", "colab:alice", "cpu.txt"
        QCTL.new_queue(*args)
        QCTL.add_jobs(*args, ["cpu_sample | echo ok # ngpu=0"])
        hid = "vm-demo-only"
        CLP.record_attempt_start(args[2], args[1], args[3], "cpu_sample", host_id=hid, accel="CPU", t=T0 - 7200)
        for t, cpu, anon in ((T0 - 3600, 6, 3), (T0, 2, 1)):
            OV._series({"id": hid}, {"info": dict(cpu_used=cpu, mem=dict(limit=12, used=9, anon=anon))}, t, sharded=False)
        series = self.series()
        self.assertEqual(series["members"][0]["total_gpu_h"], 0)
        self.assertEqual(series["metrics"]["mem_used"][-2:], [3, 1])
        self.assertEqual(series["metrics"]["cpu_pct"][-2:], [None, None])
        self.assertEqual(series["summary"]["cpu"]["avg_used"], 4)
        for key in ("cpu", "mem"):
            self.assertEqual(series["summary"][key]["peak_ts"], series["ts"][-2])

    def test_shared_preview(self):
        from tests.pages import snapshots
        data = snapshots.overview_colab_invite()
        pool = data["colab_pools"][0]
        hot = next(c for c in pool["warm_cards"] if len(c.get("slots", [])) > 1)
        self.assertIn(hot["host_id"], {h["id"] for h in data["hosts"]})
        rows = [b for b in pool["timeline"]["items"] if b["lane_id"] == hot["host_id"]]
        self.assertEqual(len({r["owner"] for r in rows}), 2)
        self.assertAlmostEqual(sum(r["due_share"] for r in pool["member_stats"]), 1)
        self.assertAlmostEqual(sum(pool["cu_summary"]["by_kind"].values()), pool["cu_summary"]["total_cu"])
        for series in data["_colab_series"][pool["pool_id"]].values():
            for key in ("cpu", "mem", "gpu", "vram", "cu"):
                self.assertIn(series["summary"][key]["peak_ts"], series["ts"])
            self.assertEqual(len(series["members"][0]["gpu_h"]), len(series["ts"]))

    def test_series_private_etag(self):
        path = "colab:alice"
        join_colab_pool(path, "bob", who=self.alice, t=T0)
        owner, member = [fixtures.make_token(u, "user", ("read",)) for u in (self.alice.name, "bob")]
        url = f"/api/colab/pools/{path}/series"
        with mock.patch.object(S, "_now", return_value=T0):
            code, headers, _ = fixtures.memory_request(url, owner)
            self.assertEqual(code, 200)
            tag = headers["ETag"]
            self.assertEqual(headers["Cache-Control"], "private, no-cache")
            code, _, body = fixtures.memory_request(url, owner, etag=tag)
            self.assertEqual((code, body), (304, b""))
            code, headers, _ = fixtures.memory_request(url, member, etag=tag)
            self.assertEqual(code, 200)
            self.assertNotEqual(headers["ETag"], tag)
            self.assertEqual(fixtures.memory_request(url, fixtures.make_token(), etag=tag)[0], 403)

    def test_initial_gpu_and_status_read_gap(self):
        hid = "colab-sample"
        EP.register_agent({"host_id": hid, "instance_id": "i-demo", "project": "proj-a"}, who="alice", t=T0)
        gpu = {"index": 0, "uuid": "GPU-demo", "name": "NVIDIA L4", "mem_total": 22000, "mem_used": 40}

        def view():
            return EP.overview_hosts([{"id": "proj-a"}], {}, {}, T0 + 8)[0][0]

        with mock.patch.object(AG, "_bundle_sha", return_value=None):
            AG.sync(hid, {"status": None, "ephemeral_meta": {"gpus": [gpu]}}, t=T0)
            first = view()
            card = first["status"]["info"]["gpus"][0]
            self.assertEqual((card["name"], card["free"]), ("NVIDIA L4", 21960))
            self.assertFalse(first.get("worker_up"))
            st = fixtures.fake_status(host=hid, t=T0 + 1)
            AG.sync(hid, {"status": st}, t=T0 + 1)
            st["info"]["gpus"] = [dict(card, util=42)]
            self.assertTrue(AG.sync(hid, {"status": st}, t=T0 + 2)[1])
            st["info"]["gpus"][0]["util"] = 52
            self.assertFalse(AG.sync(hid, {"status": st}, t=T0 + 3)[1])
            gap = {"status": None, "status_error": "状态读取失败"}
            resp, _, _ = AG.sync(hid, gap, t=T0 + 4)
            self.assertFalse(resp["need_full_status"])
            self.assertIsNone(resp["status_sha"])
            preserved = view()
            self.assertEqual(preserved["status"]["info"]["gpus"][0]["util"], 52)
            self.assertEqual(preserved["status"]["t"], T0 + 1)
            self.assertEqual(preserved["status_error"], gap["status_error"])
            AG.sync(hid, dict(gap, worker_alive=False), t=T0 + 5)
            self.assertIsNone(view()["status"])
            AG.sync(hid, {"status": st}, t=T0 + 6)
            AG.sync(hid, dict(gap, stopped="已停机"), t=T0 + 7)
            self.assertIsNone(view()["status"])

    def test_observed_rates_for_manual_and_warm_cards(self):
        from labmon.colab_pool.billing import _canon_accel_key
        full = "NVIDIA A100-SXM4-40GB"
        for name, key in [(full, "A100"), ("NVIDIA L4", "L4"), ("Tesla T4", "T4"), ("NVIDIA L40S", "L40S")]:
            self.assertEqual(_canon_accel_key(name), key)
        EP.push({"host_id": "colab-test", "instance_id": "i-1", "project": "proj-a", "accel": full,
                 "gpus": [{"name": full, "mem_total": 40000}], "jobs": []}, who="alice", t=T0)
        grab = {"warm_cards": {
            "s": {"host_id": "vm-one", "state": "warm_idle", "accel": full},
            "t": {"host_id": "vm-two", "state": "busy", "accel": full},
        }}

        def rates():
            host = EP.overview_hosts([{"id": "proj-a"}], {}, {}, T0)[0][0]
            with mock.patch("labmon.util.now", return_value=T0):
                pool = next(p for p in CLP.overview_pools_for_user(self.alice) if p["pool_id"] == "colab:alice")
            with DB.colab_read_conn() as conn:
                warm = CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=T0)
            return [host["cu_rate"], pool["manual_online"][0]["cu_rate"], *(w["cu_rate"] for w in warm)]

        def observe(name, rate, end):
            row = fixtures.usage_row(name, "proj-a", end - 300, end, eph=1, accel=name, cu_rate=rate, t=end)
            DB.keep_usage("vm-history", [row], t=T0)

        observe("L4", 4.1, T0 - 60)
        observe("A100", 9.1, T0 - 31 * 86400)
        self.assertEqual(rates(), [None] * 4)
        observe("A100", 11.6, T0 - 300)
        self.assertEqual(rates(), [11.6] * 4)
        observe(full, 12.3, T0 - 120)
        self.assertEqual(rates(), [12.3] * 4)
        self.assertIsNone(EP._load_all_cached()[0].get("cu_rate"))

    def test_snapshot_and_usage_end_at_observation_time(self) -> None:
        EP.push({
            "host_id": "colab-live", "instance_id": "i-live", "project": "proj-a", "accel": "T4",
            "started_at": T0 - 600, "gpus": [{"util": 80, "mem_used": 4096, "mem_total": 16384}],
            "jobs": [{"id": "train", "status": "running", "start_ts": T0 - 600}],
        }, who="alice", who_role="user", t=T0)
        self.assertIsNone(self.series(T0 - 10)["summary"]["gpu"]["avg"])
        ser = self.series()
        self.assertEqual(ser["summary"]["vram"]["avg_pct"], 25)
        self.assertEqual(ser["summary"]["gpu"]["avg"], 80)
        self.assertEqual(ser["members"][0]["total_gpu_h"], 0.17)
        with self.assertRaises(EP.EphemeralError) as stale:
            EP.request_stop("colab-live", who="alice", instance_id="i-old", t=T0)
        self.assertEqual(stale.exception.code, 409)
        self.assertFalse(EP._load_all_cached()[0].get("want_stop"))

    def test_managed_attempt_identity_cpu_and_manual_overlap(self) -> None:
        pid = "colab:alice"
        QCTL.new_queue(self.alice, "proj-a", pid, "q.txt")
        QCTL.add_jobs(self.alice, "proj-a", pid, "q.txt", ["train | echo 1", "cpu | echo 2 # gpu=CPU"])
        att = CLP.record_attempt_start(pid, "proj-a", "q.txt", "train", host_id="colab-live", accel="T4", t=T0 - 3600)
        with self.assertRaises(QCTL.QueueError) as stale:
            QCTL.kill_job(self.alice, "proj-a", pid + ":q.txt", "train", attempt_id="old")
        self.assertEqual(stale.exception.code, 409)
        self.assertIn("执行", stale.exception.msg)
        CLP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 - 1800)
        cpu = CLP.record_attempt_start(pid, "proj-a", "q.txt", "cpu", host_id="colab-live", accel="CPU", t=T0 - 1800)
        row = {"p": "proj-a", "queue": "ephemeral", "s": T0 - 3000, "t": T0 - 1900, "accel": "T4", "u": 40}
        DB.keep_usage("colab-live", [
            dict(row, n="train", attempt_id=att["attempt_id"]),
            dict(row, n="cpu", s=T0 - 1200, t=T0 - 900, attempt_id=cpu["attempt_id"], u=100),
            dict(row, n="pending", s=T0 - 900, t=T0 + 10, u=100),
        ], t=T0, keep_s=86400)
        DB.keep_usage("colab-other", [dict(row, n="wrong", attempt_id=att["attempt_id"], u=100)], t=T0, keep_s=86400)
        ser = self.series()
        self.assertEqual(ser["summary"]["gpu"]["avg"], 40)
        self.assertEqual(ser["members"][0]["total_gpu_h"], 0.5)

    def test_foreign_host_reuse_and_future_cu(self) -> None:
        EP.push({"host_id": "colab-reused", "instance_id": "i-new", "project": "proj-a",
                 "accel": "T4", "started_at": T0 - 600}, who="alice", who_role="user", t=T0)
        row = {"queue": "ephemeral", "s": T0 - 4500, "t": T0 - 900, "accel": "T4", "u": 90}
        DB.keep_usage("colab-reused", [
            dict(row, n="old", p="proj-b"),
            dict(row, n="new", p="proj-a", s=T0 - 600, t=T0, u=30),
        ], t=T0, keep_s=86400)
        with DB.colab_write_tx("构造跨时刻账本") as conn:
            conn.executemany("INSERT INTO colab_cu_ledger(pool_id,t0,t1,kind,user,cu) VALUES('colab:alice',?,?,'personal','alice',?)",
                             [(T0 - 30, T0 + 30, 2), (T0 + 1, T0 + 5, 4)])
        ser = self.series()
        self.assertEqual(ser["members"][0]["total_gpu_h"], 0.17)
        self.assertEqual(ser["summary"]["gpu"]["avg"], 30)
        self.assertEqual(ser["summary"]["cu"]["total"], 1)

    def test_explicit_personal_pool_and_member_provider_fields(self) -> None:
        join_colab_pool("colab:alice", "bob", who=self.alice, t=T0)
        EP.save_colab("alice", {"balance": 100, "expire_at": "2030-01-01"}, t=T0)
        EP.push({"host_id": "colab-private", "instance_id": "i-private", "project": "proj-a",
                 "started_at": T0 - 10, "accel": "T4"}, who="alice", who_role="user", t=T0)
        PJ.set_owner("proj-a", "bob", "alice")
        bob = _ident("bob")
        pools = {p["pool_id"]: p for p in CLP.overview_pools_for_user(bob)}
        self.assertFalse(pools["colab:bob"]["manual_online"])
        self.assertEqual(len(pools["colab:alice"]["manual_online"]), 1)
        shared = CLP.get_pool("colab:alice", for_viewer=bob)
        self.assertNotIn("expire_at", shared["provider_state"])
        self.assertNotIn("configured", shared["host_summary"]["provider_info"])
        self.assertNotIn("configured", CLP.get_pool_host_view("colab:alice", who=bob)["provider"])
        self.assertEqual(pools["colab:alice"]["effective_expire_at"], "2030-01-01")

    def test_manual_explicit_cpu_on_gpu_instance_is_not_gpu_time(self) -> None:
        job = {"id": "cpu", "status": "running", "start_ts": T0 - 3600, "gpus": []}
        rec = {"host_id": "colab-cpu", "instance_id": "i-cpu", "project": "proj-a",
               "started_at": T0 - 3600, "accel": "T4", "jobs": [job]}
        EP.push(rec, who="alice", who_role="user", t=T0 - 10)
        self.assertEqual(self.series()["members"][0]["total_gpu_h"], 0)
        job.update(status="done", end_ts=T0, rc=0)
        EP.push(dict(rec, closing=True, released=True), who="alice", who_role="user", t=T0)
        self.assertEqual(self.series()["members"][0]["total_gpu_h"], 0)

    def test_manual_partial_overlap_and_dual_metric_fallback(self) -> None:
        pid = "colab:alice"
        QCTL.new_queue(self.alice, "proj-a", pid, "q.txt")
        QCTL.add_jobs(self.alice, "proj-a", pid, "q.txt", ["train | echo 1"])
        EP.push({"host_id": "colab-live", "instance_id": "i-live", "project": "proj-a", "accel": "T4",
                 "started_at": T0 - 3600, "gpus": [{"util": 70, "mem_used": 4096, "mem_total": 16384}],
                 "jobs": [{"id": "manual", "status": "running", "start_ts": T0 - 3600}]},
                who="alice", who_role="user", t=T0)
        CLP.record_attempt_start(pid, "proj-a", "q.txt", "train", host_id="colab-live", instance_id="i-live", t=T0 - 1800)
        OV._series({"id": "colab-live"}, {"info": {"gpus": [{"util": 40}]}}, T0, sharded=False)
        ser = self.series()
        self.assertEqual(ser["members"][0]["total_gpu_h"], 1)
        self.assertEqual(ser["summary"]["gpu"]["avg"], 40)
        self.assertEqual(ser["summary"]["vram"]["avg_pct"], 25)

    def test_cancel_only_confirmed_queue_entry(self) -> None:
        args = (self.alice, "proj-a", "colab:alice", "q.txt")
        QCTL.new_queue(*args)

        def submit():
            QCTL.add_jobs(*args, ["train | echo 1"])
            pool = CLP.overview_pools_for_user(self.alice)[0]
            return pool["waiting"][0]["job_id"]

        first = submit()
        QCTL.rm_jobs(*args, ["train"], job_id=first)
        second = submit()
        with self.assertRaises(QCTL.QueueError) as stale:
            QCTL.rm_jobs(*args, ["train"], job_id=first)
        self.assertEqual(stale.exception.code, 409)
        QCTL.rm_jobs(*args, ["train"], job_id=second)

    def test_visible_ephemeral_pool_fields_and_series_route(self) -> None:
        EP.push({"host_id": "colab-one", "instance_id": "i-one", "project": "proj-a",
                 "started_at": T0 - 120, "accel": "T4"}, who="alice", who_role="user", t=T0)
        projects = [{"id": "proj-a"}]
        hosts, _ = EP.overview_hosts(projects, {}, {}, T0)
        snap = {"projects": projects, "hosts": hosts}
        self.assertEqual(U.visible_ephemeral(self.alice, snap)[0]["personal_pool"], "colab:alice")
        self.assertIn("job_log", hosts[0]["unsupported"])
        PJ.set_owner("proj-a", "bob", "alice")
        bob = _ident("bob")
        self.assertNotIn("personal_pool", U.visible_ephemeral(bob, snap)[0])
        self.assertEqual(hosts[0]["personal_pool"], "colab:alice")
        handler = object.__new__(S.Handler)
        path = "/api/colab/pools/colab:%61lice/series"
        route = S.route_of("GET", path)
        self.assertEqual(route.handler, "_get_colab_pool_series")
        for who in (bob, _ident("charlie", "admin")):
            with self.assertRaises(U.Denied) as denied:
                handler._own(route, path, who)
            self.assertEqual(denied.exception.code, 403)
        join_colab_pool("colab:alice", "bob", who=self.alice, t=T0)
        self.assertTrue(handler._own(route, path, bob))
        self.assertEqual(U.visible_ephemeral(bob, snap)[0]["personal_pool"], "colab:alice")

    def test_1184_member_overview_drive_sync_flag_without_leaking_owner_drive(self) -> None:
        """#1184 P2：非池主成员视图准确透出 effective_require_drive_sync 布尔且绝不泄露池主私密 Drive 配置/远端名。"""
        bob = _ident("bob")
        join_colab_pool("colab:alice", "bob", who=self.alice, t=T0)
        with DB.colab_write_tx("写入池主私密 Drive 配置与同步启用") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            ps["drive"] = {
                "enabled": True, "pool_tag": "secret-owner-drive",
                "root_folder_id": "folder-secret-123", "total_gb": 100.0,
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        CLP.save_drive_summary("colab:alice", {"shared": 4096, "by_user": {"bob": 1024}, "trash": 0, "at": T0}, who=self.alice, t=T0)
        p_mem_on = next(p for p in CLP.overview_pools_for_user(bob) if p["pool_id"] == "colab:alice")
        self.assertTrue(p_mem_on["effective_require_drive_sync"])
        self.assertNotIn("drive", p_mem_on)
        self.assertNotIn("secret-owner-drive", json.dumps(p_mem_on, ensure_ascii=False))
        self.assertNotIn("folder-secret-123", json.dumps(p_mem_on, ensure_ascii=False))
        # 池主显式关闭同步但保留历史 drive_summary.at：成员视图 effective_require_drive_sync 必须为 False 且不泄池主 drive
        CLP.update_pool_config("colab:alice", {"require_drive_sync": False}, who=self.alice, t=T0 + 5)
        p_mem_off = next(p for p in CLP.overview_pools_for_user(bob) if p["pool_id"] == "colab:alice")
        self.assertFalse(p_mem_off["effective_require_drive_sync"])
        self.assertIs(p_mem_off["require_drive_sync"], False)
        self.assertIsNotNone(p_mem_off["drive_summary"]["at"])
        self.assertNotIn("drive", p_mem_off)
        self.assertNotIn("secret-owner-drive", json.dumps(p_mem_off, ensure_ascii=False))

    def test_1184_r2_drive_summary_alone_does_not_enable_require_drive_sync(self) -> None:
        """#1184 R2 P2：仅上报 Drive 空间摘要不自动开启收尾同步保护，须显式配 require_drive_sync=True；且 skill/文档一致。"""
        p0 = CLP.get_pool("colab:alice", default_if_missing=True, for_viewer=self.alice)
        assert p0 is not None
        self.assertIsNone(p0["require_drive_sync"])
        self.assertFalse(p0["effective_require_drive_sync"])
        # 模拟供给端仅采集并上报池空间摘要：收尾保护仍为 False
        CLP.save_drive_summary("colab:alice", {"shared": 2048, "by_user": {"alice": 1024}, "trash": 0, "at": T0}, who=self.alice, t=T0)
        p1 = CLP.get_pool("colab:alice", for_viewer=self.alice)
        assert p1 is not None
        self.assertIsNone(p1["require_drive_sync"])
        self.assertFalse(p1["effective_require_drive_sync"])
        # 显式开启池收尾保护后才生效
        p2 = CLP.update_pool_config("colab:alice", {"require_drive_sync": True}, who=self.alice, t=T0 + 5)
        self.assertIs(p2["require_drive_sync"], True)
        self.assertTrue(p2["effective_require_drive_sync"])
        # 同步校验 skill、deploy 与 workbench 文档明确说明 drive-login / --pool-root / require_drive_sync + colab drive，
        # 且统一池 push-out 示例显式传 --out-dir 与 --log（对齐 labmon/colab_drive.py 与租约 out/ 目录布局）
        repo = Path(__file__).resolve().parents[1]
        colab_md = (repo / "skills/lab-experiments/colab.md").read_text(encoding="utf-8")
        deploy_md = (repo / "docs/deploy.md").read_text(encoding="utf-8")
        workbench_md = (repo / "docs/workbench.md").read_text(encoding="utf-8")
        for kw in ("drive-login", "--pool-root", "labmon colab drive"):
            self.assertIn(kw, colab_md)
            self.assertIn(kw, deploy_md)
        self.assertIn("require_drive_sync", deploy_md)
        self.assertIn("切单/释卡前要求确认 Google Drive 同步完成", deploy_md)
        for doc in (colab_md, deploy_md, workbench_md):
            paths = ("--out-dir <lease-out-dir>", "--log <log-path>") if doc == colab_md else ("--out-dir <租约out目录>", "--log <日志路径>")
            for kw in (*paths, "LABMON_OUT_DIR", "<base-dir>/output", "--attempt-id"):
                self.assertIn(kw, doc)
        self.assertIn("labmon colab drive push-out", colab_md)
        self.assertNotIn("[--out-dir", colab_md)
        self.assertIn("effective_require_drive_sync", colab_md)

    def test_1190_grab_try_now_and_progress_view(self) -> None:
        """#1190：池主立即试抢 try_now（离线/冻结/限流防连刷拦截）、进度投影脱敏对成员只读可见与热卡保护余量。"""
        bob = _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=self.alice, t=T0)
        EP.save_colab("alice", {"balance": 100.0, "rate": 2.0, "active": 0}, t=T0)
        CLP.update_pool_config("colab:alice", {"default_timeout_min": 180, "default_max_cu": 25.0}, who=self.alice, t=T0)
        CLP.queue_new(self.alice, "proj-a", "colab:alice", "q.txt", root="/tmp/proj-a", t=T0)
        CLP.queue_add(self.alice, "proj-a", "colab:alice", "q.txt", ["job1 | python train.py"], t=T0)
        fixtures.issue_test_provider("colab:alice", "alice", t=T0)
        # 1) 供给端未连入时 try_now 报 409
        with self.assertRaises(CLP.ColabPoolError) as cm_off:
            CLP.control_colab_grab_task("colab:alice", "try_now", "", who=self.alice, t=T0 + 1)
        self.assertEqual(cm_off.exception.code, 409)
        # 2) 供给端上线后建出 waiting 抢卡任务；写入冷却后池主 try_now 立即触发派发并递增 try_count
        CLP.handle_provider_heartbeat("colab:alice", {"sample_id": "已上线", "observed_at": T0 + 2, "reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 2)
        with DB.colab_write_tx("预置冷却中的 waiting 抢卡任务与热卡") as conn:
            jrow = conn.execute("SELECT job_id FROM colab_jobs WHERE pool_id = 'colab:alice' LIMIT 1").fetchone()
            jid = int(jrow[0]) if jrow else None
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            ps["grab"] = {
                "next_check_at": T0 + 300,
                "tier_cool": {"A100:hm": T0 + 200},
                "tasks": [{
                    "id": "cg-w1", "rev": 1, "status": "waiting", "priority": 50, "job_id": jid, "job_name": "job1", "project": "proj-a",
                    "targets": [{"accel": "A100", "high_mem": True}], "try_count": 1, "err_count": 0, "created_at": int(T0),
                    "updated_at": int(T0), "last_note": "满卡冷却",
                }],
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        p_mem = next(p for p in CLP.overview_pools_for_user(bob) if p["pool_id"] == "colab:alice")
        self.assertTrue(p_mem["grab_progress"]["active"])
        self.assertEqual(p_mem["grab_progress"]["tasks"][0]["try_count"], 1)
        with self.assertRaises(CLP.ColabPoolError) as cm_mem:
            CLP.control_colab_grab_task("colab:alice", "try_now", "cg-w1", who=bob, t=T0 + 5)
        self.assertEqual(cm_mem.exception.code, 403)
        res = CLP.control_colab_grab_task("colab:alice", "try_now", "cg-w1", who=self.alice, t=T0 + 5)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["task"]["try_count"], 2)

    def test_1190_release_warm_card_and_provider_sync(self) -> None:
        """#1190：池主一键释放 warm_idle 热卡（非空闲 409/非池主 403）与一键同步余额/会话（防连刷节流 + usage 回执落库）。"""
        bob = _ident("bob")
        CLP.ensure_pool("alice", t=T0)
        join_colab_pool("colab:alice", "bob", who=self.alice, t=T0)
        fixtures.issue_test_provider("colab:alice", "alice", t=T0)
        with self.assertRaises(CLP.ColabPoolError) as cm_sync_off:
            CLP.request_provider_sync("colab:alice", who=self.alice, t=T0 + 1)
        self.assertEqual(cm_sync_off.exception.code, 409)
        CLP.handle_provider_heartbeat("colab:alice", {"sample_id": "已上线", "observed_at": T0 + 2, "reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 2)
        with DB.colab_write_tx("写入 warm_idle 与 busy 热卡") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            ps.setdefault("grab", {})["warm_cards"] = {
                "labmon-pool-alice-01": {"origin_op_id": "new-test", "host_id": "h-idle", "session_name": "labmon-pool-alice-01", "accel": "L4", "state": "warm_idle", "idle_since": T0},
                "labmon-pool-alice-02": {"origin_op_id": "new-test", "host_id": "h-busy", "session_name": "labmon-pool-alice-02", "accel": "A100", "state": "busy", "started_at": T0 - 600},
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        with self.assertRaises(CLP.ColabPoolError) as cm_403:
            CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-01", who=bob, t=T0 + 5)
        self.assertEqual(cm_403.exception.code, 403)
        with self.assertRaises(CLP.ColabPoolError) as cm_busy:
            CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-02", who=self.alice, t=T0 + 5)
        self.assertEqual(cm_busy.exception.code, 409)
        rel = CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-01", who=self.alice, t=T0 + 5)
        self.assertTrue(rel["ok"] and not rel["already_releasing"] and rel["stop_op_id"])
        rel2 = CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-01", who=self.alice, t=T0 + 6)
        self.assertTrue(rel2["already_releasing"])
        s1 = CLP.request_provider_sync("colab:alice", who=self.alice, t=T0 + 10)
        self.assertTrue(s1["ok"] and not s1["throttled"] and len(s1["ops"]) == 2)
        s2 = CLP.request_provider_sync("colab:alice", who=self.alice, t=T0 + 15)
        self.assertTrue(s2["ok"] and s2["throttled"])
        ack = CLP.handle_provider_ack(
            "colab:alice", {"op_id": s1["ops"][1], "op": "usage", "ok": True, "usage": {"balance": 88.5, "rate": 2.1, "active": 1}},
            provider_id="p1", t=T0 + 16,
        )
        self.assertTrue(ack["detail"]["usage_saved"])
        p_after = next(p for p in CLP.overview_pools_for_user(self.alice) if p["pool_id"] == "colab:alice")
        self.assertEqual(p_after["balance"], 88.5)

    def test_1190_r1_usage_ack_dedup_and_monotonic_watermark(self) -> None:
        """#1190 R1 P1：usage 回执跨重启按 op_id 持久化去重，且无时间戳未匹配重放不污染余额/高水位/CU 账本。"""
        CLP.ensure_pool("alice", t=T0)
        fixtures.issue_test_provider("colab:alice", "alice", t=T0)
        CLP.handle_provider_heartbeat("colab:alice", {"sample_id": "已上线", "observed_at": T0 + 2, "reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 2)
        CLP.acquire_lease("colab:alice", "proj-a", "vm-u1", holder="alice", t=T0 + 5)

        s1 = CLP.request_provider_sync("colab:alice", who=self.alice, t=T0 + 10)
        op1 = s1["ops"][1]
        ack1 = CLP.handle_provider_ack(
            "colab:alice",
            {"op_id": op1, "op": "usage", "ok": True, "sampled_at": T0 + 10, "usage": {"balance": 100.0, "rate": 2.0, "active": 1}},
            provider_id="p1", t=T0 + 11,
        )
        self.assertTrue(ack1["matched"] and ack1["detail"]["usage_saved"])

        # 新样本更新余额为 90 并结算 10 CU 拆账
        EP.save_colab("alice", {"balance": 90.0, "rate": 2.0, "active": 1, "updated": T0 + 3610}, t=T0 + 3610)
        led_before = CLP.cu_ledger("colab:alice", who=self.alice)
        self.assertAlmostEqual(led_before["total_cu"], 10.0, places=3)

        # 模拟服务端重启清空内存 outbox（matched=False），重发首次 usage 回执（原余额 100）
        AG._PROV_HUBS.clear()
        replay = CLP.handle_provider_ack(
            "colab:alice",
            {"op_id": op1, "op": "usage", "ok": True, "sampled_at": T0 + 10, "usage": {"balance": 100.0, "rate": 2.0, "active": 1}},
            provider_id="p1", t=T0 + 3620,
        )
        self.assertFalse(replay["matched"])
        self.assertTrue(replay["detail"].get("idempotent_replay"))

        # 未匹配且缺少原始采样时间的未知 op_id 回执也绝不覆写余额
        unm = CLP.handle_provider_ack(
            "colab:alice",
            {"op_id": "sync-u-legacy-unmatched", "op": "usage", "ok": True, "usage": {"balance": 100.0, "rate": 2.0, "active": 1}},
            provider_id="p1", t=T0 + 3625,
        )
        self.assertTrue(unm["detail"].get("ignored_unmatched"))
        self.assertFalse(unm["detail"].get("usage_saved"))

        ps = CLP.get_provider_state("alice")
        self.assertEqual(ps["balance"], 90.0)
        self.assertEqual(ps["balance_hwm"], 90.0)
        self.assertEqual(ps["balance_updated"], T0 + 3610)
        led_after = CLP.cu_ledger("colab:alice", who=self.alice)
        self.assertEqual(len(led_after["rows"]), len(led_before["rows"]))
        self.assertAlmostEqual(led_after["total_cu"], 10.0, places=3)

    def test_1190_r1_usage_ack_out_of_order_old_sampled_at_ignored(self) -> None:
        """#1190 R1 P1：不同 op_id 乱序迟到的旧采样时间 usage 回执绝不覆盖新样本或污染 CU 拆账，新采样正常推进。"""
        CLP.ensure_pool("alice", t=T0)
        fixtures.issue_test_provider("colab:alice", "alice", t=T0)
        CLP.acquire_lease("colab:alice", "proj-a", "vm-u2", holder="alice", t=T0 + 5)
        EP.save_colab("alice", {"balance": 100.0, "rate": 2.0, "active": 1, "updated": T0 + 10}, t=T0 + 10)
        EP.save_colab("alice", {"balance": 90.0, "rate": 2.0, "active": 1, "updated": T0 + 3610}, t=T0 + 3610)
        led_before = CLP.cu_ledger("colab:alice", who=self.alice)

        # 乱序迟到的更早 sampled_at（新 op_id）在更晚服务端时间到达：必须判 stale_sample 跳过
        late = CLP.handle_provider_ack(
            "colab:alice",
            {"op_id": "sync-u-late-old", "op": "usage", "ok": True, "sampled_at": T0 + 100, "usage": {"balance": 98.0, "rate": 9.9, "active": 2}},
            provider_id="p1", t=T0 + 3650,
        )
        self.assertTrue(late["detail"].get("stale_sample"))
        self.assertFalse(late["detail"].get("usage_saved"))
        ps1 = CLP.get_provider_state("alice")
        self.assertEqual((ps1["balance"], ps1["balance_hwm"], ps1["balance_updated"], ps1["rate"]), (90.0, 90.0, T0 + 3610, 2.0))
        self.assertEqual(len(CLP.cu_ledger("colab:alice", who=self.alice)["rows"]), len(led_before["rows"]))

        # 更新的 sampled_at 正常推进余额与高水位并准确追加 5 CU 拆账
        fresh = CLP.handle_provider_ack(
            "colab:alice",
            {"op_id": "sync-u-fresh", "op": "usage", "ok": True, "sampled_at": T0 + 5410, "usage": {"balance": 85.0, "rate": 2.5, "active": 1}},
            provider_id="p1", t=T0 + 5412,
        )
        self.assertTrue(fresh["detail"].get("usage_saved"))
        ps2 = CLP.get_provider_state("alice")
        self.assertEqual((ps2["balance"], ps2["balance_hwm"], ps2["balance_updated"]), (85.0, 85.0, T0 + 5410))
        self.assertAlmostEqual(CLP.cu_ledger("colab:alice", who=self.alice)["total_cu"], 15.0, places=3)

    def test_1190_r2_overview_effective_targets_matches_scheduler(self) -> None:
        """#1190 R2 P1：总览 grab_progress.targets 与调度器 _pool_effective_targets 严格同源（含空顺位默认 T4 + high_mem 回退）。"""
        CLP.ensure_pool("alice", t=T0)
        cases = [
            ("empty_std", [], False, None, [{"accel": "T4", "high_mem": False}]),
            ("empty_hm", [], True, None, [{"accel": "T4", "high_mem": True}]),
            ("gpu_order_hm", ["L4", "T4"], True, None, [{"accel": "L4", "high_mem": False}, {"accel": "T4", "high_mem": True}]),
            ("explicit_grab_targets", [], False, [{"accel": "A100", "high_mem": True}], [{"accel": "A100", "high_mem": True}]),
        ]
        for name, gpu_order, high_mem, grab_targets, expected in cases:
            with self.subTest(case=name):
                CLP.update_pool_config(
                    "colab:alice",
                    {"gpu_order": gpu_order, "high_mem": high_mem, "targets": grab_targets},
                    who=self.alice, t=T0 + 1,
                )
                with DB.colab_read_conn() as conn:
                    assert conn is not None
                    row = conn.execute(f"{CLP._POOL_SELECT} WHERE pool_id = 'colab:alice'").fetchone()
                assert row is not None
                _pstate, grab = CLP.pools._pool_grab(row)
                sched_targets = CLP._pool_effective_targets(row, grab)
                ov_pool = next(p for p in CLP.overview_pools_for_user(self.alice) if p["pool_id"] == "colab:alice")
                host_view = CLP.get_pool_host_view("colab:alice", who=self.alice, t=T0 + 2)
                self.assertEqual(sched_targets, expected)
                self.assertEqual(ov_pool["grab_progress"]["targets"], sched_targets)
                self.assertEqual(host_view["targets"], sched_targets)
        # row=None 兜底同样复用唯一回退口径
        self.assertEqual(CLP._pool_effective_targets(None, {}), [{"accel": "T4", "high_mem": False}])

    def test_1190_r2b_grab_progress_view_block_ineligible_and_targets(self) -> None:
        """#1190 R2b P1-1：_grab_progress_view 基于完整 active_raw 输出 has_reconcile_block/ineligible_tiers/expires_at 并规范化 t_targets。"""
        from labmon.colab_pool.views import _grab_progress_view
        eff_targets = [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}]
        tasks: list[dict[str, Any]] = [
            {
                "id": f"cg-w-{i}", "status": "waiting", "priority": 10, "created_at": int(T0) + i,
                "targets": [{"accel": "a100", "high_mem": True}] if i == 0 else ([{"accel": "BADGPU"}] if i == 1 else None),
                "expires_at": T0 + 600 if i == 0 else None,
            }
            for i in range(11)
        ]
        # 第 12 条（在 [:10] 截断之外）放 needs_reconcile，验证池级阻断仍为 True
        tasks.append({
            "id": "cg-rec-12", "status": "needs_reconcile", "priority": 90, "created_at": int(T0) + 99,
            "expires_at": T0 + 3600,
        })
        grab = {
            "tasks": tasks,
            "ineligible_tiers": {"L4:std": {"at": int(T0), "reason": "400"}},
            "tier_cool": {"A100:hm": T0 + 240},
            "next_check_at": T0 + 120,
        }
        view = _grab_progress_view(grab, eff_targets, T0)
        self.assertTrue(view["has_reconcile_block"])
        self.assertTrue(view["has_reconcile_attention"])
        self.assertEqual(view["ineligible_tiers"], {"L4:std": True})
        self.assertEqual(len(view["tasks"]), 10)
        self.assertEqual(view["tasks"][0]["targets"], [{"accel": "A100", "high_mem": True}])
        self.assertEqual(view["tasks"][0]["expires_at"], float(T0 + 600))
        self.assertEqual(view["tasks"][1]["targets"], eff_targets)
        self.assertIsNone(view["tasks"][1]["expires_at"])

    def test_1190_r2b_release_warm_card_strict_session_and_host_match(self) -> None:
        """#1190 R2b P2-1：release_warm_card 传 session_name 时绝不回退按 host_id 误杀他卡，且 host_id 冲突报 409。"""
        CLP.ensure_pool("alice", t=T0)
        fixtures.issue_test_provider("colab:alice", "alice", t=T0)
        CLP.handle_provider_heartbeat("colab:alice", {"sample_id": "已上线", "observed_at": T0 + 2, "reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 2)
        with DB.colab_write_tx("预置同 host_id 的第二张热卡") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()
            ps = json.loads(row[0] or "{}")
            ps.setdefault("grab", {})["warm_cards"] = {
                "labmon-pool-alice-02": {
                    "origin_op_id": "new-test", "host_id": "h-reused", "session_name": "labmon-pool-alice-02",
                    "accel": "L4", "state": "warm_idle", "idle_since": T0,
                },
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        # 1. session_name 已消失，即使传入另一张卡同名 host_id 也必须报 404，绝不误杀 -02
        with self.assertRaises(CLP.ColabPoolError) as cm_404:
            CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-01", host_id="h-reused", who=self.alice, t=T0 + 5)
        self.assertEqual(cm_404.exception.code, 404)
        # 2. session_name 存在但 host_id 与实际不一致，必须报 409
        with self.assertRaises(CLP.ColabPoolError) as cm_409:
            CLP.release_warm_card("colab:alice", session_name="labmon-pool-alice-02", host_id="h-other", who=self.alice, t=T0 + 6)
        self.assertEqual(cm_409.exception.code, 409)
        # 确认 -02 仍为 warm_idle 未被误杀
        hv = CLP.get_pool_host_view("colab:alice", who=self.alice, t=T0 + 7)
        self.assertEqual(hv["warm_cards"][0]["state"], "warm_idle")
        # 3. 仅传 host_id（未传 session_name）仍可按 host_id 释放
        rel = CLP.release_warm_card("colab:alice", host_id="h-reused", who=self.alice, t=T0 + 8)
        self.assertTrue(rel["ok"] and rel["session_name"] == "labmon-pool-alice-02")

    def test_1190_r3_warm_card_budget_matches_watchdog_with_pool_obs_rate(self) -> None:
        """#1190 R3 P1：当前实例无实时单价时，主卡保护余量与 budgets._collect_budget_candidates 100% 共用同规格实测价与用量口径。"""
        from labmon.colab_pool.budgets import _collect_budget_candidates
        CLP.ensure_pool("alice", t=T0)
        CLP.queue_new(self.alice, "proj-a", "colab:alice", "jobs.txt", t=T0)
        CLP.queue_add(self.alice, "proj-a", "colab:alice", "jobs.txt", ["j_a100 | echo 1 # max_cu=10"], t=T0)
        att = CLP.record_attempt_start(
            "colab:alice", "proj-a", "jobs.txt", "j_a100",
            host_id="vm-a100-1", instance_id="inst-1", cu_rate=1.0, t=T0,
        )
        aid = att["attempt_id"]
        with DB.colab_write_tx("写入 A100 初始估价与热卡快照") as conn:
            am = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (aid,)).fetchone()[0])
            am.update({"accel": "A100", "cu_rate": 1.0, "cu_rate_source": "reported", "max_cu": 10.0})
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (json.dumps(am), aid))
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0] or "{}")
            ps.setdefault("grab", {})["warm_cards"] = {
                "labmon-pool-alice-1": {
                    "host_id": "vm-a100-1", "instance_id": "inst-1", "session_name": "labmon-pool-alice-1",
                    "accel": "A100", "state": "busy", "attempt_id": aid, "started_at": T0,
                },
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
            grab = ps["grab"]
        now = T0 + 3600.0
        # 1) 池内另一在线同规格实例实测 10 CU/h，当前实例尚无实时单价
        ep_map = {
            "vm-a100-1": {"host_id": "vm-a100-1", "instance_id": "inst-1", "accel": "A100", "state": "online"},
            "vm-a100-2": {"host_id": "vm-a100-2", "instance_id": "inst-2", "accel": "A100", "cu_rate": 10.0, "state": "online"},
        }
        with DB.colab_read_conn() as conn:
            assert conn is not None
            cands: list[dict[str, Any]] = []
            _collect_budget_candidates(conn, "colab:alice", now, {"A100": 10.0}, cands, ep_map)
            wcs = CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid=ep_map)
        self.assertEqual(len(cands), 1)
        self.assertEqual((cands[0]["cu_rate"], cands[0]["est_cu"], cands[0]["max_cu"]), (10.0, 10.0, 10.0))
        self.assertEqual((wcs[0]["cu_rate"], wcs[0]["est_cu"], wcs[0]["max_cu"]), (10.0, 10.0, 10.0))
        # 2) 无其他在线实例，仅池账本最近同规格实测 rate_est=10 CU/h（同步验证 overview_pools_for_user 端到端链路）
        with DB.colab_write_tx("写入池账本同规格实测速率") as conn:
            conn.execute(
                "INSERT INTO colab_attempts(attempt_id, pool_id, project, jobs_name, job_name, host_id, submitted_by, status, start_ts, end_ts, meta_json) "
                "VALUES ('att-hist', 'colab:alice', 'proj-a', 'jobs.txt', 'j_old', 'vm-old', 'alice', 'done', ?, ?, ?)",
                (T0 - 7200, T0 - 3600, json.dumps({"accel": "NVIDIA A100-SXM4-40GB"})),
            )
            conn.execute(
                "INSERT INTO colab_cu_ledger(pool_id, t0, t1, kind, user, project, job_name, attempt_id, host_id, cu, weight, rate_est, estimated, meta_json) "
                "VALUES ('colab:alice', ?, ?, 'pool_job', 'alice', 'proj-a', 'j_old', 'att-hist', 'vm-old', 10.0, 10.0, 10.0, 0, '{}')",
                (T0 - 7200, T0 - 3600),
            )
        with DB.colab_read_conn() as conn:
            assert conn is not None
            cands2: list[dict[str, Any]] = []
            _collect_budget_candidates(conn, "colab:alice", now, {}, cands2, {})
            wcs2 = CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid={}, obs_rates_by_accel={})
        self.assertEqual((cands2[0]["cu_rate"], cands2[0]["est_cu"]), (10.0, 10.0))
        self.assertEqual((wcs2[0]["cu_rate"], wcs2[0]["est_cu"], wcs2[0]["max_cu"]), (10.0, 10.0, 10.0))
        with mock.patch("labmon.util.now", return_value=now):
            ov_wc = next(p for p in CLP.overview_pools_for_user(self.alice) if p["pool_id"] == "colab:alice")["warm_cards"][0]
        self.assertEqual((ov_wc["cu_rate"], ov_wc["est_cu"], ov_wc["max_cu"]), (10.0, 10.0, 10.0))

    def test_1190_r3_warm_card_budget_rate_priority_and_boundaries(self) -> None:
        """#1190 R3 P1：核验运行期单价优先级（实时>live>同规格实测>初始估价）、instance_id 错配隔离、零/缺省预算与账本下界。"""
        from labmon.colab_pool.budgets import _collect_budget_candidates
        CLP.ensure_pool("alice", t=T0)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=self.alice, t=T0)
        CLP.queue_new(self.alice, "proj-a", "colab:alice", "jobs.txt", t=T0)
        CLP.queue_add(self.alice, "proj-a", "colab:alice", "jobs.txt", ["j_live | echo 1 # max_cu=20", "j_nobud | echo 2"], t=T0)
        a_live = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "j_live", host_id="vm-live", instance_id="inst-new", cu_rate=1.0, t=T0)["attempt_id"]
        a_nb = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "j_nobud", host_id="vm-nb", instance_id="inst-nb", cu_rate=2.0, t=T0)["attempt_id"]
        grab = {"warm_cards": {
            "s-live": {"host_id": "vm-live", "instance_id": "inst-new", "accel": "A100", "state": "busy", "attempt_id": a_live, "started_at": T0},
            "s-nb": {"host_id": "vm-nb", "instance_id": "inst-nb", "accel": "T4", "state": "busy", "attempt_id": a_nb, "started_at": T0},
        }}
        now = T0 + 3600.0
        with DB.colab_read_conn() as conn:
            assert conn is not None
            # 1) 实例实时单价 12.5 优先于同规格实测 10.0 与初始估价 1.0；无预算任务 max_cu 为 None 且不入止损候选
            ep_live = {"vm-live": {"host_id": "vm-live", "instance_id": "inst-new", "accel": "A100", "cu_rate": 12.5, "state": "online"}}
            wcs_live = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid=ep_live, obs_rates_by_accel={"A100": 10.0})}
            self.assertEqual((wcs_live["vm-live"]["cu_rate"], wcs_live["vm-live"]["est_cu"], wcs_live["vm-live"]["max_cu"]), (12.5, 12.5, 20.0))
            self.assertIsNone(wcs_live["vm-nb"]["max_cu"])
            self.assertEqual((wcs_live["vm-nb"]["cu_rate"], wcs_live["vm-nb"]["est_cu"]), (2.0, 2.0))
            # 2) instance_id 错配或非 online 旧实例绝不覆写 card_accel/cu_rate，回退至同规格实测 10.0；仅初始估价按 1.0 计算且未达上限不触发止损
            obs_two = {"A100": 10.0, "T4": 2.0}
            ep_stale = {"vm-live": {"host_id": "vm-live", "instance_id": "inst-old", "accel": "T4", "cu_rate": 99.0, "state": "online"}}
            wcs_stale = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid=ep_stale, obs_rates_by_accel=obs_two)}
            self.assertEqual((wcs_stale["vm-live"]["cu_rate"], wcs_stale["vm-live"]["est_cu"]), (10.0, 10.0))
            ep_offline = {"vm-live": {"host_id": "vm-live", "instance_id": "inst-new", "accel": "T4", "cu_rate": 88.0, "state": "offline"}}
            wcs_off = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid=ep_offline, obs_rates_by_accel=obs_two)}
            self.assertEqual((wcs_off["vm-live"]["cu_rate"], wcs_off["vm-live"]["est_cu"]), (10.0, 10.0))
            wcs_init = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid={}, obs_rates_by_accel={})}
            self.assertEqual((wcs_init["vm-live"]["cu_rate"], wcs_init["vm-live"]["est_cu"]), (1.0, 1.0))
            cands: list[dict[str, Any]] = []
            _collect_budget_candidates(conn, "colab:alice", now, {}, cands, {})
            self.assertEqual(cands, [])
        # 3) 已确认 live 单价（11.5）优先于同规格实测（10.0）；账本 19.9 CU 仅预警不早停，满 20.0 CU 才止损
        with DB.colab_write_tx("写入 stored_live") as conn:
            am = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a_live,)).fetchone()[0])
            am.update({"cu_rate": 11.5, "cu_rate_source": "live"})
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (json.dumps(am), a_live))
        with DB.colab_read_conn() as conn:
            assert conn is not None
            wcs_sl = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid={}, obs_rates_by_accel={"A100": 10.0})}
        self.assertEqual((wcs_sl["vm-live"]["cu_rate"], wcs_sl["vm-live"]["est_cu"]), (11.5, 11.5))
        sql_led = "INSERT INTO colab_cu_ledger(pool_id, t0, t1, kind, user, project, job_name, attempt_id, host_id, cu, weight, rate_est, estimated, meta_json) VALUES ('colab:alice', ?, ?, 'pool_job', 'alice', 'proj-a', 'j_live', ?, 'vm-live', ?, 1.0, NULL, 0, '{}')"
        for add_cu, exp_est, hit_stop in ((19.9, 19.9, False), (0.1, 20.0, True)):
            with DB.colab_write_tx("写入账本 CU") as conn:
                conn.execute(sql_led, (T0, now, a_live, add_cu))
            with DB.colab_read_conn() as conn:
                assert conn is not None
                cands_i, warns_i = [], []
                _collect_budget_candidates(conn, "colab:alice", now, {}, cands_i, {}, warns_i)
                wcs_i = {w["host_id"]: w for w in CLP._pool_warm_cards_preview(conn, "colab:alice", grab, now=now, ep_by_hid={}, obs_rates_by_accel={})}
            self.assertEqual((len(cands_i), len(warns_i), wcs_i["vm-live"]["est_cu"]), (int(hit_stop), int(not hit_stop), exp_est))
            self.assertEqual((cands_i or warns_i)[0]["attempt_id"], a_live)
