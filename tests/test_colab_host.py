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
            {"op_id": rec0["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": sname, "instance_id": rec0["instance_id"]},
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
        CLP.handle_provider_ack(
            pid,
            {"op_id": adopt_res["absorbed"]["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": "manual-l4", "instance_id": adopt_res["absorbed"]["instance_id"]},
            provider_id="p1", t=T0 + 16,
        )
        CLP.handle_provider_ack(
            pid,
            {"op_id": late_res["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": late_sess, "instance_id": late_res["instance_id"]},
            provider_id="p1", t=T0 + 17,
        )

        # 若无其他兼容待跑任务时的迟到分配 → 自动下发两阶段 stop 安全释卡
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j3 | python t3.py"], t=T0 + 20)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 4, t=T0 + 20)
        CLP.update_pool_config(pid, {"max_concurrent": 4}, who=alice, t=T0 + 20)
        live_two = [
            {"name": "manual-l4", "endpoint": "m-s-m", "accel": "L4", "high_mem": False},
            {"name": late_sess, "endpoint": "m-s-late", "accel": "A100", "high_mem": True},
        ]
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": live_two}, provider_id="p1", t=T0 + 400)
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 400)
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
        CLP.update_pool_config(pid, {"idle_release_s": 0}, who=alice, t=T0 + 4)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sample_id": "s-2ph-1", "sample_seq": 1, "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-s2", "endpoint": "m-s-2", "accel": "T4", "managed": True}]},
            provider_id="p1", t=T0 + 5,
        )
        stop_op = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]["stop_op_id"]
        CLP.handle_provider_ack(
            pid, {"op_id": stop_op, "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-s2"},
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
        # 磁盘 outbox 绝不落明文 agent_token（P1-N08），仅在 poll 内存响应瞬间按需物化
        outbox_raw = AG._provider_outbox_file(pid).read_text(encoding="utf-8")
        self.assertNotIn("lma_", outbox_raw)
        cmds = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"]
        self.assertEqual(len(cmds), 1)
        pl = cmds[0]["payload"]
        self.assertTrue(str(pl.get("agent_token", "")).startswith("lma_"))
        self.assertTrue(pl.get("jobs_file", "").endswith("/jobs.txt"))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        # 启动失败：释放空转租约、吊销令牌、下发 stop、任务保持 pending
        fail = CLP.handle_provider_ack(
            pid,
            {"op_id": res["launch_op_id"], "op": "launch_worker", "ok": False, "session_name": d1["session_name"], "instance_id": res["instance_id"], "error": "boom"},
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
        CLP.handle_provider_ack(
            pid,
            {"op_id": card["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": "labmon-pool-alice-z1", "instance_id": card["instance_id"]},
            provider_id="p1", t=T0 + 6,
        )
        self.assertEqual(len(CLP.active_pool_hosts(pid)), 1)
        # 单次空快照绝不误杀（P0-N01），连续 2 次独立新快照消失才收敛释放槽位（P1-06）
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-z1-1", "sample_seq": 1, "observed_at": T0 + 10, "sessions": []}, provider_id="p1", t=T0 + 10)
        self.assertEqual(len(CLP.active_pool_hosts(pid)), 1)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-z1-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": []}, provider_id="p1", t=T0 + 20)
        self.assertEqual(CLP.active_pool_hosts(pid), set())
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 20)["warm_cards"], [])

        # releasing 停卡连续失败 3 次：按退避重排、到点重试并发告警（P1-05 / P2-R02）
        CLP.update_pool_config(pid, {"idle_release_s": 0}, who=alice, t=T0 + 30)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r9-1", "sample_seq": 3, "observed_at": T0 + 31,
                  "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]},
            provider_id="p1", t=T0 + 31,
        )
        with mock.patch.object(CLP, "_notify_colab_grab") as notify_m:
            cur_t = T0 + 35
            for idx in range(3):
                cur_stop = CLP.get_pool_host_view(pid, who=alice, t=cur_t)["warm_cards"][0]["stop_op_id"]
                CLP.handle_provider_ack(
                    pid, {"op_id": cur_stop, "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-r9", "error": "net"},
                    provider_id="p1", t=cur_t, rng=random.Random(idx),
                )
                if idx < 2:
                    cur_t += 600
                    AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]}, provider_id="p1", t=cur_t)
                    CLP.colab_grab_tick(pid, t=cur_t)
            notify_m.assert_called_once()
        AG.provider_poll(pid, timeout=0.0, t=cur_t + 1)
        cur_t += 1000
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]}, provider_id="p1", t=cur_t)
        CLP.colab_grab_tick(pid, t=cur_t)
        retry_stops = [c for c in AG.provider_poll(pid, timeout=0.0, t=cur_t + 1)["commands"] if c["op"] == "stop"]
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
        fake_colab = self.tmp / "fake-colab"
        fake_colab.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_colab.chmod(0o755)
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "drv.json",
            colab_bin=str(fake_colab),
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            drive_auth=CD.DriveAuthProvider(remote="gd", rclone_conf=rconf, env={}, clock=lambda: T0),
            clock=lambda: T0, sleep=lambda _: None,
        )
        d.state.note_managed_session("labmon-pool-alice-d1", {"managed": True})
        with mock.patch.object(CD.CR, "exec_source_with_env", return_value={"ok": True, "files": 1}):
            ack = d.handle_command({
                "op_id": "op-drv-1", "op": "drive_sync",
                "payload": {
                    "session_name": "labmon-pool-alice-d1", "action": "pull",
                    "args": {"pool_root": "labmon-pool", "user": "alice", "remote_spec": "gd:labmon-pool/shared/datasets/a", "dest_dir": "/tmp/a"},
                },
            })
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
        # 手工 reconcile 对 submitting 立即转 needs_reconcile，并校验真实 reconcile_op_id
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        self.assertEqual(rec["task"]["status"], "needs_reconcile")
        CLP.handle_provider_ack(
            pid,
            {"op_id": rec["task"]["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [], "attempt_op_id": d1["op_id"]},
            provider_id="p1", t=T0 + 3,
        )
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


class ColabHostSystemConvergenceTest(MediumTest):
    """#578 第二轮系统级收敛回归单测：覆盖 3 P0 + 8 P1 + 4 P2 + 3 个盲区故障注入。"""

    def test_p0_n01_n02_n03_snapshot_seq_reconcile_dedup_and_keepalive_probe_err(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-sq1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        CLP.handle_provider_ack(
            pid, {"op_id": card["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": "labmon-pool-alice-sq1", "instance_id": card["instance_id"]},
            provider_id="p1", t=T0 + 6,
        )
        # P0-N01：单次空快照消费一次（missing_count=1），连续 tick 绝不重复消费旧 snapshot_seq 误杀
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-sq1-1", "sample_seq": 1, "observed_at": T0 + 10, "sessions": []}, provider_id="p1", t=T0 + 10)
        CLP.colab_grab_tick(pid, t=T0 + 11)
        CLP.colab_grab_tick(pid, t=T0 + 12)
        wc1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 12)["warm_cards"]
        self.assertEqual((len(wc1), wc1[0]["missing_count"], len(CLP.active_pool_hosts(pid))), (1, 1, 1))
        # P0-N03：保活 ProbeError 仅计 probe_error_count 不停卡；process_dead 才转 releasing
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ka_err.json",
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            clock=lambda: T0 + 15, sleep=lambda _: None,
        )
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("net blip", kind="transient")):
            kr = d._keepalive_one("ka-1", {"session_name": "labmon-pool-alice-sq1", "remote_pid": 77})
        self.assertEqual((kr["status"], kr["alive"]), ("probe_error", None))
        CLP.handle_provider_ack(pid, {"op_id": "ka-pe-1", "op": "keepalive", "ok": False, "status": "probe_error", "alive": None, "session_name": "labmon-pool-alice-sq1"}, provider_id="p1", t=T0 + 16)
        wc_pe = CLP.get_pool_host_view(pid, who=alice, t=T0 + 16)["warm_cards"][0]
        self.assertEqual((wc_pe["state"], wc_pe["probe_error_count"]), ("busy", 1))
        CLP.handle_provider_ack(pid, {"op_id": "ka-pd-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-sq1"}, provider_id="p1", t=T0 + 17)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 17)["warm_cards"][0]["state"], "releasing")
        # P0-N01：第 2 次独立空快照（且晚于 releasing_since）推进水位后彻底收敛释放
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-sq1-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": []}, provider_id="p1", t=T0 + 20)
        self.assertEqual(CLP.active_pool_hosts(pid), set())

    def test_p0_n02_p2_03_stale_sessions_replay_and_inflight_ops_guard(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        rng = random.Random(19)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 5)
        rec_op = rec["task"]["reconcile_op_id"]
        # P2-03：守护仍有该 attempt_op_id 在途（inflight_ops）时，空 sessions 不解除 needs_reconcile
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": [d1["op_id"]]}, provider_id="p1", t=T0 + 6)
        CLP.handle_provider_ack(pid, {"op_id": rec_op, "op": "sessions", "ok": True, "sessions": [], "attempt_op_id": d1["op_id"], "inflight_ops": [d1["op_id"]]}, provider_id="p1", t=T0 + 7)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 清除 inflight_ops 后用新 reconcile_op 解除冻结，进入第二轮 submitting
        rec2 = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 10)
        rec_op2 = rec2["task"]["reconcile_op_id"]
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 11)
        CLP.handle_provider_ack(pid, {"op_id": rec_op2, "op": "sessions", "ok": True, "sessions": [], "attempt_op_id": d1["op_id"], "inflight_ops": []}, provider_id="p1", t=T0 + 12)
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 400)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 400, rng=rng)["pools"][pid]["dispatched"][0]
        self.assertNotEqual(d2["op_id"], d1["op_id"])
        # P0-N02：重放旧 rec_op2 返回 idempotent_replay 且绝不重置第二轮 submitting
        rep = CLP.handle_provider_ack(pid, {"op_id": rec_op2, "op": "sessions", "ok": True, "sessions": [], "attempt_op_id": d1["op_id"]}, provider_id="p1", t=T0 + 405)
        self.assertTrue(rep["detail"].get("idempotent_replay"))
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 405)["grab"]["tasks"][0]["status"], "submitting")

    def test_p0_01_p1_n01_n02_p2_n03_real_online_atomic_commit_and_job_id_guard(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(21))["pools"][pid]["dispatched"][0]
        res = CLP.handle_grab_new_result(pid, d1["op_id"], {"ok": True, "session_name": d1["session_name"], "accel": "A100", "high_mem": True}, t=T0 + 5)
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid, lop = polled["payload"]["host_id"], polled["payload"]["instance_id"], res["launch_op_id"]
        # P1-N02：launching 期间 queue_rm 拒绝 409
        with self.assertRaises(CLP.ColabPoolError) as ce:
            CLP.queue_rm(alice, "proj-a", pid, "jobs.txt", ["j1"], t=T0 + 6)
        self.assertEqual(ce.exception.code, 409)
        # P0-01：仅收到 launch_worker ok=True（online=False）时保持 launching、launch_deadline 仍在、任务仍 pending
        ack1 = CLP.handle_provider_ack(pid, {"op_id": lop, "op": "launch_worker", "ok": True, "online": False, "session_name": d1["session_name"], "instance_id": iid}, provider_id="p1", t=T0 + 7)
        self.assertTrue(ack1["detail"].get("awaiting_online"))
        wc = CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["warm_cards"][0]
        self.assertEqual(wc["state"], "launching")
        self.assertGreater(float(wc.get("launch_deadline") or 0), T0 + 7)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        # 错 instance_id 串台回执被拒
        wrong = CLP.handle_provider_ack(pid, {"op_id": lop, "op": "launch_worker", "ok": True, "online": True, "session_name": d1["session_name"], "instance_id": "wrong-iid"}, provider_id="p1", t=T0 + 8)
        self.assertTrue(wrong["detail"].get("ignored"))
        # 真实 EphemeralAgent 首次 sync → 单事务原子切 running/busy 并回填 ephemeral/<hid>.json（P1-N01 / P2-N03）
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 9}]}, instance_id=iid, t=T0 + 9)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 9)["warm_cards"][0]["state"], "busy")
        ep_doc = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertTrue(ep_doc.get("pool_job_id") and ep_doc.get("attempt_id"))
        # 重放同一 launch_worker ok=True ACK 时不误回滚、不吊销令牌（P1-N01）
        CLP.handle_provider_ack(pid, {"op_id": lop, "op": "launch_worker", "ok": True, "online": True, "session_name": d1["session_name"], "instance_id": iid}, provider_id="p1", t=T0 + 10)
        self.assertIsNotNone(AG.token_info(hid))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_p1_n02_exact_job_id_prevents_same_name_rebind(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python old.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-jb1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        old_jid = card["job_id"]
        # 模拟异常删掉旧 job_id 并新建同名 j1：阶段 B 严格按精确 job_id 校验，绝不错绑新 job_id
        with DB.colab_write_tx("测试替换同名任务") as conn:
            qid = conn.execute("SELECT queue_id FROM colab_jobs WHERE job_id = ?", (old_jid,)).fetchone()[0]
            conn.execute("DELETE FROM colab_jobs WHERE job_id = ?", (old_jid,))
            conn.execute("INSERT INTO colab_jobs (queue_id, pool_id, project, name, line, pos, status, submitted_by, created_at, updated_at) VALUES (?, ?, 'proj-a', 'j1', 'j1 | python new.py', 100, 'queued', 'alice', ?, ?)", (qid, pid, T0 + 6, T0 + 6))
        CLP.handle_provider_ack(
            pid, {"op_id": card["launch_op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": "labmon-pool-alice-jb1", "instance_id": card["instance_id"]},
            provider_id="p1", t=T0 + 7,
        )
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")

    def test_p1_n05_pre_register_fail_3_trips_without_renewing_idle(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python run.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-rf1", "endpoint": "e2", "accel": "L4"}]},
            provider_id="p1", t=T0 + 20,
        )
        with mock.patch.object(EP, "register_agent", side_effect=RuntimeError("reg boom")), mock.patch.object(CLP, "_notify_colab_grab") as notify_m:
            for step in range(3):
                AG.provider_poll(pid, timeout=0.0, t=T0 + 21 + step * 10)
                if step < 2:
                    wc_s = CLP.get_pool_host_view(pid, who=alice, t=T0 + 22 + step * 10)["warm_cards"][0]
                    self.assertEqual(wc_s["idle_since"], T0 + 20)
                    CLP.handle_provider_heartbeat(
                        pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-rf1", "endpoint": "e2", "accel": "L4"}]},
                        provider_id="p1", t=T0 + 25 + step * 10,
                    )
            notify_m.assert_called_once()
        wc_end = CLP.get_pool_host_view(pid, who=alice, t=T0 + 60)["warm_cards"][0]
        self.assertEqual(wc_end["state"], "releasing")

    def test_p1_n03_normal_finish_persists_done_and_unblocks_downstream(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py # after=j1"], t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-ok1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        # 1) 首次同步确认上线
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # 2) 任务正常完成 rc=0 后，即便随后会话消失或调用 confirm_instance_stopped 也绝不误标 killed/143
        EP.sync_agent_state(
            hid, status={"running": []},
            usage=[{"name": "j1", "project": "proj-a", "rc": 0, "t0": T0 + 7, "t1": T0 + 30}],
            instance_id=iid, t=T0 + 30,
        )
        CLP.confirm_instance_stopped(hid, iid, t=T0 + 35)
        rows = {r["name"]: r for r in CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"]}
        self.assertEqual((rows["j1"]["status"], rows["j1"]["rc"]), ("done", 0))
        with DB.colab_read_conn() as conn:
            assert conn is not None
            nxt = CLP._next_queued_job_in_conn(conn, pid, now=T0 + 36)
            self.assertIsNotNone(nxt)
            self.assertEqual(nxt["job_name"], "j2")

    def test_p1_n04_n08_p2_n01_n02_tx_outbox_cleanup_and_stop_dedup(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(31))["pools"][pid]["dispatched"][0]
        body = {"ok": True, "session_name": d1["session_name"], "accel": "A100", "high_mem": True}
        # P1-N04 & P2-N01：注入 provider_enqueue 首次抛错（事务内留存 pending_outbox，吞错保活）；重放同 op_id 响应字段一致且自动补刷
        with mock.patch.object(AG, "provider_enqueue", side_effect=RuntimeError("outbox fail")):
            r_first = CLP.handle_grab_new_result(pid, d1["op_id"], body, t=T0 + 5)
        self.assertEqual(r_first.get("op_id"), d1["op_id"])
        rep = CLP.handle_grab_new_result(pid, d1["op_id"], body, t=T0 + 6)
        self.assertTrue(rep.get("idempotent_replay") and rep.get("op_id") == d1["op_id"] and rep.get("launch_op_id") == r_first.get("launch_op_id"))
        # 磁盘零明文令牌（P1-N08），poll 内存返回带有效令牌
        self.assertNotIn("lma_", AG._provider_outbox_file(pid).read_text(encoding="utf-8"))
        cmds = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 7)["commands"] if c["op"] == "launch_worker"]
        self.assertEqual(len(cmds), 1)
        self.assertTrue(cmds[0]["payload"]["agent_token"].startswith("lma_"))
        # P2-N02 / P2-R05：releasing 重试停卡（推进时间前刷新心跳保持在线）作废旧 stop_op_id，outbox 同一会话至多 1 条活跃 stop
        fail_lw = CLP.handle_provider_ack(pid, {"op_id": rep["launch_op_id"], "op": "launch_worker", "ok": False, "session_name": d1["session_name"], "instance_id": rep["instance_id"]}, provider_id="p1", t=T0 + 8)
        old_stop_op = fail_lw["detail"]["stop_op_id"]
        CLP.handle_provider_ack(pid, {"op_id": old_stop_op, "op": "stop", "ok": False, "confirmed": False, "session_name": d1["session_name"]}, provider_id="p1", t=T0 + 9)
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "endpoint": "e1", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=T0 + 300)
        CLP.colab_grab_tick(pid, t=T0 + 300)
        stops = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 301)["commands"] if c["op"] == "stop" and c["payload"]["session_name"] == d1["session_name"]]
        self.assertEqual(len(stops), 1)
        self.assertNotEqual(stops[0]["op_id"], old_stop_op)
        # P1-N04：confirm_instance_stopped 首次失败留存 pending_cleanups，下轮 flush_pool_side_effects 自动补跑释放租约
        with mock.patch.object(CLP, "confirm_instance_stopped", side_effect=RuntimeError("cleanup fail")):
            CLP.handle_provider_ack(pid, {"op_id": stops[0]["op_id"], "op": "stop", "ok": True, "confirmed": True, "session_name": d1["session_name"]}, provider_id="p1", t=T0 + 305)
        CLP.flush_pool_side_effects(pid, t=T0 + 306)
        self.assertEqual(CLP.active_pool_hosts(pid), set())

    def test_p1_n04_daemon_launch_worker_restart_reconcile_idempotent(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        st_path = self.tmp / "lw_restart.json"
        lstate = CH.ProviderLocalState(st_path, pid)
        lstate.mark_inflight("lw-crash-1", {"op": "launch_worker", "session_name": "labmon-pool-alice-c1", "host_id": "h-c1", "instance_id": "i-c1", "log": "/tmp/a.log"})
        acked: list[dict] = []
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_path,
            runner=lambda a, to, si: (0, "[labmon-pool-alice-c1] m-s-c1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", "") if a[1] == "sessions" else (0, "Current balance: 50 CU\n", ""),
            requester=lambda b, m, p, bd, to: (acked.append(dict(bd or {})) if p == "/api/colab/provider/ack" else None, (200, {"ok": True}))[1],
            clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        with mock.patch.object(CR, "exec_remote", return_value={"alive": True, "pid": 4321}) as ex_m:
            rec = d.reconcile_on_startup()
        self.assertTrue(rec["ok"])
        lw_ack = next(a for a in acked if a.get("op_id") == "lw-crash-1")
        self.assertTrue(lw_ack["ok"] and lw_ack["reconciled"] and lw_ack["pid"] == 4321)
        # 重投同 op_id 命中已完成幂等表，绝不再调用 launch_detached
        ex_m.reset_mock()
        replay = d.handle_command({"op_id": "lw-crash-1", "op": "launch_worker", "payload": {"session_name": "labmon-pool-alice-c1"}})
        self.assertTrue(replay["ok"])
        ex_m.assert_not_called()

    def test_p1_n06_blindspot3_lease_switch_freezes_poll_and_reconcile(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(41))["pools"][pid]["dispatched"][0]
        # 触发真实切主：旧主遗留的 new 在 outbox 中，切主后必须冻结整池、拦截 poll 且对账不发新 launch_worker
        with mock.patch.object(LS, "ident", return_value="new-primary-node"):
            tick_r = CLP.colab_grab_tick(pid, t=T0 + 10, rng=random.Random(41))["pools"][pid]
            self.assertEqual(tick_r.get("lease_switched"), 1)
            self.assertTrue(CLP.is_pool_lease_frozen(pid))
            self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 11)["commands"] if c["op"] in ("new", "launch_worker")], [])
            ack = CLP.handle_provider_ack(
                pid, {"op_id": "rec-fz", "op": "sessions", "ok": True, "attempt_op_id": d1["op_id"],
                      "sessions": [{"name": d1["session_name"], "endpoint": "m-s-f", "accel": "A100", "high_mem": True}]},
                provider_id="p1", t=T0 + 12,
            )
            self.assertEqual(ack["detail"]["reconciled"][0]["action"], "frozen_held")
            self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 13)["commands"] if c["op"] == "launch_worker"], [])

    def test_p1_01_02_08_n07_p2_04_adopt_409_slot_pos_deps_and_config_sync(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=T0)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(51))["pools"][pid]["dispatched"][0]
        # P1-08：par=1 时已有 1 条 submitting 绝不再派第二条 new
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 1, rng=random.Random(51))["pools"][pid]["dispatched"], [])
        # P1-01：adopt_manual_session 拒绝收编在途 submitting 会话（409）
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "endpoint": "e1", "accel": "A100"}]}, provider_id="p1", t=T0 + 2)
        with self.assertRaises(CLP.ColabPoolError) as c409:
            CLP.adopt_manual_session(pid, d1["session_name"], who=alice, t=T0 + 3)
        self.assertEqual(c409.exception.code, 409)
        # P1-02：launching 预留租约仅对匹配的 expected_launch_op_id 放行复用
        res = CLP.handle_grab_new_result(pid, d1["op_id"], {"ok": True, "session_name": d1["session_name"], "accel": "A100", "high_mem": True}, t=T0 + 4)
        with DB.colab_read_conn() as conn:
            assert conn is not None
            with self.assertRaises(CLP.ColabPoolError) as ce_cap:
                CLP._check_pool_capacity_in_tx(conn, pid, res["host_id"], T0 + 4, allow_upgrade_idle_host=True, expected_launch_op_id="other-op")
            self.assertEqual(ce_cap.exception.code, 409)
            _mc, lid_ok = CLP._check_pool_capacity_in_tx(conn, pid, res["host_id"], T0 + 4, allow_upgrade_idle_host=True, expected_launch_op_id=res["launch_op_id"])
            self.assertTrue(lid_ok)
        # P1-N07：跨清单同名依赖旧失败新成功（更新更晚）应按 done 裁决
        CLP.queue_new(alice, "proj-a", pid, "q_old.txt", par=1, t=T0 + 5)
        CLP.queue_add(alice, "proj-a", pid, "q_old.txt", ["dep_x | python x.py"], t=T0 + 5)
        CLP.queue_new(alice, "proj-a", pid, "q_new.txt", par=1, t=T0 + 6)
        CLP.queue_add(alice, "proj-a", pid, "q_new.txt", ["dep_x | python x2.py"], t=T0 + 6)
        with DB.colab_write_tx("设置跨清单依赖终态") as conn:
            conn.execute("UPDATE colab_jobs SET status='failed', updated_at=? WHERE name='dep_x' AND queue_id=(SELECT queue_id FROM colab_queues WHERE jobs_name='q_old.txt')", (T0 + 10,))
            conn.execute("UPDATE colab_jobs SET status='done', updated_at=? WHERE name='dep_x' AND queue_id=(SELECT queue_id FROM colab_queues WHERE jobs_name='q_new.txt')", (T0 + 20,))
        with DB.colab_read_conn() as conn:
            assert conn is not None
            _by_q, by_proj = CLP._pool_dep_status_maps_in_conn(conn, pid)
            self.assertEqual(by_proj[("proj-a", "dep_x")], "done")
        # P2-04：未显式覆盖 grab.targets 时，update_pool_config 改 gpu_order 同步刷新 waiting 目标；unfreeze 不清 suppressed_jobs
        with DB.colab_write_tx("清空显式目标并注入 waiting 任务与抑制项") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            ps = json.loads(row[0] or "{}")
            g = ps.setdefault("grab", {})
            g["targets"] = []
            g.setdefault("tasks", []).append({"id": "g-wt", "status": "waiting", "targets": [{"accel": "A100", "high_mem": True}]})
            g.setdefault("suppressed_jobs", {})["999"] = int(T0 + 26)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        CLP.update_pool_config(pid, {"gpu_order": ["T4"]}, who=alice, t=T0 + 26)
        CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 27)
        with DB.colab_read_conn() as conn:
            assert conn is not None
            ps2 = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            wt_t = next(t for t in ps2["grab"]["tasks"] if t["id"] == "g-wt")
            self.assertEqual([x["accel"] for x in wt_t["targets"]], ["T4"])
            self.assertIn("999", ps2["grab"]["suppressed_jobs"])

    def test_p2_01_06_blindspot1_2_parse_orphan_usage_retry_and_transport_failover(self) -> None:
        # 盲区 1：空输出 / 错误混排拒绝解析；stop 复查遇 ? 孤儿会话禁 confirmed=True
        self.assertIsNotNone(CH.parse_colab_sessions("", rc=0)[1])
        self.assertIsNotNone(CH.parse_colab_sessions("[s1] m-s-1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\nProxyError: fail\n", rc=1)[1])
        self.assertIsNotNone(CH.parse_colab_sessions("[colab] No active sessions found on server.\nHTTP 401 Unauthorized\n", rc=1)[1])
        stop_res = CH.stop_colab_session(
            lambda a, to, si: (0, "[?] m-s-q | Hardware: T4 | Shape: STANDARD | Variant: GPU\n", "") if a[1] == "sessions" else (0, "ok\n", ""),
            "colab", "labmon-pool-alice-q1", wait=lambda _: None,
        )
        self.assertFalse(stop_res["confirmed"])
        # P2-01：usage_saved=False 时守护保留 _pending_usage 下轮补发
        pid, _alice, prov_tok = _seed_pool_env(self)
        hb_calls = {"n": 0}
        def hb_req(base, method, path, body, timeout):
            hb_calls["n"] += 1
            return 200, {"ok": True, "usage_saved": hb_calls["n"] >= 2}
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ur.json",
            runner=lambda a, to, si: (0, "Current balance: 66 CU\nUsage rate: 1 CU/hr\n", ""),
            requester=hb_req, clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        d.send_heartbeat(sessions=[], sessions_ok=True, include_usage=True)
        self.assertIsNotNone(d._pending_usage)
        d.send_heartbeat(sessions=[], sessions_ok=True, include_usage=False)
        self.assertIsNone(d._pending_usage)
        # P2-06 & 盲区 2：入口一超时后连续调用必切到入口二；install 未显式传 --url 不写死 --url
        seen_bases: list[str] = []
        def slow_first(base, method, path, body, timeout):
            seen_bases.append(base)
            if base == "https://bad.local":
                return 0, {"error": "timeout"}
            return 200, {"ok": True}
        tr = CH.BoardTransport(["https://bad.local", "https://good.local"], prov_tok, requester=slow_first)
        c, _ = tr.request("GET", "/api/colab/provider/poll", timeout=4.0)
        self.assertEqual((c, seen_bases), (200, ["https://bad.local", "https://good.local"]))
        args_no_url = CH.build_host_run_args(pool_id=pid, urls=[], token_file=Path("/tmp/t.tok"), with_caffeinate=False)
        self.assertNotIn("--url", args_no_url)


