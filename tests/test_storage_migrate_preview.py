"""迁移建议仅使用合成配置和本地目录。"""
import io
import json
import tomllib
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from labmon import __main__, storage, storage_preview as preview
from tests.sizes import MediumTest, SmallTest


LEGACY = '''shared_root = "/vol/share"
[[hosts]]
id = "node-a"
data_root = "/vol/share/member-a"
'''


class PreviewTests(SmallTest):
    def test_legacy_and_member_subdir(self):
        data = tomllib.loads(LEGACY)
        report = preview.migration_preview(data, {})
        self.assertEqual(data, tomllib.loads(LEGACY))
        row, = report["hosts"]
        proposed = tomllib.loads(report["toml"])
        proposed["hosts"] = [{"id": row["id"], "storage": row["storage"]}]
        h, = storage.normalize(proposed)["hosts"]
        self.assertEqual(storage.public_root(h), "/vol/share")
        self.assertEqual(row["project_root"], "/vol/share/<member>/projects/<proj>")
        diagnostic = "\n".join(report["diagnostics"])
        for text in ("shared_root", "成员子目录", "data_root=/vol/share/member-a", "指向共享根 /vol/share", "缺少成员绑定"):
            self.assertIn(text, diagnostic)

    def test_mixed_domains_and_reads(self):
        data = {"storage": {"shared01": {"root": "/vol/one"}},
                "hosts": [{"id": "a", "shared": ["/vol/one", "/vol/two"], "data_root": "/vol/two"},
                          {"id": "b", "storage": "shared01"}, {"id": "c", "standalone": True}],
                "pools": {"pool": {"hosts": ["a", "b"]}}}
        report = preview.migration_preview(data, {})
        a, b = report["hosts"]
        self.assertEqual(a["storage"], "shared02")
        self.assertEqual(a["read_storage"], [b["storage"]])
        self.assertIn("同一个主存储域", str(report["diagnostics"]))
        self.assertNotIn("[storage.shared01]", report["toml"])

    def test_old_worker_home_conflicts_with_member_alias(self):
        data = {"hosts": [{"id": "a", "shared": ["/vol/share"], "worker_home": "/vol/share/meta"}]}
        members = {"u1": {"uid": "v1", "primary": "personal", "aliases": ["META"]}}
        report = preview.migration_preview(data, {"storage": {"shared01": {"members": members}}})
        self.assertIn("个人目录 META 与保留目录", str(report["diagnostics"]))

    def test_static_errors_and_bindings(self):
        bad = [{"storage": "missing"}, {"storage": "bay", "data_root": "/vol"},
               {"storage": "bay", "standalone": True}, {"storage": "bay", "local_dir": "/vol/tmp"}]
        members = {"u1": {"primary": "aa"}, "u2": {"primary": "bb", "aliases": ["AA"]}}
        report = preview.migration_preview({"storage": {"bay": {"root": "/vol"}}, "hosts": bad},
                                           {"storage": {"bay": {"members": members}}})
        for text in ("未定义", "data_root", "standalone", "local_dir", "重复"):
            self.assertIn(text, str(report["diagnostics"]))


