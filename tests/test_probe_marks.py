"""单文件探针终态缓存。所有队列与缓存均在合成临时目录中。"""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock, skipUnless

from labmon import probe, probe_source
from tests.sizes import SmallTest


@skipUnless(os.name == "posix", "本机私有临时目录依赖 POSIX 权限")
class ProbeMarksTest(SmallTest):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(tempfile, "gettempdir", return_value=str(self.root)))
        self.state = self.root / "state"
        self.state.mkdir()
        self.q = dict(root=str(self.root), jobs="q.txt", state="state")
        (self.root / "q.txt").write_text("a|true\n", encoding="utf-8")
        self.marker = self.state / "a.failed"
        self.marker.touch()
        self.retry = self.state / probe.RETRY_FILE
        self.cache = Path(probe._cache_path(self.state))

    def sample(self, **options):
        return probe.queue_gpu_queue(dict(self.q, **options))

    def test_cold_hot_counts_and_standalone(self):
        for i in range(512):
            (self.state / ("%d.failed" % i)).touch()
        source = probe_source.standalone("probe.py")
        module = {"__name__": "standalone"}
        exec(compile(source, "probe.py", "exec"), module)

        def measured(fn):
            with mock.patch.object(os, "scandir", wraps=os.scandir) as scan, \
                    mock.patch.object(os, "stat", wraps=os.stat) as stat:
                result = fn(self.q)
                count = sum(str(c.args[0]).endswith(".failed") for c in stat.call_args_list)
                return result, (scan.call_count, count)

        first, cold = measured(probe.queue_gpu_queue)
        self.assertEqual(cold, (1, 513))
        with mock.patch.dict(module, _terminal_rows=mock.Mock(side_effect=AssertionError)):
            second, hot = measured(module["queue_gpu_queue"])
        self.assertEqual(first, second)
        self.assertEqual(len(first["failures"]), 513)
        if sys.platform == "darwin":
            self.assertEqual(hot, (0, 0))
        else:
            self.assertEqual(hot, cold)  # 不支持批量元数据时也要识别原地覆写。

    def test_directory_mutations_with_frozen_directory_signature(self):
        original = probe._signature
        frozen = original(self.state)

        def signature(path):
            return frozen if Path(path) == self.state else original(path)

        with mock.patch.object(probe, "_signature", side_effect=signature):
            self.assertIn("a", self.sample()["failures"])
            other = self.state / "b.done"
            other.touch()
            self.assertEqual(set(self.sample()["marks"]), {"a.failed", "b.done"})
            other.rename(self.state / "b.verify")
            self.assertEqual(set(self.sample()["marks"]), {"a.failed", "b.verify"})
            self.marker.unlink()
            self.assertEqual(self.sample()["failures"], {})
            self.state.rename(self.root / "old")
            self.state.mkdir()
            self.assertEqual(self.sample()["marks"], {})

    def test_missing_and_rebuilt_state(self):
        first = self.sample()
        self.state.rename(self.root / "old")
        self.assertIsNone(self.sample()["activity"])
        self.state.mkdir()
        self.marker.touch()
        second = self.sample()
        self.assertNotEqual(first["state_id"], second["state_id"])
        self.assertEqual(second["marks"]["a.failed"], self.marker.stat().st_mtime)

    def test_overwrite_time_size_and_skew(self):
        os.utime(self.marker, ns=(0, 100000000010))
        self.sample()
        with mock.patch.object(probe, "_terminal_rows", wraps=probe._terminal_rows) as rebuild:
            self.marker.write_bytes(b"changed")
            os.utime(self.marker, ns=(0, 100000000010))
            self.sample()
            self.assertEqual(rebuild.call_count, 1)
            os.utime(self.marker, ns=(0, 100500000000))
            with mock.patch.object(probe, "_fs_skew", return_value=12):
                raw = self.sample()
            self.assertEqual(rebuild.call_count, 2)
            self.assertEqual(raw["marks"]["a.failed"], 88.5)
            self.assertEqual(raw["failures"]["a"]["mtime"], 100.5)
            self.assertEqual(self.sample()["activity"], 100.5)

    def test_retry_reads_once_and_detects_equal_size_and_replacement(self):
        def write(path, seq):
            path.write_text(json.dumps(dict(seq=seq, jobs={"a": seq})), encoding="utf-8")

        write(self.retry, 1)
        original = self.retry.stat()
        with mock.patch.object(probe, "retry_versions", wraps=probe.retry_versions) as reads:
            self.assertEqual(self.sample()["retry_seq"], 1)
            self.assertEqual(self.sample()["retry_seq"], 1)
            if original.st_ctime_ns % 1000000:
                self.assertEqual(reads.call_count, 1)
            write(self.retry, 2)
            os.utime(self.retry, ns=(0, original.st_mtime_ns))
            self.assertEqual(self.sample()["failures"]["a"]["seq"], 2)
            tmp = self.root / "new"
            write(tmp, 3)
            tmp.replace(self.retry)
            self.assertEqual(self.sample()["retry_seq"], 3)
            self.retry.unlink()
            self.assertEqual(self.sample()["retry_seq"], 0)

    def test_coarse_retry_and_pending_release(self):
        original = probe._signature

        def coarse(path):
            sig = original(path)
            if Path(path) == self.retry:
                sig[2] = sig[4] = 1000000000
            return sig

        with mock.patch.object(probe, "_signature", side_effect=coarse):
            for seq in (1, 2):
                versions = dict(seq=seq, jobs={"a": seq}, state_id="a" * 24)
                self.retry.write_text(json.dumps(versions), encoding="utf-8")
                self.assertEqual(self.sample()["retry_seq"], seq)
        versions["pending"] = {"a": [probe.failure_signature(self.marker.stat()), 0]}
        self.retry.write_text(json.dumps(versions), encoding="utf-8")
        self.assertEqual(self.sample()["failures"]["a"]["seq"], 0)
        (self.state / probe.released_name(versions, "a")).touch()
        self.assertEqual(self.sample()["failures"]["a"]["seq"], 2)

    def test_corrupt_unwritable_and_unsafe_cache(self):
        first = self.sample()
        self.assertEqual(self.cache.stat().st_mode & 0o077, 0)
        self.cache.write_bytes(self.cache.read_bytes().replace(b"a.failed", b"b.failed"))
        with mock.patch.object(os, "replace", side_effect=PermissionError):
            self.assertEqual(first, self.sample())
        self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])
        self.cache.write_bytes(b"{")
        self.assertEqual(first, self.sample())
        self.cache.parent.chmod(0o755)
        self.assertIsNone(probe._cache_path(self.state))
        self.assertEqual(first, self.sample())

    def test_skip_and_resume_from_live_activity(self):
        os.utime(self.marker, (100, 100))
        current = self.state / "current"
        current.touch()
        os.utime(current, (101, 101))
        for _ in range(2):
            raw = self.sample(discovered={})
            self.assertTrue(raw["skipped"])
            self.assertEqual(raw["marks"], {})
            self.assertEqual(raw["activity"], 101)
        current.touch()
        raw = self.sample(discovered={})
        self.assertNotIn("skipped", raw)
        self.assertEqual(raw["activity"], current.stat().st_mtime)
        self.assertEqual(raw["marks"], {"a.failed": 100})

    def test_portable_fallback_checks_markers_and_propagates_io_errors(self):
        self.sample()
        with mock.patch.object(probe, "_bulk_digest", return_value=None):
            os.utime(self.marker, (150, 150))
            self.assertEqual(self.sample()["marks"], {"a.failed": 150})
            with mock.patch.object(os, "scandir", side_effect=PermissionError), self.assertRaises(PermissionError):
                self.sample()