class ColabHostFinalAuditRegressionTest(MediumTest):
    """第三轮终审（#580）全部 3 P0 + 9 P1 + 5 P2 并发与故障注入回归单测。"""

    def test_p0_r01_multi_endpoint_redeliver_same_sample_never_kills_running(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-init-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-r01", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # 模拟同一份空采样经首入口、次入口重投及 sessions ACK 到达：全局仅消费一次，绝不误杀运行中任务
        empty_hb = {"reconciled": True, "sessions_ok": True, "sample_id": "s-empty-1", "observed_at": T0 + 15, "sessions": []}
        CLP.handle_provider_heartbeat(pid, empty_hb, provider_id="p1", t=T0 + 15)
        CLP.handle_provider_heartbeat(pid, empty_hb, provider_id="p1", t=T0 + 16)
        CLP.handle_provider_ack(pid, {"op_id": "rec-same-1", "op": "sessions", "ok": True, "sample_id": "s-empty-1", "observed_at": T0 + 15, "sessions": []}, provider_id="p1", t=T0 + 17)
        wc = CLP.get_pool_host_view(pid, who=alice, t=T0 + 17)["warm_cards"]
        self.assertEqual((len(wc), wc[0]["missing_count"]), (1, 1))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")
        # 全新第二份空采样（新 sample_id）才收敛释放
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-empty-2", "observed_at": T0 + 25, "sessions": []}, provider_id="p1", t=T0 + 25)
        self.assertEqual(CLP.active_pool_hosts(pid), set())

    def test_p0_r02_reconcile_reset_cancels_unpolled_new_no_double_alloc(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        rng = random.Random(101)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        # 首次 new 尚未被 Provider 领取 → 手工 reconcile → 空心跳解除冻结复位 waiting
        CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r02-1", "observed_at": T0 + 3, "sessions": []}, provider_id="p1", t=T0 + 3)
        # 推进到下轮巡检再派第二条 new；此时 Provider 领取必须仅拿到 1 条新 new（旧 new 已被作废）
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r02-2", "observed_at": T0 + 350, "sessions": []}, provider_id="p1", t=T0 + 350)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 350, rng=rng)["pools"][pid]["dispatched"][0]
        self.assertNotEqual(d2["op_id"], d1["op_id"])
        news = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 351)["commands"] if c["op"] == "new"]
        self.assertEqual([c["op_id"] for c in news], [d2["op_id"]])

    def test_p0_r03_p1_r06_outbox_control_gen_order_and_releasing_holds_capacity(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r03-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-r03", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        AG.provider_poll(pid, timeout=0.0, t=T0 + 6)
        # 启动超时进入 releasing，在两阶段 stop 确认消失前必须持续占槽，严禁同轮或下轮开出新卡
        t_to = T0 + CLP.GRAB_LAUNCH_GRACE_S + 20
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r03-2", "observed_at": t_to,
                  "sessions": [{"name": "labmon-pool-alice-r03", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=t_to,
        )
        self.assertEqual(CLP.colab_grab_tick(pid, t=t_to + 1, rng=random.Random(3))["pools"][pid]["dispatched"], [])
        polled = AG.provider_poll(pid, timeout=0.0, t=t_to + 2)["commands"]
        self.assertEqual([c["op"] for c in polled], ["stop"])
        # 同时间戳不同 control_gen 刻意按反向 op_id 字典序入队，验证严格按 control_gen 升序投递零 stale_gen
        AG.clear_provider(pid)
        AG.provider_enqueue(pid, "ping", {}, op_id="aaa-gen4", control_gen=4, t=t_to + 10)
        AG.provider_enqueue(pid, "ping", {}, op_id="zzz-gen3", control_gen=3, t=t_to + 10)
        AG.provider_enqueue(pid, "ping", {}, op_id="mmm-gen1", control_gen=1, t=t_to + 10)
        AG.provider_enqueue(pid, "ping", {}, op_id="bbb-gen2", control_gen=2, t=t_to + 10)
        ordered = AG.provider_poll(pid, timeout=0.0, t=t_to + 11)["commands"]
        self.assertEqual([c["control_gen"] for c in ordered], [1, 2, 3, 4])
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "gen_ord.json",
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            clock=lambda: t_to + 12, sleep=lambda _: None,
        )
        acks = [d.handle_command(c) for c in ordered]
        self.assertTrue(all(a["ok"] for a in acks))

    def test_p1_r01_r08_cross_store_recovery_sync_binding_and_cleanup_retry(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r01-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-x01", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        # P1-R01：注入 on_ephemeral_agent_synced 首次抛错，使 synced_once=True 已落盘但 SQLite 仍 launching
        with mock.patch.object(CLP, "on_ephemeral_agent_synced", side_effect=RuntimeError("db fail")):
            with self.assertRaises(RuntimeError):
                EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # 超过 launch_deadline 后巡检自动补交运行态并回填绑定，绝不永久占槽
        t_late = T0 + CLP.GRAB_LAUNCH_GRACE_S + 30
        AG.provider_record_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r01-2", "observed_at": t_late,
                                           "sessions": [{"name": "labmon-pool-alice-x01", "endpoint": "e1", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=t_late)
        CLP.colab_grab_tick(pid, t=t_late)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=t_late)["warm_cards"][0]["state"], "busy")
        # P1-R08：清空 ephemeral 关联字段模拟回填失败，后续 sync 自动自愈补齐
        doc = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        doc.pop("pool_job_id", None)
        doc.pop("attempt_id", None)
        EP._file(hid).write_text(json.dumps(doc), encoding="utf-8")
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=t_late + 5)
        doc2 = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertTrue(doc2.get("pool_job_id") and doc2.get("attempt_id"))
        # P1-R08：confirm_managed_release 抛写盘异常绝不清空 pending_cleanups，故障恢复后才清理完成
        with DB.colab_write_tx("注入 pending_cleanup") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            CLP._queue_cleanup_in_tx(ps["grab"], hid, iid, t_late + 10)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        with mock.patch.object(EP, "confirm_managed_release", side_effect=OSError("disk full")):
            r_fail = CLP.flush_pool_side_effects(pid, t=t_late + 11)
        self.assertEqual(r_fail["cleaned"], 0)
        r_ok = CLP.flush_pool_side_effects(pid, t=t_late + 12)
        self.assertEqual(r_ok["cleaned"], 1)

    def test_p1_r02_queue_move_blocks_launching_and_reuse_host_resets_synced_once(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        CLP.queue_new(alice, "proj-a", pid, "next.txt", par=1, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r02m-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-mv1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        # P1-R02：launching 期间 queue_move（跨清单与同清单重排）均拒绝 409
        with self.assertRaises(CLP.ColabPoolError) as cm1:
            CLP.queue_move(alice, "proj-a", pid, "jobs.txt", pid, "next.txt", ["j1"], t=T0 + 7)
        self.assertEqual(cm1.exception.code, 409)
        # P1-R02：复用同 host_id + instance_id 绑定新任务时，register_agent 必须重置 synced_once=False
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 8}]}, instance_id=iid, t=T0 + 8)
        self.assertTrue(json.loads(EP._file(hid).read_text(encoding="utf-8")).get("synced_once"))
        EP.register_agent({"project": "proj-a", "host_id": hid, "instance_id": iid, "colab_pool": pid, "materialized_job": "j2"}, who="alice", who_role="admin", t=T0 + 9)
        self.assertFalse(json.loads(EP._file(hid).read_text(encoding="utf-8")).get("synced_once"))

    def test_p1_r03_p2_r01_outbox_write_fail_atomic_rollback_and_cancel_tombstone(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        # P1-R03：注入 write_atomic 失败，确保 provider_enqueue 不留半完成内存记录，恢复后重启仍可完整捞出
        with mock.patch.object(AG, "write_atomic", side_effect=OSError("disk full")):
            CLP.colab_grab_tick(pid, t=T0, rng=random.Random(71))
        self.assertEqual(AG.provider_poll(pid, timeout=0.0, t=T0 + 1)["commands"][0]["op"], "new")
        # 模拟重启前已真正落盘：先清空内存通道再验证磁盘恢复
        AG.clear_provider(pid)
        with mock.patch.object(AG, "write_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                AG.provider_enqueue(pid, "ping", {}, op_id="op-disk-1", control_gen=1, t=T0 + 2)
        self.assertNotIn("op-disk-1", AG._provider_chan(pid).outbox)
        AG.provider_enqueue(pid, "ping", {}, op_id="op-disk-1", control_gen=1, t=T0 + 3)
        AG._PROV_HUBS.clear()
        self.assertEqual([c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 4)["commands"]], ["op-disk-1"])
        # P2-R01：已作废的旧 stop 写入撤销墓碑，延迟冲刷绝不复活旧 stop；当前 releasing 卡的新 stop 正常投递
        with DB.colab_write_tx("注入 releasing 热卡匹配 stop-new-4") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-s1"] = {"session_name": "labmon-pool-alice-s1", "state": "releasing", "stop_op_id": "stop-new-4"}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        AG.provider_cancel_op(pid, "stop-old-3")
        res_canc = AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-s1"}, op_id="stop-old-3", control_gen=3, t=T0 + 5)
        self.assertTrue(res_canc.get("cancelled"))
        AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-s1"}, op_id="stop-new-4", control_gen=4, t=T0 + 6)
        stops = [c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 7)["commands"] if c["op"] == "stop"]
        self.assertEqual(stops, ["stop-new-4"])

    def test_p1_r04_lease_switch_before_tick_heartbeat_and_launching_only(self) -> None:
        # 路径 A：新主首次 tick 之前直接 provider_poll 必须立即检出切主冻结并拦截旧 new
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(81))["pools"][pid]["dispatched"][0]
        with mock.patch.object(LS, "ident", return_value="new-primary-a"):
            self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 5)["commands"] if c["op"] in ("new", "launch_worker")], [])
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 5))
        # 路径 B：旧主存在 needs_reconcile，新主首次心跳先于 tick 携带会话也必须冻结并返 frozen_held
        CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 10)
        CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 11)
        with mock.patch.object(LS, "ident", return_value="new-primary-b"):
            hb = CLP.handle_provider_heartbeat(
                pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-fz-b", "observed_at": T0 + 12,
                      "sessions": [{"name": d1["session_name"], "endpoint": "e1", "accel": "A100", "high_mem": True}]},
                provider_id="p1", t=T0 + 12,
            )
            self.assertEqual(hb["reconciled"][0]["action"], "frozen_held")
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 12))
        # 路径 C：抢卡任务全 done，仅剩 launching 热卡时切主仍触发冻结并拦截 launch_worker
        CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 20)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-fz-c", "observed_at": T0 + 21,
                  "sessions": [{"name": "labmon-pool-alice-lc1", "endpoint": "e2", "accel": "L4"}]},
            provider_id="p1", t=T0 + 21,
        )
        with DB.colab_write_tx("清空任务仅留 launching 卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["tasks"] = []
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        with mock.patch.object(LS, "ident", return_value="new-primary-c"):
            self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 22)["commands"] if c["op"] == "launch_worker"], [])
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 22))

    def test_p1_r05_r07_r09_p2_r02_r03_long_poll_probe_lock_stop_parse(self) -> None:
        # P2-R03：合法会话名 [job-500] 不被 500 误杀；Session configuration file not found. 按错误拒绝
        s500, e500 = CH.parse_colab_sessions("[job-500] m-s-5 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", rc=0)
        self.assertIsNone(e500)
        self.assertEqual(s500[0]["name"], "job-500")
        self.assertIsNotNone(CH.parse_colab_sessions("Session configuration file not found.\n", rc=1)[1])
        # P1-R05：双入口长轮询单跳超时不被砍半，且 poll 失败时 run_forever 仍按周期发心跳
        seen_to: list[float] = []
        tr = CH.BoardTransport(["https://p1.local", "https://p2.local"], "lmcp_t", requester=lambda b, m, p, bd, to: (seen_to.append(to), (200, {"ok": True}))[1])
        tr.request("GET", "/api/colab/provider/poll?timeout=20", timeout=35.0, min_hop_timeout=30.0)
        self.assertGreaterEqual(seen_to[0], 30.0)
        pid, alice, prov_tok = _seed_pool_env(self)
        hb_sent: list[str] = []
        now_box = [T0 + 100]
        d_lp = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "lp_hb.json",
            runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""),
            requester=lambda b, m, p, bd, to: (hb_sent.append(p), (200, {"ok": True}))[1] if "heartbeat" in p else (502, {"error": "down"}),
            clock=lambda: now_box[0], sleep=lambda _: d_lp.stop_ev.set(),
        )
        d_lp.reconciled = True
        d_lp.run_forever(once=False)
        self.assertTrue(any("heartbeat" in p for p in hb_sent))
        # P1-R07：重启对账 launch_check 遇 ProbeError(transient) 返 probe_error，服务端保留 launching 不停卡
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        CLP.handle_provider_heartbeat(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r07-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-p07", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        st_p = self.tmp / "p07.json"
        CH.ProviderLocalState(st_p, pid).mark_inflight(card["launch_op_id"], {"op": "launch_worker", "session_name": "labmon-pool-alice-p07", "host_id": card["host_id"], "instance_id": card["instance_id"]})
        acked_07: list[dict] = []
        d_07 = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p,
            runner=lambda a, to, si: (0, "[labmon-pool-alice-p07] e1 | Hardware: A100 | Shape: HIGH_RAM | Variant: GPU\n", "") if a[1] == "sessions" else (0, "Current balance: 50 CU\n", ""),
            requester=lambda b, m, p, bd, to: (acked_07.append(dict(bd or {})) if "ack" in p else None, (200, {"ok": True}))[1],
            clock=lambda: T0 + 6, sleep=lambda _: None,
        )
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("net blip", kind="transient")):
            d_07.reconcile_on_startup()
        lw_pe = next(a for a in acked_07 if a.get("op") == "launch_worker")
        self.assertEqual(lw_pe["error_kind"], "probe_error")
        CLP.handle_provider_ack(pid, lw_pe, provider_id="p1", t=T0 + 7)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["warm_cards"][0]["state"], "launching")
        # P2-R02：迟到旧 stop 失败回执忽略；迟到旧 stop confirmed=True 同步作废新 stop_op_id
        CLP.handle_provider_ack(pid, {"op_id": card["launch_op_id"], "op": "launch_worker", "ok": False, "session_name": "labmon-pool-alice-p07", "instance_id": card["instance_id"]}, provider_id="p1", t=T0 + 8)
        cur_stop = CLP.get_pool_host_view(pid, who=alice, t=T0 + 8)["warm_cards"][0]["stop_op_id"]
        ign = CLP.handle_provider_ack(pid, {"op_id": "stop-stale-old", "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-p07"}, provider_id="p1", t=T0 + 9)
        self.assertTrue(ign["detail"].get("ignored_stale_stop"))
        CLP.handle_provider_ack(pid, {"op_id": "stop-stale-ok", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-p07"}, provider_id="p1", t=T0 + 10)
        self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 11)["commands"] if c["op_id"] == cur_stop], [])

    def test_p1_r09_queue_move_prefetches_board_deps_outside_write_tx(self) -> None:
        from labmon import waits as W
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py # after=proj-b/ext1"], t=T0)
        in_tx = {"flag": False}
        orig_tx = DB.colab_write_tx

        class _TxProbe:
            def __init__(self, cm):
                self._cm = cm
            def __enter__(self):
                in_tx["flag"] = True
                return self._cm.__enter__()
            def __exit__(self, *a):
                try:
                    return self._cm.__exit__(*a)
                finally:
                    in_tx["flag"] = False

        calls_in_tx: list[bool] = []
        orig_snap = W.board_deps_snapshot

        def _spy_deps(*a, **kw):
            calls_in_tx.append(in_tx["flag"])
            return orig_snap(*a, **kw)

        with mock.patch.object(DB, "colab_write_tx", side_effect=lambda *a, **kw: _TxProbe(orig_tx(*a, **kw))), \
             mock.patch.object(W, "board_deps_snapshot", side_effect=_spy_deps):
            with self.assertRaises(CLP.ColabPoolError) as ce:
                CLP.queue_move(alice, "proj-a", pid, "jobs.txt", pid, "jobs.txt", ["j2"], before="j1", t=T0 + 5)
            self.assertEqual(ce.exception.code, 400)
        self.assertEqual(calls_in_tx, [False])


