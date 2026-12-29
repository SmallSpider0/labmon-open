"""Colab 池 CU 按人拆账归属与小额守恒单测（Issue #1516）。"""
from __future__ import annotations

import json
from unittest import mock

from labmon import colabpool as CLP
from labmon import store as DB
from labmon.colab_pool import attempts, billing
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

T0 = 1_796_000_000.0


class ColabPoolBillingAttributionTest(SmallTest):
    def setUp(self) -> None:
        fixtures.isolated(self, reset_overview=True)
        self.pid = "colab:owner"
        CLP.ensure_pool("owner", t=T0)
        self.db = self.enterContext(store_tx := DB.colab_write_tx("billing-test"))
        _ = store_tx

    def _add_att(
        self,
        aid: str,
        user: str,
        start: float,
        end: float | None,
        *,
        hid: str = "vm-1",
        iid: str = "inst-1",
        rate: float = 4.0,
    ) -> None:
        self.db.execute(
            "INSERT INTO colab_attempts(attempt_id, pool_id, project, job_name, host_id, instance_id, "
            "submitted_by, status, start_ts, end_ts, meta_json) VALUES (?, ?, 'p1', ?, ?, ?, ?, ?, ?, ?, ?)",
            (aid, self.pid, aid, hid, iid, user, "done" if end is not None else "running", start, end, json.dumps({"cu_rate": rate})),
        )

    def _add_lease(
        self,
        lid: str,
        holder: str,
        acq: float,
        rel: float | None,
        *,
        hid: str = "vm-1",
        iid: str = "inst-1",
        aid: str | None = None,
        rate: float = 4.0,
        state: str = "released",
    ) -> None:
        self.db.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, attempt_id, host_id, instance_id, "
            "holder, state, acquired_at, released_at, meta_json) VALUES (?, ?, 'p1', ?, ?, ?, ?, ?, ?, ?, ?)",
            (lid, self.pid, aid, hid, iid, holder, state, acq, rel, json.dumps({"cu_rate": rate})),
        )

    def _settle(self, t0: float, t1: float, delta: float, active_recs: list[dict]) -> list[dict]:
        rows = billing._settle_cu_delta_in_tx(
            self.db, self.pid, "owner", t0=t0, t1=t1, delta_cu=delta, active_count=None, active_recs=active_recs,
        )
        self.assertEqual(sum(int(round(r["cu"] * 10000)) for r in rows), int(round(delta * 10000)))
        return rows

    def test_member_short_job_prep_idle_and_warm_tail_belong_to_member(self) -> None:
        self._add_lease("l-a", "mem-a", T0, T0 + 1800, aid="att-a")
        self._add_att("att-a", "mem-a", T0 + 300, T0 + 900)
        rec = {"host_id": "vm-1", "instance_id": "inst-1", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0, "state": "online", "cu_rate": 4.0}
        rows = self._settle(T0, T0 + 3600, 4.0, [rec])
        by_ku = {}
        for r in rows:
            by_ku[(r["kind"], r["user"])] = by_ku.get((r["kind"], r["user"]), 0.0) + r["cu"]
        self.assertAlmostEqual(by_ku[("pool_job", "mem-a")], 600 / 3600 * 4.0, places=4)
        self.assertAlmostEqual(by_ku[("pool_idle", "mem-a")], 3000 / 3600 * 4.0, places=4)
        self.assertFalse(any(u == "owner" for _, u in by_ku))

    def test_warm_card_reused_by_two_members_splits_idle_and_tail(self) -> None:
        # 成员 A：租约 [0, 900]，任务 [300, 600] -> A 空转 600s
        # 成员 B：租约 [900, 2100]，任务 [1200, 1800] -> B 空转 600s
        # 冷却尾段 [2100, 3600] -> 1500s 归最后占用者 B
        self._add_lease("l-a", "mem-a", T0, T0 + 900, aid="att-a")
        self._add_att("att-a", "mem-a", T0 + 300, T0 + 600)
        self._add_lease("l-b", "mem-b", T0 + 900, T0 + 2100, aid="att-b")
        self._add_att("att-b", "mem-b", T0 + 1200, T0 + 1800)
        rec = {"host_id": "vm-1", "instance_id": "inst-1", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0, "state": "online", "cu_rate": 4.0}
        rows = self._settle(T0, T0 + 3600, 3.6, [rec])
        by_ku = {}
        for r in rows:
            by_ku[(r["kind"], r["user"])] = round(by_ku.get((r["kind"], r["user"]), 0.0) + r["cu"], 4)
        self.assertAlmostEqual(by_ku[("pool_job", "mem-a")], 0.3, places=4)
        self.assertAlmostEqual(by_ku[("pool_idle", "mem-a")], 0.6, places=4)
        self.assertAlmostEqual(by_ku[("pool_job", "mem-b")], 0.6, places=4)
        self.assertAlmostEqual(by_ku[("pool_idle", "mem-b")], 2.1, places=4)

    def test_unused_pool_warm_card_and_new_instance_fallback_to_owner(self) -> None:
        # 旧实例 inst-old 由 mem-a 使用过；新实例 inst-new 同 host_id 但从未承接池任务/租约
        self._add_lease("l-old", "mem-a", T0 - 3600, T0 - 1800, iid="inst-old", aid="att-old")
        self._add_att("att-old", "mem-a", T0 - 3500, T0 - 1900, iid="inst-old")
        rec_new = {"host_id": "vm-1", "instance_id": "inst-new", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0, "state": "online", "cu_rate": 4.0}
        rows = self._settle(T0, T0 + 1800, 2.0, [rec_new])
        self.assertEqual([(r["kind"], r["user"], r["cu"]) for r in rows], [("pool_idle", "owner", 2.0)])

    def test_history_warm_tail_and_prep_only_lease_and_personal(self) -> None:
        # 上一计费窗口结束的池实例，本窗口冷却尾段仍归最后占用者（含仅开租约未跑 attempt 的情况）
        self._add_att("att-prev", "mem-a", T0 - 2000, T0 - 1000, iid="inst-h")
        self._add_lease("l-prep", "mem-b", T0 - 900, T0 - 300, iid="inst-h", aid=None)
        # 未来窗口的新尝试不得串入当前 [T0, T0+1800] 结算
        self._add_att("att-future", "mem-c", T0 + 2000, T0 + 2600, iid="inst-h")
        rec_h = {"host_id": "vm-1", "instance_id": "inst-h", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0 - 2000, "state": "online", "cu_rate": 4.0}
        rec_p = {"host_id": "vm-pers", "instance_id": "inst-p", "billing_kind": "personal", "started_at": T0, "state": "online", "cu_rate": 4.0}
        rows = self._settle(T0, T0 + 1800, 4.0, [rec_h, rec_p])
        got = {(r["kind"], r["user"]): r["cu"] for r in rows}
        self.assertEqual(got, {("pool_idle", "mem-b"): 2.0, ("personal", "owner"): 2.0})

    def test_overlapping_and_missing_holder_leases_do_not_double_bill(self) -> None:
        # 重叠租约：mem-a 先占 [0, 1200]，无主租约 [600, 1800] 仅独享 [1200, 1800] 归 owner
        self._add_lease("l-1", "mem-a", T0, T0 + 1200, aid=None)
        self._add_lease("l-2", "", T0 + 600, T0 + 1800, aid=None)
        rows = self._settle(T0, T0 + 1800, 0.0051, [])
        got = {(r["kind"], r["user"]): r["cu"] for r in rows}
        self.assertAlmostEqual(got[("pool_idle", "mem-a")], 0.0034, places=4)
        self.assertAlmostEqual(got[("pool_idle", "owner")], 0.0017, places=4)
        self.assertEqual(sum(int(round(r["cu"] * 10000)) for r in rows), 51)

    def test_cooling_gap_between_members_and_window_split_invariance(self) -> None:
        # A 占 [0, 600]，冷却空档 [600, 1800] 归 A；B 占 [1800, 2400]，冷却尾段 [2400, 3600] 归 B
        self._add_lease("l-a", "mem-a", T0, T0 + 600, aid="att-a", rate=3.6)
        self._add_att("att-a", "mem-a", T0, T0 + 600, rate=3.6)
        self._add_lease("l-b", "mem-b", T0 + 1800, T0 + 2400, aid="att-b", rate=3.6)
        self._add_att("att-b", "mem-b", T0 + 1800, T0 + 2400, rate=3.6)
        rec = {"host_id": "vm-1", "instance_id": "inst-1", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0, "state": "online", "cu_rate": 3.6}
        expected = {
            ("pool_job", "mem-a"): 0.6,
            ("pool_idle", "mem-a"): 1.2,
            ("pool_job", "mem-b"): 0.6,
            ("pool_idle", "mem-b"): 1.2,
        }
        full_rows = self._settle(T0, T0 + 3600, 3.6, [rec])
        full = {(r["kind"], r["user"]): round(r["cu"], 4) for r in full_rows}
        self.assertEqual(full, expected)
        split_rows = self._settle(T0, T0 + 1200, 1.2, [rec]) + self._settle(T0 + 1200, T0 + 3600, 2.4, [rec])
        split: dict[tuple[str, str], float] = {}
        for r in split_rows:
            k = (r["kind"], r["user"])
            split[k] = round(split.get(k, 0.0) + r["cu"], 4)
        self.assertEqual(split, full)

    def test_prewarm_gap_belongs_to_owner_and_aggregates_repeated_user(self) -> None:
        # 预热 [0, 300] 归 owner；A [300, 600]+空档 [600, 1200]；B [1200, 1500]+空档 [1500, 1800]；A [1800, 2100]+尾段 [2100, 3600]
        self._add_att("att-a1", "mem-a", T0 + 300, T0 + 600, rate=3.6)
        self._add_att("att-b1", "mem-b", T0 + 1200, T0 + 1500, rate=3.6)
        self._add_att("att-a2", "mem-a", T0 + 1800, T0 + 2100, rate=3.6)
        rec = {"host_id": "vm-1", "instance_id": "inst-1", "colab_pool": self.pid, "billing_kind": "pool", "started_at": T0, "state": "online", "cu_rate": 3.6}
        rows = self._settle(T0, T0 + 3600, 3.6, [rec])
        got: dict[tuple[str, str], float] = {}
        for r in rows:
            k = (r["kind"], r["user"])
            got[k] = round(got.get(k, 0.0) + r["cu"], 4)
        self.assertEqual(got, {
            ("pool_idle", "owner"): 0.3,
            ("pool_job", "mem-a"): 0.6,
            ("pool_idle", "mem-a"): 2.1,
            ("pool_job", "mem-b"): 0.3,
            ("pool_idle", "mem-b"): 0.3,
        })
        idle_order = [r["user"] for r in rows if r["kind"] == "pool_idle"]
        self.assertEqual(idle_order, ["owner", "mem-a", "mem-b"])


class BalanceRefreshTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.sample(0)

    def sample(self, offset, balance=100):
        billing.save_provider_state("owner", {"balance": balance, "updated": T0 + offset},
                                    explicit_updated=True, t=T0 + offset)

    def insert(self, db, key, start, end, **meta):
        db.execute("INSERT INTO colab_attempts(attempt_id,pool_id,project,job_name,status,start_ts,end_ts,meta_json) "
                   "VALUES (?,'colab:owner','p','job',?,?,?,?)",
                   (key, "running" if end is None else "done", T0 + start, None if end is None else T0 + end,
                    json.dumps(dict(marker=key, cu_rate=3.6, **meta))))

    def meta(self, key):
        with DB.colab_read_conn() as db:
            return json.loads(db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (key,)).fetchone()[0])

    def measured_sample(self, offset, balance, expected):
        decoded = []
        steps = []
        loads = billing._json_loads_dict

        def count(raw):
            meta = loads(raw)
            if "marker" in meta:
                decoded.append(meta["marker"])
            return meta

        # 同一常驻写连接上计 SQLite 指令，防止只把全扫移到 SQL 过滤。
        with DB.colab_write_tx() as writer:
            writer.set_progress_handler(lambda: steps.append(1), 10)
        try:
            with mock.patch.object(billing, "_json_loads_dict", count):
                self.sample(offset, balance)
        finally:
            writer.set_progress_handler(None, 0)
        self.assertCountEqual(decoded, expected)
        self.assertGreater(len(steps), 0)
        self.assertLess(len(steps), 500)

    def test_balance_advances_touch_only_pending_attempts(self):
        with DB.colab_write_tx() as db:
            for i in range(2050):
                self.insert(db, str(i), -200, -100, shared=True, cu_estimated=False, provisional_cu=0)
            for key in ("a", "b"):
                self.insert(db, key, 0, 100, shared=True, cu_estimated=True, provisional_cu=0.1)
        self.measured_sample(0, 100, [])
        self.measured_sample(50, 100, ["a", "b"])
        self.measured_sample(100, 98, ["a", "b"])
        for key in ("a", "b"):
            meta = self.meta(key)
            self.assertEqual((meta["reconciled_cu"], meta["provisional_cu"], meta["cu_estimated"]), (1, 0, False))
        self.measured_sample(110, 98, [])
        self.measured_sample(120, 97, [])

    def test_late_finish_and_cutoff_replay(self):
        with DB.colab_write_tx() as db:
            self.insert(db, "late", -10000, None)
            self.insert(db, "peer", 0, 100)
        self.sample(100, 98)
        with DB.colab_write_tx() as db:
            finish = attempts._record_attempt_finish_in_tx
            finish(db, "late", status="done", now=T0 + 200, end_ts=T0 + 100, worker=True)
            self.assertEqual(db.execute("SELECT SUM(cu) FROM colab_cu_ledger WHERE attempt_id='late'").fetchone()[0], 1)
            finish(db, "late", status="done", now=T0 + 300, end_ts=T0 + 25, worker=True)
        self.assertEqual(self.meta("late")["reconciled_cu"], 0.4)
        self.assertEqual(self.meta("peer")["reconciled_cu"], 1.6)
        self.measured_sample(400, 98, [])

    def test_late_provisional_before_previous_watermark(self):
        self.sample(100)
        with DB.colab_write_tx() as db:
            self.insert(db, "late", -10000, None)
            attempts._record_attempt_finish_in_tx(db, "late", status="done", now=T0 + 200, end_ts=T0 + 10, worker=True)
        self.assertTrue(self.meta("late")["cu_estimated"])
        self.sample(201)
        self.assertEqual(self.meta("late")["provisional_cu"], 0)
        self.assertFalse(self.meta("late")["cu_estimated"])

    def test_existing_database_backfills_pending_and_shared_tail(self):
        with DB.colab_write_tx() as db:
            db.execute("DROP INDEX idx_colab_pending_cu")
            db.execute("DROP INDEX idx_colab_cu_end")
            self.insert(db, "flag", -100, -10, cu_estimated=True)
            self.insert(db, "value", -100, -10, provisional_cu=1.5)
            self.insert(db, "shared", 0, 200, shared=True)
            self.insert(db, "final", -100, -10, reconciled_at=T0 - 1, reconciled_cu=3)
        DB.close_all()
        self.measured_sample(100, 100, ["flag", "value", "shared"])
        for key in ("flag", "value"):
            meta = self.meta(key)
            self.assertEqual((meta["cu_estimated"], meta["provisional_cu"], meta["reconciled_at"]), (False, 0, T0 + 100))
        self.assertEqual(self.meta("final")["reconciled_at"], T0 - 1)
        self.assertEqual(self.meta("shared")["provisional_cu"], 0.1)
        self.measured_sample(200, 100, ["shared"])
        self.assertFalse(self.meta("shared")["cu_estimated"])
        self.measured_sample(300, 100, [])

    def test_pending_index_without_builtin_json(self):
        with DB.colab_write_tx() as db:
            DB._cu_index_json_fallback(db)
            self.insert(db, "flag", -1, 1, cu_estimated=True)
            self.insert(db, "amount", -1, 1, provisional_cu=0.01)
            self.insert(db, "final", -1, 1, cu_estimated=False, provisional_cu=0)
        DB.close_all()
        self.measured_sample(10, 100, ["flag", "amount"])
        self.assertFalse(self.meta("flag")["cu_estimated"])
        self.assertEqual(self.meta("amount")["provisional_cu"], 0)
