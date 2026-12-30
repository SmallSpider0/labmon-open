"""同实例多槽结转、提交后确认和丢包重传。"""
from contextlib import contextmanager
import json
from unittest.mock import patch

from labmon import colabpool as pool, ephemeral, store
from labmon.colab_pool import attempts, leases, model
from tests.sizes import MediumTest
from tests.test_colab_slots import _SlotFixture


class SlotReap(_SlotFixture, MediumTest):
    def batch(self, count=12):
        """保留真实首槽和追加槽，再补同一租约下已结转、等清理的短任务。"""
        second = self.append_slot()
        rec = self.heartbeat(dict(second, warm_state="busy", stage="cleaned", lease_gen=second["gen"]+1))
        reports = rec["pool_lease"]["completed_slots"]
        rec.update(synced_once=True, jobs=[
            dict(id="a", attempt_id=self.aid, status="running", log_text="运行中"),
            dict(id="b", attempt_id="second", status="done", end_ts=self.now+1, rc=0)])

        def add(db, state, vm):
            slot = vm["slot_states"][1]
            self.assertTrue(leases.confirm_running(slot))
            for i in range(1, count):
                aid = f"short-{i}"
                gen = second["gen"] + i
                extra = dict(slot, attempt_id=aid, lease_gen=gen, job_id=None, job_name=aid)
                meta = dict(shared=True, lease_id=self.lid, lease_gen=gen)
                db.execute("""INSERT INTO colab_attempts
                    (pool_id,attempt_id,job_name,project,host_id,instance_id,status,start_ts,end_ts,submitted_by,meta_json)
                    VALUES (?,?,?,'proj-b',?,?,'done',?,?,?,?)""",
                    (self.pid, aid, aid, self.hid, self.iid, self.now, self.now+1, self.member.name, json.dumps(meta)))
                attempts._mark_card_resetting_in_tx(db, extra, hid=self.hid, now=self.now+1)
                vm["slot_states"].append(extra)
                reports.append(dict(reports[0], attempt_id=aid, lease_gen=gen+1))
        self.change_card(add)
        return rec

    def snapshot(self):
        with store.colab_read_conn() as db:
            tables = ("colab_pools", "colab_leases", "colab_jobs", "colab_attempts", "colab_cu_ledger", "store_meta")
            return [db.execute("SELECT * FROM " + t).fetchall() for t in tables]

    def sync_counted(self, rec, dt, writes):
        original = store.colab_write_tx
        changes = []

        @contextmanager
        def counted(action):
            with original(action) as db:
                before = db.total_changes
                yield db
                changes.append(db.total_changes-before)

        with patch.object(store, "colab_write_tx", side_effect=counted) as tx, \
                patch.object(leases, "_pool_grab", wraps=leases._pool_grab) as read, \
                patch.object(model, "_write_provider_state_in_tx", wraps=model._write_provider_state_in_tx) as save:
            result = pool.on_ephemeral_agent_synced(rec, t=self.now+dt)
        self.assertEqual((tx.call_count, read.call_count, save.call_count), (1, 1, writes))
        if not writes:
            self.assertEqual(changes, [0])
        return result["completed_slot_acks"]

    def test_batch_and_replay_after_reopen(self):
        rec = self.batch()
        acks = self.sync_counted(rec, 2, 1)
        self.assertEqual(len(acks), 12)
        self.assertEqual({a["attempt_id"] for a in acks}, {r["attempt_id"] for r in rec["pool_lease"]["completed_slots"]})
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-a"})
        before = self.snapshot()
        store.close_all()
        rec["pool_lease"]["completed_slots"].reverse()
        self.assertCountEqual(self.sync_counted(rec, 3, 0), acks)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_and_retry(self):
        rec = self.batch(3)
        before = self.snapshot()
        original = store.colab_write_tx

        @contextmanager
        def fail_commit(action):
            with original(action) as db:
                yield db
                raise RuntimeError("提交失败")

        with patch.object(store, "colab_write_tx", side_effect=fail_commit), \
                patch.object(leases, "_after_lease_batch") as after:
            with self.assertRaisesRegex(RuntimeError, "提交失败"):
                pool.on_ephemeral_agent_synced(rec, t=self.now+2)
            after.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.sync_counted(rec, 3, 1)), 3)

    def test_last_slot_and_completed_neighbor_replay(self):
        rec = self.batch(1)
        pl = rec["pool_lease"]
        pl.update(active_slots=[], active_attempt_ids=[], warm_state="warm_idle", stage="cleaned",
                  guard_version=1, guard_state="idle", result_state="confirmed", drive_stage="confirmed",
                  lease_gen=pl["lease_gen"]+1)
        rec["jobs"][0].update(status="done", end_ts=self.now+1, rc=0)
        with patch.object(leases, "capture_attempt_tail", return_value=None):
            acks = self.sync_counted(rec, 2, 1)
            self.assertEqual([a["attempt_id"] for a in acks], ["second"])
            card = self.card_from_disk()
            self.assertEqual((card["state"], card["result_state"]), ("warm_idle", "confirmed"))
            self.assertNotIn("compute_state", card)
            self.assertNotIn("drive_stage", card)
            before = self.snapshot()
            self.assertEqual(self.sync_counted(rec, 3, 0), acks)
            self.assertEqual(self.snapshot(), before)
            pl["disk_block"] = "low"
            self.assertEqual(self.sync_counted(rec, 4, 1), acks)
            self.assertEqual(self.card_from_disk()["disk_block"], "low")
            pl["completed_slots"] = []
            self.assertEqual(self.sync_counted(rec, 5, 0), [])

    def test_single_cleanup_after_previous_slot_batch(self):
        # 拼卡标记随实例保留，下一单独占整卡时仍要接受清理后的正常守护回报。
        self.change_card(lambda db, state, vm: vm.update(slot_batch=True))
        rec = self.heartbeat({})
        pl = rec["pool_lease"]
        pl.update(active_slots=[], active_attempt_ids=[], warm_state="warm_idle", stage="cleaned",
                  guard_version=1, guard_state="idle", result_state="confirmed", drive_stage="confirmed",
                  lease_gen=pl["lease_gen"]+1)
        rec["jobs"] = [dict(id="a", attempt_id=self.aid, status="done", end_ts=self.now+1, rc=0)]
        with patch.object(leases, "capture_attempt_tail", return_value=None):
            self.assertEqual(self.sync_counted(rec, 2, 1), [])
            card = self.card_from_disk()
            self.assertEqual((card["cleaned_attempt_id"], card["result_state"]), (self.aid, "confirmed"))
            self.assertNotIn("compute_state", card)
            self.assertNotIn("drive_stage", card)
            self.assertEqual(self.sync_counted(rec, 3, 1), [])
            card = self.card_from_disk()
            self.assertEqual((card["compute_state"], card["result_state"], card["drive_stage"]),
                             ("ended", "confirmed", "confirmed"))
            self.assertEqual(self.sync_counted(rec, 4, 0), [])

    def test_delivery_hold_and_wrong_identity(self):
        rec = self.batch(3)
        held, wrong, good = rec["pool_lease"]["completed_slots"]
        held.update(guard_version=1, result_state="pending")
        wrong["lease_id"] = "other"
        with patch.object(leases, "dispatch_pool_lease_reset"):
            acks = self.sync_counted(rec, 2, 1)
        self.assertEqual([a["attempt_id"] for a in acks], [good["attempt_id"]])
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-a", "proj-b"})
        held["result_state"] = "confirmed"
        wrong["lease_id"] = self.lid
        good["lease_gen"] += 1
        self.assertEqual({a["attempt_id"] for a in self.sync_counted(rec, 3, 1)}, {"second", "short-1"})
        rec["pool_lease"]["completed_slots"] = [dict(held, **bad) for bad in (
            dict(instance_id="other"), dict(project="other"), dict(lease_id="other"),
            dict(lease_gen=True), dict(stage="exited"), dict(pool_id="colab:other"))]
        self.assertEqual(self.sync_counted(rec, 4, 0), [])

    def test_safe_failure_and_legacy_sync(self):
        slot = self.append_slot()
        pl = self.heartbeat(dict(slot, warm_state="start_failed", stage="start_failed", start_safe=True))["pool_lease"]
        pl.pop("slot_protocol")
        for dt in (1, 2):
            with patch.object(ephemeral, "save_json", wraps=ephemeral.save_json) as save:
                out = ephemeral.sync_agent_state(self.hid, meta=dict(pool_lease=pl), instance_id=self.iid, t=self.now+dt)
            self.assertEqual(save.call_count, 1)
            self.assertFalse(save.call_args.args[1]["pool_lease"]["completed_slots"])
            self.assertEqual(out["completed_slot_acks"], [dict(instance_id=self.iid, lease_id=self.lid,
                                                             attempt_id="second", lease_gen=slot["gen"])])
        self.assert_second_closed("queued")
        legacy = pl["active_slots"][0]
        out = ephemeral.sync_agent_state(self.hid, meta=dict(pool_lease=legacy), instance_id=self.iid, t=self.now+3)
        self.assertNotIn("completed_slot_acks", out)