class ColabHostGatePassInvariantsTest(MediumTest):
    """第四轮放行终审（#582）四条底层不变量回归单测：覆盖全部 4 P0 + 8 P1 + 3 P2。"""

    def test_p0_q01_stale_empty_ack_and_missing_sample_id_never_kill_running(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        sess_on = [{"name": "labmon-pool-alice-q01", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": sess_on}, provider_id="p1", t=T0 + 5)
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # T+20 完整在线采样 → T+30 新空采样（missing_count=1）→ T+31 迟到空 ACK（observed_at=T+12）不得累加误杀
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": sess_on}, provider_id="p1", t=T0 + 20)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-3", "sample_seq": 3, "observed_at": T0 + 30, "sessions": []}, provider_id="p1", t=T0 + 30)
        CLP.handle_provider_ack(pid, {"op_id": "rec-late-1", "op": "sessions", "ok": True, "sample_id": "s-late", "observed_at": T0 + 12, "sessions": []}, provider_id="p1", t=T0 + 31)
        # 连续发送无 sample_id 的裸空心跳同样严禁累加 missing_count
        for k in range(3):
            CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 32 + k)
        wc = CLP.get_pool_host_view(pid, who=alice, t=T0 + 35)["warm_cards"]
        self.assertEqual((len(wc), wc[0]["missing_count"]), (1, 1))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_p0_q02_duplicate_old_heartbeat_preserves_inflight_and_float_submit_at(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        rng = random.Random(202)
        hb_old = {"reconciled": True, "sessions_ok": True, "sample_id": "s-old-1", "sample_seq": 1, "observed_at": T0 + 10.1, "inflight_ops": [], "sessions": []}
        CLP.handle_provider_heartbeat(pid, hb_old, provider_id="p1", t=T0 + 10.1, rng=rng)
        d1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 10.1)["grab"]["tasks"][0]
        op1 = d1["attempt"]["op_id"]
        CLP.control_colab_grab_task(pid, "reconcile", d1["id"], who=alice, t=T0 + 11.0)
        # 新心跳带 inflight_ops=[op1] 保持 needs_reconcile
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-new-2", "sample_seq": 2, "observed_at": T0 + 11.2, "inflight_ops": [op1], "sessions": []}, provider_id="p1", t=T0 + 11.2, rng=rng)
        # 重投 T+10.1 的旧空心跳：严禁覆盖 inflight_ops，也严禁解除 needs_reconcile 复位 waiting
        dup = CLP.handle_provider_heartbeat(pid, hb_old, provider_id="p1", t=T0 + 12.0, rng=rng)
        self.assertTrue(dup.get("duplicate_sample"))
        self.assertEqual(AG.provider_status(pid, t=T0 + 12.0)["inflight_ops"], [op1])
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 12.0)["grab"]["tasks"][0]["status"], "needs_reconcile")

    def test_p0_q03_p1_q02_stale_empty_keeps_releasing_and_unified_capacity(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-q03", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        # 启动失败：租约 released，热卡进入 releasing（releasing_since=T+20）
        CLP.handle_provider_ack(pid, {"op_id": polled["op_id"], "op": "launch_worker", "ok": False, "session_name": "labmon-pool-alice-q03", "instance_id": polled["payload"]["instance_id"]}, provider_id="p1", t=T0 + 20)
        # P0-Q03：收到早于停卡请求时刻（T+15 < T+20）的空快照/空 ACK，绝不删除 releasing 卡
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-early", "sample_seq": 2, "observed_at": T0 + 15, "sessions": []}, provider_id="p1", t=T0 + 21)
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 21)["warm_cards"]), 1)
        # P1-Q02：此时出现第二张兼容热卡，唯一容量守门计入 releasing 热卡，严禁突破 max_concurrent=1 预留第二张热卡
        s2 = [*s1, {"name": "labmon-pool-alice-q03b", "endpoint": "e2", "accel": "L4"}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-3", "sample_seq": 3, "observed_at": T0 + 25, "sessions": s2}, provider_id="p1", t=T0 + 25)
        cards = {c["session_name"]: c["state"] for c in CLP.get_pool_host_view(pid, who=alice, t=T0 + 25)["warm_cards"]}
        self.assertEqual(cards["labmon-pool-alice-q03"], "releasing")
        self.assertEqual(cards["labmon-pool-alice-q03b"], "warm_idle")

    def test_p0_q04_p1_q07_launch_op_credential_terminal_recovery_and_strict_read(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        s1 = [{"name": "labmon-pool-alice-q04", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = p1["payload"]["host_id"], p1["payload"]["instance_id"]
        # j1 正常上线并结束，ephemeral 文件保留 synced_once=True（带旧 expected_launch_op_id）
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "project": "proj-a", "rc": 0, "t0": T0 + 7, "t1": T0 + 10}], instance_id=iid, t=T0 + 10)
        # j2 自动绑定同一热卡进入 launching（新 launch_op_id），尚未 poll 触发新注册时跑巡检：严禁采信旧 synced_once 把未启动的 j2 标 running（P0-Q04）
        CLP.colab_grab_tick(pid, t=T0 + 12)
        rows_mid = {r["name"]: r["status"] for r in CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"]}
        self.assertEqual((rows_mid["j1"], rows_mid["j2"]), ("done", "pending"))
        # P1-Q07：poll 绑定新 expected_launch_op_id 后，首次同步已写 done/0 但 DB 回调失败，巡检补交同时恢复 done/0 终态
        p2 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 13)["commands"] if c["op"] == "launch_worker"][0]
        self.assertEqual(json.loads(EP._file(hid).read_text(encoding="utf-8")).get("expected_launch_op_id"), p2["op_id"])
        with mock.patch.object(CLP, "on_ephemeral_agent_synced", side_effect=RuntimeError("db fail")):
            with self.assertRaises(RuntimeError):
                EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j2", "project": "proj-a", "rc": 0, "t0": T0 + 14, "t1": T0 + 15}], instance_id=iid, t=T0 + 15)
        CLP.colab_grab_tick(pid, t=T0 + 16)
        self.assertEqual({r["name"]: r["status"] for r in CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"]}["j2"], "done")
        # P1-Q07：confirm_managed_release 遇文件读取异常绝不清除 pending_cleanups
        with DB.colab_write_tx("注入 cleanup") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            CLP._queue_cleanup_in_tx(ps["grab"], hid, iid, T0 + 17)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        with mock.patch.object(Path, "read_text", side_effect=OSError("io fail")):
            self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 18)["cleaned"], 0)
        self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 19)["cleaned"], 1)

    def test_p1_q01_lease_switch_blocks_agent_sync_launch_ack_and_adopt(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        sess = [
            {"name": "labmon-pool-alice-ls1", "endpoint": "e1", "accel": "A100", "high_mem": True},
            {"name": "manual-ls2", "endpoint": "e2", "accel": "L4"},
        ]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": sess}, provider_id="p1", t=T0 + 5)
        p1 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid, lop = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["op_id"]
        # 切换主节点后，三个业务入口均须先冻结拦截（绝不提交 running/busy 或生成新预留）
        with mock.patch.object(LS, "ident", return_value="new-node-q01"):
            EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 7))
            self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
            ack_r = CLP.handle_provider_ack(pid, {"op_id": lop, "op": "launch_worker", "ok": True, "online": True, "session_name": "labmon-pool-alice-ls1", "instance_id": iid}, provider_id="p1", t=T0 + 8)
            self.assertTrue(ack_r["detail"].get("frozen_held"))
            with self.assertRaises(CLP.ColabPoolError) as ce:
                CLP.adopt_manual_session(pid, "manual-ls2", who=alice, t=T0 + 9)
            self.assertEqual(ce.exception.code, 409)

    def test_p1_q03_q06_q08_p2_q03_cross_batch_order_strict_load_and_stop_guards(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        # P1-Q03：低代次持久化失败立即 break，高代次绝不越序先投递
        with DB.colab_write_tx("写入两代次 pending_outbox") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["control_gen"] = 1
            CLP._queue_outbox_in_tx(ps["grab"], "ping", {}, "op-g1", T0 + 1)
            ps["grab"]["control_gen"] = 2
            CLP._queue_outbox_in_tx(ps["grab"], "ping", {}, "op-g2", T0 + 1)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        orig_enq = AG.provider_enqueue
        with mock.patch.object(AG, "provider_enqueue", side_effect=lambda *a, **kw: (_ for _ in ()).throw(OSError("g1 fail")) if kw.get("op_id") == "op-g1" else orig_enq(*a, **kw)):
            self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 2)["enqueued"], 0)
            self.assertEqual(AG.provider_poll(pid, timeout=0.0, t=T0 + 3)["commands"], [])
        self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 4)["enqueued"], 2)
        self.assertEqual([c["control_gen"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 5)["commands"]], [1, 2])
        # P1-Q06：发件箱读取失败显式抛错并保持 loaded=False，绝不用空队列覆盖已有持久化命令
        AG.provider_enqueue(pid, "ping", {}, op_id="op-keep-1", control_gen=3, t=T0 + 6)
        AG._PROV_HUBS.clear()
        with mock.patch.object(Path, "read_text", side_effect=OSError("read err")):
            with self.assertRaises(OSError):
                AG.provider_enqueue(pid, "ping", {}, op_id="op-new-2", control_gen=4, t=T0 + 7)
        self.assertFalse(AG._provider_chan(pid).loaded)
        self.assertIn("op-keep-1", [c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 8)["commands"]])
        # P1-Q08 & P2-Q03：旧实例 stop 成功 ACK 不删同名当前 busy 新卡；过时 stop 在 poll 前自动作废
        with DB.colab_write_tx("写入同名新 busy 卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-dup"] = {"session_name": "labmon-pool-alice-dup", "instance_id": "inst-new", "state": "busy"}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        st_ign = CLP.handle_provider_ack(pid, {"op_id": "stop-old-inst", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-dup", "instance_id": "inst-old"}, provider_id="p1", t=T0 + 9)
        self.assertTrue(st_ign["detail"].get("ignored_instance_mismatch"))
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 9)["warm_cards"]), 1)
        AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-dup"}, op_id="stop-stale-2", control_gen=5, t=T0 + 10)
        self.assertEqual([c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 11)["commands"] if c["op"] == "stop"], [])

    def test_p1_q04_q05_p2_q01_q02_probe_keep_inflight_bg_hb_members_and_regex(self) -> None:
        import threading, time
        # P2-Q02：无会话正则严禁接受同一行错误后缀
        self.assertIsNotNone(CH.parse_colab_sessions("No active sessions found: session configuration file not found.\n", rc=1)[1])
        pid, _alice, prov_tok = _seed_pool_env(self)
        # P2-Q01 & P1-Q04：冷启动 _pool_members 正常初始化；重启探测瞬断保留 inflight_ops，重投时先探测不二次 launch_detached
        st_p = self.tmp / "q04.json"
        CH.ProviderLocalState(st_p, pid).mark_inflight("lw-q04", {"op": "launch_worker", "session_name": "labmon-pool-alice-q04", "host_id": "h-q04", "instance_id": "i-q04"})
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p,
            runner=lambda a, to, si: (0, "[labmon-pool-alice-q04] e1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", "") if a[1] == "sessions" else (0, "Current balance: 50 CU\n", ""),
            requester=lambda b, m, p, bd, to: (503, {"error": "down"}) if "ack" in p else (200, {"ok": True}),
            clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        self.assertEqual(d._pool_members, ["alice"])
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("net", kind="transient")):
            d.reconcile_on_startup()
        self.assertIsNotNone(d.state.get_inflight("lw-q04"))
        seen_ops: list[str] = []
        with mock.patch.object(CR, "exec_remote", side_effect=lambda _r, _b, op, *a, **kw: (seen_ops.append(op), {"alive": True, "pid": 88})[1]):
            res_lw = d.handle_command({"op_id": "lw-q04", "op": "launch_worker", "payload": {"session_name": "labmon-pool-alice-q04"}})
        self.assertTrue(res_lw["ok"] and seen_ops == ["launch_check"])
        # P1-Q05：独立后台心跳线程在主线程长轮询阻塞期间持续独立发送心跳
        hb_hits = threading.Event()
        hb_cnt = {"n": 0}
        def slow_poll_req(base, method, path, body, timeout):
            if "heartbeat" in path:
                hb_cnt["n"] += 1
                if hb_cnt["n"] >= 2:
                    hb_hits.set()
                    d_bg.stop_ev.set()
                return 200, {"ok": True}
            d_bg.stop_ev.wait(timeout=0.3)
            return 502, {"error": "slow"}
        d_bg = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "bg_hb.json",
            heartbeat_s=0.05, runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""),
            requester=slow_poll_req, clock=time.time, sleep=lambda s: d_bg.stop_ev.wait(timeout=min(s, 0.05)),
        )
        d_bg.reconciled = True
        d_bg.run_forever(once=False)
        self.assertTrue(hb_hits.is_set() and hb_cnt["n"] >= 2)
