"""账号、显式人员绑定与资源授权的离线回归。"""
import json
import subprocess
from pathlib import Path
from unittest import mock

from labmon import api, colabpool as CLP, config as C, exthost as EH, fleet as F, fleetboot as FB
from labmon import overview as O, platform, pool, projects as PJ, records as RC, store as DB, users as U
from labmon.state import save_json, state_dir
from tests import fixtures
from tests.sizes import SmallTest
from tests.test_public_standalone_weights import _ident, _seed_env


class AccountReuseTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, primary=True)
        self.token = fixtures.make_token()
        fixtures.add_account("Alice", "user")
        U.remove("alice", "boss")

    def blocked(self, *resources):
        with self.assertRaises(U.Denied) as ctx:
            U.add(" aLiCe ", "user", "boss", person="Alice")
        self.assertEqual(ctx.exception.code, 409)
        for text in (*resources, "请先清理历史残留引用后再新建账号"):
            self.assertIn(text, ctx.exception.msg)
        self.assertIsNone(U.account("alice"))

    def test_raw_grants_and_weights(self):
        path = C.hosts_file()
        for table, field, resource in (
            ('[[hosts]]\nid="demo"', 'owner=" ALICE "', "主机 demo"),
            ('[[hosts]]\nid="demo"', 'users=["*", " ALICE "]', "主机 demo"),
            ('[[hosts]]\nid="demo"', 'member_weights." ALICE "=3', "主机 demo"),
            ('[pools.shared]', 'members=["*", " ALICE "]', "共有池 shared"),
            ('[pools.shared]', 'member_weights={" ALICE "=2}', "共有池 shared"),
        ):
            with self.subTest(field=field):
                src = table + "\n" + field
                path.write_text(src, encoding="utf-8")
                self.blocked(resource)
                self.assertEqual(path.read_text(encoding="utf-8"), src)
        path.write_text('[pools.shared]\nmembers=["*"]\nmember_weights={bob=2}', encoding="utf-8")
        U.add("alice", "user", "boss", person="Alice")

    def test_project_owners_and_archive(self):
        for pid in ("current", "history"):
            PJ.put_config(pid, f'id = "{pid}"\n', owner=" ALICE ")
        PJ._save({"history": {"t": 1}})
        self.assertNotIn("history", PJ.project_ids())
        self.blocked("项目 current", "项目 history")
        PJ.set_owner("current", None, "boss")
        self.blocked("项目 history")
        PJ.set_owner("history", None, "boss")
        U.add("alice", "user", "boss", person="Alice")

    def test_colab_owner_member_and_pending_invite(self):
        pid = CLP.ensure_pool("boss")["pool_id"]
        with DB.colab_write_tx("模拟遗留邀请") as conn:
            conn.execute("INSERT INTO colab_pool_invites VALUES ('demo', ?, ' ALICE ', 'boss', 1)", (pid,))
        self.blocked("Colab 池 " + pid, "邀请")
        CLP.withdraw_invite(pid, "demo", who="boss")
        with DB.colab_write_tx("模拟遗留成员") as conn:
            conn.execute("INSERT INTO colab_pool_members(pool_id,user,role,added_at,added_by) "
                         "VALUES (?, ' ALICE ', 'member', 1, 'boss')", (pid,))
        self.blocked("Colab 池 " + pid, "成员")
        with DB.colab_write_tx("仅保留池主引用") as conn:
            conn.execute("DELETE FROM colab_pool_members WHERE pool_id=?", (pid,))
            conn.execute("UPDATE colab_pools SET owner=' ALICE ' WHERE pool_id=?", (pid,))
        self.blocked("Colab 池 " + pid, "池主")
        with DB.colab_write_tx("清理遗留池") as conn:
            conn.execute("DELETE FROM colab_pools WHERE pool_id=?", (pid,))
        U.add("alice", "user", "boss", person="Alice")

    def test_remove_releases_only_target_reservations(self):
        U.add("Alice", "user", "boss", person="Alice")
        for name in ("alice", "boss"):
            token = RC.reserve_session_notify(name, "demo")
            self.addCleanup(RC.release_session_notify, token)
        with self.assertRaises(U.Denied):
            U.remove("ALICE", "Alice")
        self.assertEqual(RC.session_notify_usage("ALICE")["used"], 1)
        U.remove("ALICE", "boss")
        U.add("alice", "user", "boss", person="Alice")
        self.assertEqual(RC.session_notify_usage("alice")["used"], 0)
        self.assertEqual(RC.session_notify_usage("boss")["used"], 1)
        token = RC.reserve_session_notify("alice", "demo")
        self.addCleanup(RC.release_session_notify, token)

    def test_web_conflict(self):
        C.hosts_file().write_text('[[hosts]]\nid="demo"\nusers=["Alice"]', encoding="utf-8")
        status, _, raw = fixtures.memory_request("/api/users/add", self.token, body={"name": "ALICE", "person": "Alice"})
        self.assertEqual(status, 409)
        self.assertIn("主机 demo", json.loads(raw)["error"])
        self.assertNotIn("code", json.loads(raw))
        self.assertIsNone(U.account("Alice"))
        C.hosts_file().write_text('[[hosts]]\nid="demo"\nusers=[]', encoding="utf-8")
        status, _, raw = fixtures.memory_request("/api/users/add", self.token, body={"name": "ALICE", "person": "Alice"})
        self.assertEqual(status, 200)
        self.assertIn("code", json.loads(raw))


