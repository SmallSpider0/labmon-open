"""Colab 池 CU 按人拆账归属与小额守恒单测（Issue #1516）。"""
from __future__ import annotations

import json

from labmon import colabpool as CLP
from labmon import store as DB
from labmon.colab_pool import billing
from tests import fixtures
from tests.sizes import SmallTest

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
