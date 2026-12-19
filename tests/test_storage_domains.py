"""命名存储域的配置、快照、写回与成员可见范围。"""
import json
import tomllib
from unittest.mock import patch

from labmon import caps, config, disk, ephemeral, overview, pool, projects, serve, state, storage, users
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


DOMAINS = """
[storage.shared01]
root = "/data//shared/./"
worker_home = "/data/shared/meta/"
[storage.archive]
root = "/data/archive"
"""
HOSTS = """
[[hosts]]
id = "gpu01"
ssh = "gpu01"
platform_kind = "scm"
storage = "shared01"
read_storage = ["archive"]
users = ["alice"]
[[hosts]]
id = "gpu02"
ssh = "gpu02"
platform_kind = "scm"
storage = "shared01"
"""
POOL = """
[pools.compute]
hosts = ["gpu01", "gpu02"]
members = ["alice"]
"""
PROJECT = 'id = "demo"\n[[hosts]]\nid = "gpu01"\n'


class StorageConfigTest(SmallTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        self.path = config.hosts_file()

    def load(self, text, project=PROJECT):
        state.write_atomic(self.path, text)
        return config.load(self.tmp / "monitor.toml", text=project, owner="alice")["hosts"][0]

    def test_named_hosts(self):
        h = self.load(DOMAINS + HOSTS + POOL)
        a, b = config.all_hosts()
        self.assertEqual(config.pools()["compute"]["worker_home"], "/data/shared/meta")
        raw = tomllib.loads(DOMAINS + HOSTS + POOL)
        self.assertEqual(config.pools(raw), config.pools())
        self.assertEqual(storage.host_storage(raw["hosts"][0], raw), storage.host_storage(a))
        self.assertNotIn("data_root", raw["hosts"][0])
        for item in (h, a, b, config.host_defaults(h), config.host_defaults(raw["hosts"][0])):
            self.assertFalse(item["standalone"])
            self.assertEqual(item["data_root"], "/data/shared")
            self.assertEqual(item["worker_home"], "/data/shared/meta")
            env = caps.host_env(item)
            self.assertEqual(env["LABMON_DATA_ROOT"], "/data/shared")
            self.assertEqual(env["LABMON_SHARED_ROOT"], "/data/shared")
            self.assertEqual(env["LABMON_PUBLIC_ROOT"], "/data/shared")
        self.assertEqual(h["shared"], ["/data/shared", "/data/archive"])
        self.assertEqual(json.loads(caps.host_env(h)["LABMON_SHARED_MOUNTS"]), h["shared"])
        self.assertEqual(b["shared"], ["/data/shared"])
        self.assertEqual(disk.shared_root_for(h, "/data/archive/set"), "/data/archive")
        self.assertEqual(disk.shared_root_for(h), "/data/shared")

    def test_defaults_and_duplicates(self):
        h = self.load(DOMAINS + HOSTS.split('read_storage')[0] +
                      'read_storage = ["shared01", "archive", "archive"]\nlocal_dir = "/data/shared2"\n')
        self.assertEqual(h["shared"], ["/data/shared", "/data/archive"])
        self.assertEqual(h["read_storage"], ["archive"])
        h = self.load(DOMAINS + '[[hosts]]\nid = "gpu01"\nstorage = "archive"\n')
        self.assertEqual(h["worker_home"], "/data/archive/labmon")
        self.assertEqual(config.pool_home(), h["worker_home"])

    def test_bad_host_fields(self):
        base = DOMAINS + '[[hosts]]\nid = "gpu01"\n'
        for extra, reason in (
            ('data_root = "/data/shared"', "data_root"),
            ("standalone = true", "standalone"),
            ('read_storage = ["absent"]', "未定义.*absent"),
            ('read_storage = "archive"', "read_storage.*列表"),
            ('worker_home = "/data/other"', "worker_home"),
            ('local_dir = "/data/shared"', "local_dir"),
            ('local_dir = "/data/shared/tmp"', "local_dir"),
            ('local_dir = "//data/shared/tmp"', "local_dir"),
            ('read_storage = ["archive"]\nlocal_dir = "/data/archive/tmp"', "local_dir"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(config.ConfigError, reason):
                self.load(base + 'storage = "shared01"\n' + extra)
        with self.assertRaisesRegex(config.ConfigError, "未定义.*absent"):
            self.load(base + 'storage = "absent"')

    def test_unknown_domain_without_table(self):
        with self.assertRaisesRegex(config.ConfigError, "未定义.*shared01"):
            self.load(HOSTS)
        with self.assertRaisesRegex(config.ConfigError, "read_storage"):
            self.load(DOMAINS + '[[hosts]]\nid = "gpu01"\nread_storage = ["archive"]')
        with self.assertRaisesRegex(config.ConfigError, "local_dir"):
            self.load(DOMAINS + HOSTS + 'local_dir = "/data/shared/tmp"')

    def test_bad_domains_even_when_unused(self):
        for text, reason in (
            ("[storage.shared01]", "root"),
            ('[storage."bad id"]\nroot="/data/shared"', "存储域.*[iI][dD]"),
            ('[storage.shared01]\nroot="/data/shared"\nworker_home="../meta"', "worker_home"),
            ('storage = "shared01"', "表"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(config.ConfigError, reason):
                self.load(text)
        for path in ("", "/", "/etc", "/usr", "/var", "/bin", "/sbin", "/proc", "/sys",
                     "/data/../etc", "/data/../shared", "relative", "//etc", "/dev", "/data/.ssh"):
            with self.subTest(path=path), self.assertRaisesRegex(config.ConfigError, "root"):
                self.load(f'[storage.shared01]\nroot = "{path}"')

    def test_pool_domains_even_with_same_home(self):
        text = DOMAINS + '\nworker_home = "/data/shared/meta"\n' + HOSTS.rsplit('"shared01"', 1)[0] + '"archive"\n' + POOL
        for read in (lambda: self.load(text), lambda: config.pools(tomllib.loads(text)),
                     lambda: config._check_hosts_toml(text)):
            with self.assertRaisesRegex(config.ConfigError, "compute.*存储域"):
                read()

    def test_writeback_and_project_override(self):
        text = DOMAINS + HOSTS + 'future_key = "保留"\n' + POOL
        self.load(text)
        for updates in ({"data_root": "/data/bad"}, {"storage": "archive"}, {"worker_home": "/data/conflict"}):
            with self.assertRaises(config.ConfigError):
                config.edit_host("gpu02", updates, "测试")
            self.assertEqual(self.path.read_text(encoding="utf-8"), text)
        config.edit_host("gpu02", {"label": "测试机"}, "测试")
        second = tomllib.loads(self.path.read_text(encoding="utf-8"))["hosts"][1]
        self.assertEqual(second["future_key"], "保留")
        self.assertEqual(second["storage"], "shared01")
        self.assertNotIn("data_root", second)
        for override in ('data_root = "/data/bad"', 'worker_home = "/data/bad"', 'local_dir = "/data/archive/foo"'):
            with self.assertRaises(config.ConfigError):
                self.load(text, PROJECT + override)


class StorageProjectionTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        fixtures.add_account("admin01", "admin")
        fixtures.add_account("alice", "user")
        state.write_atomic(config.hosts_file(), DOMAINS + HOSTS)
        self.who = users.Ident("alice", "user", frozenset({"read"}), "token", "")

    def test_hot_reload(self):
        projects.put_config("demo", PROJECT, owner="alice")
        p = serve.Project("demo")
        original = p.cfg
        with patch.object(serve, "log") as log:
            state.write_atomic(config.hosts_file(), DOMAINS + HOSTS + 'data_root = "/data/bad"\n')
            p._reload()
            self.assertIs(p.cfg, original)
            self.assertIn("沿用旧配置", log.call_args.args[0])
            state.write_atomic(config.hosts_file(), DOMAINS.replace("/data//shared", "/data/new") + HOSTS)
            p._reload()
        self.assertEqual(p.cfg["hosts"][0]["data_root"], "/data/new")

    def test_real_projection(self):
        h, = config.load(self.tmp / "monitor.toml", text=PROJECT, owner="alice")["hosts"]
        entry = overview._host_entry(h, None, None, False, None, self.tmp, 1790000000)
        self.assertEqual(storage.storage_domain_id(h), "shared01")
        snap = {"hosts": [entry], "projects": []}
        visible, = users.view(self.who, snap, lite=True)["hosts"]
        for item in (h, entry, visible):
            self.assertEqual(storage.host_storage(item), storage.host_storage(h))
            self.assertEqual(storage.storage_domain_id(item), "shared01")
            self.assertEqual(storage.storage_root(item), "/data/shared")
            self.assertEqual(storage.public_root(item), "/data/shared")
            self.assertEqual(storage.shared_roots(item), ["/data/shared", "/data/archive"])
            self.assertEqual(caps.host_env(item), caps.host_env(h))
            self.assertEqual(caps.host_env(item)["LABMON_PUBLIC_ROOT"], "/data/shared")
        self.assertNotIn("worker_home", visible)
        self.assertNotIn("ssh", visible)

    def test_hidden_and_old_lane(self):
        status = fixtures.fake_status(host="gpu01", disk={"root": "/data/shared"})
        status["info"]["disk"] = [{"path": "/data/shared", "kind": "shared"}]
        status["info"]["press"]["nfs"] = {"path": "/data/shared"}
        entries = [fixtures.host_entry(h, status if h["id"] == "gpu01" else None) for h in config.all_hosts()]
        snap = {"hosts": entries, "projects": []}
        other = users.Ident("bob", "user", frozenset({"read"}), "token", "")
        self.assertEqual(users.view(other, snap)["hosts"], [])
        projects.put_config("demo", PROJECT, owner="alice")
        snap["projects"] = [{"id": "demo", "lanes": [{"host": "gpu01"}]}]
        snap["regs"] = [{"host": "gpu01", "home": entries[0]["worker_home"], "queues": []}]
        config.edit_host("gpu01", {"users": []}, "测试撤销授权")
        projected = users.view(self.who, snap)
        self.assertNotIn("home", projected["regs"][0])
        row, = projected["hosts"]
        self.assertNotIn("/data/", json.dumps(row))
        self.assertNotIn("shared01", json.dumps(row))
        self.assertEqual(entries[0]["data_root"], "/data/shared")
        self.assertEqual(entries[0]["caps"]["home"][1], "/data/shared/meta")
        self.assertEqual(entries[0]["status"]["disk"]["root"], "/data/shared")

    def test_pool_member_and_template(self):
        text = DOMAINS + HOSTS + POOL + '\n[[fleet.servers]]\nid = "gpu03"\nssh = "gpu03"\nholder = "bob"\n'
        state.write_atomic(config.hosts_file(), text)
        hosts = config.all_hosts()
        snap = {"hosts": [fixtures.host_entry(h) for h in hosts]}
        rows = users.view(self.who, snap)["hosts"]
        self.assertEqual([r["storage_id"] for r in rows], ["shared01", "shared01"])
        server = {"id": "gpu03", "ssh": "gpu03", "holder": "bob"}
        for h in (config.guest_host(server, hosts), config.member_host(server, hosts, "bob")):
            self.assertEqual(storage.host_storage(h), storage.host_storage(hosts[0]))
        with patch("labmon.lease.primary", return_value=True):
            pool.promote_fleet_server("gpu03", confirmed=True, by="alice", snap=snap)
        saved = tomllib.loads(config.hosts_file().read_text(encoding="utf-8"))["hosts"][-1]
        self.assertEqual(saved["storage"], "shared01")
        self.assertEqual(saved["read_storage"], ["archive"])
        self.assertFalse(saved.keys() & {"worker_home", "data_root", "shared"})

    def test_colab_storage_is_usage(self):
        volumes = [{"path": "/data/cloud", "kind": "cloud", "total_gb": 10, "avail_gb": 7}]
        h = ephemeral._agent_host_cfg(dict(host_id="colab-demo", project="demo", storage=volumes, started_at=1790000000))
        self.assertEqual(h["storage"], volumes)
        self.assertIsNone(storage.storage_domain_id(h))
        self.assertEqual(storage.shared_roots(h), [])
        self.assertNotIn("LABMON_SHARED_ROOT", caps.host_env(h))
        self.assertEqual(storage.public_root(h), "")
        self.assertNotIn("LABMON_PUBLIC_ROOT", caps.host_env(h))

    def test_missing_standalone_root_does_not_publish_worker_default(self):
        state.write_atomic(config.hosts_file(), '[[hosts]]\nid = "workstation01"\nstandalone = true\n'
                           'transport = "agent"\nusers = ["alice"]\n')
        h, = config.all_hosts()
        entry = fixtures.host_entry(h)
        visible, = users.view(self.who, {"hosts": [entry]})["hosts"]
        for item in (h, entry, visible):
            env = caps.host_env(item)
            self.assertTrue(env["LABMON_DATA_ROOT"])
            self.assertEqual(env["LABMON_PUBLIC_ROOT"], "")
            self.assertNotIn("LABMON_SHARED_ROOT", env)

    def test_legacy(self):
        for extra, root, mounts in (
            ('shared = ["/data"]', "/data", ["/data"]),
            ('shared = ["/data", "/data/shared"]', "/data/shared", ["/data", "/data/shared"]),
            ("standalone = true", "/data/shared/sub", []),
            ('standalone = true\nowner = "alice"', "/data/shared/sub", []),
        ):
            text = '[[hosts]]\nid = "gpu01"\nssh = "gpu01"\ndata_root = "/data/shared/sub"\nusers = ["alice"]\n' + extra
            state.write_atomic(config.hosts_file(), text)
            h, = config.load(self.tmp / "monitor.toml", text=PROJECT, owner="alice")["hosts"]
            e = fixtures.host_entry(h)
            v, = users.view(self.who, {"hosts": [e]})["hosts"]
            for item in (h, e, v):
                self.assertIsNone(storage.storage_domain_id(item))
                self.assertEqual(storage.storage_root(item), "/data/shared/sub")
                self.assertEqual(storage.public_root(item), root)
                self.assertEqual(caps.host_env(item)["LABMON_PUBLIC_ROOT"], root)
                self.assertEqual(storage.shared_roots(item), mounts)
                self.assertEqual(caps.host_env(item).get("LABMON_SHARED_ROOT"), root if mounts else None)
