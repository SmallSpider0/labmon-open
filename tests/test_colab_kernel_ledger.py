"""受管台账在进程中断、并发、损坏和时钟推进时的硬约束。"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from tests import fixtures

from labmon import colab_kernel as control, colab_kernel_ledger as L
from tests.sizes import MediumTest, SmallTest


def isolate(case):
    fixtures.isolated(case)
    return L.digest("fixture-a")


class LedgerTest(SmallTest):
    def setUp(self):
        self.key = isolate(self)
        self.clock = self.enterContext(L.util.freeze_clock(1000.0))

    def test_two_windows_survive_reopen(self):
        for moment, allowed in [(0, True), (1, True), (59, False), (60, True), (61, True),
                                (121, False), (599, False), (600, True)]:
            self.clock.set(1000 + moment)
            with L.locked(self.key) as book:
                if allowed:
                    r = book.intent()
                    book.change(r.generation, "starting", kernel_id="managed")
                    book.clear(r.generation)
                else:
                    with self.assertRaisesRegex(L.Blocked, "cooldown"):
                        book.intent()
        self.assertEqual(book.record.generation, 5)
        if os.name != "nt":
            self.assertEqual(book.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(book.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn("fixture-a", str(book.path.name) + book.path.read_text())

    def test_read_only_launch_budget(self):
        self.assertEqual(L.creation_wait("fixture-a"), 0)
        for moment in (1000, 1001):
            self.clock.set(moment)
            with L.locked(self.key) as book:
                gen = book.intent().generation
                book.clear(gen)
                self.assertIsNone(L.creation_wait("fixture-a"))
        original = book.path.read_bytes()
        self.assertEqual(L.creation_wait("fixture-a"), 59)
        self.clock.set(1060)
        self.assertEqual(L.creation_wait("fixture-a"), 0)
        self.assertEqual(book.path.read_bytes(), original)
        book.path.write_text("损坏")
        self.assertIsNone(L.creation_wait("fixture-a"))

    def test_orphan_intent_and_late_completion(self):
        with L.locked(self.key) as stale:
            r = stale.intent()
        with L.locked(self.key) as book:
            self.assertEqual(book.record.event()["state"], "create_unknown")
            with self.assertRaisesRegex(L.Blocked, "stale"):
                stale.change(r.generation, "starting", kernel_id="late")
            with self.assertRaisesRegex(L.Blocked, "create_unknown"):
                book.intent()
        self.assertFalse(book.record.kernel_id)

    def test_long_window_wins_across_restart_and_retirement(self):
        for moment in (1000, 1030, 1080, 1120):
            self.clock.set(moment)
            with L.locked(self.key) as book:
                gen = book.intent().generation
                book.change(gen, "starting", kernel_id="control")
                book.clear(gen)
        for moment, short in ((1126.4, 2), (1140, 1), (1599.9, 0)):
            self.clock.set(moment)
            with L.locked(self.key) as book, self.assertRaises(L.Blocked) as caught:
                book.intent()
            self.assertEqual(caught.exception.probe_cause, "create_limit_600s")
            self.assertEqual(caught.exception.counts, dict(create_count_60s=short, create_count_600s=4))
            self.assertEqual(caught.exception.next_retry_at, 1600)
            self.assertEqual(book.record.attempts, [1000, 1030, 1080, 1120])
        self.clock.set(1600)
        with L.locked(self.key) as book:
            self.assertEqual(book.intent().attempts, [1030, 1080, 1120, 1600])

    def test_corrupt_or_misplaced_record_freezes(self):
        with L.locked(self.key) as book:
            book.change(book.intent().generation, "leased", kernel_id="control")
        data = json.loads(book.path.read_text())
        for bad in ("{", "[]", "null", "{}", json.dumps(dict(data, kernel_id="notebook")),
                    json.dumps(dict(data, state="unknown"))):
            book.path.write_text(bad)
            with self.assertRaisesRegex(L.Blocked, "corrupt"):
                with L.locked(self.key):
                    self.fail("坏台账不得发放租约")
            control.cleanup_due(lambda *_: self.fail("不得删除"))
            self.assertEqual(book.path.read_text(), bad)

    def test_stale_generation_and_owned_states(self):
        with L.locked(self.key) as book:
            first = book.intent()
            book.clear(first.generation)
            new = book.intent()
            for state in ("starting", "leased", "ready", "delete_pending"):
                book.change(new.generation, state, kernel_id="new")
                with self.assertRaises(L.Blocked):
                    book.intent()
                with self.assertRaisesRegex(L.Blocked, "stale"):
                    book.clear(first.generation)
                self.assertEqual(book.record.kernel_id, "new")

    def test_creation_backoff(self):
        for seconds in (15, 30, 60, 120, 300, 300):
            with L.locked(self.key) as book:
                now = self.clock.time()
                r = book.failed(book.intent().generation, "empty")
                self.assertTrue(now + seconds <= r.create_after <= now + seconds * 1.1)
            with L.locked(self.key) as book, self.assertRaisesRegex(L.Blocked, "cooldown"):
                book.intent()
            self.clock.advance(601)


class ConcurrencyTest(MediumTest):
    def setUp(self):
        self.key = isolate(self)

    def test_one_writer_and_two_creation_slots(self):
        with ThreadPoolExecutor(4) as pool:
            with L.creation_slot(), L.creation_slot():
                with self.assertRaisesRegex(L.Blocked, "busy"):
                    pool.submit(self._slot).result()
            barrier = threading.Barrier(4)

            def attempt():
                barrier.wait(timeout=3)
                with L.locked(self.key) as book:
                    if book.record.state == "empty":
                        book.change(book.intent().generation, "ready", kernel_id="first")
                        return 1
                    return 0

            self.assertEqual(sum(f.result() for f in [pool.submit(attempt) for _ in range(4)]), 1)

    @staticmethod
    def _slot():
        with L.creation_slot():
            return True

    def test_nonblocking_sweep_and_idle(self):
        seen = []
        with L.locked(self.key) as book:
            r = book.change(book.intent().generation, "ready", kernel_id="mine")
            with L.util.freeze_clock(r.updated+601):
                control.cleanup_due(lambda *x: seen.append(x), wait=1)
        control.cleanup_due(lambda *x: seen.append(x), wait=1)
        self.assertEqual(seen, [])
        with L.util.freeze_clock(r.updated+601):
            control.cleanup_due(lambda *x: seen.append(x), wait=1)
        self.assertEqual(seen, [(self.key, 1)])
