"""公共目录直属软链、独立机临时占用和查询投影的离线回归。"""
import os
import shutil
import threading
from unittest import mock

from labmon import api, config, disk, users
from labmon.worker import disk as worker
from tests import fixtures
from tests.sizes import MediumTest


NOW = 1800000000


class ExternalDiskTest(MediumTest):
    def setUp(self):
        tmp = fixtures.isolated(self)
        self.root = tmp.resolve() / "work"
        self.outside = tmp.resolve() / "volume"
        self.outside.mkdir()
        for name in ("datasets", "weights", "envs"):
            (self.root / name).mkdir(parents=True)
        self.hosts = tmp / "hosts.toml"
        self.wd = worker.WorkDisk("oak", str(self.root))

    def _write(self, path, size):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        os.utime(path, (1, 1))
        return worker._stat_bytes(path.stat())

    def _links(self):
        file = self.outside / "large"
        folder = self.outside / "bundle"
        size = self._write(file, 131072)
        data = self._write(folder / "part", 65536)
        os.link(folder / "part", folder / "copy")
        (folder / "cycle").symlink_to(folder, target_is_directory=True)
        (folder / "nested").symlink_to(file)
        local = self._write(self.root / "datasets" / "small", 4096)
        for name in ("datasets", "weights"):
            base = self.root / name
            (base / "large").symlink_to(file)
            (base / "bundle").symlink_to(folder, target_is_directory=True)
            (base / "alias").symlink_to(self.root / "datasets" / "small")
            (base / "broken").symlink_to(self.outside / "missing")
        return size, data, local

    def _summary(self):
        with mock.patch.object(worker._C, "LOCAL", str(self.root / ".tmp")):
            units = {p: dict(self.wd.scanner(p, NOW, lambda: None), t=NOW)
                     for p in self.wd.lister(set(), lambda: None)}
            self.wd.ix = {"units": units, "t": NOW}
            with mock.patch.object(os, "scandir", side_effect=AssertionError("心跳不能遍历目录")):
                return self.wd.summary()

    def test_scan_external_links_accounting(self):
        size, data, local = self._links()
        with mock.patch.object(shutil, "disk_usage", wraps=shutil.disk_usage) as usage:
            work, _ = self._summary()
        self.assertEqual(usage.call_count, 2)  # 两个公共单位各采一次
        self.assertEqual(work["b"], local)
        self.assertEqual(self.wd.total_bytes(), local)
        self.assertNotIn("ext_paths", str(work))
        for name in ("datasets", "weights"):
            unit = self.wd.ix["units"][str(self.root / name) + "/."]
            self.assertTrue(unit["partial"])
            self.assertEqual(unit["b"], local if name == "datasets" else 0)
            self.assertEqual(unit["n"], int(name == "datasets"))
            self.assertEqual(sum(unit["age"]), unit["b"])
            self.assertEqual(unit["ext_b"], size + data)
            row = next(u for u in work["public_units"] if u["u"] == name + "/.")
            self.assertEqual(row["ext_b"], size + data)
            items = {c["name"]: c for c in row["children"]}
            self.assertEqual(list(items)[:2], ["large", "bundle"])
            for key, expected in (("large", size), ("bundle", data)):
                self.assertEqual(items[key], dict(name=key, b=expected, cold=expected, n=1, m=1,
                                                  external=True, is_dir=key == "bundle"))
            for key in ("alias", "broken"):
                self.assertEqual(items[key]["b"], 0)
                self.assertNotIn("external", items[key])
        mount, = work["ext_mounts"]
        self.assertEqual(mount["total"], shutil.disk_usage(mount["path"]).total)
        self.assertGreater(mount["used"], 0)
        self.assertGreater(mount["free"], 0)

    def test_summary_uses_latest_cached_mount_without_io(self):
        def sample(path, used):
            return dict(path=path, total=100, used=used, free=100 - used)

        latest, other = sample("/a", 40), sample("/b", 20)
        self.wd.ix = {"units": {
            str(self.root / "envs") + "/.": dict(b=1, t=20, ext_mounts=[latest]),
            str(self.root / "weights") + "/.": dict(b=2, t=10, ext_mounts=[sample("/a", 10), other]),
            str(self.root / "projects/orbit"): dict(b=3, ext_mounts=[sample("/c", 30)]),
        }}
        error = AssertionError("主线程禁 IO")
        with mock.patch.object(os, "stat", side_effect=error), mock.patch.object(shutil, "disk_usage", side_effect=error), \
                mock.patch("builtins.open", side_effect=error), mock.patch.object(os, "scandir", side_effect=error):
            work, _ = self.wd.summary({str(self.root / "projects/orbit"): "orbit"})
        self.assertCountEqual(work["ext_mounts"], [latest, other])
        self.assertEqual(work["b"], 6)

    def test_device_limit_after_deduplication(self):
        base = self.root / "datasets"
        for i in range(9):
            path = self.outside / ("a" if i < 8 else "b") / str(i)
            self._write(path, 4096)
            (base / str(i)).symlink_to(path)
        real_stat = os.stat
        entries = sorted(os.scandir(base), key=lambda e: e.name)

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.path.dirname(path) == str(base):
                return mock.Mock(st_dev=101 if os.path.basename(path) == "8" else 100, st_mode=st.st_mode,
                                 st_blocks=8, st_mtime=1)
            return st

        points = [str(self.outside / k) for k in ("a", "b")]
        with mock.patch.object(os, "stat", side_effect=fake_stat), mock.patch.object(os, "scandir", return_value=entries), \
                mock.patch.object(worker, "_mount_points", return_value=points), \
                mock.patch.object(shutil, "disk_usage", wraps=shutil.disk_usage) as usage:
            unit = self.wd.scanner(str(base) + "/.", NOW, lambda: None)
        self.assertEqual(usage.call_count, 2)
        self.assertCountEqual([m["path"] for m in unit["ext_mounts"]], points)

    def _scan_clock(self):
        clock = fixtures.Clock(fixed=0)
        clock.monotonic = clock.time
        self.addCleanup(setattr, worker._C, "time", worker._C.time)
        worker._C.time = clock
        return clock

    def test_directory_limit_leaves_time_for_next_link(self):
        base = self.root / "weights"
        for name, count in (("a", 30), ("b", 1)):
            for i in range(count):
                self._write(self.outside / name / str(i), 4096)
            (base / name).symlink_to(self.outside / name, target_is_directory=True)
        clock = self._scan_clock()
        with mock.patch.object(worker, "EXT_DIR_BUDGET_S", 0.005), mock.patch.object(worker, "EXT_UNIT_BUDGET_S", 0.020):
            unit = self.wd.scanner(str(base) + "/.", NOW, lambda: clock.advance(0.001))
        items = {c["name"]: c for c in unit["children"]}
        self.assertTrue(items["a"]["partial"])
        self.assertTrue(0 < items["a"]["n"] < 30)
        self.assertNotIn("partial", items["b"])
        self.assertEqual(items["b"]["n"], 1)
        self.assertLess(clock.time(), 0.020)

    def test_budget_rotates_and_preserves_previous_stats(self):
        base = self.root / "datasets"
        key = str(base) + "/."
        for name in ("a", "b", "c"):
            for i in range(12):
                size = self._write(self.outside / name / str(i), 4096)
            (base / name).symlink_to(self.outside / name, target_is_directory=True)
        old = dict(name="c", b=1234, cold=456, n=5, m=789, external=True, is_dir=True)
        units = {key: {"children": [old]}}
        self.wd.ix = {"units": units, "listed": NOW, "split": []}
        clock = self._scan_clock()

        def scan():
            with mock.patch.object(worker, "EXT_UNIT_BUDGET_S", 0.008), mock.patch.object(worker, "EXT_DIR_BUDGET_S", 0.005):
                return self.wd.scanner(key, NOW, lambda: clock.advance(0.001))

        first = scan()
        items = {c["name"]: c for c in first["children"]}
        self.assertTrue(first["partial"] and first["ext_pending"] and items["a"]["partial"])
        self.assertTrue(0 < items["a"]["n"] < 12)
        self.assertEqual(items["a"]["b"], items["a"]["n"] * size)
        self.assertEqual(items["c"], dict(old, partial=True))
        self.assertEqual((items["b"]["b"], items["b"]["external"], items["b"]["partial"]), (0, True, True))
        self.assertEqual((first["b"], first["n"], first["ext_b"]), (0, 0, items["a"]["b"] + old["b"]))
        self.wd.job = (None, key, NOW, dict(r=first, s=20))
        self.wd.done()
        self.assertLessEqual(units[key]["due"], NOW + 20 + worker.EXT_RETRY_S)
        project = str(self.root / "projects/orbit")
        self._write(self.root / "projects/orbit/train", 4096)
        units[project] = {"due": NOW}
        self.wd.pick(units[key]["due"], lambda *_: None)
        self.wd.job[0].join(2)
        self.assertEqual(self.wd.job[1], project)
        self.wd.done()
        self.assertEqual(units[project]["n"], 1)
        second = scan()
        self.assertGreater(next(c["n"] for c in second["children"] if c["name"] == "b"), 0)
        self.assertEqual(second["ext_next"], "c")
        self.assertEqual(set(units), {key, project})

    def test_background_capacity_survives_index_reload(self):
        self._links()
        self.wd.ixf = str(self.outside / "index.json")
        self.wd.ix = {"units": {}, "split": []}
        key = str(self.root / "datasets") + "/."
        usage = shutil.disk_usage

        def sample(path):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            return usage(path)

        with mock.patch.object(shutil, "disk_usage", side_effect=sample) as calls:
            self.wd.start(NOW, "list", lambda pace: self.wd.lister(set(), pace), None)
            self.wd.job[0].join(2)
            self.wd.done()
            self.assertGreater(self.wd.ix["df"]["total"], 0)
            self.wd.start(NOW, key, lambda pace: self.wd.scanner(key, NOW, pace), None)
            self.wd.job[0].join(2)
            self.wd.done()
            self.assertEqual(calls.call_count, 2)
        self.wd.save(NOW)
        self.wd.ix = None
        self.wd.load()
        mounts = self.wd.ix["units"][key]["ext_mounts"]
        self.assertEqual(self.wd.summary()[0]["ext_mounts"], mounts)

    def test_stalled_capacity_does_not_hold_scanner(self):
        size = self._write(self.outside / "large", 4096)
        (self.root / "datasets/large").symlink_to(self.outside / "large")
        key = str(self.root / "datasets") + "/."
        started, release = threading.Event(), threading.Event()

        def blocked(path):
            started.set()
            release.wait(3)
            raise OSError

        with mock.patch.object(worker, "EXT_UNIT_BUDGET_S", 0.05), mock.patch.object(worker, "EXT_IO_GRACE_S", 0.05), \
                mock.patch.object(shutil, "disk_usage", side_effect=blocked) as usage:
            try:
                self.wd.start(NOW, key, lambda pace: self.wd.scanner(key, NOW, pace), None)
                self.assertTrue(started.wait(1))
                self.wd.job[0].join(1)
                self.assertFalse(self.wd.job[0].is_alive())
                got = self.wd.job[3]["r"]
                self.assertEqual((got["b"], got["ext_b"], got["ext_pending"]), (0, size, True))
                self.assertTrue(self.wd.scanner(key, NOW, lambda: None)["partial"])
                usage.assert_called_once()
                local = self._write(self.root / ".tmp/cache/orbit/data", 4096)
                unit = self.wd.scanner(str(self.root / ".tmp/cache/orbit"), NOW, lambda: None)
                self.assertEqual(unit["b"], local)
            finally:
                release.set()
                self.wd.job[0].join(1)
                self.wd.link_thread.join(1)

    def test_mount_resolution_and_failure(self):
        self._links()
        folder = str(self.outside)
        table = f"dev / ext4 rw 0 0\ndev {folder} ext4 rw 0 0\n"
        with mock.patch.object(worker.sys, "platform", "linux"), mock.patch("builtins.open", mock.mock_open(read_data=table)):
            work, _ = self._summary()
        self.assertEqual([m["path"] for m in work["ext_mounts"]], [folder])
        with mock.patch.object(shutil, "disk_usage", side_effect=OSError):
            work, _ = self._summary()
        self.assertNotIn("ext_mounts", work)

    def test_external_limits_and_scan_scope(self):
        size = self._write(self.outside / "item", 4096)
        base = self.root / "envs"
        for i in range(35):
            (base / str(i)).symlink_to(self.outside / "item")
        unit = worker.scan_unit(str(base) + "/.", NOW, lambda: None)
        self.assertEqual((len(unit["children"]), unit["omitted"], unit["ext_b"]), (32, 3, size * 35))
        self.assertEqual(len(unit["ext_mounts"]), 1)
        self.assertNotIn("ext_paths", unit)
        for path, since in ((str(base), None), (str(base) + "/.", 0)):
            self.assertNotIn("ext_b", worker.scan_unit(path, NOW, lambda: None, since=since))

    def test_nested_public_name_and_unreadable_target(self):
        nested = self.root / "projects/orbit/datasets"
        nested.mkdir(parents=True)
        for base in (nested, self.root / "datasets"):
            (base / "link").symlink_to(self.outside, target_is_directory=True)
        scan = os.scandir

        def restricted(path):
            if path == str(self.outside):
                raise PermissionError
            return scan(path)

        with mock.patch.object(os, "scandir", side_effect=restricted):
            project = self.wd.scanner(str(nested) + "/.", NOW, lambda: None)
            public = self.wd.scanner(str(self.root / "datasets") + "/.", NOW, lambda: None)
        self.assertNotIn("ext_mounts", project)
        self.assertNotIn("partial", project)
        self.assertTrue(public["partial"])
        self.assertTrue(public["children"][0]["external"])
        self.assertEqual(public["b"], 0)

    def test_real_work_to_snapshot_and_queries(self):
        size, data, local = self._links()
        code = self._write(self.root / "projects/orbit/train", 4096)
        cache = self._write(self.root / ".tmp/cache/orbit/model", 32768)
        scratch = self._write(self.root / ".tmp/jobs/orbit/log", 16384)
        hidden = self._write(self.root / ".tmp/cache/other/part", 8192)
        rest = self._write(self.root / "archive/file", 4096)
        work, loc = self._summary()
        self.hosts.write_text(f'[[hosts]]\nid="oak"\nssh="oak"\nstandalone=true\ndata_root="{self.root.as_posix()}"\n')
        cfg = config.active_hosts()[0]
        host = fixtures.host_entry(cfg, {"storage": {"work": work, "local": loc}})
        summary, _ = disk.update([host], NOW)
        src, = summary["domains"]
        self.assertEqual(src["ext_mounts"], work["ext_mounts"])
        view = disk.local_view(src, host, cfg, {"orbit"})
        self.assertNotIn("projects/other", str(view))
        project = view["owners"][1]["units"][0]
        self.assertEqual(project["top"][:2], [[".tmp 缓存", cache, 1], [".tmp 临时", scratch, 1]])
        tree = disk.storage_tree(view, NOW)
        self.assertEqual(tree["nodes"][tree["root"]]["b"], local + code + cache + scratch)
        self.assertNotIn("other", [n["name"] for n in tree["nodes"].values()])
        full = disk.local_view(src, host, cfg, None)
        nodes = {n["name"]: n for n in disk.storage_tree(full, NOW)["nodes"].values()}
        for name, b in (("全盘", work["b"]), ("系统与未归属", rest), ("orbit", code + cache + scratch),
                        (".tmp 临时", scratch), ("other", hidden), ("weights", 0), ("datasets", local), ("large", 0)):
            self.assertEqual(nodes[name]["b"], b, name)
        snap = {"hosts": [host], "disk": summary, "projects": []}
        who = users.Ident("admin1", "admin", frozenset({"read"}), "session", "")
        tree = api.disk_query(who, snap, {}, public=False)
        result = api.disk_query(who, snap, {"sort": "size"}, public=True)
        self.assertEqual(tree["node"]["b"], work["b"])
        for response in (tree, result["data"]):
            self.assertEqual(response["domains"][0]["ext_mounts"], work["ext_mounts"])
        self.assertIn("(外挂盘)", result["out"])
        items = result["data"]["resources"]
        self.assertEqual([r["b"] for r in items[:5]], [size, size, data, data, local])
        for r in items[:4]:
            self.assertTrue(r["external"])
            self.assertEqual((r["cold"], r["m"], r["n"], r["is_dir"]), (r["b"], 1, 1, r["name"] == "bundle"))

    def test_shared_external_does_not_hide_omitted_local_files(self):
        row = dict(u="weights/.", b=12, children=[dict(name="item", b=1000, external=True)], omitted=1)
        view = dict(domain_id="bay", kind="shared", full=True, owners=[dict(name=disk.PUBLIC, public=True, units=[row])])
        tree = disk.storage_tree(view, NOW)
        nodes = {n["name"]: n for n in tree["nodes"].values()}
        self.assertEqual([nodes[k]["b"] for k in ("全盘", "weights", "其余占用", "item")], [12, 12, 12, 0])
        resource, = disk.public_resources(view, {}, NOW)
        self.assertEqual((resource["b"], resource["external"]), (1000, True))
