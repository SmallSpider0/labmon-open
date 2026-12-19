"""成员目录授权、计量归属和账号代次的离线回归。"""
import io
import json
import os
import unittest
from contextlib import redirect_stderr

from labmon import __main__ as cli, config, disk, lease, state, storage, users
from tests import fixtures
from tests.sizes import SmallTest


DOMAINS = """
[storage.shared01]
root = "/data/shared"
worker_home = "/data/shared/meta"
[storage.shared02]
root = "/data/second"
[[hosts]]
id = "gpu01"
ssh = "gpu01"
storage = "shared01"
read_storage = ["shared02"]
"""


class StorageBindingsTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, primary=True)
        self.token = fixtures.make_token()
        self.admin = self.ident(self.token)
        fixtures.add_account("alice", "user", person="Alice", t=100)
        state.write_atomic(config.hosts_file(), DOMAINS)
        self.path = disk._f("owners.json")

    @staticmethod
    def ident(token):
        return users.check({"Authorization": "Bearer " + token}, "read")

    def bind(self, primary, aliases=None, *, account="alice", domain="shared01"):
        disk.set_member_dirs(account, domain, primary, aliases, who=self.admin)

    def read(self):
        return state.load_json_strict(self.path, {})

    def test_host_snapshot_and_replacement(self):
        self.bind("AliceLab", ["AliceOld"], account="ALICE")
        self.bind("Research", domain="shared02")
        h, = config.all_hosts()
        for target in (h, fixtures.host_entry(h), "shared01"):
            dirs = disk.member_dirs(" ALICE ", target)
            self.assertEqual(dirs, storage.MemberDirs("AliceLab", ("AliceLab", "AliceOld"), "bound"))
        self.assertEqual(disk.member_dirs("alice", "shared02").allowed, ("Research",))
        self.assertEqual(disk.settings(domain_id="shared01")["owners"], {"AliceLab": "Alice", "AliceOld": "Alice"})
        self.assertEqual(disk.settings(domain_id="shared02")["owners"], {"Research": "Alice"})
        self.bind("NewLab", ["AliceLab"])
        self.assertEqual(disk.member_dirs("alice", h).allowed, ("NewLab", "AliceLab"))
        self.assertEqual(disk.settings()["owners"], {})
        self.assertIsNone(disk.disk_dir_relation("/data/shared/NewLab", "/data/shared", "alice", "Alice"))

    def test_names(self):
        devices = [f"{prefix}{n}" for prefix in ("COM", "lpt") for n in range(1, 10)]
        for bad in ("", " Alice", "Alice ", ".", "..", ".cache", "../abc", "a/b", "a\\b", "a..b", "a\x00b",
                    "alice.", "c:lab", "envs", "DATASETS", "weights", "LabMon", "users", "projects", "archive",
                    "MeTa", "CON", "Prn", "AUX", "nul", "com1.log", "LPT9 .txt", *devices):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.bind(bad)
                with self.assertRaises(ValueError):
                    self.bind("AliceLab", [bad])
        for aliases in ("AliceOld", ["AliceLab"], ["Old", "OLD"], [None]):
            with self.subTest(aliases=aliases), self.assertRaises(ValueError):
                self.bind("AliceLab", aliases)
        self.assertFalse(self.path.exists())

    def test_same_domain_collision(self):
        fixtures.add_account("bob", "user")
        self.bind("AliceLab", ["AliceOld", "Café"])
        original = self.read()
        for primary, aliases in (("ALICELAB", []), ("BobLab", ["aliceold"]), ("Cafe\u0301", [])):
            with self.subTest(primary=primary), self.assertRaisesRegex(ValueError, "重复"):
                self.bind(primary, aliases, account="Bob")
            self.assertEqual(self.read(), original)
        self.bind("AliceOld", account="bob", domain="shared02")
        self.assertEqual(disk.member_dirs("bob", "shared02").allowed, ("AliceOld",))

    def test_candidates(self):
        entry = {"name": "Alice", "dirs": ["AliceLab"]}
        snap = {"disk": {"root": "/data/shared", "scanner": "gpu01", "owners": [entry]}}
        self.assertEqual(disk.member_dirs("alice", "shared02", snap=snap), ("alice", (), "new"))
        self.assertEqual(disk.member_dirs("alice", "shared01", snap=snap), ("AliceLab", (), "discovered"))
        entry["dirs"].append("AliceOld")
        with self.assertRaisesRegex(ValueError, "多个候选"):
            disk.member_dirs("alice", "shared01", snap=snap)
        self.bind("AliceLab")
        self.assertEqual(disk.member_dirs("alice", "shared01", snap=snap).allowed, ("AliceLab",))

    def scan(self, *dirs):
        t = 1_800_030_000
        ix = {"root": "/data/shared", "host": "gpu01", "t": t, "listed": t,
              "df": {"total": 1000, "free": 600, "used": 400, "t": t},
              "units": {f"/data/shared/{d}": {"t": t, "b": 1, "n": 1} for d in dirs}}
        disk.absorb(f"{t}\n{json.dumps(ix)}", t)
        view, _ = disk.update([], t=t, cfg={"servers": []})
        self.assertEqual(view["scanner"], "gpu01")
        return {"disk": view}

    def test_same_root_scan_is_scoped_to_primary_domain(self):
        state.write_atomic(config.hosts_file(), DOMAINS.replace("/data/second", "/data/shared") + """
[[hosts]]
id = "gpu02"
ssh = "gpu02"
storage = "shared02"
""")
        first, second = config.all_hosts()
        state.save_json(self.path, {"dirs": {"AliceLab": "Alice", "AliceOld": "Alice"}})
        for dirs in (("AliceLab",), ("AliceLab", "AliceOld")):
            with self.subTest(dirs=dirs):
                snap = self.scan(*dirs)
                if len(dirs) == 1:
                    self.assertEqual(disk.member_dirs("alice", first, snap=snap), ("AliceLab", (), "discovered"))
                else:
                    with self.assertRaisesRegex(ValueError, "多个候选"):
                        disk.member_dirs("alice", first, snap=snap)
                for target in ("shared02", second, fixtures.host_entry(second)):
                    self.assertEqual(disk.member_dirs("alice", target, snap=snap), ("alice", (), "new"))

    def test_unknown_scanner_cannot_supply_candidates(self):
        state.save_json(self.path, {"dirs": {"AliceLab": "Alice"}})
        snap = self.scan("AliceLab")
        snap["disk"].pop("scanner")
        for scanner in (None, "removed"):
            with self.subTest(scanner=scanner):
                if scanner:
                    snap["disk"]["scanner"] = scanner
                self.assertEqual(disk.member_dirs("alice", "shared01", snap=snap), ("alice", (), "new"))

    def test_unscoped_metering_and_scan(self):
        state.save_json(self.path, {"dirs": {"AliceLab": "Alice", "AliceOld": "Alice"}})
        self.assertIsNone(disk.disk_dir_relation("/data/shared/AliceLab", "/data/shared", "alice", "Alice"))
        snap = self.scan("AliceLab")
        self.assertEqual(disk.member_dirs("alice", "shared01", snap=snap), ("AliceLab", (), "discovered"))
        self.assertEqual(disk.member_dirs("alice", "shared02", snap=snap), ("alice", (), "new"))
        state.write_atomic(config.hosts_file(), DOMAINS.split("[storage.shared02]")[0])
        with self.assertRaisesRegex(ValueError, "多个候选"):
            disk.member_dirs("alice", "shared01", snap={})

    def test_fallback_occupied_or_reserved(self):
        fixtures.add_account("bob", "user")
        fixtures.add_account("envs", "user", person="Carol")
        self.bind("BOB")
        for account in ("bob", "envs"):
            with self.subTest(account=account), self.assertRaises(ValueError):
                disk.member_dirs(account, "shared01")
        self.bind(None)
        for owner in ("Bob", disk.PUBLIC):
            snap = {"disk": {"root": "/data/shared", "scanner": "gpu01", "owners": [{"name": owner, "dirs": ["ALICE"]}]}}
            with self.assertRaisesRegex(ValueError, "占用"):
                disk.member_dirs("alice", "shared01", snap=snap)
        for owner in ("Bob", disk.PUBLIC):
            disk.set_owner("ALICE", owner)
            with self.assertRaisesRegex(ValueError, "占用"):
                disk.member_dirs("alice", "shared01")

    def test_metering_never_grants_access(self):
        for owners, limits in (("owners", "limits"), ("dirs", "quotas")):
            with self.subTest(owners=owners):
                raw = {owners: {"AliceLab": "Alice"}, limits: {"Alice": 12}, "extra": {"v": 1}}
                state.save_json(self.path, raw)
                self.assertEqual(disk.settings(), {"owners": raw[owners], "limits": raw[limits]})
                self.assertEqual(disk.member_dirs("alice", "shared01").allowed, ())
                self.bind("AliceLab", ["Old"])
                bound = self.read()["storage"]
                disk.set_limit("Alice", 20)
                disk.set_owner("AliceLab", "Bob")
                raw[owners]["AliceLab"] = "Bob"
                raw[limits]["Alice"] = 20
                self.assertEqual(self.read(), dict(raw, storage=bound))
                settings = disk.settings(domain_id="shared01")
                self.assertEqual(disk.owner_of("AliceLab", settings["owners"], []), "Bob")
                self.assertEqual(disk.owner_of("Old", settings["owners"], []), "Alice")
                self.assertEqual(disk.member_dirs("alice", "shared01").allowed, ("AliceLab", "Old"))

    def test_reuse_409_and_stale_generation(self):
        self.bind("AliceLab", ["AliceOld"])
        self.bind("OtherLab", domain="shared02")
        old = self.read()
        users.remove("alice", "boss")
        refs = users.residual_references(" ALICE ")
        self.assertEqual(len(refs), 2)
        status, _, raw = fixtures.memory_request("/api/users/add", self.token, body={"name": "ALICE", "person": "Alice"})
        self.assertEqual(status, 409)
        for label in ("shared01", "shared02", "AliceLab", "AliceOld", "OtherLab", "解绑"):
            self.assertIn(label, json.loads(raw)["error"])
        self.bind(None, account="ALICE")
        self.bind(None, domain="shared02")
        users.add("Alice", "user", "boss", t=100, person="Alice")
        state.save_json(self.path, old)
        disk.set_owner("AliceLab", "Alice")
        with self.assertRaisesRegex(ValueError, "代次.*重新确认"):
            disk.member_dirs("alice", "shared01")
        self.assertNotIn("AliceOld", disk.settings(domain_id="shared01")["owners"])
        self.bind("NewLab")
        self.assertEqual(disk.member_dirs("alice", "shared01").allowed, ("NewLab",))

    @unittest.skipUnless(hasattr(os, "getuid"), "本机账号检查依赖系统用户标识")
    def test_cli_reuse(self):
        self.bind("AliceLab", ["AliceOld"])
        users.remove("alice", "boss")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.cmd_user(["add", "alice", "--person", "Alice"]), 3)
        for label in ("shared01", "AliceLab", "AliceOld", "解绑"):
            self.assertIn(label, err.getvalue())

    def test_missing_uid_and_manual_collision(self):
        self.bind("AliceLab")
        raw = self.read()
        members = raw["storage"]["shared01"]["members"]
        del members["alice"]["uid"]
        state.save_json(self.path, raw)
        with self.assertRaisesRegex(ValueError, "代次"):
            disk.member_dirs("alice", "shared01")
        members["bob"] = {"primary": "BobLab", "aliases": ["ALICELAB"]}
        state.save_json(self.path, raw)
        with self.assertRaisesRegex(ValueError, "重复"):
            disk.member_dirs("alice", "shared01")

    def test_legacy_account_and_missing_domain(self):
        with users._edit() as data:
            del data["users"]["alice"]["uid"]
        self.assertEqual(disk.member_dirs("alice", "shared01").source, "new")
        self.assertNotIn("uid", users._read()["users"]["alice"])
        self.bind("AliceLab")
        users.reset("alice", "boss")
        self.assertEqual(disk.member_dirs("alice", "shared01").allowed, ("AliceLab",))
        state.write_atomic(config.hosts_file(), "")
        self.assertIn("shared01", users.residual_references("alice")[0])
        self.bind(None)
        self.assertEqual(users.residual_references("alice"), [])
        with self.assertRaisesRegex(ValueError, "未定义"):
            self.bind("Missing")

    def test_admin_and_lease(self):
        for token in (fixtures.make_token("alice", "user", ("read",)), fixtures.make_token(scopes=("read",))):
            with self.assertRaises(users.Denied):
                disk.set_member_dirs("alice", "shared01", "AliceLab", who=self.ident(token))
        with self.assertRaisesRegex(ValueError, "已有账号"):
            self.bind("Old", account="missing")
        lease.set_marker(False, "备用")
        with self.assertRaises(config.ConfigError):
            self.bind("AliceLab")
        self.assertFalse(self.path.exists())

    def test_corruption(self):
        state.write_atomic(self.path, "{")
        with self.assertRaises(ValueError):
            disk.member_dirs("alice", "shared01")
        with self.assertRaises(ValueError):
            disk.set_owner("AliceLab", "Alice")
        with self.assertRaises(config.ConfigError):
            users.residual_references("alice")
        self.assertEqual(self.path.read_text(), "{")
