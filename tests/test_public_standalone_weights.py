"""公共固定独立主机成员权重（本机独立 / 锚定算力池双向联动）与全组成员通配 users = ["*"] 集成回归（#1260）。"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from labmon import api as API  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import exthost as EH  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import worker as W  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from tests import fixtures  # noqa: E402
from tests.fixtures import isolated  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402


def _ident(name: str, role: str = "user") -> U.Ident:
    scopes = U.ROLE_SCOPES[role] | {U.ACCOUNT}
    return U.Ident(name, role, frozenset(scopes), "session", "k")


def _seed_env(root: Path, *, with_pool: bool = True, pub_extra: str = "") -> tuple[U.Ident, U.Ident, U.Ident]:
    """初始化带管理员、两名普通用户、共有算力池（可选）与公共固定独立机的隔离环境。"""
    hf = root / "hosts.toml"
    wh_pool = root / "shared_wh"
    wh_sa = root / "sa_wh"
    wh_pool.mkdir(exist_ok=True)
    wh_sa.mkdir(exist_ok=True)
    pool_toml = (
        f'[[hosts]]\nid = "srv-pool"\nssh = "u@203.0.113.10"\nworker_home = "{wh_pool}"\n'
        f'platform_kind = "scm"\nplatform_job = "job-pool"\n\n'
        f'[pools.p1]\nlabel = "演示共有池"\nhosts = ["srv-pool"]\nmembers = ["*"]\n'
        f'member_weights = {{ alice = 2, bob = 0.5 }}\nexclusive = true\n\n'
    ) if with_pool else ""
    fixtures.add_account("boss", "admin", "cli", person="Boss")
    fixtures.add_account("alice", "user", "cli", person="Alice")
    fixtures.add_account("bob", "user", "cli", person="Bob")
    hf.write_text(
        pool_toml
        + f'[[hosts]]\nid = "pub-sa"\nlabel = "实验室固定机"\nssh = "u@203.0.113.20"\n'
        f'standalone = true\nplatform_kind = "none"\nshare = "private"\n'
        f'data_root = "{root / "sa_dr"}"\nworker_home = "{wh_sa}"\n'
        + pub_extra,
        encoding="utf-8",
    )
    for pid, owner in (("p-boss", "boss"), ("p-alice", "alice"), ("p-bob", "bob")):
        PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', {}, None, owner=owner, by="test", ops=True)
    return _ident("boss", "admin"), _ident("alice", "user"), _ident("bob", "user")


class PublicStandaloneWeightsSmallTest(SmallTest):
    """配置态校验、快照等价性与视角脱敏（纯内存/本地文件）。"""

    def setUp(self):
        self.root = isolated(self, lan="on")

    def _seed_stale_weights(self, user="*"):
        boss, _, _ = _seed_env(
            self.root, pub_extra=f'users = ["{user}"]\nweight_pool = "p1"\nmember_weights = {{ alice = 9 }}\n',
        )
        return boss

    def _check_pool_removal(self, expected):
        before = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertEqual(before["member_weights"], {"alice": 9})
        self.assertEqual(CF.host_member_weights(before, CF.pools()), expected)
        msg = CF.remove_pool("p1", by="boss")
        after = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertNotIn("weight_pool", after)
        self.assertEqual(CF.host_member_weights(after, CF.pools()), expected)
        if expected:
            self.assertEqual(after["member_weights"], expected)
        else:
            self.assertNotIn("member_weights", after)
        self.assertIn("pub-sa", msg)
        self.assertIn("删除前生效的池权重" if expected else "均分", msg)

    def test_remove_pool_overwrites_stale_local_weights(self):
        self._seed_stale_weights()
        self._check_pool_removal({"alice": 2.0, "bob": 0.5})

    def test_remove_equal_pool_clears_stale_local_weights(self):
        self._seed_stale_weights()
        CF.save_pool("p1", label="演示共有池", hosts=["srv-pool"], members=["*"], member_weights={}, by="boss")
        self._check_pool_removal({})

    def test_remove_pool_keeps_only_authorized_weights(self):
        self._seed_stale_weights("alice")
        self._check_pool_removal({"alice": 2})

    def test_remove_pool_without_authorized_weights_restores_equal_share(self):
        self._seed_stale_weights("alice")
        CF.save_pool("p1", hosts=["srv-pool"], members=["*"], member_weights={"bob": 0.5}, by="boss")
        self._check_pool_removal({})

    def test_unbind_uses_updated_authorization(self):
        boss = self._seed_stale_weights("alice")
        with mock.patch.object(OV, "push_host_sched", return_value=(True, None)):
            EH.edit_external("pub-sa", {"weight_pool": None, "users": ["bob"]}, boss, entry_kind="lan")
        after = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertNotIn("weight_pool", after)
        self.assertEqual(after["member_weights"], {"bob": 0.5})

    def test_unbind_without_weights_keeps_effective_weights(self):
        boss = self._seed_stale_weights()
        with mock.patch.object(OV, "sync_sched_now"):
            EH.edit_external("pub-sa", {"weight_pool": None}, boss, entry_kind="lan")
        after = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertNotIn("weight_pool", after)
        self.assertEqual(after["member_weights"], {"alice": 2.0, "bob": 0.5})

    def test_bind_clears_local_subtable_and_explicit_unbind_can_reset(self):
        boss, _, _ = _seed_env(self.root, pub_extra='users = ["*"]\n[hosts.member_weights]\nalice = 9\n')
        with mock.patch.object(OV, "sync_sched_now"):
            EH.edit_external("pub-sa", {"weight_pool": "p1"}, boss, entry_kind="lan")
            bound = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
            self.assertEqual(bound["weight_pool"], "p1")
            self.assertNotIn("member_weights", bound)
            EH.edit_external("pub-sa", {"weight_pool": None, "member_weights": {}}, boss, entry_kind="lan")
        after = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertNotIn("weight_pool", after)
        self.assertNotIn("member_weights", after)
        self.assertEqual(CF.pools()["p1"]["member_weights"], {"alice": 2, "bob": 0.5})

    def test_local_weights_to_worker_snapshot_equivalence_and_user_redaction(self):
        boss, alice, _ = _seed_env(
            self.root, with_pool=False,
            pub_extra='users = ["*"]\nmember_weights = { alice = 2, bob = 0.5, boss = 1 }\n',
        )
        cfg = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        self.assertEqual(cfg["users"], ["*"])
        self.assertEqual(cfg["member_weights"], {"alice": 2, "bob": 0.5})
        # 个人机配置态忽略 member_weights / weight_pool，且拒绝 users = ["*"]
        pers = CF.host_defaults({"id": "bob-pc", "ssh": "u@203.0.113.30", "standalone": True, "owner": "bob",
                                 "member_weights": {"alice": 2}, "weight_pool": "p1"})
        self.assertNotIn("member_weights", pers)
        self.assertNotIn("weight_pool", pers)
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bob-star", "ssh": "u@203.0.113.31", "standalone": True, "owner": "bob", "users": ["*"]})
        # _to_worker 下发 person_weight（复用 fleet.pool_person_weights），且绝不下发 pool / pool_hosts
        sw, pm, fcfg, _ = OV._build_sched_ctx([], 1700000000.0)
        _, for_host = OV._to_worker([], 1700000000.0, sw, {}, pool_map=pm, fcfg=fcfg)
        sh = for_host(cfg)["sched.json"]
        self.assertEqual(sh.get("person_weight"), F.pool_person_weights({"alice": 2, "bob": 0.5}, fcfg))
        self.assertNotIn("pool", sh)
        self.assertNotIn("pool_hosts", sh)
        # 配置态 vs 快照态 100% 等价 + users.view 对普通用户脱敏剥离
        he = OV._host_entry(cfg, None, None, False, None, self.root, 1700000000.0, pool_map=pm)
        self.assertTrue(CF.is_public_standalone(he))
        self.assertEqual(he.get("member_weights"), {"alice": 2, "bob": 0.5})
        self.assertTrue(he.get("all_users"))
        snap = {"generated": 1700000000.0, "hosts": [he], "projects": [], "regs": [], "colors": {}, "notices": [], "wake": []}
        v_adm = U.view(boss, snap)
        v_usr = U.view(alice, snap)
        self.assertEqual(v_adm["hosts"][0].get("member_weights"), {"alice": 2, "bob": 0.5})
        self.assertTrue(v_adm["hosts"][0].get("all_users"))
        self.assertNotIn("member_weights", v_usr["hosts"][0])
        self.assertNotIn("all_users", v_usr["hosts"][0])


class PublicStandaloneWeightsIntegrationTest(MediumTest):
    """worker 公平排位与历史隔离、锚定算力池双向联动、删池安全清理与 users = ["*"] 全链路。"""

    def setUp(self):
        self.root = isolated(self, lan="on")

    def test_public_admin_can_bind_but_cannot_write_pool(self):
        boss, _, _ = _seed_env(self.root, pub_extra='users = ["alice"]\nweight_pool = "p1"\n')
        U.set_public_ops("boss", True, "boss")
        handler = mock.Mock(entry="public")
        handler._req_base_url.return_value = None
        path = "/api/hosts/external/pub-sa"
        self.assertTrue(S.Handler._own_ext_host(handler, S.route_of("PATCH", path), path, boss))
        before = CF.hosts_file().read_bytes()
        body = {"id": "extra", "transport": "agent", "weight_pool": "p1", "member_weights": {"alice": 3}}
        with mock.patch.object(OV, "sync_sched_now") as sync:
            with self.assertRaises(U.Denied) as err:
                S.Handler._api_hosts_external_add(handler, "", body, boss)
            self.assertEqual(err.exception.code, 403)
            for weights in ({"alice": 3}, {}):
                handler._json.reset_mock()
                handler._body.return_value = {"member_weights": weights}
                S.Handler._edit_external_req(handler, path, boss)
                handler._json.assert_called_with(403, {"error": "仅内网管理员可修改共有算力池成员权重"})
            self.assertEqual(CF.hosts_file().read_bytes(), before)
            sync.assert_not_called()
            handler._body.return_value = {"label": "新名称", "member_weights": {"alice": 2, "bob": 0.5}}
            S.Handler._edit_external_req(handler, path, boss)
            self.assertEqual(handler._json.call_args.args[0], 200)
            sync.assert_not_called()
            for target in (None, "p1"):
                handler._body.return_value = {"weight_pool": target}
                S.Handler._edit_external_req(handler, path, boss)
                self.assertEqual(handler._json.call_args.args[0], 200)
                self.assertEqual(handler._json.call_args.args[1]["host"].get("weight_pool"), target)
            del body["member_weights"]
            S.Handler._api_hosts_external_add(handler, "", body, boss)
            self.assertEqual(handler._json.call_args.args[0], 201)
            self.assertEqual(CF.pools()["p1"]["member_weights"], {"alice": 2, "bob": 0.5})

    def test_lan_add_commits_host_and_pool_once(self):
        boss, _, _ = _seed_env(self.root)
        handler = mock.Mock(entry="lan")
        handler._req_base_url.return_value = None
        body = {"id": "extra", "transport": "agent", "weight_pool": "p1", "member_weights": {"alice": 3}}
        with mock.patch.object(CF, "write_atomic", wraps=CF.write_atomic) as write, mock.patch.object(OV, "sync_sched_now") as sync:
            S.Handler._api_hosts_external_add(handler, "", body, boss)
        self.assertEqual(handler._json.call_args.args[0], 201)
        self.assertEqual([c.args[0] for c in write.call_args_list].count(CF.hosts_file()), 1)
        self.assertEqual(CF.pools()["p1"]["member_weights"], {"alice": 3})
        added = next(h for h in CF.user_hosts() if h["id"] == "extra")
        self.assertEqual(added["weight_pool"], "p1")
        self.assertNotIn("member_weights", added)
        sync.assert_called_once()

    def test_expand_to_all_keeps_running_member(self):
        boss, _, _ = _seed_env(self.root, pub_extra='users = ["alice"]\n')
        snap = {"hosts": [{"id": "pub-sa", "status": {"running": [{"project": "p-alice", "name": "j1"}]}}]}
        with mock.patch.object(OV, "push_host_sched", return_value=(True, None)), \
             mock.patch("labmon.queuectl.kill_job") as kill, mock.patch.object(RC, "tell") as tell:
            out = EH.edit_external("pub-sa", {"users": ["*"], "force_stop_revoked": True}, boss, snap=snap)
        self.assertEqual(out.get("revoked_summary", {}).get("revoked", []), [])
        kill.assert_not_called()
        tell.assert_not_called()

    def test_edit_multiline_users_keeps_pool_unchanged(self):
        boss, _, _ = _seed_env(self.root, pub_extra='users = [\n  "alice",\n]\nweight_pool = "p1"\n')
        before = CF.hosts_file().read_bytes()
        with self.assertRaises(U.Denied) as err:
            EH.edit_external("pub-sa", {"users": ["bob"], "member_weights": {"bob": 3}}, boss, entry_kind="lan")
        self.assertEqual(err.exception.code, 409)
        self.assertEqual(CF.hosts_file().read_bytes(), before)

    def test_add_validates_pool_before_writing_host(self):
        boss, _, _ = _seed_env(self.root)
        before = CF.hosts_file().read_bytes()
        data = {"id": "extra", "transport": "agent", "weight_pool": "p1", "member_weights": {"alice": 3}}
        with mock.patch.object(CF, "_check_pools_toml", side_effect=CF.ConfigError("池校验失败")), self.assertRaises(U.Denied) as err:
            EH.add_external(data, boss, entry_kind="lan")
        self.assertEqual(err.exception.code, 409)
        self.assertEqual(CF.hosts_file().read_bytes(), before)

    def test_worker_admit_person_weight_and_isolated_history(self):
        _, _, _ = _seed_env(self.root, with_pool=False, pub_extra='users = ["*"]\nmember_weights = { alice = 2, bob = 0.5 }\n')
        cfg = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        sw, pm, fcfg, _ = OV._build_sched_ctx([], 1700000000.0)
        _, for_host = OV._to_worker([], 1700000000.0, sw, {}, pool_map=pm, fcfg=fcfg)
        sh = for_host(cfg)["sched.json"]
        wh = Path(cfg["worker_home"])
        now = 1700000000.0
        # 写入等量本机历史（各 2 卡·时）+ 来自共有池转送的 hist_shared.json（alice 100 卡·时）：shared_hist 必须被忽略！
        local_rows = [
            {"host": "pub-sa", "project": "p-alice", "cards": 1, "t0": now - 7200, "t1": now},
            {"host": "pub-sa", "project": "p-bob", "cards": 1, "t0": now - 7200, "t1": now},
        ]
        shared_rows = [{"host": "srv-pool", "project": "p-alice", "cards": 4, "t0": now - 90000, "t1": now}]
        with mock.patch.object(WC, "HOME", str(wh)), mock.patch.object(W, "HOME", str(wh)):
            w = W.Worker("pub-sa", standalone=True)
            Path(w.p.dir).mkdir(parents=True, exist_ok=True)
            ST.write_atomic(Path(w.p.sched), json.dumps(sh))
            ST.write_atomic(Path(w.p.usage), "\n".join(json.dumps(r) for r in local_rows) + "\n")
            ST.write_atomic(Path(w.p.hist_shared), json.dumps({"t": now, "rows": shared_rows}))
            w.hist = WC.load_hist(w.hist_cache, host="pub-sa", standalone=True)
            pol = w.policy()
            self.assertEqual(pol["pw"], sh["person_weight"])
            h_use, h_cuse = w.hist_share(now, pol["hl"])
        self.assertAlmostEqual(h_use["p-alice"], h_use["p-bob"], places=2, msg="shared_hist 绝不得混入独立主机份额")
        reqs = [
            {"project": "p-bob", "name": "b1", "since": now - 120, "key": "k-bob"},
            {"project": "p-alice", "name": "a1", "since": now - 60, "key": "k-alice"},
        ]
        placed: list[str] = []
        W.admit(reqs, set(), pol, h_use, now, lambda r: (placed.append(r["project"]), None)[1], cuse=h_cuse, contended=True)
        self.assertEqual(placed, ["p-alice", "p-bob"])
        waited = W.admit(reqs, set(), pol, h_use, now, lambda r: ("卡全被占", True), cuse=h_cuse, contended=True)
        self.assertEqual([r["project"] for r, _, _ in waited], ["p-alice", "p-bob"])
        self.assertEqual(pol["pw"][pol["own"]["p-alice"]], 2.0)
        self.assertEqual(pol["pw"][pol["own"]["p-bob"]], 0.5)

    def test_anchor_preserves_explicit_admin_one_without_group(self):
        admin, member, _ = _seed_env(self.root, pub_extra='users = ["*"]\n')
        pid, = CF.pools()
        cfg = CF.pools()[pid]
        CF.save_pool(pid, hosts=cfg["hosts"], members=["*"], member_weights={admin.name: 1}, share_group="g")
        host = next(h for h in CF.all_hosts() if h.get("standalone"))
        with mock.patch.object(OV, "sync_sched_now"):
            EH.edit_external(host["id"], dict(weight_pool=pid, member_weights={member.name: 3}), admin, entry_kind="lan")
        self.assertEqual(CF.pools()[pid]["member_weights"], {admin.name: 1, member.name: 3})
        sw, pm, fcfg, _ = OV._build_sched_ctx([], 1700000000.0)
        _, put = OV._to_worker([], 1700000000.0, sw, {}, pool_map=pm, fcfg=fcfg)
        policy = put(next(h for h in CF.all_hosts() if h["id"] == host["id"]))["sched.json"]
        self.assertEqual(list(policy["person_weight"].values()), [3])
        self.assertFalse({"pool", "fair_scope", "fair_exempt_projects"}.intersection(policy))

    def test_weight_pool_anchor_bidirectional_sync_and_safe_remove_pool(self):
        boss, _, _ = _seed_env(self.root, with_pool=True, pub_extra='users = ["*"]\nweight_pool = "p1"\n')
        pushed: list[tuple[str, dict]] = []

        def fake_ssh(h, cmd, stdin=None):
            pushed.append((str(h["id"]), json.loads(stdin or "{}")))
            return 0, ""

        # 1. 锚定态初始 _to_worker 实时读取 p1 权重
        cfg = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        sw, pm, fcfg, _ = OV._build_sched_ctx([], 1700000000.0)
        _, for_host = OV._to_worker([], 1700000000.0, sw, {}, pool_map=pm, fcfg=fcfg)
        self.assertEqual(for_host(cfg)["sched.json"]["person_weight"], F.pool_person_weights({"alice": 2, "bob": 0.5}, fcfg))
        # 2. 共有池侧修改权重 → 锚定独立机同步拿到最新 person_weight
        CF.save_pool("p1", label="演示共有池", hosts=["srv-pool"], members=["*"], member_weights={"alice": 3}, by="boss")
        OV.sync_sched_now(OV.anchored_standalone_hosts("p1"), ssh_fn=fake_ssh)
        self.assertEqual(pushed[-1][0], "pub-sa")
        self.assertEqual(pushed[-1][1]["person_weight"], F.pool_person_weights({"alice": 3}, fcfg))
        # 3. 公共独立机侧（锚定模式）修改权重 → 双向写回 p1，且同时刷新 pub-sa 与 srv-pool，本机不落盘重复副本
        pushed.clear()
        res = EH.edit_external("pub-sa", {"weight_pool": "p1", "member_weights": {"alice": 4, "bob": 0.25}}, boss, entry_kind="lan", ssh_fn=fake_ssh)
        self.assertEqual(CF.pools()["p1"]["member_weights"], {"alice": 4, "bob": 0.25})
        raw_sa = next(h for h in CF.user_hosts() if h["id"] == "pub-sa")
        self.assertEqual(raw_sa.get("weight_pool"), "p1")
        self.assertNotIn("member_weights", raw_sa)
        self.assertEqual({hid for hid, _ in pushed}, {"pub-sa", "srv-pool"})
        self.assertEqual(res["host"]["weight_pool"], "p1")
        self.assertEqual(res["host"]["member_weights"], {"alice": 4, "bob": 0.25})
        # 4. 删池后本机沿用删除前生效的池权重
        rm_msg = CF.remove_pool("p1", by="boss")
        self.assertIn("pub-sa", rm_msg)
        after = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        self.assertIsNone(CF.host_weight_pool(after))
        self.assertEqual(after.get("member_weights"), {"alice": 4, "bob": 0.25})

    def test_wildcard_all_users_new_member_and_user_remove_cleanup(self):
        boss, alice, _ = _seed_env(
            self.root, with_pool=False,
            pub_extra='users = ["*"]\nuser_root_prefix = "/srv/work/{user}"\nmember_weights = { alice = 2, bob = 0.5 }\n',
        )
        # 现有普通用户立即命中全链路权限与目录围栏
        self.assertTrue(U.may_host(alice, "pub-sa"))
        self.assertIn("pub-sa", U.access(alice).allowed)
        self.assertIn("pub-sa", PJ.compute_scope("p-alice", who=alice)["static_hosts"])
        self.assertIn("pub-sa", [h["id"] for h in U.accessible_ssh_hosts(alice)])
        lst = U.listing()
        u_a = next(u for u in lst["users"] if u["name"] == "alice")
        self.assertIn("pub-sa", u_a["hosts"])
        self.assertTrue(any(rp["target"] == "pub-sa" and rp["prefix"] == "/srv/work/alice" for rp in u_a["root_prefixes"]))
        self.assertTrue(next(h for h in lst["hosts"] if h["id"] == "pub-sa").get("all_users"))
        # 事后新注册成员 dave 无需改主机即可立即可见可用
        fixtures.add_account("dave", "user", "boss", person="Dave")
        dave = _ident("dave", "user")
        self.assertTrue(U.may_host(dave, "pub-sa"))
        self.assertIn("pub-sa", U.access(dave).allowed)
        self.assertIn("pub-sa", [h["id"] for h in U.accessible_ssh_hosts(dave)])
        # set_host_users 单人取消不破坏 "*"；users.remove 删号保留 "*" 并同步清理 member_weights 中的被删账号
        CF.set_host_users("alice", [], "boss")
        self.assertEqual(next(h for h in CF.all_hosts() if h["id"] == "pub-sa")["users"], ["*"])
        U.remove("alice", "boss")
        after = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        self.assertEqual(after["users"], ["*"])
        self.assertEqual(after.get("member_weights"), {"bob": 0.5})

    def test_rejections_personal_non_admin_and_revoke_from_wildcard(self):
        boss, alice, bob = _seed_env(self.root, with_pool=True, pub_extra='users = ["*"]\n')
        # 个人主机添加：禁止 users=["*"]、member_weights、weight_pool
        with self.assertRaises(U.Denied) as c1:
            EH.add_external({"id": "bob-pc", "transport": "agent", "owner": "bob", "users": ["*"]}, boss)
        self.assertEqual(c1.exception.code, 400)
        with self.assertRaises(U.Denied) as c2:
            EH.add_external({"id": "bob-pc", "transport": "agent", "owner": "bob", "member_weights": {"alice": 2}}, boss)
        self.assertEqual(c2.exception.code, 400)
        with self.assertRaises(U.Denied) as c3:
            EH.add_external({"id": "bob-pc", "transport": "agent", "owner": "bob", "weight_pool": "p1"}, boss)
        self.assertEqual(c3.exception.code, 400)
        # 非管理员禁止传 member_weights / weight_pool（403）
        with self.assertRaises(U.Denied) as c4:
            EH.add_external({"id": "alice-pc", "transport": "agent", "member_weights": {"alice": 2}}, alice)
        self.assertEqual(c4.exception.code, 403)
        with self.assertRaises(U.Denied) as c5:
            EH.edit_external("pub-sa", {"weight_pool": "no-such-pool"}, boss)
        self.assertEqual(c5.exception.code, 400)
        # 公共固定机从 users=["*"] 收紧到 ["alice"]：自动识别 bob 为被撤回成员，立刻推送收紧后的 sched.json 并发通知
        pushed_scheds: list[dict] = []
        snap = {"hosts": [{"id": "pub-sa", "status": {"running": [{"project": "p-bob", "name": "j1"}], "waiting": [], "todo": [], "queues": []}}], "regs": []}
        res = EH.edit_external("pub-sa", {"users": ["alice"]}, boss, snap=snap,
                               ssh_fn=lambda h, cmd, stdin=None: (pushed_scheds.append(json.loads(stdin or "{}")), (0, ""))[1])
        self.assertIn("bob", (res.get("revoked_summary") or {}).get("revoked") or [])
        self.assertTrue(pushed_scheds and "p-bob" not in (pushed_scheds[0].get("allowed_projects") or []))
        self.assertTrue(any("p-bob" in (r.get("projects") or []) for r in RC.told(time.time())))
        # GET /api/hosts 仅管理员见 weight_pool / member_weights，普通用户绝不透出
        h_adm = next(h for h in API.hosts(who=boss)["hosts"] if h["id"] == "pub-sa")
        h_usr = next(h for h in API.hosts(who=alice)["hosts"] if h["id"] == "pub-sa")
        self.assertIn("member_weights", h_adm)
        self.assertNotIn("member_weights", h_usr)
        self.assertNotIn("weight_pool", h_usr)

    def test_serve_pools_save_syncs_anchored_standalone_sched(self):
        _seed_env(self.root, with_pool=True, pub_extra='users = ["*"]\nweight_pool = "p1"\n')
        srv = fixtures.board(self, scopes=("admin",))
        tok_boss = U.token_add("boss", "测试", ["admin"])[0]
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        synced_ids: list[str] = []
        payload = json.dumps({
            "id": "p1", "label": "演示共有池", "hosts": ["srv-pool"], "members": ["*"], "exclusive": True,
            "member_weights": {"alice": 3.5}, "create": False,
        }).encode()
        with mock.patch.object(S.LS, "primary", return_value=True), \
             mock.patch.object(OV, "sync_sched_now", side_effect=lambda hs, **kw: synced_ids.extend(str(h["id"]) for h in hs) or {}):
            with fixtures.bearer_opener(tok_boss).open(fixtures.post_req(f"{base}/api/pools/save", payload)) as resp:
                code = resp.status
                res = json.loads(resp.read().decode())
        self.assertEqual(code, 200, res)
        self.assertIn("pub-sa", synced_ids)


if __name__ == "__main__":
    unittest.main()
