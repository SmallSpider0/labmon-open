"""Issue #1170：Colab 池自动抢卡状态机、供给侧本机守护（labmon colab host）与手工热卡收编离线单测。"""
from __future__ import annotations

import http.client
import json
import plistlib
import random
import ssl
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import colab_cli as CC
from labmon import colab_drive as CD
from labmon import colab_host as CH
from labmon import colab_relay as CR
from labmon import colabpool as CLP
from labmon import config as CF
from labmon import store as DB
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

        # 只读 sessions 核对发现该会话其实已开出 → 先预约启动（launching），收到 launch_worker ok=True 才进 running
        ack_rec = CLP.handle_provider_ack(
            pid,
            {
                "op_id": "rec-1", "op": "sessions", "ok": True,
                "sessions": [{"name": sname, "endpoint": "m-s-1", "accel": "A100", "high_mem": True, "managed": True}],
            },
            provider_id="p1", t=T0 + 215, rng=rng,
        )
        rec0 = ack_rec["detail"]["reconciled"][0]
        self.assertEqual(rec0["action"], "launched")
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        CLP.handle_provider_ack(
            pid,
            {"op_id": rec0["op_id"], "op": "launch_worker", "ok": True, "session_name": sname},
            provider_id="p1", t=T0 + 216, rng=rng,
        )
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_absorb_cancels_grab_and_late_allocation_reassigns_or_releases(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python t1.py", alice, t=T0)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 2, t=T0)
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
        CLP.handle_provider_ack(pid, {"op_id": adopt_res["absorbed"]["op_id"], "op": "launch_worker", "ok": True, "session_name": "manual-l4"}, provider_id="p1", t=T0 + 16)
        CLP.handle_provider_ack(pid, {"op_id": late_res["op_id"], "op": "launch_worker", "ok": True, "session_name": late_sess}, provider_id="p1", t=T0 + 17)

        # 若无其他兼容待跑任务时的迟到分配 → 自动下发两阶段 stop 安全释卡
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j3 | python t3.py"], t=T0 + 20)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 4, t=T0 + 20)
        CLP.update_pool_config(pid, {"max_concurrent": 4}, who=alice, t=T0 + 20)
        live_two = [
            {"name": "manual-l4", "endpoint": "m-s-m", "accel": "L4", "high_mem": False},
            {"name": late_sess, "endpoint": "m-s-late", "accel": "A100", "high_mem": True},
        ]
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": live_two}, provider_id="p1", t=T0 + 400)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 400, rng=rng)["pools"][pid]["dispatched"][0]
        CLP.handle_provider_heartbeat(
            pid,
            {"reconciled": True, "sessions_ok": True, "sessions": [*live_two, {"name": "manual-t4", "endpoint": "m-s-t4", "accel": "T4", "high_mem": False}]},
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


class ColabHostRedteamRegressionTest(MediumTest):
    """红队审计 P0/P1/P2 与真机 Colab 0.8.0 专项盲区回归单测。"""

    def test_p0_01_launch_worker_two_phase_token_and_failure_rollback(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(1))["pools"][pid]["dispatched"][0]
        res = CLP.handle_grab_new_result(
            pid, d1["op_id"], {"ok": True, "session_name": d1["session_name"], "accel": "A100", "high_mem": True}, t=T0 + 5,
        )
        cmds = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"]
        self.assertEqual(len(cmds), 1)
        pl = cmds[0]["payload"]
        self.assertTrue(str(pl.get("agent_token", "")).startswith("lma_"))
        self.assertTrue(pl.get("jobs_file", "").endswith("/jobs.txt"))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        # 启动失败：释放空转租约、吊销令牌、下发 stop、任务保持 pending
        fail = CLP.handle_provider_ack(
            pid, {"op_id": res["op_id"], "op": "launch_worker", "ok": False, "session_name": d1["session_name"], "error": "boom"},
            provider_id="p1", t=T0 + 8,
        )
        self.assertEqual(fail["detail"]["action"], "releasing")
        self.assertIsNone(AG.token_info(pl["host_id"]))
        self.assertEqual(CLP.active_pool_hosts(pid), set())
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")

    def test_p0_02_duplicate_new_ack_idempotent_no_false_release(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(2))["pools"][pid]["dispatched"][0]
        body = {"ok": True, "session_name": d1["session_name"], "accel": "A100", "high_mem": True}
        r1 = CLP.handle_grab_new_result(pid, d1["op_id"], body, t=T0 + 5)
        r2 = CLP.handle_grab_new_result(pid, d1["op_id"], body, t=T0 + 6)
        self.assertEqual(r1["action"], "launched")
        self.assertTrue(r2.get("idempotent_replay"))
        self.assertNotEqual(r2.get("action"), "released_late")
        cards = CLP.get_pool_host_view(pid, who=alice, t=T0 + 6)["warm_cards"]
        self.assertEqual(cards[0]["state"], "launching")

    def test_p0_03_sessions_failure_and_orphan_keep_needs_reconcile(self) -> None:
        _, err_bad = CH.parse_colab_sessions("unexpected garbage output\n", rc=0)
        self.assertIsNotNone(err_bad)
        orph, err_o = CH.parse_colab_sessions("[?] m-s-x | Hardware: T4 | Shape: STANDARD | Variant: GPU\n", rc=0)
        self.assertIsNone(err_o)
        self.assertEqual((len(orph), orph[0]["name"]), (1, "?"))

        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(3))["pools"][pid]["dispatched"][0]
        CLP.handle_grab_new_result(pid, d1["op_id"], {"ok": False, "error_kind": "timeout"}, t=T0 + 10)
        # 1) sessions 查询失败（ok=False）不得解除冻结
        CLP.handle_provider_ack(pid, {"op_id": "rec-f", "op": "sessions", "ok": False, "sessions": []}, provider_id="p1", t=T0 + 15)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 2) 含 ? 孤儿会话也不得解除冻结重开第二台 VM
        CLP.handle_provider_ack(
            pid, {"op_id": "rec-q", "op": "sessions", "ok": True, "sessions": [{"name": "?", "endpoint": "m-s-q", "accel": "T4"}]},
            provider_id="p1", t=T0 + 20,
        )
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 20)["grab"]["tasks"][0]["status"], "needs_reconcile")

    def test_p1_01_inflight_session_in_heartbeat_not_stolen_by_absorb(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(4))["pools"][pid]["dispatched"][0]
        # 会话在 new 回执之前提前出现在心跳：不应被建为 warm_idle 抢跑 Absorb
        CLP.handle_provider_heartbeat(
            pid,
            {"reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "endpoint": "m-s-1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)
        self.assertEqual(view["warm_cards"], [])
        self.assertEqual(view["grab"]["tasks"][0]["status"], "submitting")

    def test_p1_02_03_adopt_respects_max_concurrent_and_repeat_is_idempotent(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 2, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j2 | python b.py"], t=T0)
        CLP.handle_provider_heartbeat(
            pid,
            {
                "reconciled": True, "sessions_ok": True,
                "sessions": [
                    {"name": "m1", "endpoint": "e1", "accel": "L4", "high_mem": False},
                    {"name": "m2", "endpoint": "e2", "accel": "L4", "high_mem": False},
                ],
            },
            provider_id="p1", t=T0 + 5,
        )
        a1 = CLP.adopt_manual_session(pid, "m1", who=alice, t=T0 + 6)
        self.assertEqual(a1["absorbed"]["job_name"], "j1")
        # 重复收编 m1 严格幂等且不覆盖 launching 状态
        a1_dup = CLP.adopt_manual_session(pid, "m1", who=alice, t=T0 + 7)
        self.assertTrue(a1_dup.get("already_adopted"))
        self.assertEqual(a1_dup["card"]["state"], "launching")
        # 收编第二张热卡 m2：因 max_concurrent=1 已满，严禁超发绑定 j2
        a2 = CLP.adopt_manual_session(pid, "m2", who=alice, t=T0 + 8)
        self.assertIsNone(a2["absorbed"])
        self.assertEqual(a2["card"]["state"], "warm_idle")

    def test_p1_04_outbox_redeliver_restart_and_daemon_pending_acks(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        AG.provider_enqueue(pid, "ping", {}, op_id="op-outbox-1", control_gen=1, t=T0)
        p1 = AG.provider_poll(pid, timeout=0.0, t=T0 + 1, redeliver_s=30.0)["commands"]
        self.assertEqual(len(p1), 1)
        # 未 ACK 且未超时时不重复投递；超过 redeliver_s 后同 op_id 自动重投
        self.assertEqual(AG.provider_poll(pid, timeout=0.0, t=T0 + 10, redeliver_s=30.0)["commands"], [])
        # 清空内存通道模拟看板进程重启，验证从磁盘持久化 outbox 恢复并重投
        AG._PROV_HUBS.clear()
        p2 = AG.provider_poll(pid, timeout=0.0, t=T0 + 40, redeliver_s=30.0)["commands"]
        self.assertEqual([c["op_id"] for c in p2], ["op-outbox-1"])
        AG.provider_ack(pid, {"op_id": "op-outbox-1", "op": "ping", "ok": True}, provider_id="p1", t=T0 + 41)
        self.assertEqual(AG.provider_poll(pid, timeout=0.0, t=T0 + 100, redeliver_s=30.0)["commands"], [])

        # 守护侧 ACK 遇到 503 时持久化进 pending_acks，下轮自动补发成功后清除
        calls = {"ack": 0}
        def fake_req(base, method, path, body, timeout):
            if path == "/api/colab/provider/ack":
                calls["ack"] += 1
                return (503, {"error": "down"}) if calls["ack"] == 1 else (200, {"ok": True})
            return 200, {"ok": True, "commands": []}
        st_p = self.tmp / "ack_state.json"
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p,
            runner=lambda a, to, si: (0, "", ""), requester=fake_req, clock=lambda: T0 + 50, sleep=lambda _: None,
        )
        d.reconciled = True
        d.handle_command({"op_id": "op-a1", "op": "ping", "control_gen": 1, "payload": {}})
        self.assertEqual(len(CH.ProviderLocalState(st_p, pid).pending_ack_items()), 1)
        d.poll_once()
        self.assertEqual(len(CH.ProviderLocalState(st_p, pid).pending_ack_items()), 0)

    def test_p1_05_06_releasing_retry_alert_and_disappeared_card_convergence(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-z1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        CLP.handle_provider_ack(pid, {"op_id": card["launch_op_id"], "op": "launch_worker", "ok": True, "session_name": "labmon-pool-alice-z1"}, provider_id="p1", t=T0 + 6)
        self.assertEqual(len(CLP.active_pool_hosts(pid)), 1)
        # 连续 2 次完整有效快照消失 → 统一收敛 attempt、lease 与 job 释放槽位（P1-06）
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 10)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 20)
        self.assertEqual(CLP.active_pool_hosts(pid), set())
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 20)["warm_cards"], [])

        # releasing 停卡连续失败 3 次：按退避重排、到点重试并发告警（P1-05）
        CLP.update_pool_config(pid, {"idle_release_s": 0}, who=alice, t=T0 + 30)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]},
            provider_id="p1", t=T0 + 31,
        )
        with mock.patch.object(CLP, "_notify_colab_grab") as notify_m:
            for idx in range(3):
                CLP.handle_provider_ack(
                    pid, {"op_id": f"st-f-{idx}", "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-r9", "error": "net"},
                    provider_id="p1", t=T0 + 35 + idx, rng=random.Random(idx),
                )
            notify_m.assert_called_once()
        AG.provider_poll(pid, timeout=0.0, t=T0 + 39)
        CLP.colab_grab_tick(pid, t=T0 + 1000)
        retry_stops = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 1001)["commands"] if c["op"] == "stop"]
        self.assertTrue(retry_stops)

    def test_p1_07_launch_timeout_and_keepalive_dead_converge(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-to1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        # 超过 launch_deadline 未上线：释放预留并转 releasing 发 stop
        AG.provider_poll(pid, timeout=0.0, t=T0 + 6)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-to1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + CLP.GRAB_LAUNCH_GRACE_S + 20,
        )
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 400)["warm_cards"][0]["state"], "releasing")

        # 守护保活返回 alive=False 时主动发 keepalive ack 触发服务端止损
        sent: list[dict] = []
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ka.json",
            runner=lambda a, to, si: (0, "", ""),
            requester=lambda b, m, p, bd, to: (sent.append(dict(bd or {})), (200, {"ok": True}))[1],
            clock=lambda: T0 + 1000, sleep=lambda _: None,
        )
        d.state.note_managed_session("labmon-pool-alice-ka1", {"managed": True, "remote_pid": 99, "last_keepalive_at": T0})
        with mock.patch.object(CR, "exec_remote", return_value={"alive": False}):
            d.keepalive_due_sessions()
        self.assertTrue(any(x.get("op") == "keepalive" and x.get("alive") is False for x in sent))

    def test_p1_08_09_queue_pos_par_deps_and_real_drive_sync_signature(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["first | python 1.py", "second | python 2.py # after=first"], t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["urgent | python u.py"], before="first", t=T0 + 5)
        # --before 重排 pos 绝对优先于 created_at
        CLP.colab_grab_tick(pid, t=T0 + 10, rng=random.Random(1))
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 10)
        self.assertEqual(view["grab"]["tasks"][0]["job_name"], "urgent")
        # second 依赖 first（未完成），排除 urgent/first 时不得被调度
        with DB.colab_read_conn() as conn:
            assert conn is not None
            jrows = conn.execute("SELECT name, job_id FROM colab_jobs WHERE pool_id = ?", (pid,)).fetchall()
            jmap = {str(n): int(i) for n, i in jrows}
            self.assertIsNone(CLP._next_queued_job_in_conn(conn, pid, exclude_job_ids={jmap["urgent"], jmap["first"]}, now=T0 + 10))

        # P1-09：验证真实 CD.run_remote_drive_action 签名调用零 TypeError
        rconf = self.tmp / "rclone.conf"
        rconf.write_text(
            '[gd]\ntype = drive\ntoken = {"access_token":"ya29.fake_short_tok","expiry":"2099-01-01T00:00:00Z"}\n',
            encoding="utf-8",
        )
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "drv.json",
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            drive_auth=CD.DriveAuthProvider(remote="gd", rclone_conf=rconf, env={}, clock=lambda: T0),
            clock=lambda: T0, sleep=lambda _: None,
        )
        d.state.note_managed_session("labmon-pool-alice-d1", {"managed": True})
        with mock.patch.object(CD.CR, "exec_source_with_env", return_value={"ok": True, "files": 1}):
            ack = d.handle_command({"op_id": "op-drv-1", "op": "drive_sync", "payload": {"session_name": "labmon-pool-alice-d1", "action": "pull", "args": {"remote_dir": "a", "local_dir": "/tmp/a"}}})
        self.assertTrue(ack["ok"])

    def test_p2_all_banner_proxy_usage_controls_counts_and_zero_write_hb(self) -> None:
        # P2-02 + ProxyError + 大写 V5E1 不带 --high-mem
        ansi_banner = (
            "\x1b[33mA new version of colab-cli is available: 0.8.2\x1b[0m\n"
            "You can run 'colab update --install' to update.\n"
            "Run 'pip install --upgrade google-colab-cli' to update.\n"
            "[s1] m-s-1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n"
        )
        sess, perr = CH.parse_colab_sessions(ansi_banner, rc=0)
        self.assertIsNone(perr)
        self.assertEqual(sess[0]["name"], "s1")
        self.assertEqual(CC.classify_error("ProxyError: Cannot connect to proxy", command="stop"), "transient")
        self.assertNotIn("--high-mem", CH.build_colab_new_argv("colab", "labmon-pool-a-1", accel="V5E1", high_mem=True))

        # P2-03 + P2-04 + 切主整池冻结 + P2-05 + P2-07
        pid, alice, prov_tok = _seed_pool_env(self)
        CLP.add_member(pid, "bob", who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(8))["pools"][pid]["dispatched"][0]
        # 手工 reconcile 对 submitting 立即转 needs_reconcile
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        self.assertEqual(rec["task"]["status"], "needs_reconcile")
        CLP.handle_provider_ack(pid, {"op_id": "rec-empty", "op": "sessions", "ok": True, "sessions": []}, provider_id="p1", t=T0 + 3)
        # 改 targets 刷新未提交任务 + cancel 抑制下一轮重建
        CLP.update_colab_grab_settings(pid, {"targets": [{"accel": "T4", "high_mem": False}]}, who=alice, t=T0 + 4)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 4)["grab"]["tasks"][0]["targets"], [{"accel": "T4", "high_mem": False}])
        CLP.control_colab_grab_task(pid, "cancel", d1["task_id"], who=alice, t=T0 + 5)
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 6, rng=random.Random(8))["pools"][pid]["dispatched"], [])
        # P2-05 池主与成员计数完全一致 + P2-07 稳定心跳不递增队列版本
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "man-1", "endpoint": "e1", "accel": "T4"}]},
            provider_id="p1", t=T0 + 10,
        )
        ov_a = next(p for p in CLP.overview_pools_for_user(alice) if p["pool_id"] == pid)
        ov_b = next(p for p in CLP.overview_pools_for_user(_ident("bob")) if p["pool_id"] == pid)
        self.assertEqual(ov_a["adoptable_sessions_count"], ov_b["adoptable_sessions_count"])
        sig1 = DB.colab_queue_sig()
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "man-1", "endpoint": "e1", "accel": "T4"}]},
            provider_id="p1", t=T0 + 20,
        )
        self.assertEqual(DB.colab_queue_sig(), sig1)
        # P2-06 BoardTransport 支持 {url, ctx}
        ctx = ssl.create_default_context()
        tr = CH.BoardTransport([], prov_tok, servers=[{"url": "https://a.local", "ctx": ctx}])
        self.assertIs(tr._ssl_ctx(0, "https://a.local"), ctx)

    def test_p2_01_06_usage_push_lease_freeze_and_502_backoff(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        # 切主整池冻结：不新建也不派发新抢卡，直至 unfreeze
        with mock.patch.object(LS, "ident", return_value="other-node"):
            CLP.colab_grab_tick(pid, t=T0, rng=random.Random(1))
            CLP.colab_grab_tick(pid, t=T0 + 5, rng=random.Random(1))
            self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 10, rng=random.Random(1))["pools"][pid]["dispatched"], [])
        CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 12)
        self.assertFalse(CLP.get_pool_host_view(pid, who=alice, t=T0 + 12)["grab"]["lease_frozen"])

        # P2-01 new 成功与 stop 确认后 usage 真正随心跳发给看板
        hb_usages: list[dict] = []
        def fake_req(base, method, path, body, timeout):
            if path == "/api/colab/provider/heartbeat" and isinstance(body, dict) and body.get("usage"):
                hb_usages.append(dict(body["usage"]))
            return 200, {"ok": True}
        def fake_runner(argv, timeout, stdin_text):
            sub = argv[1]
            if sub == "new":
                return 0, "", ""
            if sub == "sessions":
                return 0, "[labmon-pool-alice-u1] m-s-u1 | Hardware: T4 | Shape: STANDARD | Variant: GPU\n", ""
            if sub == "usage":
                return 0, "Current balance: 77.50 CU\nUsage rate: 1.50 CU/hr\nActive assignments: 1\n", ""
            return 0, "", ""
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "u.json",
            runner=fake_runner, requester=fake_req, clock=lambda: T0 + 20, sleep=lambda _: None,
        )
        ack = d.handle_command({"op_id": "op-u1", "op": "new", "control_gen": 1, "payload": {"session_name": "labmon-pool-alice-u1", "accel": "T4"}})
        self.assertTrue(ack["ok"])
        self.assertEqual(hb_usages[-1]["balance"], 77.5)

        # P2-06 持续 502 时 run_forever 走指数退避而非忙等
        sleeps: list[float] = []
        d2 = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "bo.json",
            runner=fake_runner, requester=lambda b, m, p, bd, to: (502, {"error": "bad gateway"}),
            clock=lambda: T0 + 30, sleep=lambda s: (sleeps.append(s), d2.stop_ev.set() if len(sleeps) >= 3 else None)[1],
        )
        d2.reconciled = True
        d2.run_forever(once=False)
        self.assertEqual(sleeps[:3], [2.0, 4.0, 8.0])
