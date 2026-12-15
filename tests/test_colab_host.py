"""Issue #1170：Colab 池自动抢卡状态机、供给侧本机守护（labmon colab host）与手工热卡收编离线单测。"""
from __future__ import annotations

import http.client
import json
import plistlib
import random
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import colab_cli as CC
from labmon import colab_host as CH
from labmon import colabpool as CLP
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import lease as LS
from labmon import projects as PJ
from labmon import serve as S
from labmon import users as U
from labmon.state import write_atomic
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

T0 = 1_796_000_000.0
UPDATE_BANNER = (
    "[colab] A new version of Colab CLI is available: 0.8.1 (current: 0.8.0)\n"
    "[colab] Run 'colab update' to update.\n"
    "[colab] To silence this check, set \"enable_update_check\": false in ~/.config/colab-cli/settings.json\n"
)


def _ident(name: str, role: str = "user") -> U.Ident:
    scopes = frozenset({"read", "project", "admin"} if role == "admin" else {"read", "project"})
    return U.Ident(name, role, scopes, "token", f"tok-{name}")


def _seed_pool_env(tc) -> tuple[str, U.Ident, str]:
    tc.tmp = fixtures.isolated(tc, reset_overview=True)
    write_atomic(CF.hosts_file(), '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\nusers = ["alice", "bob"]\n')
    fixtures.add_account("boss", "admin", t=T0)
    for nm in ("alice", "bob", "carol", "dave", "eve"):
        fixtures.add_account(nm, "user", t=T0)
    PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n', owner="alice")
    PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "项目 B"\n', owner="bob")
    alice = _ident("alice")
    CLP.ensure_pool("alice", t=T0)
    pid = "colab:alice"
    CLP.update_colab_grab_settings(
        pid,
        {"targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}, {"accel": "T4", "high_mem": False}]},
        who=alice, t=T0,
    )
    raw_tok, _ = AG.issue_provider_token(pid, "alice", t=T0)
    CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=T0)
    return pid, alice, raw_tok


def _enqueue_pool_job(pid: str, proj: str, jobs: str, line: str, who: U.Ident, t: float = T0) -> None:
    CLP.queue_new(who, proj, pid, jobs, t=t)
    CLP.queue_add(who, proj, pid, jobs, [line], t=t)