class ScanTests(MediumTest):
    def test_unused_shared_root_does_not_create_domain(self):
        data = {"shared_root": "/vol/retired", "hosts": [{"id": "a", "shared": ["/vol/active"]}]}
        members = {"u1": {"uid": "v1", "primary": "personal"}}
        report = preview.migration_preview(data, {"storage": {"shared01": {"members": members}}})
        self.assertEqual(tomllib.loads(report["toml"])["storage"], {"shared01": {"root": "/vol/active"}})
        self.assertEqual(set(report["domains"]), {"shared01"})
        self.assertNotIn("缺少成员绑定", str(report["diagnostics"]))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "old").mkdir()
            item, = preview.scan_history(root, report)
            self.assertEqual(item["path"], "old")

    def test_legacy_worker_home_is_not_history(self):
        data = {"hosts": [{"id": "a", "shared": ["/vol/share"], "worker_home": "/vol/share/meta"}]}
        report = preview.migration_preview(data, {})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("meta", "labmon", "stray_dir"):
                (root / name).mkdir()
            (root / "meta/labmon_server.json").write_text("{}", encoding="utf-8")
            self.assertEqual([r["path"] for r in preview.scan_history(root, report)], ["stray_dir"])
        spec = report["domains"]["shared01"]
        self.assertEqual(spec["worker_home"], "/vol/share/labmon")
        self.assertIn("/vol/share/meta", spec["worker_homes"])

    def test_pool_and_fleet_homes_are_reserved_per_domain(self):
        data = {"storage": {"east": {"root": "/vol/e"}, "west": {"root": "/vol/w"}},
                "hosts": [{"id": "a", "storage": "east"}, {"id": "b", "shared": ["/vol/e"],
                                                           "worker_home": "/vol/e/meta"}],
                "pools": {"team": {"hosts": ["a"], "worker_home": "/vol/e/pool"},
                          "legacy": {"hosts": ["b"]}},
                "fleet": {"worker_home": "/vol/e/group", "servers": [{"id": "c"}, {"id": "d", "worker_home": "/vol/e/sys/wk"}]}}
        report = preview.migration_preview(data, {})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = ["GROUP", "POOL", "meta", "stray_dir", "sys"]
            for name in names:
                (root / name).mkdir()
            self.assertEqual([r["path"] for r in preview.scan_history(root, report, "east")], ["stray_dir"])
            self.assertEqual([r["path"] for r in preview.scan_history(root, report, "west")], names)

    def test_windows_link_targets(self):
        with TemporaryDirectory() as tmp:
            link = Path(tmp) / "link"
            for target in ("D:", "D:work", r"\work\p1"):
                with self.subTest(target=target):
                    link.symlink_to(target)
                    self.assertTrue(preview._risks(link, lambda: None))
                    link.unlink()

    def test_layout_and_risks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("datasets/set", "envs/normal", "weights/model", "u/projects/p", "u/old",
                         "bare", "a/deep", "b/conda-meta", "c", "d/bin", "e/bin", "alias/old"):
                (root / name).mkdir(parents=True)
            for name in ("a/deep/pyvenv.cfg", "d/bin/python", "e/bin/activate"):
                (root / name).touch()
            (root / "c/link").symlink_to(root / "missing")
            (root / "bare/loop").symlink_to("../a")
            members = {"user": {"uid": "v1", "primary": "u", "aliases": ["alias"]}}
            report = preview.migration_preview({"storage": {"bay": {"root": "/vol"}}},
                                               {"storage": {"bay": {"members": members}}})
            found = {r["path"]: r for r in preview.scan_history(root, report)}
            self.assertEqual(set(found), {"bare", "u/old", "alias/old", "a", "b", "c", "d", "e"})
            for name in "abcde":
                self.assertIn("禁止直接 mv", found[name]["advice"])
            for name in ("bare", "u/old", "alias/old"):
                self.assertIn("人工确认后", found[name]["advice"])
            self.assertTrue((root / "c/link").is_symlink())

    def test_domain_selection_and_links(self):
        data = {"storage": {"east": {"root": "/vol/e", "worker_home": "/vol/e/meta"}, "west": {"root": "/vol/w"}}}
        members = {"one": {"uid": "a", "primary": "m1"}, "two": {"uid": "b", "primary": "m2"}}
        report = preview.migration_preview(data, {"storage": {"east": {"members": members}}})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "m1/m2").mkdir(parents=True)
            (root / "unknown/projects/demo").mkdir(parents=True)
            (root / "meta").mkdir()
            (root / "m1/projects").symlink_to(root / "meta")
            with self.assertRaisesRegex(ValueError, "--domain"):
                preview.scan_history(root, report)
            with self.assertRaisesRegex(ValueError, "符号链接"):
                preview.scan_history(root / "m1/projects", report, "east")
            found = {r["path"]: r for r in preview.scan_history(root, report, "east")}
            self.assertEqual(set(found), {"m1/projects", "m1/m2", "unknown"})
            self.assertIn("禁止直接 mv", found["m1/projects"]["advice"])
            self.assertIn("放错", found["m1/m2"]["reason"])
            self.assertIn("未绑定", found["unknown"]["reason"])

    def test_cli_offline_owners(self):
        with TemporaryDirectory() as tmp, patch("labmon.config._read_fleet_servers_raw", side_effect=AssertionError):
            hosts = Path(tmp) / "hosts.toml"
            owners = Path(tmp) / "owners.json"
            hosts.write_text(LEGACY + 'ssh = "node-a"\nusers = ["u1", "u2"]\n', encoding="utf-8")
            members = {"u1": {"uid": "v1", "primary": "personal"}}
            owners.write_text(json.dumps({"storage": {"shared01": {"members": members}}}), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output:
                args = ["disk", "migrate-preview", "--hosts", str(hosts), "--owners", str(owners), "--json"]
                self.assertEqual(__main__.main(args), 0)
            report = json.loads(output.getvalue())
            self.assertIsNone(report["history"])
            self.assertEqual(report["members"]["shared01"], {"personal": "u1"})
            self.assertIn("u2", str(report["diagnostics"]))
            self.assertNotIn("v1", output.getvalue())

    def test_cli_read_only(self):
        with TemporaryDirectory() as tmp, patch("labmon.disk._read_owners", side_effect=AssertionError):
            path = Path(tmp) / "hosts.toml"
            path.write_text(LEGACY, encoding="utf-8")
            before = path.stat().st_mtime_ns
            root = Path(tmp) / "share"
            (root / "old").mkdir(parents=True)
            (root / "old/pyvenv.cfg").touch()
            args = ["disk", "migrate-preview", "--hosts", str(path), "--scan-root", str(root)]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(__main__.main(args), 0)
            for text in ("当前配置诊断", "推荐迁移片段", "历史目录人工核查", "禁止直接 mv", 'storage = "shared01"'):
                self.assertIn(text, output.getvalue())
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(__main__.main(args + ["--json"]), 0)
            self.assertEqual(json.loads(output.getvalue())["history"][0]["path"], "old")
            self.assertEqual(path.read_text(encoding="utf-8"), LEGACY)
            self.assertEqual(path.stat().st_mtime_ns, before)
            self.assertTrue((root / "old/pyvenv.cfg").is_file())
