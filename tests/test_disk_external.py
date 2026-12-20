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
        self.assertNotIn("users", work)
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
            self.assertTrue(items["alias"].get("symlink"))
            self.assertFalse(items["alias"].get("is_dir"))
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
        os.utime(self.root / ".tmp/jobs/orbit/log", (2, 2))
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
        self.assertEqual(project["top"][:2], [[".tmp 缓存", cache, 1], [".tmp 临时", scratch, 2]])
        tree = disk.storage_tree(view, NOW)
        self.assertEqual(tree["nodes"][tree["root"]]["b"], local + code + cache + scratch)
        self.assertNotIn("other", [n["name"] for n in tree["nodes"].values()])
        full = disk.local_view(src, host, cfg, None)
        nodes = {n["name"]: n for n in disk.storage_tree(full, NOW)["nodes"].values()}
        for name, b in (("全盘", work["b"]), ("系统与未归属", rest + code + cache + scratch + hidden), ("orbit", code + cache + scratch),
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

    def _devices(self, *links):
        """临时目录内只模拟跨设备，文件内容、解析、列目录和块数均走真实文件系统。"""
        real_stat = os.stat
        targets = {str(p) for p in links}

        def sample(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if str(path) in targets and kwargs.get("follow_symlinks", True):
                return mock.Mock(st_dev=st.st_dev + 1, st_mode=st.st_mode, st_blocks=st.st_blocks, st_mtime=st.st_mtime)
            return st

        return mock.patch.object(os, "stat", side_effect=sample)

    def test_user_units_and_hot_balance(self):
        alice, bob = (self.root / "users" / u for u in ("ALICE", "bob"))
        project = alice / "projects" / "folder"
        code = self._write(project / "code", 4096)
        loose = self._write(alice / "projects" / "extra" / "model", 8192)
        hot = self._write(bob / "notes" / "file", 4096)
        cold = self._write(self.outside / "alice" / "data", 32768)
        (alice / "d_drive").symlink_to(self.outside / "alice")
        (bob / "same").symlink_to(self.outside / "alice")
        (bob / "internal").symlink_to(project)
        (self.root / "datasets" / "more").symlink_to(self.outside / "alice")
        pmap = {str(project): "orbit"}
        self.wd.want(pmap)
        with self._devices(alice / "d_drive", bob / "internal", self.root / "datasets" / "more"):
            units = {p: self.wd.scanner(p, NOW, lambda: None) for p in self.wd.lister(self.wd.forced(), lambda: None)}
        self.assertIn(str(bob) + "/.", units)
        self.wd.ix = {"units": units}
        error = AssertionError("主线程禁 IO")
        with mock.patch.object(os, "stat", side_effect=error), mock.patch.object(os, "scandir", side_effect=error), \
                mock.patch("builtins.open", side_effect=error), mock.patch.object(shutil, "disk_usage", side_effect=error):
            work, _ = self.wd.summary(pmap)
        self.assertEqual(list(work["projects"]), ["orbit"])
        self.assertEqual(work["projects"]["orbit"]["b"], code)
        a, b = work["users"]["ALICE"], work["users"]["bob"]
        self.assertEqual((a["b"], b["b"], a["ext_b"]), (loose, hot, cold))
        self.assertEqual(a["ext"][0]["name"], "d_drive")
        self.assertNotIn("ext", b)
        self.assertEqual(work["common"]["other"], 0)
        self.assertEqual(work["b"], code + loose + hot)
        self.assertEqual(self.wd.total_bytes(), work["b"])
        self.assertEqual(len(work["ext_mounts"]), 1)
        from labmon.worker.measure import MeasureMixin
        meter = MeasureMixin()
        meter.storage, meter.disk_gate = {"work": work}, None
        meter.disk_events({}, {"disk_quota_gb": (work["b"] + cold / 2) / config.GIB})
        self.assertFalse(meter.disk_gate["on"])
        self.hosts.write_text(f'[[hosts]]\nid="gpu-ext"\nssh="gpu-ext"\nstandalone=true\ndata_root="{self.root}"\n')
        host = fixtures.host_entry(config.active_hosts()[0], {"storage": meter.storage})
        tree = self._query("boss", dict(hosts=[host], disk=disk.view([host], NOW), projects=[]))
        self.assertEqual(tree["node"]["b"], work["b"])
        member = next(c for c in tree["children"] if c.get("owner") == "ALICE")
        self.assertEqual((member["b"], member["ext_b"]), (code + loose, cold))
        children = tree["descendants"][member["node_id"]]["children"]
        self.assertEqual({c["name"]: c["b"] for c in children}, {"orbit": code, "未登记目录": loose, "d_drive": cold})

    def test_user_cache_rotation_and_shared_budget(self):
        keys, links = [], []
        for name in ("alice", "bob"):
            base = self.root / "users" / name
            base.mkdir(parents=True)
            keys.append(str(base) + "/.")
            for folder in ("a", "b", "c"):
                for i in range(20):
                    self._write(self.outside / folder / str(i), 4096)
                links.append(base / folder)
                links[-1].symlink_to(self.outside / folder)
        self.wd.ix = {"units": {}}
        clock = self._scan_clock()
        with self._devices(*links), mock.patch.object(worker, "USER_DIR_BUDGET_S", 0.006), \
                mock.patch.object(worker, "USER_ROUND_BUDGET_S", 0.012):
            def scan(key, now):
                unit = self.wd.scanner(key, now, lambda: clock.advance(0.001))
                self.wd.ix["units"][key] = unit
                return self.wd.summary()[0]["users"][key.split("/")[-2]]

            first = scan(keys[0], NOW)
            self.assertTrue(first["ext_partial"])
            self.assertGreater(first["ext_b"], 0)
            self.assertTrue(all(item["partial"] for item in first["ext"]))
            second = scan(keys[1], NOW)
            self.assertEqual(second["ext_b"], 0)
            self.assertTrue(second["ext_partial"])
            with mock.patch.object(worker, "_scan_links", side_effect=AssertionError("热盘重扫不得穿透缓存")):
                self.assertEqual(scan(keys[0], NOW + 3600), first)
            again = scan(keys[0], NOW + 7 * 3600)
            before = {x["name"]: x["b"] for x in first["ext"]}
            self.assertTrue(any(x["b"] and not before[x["name"]] for x in again["ext"]))

    def _member_snapshot(self):
        from labmon import projects
        for name, role in (("boss", "admin"), ("alice", "user"), ("bob", "user")):
            fixtures.add_account(name, role)
        for pid, name in (("orbit", "alice"), ("legacy", "alice"), ("hidden", "bob")):
            projects.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', owner=name)
        self.hosts.write_text('[[hosts]]\nid="gpu-ext"\nssh="gpu-ext"\nstandalone=true\ndata_root="/work"\nusers=["*"]\n')
        cfg = config.active_hosts()[0]

        def member(b, size, name, partial=False):
            return dict(b=b, ext_b=size, ext_partial=partial, top=[["notes", b, NOW]],
                        ext=[dict(name=name, b=size, m=NOW, is_dir=True, partial=partial)])

        work = dict(root="/work", b=200, t=NOW, projects={
            "orbit": dict(dir="users/ALICE/projects/train", b=40, d24=10, top=[["ckpt", 40, NOW]]),
            "legacy": dict(dir="projects/legacy", b=20, d24=-2),
            "hidden": dict(dir="users/bob/projects/hidden", b=31)},
            users={"alice": member(5, 40, "drive"), "ALICE": member(10, 30, "drive"),
                   "bob": member(21, 777, "private"), "carol": member(0, 90, "cold", True),
                   "dawn": member(0, 100, "cold"), "eve": member(0, 0, "waiting", True)},
            public_units=[dict(u="datasets/sample", b=30, t=NOW)],
            ext_mounts=[dict(path="/mnt/ext/bob", total=888, used=777, free=111)])
        sg = dict(work=work, local={"orbit": dict(cache=7, scratch=3)}, own=200)
        host = fixtures.host_entry(cfg, {"storage": sg}, now=NOW)
        host["work_disk"] = disk.host_work_disk(host, cfg, NOW)
        return dict(hosts=[host], disk=disk.view([host], NOW), projects=[])

    def _query(self, who, snap, **kw):
        ident = users.Ident(who, "admin" if who == "boss" else "user", frozenset({"read"}), "session", "")
        return api.disk_query(ident, snap, dict(domain="local:gpu-ext", depth="3", **kw), public=False)

    def test_local_members_permissions_and_subtrees(self):
        snap = self._member_snapshot()
        root = self._query("boss", snap)
        self.assertEqual(root["node"]["b"], sum(n["b"] for n in root["children"]))
        self.assertEqual(root["node"]["b"], 200)
        people = {n["owner"]: n for n in root["children"] if n["kind"] == "person"}
        self.assertEqual(list(people), ["alice", "bob", "dawn", "carol", "eve"])
        alice = people["alice"]
        self.assertEqual((alice["b"], alice["ext_b"], alice["d24"]), (85, 70, 8))
        self.assertTrue(people["eve"]["has_children"] and people["eve"]["ext_partial"])
        mine = self._query("alice", snap)
        self.assertEqual({n["name"] for n in mine["children"]}, {"alice", "公共资源"})
        self.assertEqual(mine["node"]["b"], 115)
        kids = mine["descendants"][alice["node_id"]]["children"]
        self.assertEqual(sum(n["b"] for n in kids if n.get("external")), 70)
        project = next(n for n in kids if n["name"] == "orbit")
        self.assertEqual((project["kind"], project["b"], project["d24"]), ("project", 50, 10))
        self.assertEqual({n["name"] for n in mine["descendants"][project["node_id"]]["children"]},
                         {"ckpt", ".tmp 缓存", ".tmp 临时"})
        with self.assertRaises(users.Denied) as exc:
            self._query("alice", snap, node_id=people["bob"]["node_id"])
        self.assertEqual(exc.exception.code, 404)
        ident = users.Ident("alice", "user", frozenset({"read"}), "session", "")
        pub = api.disk_query(ident, snap, {}, public=True)["data"]
        view = users.view(ident, snap)
        for source in (mine, pub, view["disk"], view["hosts"][0]["status"]["storage"], view["hosts"][0]["work_disk"]):
            for value in ("bob", "private", "hidden", "carol", "ext_mounts"):
                self.assertNotIn(value, str(source))
        self.assertNotIn("work_b", view["disk"]["domains"][0])
        self.assertEqual(mine["domains"][0]["work_b"], 115)
        self.assertEqual(self._query("alice", snap, q="bob")["total"], 0)
        self.assertEqual(self._query("bob", snap)["node"]["b"], 82)
        self.assertEqual(self._query("boss", snap), root)

    def test_old_work_and_personal_layout(self):
        snap = self._member_snapshot()
        host = snap["hosts"][0]
        cfg = config.active_hosts()[0]
        work = host["status"]["storage"]["work"]
        del work["users"]
        src = snap["disk"]["domains"][0]
        for h in (host, cfg):
            tree = disk.storage_tree(disk.local_view(src, host, h, None), NOW)
            people = {n["owner"]: n["b"] for n in tree["children"][tree["root"]] if n["kind"] == "person"}
            self.assertEqual(people, {"alice": 70, "bob": 31})
        private = dict(cfg, owner="alice")
        work["projects"]["orbit"]["dir"] = "users/stray/projects/train"
        tree = disk.storage_tree(disk.local_view(src, host, private, None), NOW)
        self.assertTrue(any(n["kind"] == "person" for n in tree["children"][tree["root"]]))
        for p in work["projects"].values():
            p.pop("dir")
        tree = disk.storage_tree(disk.local_view(src, host, private, None), NOW)
        self.assertEqual({n["kind"] for n in tree["children"][tree["root"]]}, {"projects", "public", "misc"})

    def test_user_detail_caps_and_mount_device_identity(self):
        base = self.root / "users" / "alice"
        size = self._write(self.outside / "file", 4096)
        links = []
        for i in range(14):
            self._write(base / str(i) / "file", 4096)
            links.append(base / ("drive" + str(i)))
            links[-1].symlink_to(self.outside / "file")
        with self._devices(*links):
            work, _ = self._summary()
        user = work["users"]["alice"]
        self.assertEqual((len(user["ext"]), len(user["top"])), (12, 8))
        self.assertEqual((user["b"], user["ext_b"], work["b"]), (14 * size,) * 3)
        self.assertTrue(user["ext_partial"])
        unit = self.wd.ix["units"][str(base) + "/."]
        dev, = unit["ext_devs"]
        units = self.wd.ix["units"]
        for i in range(9):
            path = str(self.root / "users" / str(i)) + "/."
            units[path] = dict(b=0, t=NOW + i + 1, ext_devs=[dev + i], ext_mounts=[dict(path=str(i))])
        units[str(self.root / "weights") + "/."] = dict(b=0, t=NOW + 10, ext_devs=[dev], ext_mounts=[dict(path="/mnt/ext")])
        result = self.wd.summary()[0]
        self.assertEqual(len(result["ext_mounts"]), 8)
        self.assertEqual(result["ext_mounts"][0]["path"], "/mnt/ext")
        self.assertNotIn("ext_devs", str(result))

    def test_user_stalled_rescan_retains_bytes_and_exits(self):
        base = self.root / "users" / "alice"
        base.mkdir(parents=True)
        key = str(base) + "/."
        path = base / "drive"
        path.symlink_to(self.outside)
        cold = self._write(self.outside / "data", 4096)
        with self._devices(path):
            first = self.wd.scanner(key, NOW, lambda: None)
            self.wd.ix = {"units": {key: first}}
            scan = os.scandir
            blocked, release = threading.Event(), threading.Event()

            def wait(directory):
                if directory == str(self.outside):
                    blocked.set()
                    release.wait(3)
                return scan(directory)

            with mock.patch.object(os, "scandir", side_effect=wait), mock.patch.object(worker, "USER_ROUND_BUDGET_S", 0.1):
                try:
                    now = NOW + worker.USER_LINK_GAP_S
                    self.wd.start(now, key, lambda pace: self.wd.scanner(key, now, pace), None)
                    self.assertTrue(blocked.wait(1))
                    self.wd.job[0].join(1)
                    self.assertFalse(self.wd.job[0].is_alive())
                    self.wd.done()
                    cached = self.wd.summary()[0]["users"]["alice"]
                    self.assertEqual((cached["b"], cached["ext_b"]), (0, cold))
                    self.assertTrue(cached["ext_partial"] and cached["ext"][0]["partial"])
                finally:
                    release.set()
                    self.wd.link_thread.join(1)

    def test_public_symlink_meta_filter_and_legacy_fallback(self):
        real_env = self.root / "envs" / "base-env"
        self._write(real_env / "bin" / "python", 4096)
        (self.root / "envs" / "env-link").symlink_to(real_env, target_is_directory=True)
        for name in ("README.md", "MANIFEST.json", "BACKUP-MANIFEST.tsv", "notes.txt", ".DS_Store"):
            self._write(self.root / "envs" / name, 512)
        for name in ("README.md", "LICENSE", "CHANGELOG.md", ".gitkeep"):
            self._write(self.root / "datasets" / name, 512)
        self._write(self.root / "datasets" / "table.parquet", 4096)
        work, _ = self._summary()
        env_unit = next(u for u in work["public_units"] if u["u"] == "envs/.")
        env_children = {c["name"]: c for c in env_unit["children"]}
        self.assertEqual((env_children["env-link"]["b"], env_children["env-link"]["is_dir"], env_children["env-link"]["symlink"]), (0, True, True))
        self.assertEqual(env_unit.get("ext_b", 0), 0)
        self.assertNotIn("ext_mounts", work)
        units = list(work["public_units"])
        units.append({"u": "envs/base-env", "b": 4096, "n": 1, "m": 1, "t": NOW, "cold": 0})
        view = dict(domain_id="bay", kind="shared", full=True, owners=[dict(name=disk.PUBLIC, public=True, units=units)])
        rs = {r["relative_path"]: r for r in disk.public_resources(view, {}, NOW)}
        self.assertEqual(set(rs), {"envs/base-env", "envs/env-link", "datasets/table.parquet"})
        self.assertTrue(rs["envs/env-link"].get("symlink"))
        legacy_row = {"u": "envs/.", "b": 512, "t": NOW, "children": [
            {"name": "old-link", "b": 0, "n": 0, "m": None, "cold": 0, "is_dir": False},
            {"name": "empty.txt", "b": 0, "n": 1, "m": 1, "cold": 0, "is_dir": False},
            {"name": "setup.sh", "b": 512, "n": 1, "m": 1, "cold": 0, "is_dir": False},
            {"name": "MANIFEST.tsv", "b": 0, "n": 1, "m": 1, "cold": 0, "is_dir": False},
        ]}
        legacy_view = dict(domain_id="bay", kind="shared", full=True, owners=[dict(name=disk.PUBLIC, public=True, units=[legacy_row])])
        lrs = disk.public_resources(legacy_view, {}, NOW)
        self.assertEqual([r["relative_path"] for r in lrs], ["envs/old-link"])
        self.assertTrue(lrs[0].get("symlink"))
        # 普通用户投影保留 symlink 字段
        pub_entry = dict(name=disk.PUBLIC, public=True, dirs=["envs"], units=[env_unit])
        san = disk._sanitize_public_owner(pub_entry, {"labmon"})
        san_items = {c["name"]: c for c in san["units"][0]["children"]}
        self.assertTrue(san_items["env-link"].get("symlink"))
        # category_counts 与 total 排除已过滤元文件
        res = api.disk_query_result({"domain": "bay"}, True, lambda: [dict(summary=dict(domain_id="bay", kind="shared"), detail=view, public_resources=list(rs.values()))])
        self.assertEqual((res["data"]["total"], res["data"]["category_counts"]), (3, {"datasets": 1, "weights": 0, "envs": 2}))
