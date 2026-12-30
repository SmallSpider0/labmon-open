"""Issue #1210：多 Colab 池客户端发现命令 `labmon colab pools`、`labmon host list` / `hosts` 摘要与权限隔离单测。"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
from pathlib import Path
from unittest import mock

from labmon import __main__ as CLI
from labmon import agent as AG
from labmon import api as A
from labmon import client as CL
from labmon import colabpool as CLP
from labmon.colab_pool import sharing as colab_sharing
from labmon import colab_drive_sync as colab_drive_sync
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import serve as SV
from labmon import store as DB
from labmon import users as U
from labmon.state import write_atomic
from tests.fixtures import join_colab_pool
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

ROOT = Path(__file__).resolve().parent.parent
T0 = 1_796_000_000.0


def _ident(name: str, role: str = "user") -> U.Ident:
    scopes = frozenset({"read", "project", "admin"} if role == "admin" else {"read", "project"})
    return U.Ident(name, role, scopes, "token", f"tok-{name}")


def _http_json(port: int, method: str, path: str, *, token: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers={"Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def _run_cli(argv: list[str], *, port: int | None = None, token: str | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    if port is not None and token is not None:
        orig_call = CL.call

        def _call_with_token(method: str, path: str, body=None, **kw):
            kw = dict(kw, only=f"http://127.0.0.1:{port}", auth_token=token)
            return orig_call(method, path, body, **kw)

        with mock.patch.object(CL, "call", side_effect=_call_with_token), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = CLI.main(argv)
    else:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = CLI.main(argv)
    return rc, out.getvalue(), err.getvalue()


class ColabPoolsFormatSmallTest(SmallTest):
    """纯函数唯一实现单测：0 池、单池、多池、离线与结构化脱敏摘要。"""

    def test_skill_and_docs_transparent_routing_contract(self) -> None:
        colab_skill = (ROOT / "skills" / "lab-experiments" / "colab.md").read_text(encoding="utf-8")
        main_skill = (ROOT / "skills" / "lab-experiments" / "SKILL.md").read_text(encoding="utf-8")
        for kw in ("labmon colab pools", "Only 1 available pool → submit directly", "Multiple pools with a clue in the prompt → match uniquely",
                   "Multiple pools and this project already queues on one → reuse it", "Multiple pools and first Colab use for this project → list once and recommend"):
            self.assertIn(kw, colab_skill)
        self.assertIn("labmon colab pools", main_skill)
        self.assertIn("labmon hosts", main_skill)

    def test_storage_and_project_init(self):
        pool = dict(pool_id="colab:orion", drive_sync_ready=True, my_drive=dict(state="shared"),
                    drive_public_protocol=1, drive_public_ready=True, drive_public_code="ready")
        for enabled, state, text in ((True, "shared", "Drive 自动同步"), (False, "shared", "未启用同步"),
                                     (True, "revoked", "同步未就绪")):
            pool.update(effective_require_drive_sync=enabled, my_drive=dict(state=state))
            summary = A.colab_pool_summary(pool)
            self.assertEqual(summary["storage_text"], "临时盘 · " + text)
            for k in ("drive_public_protocol", "drive_public_ready", "drive_public_code"):
                self.assertEqual(summary[k], pool[k])
            self.assertIn(text, A.format_colab_pools([pool], section=True))
        err = A.project_init("colab:orion", "atlas")["err"]
        for hint in ("labmon colab pools --json", "labmon colab drive push", "VM 热盘", "$LABMON_OUT_DIR"):
            self.assertIn(hint, err)

    def test_zero_pools_and_virtual_empty_pool_filtered(self) -> None:
        empty_virtual = {
            "pool_id": "colab:carol", "owner": "carol", "label": "carol 的 Colab 池",
            "virtual": True, "is_owner": True, "role": "owner", "shared": False,
            "provider_state": {}, "host_summary": {"provider_online": False, "provider_info": {"online": False, "configured": False}, "warm_cards_count": 0, "active_cards_count": 0},
            "queues_count": 0, "active_leases": 0, "job_counts": {"queued": 0, "running": 0},
        }
        self.assertFalse(A.is_colab_pool_available(empty_virtual))
        self.assertEqual(A.filter_available_colab_pools([empty_virtual, {"id": "main", "host_id": "pool:main"}]), [])
        self.assertEqual(len(A.filter_available_colab_pools([empty_virtual], include_uninitialized=True)), 1)
        zero_txt = A.format_colab_pools([], section=False)
        self.assertIn("暂无可用 Colab 池", zero_txt)
        self.assertIn("labmon colab host token", zero_txt)
        self.assertEqual(A.format_colab_pools([], section=True), "")

    def test_format_single_and_multi_pool_with_offline_and_warm_cards(self) -> None:
        p1 = {
            "pool_id": "colab:alice", "owner": "alice", "label": "Alice A100 池",
            "virtual": False, "is_owner": True, "role": "owner", "shared": True,
            "max_concurrent": 2, "members": ["alice", "bob"],
            "effective_targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}],
            "provider_state": {"balance": 120.5, "subscription": {"monthly_cu": 500}},
            "host_summary": {"provider_online": True, "provider_info": {"online": True, "reconciled": True}, "warm_cards_count": 1, "active_cards_count": 2},
            "job_counts": {"queued": 3, "running": 1}, "active_leases": 1,
        }
        p2 = {
            "pool_id": "colab:dave", "owner": "dave", "label": "Dave 共享池",
            "virtual": False, "is_owner": False, "role": "member", "shared": True,
            "max_concurrent": 1, "members": ["dave", "alice"],
            "gpu_order": ["T4"], "high_mem": False,
            "provider_state": {}, "host_summary": {"provider_online": False, "provider_info": {"online": False, "reconciled": False}, "warm_cards_count": 0, "active_cards_count": 0},
            "job_counts": {"queued": 0, "running": 0}, "active_leases": 0,
        }
        txt = A.format_colab_pools([p1, p2], section=False)
        for expect in ("colab:alice", "Alice A100 池", "池主", "在线", "120.5 CU", "2/2（1空闲）", "3（1在跑）", "A100(高内存) → L4",
                       "colab:dave", "Dave 共享池", "成员", "离线", "未知", "0/1", "T4"):
            self.assertIn(expect, txt)
        sec = A.format_colab_pools([p1], section=True)
        self.assertIn("可用 Colab 池（共 1 个", sec)
        self.assertIn("colab:alice", sec)

    def test_shared_specs_in_cli_json(self) -> None:
        specs = {"L4": {"ram_gb": 24}}
        pools = [dict(pool_id="colab:" + name, owner=name, provider_online=True, accel_specs=specs) for name in ("alice", "bob")]
        with mock.patch.object(CLI, "_call", return_value={"pools": pools}):
            rc, out, err = _run_cli(["colab", "pools", "--json"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["accel_specs"], specs)
        self.assertEqual(len(payload["pools"]), 2)
        self.assertEqual(out.count('"accel_specs"'), 1)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(pools[0]["accel_specs"], specs)

    def test_json_summary_contract_and_sanitization(self) -> None:
        raw = {
            "pool_id": "colab:alice", "owner": "alice", "label": "Alice 池",
            "is_owner": False, "role": "member", "shared": True, "max_concurrent": 2,
            "members": ["alice", "bob"],
            "effective_targets": [{"accel": "L4", "high_mem": False}],
            "effective_require_drive_sync": True,
            "provider_state": {"balance": 80.0, "subscription": {"monthly_cu": 100}, "lots": [{"cu": 80}], "token": "lmcp_secret"},
            "host_summary": {"provider_online": False, "provider_info": {"online": True, "reconciled": False}, "warm_cards_count": 0, "active_cards_count": 1},
            "job_counts": {"queued": 2, "running": 1}, "active_leases": 1,
        }
        s = A.colab_pool_summary(raw)
        self.assertEqual(s["role"], "member")
        self.assertEqual(s["provider_state_text"], "对账中")
        self.assertEqual(s["balance"], 80.0)
        self.assertEqual(s["balance_text"], "80 CU")
        self.assertEqual(s["active_cards"], 1)
        self.assertEqual(s["queued_jobs"], 2)
        self.assertEqual(s["running_jobs"], 1)
        self.assertTrue(s["require_drive_sync"])
        self.assertEqual(A.colab_pool_summary(s), s)
        dumped = json.dumps(s, ensure_ascii=False)
        for secret in ("subscription", "lots", "lmcp_secret"):
            self.assertNotIn(secret, dumped)


class ColabPoolsCliIntegrationTest(MediumTest):
    """端到端真实上游集成单测：colabpool + serve HTTP + labmon colab pools / host list / hosts。"""

    def setUp(self) -> None:
        self.tmp = fixtures.isolated(self, lan="on", reset_overview=True)
        self.enterContext(mock.patch("labmon.dist.version", return_value="dev"))
        self.clock = fixtures.Clock(fixed=T0)
        self.clock.install(self)
        fixtures.add_account("boss", "admin", t=T0)
        for nm in ("alice", "bob", "carol"):
            fixtures.add_account(nm, "user", t=T0)
        write_atomic(CF.hosts_file(), '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\nusers = ["alice", "bob", "carol"]\n')
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n', owner="alice")
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "项目 B"\n', owner="bob")

        self.srv = fixtures.board(self)
        self.port = self.srv.server_address[1]
        self.tok_alice = fixtures.make_token("alice", "user", ("read", "project"))
        self.tok_bob = fixtures.make_token("bob", "user", ("read", "project"))
        self.tok_carol = fixtures.make_token("carol", "user", ("read", "project"))
        self.tok_boss = fixtures.make_token("boss", "admin", ("read", "project", "admin"))
        self._setup_alice_pool()

    def _setup_alice_pool(self) -> None:
        alice = _ident("alice")
        CLP.ensure_pool("alice", label="Alice A100 池", t=T0)
        CLP.update_pool_config(
            "colab:alice",
            {"max_concurrent": 2, "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}]},
            who=alice, t=T0,
        )
        join_colab_pool("colab:alice", "bob", who=alice, t=T0)
        EP.save_colab(
            "alice",
            {"balance": 95.5, "rate": 2.0, "active": 1, "updated": T0, "subscription": {"grant_day": 15, "monthly_cu": 500}},
            t=T0,
        )
        fixtures.issue_test_provider("colab:alice", "alice", t=T0, provider_id="prov-a")
        AG.provider_record_heartbeat(
            "colab:alice",
            {"sessions": [], "sessions_ok": True, "reconciled": True, "boot_id": "boot-a"},
            provider_id="prov-a",
            t=T0,
        )
        QCTL.new_queue(alice, "proj-a", "colab:alice", "q.txt")
        QCTL.add_jobs(alice, "proj-a", "colab:alice", "q.txt", ["exp1 | echo 1", "exp2 | echo 2"])
        CLP.record_attempt_start("colab:alice", "proj-a", "q.txt", "exp1", host_id="vm-a1", instance_id="inst-a1", t=T0)

    def test_server_list_pools_effective_targets_and_permission_isolation(self) -> None:
        self.assertTrue(SV.CLI_READS.fullmatch("/api/colab/pools"))
        rc_a, da = _http_json(self.port, "GET", "/api/colab/pools", token=self.tok_alice)
        self.assertEqual(rc_a, 200)
        pa = da["pools"][0]
        self.assertEqual(pa["pool_id"], "colab:alice")
        self.assertEqual(pa["role"], "owner")
        self.assertTrue(pa["is_owner"])
        self.assertFalse(pa["virtual"])
        self.assertEqual(pa["effective_targets"], [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}])
        self.assertTrue(pa["host_summary"]["provider_online"])

        # 普通成员 bob 可见 colab:alice 的共享摘要与 effective_targets，但绝不含池主订阅明细
        rc_b, db = _http_json(self.port, "GET", "/api/colab/pools", token=self.tok_bob)
        self.assertEqual(rc_b, 200)
        by_id_b = {p["pool_id"]: p for p in db["pools"]}
        self.assertTrue(by_id_b["colab:bob"]["virtual"])
        pb = by_id_b["colab:alice"]
        self.assertEqual(pb["role"], "member")
        self.assertFalse(pb["is_owner"])
        self.assertEqual(pb["effective_targets"], [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}])
        self.assertNotIn("subscription", pb["provider_state"])

        # 非成员 carol 与非成员管理员 boss 均不可见 colab:alice
        for tok in (self.tok_carol, self.tok_boss):
            st, body = _http_json(self.port, "GET", "/api/colab/pools", token=tok)
            self.assertEqual(st, 200)
            self.assertNotIn("colab:alice", [p["pool_id"] for p in body["pools"]])

    def test_cli_colab_pools_zero_one_multi_and_json(self) -> None:
        # 0 个可用池（carol 未建池也未加共享池）
        rc0, out0, _ = _run_cli(["colab", "pools"], port=self.port, token=self.tok_carol)
        self.assertEqual(rc0, 0)
        self.assertIn("暂无可用 Colab 池", out0)
        rc0j, out0j, _ = _run_cli(["colab", "pools", "--json"], port=self.port, token=self.tok_carol)
        self.assertEqual(rc0j, 0)
        self.assertEqual(json.loads(out0j), {"pools": [], "invitations": []})
        rc0a, out0a, _ = _run_cli(["colab", "pools", "--all"], port=self.port, token=self.tok_carol)
        self.assertEqual(rc0a, 0)
        self.assertIn("colab:carol", out0a)

        # 1 个可用池（bob 仅加入 alice 的共享池，本人未自建池）
        rc1, out1, _ = _run_cli(["colab", "pools"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc1, 0)
        for tok in ("colab:alice", "Alice A100 池", "成员", "在线", "95.5 CU", "1/2", "1（1在跑）", "A100(高内存) → L4"):
            self.assertIn(tok, out1)
        self.assertNotIn("colab:bob", out1)

        # 多池混合（bob 自建离线池 + 加入 alice 在线共享池）
        CLP.ensure_pool("bob", label="Bob 个人池", t=T0)
        rc2, out2, _ = _run_cli(["colab", "pools"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc2, 0)
        self.assertIn("colab:bob", out2)
        self.assertIn("离线", out2)
        self.assertIn("colab:alice", out2)
        rc2j, out2j, _ = _run_cli(["colab", "pools", "--json"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc2j, 0)
        payload = json.loads(out2j)
        self.assertTrue(payload["accel_specs"]["A100"])
        self.assertEqual(len(out2j.splitlines()), 1)
        parsed = payload["pools"]
        self.assertTrue(all("accel_specs" not in p for p in parsed))
        self.assertEqual([(p["pool_id"], p["role"], p["provider_online"]) for p in parsed],
                         [("colab:bob", "owner", False), ("colab:alice", "member", True)])

    def test_cli_hosts_appends_colab_pools_scope_and_graceful_fallback(self) -> None:
        # host list 与 hosts 别名均在末尾追加可用 Colab 池摘要
        rc_h, out_h, _ = _run_cli(["hosts"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_h, 0)
        self.assertIn("h1", out_h)
        self.assertIn("可用 Colab 池（共 1 个", out_h)
        self.assertIn("colab:alice", out_h)

        # hosts --json 附带结构化 colab_pools
        rc_j, out_j, _ = _run_cli(["hosts", "--json"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_j, 0)
        jdata = json.loads(out_j)
        self.assertEqual([p["pool_id"] for p in jdata["colab_pools"]], ["colab:alice"])

        # 0 个可用池的用户不追加 Colab 池小节
        rc_c, out_c, _ = _run_cli(["host", "list"], port=self.port, token=self.tok_carol)
        self.assertEqual(rc_c, 0)
        self.assertIn("h1", out_c)
        self.assertNotIn("可用 Colab 池", out_c)

        # --project 指定可用算力范围仅限 h1 时，同步过滤范围外 Colab 池
        PJ.set_compute("proj-b", ["h1"], "bob", who=_ident("bob"))
        rc_p, out_p, _ = _run_cli(["host", "list", "--project", "proj-b"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_p, 0)
        self.assertIn("h1", out_p)
        self.assertNotIn("colab:alice", out_p)

        # Colab 池读取异常或旧看板缺 colab_pools 字段时温和降级，不影响主 host list 输出
        with mock.patch.object(CLP, "list_pools_for_user", side_effect=RuntimeError("db busy")):
            rc_f, out_f, err_f = _run_cli(["host", "list"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_f, 0)
        self.assertIn("h1", out_f)
        self.assertNotIn("可用 Colab 池", out_f)
        self.assertEqual(err_f, "")

        # 无 hosts.toml 的纯 Colab 池用户运行 labmon hosts 仍返回 0 并展示可用池
        CF.hosts_file().unlink()
        rc_m, out_m, _ = _run_cli(["hosts"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_m, 0)
        self.assertIn("colab:alice", out_m)
        self.assertNotIn("没有用户级主机清单", out_m)

    def test_hosts_colab_drive_status_and_no_links_leak(self) -> None:
        root = {"shared_id": "pub-root-1", "shared_category_ids": {c: f"pub-{c}" for c in colab_drive_sync.SYNC_ASSETS}}
        with DB.colab_write_tx("写入 Drive 共享与公共目录夹具") as conn:
            colab_sharing.bind_root(conn, "colab:alice", root, T0)
            for user, fid in (("alice", "fid-owner-123456"), ("bob", "fid-member-123456")):
                conn.execute(
                    "INSERT OR REPLACE INTO colab_drive_shares"
                    "(pool_id,user,binding_id,desired_email,granted_email,folder_id,web_view_link,permission_id,state,updated_at)"
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("colab:alice", user, f"bind-{user}", f"{user}@example.org", f"{user}@example.org",
                     fid, f"https://drive.google.com/drive/folders/{fid}", f"perm-{user}", "shared", T0),
                )
        AG.provider_record_heartbeat(
            "colab:alice",
            {
                "sessions": [], "sessions_ok": True, "reconciled": True, "boot_id": "boot-a",
                "drive_share_protocol": 1, "drive_scope_level": "full", "drive_share_ready": True,
                "drive_setup_code": "ready", "sync_protocol": 1, "drive_sync_ready": True,
                "drive_public_protocol": 1, "drive_public_ready": True, "drive_public_code": "ready",
                "drive_checked_at": T0, "public_binding": root,
            },
            provider_id="prov-a", t=T0,
        )
        for tok in (self.tok_alice, self.tok_bob):
            st, body = _http_json(self.port, "GET", "/api/hosts", token=tok)
            self.assertEqual(st, 200)
            cp = next(p for p in body["colab_pools"] if p["pool_id"] == "colab:alice")
            self.assertEqual(cp["storage_text"], "临时盘 · Drive 自动同步")
            self.assertEqual(cp["my_drive"], {"state": "shared", "error_code": None, "can_retry": False})
            self.assertTrue(set(colab_sharing.FIELDS).issubset(cp))
            self.assertEqual((cp["drive_public_protocol"], cp["drive_public_ready"], cp["drive_public_code"]), (1, True, "ready"))
            dumped = json.dumps(cp, ensure_ascii=False)
            for forbidden in ("folder_id", "webViewLink", "public_drive", "drive.google.com", "fid-owner-123456", "fid-member-123456"):
                self.assertNotIn(forbidden, dumped)
            rc, out, _ = _run_cli(["host", "list"], port=self.port, token=tok)
            self.assertEqual(rc, 0)
            self.assertIn("临时盘 · Drive 自动同步", out)
            self.assertNotIn("临时盘 · 同步未就绪", out)
            rc_j, out_j, _ = _run_cli(["host", "list", "--json"], port=self.port, token=tok)
            self.assertEqual(rc_j, 0)
            cp_j = next(p for p in json.loads(out_j)["colab_pools"] if p["pool_id"] == "colab:alice")
            self.assertEqual(cp_j["storage_text"], "临时盘 · Drive 自动同步")
            for forbidden in ("folder_id", "webViewLink", "public_drive"):
                self.assertNotIn(forbidden, json.dumps(cp_j, ensure_ascii=False))

        with DB.colab_write_tx("撤销成员 Drive 共享") as conn:
            conn.execute("UPDATE colab_drive_shares SET state='revoked' WHERE pool_id=? AND user=?", ("colab:alice", "bob"))
        st_r, body_r = _http_json(self.port, "GET", "/api/hosts", token=self.tok_bob)
        self.assertEqual(st_r, 200)
        cp_r = next(p for p in body_r["colab_pools"] if p["pool_id"] == "colab:alice")
        self.assertEqual(cp_r["storage_text"], "临时盘 · 同步未就绪")
        rc_r, out_r, _ = _run_cli(["host", "list"], port=self.port, token=self.tok_bob)
        self.assertEqual(rc_r, 0)
        self.assertIn("临时盘 · 同步未就绪", out_r)
