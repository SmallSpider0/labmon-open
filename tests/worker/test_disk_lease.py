"""共享盘扫描租约与原子替换的交错测试。"""
import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from labmon.worker import common, disk, osutil
from tests.sizes import MediumTest


class DiskLeaseTest(MediumTest):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = mock.patch.object(common, "HOME", tmp.name)
        home.start()
        self.addCleanup(home.stop)
        self.root = tmp.name
        self.a = disk.Disk(tmp.name, "a")
        self.b = disk.Disk(tmp.name, "b")
        self.path = Path(self.a.dir) / "lease"
        self.path.parent.mkdir()

    def test_empty_lease_race(self):
        # 第一个读者读到文件不存在后暂停，第二个必须在锁处退出。
        read = common.read
        entered, resume = threading.Event(), threading.Event()

        def pause(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if Path(path) == self.path and not entered.is_set():
                entered.set()
                resume.wait(5)
            return result

        with mock.patch.object(common, "read", pause), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.a.lease, 1000)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(self.b.lease(1000))
            finally:
                resume.set()
            self.assertTrue(first.result())
        self.assertEqual([d.lease(1059) for d in (self.a, self.b)], [True, False])

    def test_fail_closed(self):
        self.path.write_text("b 1000")
        with mock.patch.object(osutil, "lock_file", side_effect=OSError()):
            self.assertFalse(self.a.lease(3000))

        def fail_read(path, *args, **kwargs):
            if Path(path) == self.path:
                raise OSError("读取失败")
            return open(path, *args, **kwargs)

        with mock.patch.object(common, "open", fail_read, create=True):
            self.assertFalse(self.b.lease(3000))
        self.assertEqual(self.path.read_text(), "b 1000")
        for bad in ("", "b", "b ?", '{"holder":', '{}', '{"holder":"b","t":1,"gen":null}'):
            self.path.write_text(bad)
            with self.subTest(bad=bad):
                self.assertFalse(disk.Disk(self.root, "a").lease(3000))
                self.assertEqual(self.path.read_text(), bad)

    def test_upgrade_and_renew(self):
        for old in ("b 1000", '{"holder":"b","t":1000}'):
            self.path.write_text(old)
            d = disk.Disk(self.root, "a")
            self.assertFalse(d.lease(1001))
            self.assertTrue(d.lease(2000))
            self.assertEqual(json.loads(self.path.read_text())["gen"], 1)
            self.assertTrue(d.lease(2060))
            self.assertEqual(json.loads(self.path.read_text())["gen"], 2)

    def test_stale_save(self):
        self.assertTrue(self.a.lease(1000))
        self.assertTrue(self.b.lease(2000))
        self.b.ix["mark"] = 1
        self.b.save(2000)
        index = Path(self.b.ixf)
        self.assertEqual(json.loads(index.read_text())["mark"], 1)
        current = self.path.read_text()
        lease = json.loads(current)
        for row in (lease, dict(lease, holder="a"), dict(lease, gen=1)):
            self.path.write_text(json.dumps(row))
            self.a.mine = True
            self.a.save(2001)
            self.assertFalse(self.a.mine)
            self.assertEqual(json.loads(index.read_text())["mark"], 1)
        self.path.write_text(current)
        with mock.patch.object(osutil, "lock_file", side_effect=OSError()):
            self.b.save(2002)
        self.assertFalse(self.b.mine)
        self.assertEqual(json.loads(index.read_text())["t"], 2000)

    def test_save_holds_lock_through_replace(self):
        self.assertTrue(self.a.lease(1000))
        replace = osutil.atomic_replace
        entered, resume = threading.Event(), threading.Event()

        def pause(src, dst):
            if dst == self.a.ixf:
                entered.set()
                resume.wait(5)
            replace(src, dst)

        with mock.patch.object(osutil, "atomic_replace", pause), ThreadPoolExecutor(1) as pool:
            saving = pool.submit(self.a.save, 1001)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(self.b.lease(2000))
            finally:
                resume.set()
            saving.result()
        self.assertTrue(self.b.lease(2060))
        self.assertEqual(self.b.ix["t"], 1001)

    def test_same_holder_cannot_renew_another_generation(self):
        self.assertTrue(self.a.lease(1000))
        other = disk.Disk(self.root, "a")
        self.assertFalse(other.lease(1001))
        self.assertTrue(other.lease(2000))
        self.assertFalse(self.a.lease(2060))
        self.assertEqual(json.loads(self.path.read_text())["gen"], 2)

    def test_parallel_write(self):
        replace = osutil.atomic_replace
        ready = threading.Barrier(2)
        target = str(self.path)

        def together(src, dst):
            ready.wait(5)
            replace(src, dst)

        with mock.patch.object(osutil, "atomic_replace", together), ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda s: common.write(target, s), ("a", "b")))
        self.assertIn(self.path.read_text(), ("a", "b"))
        with mock.patch.object(osutil, "atomic_replace", side_effect=OSError()), self.assertRaises(OSError):
            common.write(target, "c")
        self.assertEqual(os.listdir(self.path.parent), ["lease"])
