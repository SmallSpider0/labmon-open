"""公共独立机首次开放、权重来源和撤权的配置回归。"""
from unittest import mock

from labmon import api, config as CF, exthost as EH, overview as OV, serve, users as U
from tests.fixtures import isolated
from tests.sizes import SmallTest
from tests.test_public_standalone_weights import _seed_env


class SharedHostConfigTest(SmallTest):
    def setUp(self):
        self.root = isolated(self, lan="off")
        self.boss, self.alice, self.bob = _seed_env(self.root)
        self.enterContext(mock.patch.object(OV, "sync_sched_now"))
        self.enterContext(mock.patch.object(OV, "push_host_sched", return_value=(True, None)))

    def test_quiet_offline_config_and_cli(self):
        from labmon import __main__ as cli

        self.assertFalse(CF.host_defaults(self.host())["quiet_offline"])
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults(dict(self.host(), quiet_offline="false"))
        with self.assertRaises(CF.ConfigError):
            CF._merge_host(self.host(), {"quiet_offline": True})
        for attrs in (dict(platform_kind="scm"), dict(standalone=False, share="pool")):
            self.assertFalse(CF.host_quiet_offline(dict(self.host(), quiet_offline=True, **attrs)))
        with mock.patch.object(cli, "_call", return_value={}) as call, mock.patch("builtins.print") as output:
            for args, expected in ((["add", "desk", "--transport", "agent", "--quiet-offline"], True),
                                   (["edit", "desk", "--no-quiet-offline"], False),
                                   (["edit", "desk", "--quiet-offline"], True),
                                   (["edit", "desk", "--label", "Desk"], None)):
                self.assertEqual(cli.cmd_host(args), 0)
                self.assertIs(call.call_args.args[2].get("quiet_offline"), expected)
            call.return_value = {"hosts": [{"id": "desk", "quiet_offline": True}]}
            self.assertEqual(cli.cmd_host(["ls"]), 0)
            self.assertIn("离线静默", str(output.call_args_list))

    def test_quiet_offline_host_routes(self):
        handler = object.__new__(serve.Handler)
        handler.server = mock.Mock(entry="lan")
        handler._req_base_url = lambda: None
        handler._json = mock.Mock()
        self.enterContext(mock.patch.object(serve, "log"))

        def request(method, path, data, status, user="alice"):
            who = getattr(self, user)
            route = handler._matched_route = serve.route_of(method, path)
            self.assertEqual((route.scope, route.own), ("project", "ext_host"))
            handler._body = lambda: data
            handler._json.reset_mock()
            try:
                handler._own(route, path, who)
            except U.Denied as exc:
                self.assertEqual(exc.code, status)
                return
            if method == "POST":
                handler._api(path[5:], who)
            else:
                getattr(handler, route.handler)(path, who)
            code, raw = handler._json.call_args.args
            self.assertEqual(code, status, (method, path, user))
            return raw

        base = "/api/hosts"
        path = base + "/portable"
        body = {"id": "portable", "transport": "agent", "quiet_offline": True}
        request("POST", base, dict(body, quiet_offline=1), 400)
        request("POST", base, dict(body, platform_kind="scm"), 400)
        self.assertTrue(request("POST", base, body, 201)["host"]["quiet_offline"])
        self.assertTrue(next(h for h in CF.user_hosts() if h["id"] == "portable")["quiet_offline"])
        for who in ("bob", "boss"):
            request("PATCH", path, {"quiet_offline": False}, 403, who)
        request("PATCH", base + "/srv-pool", {"quiet_offline": True}, 409, "boss")
        public = base + "/pub-sa"
        with mock.patch.object(EH, "validate_target", side_effect=AssertionError):
            self.assertTrue(request("PATCH", public, {"quiet_offline": True}, 200, "boss")["host"]["quiet_offline"])
        for val in ("true", "", None, 0):
            request("PATCH", path, {"quiet_offline": val}, 400)
        self.assertTrue(request("PATCH", path, {"label": "Portable"}, 200)["host"]["quiet_offline"])
        rows = api.hosts(self.alice)["hosts"]
        self.assertTrue(next(h for h in rows if h["id"] == "portable")["quiet_offline"])
        self.assertFalse(request("PATCH", path, {"quiet_offline": False}, 200)["host"]["quiet_offline"])
        self.assertTrue(request("PATCH", base + "/external/portable", {"quiet_offline": True}, 200)["host"]["quiet_offline"])

    def host(self):
        return next(h for h in CF.user_hosts() if h["id"] == "pub-sa")

    def change(self, **fields):
        return EH.edit_external("pub-sa", fields, self.boss, entry_kind="lan")["host"]

    def test_add_and_first_assignment(self):
        entry = {"id": "new-node", "transport": "agent", "users": ["*"]}
        added = EH.add_external(entry, self.boss, entry_kind="lan")["host"]
        self.assertEqual(added["weight_pool"], "p1")
        self.assertEqual(added["member_weights"], {"alice": 2, "bob": 0.5})
        self.change(label="节点")
        self.assertNotIn("weight_pool", self.host())
        preview = next(h for h in api.hosts(self.boss)["hosts"] if h["id"] == "pub-sa")
        self.assertEqual(preview["default_weight_pool"], "p1")
        self.assertTrue(preview["can_share"])
        CF.set_host_users("alice", ["pub-sa"], "boss")
        pick = next(h for h in U.listing()["hosts"] if h["id"] == "pub-sa")
        self.assertTrue(pick["standalone"])
        handler = mock.Mock()
        body = {"name": "alice", "hosts": [], "keep_standalone": True}
        serve.Handler._api_users_hosts(handler, "", body, self.boss)
        self.assertEqual(handler._json.call_args.args[0], 200)
        self.assertEqual(CF.host_users(self.host()), ["alice"])
        self.assertEqual(self.host()["weight_pool"], "p1")
        self.assertEqual(CF.host_member_weights(self.host(), CF.pools()), {"alice": 2})

    def test_primary_pool_and_no_pool(self):
        self.assertEqual(CF.default_weight_pool(self.host(), {"east": {}, CF.POOL: {}}), CF.POOL)
        self.assertIsNone(CF.default_weight_pool(self.host(), {}))
        CF.remove_pool("p1", by="boss")
        self.assertIsNone(self.change(users=["*"])["weight_pool"])

    def test_revoke_preserves_connection_and_local_choice(self):
        original = self.host()
        with mock.patch.object(EH, "validate_target", side_effect=AssertionError("共享操作不修改连接")):
            self.assertEqual(self.change(users=["alice"])["weight_pool"], "p1")
        self.change(weight_pool=None, member_weights={"alice": 4})
        self.assertEqual(self.change(label="新名称")["member_weights"], {"alice": 4})
        self.change(users=[])
        self.assertFalse(CF.host_users(self.host()))
        for field in ("ssh", "worker_home", "data_root", "platform_kind", "share"):
            self.assertEqual(self.host()[field], original[field])
        self.assertEqual(self.change(users=["alice"])["member_weights"], {"alice": 4})
        self.change(weight_pool=None, member_weights={})
        self.change(users=[])
        self.change(label="恢复共享")
        self.assertIsNone(self.change(users=["*"])["weight_pool"])
        self.assertEqual(CF.host_member_weights(self.host(), CF.pools()), {})

    def test_existing_empty_table_is_local(self):
        with CF.hosts_file().open("a", encoding="utf-8") as f:
            f.write("member_weights = {}\n")
        row = next(h for h in api.hosts(self.boss)["hosts"] if h["id"] == "pub-sa")
        self.assertIsNone(row["default_weight_pool"])
        self.assertIsNone(self.change(users=["*"])["weight_pool"])

    def test_explicit_local_and_existing_weights(self):
        CF.edit_host("pub-sa", {"member_weights": {"alice": 7}}, "预设本机权重")
        self.assertEqual(self.change(users=["*"])["member_weights"], {"alice": 7})
        self.assertNotIn("weight_pool", self.host())
        for i, extra in enumerate(({"weight_pool": None}, {"member_weights": {}}, {"member_weights": {"alice": 3}})):
            added = EH.add_external({"id": f"extra-{i}", "transport": "agent", "users": ["*"], **extra},
                                    self.boss, entry_kind="lan")["host"]
            self.assertIsNone(added["weight_pool"])
            self.assertEqual(added["member_weights"], extra.get("member_weights", {}))