def _http_json(port: int, method: str, path: str, payload: dict | None = None, *, token: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = {"Authorization": f"Bearer {token}"}
    body = None
    if method != "GET":
        hdrs["Content-Type"] = "application/json"
        body = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


class ColabCliAndServiceUnitTest(SmallTest):
    """0.8.0 版本提示剥离、SSLError 瞬断有界重试与 launchd/systemd 托管配置单测。"""

    def test_parse_sessions_with_update_notice_and_rc1_empty(self) -> None:
        empty_out = UPDATE_BANNER + "[colab] No active sessions found on server.\n"
        sess, err = CH.parse_colab_sessions(empty_out, rc=1)
        self.assertIsNone(err)
        self.assertEqual(sess, [])

        active_out = (
            UPDATE_BANNER
            + "[labmon-pool-alice-a1b2c3] m-s-abc | Hardware: A100 | Shape: HIGH_RAM | Variant: GPU\n"
            + "[my-notebook] m-s-xyz | Hardware: T4 | Shape: STANDARD | Variant: GPU | Status: IDLE\n"
        )
        sess2, err2 = CH.parse_colab_sessions(active_out, rc=0)
        self.assertIsNone(err2)
        self.assertEqual(len(sess2), 2)
        self.assertTrue(sess2[0]["managed"] and sess2[0]["high_mem"] and sess2[0]["accel"] == "A100")
        self.assertFalse(sess2[1]["managed"] or sess2[1]["high_mem"])

    def test_classify_colab_080_errors_and_ssl_transient_retry(self) -> None:
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.assertEqual(CC.classify_error("[colab] Allocation refused (precondition failed).", command="new"), "capacity")
        self.assertEqual(CC.classify_error("[colab] Backend rejected accelerator 'A100'. You may not have quota or entitlement.", command="new"), "ineligible")
        self.assertEqual(CC.classify_error("SSLError: UNEXPECTED_EOF_WHILE_READING", command="stop"), "transient")

        calls = {"stop": 0, "sessions": 0}

        def fake_runner(argv, timeout, stdin_text):
            sub = argv[1]
            calls[sub] += 1
            if sub == "stop" and calls[sub] == 1:
                return 1, "", "requests.exceptions.SSLError: UNEXPECTED_EOF_WHILE_READING"
            if sub == "stop":
                return 0, UPDATE_BANNER + "[colab] Session terminated.\n", ""
            return 0, UPDATE_BANNER + "[colab] No active sessions found on server.\n", ""

        res = CH.stop_colab_session(fake_runner, "colab", "labmon-pool-alice-1", wait=lambda _: None)
        self.assertTrue(res["ok"] and res["confirmed"])
        self.assertEqual(calls["stop"], 2)
        self.assertEqual(calls["sessions"], 1)

    def test_launchd_caffeinate_and_systemd_unit_exclude_plaintext_token(self) -> None:
        tok_path = Path("/tmp/test-colab-host.token")
        args_mac = CH.build_host_run_args(
            pool_id="colab:alice", urls=["https://board.example"], token_file=tok_path, with_caffeinate=True,
        )
        self.assertEqual(args_mac[:2], ["/usr/bin/caffeinate", "-s"])
        plist_data = plistlib.loads(CH.build_launchd_plist("colab:alice", args_mac, Path("/tmp/h.log")))
        self.assertEqual(plist_data["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-s"])
        self.assertNotIn("lmcp_", str(plist_data))

        args_lin = CH.build_host_run_args(
            pool_id="colab:alice", urls=["https://board.example"], token_file=tok_path, with_caffeinate=False,
        )
        unit = CH.build_systemd_unit("colab:alice", args_lin, Path("/tmp/h.log"))
        self.assertIn("Restart=always", unit)
        self.assertIn("--token-file /tmp/test-colab-host.token", unit)
        self.assertNotIn("lmcp_", unit)


class ColabGrabStateMachineTest(MediumTest):
    """复用 fleetgrab 状态原语的 Colab 池自动抢卡状态机离线确定性单测。"""

    def test_412_429_400_routing_and_max_err_streak_tripped(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python train.py", alice, t=T0)
        rng = random.Random(42)
        # 1) 队列驱动自动发起第 1 档 A100(high_mem) 抢卡
        r1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]
        op1 = r1["dispatched"][0]["op_id"]
        self.assertEqual(r1["dispatched"][0]["accel"], "A100")

        # 2) 412 满卡 → 冷却不计硬错，不进 tripped，立即顺延第 2 档 L4
        res412 = CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 5, rng=rng)
        self.assertEqual(res412["action"], "cooled_412")
        view1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)
        self.assertEqual(view1["grab"]["tasks"][0]["err_count"], 0)
        self.assertEqual(view1["grab"]["tasks"][0]["status"], "waiting")

        # 3) 400 无订阅资格 → 跳过顺延第 3 档 T4
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 10)
        r2 = CLP.colab_grab_tick(pid, t=T0 + 10, rng=rng)["pools"][pid]
        op2 = r2["dispatched"][0]["op_id"]
        self.assertEqual(r2["dispatched"][0]["accel"], "L4")
        res400 = CLP.handle_grab_new_result(pid, op2, {"ok": False, "http_code": 400, "error_kind": "ineligible"}, t=T0 + 15, rng=rng)
        self.assertEqual(res400["action"], "skipped_400")
        self.assertIn("L4:std", CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["grab"]["ineligible_tiers"])

        # 4) 429 限流 → 指数退避 + 抖动，不计入 tripped
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 20)
        r3 = CLP.colab_grab_tick(pid, t=T0 + 20, rng=rng)["pools"][pid]
        op3 = r3["dispatched"][0]["op_id"]
        self.assertEqual(r3["dispatched"][0]["accel"], "T4")
        res429 = CLP.handle_grab_new_result(pid, op3, {"ok": False, "http_code": 429, "error_kind": "limited"}, t=T0 + 25, rng=rng)
        self.assertEqual(res429["action"], "backoff_429")
        self.assertGreaterEqual(res429["delay_s"], 60)

        # 5) 其余异常累计 3 次熔断 tripped 并发通知
        now_t = T0 + 2000
        with mock.patch.object(CLP, "_notify_colab_grab") as notify_mock:
            for idx in range(3):
                CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=now_t, rng=rng)
                view = CLP.get_pool_host_view(pid, who=alice, t=now_t)
                op_id = view["grab"]["tasks"][0]["attempt"]["op_id"]
                er = CLP.handle_grab_new_result(pid, op_id, {"ok": False, "error_kind": "other", "error": f"boom-{idx}"}, t=now_t + 2, rng=rng)
                now_t += 600
            self.assertTrue(er["tripped"])
            notify_mock.assert_called_once()
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=now_t)["grab"]["tasks"][0]["status"], "tripped")

    def test_lost_ack_freezes_needs_reconcile_and_never_reopens(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python train.py", alice, t=T0)
        rng = random.Random(7)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        op1, sname = d1["op_id"], d1["session_name"]

        # 模拟回执丢失超时 → 冻结 needs_reconcile 且后续 tick 绝不重开第二张卡
        CLP.handle_provider_heartbeat(pid, {"reconciled": False, "sessions": []}, provider_id="p1", t=T0 + 200, rng=rng)
        CLP.colab_grab_tick(pid, t=T0 + 200, rng=rng)
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 200)
        self.assertEqual(view["grab"]["tasks"][0]["status"], "needs_reconcile")
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 210, rng=rng)["pools"][pid]["dispatched"], [])

        # 只读 sessions 核对发现该会话其实已开出 → 直接绑定上线，不重复开卡
        ack_rec = CLP.handle_provider_ack(
            pid,
            {
                "op_id": "rec-1", "op": "sessions", "ok": True,
                "sessions": [{"name": sname, "endpoint": "m-s-1", "accel": "A100", "high_mem": True, "managed": True}],
            },
            provider_id="p1", t=T0 + 215, rng=rng,
        )
        self.assertEqual(ack_rec["detail"]["reconciled"][0]["action"], "launched")
        ls = CLP.queue_ls(alice, "proj-a", pool_id=pid)
        self.assertEqual(ls[0]["rows"][0]["status"], "running")

    def test_absorb_cancels_grab_and_late_allocation_reassigns_or_releases(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python t1.py", alice, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j2 | python t2.py"], t=T0)
        rng = random.Random(11)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        op1, late_sess = d1["op_id"], d1["session_name"]

        # 手工热卡出现并一键收编 → 立刻 Absorb 接走 j1，并把在途 op1 标 cancel_requested
        CLP.handle_provider_heartbeat(
            pid,
            {"reconciled": True, "sessions": [{"name": "manual-l4", "endpoint": "m-s-m", "accel": "L4", "high_mem": False, "managed": False}]},
            provider_id="p1", t=T0 + 10, rng=rng,
        )
        adopt_res = CLP.adopt_manual_session(pid, "manual-l4", who=alice, t=T0 + 12)
        self.assertEqual(adopt_res["absorbed"]["job_name"], "j1")

        # 迟到分配成功且池内有下一兼容任务 j2 → 转交 j2
        late_res = CLP.handle_grab_new_result(
            pid, op1, {"ok": True, "session_name": late_sess, "endpoint": "m-s-late", "accel": "A100", "high_mem": True},
            t=T0 + 15, rng=rng,
        )
        self.assertEqual(late_res["action"], "reassigned")

        # 若无其他兼容待跑任务时的迟到分配 → 自动下发两阶段 stop 安全释卡
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j3 | python t3.py"], t=T0 + 20)
        CLP.update_pool_config(pid, {"max_concurrent": 4}, who=alice, t=T0 + 20)
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 400)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 400, rng=rng)["pools"][pid]["dispatched"][0]
        CLP.handle_provider_heartbeat(
            pid,
            {"reconciled": True, "sessions": [{"name": "manual-t4", "endpoint": "m-s-t4", "accel": "T4", "high_mem": False, "managed": False}]},
            provider_id="p1", t=T0 + 405, rng=rng,
        )
        CLP.adopt_manual_session(pid, "manual-t4", who=alice, t=T0 + 406)
        rel_res = CLP.handle_grab_new_result(
            pid, d2["op_id"], {"ok": True, "session_name": d2["session_name"], "endpoint": "m-s-l2", "accel": "A100", "high_mem": True},
            t=T0 + 410, rng=rng,
        )
        self.assertEqual(rel_res["action"], "released_late")
        self.assertTrue(rel_res["stop_op_id"].startswith("stop-"))

    def test_401_orphaned_card_stopped_while_unmanaged_manual_never_touched(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        # 注册一台托管临时 Agent 实例并模拟令牌吊销（401 失联空卡），同时存在一台外部个人手工会话
        reg, _ = EP.register_agent(
            {"project": "proj-a", "host_id": "labmon-pool-alice-dead1", "instance_id": "inst-dead1", "colab_pool": pid},
            who="alice", who_role="user", t=T0,
        )
        EP._file(reg["host_id"]).write_text(
            json.dumps({**json.loads(EP._file(reg["host_id"]).read_text(encoding="utf-8")), "state": "down", "released": False}, ensure_ascii=False),
            encoding="utf-8",
        )
        AG.revoke_token(reg["host_id"])
        CLP.handle_provider_heartbeat(
            pid,
            {
                "reconciled": True,
                "sessions": [
                    {"name": "labmon-pool-alice-dead1", "endpoint": "m-s-d", "accel": "T4", "high_mem": False, "managed": True,
                     "host_id": "labmon-pool-alice-dead1", "instance_id": "inst-dead1"},
                    {"name": "personal-notebook", "endpoint": "m-s-p", "accel": "A100", "high_mem": True, "managed": False},
                ],
            },
            provider_id="p1", t=T0 + 20,
        )
        polled = AG.provider_poll(pid, timeout=0.0, t=T0 + 21)["commands"]
        stop_targets = [c["payload"]["session_name"] for c in polled if c["op"] == "stop"]
        self.assertIn("labmon-pool-alice-dead1", stop_targets)
        self.assertNotIn("personal-notebook", stop_targets)


class ColabHostDaemonAndAuthTest(MediumTest):
    """供给侧本机守护重启先对账、幂等防重开、白名单越权 403、多成员权限与令牌隔离单测。"""

    def test_provider_token_hash_revoke_isolation_and_whitelist_403(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        tok_text = AG.token_path().read_text(encoding="utf-8")
        self.assertNotIn(prov_tok, tok_text)
        ident = AG.auth_provider({"Authorization": f"Bearer {prov_tok}"}, t=T0)
        self.assertEqual(ident.pool_id, pid)
        # 令牌域隔离：lmcp_ 不可用于普通 Agent，lma_ 不可用于 Provider
        with self.assertRaises(U.Denied) as c1:
            AG.auth({"Authorization": f"Bearer {prov_tok}"}, t=T0)
        self.assertEqual(c1.exception.code, 401)
        host_tok, _ = AG.issue_token("h-agent-1", "boss", t=T0)
        with self.assertRaises(U.Denied) as c2:
            AG.auth_provider({"Authorization": f"Bearer {host_tok}"}, t=T0)
        self.assertEqual(c2.exception.code, 401)
        # 白名单越权 403
        with self.assertRaises(U.Denied) as c3:
            AG.provider_enqueue(pid, "arbitrary_shell", {"cmd": "rm -rf /"}, t=T0)
        self.assertEqual(c3.exception.code, 403)
        # 吊销即时生效
        self.assertTrue(AG.revoke_provider_token(pid, by="alice", t=T0 + 1))
        with self.assertRaises(U.Denied) as c4:
            AG.auth_provider({"Authorization": f"Bearer {prov_tok}"}, t=T0 + 2)
        self.assertEqual(c4.exception.code, 401)

    def test_daemon_restart_reconciles_inflight_ops_and_blocks_manual_stop(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        st_path = self.tmp / "host_state.json"
        lstate = CH.ProviderLocalState(st_path, pid)
        lstate.mark_inflight("op-new-1", {"op": "new", "session_name": "labmon-pool-alice-r1", "started_at": T0})
        lstate.mark_inflight("op-stop-1", {"op": "stop", "session_name": "labmon-pool-alice-old", "host_id": "h-old"})

        acked: list[dict] = []

        def fake_req(base, method, path, body, timeout):
            if path == "/api/colab/provider/ack":
                acked.append(dict(body or {}))
                return 200, {"ok": True}
            return 200, {"ok": True, "pool_members": ["alice", "bob", "carol"]}

        def fake_runner(argv, timeout, stdin_text):
            sub = argv[1]
            if sub == "sessions":
                return 0, UPDATE_BANNER + "[labmon-pool-alice-r1] m-s-r1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", ""
            if sub == "usage":
                return 0, UPDATE_BANNER + "Current balance: 88.50 CU\nUsage rate: 2.10 CU/hr\nActive assignments: 1\n", ""
            return 0, "", ""

        daemon = CH.ColabHostDaemon(
            pool_id=pid, urls=["http://standby.local", "http://primary.local"], token=prov_tok,
            state_path=st_path, runner=fake_runner, requester=fake_req, clock=lambda: T0 + 30, sleep=lambda _: None,
        )
        rec = daemon.reconcile_on_startup()
        self.assertTrue(rec["ok"] and daemon.reconciled)
        by_op = {a["op_id"]: a for a in acked}
        self.assertTrue(by_op["op-new-1"]["ok"] and by_op["op-new-1"]["reconciled"])
        self.assertTrue(by_op["op-stop-1"]["ok"] and by_op["op-stop-1"]["confirmed"])

        # 幂等重投同 op_id 绝不重跑 colab new；拒绝停止未纳管个人手工会话；拒绝非白名单 op
        replay = daemon.handle_command({"op_id": "op-new-1", "op": "new", "payload": {"session_name": "labmon-pool-alice-r1"}})
        self.assertTrue(replay["ok"])
        refused_stop = daemon.handle_command({"op_id": "op-s-man", "op": "stop", "payload": {"session_name": "my-personal-nb"}})
        self.assertFalse(refused_stop["ok"])
        self.assertEqual(refused_stop["error_kind"], "forbidden")
        refused_op = daemon.handle_command({"op_id": "op-bad", "op": "shell", "payload": {}})
        self.assertEqual(refused_op["error_kind"], "forbidden")

    def test_multi_member_host_view_adopt_and_http_provider_routes(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        # 任意多人成员（5 人池，绝无 2 人上限）
        for nm in ("bob", "carol", "dave"):
            CLP.add_member(pid, nm, who=alice, t=T0)
        t_alice = U.token_add("alice", "cli", ["read", "project"])[0]
        t_dave = U.token_add("dave", "cli", ["read", "project"])[0]
        t_eve = U.token_add("eve", "cli", ["read", "project"])[0]
        t_boss = U.token_add("boss", "cli", ["read", "project", "admin"])[0]

        srv = fixtures.board(self)
        port = srv.server_address[1]
        # Provider 经 HTTP 上报手工会话
        c_hb, hb = _http_json(
            port, "POST", "/api/colab/provider/heartbeat",
            {"reconciled": True, "sessions": [{"name": "manual-shared", "endpoint": "m-s-9", "accel": "L4", "high_mem": False}]},
            token=prov_tok,
        )
        self.assertEqual((c_hb, hb["ok"]), (200, True))
        # 第 4 名成员 dave 可见 /host 并可一键收编手工热卡；非成员 eve 与非成员管理员 boss 均 403
        c_d, d_view = _http_json(port, "GET", f"/api/colab/pools/{pid}/host", token=t_dave)
        self.assertEqual(c_d, 200)
        self.assertEqual(d_view["adoptable_sessions"][0]["name"], "manual-shared")
        self.assertEqual(_http_json(port, "GET", f"/api/colab/pools/{pid}/host", token=t_eve)[0], 403)
        self.assertEqual(_http_json(port, "GET", f"/api/colab/pools/{pid}/host", token=t_boss)[0], 403)
        c_ad, ad = _http_json(port, "POST", f"/api/colab/pools/{pid}/adopt", {"session_name": "manual-shared"}, token=t_dave)
        self.assertEqual((c_ad, ad["ok"]), (200, True))
        # 仅池主可轮换令牌，普通成员 dave 403
        self.assertEqual(_http_json(port, "POST", f"/api/colab/pools/{pid}/provider/token", {"action": "issue"}, token=t_dave)[0], 403)
        self.assertEqual(_http_json(port, "POST", f"/api/colab/pools/{pid}/provider/token", {"action": "issue", "rotate": True}, token=t_alice)[0], 200)

    def test_lease_owner_switch_freezes_submitting_and_pauses_waiting(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python t.py", alice, t=T0)
        rng = random.Random(3)
        CLP.colab_grab_tick(pid, t=T0, rng=rng)
        with mock.patch.object(LS, "ident", return_value="other-board-node"):
            res = CLP.colab_grab_tick(pid, t=T0 + 10, rng=rng)["pools"][pid]
        self.assertEqual(res.get("lease_switched"), 1)
        st = CLP.get_pool_host_view(pid, who=alice, t=T0 + 10)["grab"]["tasks"][0]["status"]
        self.assertEqual(st, "needs_reconcile")

    def test_board_transport_failover_and_two_phase_stop_confirm(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        seen_urls: list[str] = []

        def fake_req(base, method, path, body, timeout):
            seen_urls.append(base)
            if base == "https://standby.local":
                return 409, {"error": "standby", "standby": True}
            return 200, {"ok": True}

        tr = CH.BoardTransport(["https://standby.local", "https://primary.local"], prov_tok, requester=fake_req)
        code, data = tr.request("GET", "/api/colab/provider/poll?timeout=0")
        self.assertEqual((code, data["ok"]), (200, True))
        self.assertEqual(seen_urls, ["https://standby.local", "https://primary.local"])

        # 两阶段 stop 确权释放：未 confirmed 不清除热卡，confirmed=True 才释放租约与热卡
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions": [{"name": "labmon-pool-alice-s2", "endpoint": "m-s-2", "accel": "T4", "managed": True}]},
            provider_id="p1", t=T0 + 5,
        )
        CLP.handle_provider_ack(
            pid, {"op_id": "stop-1", "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-s2"},
            provider_id="p1", t=T0 + 6,
        )
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 6)["warm_cards"]), 1)
        CLP.handle_provider_ack(
            pid, {"op_id": "stop-2", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-s2"},
            provider_id="p1", t=T0 + 7,
        )
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["warm_cards"]), 0)

    def test_grab_control_guards_and_daemon_new_never_blind_retries(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python t.py", alice, t=T0)
        rng = random.Random(5)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        tid = d1["task_id"]
        # submitting 阶段严禁草率 cancel / pause，必须先对账
        with self.assertRaises(CLP.ColabPoolError) as c1:
            CLP.control_colab_grab_task(pid, "cancel", tid, who=alice, t=T0 + 1)
        self.assertEqual(c1.exception.code, 409)
        rec = CLP.control_colab_grab_task(pid, "reconcile", tid, who=alice, t=T0 + 2)
        self.assertTrue(rec["ok"])

        # 守护执行 `new` 遇到 SSLError 瞬断绝不盲目重试（仅调用 1 次）
        calls = {"new": 0}

        def fake_runner(argv, timeout, stdin_text):
            calls[argv[1]] = calls.get(argv[1], 0) + 1
            return 1, "", "SSLError: UNEXPECTED_EOF_WHILE_READING"

        daemon = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://primary.local"], token=prov_tok,
            state_path=self.tmp / "st2.json", runner=fake_runner,
            requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        ack = daemon.handle_command({
            "op_id": "op-new-once", "op": "new", "control_gen": 1,
            "payload": {"session_name": "labmon-pool-alice-x1", "accel": "A100", "high_mem": True},
        })
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["error_kind"], "transient")
        self.assertEqual(calls["new"], 1)
