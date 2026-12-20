"""公共目录直属软链、独立机临时占用和查询投影的离线回归。"""
import os
import shutil
from unittest import mock

from labmon import api, config, disk, users
from labmon.worker import disk as worker
from tests import fixtures
from tests.sizes import SmallTest


NOW = 1800000000


class ExternalDiskTest(SmallTest):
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
        usage.assert_called_once()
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
        self.assertEqual(unit["ext_paths"], [str(self.outside / "item")])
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
        self.assertNotIn("ext_paths", project)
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