class AccountIdentityTest(SmallTest):
    def setUp(self):
        self.root = fixtures.isolated(self, lan="off")
        self.path = C.hosts_file()

    def test_check_residuals_before_database_exists(self):
        self.assertFalse(DB.db_path().exists())
        self.assertEqual(U.residual_references("alice"), [])
        save_json(PJ.root() / "history" / "meta.json", {"owner": " Alice "})
        self.assertEqual(U.residual_references(" ALICE "), ["项目 history"])
        self.assertFalse(DB.db_path().exists())

    def test_resolve_accounts(self):
        accounts = {"Alice": {"fleet_person": "Bob"}, "Carol": {"role": "admin"}}
        self.assertEqual(U.resolve_accounts([" Carol ", "alice", "ALICE", "bob", "BOB", "*"],
                                            owner="carol", users_map=accounts), (["Carol", "Alice"], ["bob", "*"]))
        self.assertEqual(U.resolve_accounts(["alice", " * "], allow_all=True, users_map=accounts), (["*"], []))
        fixtures.add_account("boss", "admin")
        fixtures.add_account("Alice", "user", person="Bob")
        self.assertEqual(EH._norm_users_field(" alice，BOSS, ALICE", "boss"), ["boss", "Alice"])
        with self.assertRaisesRegex(U.Denied, "不存在"):
            EH._norm_users_field(["Bob"], "boss")

    def test_remove_toml_and_owner(self):
        _seed_env(self.root)
        meta = PJ.cfg_file("p-alice").parent / "meta.json"
        save_json(meta, {"owner": " ALICE "})
        self.assertEqual(U.owner_of("p-alice"), "alice")
        self.path.write_text("""
[[ hosts ]] # 自用
"id" = "demo"
ssh = "node.example"
"users" = [" Alice ", "bob", "unknown"]
[ hosts . "member_weights" ]
ALICE = 3
Unknown = 2
[ pools . demo ]
hosts = ["demo"]
members = ["ALICE", "unknown"]
[ pools . 'demo' . member_weights ]
alice = 3
Unknown = 4
[pools."other"]
members = ["*", "alice"]
member_weights = { ALICE = 3 }
[[ "hosts" ]]
id = "shared"
users = ["*", "alice"]
""", encoding="utf-8")
        U.remove("ALICE", "boss")
        data = C._read_toml(self.path)
        host, shared = data["hosts"]
        self.assertEqual(host["users"], ["bob", "unknown"])
        self.assertEqual(host["member_weights"], {"Unknown": 2})
        self.assertEqual(shared["users"], ["*"])
        self.assertEqual(data["pools"]["demo"], {"hosts": ["demo"], "members": ["unknown"], "member_weights": {"Unknown": 4}})
        self.assertEqual(data["pools"]["other"], {"members": ["*"]})
        self.assertIsNone(PJ.owner("p-alice"))

    def test_uneditable_references_block_removal(self):
        _seed_env(self.root)
        for text in ('hosts = [{id="demo", users=["alice"]}]', 'pools.demo.members = ["alice"]',
                     '[[hosts]]\nid="demo"\nmember_weights.alice = 3'):
            with self.subTest(text=text):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(C.ConfigError, "无法"):
                    U.remove("alice", "boss")
                self.assertIsNotNone(U.account("alice"))
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_private_host_failure_can_retry(self):
        _seed_env(self.root)
        self.path.write_text('[[ hosts ]]\nid="mine"\ntransport="agent"\nowner="Alice"\n', encoding="utf-8")
        with mock.patch.object(EH.AG, "clear_host", side_effect=OSError("模拟无法写入")):
            with self.assertRaisesRegex(C.ConfigError, "mine.*资源清理失败"):
                U.remove("alice", "boss")
        self.assertIsNotNone(U.account("alice"))
        self.assertEqual(C.user_hosts()[0]["id"], "mine")
        U.remove("alice", "boss")
        self.assertFalse(C.user_hosts())

    def test_private_host_config_and_token_must_be_removed(self):
        _seed_env(self.root)
        self.path.write_text('[[hosts]]\nid="mine"\ntransport="agent"\nowner="alice"\n', encoding="utf-8")
        with mock.patch.object(EH.AG, "revoke_token", side_effect=OSError("模拟吊销失败")):
            with self.assertRaisesRegex(C.ConfigError, "mine.*资源清理失败"):
                U.remove("alice", "boss")
        self.assertIsNotNone(U.account("alice"))
        with mock.patch.object(C, "write_atomic", side_effect=OSError("模拟配置只读")):
            with self.assertRaisesRegex(OSError, "配置只读"):
                U.remove("alice", "boss")
        self.assertIsNotNone(U.account("alice"))
        self.assertEqual(C.user_hosts()[0]["owner"], "alice")
        U.remove("alice", "boss")
        self.assertFalse(C.user_hosts())

    def test_private_host_without_socket_still_drops_known_hosts(self):
        _seed_env(self.root)
        self.path.write_text('[[hosts]]\nid="mine"\nssh="node.example"\nowner="alice"\n', encoding="utf-8")
        kh = EH.lan.ext_known_hosts("mine")
        kh.parent.mkdir()
        kh.touch()
        with mock.patch.dict("os.environ", HOME=str(self.root)):
            U.remove("alice", "boss")
        self.assertFalse(kh.exists())
        self.assertFalse(C.user_hosts())

    def test_private_host_ssh_timeout_does_not_block_removal(self):
        _seed_env(self.root)
        self.path.write_text('[[hosts]]\nid="mine"\nssh="node.example"\nowner="alice"\n', encoding="utf-8")
        with mock.patch.dict("os.environ", HOME=str(self.root)), mock.patch.object(Path, "is_socket", return_value=True):
            ctl = Path(EH.lan.ctl_path("alice:mine").replace("%C", "demo"))
            ctl.parent.mkdir()
            ctl.touch()
            with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 10)), self.assertLogs("labmon.lan"):
                U.remove("alice", "boss")
        self.assertFalse(C.user_hosts())
        self.assertIsNone(U.account("alice"))

    def test_assignment_after_delete(self):
        _seed_env(self.root)
        name = U.account("ALICE")["name"]
        U.remove(name, "boss")
        with self.assertRaisesRegex(U.Denied, "没有账号"):
            C.set_host_users(name, ["pub-sa"], "boss")
        with self.assertRaisesRegex(U.Denied, "没有账号"):
            PJ.set_owner("p-bob", name, "boss")
        self.assertEqual(PJ.owner("p-bob"), "bob")
        self.assertFalse(C.host_users(C.user_hosts()[-1]))
        with self.assertRaisesRegex(U.Denied, "管理员"):
            C.set_host_users("BOSS", [], "boss")

    def test_effective_shares_and_dispatch(self):
        boss, _, _ = _seed_env(self.root)
        src = self.path.read_text(encoding="utf-8").replace('members = ["*"]', 'members = ["ALICE", "alice", "unknown"]')
        src = src.replace("bob = 0.5", "bob = 9, unknown = 7, boss = 2")
        self.path.write_text(src, encoding="utf-8")
        pm = C.pools()
        cfg = pm["p1"]
        shares = pool.pool_shares(cfg)
        self.assertEqual([(s["user"], s["pct"]) for s in shares], [("alice", 50.0), ("boss", 50.0)])
        expected = {F.share_key("Alice"): 2, F.share_key("Boss"): 2, F.share_key(F.legacy_person({})): 2}
        self.assertEqual(O._sched_person_weights([], pm, {}, None), expected)
        self.assertEqual(F.pool_person_weights({"unknown": 7}), {})
        _, send = O._to_worker([], 1, {}, pool_map=pm)
        self.assertEqual(send(C.host_defaults(C.user_hosts()[0]))["sched.json"]["person_weight"], expected)
        row = pool.tick([], [], 1, lan_ok=False)["pools"][0]
        self.assertEqual(row["total_w"], 4)
        self.assertEqual(row["member_weights"], {"alice": 2, "boss": 2})
        self.assertEqual(row["shares"], shares)
        manage = pool.manage_data(snap={}, who=boss)["pools"][0]
        self.assertIn("unknown", manage["members"])
        self.assertEqual(manage["member_weights"]["unknown"], 7)
        self.assertEqual(self.path.read_text(encoding="utf-8"), src)
        kept = C.save_pool("p1", hosts=["srv-pool"], members=["BOSS", "alice"])["pool"]
        self.assertEqual(kept["member_weights"], {"alice": 2, "unknown": 7, "boss": 2})
        cfg = C.save_pool("p1", hosts=["srv-pool"], members=["BOSS", "alice"], member_weights={})["pool"]
        self.assertEqual(cfg["members"], ["boss", "alice"])
        self.assertEqual({s["user"] for s in pool.pool_shares(cfg)}, {"boss", "alice"})

    def test_revoked_running_job_counts_usage_without_share(self):
        _, alice, _ = _seed_env(self.root)
        pm = C.pools()
        cfg = {**pm["p1"], "members": ["alice", "unknown"]}
        host = C.host_defaults(C.user_hosts()[0])
        entry = O._host_entry(host, None, None, False, None, self.root, 1, pool_map=pm)
        entry.update(worker_up=True, status={"info": {"gpus": [{"uuid": "card"}]},
                                           "running": [fixtures.running_job("train", "p-bob", gpus=["card"])]})
        data = pool.tick([entry], [], 1, pool_map={"p1": cfg})
        row = data["pools"][0]
        self.assertEqual(row["member_weights"], {"alice": 2})
        self.assertEqual(row["total_w"], 2)
        old = next(r for r in row["user_stats"] if r["user"] == "bob")
        self.assertEqual((old["running"], old["gpus"], old["deserved"]), (1, 1, 0))
        row["user_stats"].append({"user": "unknown", "name": "已删人员", "weight": 3})
        visible = pool.summary(data, alice, U.Access(set(), set(), set()), pool_map=pm)
        self.assertNotIn("已删人员", str(visible))

    def test_host_effective_members_and_snapshot(self):
        boss, _, _ = _seed_env(self.root, pub_extra='users = ["ALICE", "alice", "unknown"]\n'
                              'member_weights = { alice = 2, bob = 8, unknown = 4, boss = 3 }\n')
        h = C.host_defaults(C.user_hosts()[-1])
        pm = C.pools()
        for extra, expected, count in (({}, {"alice": 2, "boss": 3}, 1),
                                       ({"weight_pool": "p1"}, {"alice": 2}, 1),
                                       ({"users": ["*"]}, {"alice": 2, "bob": 8, "boss": 3}, 2),
                                       ({"users": []}, {"boss": 3}, 0)):
            cfg = {**h, **extra}
            entry = O._host_entry(cfg, None, None, False, None, self.root, 1, pool_map=pm)
            self.assertEqual(C.host_member_weights(cfg, pm), expected)
            self.assertEqual(C.host_member_weights(entry, pm), expected)
            self.assertNotIn("users", entry)
            board = pool.shared_board(cfg, entry, 1, pool_map=pm)
            self.assertEqual((board or {}).get("member_count", 0), count)
        row = next(x for x in api.hosts(boss)["hosts"] if x["id"] == "pub-sa")
        self.assertEqual(row["member_weights"], {"alice": 2, "boss": 3})
        personal = C.host_defaults({**h, "owner": "bob"})
        entry = O._host_entry(personal, None, None, False, None, self.root, 1)
        self.assertEqual((entry["shared_count"], C.host_kind(entry)), (1, C.host_kind(personal)))

    def test_person_binding_and_roster(self):
        fixtures.add_account("boss", "admin", person="Carol")
        fixtures.add_account("alice", "user", person="Bob")
        links = U.people_of()
        self.assertEqual(U.person_account(" BOB ", links), "alice")
        self.assertEqual(U.person_notify_accounts("bob"), ["alice"])
        state = C.member_manage_state({"id": "demo", "holder": "BOB"}, [], links=links)
        self.assertEqual(state["account"], "alice")
        self.assertEqual(U.person_account("carol", links), "boss")
        self.assertEqual(U.person_notify_accounts("Carol"), [])
        self.assertIsNone(U.person_account("Alice", links))
        self.assertIsNone(U.person_account("bob", {**links, "other": ("BOB", None)}))
        with self.assertRaisesRegex(platform.PlatformError, "已登记"):
            FB.set_person("BOB", roster_only=True)
        FB.set_person("Bob", note="已更新", roster_only=True)
        self.assertEqual(F.registered_people()["Bob"]["note"], "已更新")
        save_json(F.state_file("boot.json"), {"demo": {"holder": "BOB", "clone": {"image": "demo:v1"}}})
        people = FB.people({"servers": [{"id": "demo", "holder": "BOB"}]})
        self.assertEqual(people["Bob"]["slots"], ["demo"])
        self.assertNotIn("BOB", F.registered_people())

    def test_restore_and_copy(self):
        fixtures.add_account("boss", "admin")
        fixtures.add_account("Alice", "user")
        self.path.write_text('[[hosts]]\nid="demo"\nssh="node.example"\nplatform_job="train"\n'
                             'platform_holder="Alice"\nreturned="2026-01-01 00:00"\nusers=["alice","ghost","ALICE","boss"]\n',
                             encoding="utf-8")
        C.add_mine_host("first", "train", "first.example", 22, "pool", holder="Alice")
        self.assertEqual(C.user_hosts()[-1]["users"], ["Alice", "boss"])
        self.assertIn("ghost", C.user_hosts()[0]["users"])
        for node, name in (("node.example", "demo"), ("second.example", "copy")):
            C.add_mine_host(name, "train", node, 22, "pool", holder="ALICE")
            self.assertEqual(next(h["users"] for h in C.user_hosts() if h["id"] == name), ["Alice", "boss"])
        C.add_mine_host("new", "train", "third.example", 22, "pool", holder="Bob")
        self.assertNotIn("users", C.user_hosts()[-1])

    def test_queue_member_collision(self):
        _seed_env(self.root)
        with U._edit() as data:
            data["users"]["alice"]["fleet_person"] = "Carol"
            data["users"]["bob"]["fleet_person"] = "ALICE"
        items = [fixtures.waiting_job("train", "p-alice"), fixtures.waiting_job("test", "p-bob")]
        snap = {"pool": {"pools": [{"id": "p1", "queue": {"items": items}}]}}
        save_json(state_dir() / "snapshot.json", snap)
        for who in (_ident("alice"), _ident("boss", "admin")):
            token = fixtures.make_token(who.name, who.role, scopes=("read",))
            def rows(key):
                code, _, raw = fixtures.memory_get(f"/api/pool/p1/queue.json?member={key}", token)
                self.assertEqual(code, 200)
                return json.loads(raw)["items"]

            for key in ("Alice", "account:alice", "person:Carol"):
                self.assertEqual([w.get("project") for w in rows(key)], ["p-alice"])
            other, = rows("person:ALICE")
            if who.role == "admin":
                self.assertEqual(other["project"], "p-bob")
            else:
                self.assertTrue(other["other"])
                self.assertIsNone(other.get("project"))
                self.assertFalse(rows("account:bob"))
