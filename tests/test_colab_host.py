"""Issue #1170：Colab 池自动抢卡状态机、供给侧本机守护（labmon colab host）与手工热卡收编离线单测。"""
from __future__ import annotations

import json
import plistlib
import random
import ssl
from pathlib import Path
from typing import Any
from unittest import mock

from labmon import agent as AG
from labmon import colab_cli as CC
from labmon import colab_drive as CD
from labmon import colab_host as CH
from labmon import colab_relay as CR
from labmon import colabpool as CLP
from labmon import config as CF
from labmon import fleetgrab as FG
from labmon import store as DB
from labmon import ephemeral as EP
from labmon import lease as LS
from labmon import projects as PJ
from labmon import users as U
from labmon.state import write_atomic
from tests.fixtures import join_colab_pool
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

T0 = 1_796_000_000.0
UPDATE_BANNER = (
    "[colab] A new version of Colab CLI is available: 0.8.1 (current: 0.8.0)\n"
    "[colab] Run 'colab update' to update.\n"
    "[colab] To silence this check, set \"enable_update_check\": false in ~/.config/colab-cli/settings.json\n"
)


EMPTY = "[colab] No active sessions found on server."
TRACE = (
    "\x1b[31m╭── Traceback (most recent call last) ──╮\x1b[0m\n"
    '│ 315 │ typer.echo("[colab] No active sessions found on server.") │\n'
    '│ 316 │ print("Current balance: 12, invalid_grant, offline") │\n'
    "│ 317 │ raise RuntimeError('HTTP 412 / HTTP 429') │\n"
    "╰─────────────────────────────────────╯\n"
    "SSLError: [SSL: UNEXPECTED_EOF_WHILE_READING] token=sample-hidden"
)


def _ident(name: str, role: str = "user") -> U.Ident:
    scopes = frozenset({"read", "project", "admin"} if role == "admin" else {"read", "project"})
    return U.Ident(name, role, scopes, "token", f"tok-{name}")


def _sample(t):
    return {"sample_id": f"样本-{t}", "observed_at": t}


def _seed_created_card(pid, name, t=T0):
    """已有合法待命卡须有本池创建记录，不再用会话名前缀代替。"""
    with DB.colab_write_tx("准备本池已开会话") as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()
        ps = json.loads(row[0])
        ps["grab"]["warm_cards"][name] = {
            "session_name": name, "origin_op_id": "new-" + name, "state": "warm_idle",
            "created_at": t, "idle_since": t, "first_idle_at": t,
        }
        conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid))


def _manual_stop(pid, name, now):
    """构造获授权的停止，独立验证投递、重试和迟到回执。"""
    from labmon.colab_pool import attempts, model
    with DB.colab_write_tx("登记明确释卡") as conn:
        ps = json.loads(model._provider_row(conn, pid)[0])
        grab = ps["grab"]
        op = attempts._enter_releasing_in_tx(pid, model.colab_pool_owner(pid), name, grab["warm_cards"][name],
                                             grab, now, manual=True, reason="人工释卡", events=[])
        model._save_grab_in_tx(conn, pid, ps, grab, now)
    CLP.flush_pool_side_effects(pid, t=now)
    return op


def _heartbeat_and_tick(pid, body, *, provider_id, t, rng=None):
    """模拟路由唤醒，心跳响应完成后才推进目标池。"""
    pending = []
    reply = CLP.handle_provider_heartbeat(pid, body, provider_id=provider_id, t=t, wakeup=pending.append)
    for pool_id in pending:
        CLP.colab_grab_tick(pool_id, t=t, rng=rng)
    return reply


def _seed_pool_env(tc) -> tuple[str, U.Ident, str]:
    tc.tmp = fixtures.isolated(tc, reset_overview=True)
    fixtures.add_account("boss", "admin", t=T0)
    for nm in ("alice", "bob", "carol", "dave", "eve"):
        fixtures.add_account(nm, "user", t=T0)
    write_atomic(CF.hosts_file(), '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\nusers = ["alice", "bob"]\n')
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
    raw_tok = fixtures.issue_test_provider(pid, "alice", t=T0)
    AG.provider_record_heartbeat(pid, {**_sample(T0), "reconciled": True, "sessions": []}, provider_id="p1", t=T0)
    return pid, alice, raw_tok


def _enqueue_pool_job(pid: str, proj: str, jobs: str, line: str, who: U.Ident, t: float = T0) -> None:
    CLP.queue_new(who, proj, pid, jobs, t=t)
    CLP.queue_add(who, proj, pid, jobs, [line], t=t)


def _poll_and_sync_online(pid: str, t: float, *, target_op: str | None = None) -> list[dict]:
    """经 provider_poll 物化 launch_worker（完成真实 register_agent 预注册）并经 sync_agent_state 真实上线。"""
    cmds = [c for c in AG.provider_poll(pid, timeout=0.0, t=t)["commands"] if c["op"] == "launch_worker"]
    for c in cmds:
        if target_op and c["op_id"] != target_op:
            continue
        pl = c["payload"]
        EP.sync_agent_state(
            pl["host_id"],
            status={"running": [{"name": pl["job_name"], "project": pl["project"], "t0": t}]},
            instance_id=pl["instance_id"],
            t=t,
        )
    return cmds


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

    def test_pruned_notice_requires_a_valid_session_list(self) -> None:
        notice = "[colab] Pruned 1 stale local session(s)."
        empty = "[colab] No active sessions found on server."
        active = "[sample] m-s-demo | Hardware: T4 | Shape: STANDARD | Variant: GPU"
        for rc in (0, 1):
            self.assertEqual(CH.parse_colab_sessions(f"{empty}\n{notice}", rc=rc), ([], None))
        sessions, err = CH.parse_colab_sessions(f"Pruned 12 stale local session(s).\n{active}")
        self.assertIsNone(err)
        self.assertEqual([s["name"] for s in sessions], ["sample"])
        for bad in (notice, f"{notice}\n{active}\nunknown", f"{notice}\n{empty}\nHTTP 503",
                    f"{active}\n{notice} HTTP 412", f"{empty}\nPruned many stale local session(s)."):
            self.assertIsNotNone(CH.parse_colab_sessions(bad)[1], bad)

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

    def test_traceback_frames_never_confirm_stop_or_change_classification(self) -> None:
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for cmd in ("sessions", "stop", "new", "usage"):
            self.assertEqual(CC.classify_error(TRACE, command=cmd), "transient")
        plain = 'Traceback (most recent call last):\n  File "demo.py", line 5\n    print("HTTP 410")\nHTTPStatusError: 503 Service Unavailable'
        self.assertEqual(CC.classify_error(plain), "transient")
        self.assertEqual(CC.classify_error(TRACE + "\n" + plain.replace("503", "429")), "limited")
        self.assertNotIn("balance", EP.parse_colab_usage(TRACE))
        runner = mock.Mock(return_value=(1, "", TRACE))
        res = CH.stop_colab_session(runner, "colab", "sample", adopted=True, wait=lambda _: None, verify_sessions=False)
        self.assertFalse(res["confirmed"])
        self.assertEqual(res["error_kind"], "transient")
        self.assertNotIn("typer", res["error"])
        self.assertEqual(runner.call_count, 4)
        self.assertIsNotNone(CH.parse_colab_sessions(TRACE + "\n" + EMPTY, rc=1)[1])

    def test_stop_and_verify_share_budget_and_retry(self) -> None:
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.enterContext(mock.patch.object(CC, "_last", {}))
        waits = []
        seen = []

        def runner(argv, timeout, stdin_text):
            seen.append(argv[1])
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 30 if argv[1] == "sessions" else (40 if len(seen) == 1 else 60))
            if seen.count(argv[1]) == 1:
                return 1, "", TRACE
            return (1, EMPTY, "") if argv[1] == "sessions" else (0, "ok", "")

        res = CH.stop_colab_session(runner, "colab", "sample", adopted=True, wait=waits.append)
        self.assertEqual(waits, [0.5, 0.5])
        self.assertTrue(res["confirmed"])
        self.assertEqual(seen, ["stop", "stop", "sessions", "sessions"])
        usage = mock.Mock(side_effect=[(1, "", TRACE), (0, "Current balance: 10", "")])
        self.assertEqual(CH.read_colab_usage(usage, "colab", wait=lambda _: None)[0], {"balance": 10})

    def test_launchd_caffeinate_and_systemd_unit_exclude_plaintext_token(self) -> None:
        tok_path = Path("/tmp/test-colab-host.token")
        args_mac = CH.build_host_run_args(
            pool_id="colab:alice", urls=["https://board.example"], token_file=tok_path,
        )
        self.assertNotIn("/usr/bin/caffeinate", args_mac)
        plist_data = plistlib.loads(CH.build_launchd_plist("colab:alice", args_mac, Path("/tmp/h.log")))
        self.assertEqual(plist_data["ProgramArguments"], args_mac)
        self.assertNotIn("lmcp_", str(plist_data))

        args_lin = CH.build_host_run_args(
            pool_id="colab:alice", urls=["https://board.example"], token_file=tok_path,
        )
        unit = CH.build_systemd_unit("colab:alice", args_lin, Path("/tmp/h.log"))
        self.assertIn("Restart=always", unit)
        self.assertIn("--token-file /tmp/test-colab-host.token", unit)
        self.assertNotIn("lmcp_", unit)


class ColabGrabStateMachineTest(MediumTest):
    """复用 fleetgrab 状态原语的 Colab 池自动抢卡状态机离线确定性单测。"""

    def test_transient_summary_survives_reconcile_without_alarm(self) -> None:
        pid, actor, tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "demo | echo 1", actor)
        op = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        daemon = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://board.example"], token=tok, state_path=self.tmp / "local.json",
            runner=lambda *_: (1, "", TRACE), requester=lambda *_: (200, {}), sleep=lambda _: None,
        )
        with mock.patch.object(CH, "_host_log") as log:
            ack = daemon.handle_command({"op": "new", "op_id": op["op_id"], "payload": op})
            daemon.handle_command({"op": "stop", "op_id": "stop-test", "payload": dict(op, release_kind="manual")})
            daemon.handle_command({"op": "launch_worker", "op_id": "launch-test", "payload": op})
            daemon.reconcile_on_startup()
        failures = [a.args[0] for a in log.call_args_list if "error_kind=" in a.args[0]]
        for name in ("new", "stop", "launch_worker", "reconcile"):
            self.assertTrue(any(name in line for line in failures), failures)
        self.assertNotIn("sample-hidden", str(failures) + str(ack))
        self.assertTrue(all("\n" not in f and "typer" not in f for f in failures))
        reply = CLP.handle_grab_new_result(pid, op["op_id"], ack, t=T0 + 1)
        CLP.handle_provider_ack(pid, {
            "op": "sessions", "op_id": reply["reconcile_op_id"], "ok": True, "sessions": [],
            "boot_id": "boot", "sample_seq": 2, "sample_id": "sample", "observed_at": T0 + 3,
        }, provider_id="p1", t=T0 + 3)
        task = CLP.get_pool_host_view(pid, who=actor, t=T0 + 4)["grab"]["tasks"][0]
        self.assertEqual(task["status"], "waiting")
        self.assertFalse(task.get("last_err"))
        self.assertIn("SSLError", task["last_note"])
        self.assertNotIn("sample-hidden", task["last_note"])

    def test_web_guide_wait_and_reset(self):
        pid, actor, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "test | echo ok # gpu=A100", actor)
        first = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]
        CLP.handle_grab_new_result(pid, first["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        now = T0 + 1200
        AG.provider_record_heartbeat(pid, {**_sample(now - 1), "reconciled": True, "sessions": []}, provider_id="p1", t=now - 1)
        def progress(t):
            return CLP.get_pool_host_view(pid, who=actor, t=t)["grab_progress"]["web_guide"]
        self.assertIsNone(progress(now - 1))
        self.assertEqual(progress(now), dict(active=True, waited_s=1200, since=T0, targets=["A100"], targets_text="A100"))
        with mock.patch.object(CLP.util, "now", return_value=now):
            self.assertEqual(CLP.overview_pools_for_user(actor)[0]["grab_progress"]["web_guide"], progress(now))
        with mock.patch.object(CLP, "_notify_colab_grab") as push:
            second = CLP.colab_grab_tick(pid, t=now)["pools"][pid]["dispatched"][0]
            CLP.colab_grab_tick(pid, t=now + 1)
            push.assert_not_called()
        CLP.handle_grab_new_result(pid, second["op_id"], {"ok": True, "endpoint": "demo-card"}, t=now + 2)
        self.assertIsNone(progress(now + 2))

    def test_web_guide_budget_and_success_during_wave(self):
        from labmon.colab_pool.grab import _web_guide
        from labmon.colab_pool.model import reset_web_guide
        pid, _, _ = _seed_pool_env(self)
        grab = CLP._norm_colab_grab(dict(tasks=[dict(status="waiting", created_at=T0)], web_guide_notified_wave=T0))
        with DB.colab_read_conn() as conn:
            def guide(now, **ps):
                return _web_guide(conn, pid, ps, grab, [dict(accel="L4")], 1, now, True, True, False, [])
            self.assertIsNone(guide(T0 + 1200, balance=0))
            self.assertIsNone(guide(T0 + 1200, balance=1, min_balance_cu=2))
            grab["detected_cap"] = 0
            self.assertIsNone(guide(T0 + 1200))
            grab["detected_cap"] = None
            reset_web_guide(grab, T0 + 1300)
            self.assertNotIn("web_guide_notified_wave", grab)
            self.assertIsNone(guide(T0 + 2499))
            self.assertEqual(guide(T0 + 2500)["since"], T0 + 1300)

    def test_web_guide_blockers(self):
        from labmon.colab_pool.model import grab_web_guide_state
        task = dict(status="waiting", created_at=T0)
        state = dict(tasks=[task])
        options = dict(provider_online=True, reconciled=True, provider_frozen=False, manual=[], can_apply=lambda: True)
        def guide(**override):
            return grab_web_guide_state(state, [dict(accel="L4")], T0 + 1200, **{**options, **override})
        self.assertIsNotNone(guide())
        for block in (dict(provider_online=False), dict(reconciled=False), dict(manual=[{}]),
                      dict(provider_frozen=True), dict(can_apply=lambda: False)):
            self.assertIsNone(guide(**block))
        task.update(last_reason="session_cap")
        self.assertIsNone(guide())
        state["tasks"].append(dict(status="submitting", created_at=T0, targets=[dict(accel="T4")]))
        self.assertEqual(guide()["targets_text"], "T4")
        state["tasks"].append(dict(status="tripped"))
        self.assertIsNone(guide())

    def test_412_429_400_routing_and_max_err_streak_tripped(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python train.py", alice, t=T0)
        rng = random.Random(42)
        # 1) 队列驱动自动发起第 1 档 A100(high_mem) 抢卡
        r1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]
        op1 = r1["dispatched"][0]["op_id"]
        self.assertEqual(r1["dispatched"][0]["accel"], "A100")

        # 2) 412 记一次未分配，冷却并顺延第 2 档 L4
        res412 = CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 5, rng=rng)
        self.assertEqual(res412["action"], "cooled_412")
        view1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)
        self.assertEqual(view1["grab"]["tasks"][0]["err_count"], 1)
        self.assertEqual(view1["grab"]["tasks"][0]["status"], "waiting")

        # 3) 400 无订阅资格 → 跳过顺延第 3 档 T4
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 10), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 10)
        r2 = CLP.colab_grab_tick(pid, t=T0 + 10, rng=rng)["pools"][pid]
        op2 = r2["dispatched"][0]["op_id"]
        self.assertEqual(r2["dispatched"][0]["accel"], "L4")
        res400 = CLP.handle_grab_new_result(pid, op2, {"ok": False, "http_code": 400, "error_kind": "ineligible"}, t=T0 + 15, rng=rng)
        self.assertEqual(res400["action"], "skipped_400")
        self.assertIn("L4:std", CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["grab"]["ineligible_tiers"])

        # 4) 429 限流 → 指数退避 + 抖动，不计入 tripped
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 20), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 20)
        r3 = CLP.colab_grab_tick(pid, t=T0 + 20, rng=rng)["pools"][pid]
        op3 = r3["dispatched"][0]["op_id"]
        self.assertEqual(r3["dispatched"][0]["accel"], "T4")
        res429 = CLP.handle_grab_new_result(pid, op3, {"ok": False, "http_code": 429, "error_kind": "limited"}, t=T0 + 25, rng=rng)
        self.assertEqual(res429["action"], "backoff_429")
        self.assertGreaterEqual(res429["delay_s"], 60)

        # 5) 账号授权失效不能由自动探针重试，首次确定失败即停止并通知。
        now_t = T0 + 2000
        with mock.patch.object(CLP, "_notify_colab_grab") as notify_mock:
            _heartbeat_and_tick(pid, {**_sample(now_t), "reconciled": True, "sessions": []}, provider_id="p1", t=now_t, rng=rng)
            view = CLP.get_pool_host_view(pid, who=alice, t=now_t)
            op_id = view["grab"]["tasks"][0]["attempt"]["op_id"]
            er = CLP.handle_grab_new_result(pid, op_id, {"ok": False, "http_code": 401}, t=now_t + 2, rng=rng)
            self.assertTrue(er["tripped"])
            self.assertEqual(notify_mock.call_count, 1)
            self.assertIn("Auto-Grab paused", notify_mock.call_args.args[1].render("en"))
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=now_t)["grab"]["tasks"][0]["status"], "tripped")

    def test_lost_ack_freezes_needs_reconcile_and_never_reopens(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run1 | python train.py", alice, t=T0)
        rng = random.Random(7)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        self.assertTrue(d1["op_id"])
        sname = d1["session_name"]

        # 模拟回执丢失超时 → 冻结 needs_reconcile 且后续 tick 绝不重开第二张卡
        CLP.handle_provider_heartbeat(pid, {"reconciled": False, "sessions": []}, provider_id="p1", t=T0 + 200, rng=rng)
        CLP.colab_grab_tick(pid, t=T0 + 200, rng=rng)
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 200)
        self.assertEqual(view["grab"]["tasks"][0]["status"], "needs_reconcile")
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 210, rng=rng)["pools"][pid]["dispatched"], [])

        AG.provider_record_heartbeat(pid, {**_sample(T0 + 211), "sessions": []}, provider_id="p1", t=T0 + 211)
        # 只读 sessions 核对发现该会话其实已开出 → 先预约启动（launching），收到 launch_worker ok=True 才进 running
        ack_rec = CLP.handle_provider_ack(
            pid,
            {
                **_sample(T0 + 215), "op_id": "rec-1", "op": "sessions", "ok": True,
                "sessions": [{"name": sname, "origin_op_id": d1["op_id"], "endpoint": "m-s-1", "accel": "A100", "high_mem": True, "managed": True}],
            },
            provider_id="p1", t=T0 + 215, rng=rng,
        )
        rec0 = ack_rec["detail"]["reconciled"][0]
        self.assertEqual(rec0["action"], "launched")
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        # 真实上线须经 provider_poll 注册 + EphemeralAgent sync_agent_state，单传 online=True 旁路已被拆除
        _poll_and_sync_online(pid, T0 + 216, target_op=rec0["launch_op_id"])
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_absorb_cancels_grab_and_late_allocation_reassigns_or_keeps(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python t1.py", alice, t=T0)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 2, t=T0)
        rng = random.Random(11)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        op1, late_sess = d1["op_id"], d1["session_name"]
        # 真实领取 d1 进入在途状态（未领取的旧 new 会被收编原子取消）
        AG.provider_poll(pid, timeout=0.0, t=T0 + 1)

        # 手工热卡出现并一键收编 → 立刻 Absorb 接走 j1，并把在途 op1 标 cancel_requested
        CLP.handle_provider_heartbeat(
            pid,
            {**_sample(T0 + 10), "reconciled": True, "sessions": [{"name": "manual-l4", "endpoint": "m-s-m", "accel": "L4", "high_mem": False, "managed": False}]},
            provider_id="p1", t=T0 + 10, rng=rng,
        )
        adopt_res = CLP.adopt_manual_session(pid, "manual-l4", who=alice, t=T0 + 12)
        self.assertEqual(adopt_res["absorbed"]["job_name"], "j1")

        # 收编后再排入 j2，确保第二个槽位在收编时仍空闲，迟到分配成功可转交 j2
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j2 | python t2.py"], t=T0 + 13)
        late_res = CLP.handle_grab_new_result(
            pid, op1, {"ok": True, "session_name": late_sess, "endpoint": "m-s-late", "accel": "A100", "high_mem": True},
            t=T0 + 15, rng=rng,
        )
        self.assertEqual(late_res["action"], "reassigned")
        AG.provider_ack(pid, {"op_id": op1, "op": "new", "ok": True}, provider_id="p1", t=T0 + 15.5)
        _poll_and_sync_online(pid, T0 + 16)
        _poll_and_sync_online(pid, T0 + 17)

        # 迟到分配没有兼容任务时保留热卡
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j3 | python t3.py"], t=T0 + 20)
        CLP.queue_par(alice, "proj-a", pid, "jobs.txt", 4, t=T0 + 20)
        CLP.update_pool_config(pid, {"max_concurrent": 4}, who=alice, t=T0 + 20)
        live_two = [
            {"name": "manual-l4", "endpoint": "m-s-m", "accel": "L4", "high_mem": False},
            {"name": late_sess, "endpoint": "m-s-late", "accel": "A100", "high_mem": True},
        ]
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 400), "reconciled": True, "sessions_ok": True, "sessions": live_two}, provider_id="p1", t=T0 + 400)
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 400), "reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 400)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 400, rng=rng)["pools"][pid]["dispatched"][0]
        AG.provider_poll(pid, timeout=0.0, t=T0 + 401)
        CLP.handle_provider_heartbeat(
            pid,
            {**_sample(T0 + 405), "reconciled": True, "sessions_ok": True, "sessions": [*live_two, {"name": "manual-t4", "endpoint": "m-s-t4", "accel": "T4", "high_mem": False}]},
            provider_id="p1", t=T0 + 405, rng=rng,
        )
        CLP.adopt_manual_session(pid, "manual-t4", who=alice, t=T0 + 406)
        rel_res = CLP.handle_grab_new_result(
            pid, d2["op_id"], {"ok": True, "session_name": d2["session_name"], "endpoint": "m-s-l2", "accel": "A100", "high_mem": True},
            t=T0 + 410, rng=rng,
        )
        self.assertEqual(rel_res["action"], "held")
        self.assertNotIn("stop_op_id", rel_res)
        late_view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 410)
        late_card = next(c for c in late_view["warm_cards"] if c["session_name"] == d2["session_name"])
        self.assertEqual(late_card["state"], "warm_idle")
        late_task = next(t for t in late_view["grab"]["history"] if t["id"] == rel_res["task_id"])
        self.assertEqual(late_task["last_note"], f"暂时没有可派任务，保留热卡 {d2['session_name']}")

    def test_401_orphaned_card_held_while_unmanaged_manual_never_touched(self) -> None:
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
        _seed_created_card(pid, "labmon-pool-alice-dead1")
        _heartbeat_and_tick(
            pid,
            {
                **_sample(T0 + 20), "reconciled": True,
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
        self.assertNotIn("labmon-pool-alice-dead1", stop_targets)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0+21)["warm_cards"][0]["state"], "reconcile_hold")
        self.assertNotIn("personal-notebook", stop_targets)

    def test_1208_default_wait_h_infinite_without_affecting_scm(self) -> None:
        """#1208：Colab 池默认无限守候（None）且不影响普通 SCM 算力池默认 48 小时，显式设正整数/0 均照常生效。"""
        self.assertIsNone(CLP.GRAB_DEFAULT_SETTINGS["default_wait_h"])
        self.assertEqual(FG.DEFAULT_SETTINGS["default_wait_h"], 48)
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_inf | python train.py", alice, t=T0)
        rng = random.Random(11)
        view0 = CLP.get_pool_host_view(pid, who=alice, t=T0)
        self.assertIsNone(view0["grab"]["settings"]["default_wait_h"])
        with mock.patch.object(CLP.util, "now", return_value=T0):
            ov0 = CLP.overview_pools_for_user(alice)[0]
        self.assertIsNone(ov0["grab_progress"]["settings"]["default_wait_h"])

        # 默认新建抢卡任务 expires_at 为 None，48 小时后仍不会自动过期
        CLP.colab_grab_tick(pid, t=T0, rng=rng)
        t1 = CLP.get_pool_host_view(pid, who=alice, t=T0)["grab"]["tasks"][0]
        self.assertIsNone(t1["expires_at"])
        CLP.handle_grab_new_result(pid, t1["attempt"]["op_id"], {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 2, rng=rng)
        t_later = T0 + 50 * 3600
        AG.provider_record_heartbeat(pid, {**_sample(t_later), "reconciled": True, "sessions": []}, provider_id="p1", t=t_later)
        CLP.colab_grab_tick(pid, t=t_later, rng=rng)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=t_later)["grab"]["tasks"][0]["status"], "submitting")

        # 仅改巡检间隔保留 None；显式设 24h 后新建任务 expires_at 生效；再设 0 存回 None
        s_keep = CLP.update_colab_grab_settings(pid, {"interval_s": 120}, who=alice, t=t_later + 10)["settings"]
        self.assertIsNone(s_keep["default_wait_h"])
        s_24 = CLP.update_colab_grab_settings(pid, {"default_wait_h": 24}, who=alice, t=t_later + 20)["settings"]
        self.assertEqual(s_24["default_wait_h"], 24)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=t_later + 22)
        _enqueue_pool_job(pid, "proj-a", "jobs2.txt", "run_24h | python train.py", alice, t=t_later + 25)
        CLP.colab_grab_tick(pid, t=t_later + 25, rng=rng)
        t2 = next(x for x in CLP.get_pool_host_view(pid, who=alice, t=t_later + 25)["grab"]["tasks"] if x["job_name"] == "run_24h")
        self.assertEqual(t2["expires_at"], round(t_later + 25) + 24 * 3600)
        s_0 = CLP.update_colab_grab_settings(pid, {"default_wait_h": 0}, who=alice, t=t_later + 30)["settings"]
        self.assertIsNone(s_0["default_wait_h"])

    def test_412_uses_pool_interval_and_keeps_429_backoff(self) -> None:
        """全档满卡时按本池周期等最早解冷，429 保持全池限流。"""
        self.assertEqual(FG.POOL_COOL_S, 180)
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_colab_grab_settings(
            pid, {"interval_s": 180, "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}]},
            who=alice, t=T0,
        )
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_412 | python train.py", alice, t=T0)
        rng = random.Random(21)

        # 第 1 档 A100 412 -> 冷却 180s（T0+182）并立刻顺延第 2 档 L4
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 2, rng=rng)
        v1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 2)["grab"]
        self.assertEqual(v1["tier_cool"]["A100:hm"], round(T0 + 182))
        self.assertEqual(v1["next_check_at"], round(T0 + 2))

        # 第 2 档 L4 于 T0+6 也 412 -> 冷却到 T0+186，全档冷却后 next_check_at 精确对齐最早解冷 T0+182
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 4), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 4)
        op2 = CLP.colab_grab_tick(pid, t=T0 + 4, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op2, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 6, rng=rng)
        v2 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 6)["grab"]
        self.assertEqual(v2["tier_cool"]["L4:std"], round(T0 + 186))
        self.assertEqual(v2["next_check_at"], round(T0 + 182))
        with mock.patch.object(CLP.util, "now", return_value=T0 + 6):
            gp2 = CLP.overview_pools_for_user(alice)[0]["grab_progress"]
        self.assertEqual(gp2["next_check_at"], float(round(T0 + 182)))

        # T0+181 仍在冷却不派单；T0+182 解冷立即重抢 A100，随后 429 仍按 >=60s 指数退避
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 181), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 181)
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 181, rng=rng)["pools"][pid]["dispatched"], [])
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 182), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 182)
        d3 = CLP.colab_grab_tick(pid, t=T0 + 182, rng=rng)["pools"][pid]["dispatched"]
        self.assertEqual(len(d3), 1)
        self.assertEqual(d3[0]["accel"], "A100")
        r429 = CLP.handle_grab_new_result(pid, d3[0]["op_id"], {"ok": False, "http_code": 429, "error_kind": "limited"}, t=T0 + 184, rng=rng)
        self.assertEqual(r429["action"], "backoff_429")
        self.assertGreaterEqual(r429["delay_s"], 60)
        self.assertLessEqual(r429["delay_s"], 900)
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 220), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 220)
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 220, rng=rng)["pools"][pid]["dispatched"], [])

    def test_1208_400_leaves_only_412_cooling_tier_aligns_next_check(self) -> None:
        """#1208：首档 412 冷却后次档 400 无资格时，next_check_at 对齐剩余唯一可用档位解冷时刻。"""
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_colab_grab_settings(
            pid, {"interval_s": 300, "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}]},
            who=alice, t=T0,
        )
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_mix | python train.py", alice, t=T0)
        rng = random.Random(31)
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 3, rng=rng)
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 5), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 5)
        op2 = CLP.colab_grab_tick(pid, t=T0 + 5, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op2, {"ok": False, "http_code": 400, "error_kind": "ineligible"}, t=T0 + 7, rng=rng)
        v = CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["grab"]
        self.assertEqual(v["next_check_at"], round(T0 + 303))

    def test_1254_colab_grab_single_interval_validation(self) -> None:
        """#1254：Colab 池单一固定间隔默认 30s、下限 15s（14s 拒收）、上限 3600s，与 has_custom_config 一致。"""
        self.assertEqual(CLP.GRAB_MIN_INTERVAL_S, 15)
        self.assertEqual(CLP.GRAB_DEFAULT_INTERVAL_S, 30)
        self.assertEqual(CLP.GRAB_DEFAULT_SETTINGS, {"interval_s": 30, "default_wait_h": None})
        self.assertEqual(FG.DEFAULT_SETTINGS, {"interval_s": 60, "default_wait_h": 48})

        pid, alice, _ = _seed_pool_env(self)
        s0 = CLP.get_pool_host_view(pid, who=alice, t=T0)["grab"]["settings"]
        self.assertEqual(s0, CLP.GRAB_DEFAULT_SETTINGS)

        # 未显式保存过任何配置的空壳池 has_custom_config 为 False
        fixtures.add_account("nova", "user", t=T0)
        nova = _ident("nova")
        CLP.ensure_pool("nova", t=T0)
        self.assertFalse(CLP.get_pool("colab:nova", for_viewer=nova)["has_custom_config"])

        # 15s / 45s / 3600s 均通过并严格输出单一 interval_s
        for sec in (15, 45, 3600):
            saved = CLP.update_colab_grab_settings(pid, {"interval_s": sec}, who=alice, t=T0 + 1)["settings"]
            self.assertEqual(saved, {"interval_s": sec, "default_wait_h": None})

        # 非法值拦截：14s、0、负数、3601s、布尔、浮点、非数字
        for bad in ({"interval_s": 14}, {"interval_s": 0}, {"interval_s": -15}, {"interval_s": 3601}, {"interval_s": True}, {"interval_s": 15.5}, {"interval_s": "abc"}):
            with self.assertRaises(CLP.ColabPoolError) as cm:
                CLP.update_colab_grab_settings(pid, bad, who=alice, t=T0 + 3)
            self.assertEqual(cm.exception.code, 400)

    def test_1254_colab_grab_fixed_schedule_and_legacy_compat(self) -> None:
        """#1254：固定 interval_s 推进零随机抖动；历史落盘 min_s/min_min 单向只读回退并钳位至 [15, 3600]。"""
        self.assertEqual(CLP.normalize_colab_grab_settings({"min_s": 25, "max_s": 90, "default_wait_h": None}), {"interval_s": 25, "default_wait_h": None})
        self.assertEqual(CLP.normalize_colab_grab_settings({"min_min": 3, "max_min": 7, "default_wait_h": None}), {"interval_s": 180, "default_wait_h": None})
        self.assertEqual(CLP.normalize_colab_grab_settings({"min_s": 5}), {"interval_s": 15, "default_wait_h": None})
        norm_grab = CLP._norm_colab_grab({"settings": {"min_min": 2, "max_min": 6, "default_wait_h": 12}})
        self.assertEqual(norm_grab["settings"], {"interval_s": 120, "default_wait_h": 12})

        # 固定步进无随机抖动
        for _ in range(10):
            self.assertEqual(CLP.next_colab_check_at(T0, {"interval_s": 15}), round(T0 + 15))
            self.assertEqual(CLP.next_colab_check_at(T0, {"interval_s": 30}), round(T0 + 30))

        pid, alice, _ = _seed_pool_env(self)
        CLP.update_colab_grab_settings(pid, {"interval_s": 15}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_15s | python train.py", alice, t=T0)
        CLP.colab_grab_tick(pid, t=T0, rng=random.Random(11))
        v = CLP.get_pool_host_view(pid, who=alice, t=T0)["grab"]
        self.assertEqual(v["next_check_at"], round(T0 + 15))

    def test_1254_colab_grab_15s_scheduler_wake_without_heartbeat(self) -> None:
        """#1254 R2：Colab 池设 15s 且无 30s 心跳/60s Fleet.tick 时，_GrabScheduler 按 next_check_at 精准唤醒下发。"""
        import threading
        from labmon import serve as SV

        pid, alice, _ = _seed_pool_env(self)
        wakes: list[int] = []
        FG.set_grab_wake_hook(lambda: wakes.append(1))
        try:
            # 无任务时 next_colab_grab_due_at 为 None，零空转
            self.assertIsNone(CLP.next_colab_grab_due_at(T0))
            CLP.update_colab_grab_settings(pid, {"interval_s": 15}, who=alice, t=T0)
            self.assertGreaterEqual(len(wakes), 1)
            wakes.clear()

            # 入队触发唤醒，且首枪任务立即可抢（due == T0）
            _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_15s_sched | python train.py", alice, t=T0)
            self.assertGreaterEqual(len(wakes), 1)
            self.assertEqual(CLP.next_colab_grab_due_at(T0), T0)

            # 首枪触发后模拟次轮等待（try_count=1 且 next_check_at=T0+15）：不发新心跳，仅靠 _GrabScheduler 推进
            CLP.colab_grab_tick(pid, t=T0)
            op1 = CLP.get_pool_host_view(pid, who=alice, t=T0)["grab"]["tasks"][0]["attempt"]["op_id"]
            CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 500, "error_kind": "transient"}, t=T0 + 1)
            # 构造非 412 冷却的 waiting 任务（try_count=1, next_check_at=T0+15）检验 15s 精准唤醒
            with DB.colab_write_tx("test-15s-due") as conn:
                row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
                ps = json.loads(row[0])
                ps["grab"]["tasks"][0].update(status="waiting", try_count=1, attempt=None, next_retry_at=None)
                ps["grab"]["next_check_at"] = round(T0 + 15)
                conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))

            clock = [T0 + 5]
            stop_ev = threading.Event()
            dispatched: list[str] = []
            sched = SV._GrabScheduler(
                stop_ev,
                now_fn=lambda: clock[0],
                scm_due_fn=lambda _now: None,
                colab_tick_fn=lambda now: dispatched.extend(x["op_id"] for x in (CLP.colab_grab_tick(pid, t=now)["pools"][pid]["dispatched"])),
            )
            # T0+5 时只等待 10s，不提前发单
            self.assertAlmostEqual(sched.step(), 10.0, delta=0.5)
            self.assertEqual(dispatched, [])
            # T0+15 精准唤醒并派发新 op（期间无任何 30s 心跳或 60s Fleet.tick）
            clock[0] = T0 + 15
            sched.step()
            self.assertEqual(len(dispatched), 1)
        finally:
            FG.clear_grab_wake_hook()

    def test_scheduler_refreshes_clock_between_colab_pools(self) -> None:
        import threading
        from labmon import serve, util
        from labmon.colab_pool import grab

        first, _, _ = _seed_pool_env(self)
        CLP.ensure_pool("bob", t=T0)
        seen = {}
        with util.freeze_clock(T0) as clock:
            def budget(pid, *, t):
                seen[pid] = t
                clock.advance(10)
                return {}

            sched = serve._GrabScheduler(
                threading.Event(), scm_due_fn=lambda now: None,
                colab_due_fn=mock.Mock(side_effect=[T0, None]),
            )
            with mock.patch.object(grab, "check_cu_budgets", side_effect=budget):
                sched.step()
                self.assertEqual(seen, {first: T0, "colab:bob": T0 + 10})
                seen.clear()
                CLP.colab_grab_tick(t=T0)
                self.assertEqual(seen, {first: T0, "colab:bob": T0})

    def test_1254_r2_concurrent_colab_grab_tick_dispatches_once(self) -> None:
        """#1254 R2 熔断同模式回归：双线程在 T0+15 并发调用 colab_grab_tick，仅原子下发 1 条 new 指令。"""
        import threading

        pid, alice, _ = _seed_pool_env(self)
        CLP.update_colab_grab_settings(pid, {"interval_s": 15}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_15s_conc | python train.py", alice, t=T0)
        # 首枪置为次轮等待态（try_count=1, next_check_at=T0+15）
        CLP.colab_grab_tick(pid, t=T0)
        with DB.colab_write_tx("prep-conc-15s") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            ps = json.loads(row[0])
            ps["grab"]["tasks"][0].update(status="waiting", try_count=1, attempt=None, next_retry_at=None)
            ps["grab"]["next_check_at"] = round(T0 + 15)
            ps["grab"]["pending_outbox"] = []
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        AG.provider_poll(pid, timeout=0.0, t=T0 + 1)

        barrier = threading.Barrier(2)
        dispatched: list[str] = []
        dlock = threading.Lock()

        def _worker() -> None:
            barrier.wait(timeout=2.0)
            res = CLP.colab_grab_tick(pid, t=T0 + 15)
            ops = (res.get("pools") or {}).get(pid, {}).get("dispatched") or []
            with dlock:
                dispatched.extend(x["op_id"] for x in ops)

        t1, t2 = threading.Thread(target=_worker), threading.Thread(target=_worker)
        t1.start(); t2.start()
        t1.join(timeout=5.0); t2.join(timeout=5.0)
        self.assertEqual(len(dispatched), 1)
        v = CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["grab"]
        self.assertEqual(v["next_check_at"], round(T0 + 30))
        polled = AG.provider_poll(pid, timeout=0.0, t=T0 + 15)["commands"]
        self.assertEqual([op["op_id"] for op in polled if op.get("op") == "new"], dispatched)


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
        name = CLP.model.managed_session_prefix(_alice.name) + "r1"
        lstate.mark_inflight("op-new-1", {"op": "new", "session_name": name, "started_at": T0})
        # 旧版 CLI 成功、端点尚未写回时，沿用已落盘的原操作凭证。
        lstate.note_managed_session(name, dict(managed=True, origin_op_id="op-new-1"))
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
                return 0, UPDATE_BANNER + f"[{name}] m-s-r1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", ""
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
        replay = daemon.handle_command({"op_id": "op-new-1", "op": "new", "payload": {"session_name": name}})
        self.assertTrue(replay["ok"])
        refused_stop = daemon.handle_command({"op_id": "op-s-man", "op": "stop", "payload": {"session_name": "my-personal-nb"}})
        self.assertFalse(refused_stop["ok"])
        self.assertEqual(refused_stop["error_kind"], "forbidden")
        refused_op = daemon.handle_command({"op_id": "op-bad", "op": "shell", "payload": {}})
        self.assertEqual(refused_op["error_kind"], "forbidden")

    def test_multi_member_host_view_adopt_and_http_provider_routes(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        fixtures.Clock(fixed=T0).install(self)
        # 任意多人成员（5 人池，绝无 2 人上限）
        for nm in ("bob", "carol", "dave"):
            join_colab_pool(pid, nm, who=alice, t=T0)
        t_alice = U.token_add("alice", "cli", ["read", "project"])[0]
        t_dave = U.token_add("dave", "cli", ["read", "project"])[0]
        t_eve = U.token_add("eve", "cli", ["read", "project"])[0]
        t_boss = U.token_add("boss", "cli", ["read", "project", "admin"])[0]

        from threading import Event
        from types import SimpleNamespace
        from labmon import serve
        scheduler = serve._GrabScheduler(Event(), now_fn=lambda: T0)
        board = SimpleNamespace(grab_sched=scheduler, shutdown_ev=Event(), min_client_commit=None)

        def request(method, path, payload=None, *, token):
            code, _, data = fixtures.memory_request(path, token, body=payload, method=method, board=board)
            return code, json.loads(data) if data else {}

        # Provider 经 HTTP 上报手工会话
        c_hb, hb = request(
            "POST", "/api/colab/provider/heartbeat",
            {"reconciled": True, "sessions": [{"name": "manual-shared", "endpoint": "m-s-9", "accel": "L4", "high_mem": False}]},
            token=prov_tok,
        )
        self.assertEqual((c_hb, hb["ok"]), (200, True))
        self.assertTrue(scheduler.wake.is_set())
        with mock.patch.object(CLP, "colab_grab_tick") as tick:
            scheduler.step()
            tick.assert_called_once_with(pid, t=T0)
        # 普通成员可查看供给状态，只有池主能收编。
        c_d, d_view = request("GET", f"/api/colab/pools/{pid}/host", token=t_dave)
        self.assertEqual(c_d, 200)
        self.assertNotIn("stoppable", d_view["manual_sessions"][0])
        self.assertNotIn("web_guide", d_view["grab_progress"])
        for token in (t_dave, t_boss):
            self.assertEqual(request("POST", f"/api/colab/pools/{pid}/manual/stop",
                                        {"session_name": "manual-shared"}, token=token)[0], 403)
        self.assertEqual(d_view["adoptable_sessions"][0]["name"], "manual-shared")
        self.assertEqual(request("GET", f"/api/colab/pools/{pid}/host", token=t_eve)[0], 403)
        self.assertEqual(request("GET", f"/api/colab/pools/{pid}/host", token=t_boss)[0], 403)
        for token in (t_dave, t_boss):
            self.assertEqual(request("POST", f"/api/colab/pools/{pid}/adopt", {"session_name": "manual-shared"}, token=token)[0], 403)
        c_ad, ad = request("POST", f"/api/colab/pools/{pid}/adopt", {"session_name": "manual-shared"}, token=t_alice)
        self.assertEqual(c_ad, 200, ad)
        self.assertTrue(ad["ok"])
        # 仅池主可轮换令牌，普通成员 dave 403
        self.assertEqual(request("POST", f"/api/colab/pools/{pid}/provider/token", {"action": "issue"}, token=t_dave)[0], 403)
        self.assertEqual(request("POST", f"/api/colab/pools/{pid}/provider/token", {"action": "issue", "rotate": True}, token=t_alice)[0], 200)

    def test_resume_cannot_unfreeze_or_advance_pool(self):
        pid, owner, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "one | echo demo", owner)
        AG.provider_record_heartbeat(pid, dict(_sample(T0+1), reconciled=False, sessions=[]), provider_id="p1", t=T0+1)
        CLP.colab_grab_tick(pid, t=T0+2)
        join_colab_pool(pid, "bob", who=owner, t=T0+2)
        AG.provider_enqueue(pid, "ping", {}, op_id="pending", t=T0+2)
        self.assertNotIn("pending_ops", CLP.get_pool_host_view(pid, who=_ident("bob"), t=T0+2)["provider"])
        with mock.patch.object(LS, "ident", return_value="second"):
            CLP.colab_grab_tick(pid, t=T0+3)
            view = CLP.get_pool_host_view(pid, who=owner, t=T0+3)
            task, = view["grab"]["tasks"]
            self.assertEqual(task["status"], "paused")
            self.assertTrue(view["grab_progress"]["lease_frozen"])
            self.assertEqual(view["provider"]["pending_ops"]["outbox"], 1)
            with mock.patch.object(AG, "provider_refresh_deferred_gens", return_value=0) as refresh:
                reply = CLP.control_colab_grab_task(pid, "resume", task["id"], who=owner, t=T0+4)
                self.assertEqual(reply["task"]["status"], "waiting")
                self.assertTrue(reply["lease_frozen"])
                AG.provider_record_heartbeat(pid, dict(_sample(T0+5), sessions=[]), provider_id="p1", t=T0+5)
                self.assertFalse(CLP.colab_grab_tick(pid, t=T0+5)["pools"][pid]["dispatched"])
                with self.assertRaises(CLP.ColabPoolError) as denied:
                    CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=_ident("bob"), t=T0+6)
                self.assertEqual(denied.exception.code, 403)
                self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0+6))
                refresh.assert_not_called()
                result = CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=owner, t=T0+7)
                self.assertFalse(result["lease_frozen"])
                refresh.assert_called_once()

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
        _seed_created_card(pid, "labmon-pool-alice-s2")
        _heartbeat_and_tick(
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
        # 推进至下一次停卡重试拿到新 stop_op_id，再以精确 stop_op_id 确认释卡（无 instance_id 严核 stop_op_id，P1-V09）
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2ph-2", "sample_seq": 2, "observed_at": T0 + 400,
                  "sessions": [{"name": "labmon-pool-alice-s2", "endpoint": "m-s-2", "accel": "T4", "managed": True}]},
            provider_id="p1", t=T0 + 400,
        )
        stop_op2 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 400)["warm_cards"][0]["stop_op_id"]
        CLP.handle_provider_ack(
            pid, {"op_id": stop_op2, "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-s2"},
            provider_id="p1", t=T0 + 401,
        )
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 401)["warm_cards"]), 0)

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
        # 启动结果未明，保留上报通道和预约，防止重复执行
        fail = CLP.handle_provider_ack(
            pid,
            {"op_id": res["launch_op_id"], "op": "launch_worker", "ok": False, "session_name": d1["session_name"], "instance_id": res["instance_id"], "error": "boom"},
            provider_id="p1", t=T0 + 8,
        )
        self.assertEqual(fail["detail"]["action"], "held")
        self.assertIsNotNone(AG.token_info(pl["host_id"]))
        self.assertIn(pl["host_id"], CLP.active_pool_hosts(pid))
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
        orph, err_o = CH.parse_colab_sessions("[?] m-s-x | Hardware: A100 | Shape: STANDARD | Variant: GPU\n", rc=0)
        self.assertIsNone(err_o)
        self.assertEqual((len(orph), orph[0]["name"]), (1, "?"))

        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(3))["pools"][pid]["dispatched"][0]
        CLP.handle_grab_new_result(pid, d1["op_id"], {"ok": False, "error_kind": "timeout"}, t=T0 + 10)
        # 1) sessions 查询失败（ok=False）不得解除冻结
        CLP.handle_provider_ack(pid, {"op_id": "rec-f", "op": "sessions", "ok": False, "sessions": []}, provider_id="p1", t=T0 + 15)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 2) 含同卡型未命名会话也不得解除冻结重开第二台 VM
        CLP.handle_provider_ack(
            pid, {"op_id": "rec-q", "op": "sessions", "ok": True, "sessions": [{"name": "?", "endpoint": "m-s-q", "accel": "A100"}]},
            provider_id="p1", t=T0 + 20,
        )
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 20)["grab"]["tasks"][0]["status"], "needs_reconcile")

        out = CLP.handle_provider_heartbeat(pid, {**_sample(T0 + 21), "sessions": orph, "reconciled": True},
                                            provider_id="p1", t=T0 + 21)
        self.assertTrue(out["reconcile_accepted"])
        self.assertEqual(out["reconciled"][0]["reason"], "anonymous_endpoint")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 21)["grab"]["tasks"][0]["status"], "needs_reconcile")

    def test_p1_01_inflight_session_in_heartbeat_not_stolen_by_absorb(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(4))["pools"][pid]["dispatched"][0]
        # 会话在 new 回执之前提前出现在心跳：不应被建为 warm_idle 抢跑 Absorb
        CLP.handle_provider_heartbeat(
            pid,
            {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "endpoint": "m-s-1", "accel": "A100", "high_mem": True}]},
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
                **_sample(T0 + 5), "reconciled": True, "sessions_ok": True,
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

    def test_outbox_pending_ack_only_unblocks_independent_commands(self):
        pid, _, _ = _seed_pool_env(self)
        def poll(*pending):
            return AG.provider_poll(pid, timeout=0, t=T0 + 2, pending_acks=pending)["commands"]

        AG.provider_enqueue(pid, "keepalive", {"instance_id": "one"}, op_id="a", control_gen=1, t=T0)
        self.assertEqual([c["op_id"] for c in poll()], ["a"])
        for oid, iid, gen in (("b", "one", 2), ("c", "two", 3)):
            AG.provider_enqueue(pid, "keepalive", {"instance_id": iid}, op_id=oid, control_gen=gen, t=T0)
        self.assertEqual(poll(), [])
        self.assertEqual(poll("unknown", "b"), [])
        free, = poll("a")
        self.assertEqual(free["op_id"], "c")
        self.assertIsNone(AG.provider_op_delivered_at(pid, "b"))
        for oid in ("a", "c"):
            AG.provider_ack(pid, dict(op="keepalive", op_id=oid, ok=True), provider_id="demo", t=T0 + 2)
        later, = poll()
        self.assertEqual(later["op_id"], "b")
        self.assertGreater(later["control_gen"], free["control_gen"])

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

    def _replace_disappeared_a100_with_t4(self, job_line: str) -> tuple[str, U.Ident]:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", job_line, alice, t=T0)
        _seed_created_card(pid, "labmon-pool-alice-z1")
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-z1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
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
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-z1-1", "sample_seq": 1, "observed_at": T0 + 10, "sessions": []}, provider_id="p1", t=T0 + 10)
        self.assertEqual(len(CLP.active_pool_hosts(pid)), 1)
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-z1-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": []}, provider_id="p1", t=T0 + 20)
        self.assertEqual(CLP.active_pool_hosts(pid), set())
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 20)["warm_cards"], [])

        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        CLP.update_pool_config(pid, {"idle_release_s": 0}, who=alice, t=T0 + 30)
        _seed_created_card(pid, "labmon-pool-alice-r9", T0 + 31)
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r9-1", "sample_seq": 3, "observed_at": T0 + 31,
                  "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]},
            provider_id="p1", t=T0 + 31,
        )
        return pid, alice

    def test_requeued_job_uses_compatible_t4_before_idle_stop(self) -> None:
        pid, alice = self._replace_disappeared_a100_with_t4("j1 | python a.py")
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 35)["warm_cards"][0]
        self.assertEqual((card["state"], card["job_name"]), ("launching", "j1"))
        self.assertNotIn("stop_op_id", card)

    def test_p1_05_06_releasing_retry_alert_and_disappeared_card_convergence(self) -> None:
        # 回排任务只接 A100，T4 才能自然空闲。连续失败 3 次后验证重试和告警（P1-05 / P2-R02）。
        pid, alice = self._replace_disappeared_a100_with_t4("j1 | python a.py # gpu=A100")
        with mock.patch.object(CLP, "_notify_colab_grab") as notify_m:
            cur_t = T0 + 35
            for idx in range(3):
                card = CLP.get_pool_host_view(pid, who=alice, t=cur_t)["warm_cards"][0]
                self.assertEqual((card["state"], card["release_kind"]), ("releasing", "idle"))
                cur_stop = card["stop_op_id"]
                CLP.handle_provider_ack(
                    pid, {"op_id": cur_stop, "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-r9", "error": "net"},
                    provider_id="p1", t=cur_t, rng=random.Random(idx),
                )
                if idx < 2:
                    cur_t += 600
                    AG.provider_record_heartbeat(pid, {**_sample(cur_t), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]}, provider_id="p1", t=cur_t)
                    CLP.colab_grab_tick(pid, t=cur_t)
            notify_m.assert_called_once()
            self.assertIn("confirm shutdown", notify_m.call_args.args[1].render("en"))
        AG.provider_poll(pid, timeout=0.0, t=cur_t + 1)
        cur_t += 1000
        AG.provider_record_heartbeat(pid, {**_sample(cur_t), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-r9", "endpoint": "e9", "accel": "T4"}]}, provider_id="p1", t=cur_t)
        CLP.colab_grab_tick(pid, t=cur_t)
        retry_stops = [c for c in AG.provider_poll(pid, timeout=0.0, t=cur_t + 1)["commands"] if c["op"] == "stop"]
        self.assertTrue(retry_stops)

    def test_p1_07_launch_timeout_and_keepalive_dead_converge(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        _seed_created_card(pid, "labmon-pool-alice-to1")
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-to1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        # 超过 launch_deadline 未上线，保留预留并冻结
        AG.provider_poll(pid, timeout=0.0, t=T0 + 6)
        _heartbeat_and_tick(
            pid, {**_sample(T0 + CLP.GRAB_LAUNCH_GRACE_S + 20), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-to1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + CLP.GRAB_LAUNCH_GRACE_S + 20,
        )
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 400)["warm_cards"][0]["state"], "reconcile_hold")

        # 守护保活返回 alive=False 时主动发 keepalive ack 触发服务端止损
        sent: list[dict] = []
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ka.json",
            runner=lambda a, to, si: (0, "", ""),
            requester=lambda b, m, p, bd, to: (sent.append(dict(bd or {})), (200, {"ok": True}))[1],
            clock=lambda: T0 + 1000, sleep=lambda _: None,
        )
        d.state.note_managed_session("labmon-pool-alice-ka1", {"managed": True, "origin_op_id": "new-ka", "remote_pid": 99, "last_keepalive_at": T0})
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
        tok_p = self.tmp / "drive_oauth.json"
        tok_p.write_text(json.dumps({
            "access_token": "ya29.fake_short_tok",
            "refresh_token": "1//rt-fake",
            "expires_at": T0 + 3000.0,
            "scope": "https://www.googleapis.com/auth/drive",
        }), encoding="utf-8")
        fake_colab = self.tmp / "fake-colab"
        fake_colab.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_colab.chmod(0o755)
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "drv.json",
            colab_bin=str(fake_colab),
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            drive_auth=CD.DriveAuthProvider(token_path=tok_p, env={}, clock=lambda: T0),
            clock=lambda: T0, sleep=lambda _: None,
        )
        d.state.note_managed_session("labmon-pool-alice-d1", {"managed": True, "origin_op_id": "new-test"})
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
        self.assertEqual(CC.classify_error("ProxyError: Cannot connect to proxy", command="stop"), "proxy")
        self.assertNotIn("--high-mem", CH.build_colab_new_argv("colab", "labmon-pool-a-1", accel="V5E1", high_mem=True))

        # P2-03 + P2-04 + 切主整池冻结 + P2-05 + P2-07
        pid, alice, prov_tok = _seed_pool_env(self)
        join_colab_pool(pid, "bob", who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(8))["pools"][pid]["dispatched"][0]
        # 手工 reconcile 对 submitting 立即转 needs_reconcile，并校验真实 reconcile_op_id
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        self.assertEqual(rec["task"]["status"], "needs_reconcile")
        CLP.handle_provider_ack(
            pid,
            {"op_id": rec["task"]["reconcile_op_id"], "op": "sessions", "ok": True, "sample_id": "s-rec-p2", "sample_seq": 1, "observed_at": T0 + 3, "sessions": [], "attempt_op_id": d1["op_id"]},
            provider_id="p1", t=T0 + 3,
        )
        # 改 targets 刷新未提交任务 + cancel 抑制下一轮重建
        CLP.update_colab_grab_settings(pid, {"targets": [{"accel": "T4", "high_mem": False}]}, who=alice, t=T0 + 4)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 4)["grab"]["tasks"][0]["targets"], [{"accel": "T4", "high_mem": False}])
        CLP.control_colab_grab_task(pid, "cancel", d1["task_id"], who=alice, t=T0 + 5)
        self.assertEqual(CLP.colab_grab_tick(pid, t=T0 + 6, rng=random.Random(8))["pools"][pid]["dispatched"], [])
        # P2-05 池主与成员计数完全一致 + P2-07 稳定心跳不递增队列版本
        CLP.handle_provider_heartbeat(
            pid, {**_sample(T0 + 10), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "man-1", "endpoint": "e1", "accel": "T4"}]},
            provider_id="p1", t=T0 + 10,
        )
        ov_a = next(p for p in CLP.overview_pools_for_user(alice) if p["pool_id"] == pid)
        ov_b = next(p for p in CLP.overview_pools_for_user(_ident("bob")) if p["pool_id"] == pid)
        self.assertEqual(ov_a["adoptable_sessions_count"], ov_b["adoptable_sessions_count"])
        sig1 = DB.colab_queue_sig()
        CLP.handle_provider_heartbeat(
            pid, {**_sample(T0 + 20), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "man-1", "endpoint": "e1", "accel": "T4"}]},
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

        # #1582：new 成功后立刻快发会话态心跳并异步唤醒统计线程（不阻塞主轮询线程），统计线程刷出 usage 后随下拍心跳送达看板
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
        self.assertEqual(hb_usages, [])
        self.assertTrue(d._stats_force and d._stats_wake.is_set())
        d._refresh_usage_and_drive_cache(force=False)
        self.assertEqual(d.send_heartbeat(include_usage=False)[0], 200)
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
        _seed_created_card(pid, "labmon-pool-alice-sq1")
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-sq1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        _poll_and_sync_online(pid, T0 + 6, target_op=card["launch_op_id"])
        # P0-N01：单次空快照消费一次（missing_count=1），连续 tick 绝不重复消费旧 snapshot_seq 误杀
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-sq1-1", "sample_seq": 1, "observed_at": T0 + 10, "sessions": []}, provider_id="p1", t=T0 + 10)
        CLP.colab_grab_tick(pid, t=T0 + 11)
        CLP.colab_grab_tick(pid, t=T0 + 12)
        wc1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 12)["warm_cards"]
        self.assertEqual((len(wc1), wc1[0]["missing_count"], len(CLP.active_pool_hosts(pid))), (1, 1, 1))
        # P0-N03：保活 ProbeError 仅计 probe_error_count 不停卡；process_dead 转冻结（强制携带 instance_id）
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ka_err.json",
            runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}),
            clock=lambda: T0 + 15, sleep=lambda _: None,
        )
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("net blip", kind="transient")):
            d.state.note_managed_session("labmon-pool-alice-sq1", {"origin_op_id": "new-ka"})
            kr = d._keepalive_one("ka-1", {"session_name": "labmon-pool-alice-sq1", "remote_pid": 77, "instance_id": card["instance_id"], "launch_op_id": card["launch_op_id"], "attempt_id": card["attempt_id"]})
        self.assertEqual((kr["status"], kr["alive"]), ("probe_error", None))
        CLP.handle_provider_ack(pid, {"op_id": "ka-pe-1", "op": "keepalive", "ok": False, "status": "probe_error", "alive": None, "session_name": "labmon-pool-alice-sq1", "instance_id": card["instance_id"], "launch_op_id": card["launch_op_id"], "attempt_id": card["attempt_id"]}, provider_id="p1", t=T0 + 16)
        wc_pe = CLP.get_pool_host_view(pid, who=alice, t=T0 + 16)["warm_cards"][0]
        self.assertEqual((wc_pe["state"], wc_pe["probe_error_count"]), ("busy", 1))
        CLP.handle_provider_ack(pid, {"op_id": "ka-pd-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-sq1", "instance_id": card["instance_id"], "launch_op_id": card["launch_op_id"], "attempt_id": card["attempt_id"]}, provider_id="p1", t=T0 + 17)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 17)["warm_cards"][0]["state"], "reconcile_hold")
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
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 6), "reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": [d1["op_id"]]}, provider_id="p1", t=T0 + 6)
        CLP.handle_provider_ack(pid, {"op_id": rec_op, "op": "sessions", "ok": True, "sample_id": "s-n02-1", "sample_seq": 1, "observed_at": T0 + 7, "sessions": [], "attempt_op_id": d1["op_id"], "inflight_ops": [d1["op_id"]]}, provider_id="p1", t=T0 + 7)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 清除 inflight_ops 后用新 reconcile_op（带真实 sample_id 与 observed_at）解除冻结，进入第二轮 submitting
        rec2 = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 10)
        rec_op2 = rec2["task"]["reconcile_op_id"]
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 11), "reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 11)
        CLP.handle_provider_ack(pid, {"op_id": rec_op2, "op": "sessions", "ok": True, "sample_id": "s-n02-2", "sample_seq": 2, "observed_at": T0 + 12, "sessions": [], "attempt_op_id": d1["op_id"], "inflight_ops": []}, provider_id="p1", t=T0 + 12)
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 400), "reconciled": True, "sessions_ok": True, "sessions": [], "inflight_ops": []}, provider_id="p1", t=T0 + 400)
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
        _seed_created_card(pid, "labmon-pool-alice-jb1")
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-jb1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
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
        _seed_created_card(pid, "labmon-pool-alice-rf1", T0 + 20)
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 20), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-rf1", "endpoint": "e2", "accel": "L4"}]},
            provider_id="p1", t=T0 + 20,
        )
        with mock.patch.object(EP, "register_agent", side_effect=RuntimeError("reg boom")), mock.patch.object(CLP, "_notify_colab_grab") as notify_m:
            for step in range(3):
                AG.provider_poll(pid, timeout=0.0, t=T0 + 21 + step * 10)
                if step < 2:
                    wc_s = CLP.get_pool_host_view(pid, who=alice, t=T0 + 22 + step * 10)["warm_cards"][0]
                    self.assertEqual(wc_s["idle_since"], T0 + 20)
                    _heartbeat_and_tick(
                        pid, {**_sample(T0 + 25 + step * 10), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-rf1", "endpoint": "e2", "accel": "L4"}]},
                        provider_id="p1", t=T0 + 25 + step * 10,
                    )
            notify_m.assert_called_once()
            self.assertIn("failed agent registrations", notify_m.call_args.args[1].render("en"))
        wc_end = CLP.get_pool_host_view(pid, who=alice, t=T0 + 60)["warm_cards"][0]
        self.assertEqual(wc_end["state"], "reconcile_hold")

    def test_p1_n03_normal_finish_persists_done_and_unblocks_downstream(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py # after=j1"], t=T0)
        _seed_created_card(pid, "labmon-pool-alice-ok1")
        _heartbeat_and_tick(
            pid, {**_sample(T0 + 5), "reconciled": True, "sessions_ok": True, "sessions": [{"name": "labmon-pool-alice-ok1", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid, aid = polled["payload"]["host_id"], polled["payload"]["instance_id"], polled["payload"]["attempt_id"]
        # 1) 首次同步确认上线
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid, "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # 2) 任务正常完成 rc=0 后，即便随后会话消失或调用 confirm_instance_stopped 也绝不误标 killed/143
        EP.sync_agent_state(
            hid, status={"running": []},
            usage=[{"name": "j1", "attempt_id": aid, "project": "proj-a", "rc": 0, "t0": T0 + 7, "t1": T0 + 30}],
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
        self.assertEqual(fail_lw["detail"]["action"], "held")
        old_stop_op = _manual_stop(pid, d1["session_name"], T0+8)
        CLP.handle_provider_ack(pid, {"op_id": old_stop_op, "op": "stop", "ok": False, "confirmed": False, "session_name": d1["session_name"]}, provider_id="p1", t=T0 + 9)
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 300), "reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "origin_op_id": d1["op_id"], "endpoint": "e1", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=T0 + 300)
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
        lstate.mark_inflight("lw-crash-1", {"op": "launch_worker", "session_name": "labmon-pool-alice-c1", "host_id": "h-c1", "instance_id": "i-c1", "remote_pid": 4321, "log": "/tmp/a.log"})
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
                pid, {**_sample(T0 + 12), "op_id": "rec-fz", "op": "sessions", "ok": True, "attempt_op_id": d1["op_id"],
                      "sessions": [{"name": d1["session_name"], "origin_op_id": d1["op_id"], "endpoint": "m-s-f", "accel": "A100", "high_mem": True}]},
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
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 2), "reconciled": True, "sessions_ok": True, "sessions": [{"name": d1["session_name"], "origin_op_id": d1["op_id"], "endpoint": "e1", "accel": "A100"}]}, provider_id="p1", t=T0 + 2)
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
        args_no_url = CH.build_host_run_args(pool_id=pid, urls=[], token_file=Path("/tmp/t.tok"))
        self.assertNotIn("--url", args_no_url)


class ColabHostFinalAuditRegressionTest(MediumTest):
    """第三轮终审（#580）全部 3 P0 + 9 P1 + 5 P2 并发与故障注入回归单测。"""

    def test_p0_r01_multi_endpoint_redeliver_same_sample_never_kills_running(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        _seed_created_card(pid, "labmon-pool-alice-r01")
        _heartbeat_and_tick(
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
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-empty-2", "observed_at": T0 + 25, "sessions": []}, provider_id="p1", t=T0 + 25)
        self.assertEqual(CLP.active_pool_hosts(pid), set())

    def test_p0_r02_reconcile_reset_cancels_unpolled_new_no_double_alloc(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        rng = random.Random(101)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]
        # 首次 new 尚未被 Provider 领取 → 手工 reconcile → 空心跳解除冻结复位 waiting
        CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r02-1", "observed_at": T0 + 3, "sessions": []}, provider_id="p1", t=T0 + 3)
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
        _seed_created_card(pid, "labmon-pool-alice-r03")
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r03-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-r03", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        AG.provider_poll(pid, timeout=0.0, t=T0 + 6)
        # 启动超时冻结，确认消失前必须持续占槽，严禁同轮或下轮开出新卡
        t_to = T0 + CLP.GRAB_LAUNCH_GRACE_S + 20
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r03-2", "observed_at": t_to,
                  "sessions": [{"name": "labmon-pool-alice-r03", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=t_to,
        )
        self.assertEqual(CLP.colab_grab_tick(pid, t=t_to + 1, rng=random.Random(3))["pools"][pid]["dispatched"], [])
        polled = AG.provider_poll(pid, timeout=0.0, t=t_to + 2)["commands"]
        # 已领取但未回执，过期后唯一许可是原实例只读复核，不得开卡、启动或停卡。
        probe, = polled
        self.assertEqual(probe["op"], "launch_worker")
        self.assertIs(probe["payload"]["probe_only"], True)
        self.assertNotIn("agent_token", probe["payload"])
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=t_to+2)["warm_cards"][0]["state"], "reconcile_hold")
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
        _seed_created_card(pid, "labmon-pool-alice-x01")
        _heartbeat_and_tick(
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
        _seed_created_card(pid, "labmon-pool-alice-mv1")
        _heartbeat_and_tick(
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
        AG.provider_ack(pid, {"op_id": "op-disk-1", "op": "ping", "ok": True}, provider_id="p1", t=T0 + 4.5)
        # P2-R01：已作废的旧 stop 写入撤销墓碑，延迟冲刷绝不复活旧 stop；当前 releasing 卡的新 stop 正常投递
        with DB.colab_write_tx("注入 releasing 热卡匹配 stop-new-4") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-s1"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-s1", "state": "releasing", "release_kind": "manual", "stop_op_id": "stop-new-4"}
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
                      "sessions": [{"name": d1["session_name"], "origin_op_id": d1["op_id"], "endpoint": "e1", "accel": "A100", "high_mem": True}]},
                provider_id="p1", t=T0 + 12,
            )
            self.assertEqual(hb["reconciled"][0]["action"], "frozen_held")
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 12))
        # 路径 C：抢卡任务全 done，仅剩 launching 热卡时切主仍触发冻结并拦截 launch_worker
        CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 20)
        _heartbeat_and_tick(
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
        _seed_created_card(pid, "labmon-pool-alice-p07")
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-r07-1", "observed_at": T0 + 5,
                  "sessions": [{"name": "labmon-pool-alice-p07", "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 5,
        )
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        st_p = self.tmp / "p07.json"
        CH.ProviderLocalState(st_p, pid).mark_inflight(card["launch_op_id"], {"op": "launch_worker", "session_name": "labmon-pool-alice-p07", "host_id": card["host_id"], "instance_id": card["instance_id"], "remote_pid": 88})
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
        cur_stop = _manual_stop(pid, card["session_name"], T0+8)
        ign = CLP.handle_provider_ack(pid, {"op_id": "stop-stale-old", "op": "stop", "ok": False, "confirmed": False, "session_name": "labmon-pool-alice-p07"}, provider_id="p1", t=T0 + 9)
        self.assertTrue(ign["detail"].get("ignored_stale_stop"))
        CLP.handle_provider_ack(pid, {"op_id": "stop-stale-ok", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-p07", "instance_id": card["instance_id"]}, provider_id="p1", t=T0 + 10)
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
        _seed_created_card(pid, "labmon-pool-alice-q01")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": sess_on}, provider_id="p1", t=T0 + 5)
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid = polled["payload"]["host_id"], polled["payload"]["instance_id"]
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        # T+20 完整在线采样 → T+30 新空采样（missing_count=1）→ T+31 迟到空 ACK（observed_at=T+12）不得累加误杀
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": sess_on}, provider_id="p1", t=T0 + 20)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-3", "sample_seq": 3, "observed_at": T0 + 30, "sessions": []}, provider_id="p1", t=T0 + 30)
        CLP.handle_provider_ack(pid, {"op_id": "rec-late-1", "op": "sessions", "ok": True, "sample_id": "s-late", "observed_at": T0 + 12, "sessions": []}, provider_id="p1", t=T0 + 31)
        # 连续发送无 sample_id 的裸空心跳同样严禁累加 missing_count
        for k in range(3):
            _heartbeat_and_tick(pid, {**_sample(T0 + 32 + k), "reconciled": True, "sessions_ok": True, "sessions": []}, provider_id="p1", t=T0 + 32 + k)
        wc = CLP.get_pool_host_view(pid, who=alice, t=T0 + 35)["warm_cards"]
        self.assertEqual((len(wc), wc[0]["missing_count"]), (1, 1))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_p0_q02_duplicate_old_heartbeat_preserves_inflight_and_float_submit_at(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        rng = random.Random(202)
        hb_old = {"reconciled": True, "sessions_ok": True, "sample_id": "s-old-1", "sample_seq": 1, "observed_at": T0 + 10.1, "inflight_ops": [], "sessions": []}
        _heartbeat_and_tick(pid, hb_old, provider_id="p1", t=T0 + 10.1, rng=rng)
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
        _seed_created_card(pid, "labmon-pool-alice-q03")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        polled = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        # 启动失败后保留预约，热卡等待复核
        CLP.handle_provider_ack(
            pid,
            {"op_id": polled["op_id"], "op": "launch_worker", "ok": False, "session_name": "labmon-pool-alice-q03", "instance_id": polled["payload"]["instance_id"], "provider_boot_id": "b1", "provider_sample_seq": 2, "provider_observed_at": T0 + 20},
            provider_id="p1", t=T0 + 20,
        )
        # P0-Q03：收到早于停卡供给侧基线（seq=2, obs=T+15）的空快照，绝不删除 releasing 卡
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-early", "sample_seq": 2, "observed_at": T0 + 15, "sessions": []}, provider_id="p1", t=T0 + 21)
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 21)["warm_cards"]), 1)
        # P1-Q02：此时出现第二张兼容热卡，唯一容量守门计入 releasing 热卡，严禁突破 max_concurrent=1 预留第二张热卡
        _seed_created_card(pid, "labmon-pool-alice-q03b", T0 + 25)
        s2 = [*s1, {"name": "labmon-pool-alice-q03b", "endpoint": "e2", "accel": "L4"}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-3", "sample_seq": 3, "observed_at": T0 + 25, "sessions": s2}, provider_id="p1", t=T0 + 25)
        cards = {c["session_name"]: c["state"] for c in CLP.get_pool_host_view(pid, who=alice, t=T0 + 25)["warm_cards"]}
        self.assertEqual(cards["labmon-pool-alice-q03"], "reconcile_hold")
        self.assertEqual(cards["labmon-pool-alice-q03b"], "warm_idle")

    def test_p0_q04_p1_q07_launch_op_credential_terminal_recovery_and_strict_read(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        s1 = [{"name": "labmon-pool-alice-q04", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-q04")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid, aid1 = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]
        # j1 正常上线并结束 → 按 #1171 终态必须先进 resetting（绝不跳过 reset 直跳 warm_idle）
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid1, "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid, t=T0 + 7)
        EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "attempt_id": aid1, "project": "proj-a", "rc": 0, "t0": T0 + 7, "t1": T0 + 10}], instance_id=iid, t=T0 + 10)
        c_rst = CLP.get_pool_host_view(pid, who=alice, t=T0 + 10)["warm_cards"][0]
        self.assertEqual(c_rst["state"], "resetting")
        # 模拟新冷启会话 s2（未启过 Agent）验证 P0-Q04/P1-Q07：新 launching 严禁采信旧 synced_once，且 DB 回调失败巡检补交终态
        _seed_created_card(pid, "labmon-pool-alice-q04b", T0 + 11)
        s2 = [{"name": "labmon-pool-alice-q04b", "endpoint": "e2", "accel": "A100", "high_mem": True}]
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2", "sample_seq": 2, "observed_at": T0 + 11, "sessions": [*s1, *s2]}, provider_id="p1", t=T0 + 11)
        with DB.colab_write_tx("释放第一张卡占槽以验证新卡冷启") as conn:
            conn.execute("UPDATE colab_leases SET state = 'released' WHERE pool_id = ?", (pid,))
            ps_q = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps_q["grab"]["warm_cards"].pop("labmon-pool-alice-q04", None)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps_q), pid))
        CLP.colab_grab_tick(pid, t=T0 + 12)
        rows_mid = {r["name"]: r["status"] for r in CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"]}
        self.assertEqual((rows_mid["j1"], rows_mid["j2"]), ("done", "pending"))
        p2 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 13)["commands"] if c["op"] == "launch_worker"][0]
        hid2, iid2, aid2 = p2["payload"]["host_id"], p2["payload"]["instance_id"], p2["payload"]["attempt_id"]
        self.assertNotEqual(iid2, iid)
        self.assertEqual(json.loads(EP._file(hid2).read_text(encoding="utf-8")).get("expected_launch_op_id"), p2["op_id"])
        with mock.patch.object(CLP, "on_ephemeral_agent_synced", side_effect=RuntimeError("db fail")):
            with self.assertRaises(RuntimeError):
                EP.sync_agent_state(hid2, status={"running": []}, usage=[{"name": "j2", "attempt_id": aid2, "project": "proj-a", "rc": 0, "t0": T0 + 14, "t1": T0 + 15}], instance_id=iid2, t=T0 + 15)
        CLP.colab_grab_tick(pid, t=T0 + 16)
        self.assertEqual({r["name"]: r["status"] for r in CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"]}["j2"], "done")
        # P1-Q07：confirm_managed_release 遇文件读取异常绝不清除 pending_cleanups
        with DB.colab_write_tx("注入 cleanup") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            CLP._queue_cleanup_in_tx(ps["grab"], hid2, iid2, T0 + 17)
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
        _seed_created_card(pid, "labmon-pool-alice-ls1")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": sess}, provider_id="p1", t=T0 + 5)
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
        AG.provider_ack(pid, {"op_id": "op-g1", "op": "ping", "ok": True}, provider_id="p1", t=T0 + 5.1)
        AG.provider_ack(pid, {"op_id": "op-g2", "op": "ping", "ok": True}, provider_id="p1", t=T0 + 5.2)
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
            ps["grab"]["warm_cards"]["labmon-pool-alice-dup"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-dup", "instance_id": "inst-new", "state": "busy"}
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
        CH.ProviderLocalState(st_p, pid).mark_inflight("lw-q04", {"op": "launch_worker", "session_name": "labmon-pool-alice-q04", "host_id": "h-q04", "instance_id": "i-q04", "remote_pid": 88})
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


class ColabHostFinalPassClosureTest(MediumTest):
    """第五轮架构级终审（#584）全闭环故障注入单测：逐条覆盖全部 5 P0 + 10 P1 + 3 P2。"""

    def test_p0_v01_v02_warm_card_reuse_new_instance_no_online_bypass_and_keepalive_guard(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=1, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        s1 = [{"name": "labmon-pool-alice-v01", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-v01")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v01-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 5.5)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid1, aid1 = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]
        # P0-V01：拆除 body.get("online") 旁路——未真实 sync_agent_state 时即便传 online=True 仍保持 launching/pending
        ack_no = CLP.handle_provider_ack(pid, {"op_id": p1["op_id"], "op": "launch_worker", "ok": True, "online": True, "session_name": "labmon-pool-alice-v01", "instance_id": iid1}, provider_id="p1", t=T0 + 6)
        self.assertTrue(ack_no["detail"].get("awaiting_online"))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid1, "project": "proj-a", "t0": T0 + 7}]}, instance_id=iid1, t=T0 + 7)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")
        # j1 正常跑完 → 按 #1171 先进 resetting；模拟旧会话停止并重建同名新会话（冷启），分配全新 instance_id 并吊销旧令牌
        EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "attempt_id": aid1, "project": "proj-a", "rc": 0, "t0": T0 + 7, "t1": T0 + 10}], instance_id=iid1, t=T0 + 10)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 10)["warm_cards"][0]["state"], "resetting")
        with DB.colab_write_tx("模拟旧会话重建为全新未启动会话") as conn:
            ps_v1 = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps_v1["grab"]["warm_cards"]["labmon-pool-alice-v01"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-v01", "endpoint": "e1", "accel": "A100", "high_mem": True, "state": "warm_idle", "idle_since": T0 + 10.5}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps_v1), pid))
        CLP.colab_grab_tick(pid, t=T0 + 11)
        p2 = _poll_and_sync_online(pid, T0 + 12)[0]
        iid2 = p2["payload"]["instance_id"]
        self.assertNotEqual(iid2, iid1)
        # 旧 j1 Agent（旧 instance_id）迟到同步被拒（stale_instance=True 且旧令牌已吊销）；旧 j1 保活 process_dead 均被忽略绝不误杀 j2（P0-V02）
        stale_sync = EP.sync_agent_state(hid, status={"running": []}, instance_id=iid1, t=T0 + 13)
        self.assertTrue(stale_sync and stale_sync.get("stale_instance"))
        with self.assertRaises(U.Denied):
            AG.auth({"Authorization": f"Bearer {p1['payload']['agent_token']}"}, t=T0 + 13)
        ign1 = CLP.handle_provider_ack(pid, {"op_id": "ka-old-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-v01", "instance_id": iid1}, provider_id="p1", t=T0 + 14)
        ign2 = CLP.handle_provider_ack(pid, {"op_id": "ka-noid-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-v01"}, provider_id="p1", t=T0 + 15)
        self.assertTrue(ign1["detail"].get("ignored_instance_mismatch") and ign2["detail"].get("ignored_instance_mismatch"))
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 15)["warm_cards"][0]["state"], "busy")
        # 守护 keepalive_due_sessions 强制透传 instance_id / launch_op_id / attempt_id
        d = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "ka_id.json", runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 900, sleep=lambda _: None)
        d.state.note_managed_session("labmon-pool-alice-v01", {"managed": True, "instance_id": iid2, "launch_op_id": p2["op_id"], "attempt_id": p2["payload"]["attempt_id"], "remote_pid": 99, "last_keepalive_at": T0})
        with mock.patch.object(CR, "exec_remote", return_value={"alive": False}):
            ka_list = d.keepalive_due_sessions()
        self.assertEqual((ka_list[0]["instance_id"], ka_list[0]["launch_op_id"], ka_list[0]["attempt_id"]), (iid2, p2["op_id"], p2["payload"]["attempt_id"]))

    def test_p0_v03_p1_v02_v10_sample_freeze_restart_seq_reconcile_resample_and_strict_sessions_ack(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(31))["pools"][pid]["dispatched"][0]
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 2)
        # P0-V03：无 sample_id 或缺 observed_at 的 sessions ACK 严禁拿 op_id/now 代填解冻 needs_reconcile
        r_noid = CLP.handle_provider_ack(pid, {"op_id": rec["task"]["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [], "attempt_op_id": d1["op_id"]}, provider_id="p1", t=T0 + 5)
        self.assertEqual(r_noid["detail"]["reconciled"][0]["reason"], "missing_sample_identity")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # P1-V02 + P1-V10：跨重启持久化 sample_seq 单调递增不归零；reconcile_on_startup 执行在途 stop 后必重采停卡后快照不复活已停卡
        st_p = self.tmp / "v10_state.json"
        st0 = CH.ProviderLocalState(st_p, pid)
        st0.note_managed_session("labmon-pool-alice-s9", {"origin_op_id": "new-v10", "endpoint": "e1"})
        st0.mark_inflight("stop-v10", {"op": "stop", "release_kind": "manual", "session_name": "labmon-pool-alice-s9", "host_id": "h-s9", "instance_id": "i-s9"})
        ls_calls = {"n": 0}
        hbs: list[dict] = []
        clk = [T0 + 100.0]
        def fake_runner(argv, to, si):
            if argv[1] == "sessions":
                ls_calls["n"] += 1
                clk[0] += 1.0
                if ls_calls["n"] <= 2:
                    return 0, "[labmon-pool-alice-s9] e1 | Hardware: L4 | Shape: STANDARD | Variant: GPU\n", ""
                return 1, "[colab] No active sessions found on server.\n", ""
            if argv[1] == "stop":
                clk[0] += 5.0
                return 0, "stopped\n", ""
            return 0, "Current balance: 80 CU\n", ""
        def fake_req(base, method, path, body, timeout):
            if "heartbeat" in path and isinstance(body, dict):
                hbs.append(dict(body))
            return 200, {"ok": True}
        d_a = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p, runner=fake_runner, requester=fake_req, clock=lambda: clk[0], sleep=lambda _: None)
        d_a.reconcile_on_startup()
        self.assertEqual(hbs[-1]["sessions"], [])
        seq_after_first = hbs[-1]["sample_seq"]
        self.assertGreaterEqual(seq_after_first, 2)
        # 重启构造全新守护实例，sample_seq 必须严格延续递增不归零
        d_b = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p, runner=fake_runner, requester=fake_req, clock=lambda: clk[0], sleep=lambda _: None)
        d_b.reconcile_on_startup()
        self.assertGreater(hbs[-1]["sample_seq"], seq_after_first)
        self.assertNotEqual(hbs[-1]["boot_id"], hbs[0]["boot_id"])

    def test_p0_v04_unified_capacity_with_inflight_grab_and_atomic_cancel_on_absorb(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=alice, t=T0)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", par=2, t=T0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | python 1.py", "j2 | python 2.py"], t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(41))["pools"][pid]["dispatched"][0]
        # 在途 new(gen=1) 为 j1 占满 max_concurrent=1：不命中 j1 的外部租约申请必须被统一容量守门 409 拦截
        with self.assertRaises(CLP.ColabPoolError) as ce:
            CLP.acquire_lease(pid, "proj-a", "extra-vm-1", holder="alice", t=T0 + 2)
        self.assertEqual(ce.exception.code, 409)
        # 收编手工热卡命中 j1：同事务排除被替任务并通过容量，同时原子作废未领取旧 new(gen=1)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v04-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": [{"name": "manual-a100", "endpoint": "e-m", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=T0 + 5)
        ad = CLP.adopt_manual_session(pid, "manual-a100", who=alice, t=T0 + 6)
        self.assertEqual(ad["absorbed"]["job_name"], "j1")
        # provider_poll 绝不同时返回旧 new(gen=1) 与新 launch_worker(gen=2)
        cmds = AG.provider_poll(pid, timeout=0.0, t=T0 + 7)["commands"]
        self.assertEqual([c["op"] for c in cmds], ["launch_worker"])
        self.assertNotIn(d1["op_id"], [c["op_id"] for c in cmds])

    def test_p0_v05_reconcile_delivered_at_causal_floor_and_strict_provider_state_read(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0 + 10.1, rng=random.Random(51))["pools"][pid]["dispatched"][0]
        # T+10.3 供给侧领取 new（携带同源供给侧基线 boot_id=b1, sample_seq=1, observed_at=T0+10.3）
        polled = AG.provider_poll(
            pid, timeout=0.0, t=T0 + 10.3,
            provider_boot_id="b1", provider_sample_seq=1, provider_observed_at=T0 + 10.3,
        )["commands"]
        self.assertEqual(polled[0]["op_id"], d1["op_id"])
        self.assertAlmostEqual(AG.provider_op_delivered_at(pid, d1["op_id"]) or 0.0, T0 + 10.3, places=3)
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 10.4)
        # 迟到空快照 (boot_id=b1, sample_seq=1, observed_at=T0+10.2) 早于投递供给侧基线，绝不解除 needs_reconcile
        r_early = CLP.handle_provider_ack(
            pid,
            {"op_id": rec["task"]["reconcile_op_id"], "op": "sessions", "ok": True, "boot_id": "b1", "sample_id": "s-v05-early", "sample_seq": 1, "observed_at": T0 + 10.2, "sessions": [], "attempt_op_id": d1["op_id"]},
            provider_id="p1", t=T0 + 10.5,
        )
        self.assertEqual(r_early["detail"]["reconciled"][0]["reason"], "stale_snapshot_before_submit_or_delivery")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 10.5)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 严格晚于投递供给侧基线（sample_seq=2 > 1）的新快照才允许解除冻结
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-v05-fresh", "sample_seq": 2, "observed_at": T0 + 10.6, "sessions": []}, provider_id="p1", t=T0 + 10.6)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 10.6)["grab"]["tasks"][0]["status"], "waiting")
        # Provider 状态文件损坏时，心跳与 sessions ACK 均显式抛错绝不按空覆盖 inflight_ops
        AG._provider_state_file(pid).write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            AG.provider_record_heartbeat(pid, {**_sample(T0 + 11), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 11)
        with self.assertRaises(ValueError):
            CLP.handle_provider_ack(pid, {"op_id": "rec-corrupt", "op": "sessions", "ok": True, "sample_id": "s-c", "observed_at": T0 + 12, "sessions": []}, provider_id="p1", t=T0 + 12)

    def test_p1_v01_v03_v04_lease_frozen_inspect_head_of_line_order_and_same_instance_multi_token(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-v134", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-v134")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v134-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 6)["commands"] if c["op"] == "launch_worker"][0]
        hid, iid, tok1 = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["agent_token"]
        # P1-V04：同 instance_id 重投 launch_worker 再次 register_agent 后，首次签发旧令牌 tok1 仍可鉴权
        reg2, _ = EP.register_agent({"project": "proj-a", "host_id": hid, "instance_id": iid, "colab_pool": pid, "expected_launch_op_id": p1["op_id"]}, who="alice", who_role="admin", t=T0 + 7)
        self.assertNotEqual(reg2["agent_token"], tok1)
        self.assertIsNotNone(AG.auth({"Authorization": f"Bearer {tok1}"}, t=T0 + 7))
        self.assertIsNotNone(AG.auth({"Authorization": f"Bearer {reg2['agent_token']}"}, t=T0 + 7))
        # P1-V01：先令 ephemeral 落盘 synced_once=True，再切主冻结 → 巡检绝不把 launching 补交为 running/busy
        with mock.patch.object(CLP, "on_ephemeral_agent_synced", side_effect=RuntimeError("db blip")):
            with self.assertRaises(RuntimeError):
                EP.sync_agent_state(hid, status={"running": [{"name": "j1", "project": "proj-a", "t0": T0 + 8}]}, instance_id=iid, t=T0 + 8)
        with mock.patch.object(LS, "ident", return_value="new-primary-v01"):
            CLP.colab_grab_tick(pid, t=T0 + 9)
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 9))
            self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "pending")
            self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 9)["warm_cards"][0]["state"], "launching")
        # P1-V03：gen=1 首次 poll 响应丢失处于未到期重投窗口时，gen=2 暂停投递直至 gen=1 确认或到期重投
        AG.clear_provider(pid)
        AG.provider_enqueue(pid, "ping", {}, op_id="hol-g1", control_gen=1, t=T0 + 20)
        self.assertEqual([c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 21)["commands"]], ["hol-g1"])
        AG.provider_enqueue(pid, "ping", {}, op_id="hol-g2", control_gen=2, t=T0 + 22)
        self.assertEqual(AG.provider_poll(pid, timeout=0.0, t=T0 + 25)["commands"], [])
        AG.provider_ack(pid, {"op_id": "hol-g1", "op": "ping", "ok": True}, provider_id="p1", t=T0 + 26)
        self.assertEqual([c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 27)["commands"]], ["hol-g2"])

    def test_p1_v05_v06_p2_v02_strict_local_outbox_read_stale_gen_keep_inflight_and_decoupled_hb(self) -> None:
        import threading, time
        pid, _alice, prov_tok = _seed_pool_env(self)
        # P1-V05：ProviderLocalState 文件损坏显式抛错停机；stale_gen 拒绝保留本地 inflight_ops
        bad_st = self.tmp / "bad_local.json"
        bad_st.write_text('{"control_gen": 1, "inflight_ops": []}', encoding="utf-8")
        with self.assertRaises(ValueError):
            CH.ProviderLocalState(bad_st, pid)
        ok_st = self.tmp / "stale_keep.json"
        d = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=ok_st, runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 10, sleep=lambda _: None)
        d.state.accept_control_gen(5)
        d.state.mark_inflight("op-stale-keep", {"op": "launch_worker", "session_name": "labmon-pool-alice-x"})
        ack_s = d.handle_command({"op_id": "op-stale-keep", "op": "launch_worker", "control_gen": 3, "payload": {"session_name": "labmon-pool-alice-x"}})
        self.assertEqual(ack_s["error_kind"], "stale_gen")
        self.assertIsNotNone(d.state.get_inflight("op-stale-keep"))
        # P2-V02：outbox items/cancelled 字段类型损坏立即抛 ValueError 且保持 loaded=False
        AG._provider_outbox_file(pid).parent.mkdir(parents=True, exist_ok=True)
        AG._provider_outbox_file(pid).write_text('{"rev": 1, "items": [], "cancelled": {}}', encoding="utf-8")
        AG._PROV_HUBS.clear()
        with self.assertRaises(ValueError):
            AG.provider_poll(pid, timeout=0.0, t=T0 + 12)
        self.assertFalse(AG._provider_chan(pid).loaded)
        # P1-V06：独立后台保活线程阻塞时，纯心跳线程依然按 heartbeat_s 稳定发出 >=2 次心跳
        hb_ok = threading.Event()
        hb_n = {"n": 0}
        def req_hb(base, method, path, body, timeout):
            if "heartbeat" in path:
                hb_n["n"] += 1
                if hb_n["n"] >= 2:
                    hb_ok.set()
                    d_dec.stop_ev.set()
                return 200, {"ok": True}
            d_dec.stop_ev.wait(timeout=0.3)
            return 200, {"commands": []}
        d_dec = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "dec.json", heartbeat_s=0.05, runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""), requester=req_hb, clock=time.time, sleep=lambda s: d_dec.stop_ev.wait(timeout=min(s, 0.05)))
        d_dec.keepalive_s = 0.05
        d_dec.reconciled = True
        with mock.patch.object(d_dec, "keepalive_due_sessions", side_effect=lambda: (d_dec.stop_ev.wait(timeout=0.5), [])[1]):
            d_dec.run_forever(once=False)
        self.assertTrue(hb_ok.is_set() and hb_n["n"] >= 2)

    def test_p1_v07_v08_v09_p2_v01_v03_busy_finish_strict_stop_ack_cancel_err_and_zero_write_hb(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-v789", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-v789")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v7-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = _poll_and_sync_online(pid, T0 + 6)[0]
        hid, iid = p1["payload"]["host_id"], p1["payload"]["instance_id"]
        # P2-V01：稳定不变在线热卡连发新采样心跳，用 SQLite trace 验证零 UPDATE colab_pools 写盘
        writes: list[str] = []
        with DB.colab_write_tx("挂接 trace") as conn:
            conn.set_trace_callback(lambda sql: writes.append(sql) if "UPDATE colab_pools" in sql else None)
        try:
            CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v7-2", "sample_seq": 2, "observed_at": T0 + 15, "sessions": s1}, provider_id="p1", t=T0 + 15)
            CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-v7-3", "sample_seq": 3, "observed_at": T0 + 25, "sessions": s1}, provider_id="p1", t=T0 + 25)
        finally:
            with DB.colab_write_tx("卸载 trace") as conn:
                conn.set_trace_callback(None)
        self.assertEqual(writes, [])
        # P1-V07 / #1171 P0-C：busy 卡 ephemeral 已落盘 done/0 但此前回调异常未回收，巡检自动补交终态并转 resetting（经 Agent cleaned 确认才回 warm_idle）
        aid_v7 = p1["payload"]["attempt_id"]
        with mock.patch.object(CLP, "on_ephemeral_agent_synced", side_effect=RuntimeError("db blip")):
            with self.assertRaises(RuntimeError):
                EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "attempt_id": aid_v7, "project": "proj-a", "rc": 0, "t0": T0 + 6, "t1": T0 + 30}], instance_id=iid, t=T0 + 30)
        CLP.colab_grab_tick(pid, t=T0 + 31)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "done")
        c_v7 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 31)["warm_cards"][0]
        self.assertEqual(c_v7["state"], "resetting")
        CLP.on_ephemeral_agent_synced({
            "colab_pool": pid, "host_id": hid, "instance_id": iid,
            "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned", "lease_id": c_v7["reset_lease_id"], "attempt_id": c_v7["reset_attempt_id"], "lease_gen": c_v7["reset_gen"]},
        }, t=T0 + 31.5)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 31.5)["warm_cards"][0]["state"], "warm_idle")
        # P1-V08：confirm_instance_stopped(strict_read=True) 读 ephemeral 遇 OSError 显式抛错，绝不误标 killed/143
        with DB.colab_write_tx("模拟未启动新会话") as conn:
            ps_v8 = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            for c_v8 in ps_v8["grab"]["warm_cards"].values():
                c_v8.pop("agent_launched", None)
                c_v8.pop("warm_agent_ready", None)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps_v8), pid))
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j2 | python b.py"], t=T0 + 32)
        CLP.colab_grab_tick(pid, t=T0 + 33)
        p2 = _poll_and_sync_online(pid, T0 + 34)[0]
        with mock.patch.object(Path, "read_text", side_effect=OSError("io fail")):
            with self.assertRaises(OSError):
                CLP.confirm_instance_stopped(p2["payload"]["host_id"], p2["payload"]["instance_id"], strict_read=True, t=T0 + 35)
        # P1-V09 & P2-V03：无 instance_id 旧 stop ACK 若 op_id != cur_stop_op 必须忽略；过时 stop 撤销遇 OSError 不阻断当前有效 stop
        with DB.colab_write_tx("注入 releasing 热卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-v9"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-v9", "instance_id": "inst-new-9", "state": "releasing", "release_kind": "manual", "stop_op_id": "stop-cur-9"}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        ign = CLP.handle_provider_ack(pid, {"op_id": "stop-old-noid", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-v9"}, provider_id="p1", t=T0 + 40)
        self.assertTrue(ign["detail"].get("ignored_instance_mismatch"))
        AG.clear_provider(pid)
        AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-v9"}, op_id="stop-stale-9", control_gen=1, t=T0 + 41)
        AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-v9"}, op_id="stop-cur-9", control_gen=2, t=T0 + 42)
        with mock.patch.object(AG, "provider_cancel_op", side_effect=OSError("disk full")):
            stops = [c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 43)["commands"] if c["op"] == "stop"]
        self.assertEqual(stops, ["stop-cur-9"])


class ColabHostV6AuditClosureTest(MediumTest):
    """第六轮终审（#586）8 点精准收口高保真回归单测：全覆盖 P0-V02/V03/V04/V05/N01 + P1-V04/V05/V08/V09/V10/N01/N02/N03/N04 + P2-V02/N01。"""

    def test_v6_p0_v02_v03_n01_keepalive_triplet_hb_obs_and_restart_watermark(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-v6a", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-v6a")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = _poll_and_sync_online(pid, T0 + 6)[0]
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 6)["warm_cards"][0]
        # P0-V02：进入 busy 保留完整三元组；错 launch_op_id 或缺 attempt_id 均被忽略绝不触发 releasing/stop
        self.assertEqual((card["state"], card["launch_op_id"], card["attempt_id"]), ("busy", p1["op_id"], p1["payload"]["attempt_id"]))
        bad1 = CLP.handle_provider_ack(pid, {"op_id": "ka-bad-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-v6a", "instance_id": card["instance_id"], "launch_op_id": "wrong-lop"}, provider_id="p1", t=T0 + 7)
        bad2 = CLP.handle_provider_ack(pid, {"op_id": "ka-bad-2", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-v6a", "instance_id": card["instance_id"], "launch_op_id": card["launch_op_id"]}, provider_id="p1", t=T0 + 8)
        self.assertTrue(bad1["detail"].get("ignored_instance_mismatch") and bad2["detail"].get("ignored_instance_mismatch"))
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 8)["warm_cards"][0]["state"], "busy")
        # P0-V03：有 sample_id 但缺失 observed_at 的空心跳绝不推进破坏性计数、绝不误杀 running
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2", "sample_seq": 2, "observed_at": T0 + 20, "sessions": s1}, provider_id="p1", t=T0 + 20)
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-no-obs", "sample_seq": 3, "sessions": []}, provider_id="p1", t=T0 + 25)
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-no-obs-2", "sample_seq": 4, "sessions": []}, provider_id="p1", t=T0 + 26)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")
        # P0-N01：清空内存水位线模拟看板重启，随后收到 T+10/T+11 迟到空 ACK 因持久化 Provider 水位=20 全部拦截，绝不误杀
        CLP._MEM_WATERMARKS.clear()
        CLP.handle_provider_ack(pid, {"op_id": "rec-old-1", "op": "sessions", "ok": True, "sample_id": "s-late-1", "observed_at": T0 + 10, "sessions": []}, provider_id="p1", t=T0 + 27)
        CLP.handle_provider_ack(pid, {"op_id": "rec-old-2", "op": "sessions", "ok": True, "sample_id": "s-late-2", "observed_at": T0 + 11, "sessions": []}, provider_id="p1", t=T0 + 28)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "running")

    def test_v6_p0_v04_p1_n01_p2_n01_inflight_cap_attempt_cancel_and_clean_done(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(61))["pools"][pid]["dispatched"][0]
        # P0-V04：d1 已投递且在 inflight_ops 中 → 收编匹配热卡严禁突破 max_concurrent=1 强抢启动
        AG.provider_poll(pid, timeout=0.0, t=T0 + 1)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-6b-1", "sample_seq": 1, "observed_at": T0 + 2, "inflight_ops": [d1["op_id"]], "sessions": [{"name": "manual-a1", "endpoint": "e1", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=T0 + 2)
        ad1 = CLP.adopt_manual_session(pid, "manual-a1", who=alice, t=T0 + 3)
        self.assertIsNone(ad1["absorbed"])
        # P1-N01：放宽到 max_concurrent=2 收编标旧尝试取消后，若收编卡启动失败且旧抢卡对账复位 waiting，新尝试绝不被旧 cancel_requested 拦截
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=T0 + 4)
        CLP.colab_grab_tick(pid, t=T0 + 5)
        lw_ad = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        CLP.handle_provider_ack(pid, {"op_id": lw_ad["launch_op_id"], "op": "launch_worker", "ok": False, "session_name": "manual-a1", "instance_id": lw_ad["instance_id"]}, provider_id="p1", t=T0 + 6)
        CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 7)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-6b-2", "sample_seq": 2, "observed_at": T0 + 8, "inflight_ops": [], "sessions": []}, provider_id="p1", t=T0 + 8)
        AG.provider_ack(pid, {"op_id": d1["op_id"], "op": "new", "ok": False, "error_kind": "timeout"}, provider_id="p1", t=T0 + 9)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-6b-3", "sample_seq": 3, "observed_at": T0 + 400, "inflight_ops": [], "sessions": []}, provider_id="p1", t=T0 + 400, rng=random.Random(62))
        d2 = CLP.colab_grab_tick(pid, t=T0 + 400, rng=random.Random(62))["pools"][pid]["dispatched"][0]
        self.assertIn(d2["op_id"], [c["op_id"] for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 401)["commands"] if c["op"] == "new"])
        # P2-N01：正常抢卡成功进入 done，绝不误写 cancel_requested / absorbed_by_session
        CLP.handle_grab_new_result(pid, d2["op_id"], {"ok": True, "session_name": d2["session_name"], "endpoint": "e2", "accel": "A100", "high_mem": True}, t=T0 + 402)
        hist = next(x for x in CLP.get_pool_host_view(pid, who=alice, t=T0 + 402)["grab"]["history"] if x["id"] == d1["task_id"])
        self.assertFalse(hist.get("cancel_requested"))
        self.assertIsNone(hist.get("absorbed_by_session"))

    def test_v6_p0_v05_p1_n02_v04_persisted_delivered_at_freeze_gen_and_unlimited_same_inst_tokens(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        d1 = CLP.colab_grab_tick(pid, t=T0 + 10.1, rng=random.Random(63))["pools"][pid]["dispatched"][0]
        # P0-V05 复现 A + B：首投 T+10.3 → 重投 T+41（携带同源供给侧基线 seq=1, obs=T+41）→ 收到 timeout ACK 删 outbox 后，迟到快照 s-v05-40(seq=1, obs=T+40) 仍被持久化 prov_base 拦截
        AG.provider_poll(pid, timeout=0.0, redeliver_s=10.0, t=T0 + 10.3, provider_boot_id="b1", provider_sample_seq=1, provider_observed_at=T0 + 10.3)
        AG.provider_poll(pid, timeout=0.0, redeliver_s=10.0, t=T0 + 41.0, provider_boot_id="b1", provider_sample_seq=1, provider_observed_at=T0 + 41.0)
        CLP.handle_provider_ack(pid, {"op_id": d1["op_id"], "op": "new", "ok": False, "error_kind": "timeout"}, provider_id="p1", t=T0 + 42.0)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-v05-40", "sample_seq": 1, "observed_at": T0 + 40.0, "sessions": []}, provider_id="p1", t=T0 + 43.0)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 43.0)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # P1-N02：用严格推进同源基线（seq=2 > 1）的快照解冻 d1，再测试切主冻结放行 stop(gen+1) 后解冻刷新 launch_worker 代次零 stale_gen
        _seed_created_card(pid, "labmon-pool-alice-f1")
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-v05-44", "sample_seq": 2, "observed_at": T0 + 44.0, "sessions": []}, provider_id="p1", t=T0 + 44.0)
        for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 45.0)["commands"]:
            AG.provider_ack(pid, {"op_id": c["op_id"], "op": c["op"], "ok": True}, provider_id="p1", t=T0 + 45.5)
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-n02-1", "sample_seq": 3, "observed_at": T0 + 50, "sessions": [{"name": "labmon-pool-alice-f1", "endpoint": "e1", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=T0 + 50)
        p_lw = [c for c in AG.provider_poll(pid, timeout=0.0, redeliver_s=10.0, t=T0 + 51)["commands"] if c["op"] == "launch_worker"][0]
        with mock.patch.object(LS, "ident", return_value="node-v6-new"):
            self.assertTrue(CLP.is_pool_lease_frozen(pid, t=T0 + 52))
            with DB.colab_write_tx("注入另一 releasing 卡") as conn:
                ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
                ps["grab"]["warm_cards"]["labmon-pool-alice-f2"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-f2", "state": "releasing", "release_kind": "manual", "stop_op_id": "stop-f2"}
                conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
            AG.provider_enqueue(pid, "stop", {"session_name": "labmon-pool-alice-f2"}, op_id="stop-f2", control_gen=int(p_lw["control_gen"]) + 1, t=T0 + 53)
            frozen_cmds = AG.provider_poll(pid, timeout=0.0, redeliver_s=10.0, t=T0 + 65)["commands"]
            self.assertEqual([c["op"] for c in frozen_cmds], ["stop"])
            AG.provider_ack(pid, {"op_id": "stop-f2", "op": "stop", "ok": True, "confirmed": True}, provider_id="p1", t=T0 + 66)
            CLP.update_colab_grab_settings(pid, {"unfreeze": True}, who=alice, t=T0 + 67)
            unfrozen = [c for c in AG.provider_poll(pid, timeout=0.0, redeliver_s=10.0, t=T0 + 80)["commands"] if c["op"] == "launch_worker"][0]
            self.assertGreater(int(unfrozen["control_gen"]), int(frozen_cmds[0]["control_gen"]))
            d_chk = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "n02_d.json", runner=lambda a, to, si: (0, "", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 81, sleep=lambda _: None)
            self.assertTrue(d_chk.state.accept_control_gen(int(frozen_cmds[0]["control_gen"])))
            self.assertTrue(d_chk.state.accept_control_gen(int(unfrozen["control_gen"])))
        # P1-V04：同 (host_id, instance_id) 连续 6 次重投注册后首枚令牌依然有效
        hid_t, iid_t = p_lw["payload"]["host_id"], p_lw["payload"]["instance_id"]
        toks = [EP.register_agent({"project": "proj-a", "host_id": hid_t, "instance_id": iid_t, "colab_pool": pid, "expected_launch_op_id": p_lw["op_id"]}, who="alice", who_role="admin", t=T0 + 90 + i)[0]["agent_token"] for i in range(6)]
        self.assertIsNotNone(AG.auth({"Authorization": f"Bearer {toks[0]}"}, t=T0 + 100))

    def test_v6_p1_v05_v08_v09_v10_n03_n04_p2_v02_strict_reads_atomic_reconcile_tombstone_and_stats_decouple(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        # P1-V05 & P2-V02：嵌套损坏记录（null / 缺 op）均抛 ValueError 且 outbox 保持 loaded=False
        p_bad = self.tmp / "nested_bad.json"
        p_bad.write_text('{"control_gen": 1, "inflight_ops": {"op1": null}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            CH.ProviderLocalState(p_bad, pid)
        AG._provider_outbox_file(pid).parent.mkdir(parents=True, exist_ok=True)
        AG._provider_outbox_file(pid).write_text('{"rev": 1, "items": {"op1": null}, "cancelled": []}', encoding="utf-8")
        AG._PROV_HUBS.clear()
        with self.assertRaises(ValueError):
            AG.provider_poll(pid, timeout=0.0, t=T0 + 1)
        self.assertFalse(AG._provider_chan(pid).loaded)
        AG.clear_provider(pid)
        # P1-V08：托管 releasing 实例第二次 read_text 抛 OSError 时保留 pending_cleanups，重试落账真实 done/0
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-v6d", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-v6d")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-6d-1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = _poll_and_sync_online(pid, T0 + 6)[0]
        hid, iid, aid_v6 = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]
        doc = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        doc.update(state="releasing", managed_release=True, drained=True, jobs=[{"id": "j1", "attempt_id": aid_v6, "status": "done", "rc": 0}])
        EP._file(hid).write_text(json.dumps(doc), encoding="utf-8")
        with DB.colab_write_tx("注入 releasing 补偿") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            CLP._queue_cleanup_in_tx(ps["grab"], hid, iid, T0 + 7)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        orig_rt, calls = Path.read_text, {"n": 0}
        def fail_second_ep(self_p, *a, **kw):
            if self_p == EP._file(hid):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("second read failed")
            return orig_rt(self_p, *a, **kw)
        with mock.patch.object(Path, "read_text", fail_second_ep):
            self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 8)["cleaned"], 0)
        self.assertEqual(CLP.flush_pool_side_effects(pid, t=T0 + 9)["cleaned"], 1)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id=pid)[0]["rows"][0]["status"], "done")
        # P1-N03 / #1171 P0-C：attempt 已 done 但卡仍 busy 时，巡检转 resetting，经 Agent cleaned 确认回 warm_idle
        CLP.colab_grab_tick(pid, t=T0 + 10)
        c_n3 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 10)["warm_cards"][0]
        self.assertEqual(c_n3["state"], "resetting")
        CLP.on_ephemeral_agent_synced({"colab_pool": pid, "host_id": hid, "instance_id": iid, "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned", "lease_id": c_n3["reset_lease_id"], "attempt_id": c_n3["reset_attempt_id"], "lease_gen": c_n3["reset_gen"]}}, t=T0 + 10.5)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 10.5)["warm_cards"][0]["state"], "warm_idle")
        # P1-V09 & P1-V10：双方无 instance_id 旧 stop 被拒；停卡后停卡前迟到 sessions ACK 不复活热卡
        with DB.colab_write_tx("注入无 instance_id 的 releasing 卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-noid"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-noid", "state": "releasing", "release_kind": "manual", "stop_op_id": "stop-cur-noid"}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        self.assertTrue(CLP.handle_provider_ack(pid, {"op_id": "stop-old-noid", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-noid"}, provider_id="p1", t=T0 + 20)["detail"].get("ignored_instance_mismatch"))
        CLP.handle_provider_ack(pid, {"op_id": "stop-cur-noid", "op": "stop", "ok": True, "confirmed": True, "session_name": "labmon-pool-alice-noid", "provider_boot_id": "b1", "provider_sample_seq": 1, "provider_observed_at": T0 + 21}, provider_id="p1", t=T0 + 21)
        CLP.handle_provider_ack(pid, {"op_id": "rec-prestop", "op": "sessions", "ok": True, "boot_id": "b1", "sample_id": "s-prestop", "observed_at": T0 + 19, "sessions": [{"name": "labmon-pool-alice-noid", "endpoint": "e-old", "accel": "T4"}]}, provider_id="p1", t=T0 + 22)
        self.assertNotIn("labmon-pool-alice-noid", [c["session_name"] for c in CLP.get_pool_host_view(pid, who=alice, t=T0 + 22)["warm_cards"]])
        # P1-N04：常规心跳 send_heartbeat(include_usage=False) 绝不同步调用 usage/Drive 扫描，只异步唤醒统计线程
        d_st = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, pool_root="labmon-pool", state_path=self.tmp / "st_dec.json", runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 30, sleep=lambda _: None)
        with mock.patch.object(CH, "read_colab_usage", side_effect=AssertionError("hb must not sync usage")), \
             mock.patch.object(EP, "read_drive_quota", side_effect=AssertionError("hb must not sync drive")):
            self.assertEqual(d_st.send_heartbeat(include_usage=False)[0], 200)
        self.assertTrue(d_st._stats_wake.is_set())


class ColabHostCodexReviewRegressionTest(MediumTest):
    """线上 GitHub Codex 首轮审查 2 P1 + 2 P2 回归门禁（目录按 instance_id 隔离、跨机时钟偏差同源因果、usage/drive None 缓存保护、日志同步）。"""

    def tearDown(self) -> None:
        AG._PROV_HUBS.clear()
        CLP._MEM_WATERMARKS.clear()
        super().tearDown()

    def test_codex_p1_1_warm_card_reuse_isolates_dirs_by_instance_id(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python train.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-reuse", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-reuse")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-r1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = _poll_and_sync_online(pid, T0 + 6)[0]
        hid, iid1, aid1 = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]
        self.assertEqual(p1["payload"]["data_root"], f"/tmp/labmon/{hid}/{iid1}")
        self.assertEqual(p1["payload"]["worker_home"], f"/tmp/labmon/{hid}/{iid1}/labmon")
        self.assertEqual(p1["payload"]["jobs_file"], f"/tmp/labmon/leases/{aid1}/work/jobs.txt")
        self.assertEqual(json.loads(EP._file(hid).read_text(encoding="utf-8")).get("data_root"), f"/tmp/labmon/{hid}/{iid1}")
        # 首次执行失败转 resetting；重建冷启空卡后 queue_retry 重试生成新 instance_id 与隔离目录
        EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "attempt_id": aid1, "project": "proj-a", "rc": 1, "t0": T0 + 6, "t1": T0 + 9}], instance_id=iid1, t=T0 + 9)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 9)["warm_cards"][0]["state"], "resetting")
        with DB.colab_write_tx("重建冷启空卡以验证新 instance_id 目录隔离") as conn:
            ps_r = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps_r["grab"]["warm_cards"]["labmon-pool-alice-reuse"] = {"origin_op_id": "new-test", "session_name": "labmon-pool-alice-reuse", "endpoint": "e1", "accel": "A100", "high_mem": True, "state": "warm_idle", "idle_since": T0 + 9.5}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps_r), pid))
        CLP.queue_retry(alice, "proj-a", pid, "jobs.txt", job_names=["j1"], t=T0 + 10)
        CLP.colab_grab_tick(pid, t=T0 + 11)
        p2 = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 12)["commands"] if c["op"] == "launch_worker"][0]
        iid2 = p2["payload"]["instance_id"]
        self.assertNotEqual(iid2, iid1)
        self.assertEqual(p2["payload"]["data_root"], f"/tmp/labmon/{hid}/{iid2}")
        self.assertNotEqual(p2["payload"]["worker_home"], p1["payload"]["worker_home"])
        self.assertNotEqual(p2["payload"]["jobs_file"], p1["payload"]["jobs_file"])
        self.assertEqual(json.loads(EP._file(hid).read_text(encoding="utf-8")).get("data_root"), f"/tmp/labmon/{hid}/{iid2}")
        # 校验供给侧启动封装的 log 路径同样按 instance_id 隔离
        captured_logs: list[str] = []
        d = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "p1_1.json", runner=lambda a, to, si: (0, "[labmon-pool-alice-reuse] e1 | Hardware: A100 | Shape: STANDARD | Variant: GPU", ""), requester=lambda b, m, p, bd, to: (200, {"ok": True}), clock=lambda: T0 + 13, sleep=lambda _: None)
        with mock.patch.object(CH.CR, "exec_remote", side_effect=lambda *a, **kw: (captured_logs.append(a[3]["log"]), {"ok": True, "pid": 42, "online": True, "guard_version": 1, "guard_pid": 41})[1]):
            for command in (p1, p2):
                payload = command["payload"]
                d.state.drop_managed_session(payload["session_name"])
                d.state.note_managed_session(payload["session_name"], {"origin_op_id": payload["origin_op_id"]})
                d._exec_launch_worker(command["op_id"], payload)
        self.assertEqual(len(set(captured_logs)), 2)
        self.assertIn(iid2, captured_logs[1])

    def test_codex_p1_2_clock_skew_plus_minus_120s_reconcile_and_releasing(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python a.py", alice, t=T0)
        # 场景 A：供给侧时钟比看板快 +120s（T_prov = T_board + 120）
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b-fast", "sample_id": "s-f1", "sample_seq": 1, "observed_at": T0 + 120.0, "sessions": []}, provider_id="p1", t=T0 + 1.0, rng=random.Random(71))
        d1 = CLP.colab_grab_tick(pid, t=T0 + 1, rng=random.Random(71))["pools"][pid]["dispatched"][0]
        AG.provider_poll(pid, timeout=0.0, t=T0 + 2.5, provider_boot_id="b-fast", provider_sample_seq=2, provider_observed_at=T0 + 122.5)
        rec = CLP.control_colab_grab_task(pid, "reconcile", d1["task_id"], who=alice, t=T0 + 3.0)
        # 投递前采样 (seq=2, obs=T0+122.0) 虽 obs 远大于看板 submit_at/delivered_at，仍因 seq<=2 被拦绝不误解冻
        r_late = CLP.handle_provider_ack(pid, {"op_id": rec["task"]["reconcile_op_id"], "op": "sessions", "ok": True, "boot_id": "b-fast", "sample_id": "s-f2-pre", "sample_seq": 2, "observed_at": T0 + 122.0, "sessions": [], "attempt_op_id": d1["op_id"]}, provider_id="p1", t=T0 + 3.5)
        self.assertEqual(r_late["detail"]["reconciled"][0]["reason"], "stale_snapshot_before_submit_or_delivery")
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 3.5)["grab"]["tasks"][0]["status"], "needs_reconcile")
        # 场景 B：供给侧重启换慢时钟（-120s，boot_id=b-slow, seq=1, obs=T0-110 < submit_at），仍凭同源重启对账顺利解冻不死锁
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b-slow", "sample_id": "s-s1", "sample_seq": 1, "observed_at": T0 - 110.0, "sessions": []}, provider_id="p1", t=T0 + 4.0)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 4.0)["grab"]["tasks"][0]["status"], "waiting")
        # 场景 C：releasing 热卡在供给侧快 +120s 下，停卡前快照 (seq=3, obs=T0+130) 绝不误删；停卡后 (seq=4, obs=T0+131) 才确认消失
        s_rel = [{"name": "labmon-pool-alice-skew", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-skew")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b-fast2", "sample_id": "s-rel1", "sample_seq": 2, "observed_at": T0 + 125.0, "sessions": s_rel}, provider_id="p1", t=T0 + 5.0)
        lw = [c for c in AG.provider_poll(pid, timeout=0.0, t=T0 + 5.5)["commands"] if c["op"] == "launch_worker"][0]
        CLP.handle_provider_ack(pid, {"op_id": lw["op_id"], "op": "launch_worker", "ok": False, "session_name": "labmon-pool-alice-skew", "instance_id": lw["payload"]["instance_id"], "provider_boot_id": "b-fast2", "provider_sample_seq": 3, "provider_observed_at": T0 + 130.0}, provider_id="p1", t=T0 + 6.0)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b-fast2", "sample_id": "s-rel-pre", "sample_seq": 3, "observed_at": T0 + 130.0, "sessions": []}, provider_id="p1", t=T0 + 7.0)
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7.0)["warm_cards"]), 1)
        CLP.handle_provider_heartbeat(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b-fast2", "sample_id": "s-rel-post", "sample_seq": 4, "observed_at": T0 + 131.0, "sessions": []}, provider_id="p1", t=T0 + 8.0)
        self.assertEqual(len(CLP.get_pool_host_view(pid, who=alice, t=T0 + 8.0)["warm_cards"]), 0)

    def test_codex_p2_1_duplicate_sample_none_preserves_pending_usage_and_drive(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        resps = [
            (200, {"ok": True, "duplicate_sample": True, "usage_saved": None, "drive_saved": None}),
            (200, {"ok": True, "usage_saved": True, "drive_saved": True}),
        ]
        sent_bodies: list[dict[str, Any]] = []
        def fake_req(_b: str, _m: str, _p: str, bd: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
            sent_bodies.append(dict(bd or {}))
            return resps.pop(0)
        d = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "p2_1.json", runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""), requester=fake_req, clock=lambda: T0 + 10, sleep=lambda _: None)
        d._pending_usage = {"cu_balance": 88.5}
        d._pending_drive_summary = {"shared": 1024, "by_user": {}, "trash": 0}
        # 首轮服务端返回 duplicate_sample + usage_saved=None/drive_saved=None：绝不清空本地缓存
        self.assertEqual(d.send_heartbeat(include_usage=False)[0], 200)
        self.assertIsNotNone(d._pending_usage)
        self.assertIsNotNone(d._pending_drive_summary)
        self.assertEqual(d._last_usage_sync, 0.0)
        # 次轮明确返回 usage_saved=True/drive_saved=True 后才清空缓存并推进 _last_usage_sync
        self.assertEqual(d.send_heartbeat(include_usage=False)[0], 200)
        self.assertIsNone(d._pending_usage)
        self.assertIsNone(d._pending_drive_summary)
        self.assertEqual(d._last_usage_sync, T0 + 10)
        self.assertIn("usage", sent_bodies[1])
        self.assertIn("drive_summary", sent_bodies[1])

    def test_codex_p2_2_ephemeral_logs_synced_running_and_terminal_for_queue_log(self) -> None:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python train.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-log1", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-log1")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-l1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        p1 = _poll_and_sync_online(pid, T0 + 6)[0]
        hid, iid, aid_l = p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]
        # 运行中同步 tail：queue_log 立即可查到完整日志行
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid_l, "project": "proj-a", "t0": T0 + 6, "tail": ["epoch 1: loss=0.50", "epoch 2: loss=0.25"]}]}, instance_id=iid, t=T0 + 8)
        log_run = CLP.queue_log(alice, "proj-a", pid, "jobs.txt", "j1")
        self.assertIn("epoch 1: loss=0.50", log_run["text"])
        self.assertIn("epoch 2: loss=0.25", log_run["text"])
        with DB.colab_read_conn() as conn:
            row_att = conn.execute("SELECT last_line FROM colab_attempts WHERE pool_id = ? ORDER BY start_ts DESC LIMIT 1", (pid,)).fetchone() if conn else None
        self.assertEqual(row_att[0] if row_att else None, "epoch 2: loss=0.25")
        # 相同日志再次同步零多余 SQLite 写盘（colab_sig 不变化）
        sig_before = DB.colab_sig()
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid_l, "project": "proj-a", "t0": T0 + 6, "tail": ["epoch 1: loss=0.50", "epoch 2: loss=0.25"]}]}, instance_id=iid, t=T0 + 9)
        self.assertEqual(DB.colab_sig(), sig_before)
        # 终态完成并确认停卡释放后，queue_log 仍保留完整终态日志
        EP.sync_agent_state(hid, status={"running": []}, usage=[{"name": "j1", "attempt_id": aid_l, "project": "proj-a", "rc": 0, "t0": T0 + 6, "t1": T0 + 12}], instance_id=iid, t=T0 + 12)
        CLP.confirm_instance_stopped(hid, iid, t=T0 + 13)
        log_done = CLP.queue_log(alice, "proj-a", pid, "jobs.txt", "j1")
        self.assertIn("epoch 2: loss=0.25", log_done["text"])
        self.assertEqual(log_done["status"], "done")

    def test_codex_r2_p2_missing_remote_pid_never_probes_pid_1(self) -> None:
        pid, alice, prov_tok = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python train.py", alice, t=T0)
        s1 = [{"name": "labmon-pool-alice-nopid", "endpoint": "e1", "accel": "A100", "high_mem": True}]
        _seed_created_card(pid, "labmon-pool-alice-nopid")
        _heartbeat_and_tick(pid, {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-np1", "sample_seq": 1, "observed_at": T0 + 5, "sessions": s1}, provider_id="p1", t=T0 + 5)
        card = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["warm_cards"][0]
        # 模拟在持久化 inflight_ops 后、保存新 remote_pid 前崩溃（且 managed_sessions 残留旧 instance_id 的旧 PID 4321）
        st_p = self.tmp / "nopid.json"
        lstate = CH.ProviderLocalState(st_p, pid)
        lstate.note_managed_session("labmon-pool-alice-nopid", {"managed": True, "instance_id": "inst-old-999", "remote_pid": 4321})
        lstate.mark_inflight(card["launch_op_id"], {"op": "launch_worker", "session_name": "labmon-pool-alice-nopid", "host_id": card["host_id"], "instance_id": card["instance_id"]})
        acked: list[dict] = []
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_p,
            runner=lambda a, to, si: (0, "[labmon-pool-alice-nopid] e1 | Hardware: A100 | Shape: HIGH_RAM | Variant: GPU\n", "") if a[1] == "sessions" else (0, "Current balance: 50 CU\n", ""),
            requester=lambda b, m, p, bd, to: (acked.append(dict(bd or {})) if "ack" in p else None, (200, {"ok": True}))[1],
            clock=lambda: T0 + 6, sleep=lambda _: None,
        )
        # 真实 launch_check 语义：若调用方误传 pid=1 会返回 alive=True；修复后绝不可调用 exec_remote("launch_check")
        def strict_exec(_r, _b, op, args, **_kw):
            if op == "launch_check" and int(args.get("pid") or 0) <= 1:
                return {"alive": True, "online": False}
            raise AssertionError(f"unexpected exec_remote({op}, pid={args.get('pid')})")
        with mock.patch.object(CR, "exec_remote", side_effect=strict_exec) as ex_m:
            rec = d.reconcile_on_startup()
            self.assertTrue(rec["ok"])
            lw_ack = next(a for a in acked if a.get("op_id") == card["launch_op_id"])
            self.assertFalse(lw_ack["ok"])
            self.assertEqual(lw_ack["error_kind"], "probe_error")
            self.assertIsNotNone(d.state.get_inflight(card["launch_op_id"]))
            # 重投同 op_id 同样走不确定态 probe_error、不查 PID 1、不清 inflight_ops
            res_re = d.handle_command({"op_id": card["launch_op_id"], "op": "launch_worker", "payload": {"session_name": "labmon-pool-alice-nopid"}})
            self.assertFalse(res_re["ok"])
            self.assertEqual(res_re["error_kind"], "probe_error")
            self.assertIsNotNone(d.state.get_inflight(card["launch_op_id"]))
            # 保活缺失有效 remote_pid 或传 pid=1 同样绝不查 PID 1 伪报 alive=True
            d.state.note_managed_session("labmon-pool-alice-nopid", {"origin_op_id": "new-nopid"})
            ka_none = d._keepalive_one("ka-np-0", {"session_name": "labmon-pool-alice-nopid", "remote_pid": None})
            ka_one = d._keepalive_one("ka-np-1", {"session_name": "labmon-pool-alice-nopid", "remote_pid": 1})
            self.assertEqual((ka_none["status"], ka_none["alive"], ka_none["error_kind"]), ("probe_error", None, "missing_remote_pid"))
            self.assertEqual((ka_one["status"], ka_one["alive"], ka_one["error_kind"]), ("probe_error", None, "missing_remote_pid"))
            ex_m.assert_not_called()
        # 服务端收到 probe_error 保持 launching（等待真实上线或超时止损）
        CLP.handle_provider_ack(pid, lw_ack, provider_id="p1", t=T0 + 7)
        self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=T0 + 7)["warm_cards"][0]["state"], "launching")

    def test_codex_r3_p2_stats_cache_gen_cas_keeps_concurrent_newer_sample(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        sent_bodies: list[dict[str, Any]] = []
        usage_vals = [{"cu_balance": 50.0}, {"cu_balance": 42.0}]
        drive_vals = [{"total_gb": 30, "scan": {"pool_summary": {"shared": 100, "by_user": {}, "trash": 0}}}, {"scan": {"pool_summary": {"shared": 200, "by_user": {}, "trash": 0}}}]
        d: CH.ColabHostDaemon
        def fake_req(_b: str, _m: str, _p: str, bd: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
            sent_bodies.append(dict(bd or {}))
            if len(sent_bodies) == 1:
                # 模拟心跳 HTTP 在途期间 _stats_loop 刷出 v2 新统计
                d._refresh_usage_and_drive_cache(force=True)
            return 200, {"ok": True, "usage_saved": True, "drive_saved": True}
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, pool_root="labmon-pool",
            drive_auth=CD.DriveAuthProvider(credential_source=lambda: {"access_token": "ya29.fake", "expires_at": T0 + 3000, "scope": "https://www.googleapis.com/auth/drive"}, clock=lambda: T0),
            state_path=self.tmp / "r3_cas.json",
            runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""),
            requester=fake_req, clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        with mock.patch.object(CH, "read_colab_usage", side_effect=lambda *a, **kw: (usage_vals.pop(0), None, "ok")), \
             mock.patch.object(EP, "read_drive_quota", side_effect=lambda *a, **kw: drive_vals.pop(0)):
            d._refresh_usage_and_drive_cache(force=True)
            self.assertEqual(d.send_heartbeat(include_usage=False)[0], 200)
            # v1 确认后绝不误删在途刷出的 v2 新采样
            self.assertEqual(d._pending_usage, {"cu_balance": 42.0})
            self.assertEqual(d._pending_drive_summary, {"shared": 200, "by_user": {}, "trash": 0})
            # 下一轮心跳送出 v2 并收到 True 后版本匹配才清空
            self.assertEqual(d.send_heartbeat(include_usage=False)[0], 200)
            self.assertIsNone(d._pending_usage)
            self.assertIsNone(d._pending_drive_summary)
            self.assertEqual(sent_bodies[1]["usage"], {"cu_balance": 42.0})
            self.assertEqual(sent_bodies[0]["drive"]["total_gb"], 30)
            self.assertNotIn("pool_summary", sent_bodies[0]["drive"].get("scan", {}))
            self.assertEqual(sent_bodies[1]["drive_summary"]["shared"], 200)

    def test_drive_pending_cleared_on_identity_failure(self):
        pid, _, token = _seed_pool_env(self)
        d = CH.ColabHostDaemon(pool_id=pid, urls=["https://p.local"], token=token, pool_root="labmon_pool",
                               state_path=self.tmp / "drive.json", drive_auth=mock.Mock(),
                               runner=lambda *a: (0, "", ""), clock=lambda: T0, sleep=lambda _: None,
                               requester=lambda *a: (200, {"ok": True, "drive_targets": {"home": ["alt"]}}))
        d._pending_drive_summary = {"by_user": {"bob": {"bytes": 12}}}
        d.sharing.runtime = (d.drive_auth, {"owner_id": "owner", "identity": "identity", "root_folder_id": "root"})
        d.send_heartbeat(sessions=[], include_usage=False)
        with mock.patch.object(CH, "read_colab_usage", return_value=(None, None, "ok")), \
             mock.patch.object(EP, "read_drive_quota", return_value=None) as quota:
            d._refresh_usage_and_drive_cache(force=True)
        self.assertEqual(quota.call_args.kwargs["drive_targets"], {"home": ["alt"]})
        self.assertEqual(quota.call_args.kwargs["binding"], d.sharing.runtime[1])
        self.assertIsNone(d._pending_drive_summary)

    def test_codex_r3_p2_slow_include_usage_never_blocks_hb_lock(self) -> None:
        import threading
        pid, _alice, prov_tok = _seed_pool_env(self)
        in_slow = threading.Event()
        release_slow = threading.Event()
        hb_order: list[bool] = []
        def fake_req(_b: str, _m: str, _p: str, bd: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
            hb_order.append(bool((bd or {}).get("usage")))
            return 200, {"ok": True, "usage_saved": True, "drive_saved": True}
        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, pool_root="labmon-pool",
            drive_auth=CD.DriveAuthProvider(credential_source=lambda: {"access_token": "ya29.fake", "expires_at": T0 + 3000, "scope": "https://www.googleapis.com/auth/drive"}, clock=lambda: T0),
            state_path=self.tmp / "r3_lock.json",
            runner=lambda a, to, si: (0, "[colab] No active sessions found on server.\n", ""),
            requester=fake_req, clock=lambda: T0 + 20, sleep=lambda _: None,
        )
        def slow_drive(*_a: Any, **_kw: Any) -> dict[str, Any]:
            in_slow.set()
            self.assertTrue(release_slow.wait(timeout=3.0))
            return {"scan": {"pool_summary": {"shared": 512, "by_user": {}, "trash": 0}}}
        res_t1: list[int] = []
        with mock.patch.object(CH, "read_colab_usage", return_value=({"cu_balance": 77.0}, None, "ok")), \
             mock.patch.object(EP, "read_drive_quota", side_effect=slow_drive):
            t1 = threading.Thread(target=lambda: res_t1.append(d.send_heartbeat(include_usage=True)[0]))
            t1.start()
            self.assertTrue(in_slow.wait(timeout=2.0))
            # 慢 Drive 统计期间不持 _hb_lock，普通周期心跳立刻发送成功
            code_fast, _ = d.send_heartbeat(include_usage=False)
            self.assertEqual(code_fast, 200)
            self.assertEqual(hb_order, [False])
            release_slow.set()
            t1.join(timeout=3.0)
        self.assertEqual(res_t1, [200])
        self.assertEqual(hb_order, [False, True])

    def test_1190_r1_usage_ack_preserves_sampled_at_across_pending_retry(self) -> None:
        """#1190 R1 P1：供给端执行 usage 回执记录不可变 sampled_at，断网落盘重启后 _flush_pending_acks 重发原样携带不改写时间戳。"""
        pid, _alice, prov_tok = _seed_pool_env(self)
        st_path = self.tmp / "usage_retry.json"
        clk = [T0 + 10.0]
        sent_acks: list[dict[str, Any]] = []
        fail_first = {"drop": True}

        def fake_runner(argv: list[str], _to: float, _si: str | None) -> tuple[int, str, str]:
            if argv[1] == "usage":
                return 0, "Current balance: 100.00 CU\nUsage rate: 2.00 CU/hr\nActive assignments: 1\n", ""
            return 0, "", ""

        def fake_req(_b: str, _m: str, path: str, bd: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
            if path == "/api/colab/provider/ack" and isinstance(bd, dict):
                sent_acks.append(dict(bd))
                if fail_first["drop"]:
                    fail_first["drop"] = False
                    return 503, {"error": "response lost"}
            return 200, {"ok": True}

        d1 = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_path,
            runner=fake_runner, requester=fake_req, clock=lambda: clk[0], sleep=lambda _: None,
        )
        ack = d1.handle_command({"op_id": "sync-u-r1", "op": "usage", "payload": {}})
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["sampled_at"], round(T0 + 10.0, 3))
        self.assertEqual(len(d1.state.pending_ack_items()), 1)

        # 时钟前进 170s 且模拟供给端重启后重发 pending_acks：必须原样保留原始 sampled_at
        clk[0] = T0 + 180.0
        d2 = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_path,
            runner=fake_runner, requester=fake_req, clock=lambda: clk[0], sleep=lambda _: None,
        )
        flushed = d2._flush_pending_acks()
        self.assertEqual(flushed, 1)
        self.assertEqual(len(d2.state.pending_ack_items()), 0)
        self.assertEqual(len(sent_acks), 2)
        self.assertEqual(sent_acks[0]["sampled_at"], round(T0 + 10.0, 3))
        self.assertEqual(sent_acks[1]["sampled_at"], round(T0 + 10.0, 3))
        self.assertEqual(sent_acks[1]["op_id"], "sync-u-r1")

    def test_1193_cli_version_heartbeat_capture_and_owner_only_projection(self) -> None:
        """#1193：供给端检测旧版/捕获新版横幅落盘并随心跳上报，后端投影严格仅池主可见、非池主共享成员完全不可见。"""
        pid, alice, prov_tok = _seed_pool_env(self)
        bob = _ident("bob")
        join_colab_pool(pid, "bob", who=alice, t=T0)
        st_path = self.tmp / "cli_ver.json"
        mode = {"step": "old"}

        def fake_runner(argv: list[str], _to: float, _si: str | None) -> tuple[int, str, str]:
            sub = argv[1]
            if sub == "version":
                return (0, "colab 0.7.5\n", "") if mode["step"] == "old" else (0, "colab 0.8.1\n", "")
            if sub == "sessions":
                banner = "A new version of Colab CLI is available: 0.8.1 -> 0.8.2\n" if mode["step"] == "banner" else ""
                return 0, banner + EMPTY + "\n", ""
            if sub == "usage":
                return 0, "Current balance: 90.00 CU\nUsage rate: 0.00 CU/hr\nActive assignments: 0\n", ""
            return 0, "", ""

        def fake_req(_b: str, _m: str, path: str, bd: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
            if path == "/api/colab/provider/heartbeat" and isinstance(bd, dict):
                return 200, CLP.handle_provider_heartbeat(pid, bd, provider_id="p1", t=clk[0])
            return 200, {"ok": True}

        clk = [T0 + 10.0]
        daemon = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=st_path,
            runner=fake_runner, requester=fake_req, clock=lambda: clk[0], sleep=lambda _: None,
        )
        self.assertTrue(daemon.reconcile_on_startup()["ok"])
        self.assertEqual(daemon.send_heartbeat(include_usage=True)[0], 200)
        self.assertEqual(daemon.state.colab_cli()["version"], "0.7.5")
        self.assertTrue(daemon.state.colab_cli()["outdated"])
        self.assertEqual(CLP.colab_provider_health_tick(t=clk[0])["notices"], 0)

        owner_pool = CLP.get_pool(pid, for_viewer=alice)
        member_pool = CLP.get_pool(pid, for_viewer=bob)
        self.assertEqual(owner_pool["host_summary"]["provider_info"]["colab_cli"]["version"], "0.7.5")
        self.assertTrue(owner_pool["host_summary"]["provider_info"]["colab_cli"]["outdated"])
        self.assertNotIn("colab_cli", member_pool["host_summary"]["provider_info"])

        owner_ov = next(x for x in CLP.overview_pools_for_user(alice) if x["pool_id"] == pid)
        member_ov = next(x for x in CLP.overview_pools_for_user(bob) if x["pool_id"] == pid)
        self.assertTrue(owner_ov["provider_info"]["colab_cli"]["outdated"])
        self.assertNotIn("colab_cli", member_ov["provider_info"])
        self.assertTrue(CLP.get_pool_host_view(pid, who=alice, t=clk[0])["provider"]["colab_cli"]["outdated"])
        self.assertNotIn("colab_cli", CLP.get_pool_host_view(pid, who=bob, t=clk[0])["provider"])

        # 升级后日常 sessions 输出捕获官方新版横幅 0.8.1 -> 0.8.2：仍仅池主可见
        mode["step"] = "banner"
        clk[0] = T0 + 25000.0
        self.assertEqual(daemon.send_heartbeat(include_usage=True)[0], 200)
        cli_owner = CLP.get_pool_host_view(pid, who=alice, t=clk[0])["provider"]["colab_cli"]
        self.assertEqual((cli_owner["version"], cli_owner["latest"], cli_owner["outdated"], cli_owner["update_available"]), ("0.8.1", "0.8.2", False, True))
        self.assertNotIn("colab_cli", CLP.get_pool_host_view(pid, who=bob, t=clk[0])["provider"])

    def test_1193_host_status_cli_version_hint_and_upgrade_clear(self) -> None:
        """#1193：labmon colab host status 对旧版与新版横幅输出温和提示，升级到最新后自动清除。"""
        import contextlib
        import io
        pid, _alice, _tok = _seed_pool_env(self)
        st_path = CH.default_host_state_path(pid)
        lstate = CH.ProviderLocalState(st_path, pid)
        lstate.drive_probe({"drive_share_protocol": 1, "drive_scope_level": "app_only", "drive_share_ready": True, "drive_setup_code": "ready", "drive_checked_at": T0})
        lstate.colab_cli(CC.colab_cli_status("0.8.1", latest="0.8.2", checked_at=T0))

        with mock.patch.object(CH.util, "now", return_value=T0 + 60):
            st_old = CH.service_status(pid, cli_probe=lambda: ("0.7.9", None))
            self.assertTrue(st_old["colab_cli"]["outdated"])
            self.assertIn("0.7.9", st_old["colab_cli_hint"])
            self.assertIn(CC.COLAB_CLI_UPGRADE_CMD, st_old["colab_cli_hint"])

            buf = io.StringIO()
            with mock.patch.object(CC, "probe_colab_cli_version", return_value=("0.8.1", None)), contextlib.redirect_stdout(buf):
                CH.host_cli(["status", "--pool", pid])
            self.assertIn("0.8.1 -> 0.8.2", buf.getvalue())
            self.assertIn(CC.COLAB_CLI_UPGRADE_CMD, buf.getvalue())

            st_up = CH.service_status(pid, cli_probe=lambda: ("0.8.2", None))
            self.assertFalse(st_up["colab_cli"]["outdated"] or st_up["colab_cli"]["update_available"])
            self.assertIsNone(st_up["colab_cli_hint"])

    def test_1193_r3_service_status_probes_daemon_colab_bin_or_keeps_cache(self) -> None:
        """#1193 R3 P2：host status 优先探测已安装服务/守护记录的 colab_bin；入口未知时保留守护缓存绝不用终端 PATH 覆盖。"""
        pid, _alice, _tok = _seed_pool_env(self)
        st_path = CH.default_host_state_path(pid)
        lstate = CH.ProviderLocalState(st_path, pid)
        lstate.drive_probe({"drive_share_protocol": 1, "drive_scope_level": "full", "drive_share_ready": True, "drive_setup_code": "ready", "drive_checked_at": T0})
        lstate.colab_cli(CC.colab_cli_status("0.7.9", checked_at=T0))
        daemon_bin = str(self.tmp / "venv_daemon" / "bin" / "colab")
        fake_ok = mock.Mock(returncode=0, stdout="state = running\nactive\n", stderr="")

        def fake_probe(colab_bin: str | None = None, **_kw: Any) -> tuple[str | None, str | None]:
            return ("0.7.9", None) if colab_bin == daemon_bin else ("0.8.2", None)

        for mgr in ("launchd", "systemd"):
            cfg_p = self.tmp / f"svc-{mgr}.cfg"
            args = CH.build_host_run_args(pool_id=pid, urls=["https://b.local"], token_file=self.tmp / "tok", colab_bin=daemon_bin)
            if mgr == "launchd":
                cfg_p.write_bytes(CH.build_launchd_plist(pid, args, self.tmp / "h.log"))
            else:
                cfg_p.write_text(CH.build_systemd_unit(pid, args, self.tmp / "h.log"), encoding="utf-8")
            svc_info = {"manager": mgr, "label": "lbl", "unit": "u.service", "plist": cfg_p, "unit_file": cfg_p, "log": self.tmp / "h.log"}
            with mock.patch.object(CH, "host_service_paths", return_value=svc_info), \
                 mock.patch.object(CH.util, "now", return_value=T0 + 60), \
                 mock.patch.object(CC, "probe_colab_cli_version", side_effect=fake_probe) as pr:
                st = CH.service_status(pid, manager=mgr, run_cmd=lambda _a: fake_ok)
                self.assertEqual(st["colab_cli"]["version"], "0.7.9")
                self.assertTrue(st["colab_cli"]["outdated"])
                self.assertIn("0.7.9", st["colab_cli_hint"] or "")
                pr.assert_called_once_with(daemon_bin)

        # 已安装服务配置未写 --colab-bin 且本地未记录入口路径时：绝不调终端 PATH 覆盖守护缓存 0.7.9
        cfg_plain = self.tmp / "svc-plain.plist"
        args_plain = CH.build_host_run_args(pool_id=pid, urls=["https://b.local"], token_file=self.tmp / "tok")
        cfg_plain.write_bytes(CH.build_launchd_plist(pid, args_plain, self.tmp / "h.log"))
        svc_plain = {"manager": "launchd", "label": "lbl", "unit": "u.service", "plist": cfg_plain, "unit_file": cfg_plain, "log": self.tmp / "h.log"}
        with mock.patch.object(CH, "host_service_paths", return_value=svc_plain), \
             mock.patch.object(CH.util, "now", return_value=T0 + 60), \
             mock.patch.object(CC, "probe_colab_cli_version", side_effect=fake_probe) as pr:
            st_keep = CH.service_status(pid, manager="launchd", run_cmd=lambda _a: fake_ok)
            self.assertEqual(st_keep["colab_cli"]["version"], "0.7.9")
            self.assertTrue(st_keep["colab_cli"]["outdated"])
            pr.assert_not_called()

            # 守护状态文件记录了绝对路径 colab_bin 时，按守护实际入口探测而非终端 PATH
            lstate.colab_cli(CC.colab_cli_status("0.7.9", checked_at=T0), colab_bin=daemon_bin)
            st_meta = CH.service_status(pid, manager="launchd", run_cmd=lambda _a: fake_ok)
            self.assertEqual(st_meta["colab_cli"]["version"], "0.7.9")
            pr.assert_called_once_with(daemon_bin)


class UnnamedSessionsTest(MediumTest):
    name = "labmon-pool-alice-demo"

    def setUp(self):
        self.pid, self.owner, token = _seed_pool_env(self)
        self.live = [("?", "personal-a"), ("?", "personal-b")]
        self.calls = []
        self.beats = []
        self.now = T0 + 10
        self.daemon = CH.ColabHostDaemon(
            pool_id=self.pid, urls=["https://board.invalid"], token=token, state_path=self.tmp / "host.json",
            runner=self.runner, requester=self.request, clock=lambda: self.now, sleep=lambda _: None)

    def runner(self, argv, timeout, stdin):
        if argv[1] == "sessions":
            return 0, "".join(f"[{name}] {ep} | Hardware: T4\n" for name, ep in self.live), ""
        if argv[1] == "usage":
            return 0, "Current balance: 90 CU\n", ""
        if argv[1] == "version":
            return 0, "colab 0.8.1", ""
        self.calls.append(argv)
        self.assertIn(self.name, argv)
        if argv[1] == "new":
            self.live.append((self.name, "managed"))
        elif argv[1] == "stop":
            self.live.remove((self.name, "managed"))
        else:
            self.fail("意外操作")
        return 0, "", ""

    def request(self, base, method, path, body, timeout):
        if path.endswith("/heartbeat"):
            self.now += 1
            reply = CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now)
            self.beats.append((body, reply))
            return 200, reply
        if path.endswith("/ack"):
            return 200, CLP.handle_provider_ack(self.pid, body, provider_id="p1", t=self.now)
        return 200, {"ok": True}

    def web_adopt(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        return CLP.adopt_manual_session(self.pid, endpoint="personal-a", who=self.owner, t=self.now)["card"]

    def web_runner(self, argv, timeout, stdin):
        if "-c" not in argv:
            return self.runner(argv, timeout, stdin)
        req = json.loads(stdin)
        self.assertEqual(req["endpoint"], "personal-a")
        self.web_calls.append(req["action"])
        if req["action"] == "stop":
            self.live.remove(next(x for x in self.live if x[1] == req["endpoint"]))
        if req["action"] == "upload":
            self.assertTrue(Path(req["paths"][0]).is_file())
        result = self.replies.pop(0) if req["action"] == "exec" else {}
        return 0, json.dumps(["ok", CR._BEGIN_MARK + json.dumps(result) + CR._END_MARK]), ""

    def setup_web_runner(self, *replies):
        self.enterContext(mock.patch.object(CC, "assignment_python", return_value=Path("fake-python")))
        self.web_calls = []
        self.replies = list(replies)
        self.daemon.runner = self.web_runner

    def _manual_ready(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.setup_web_runner()

    def _manual_stop(self, **kwargs):
        return CLP.stop_manual_session(self.pid, who=self.owner, t=self.now, **kwargs)

    def _manual_view(self):
        return CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["manual_sessions"]

    def test_manual_web_stop_roundtrip(self):
        self._manual_ready()
        card = self._manual_view()[0]
        self.assertTrue(card["stoppable"])
        self.assertFalse(card["stop_pending"])
        self.assertIsNone(card["queue_match"])
        first = self._manual_stop(endpoint=card["endpoint"])
        stop, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual(first["op_id"], stop["op_id"])
        self.assertTrue(self._manual_stop(endpoint=card["endpoint"])["idempotent_replay"])
        self.assertFalse(self._manual_view()[0]["stoppable"])
        self.assertTrue(self._manual_view()[0]["stop_pending"])
        with self.assertRaises(CLP.ColabPoolError) as err:
            CLP.adopt_manual_session(self.pid, who=self.owner, endpoint=card["endpoint"], t=self.now)
        self.assertEqual(err.exception.code, 409)
        self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        self.assertEqual(self.web_calls, ["stop"])
        self.assertEqual([s["endpoint"] for s in self._manual_view()], ["personal-b"])
        grab = CLP.get_pool(self.pid)["provider_state"]["grab"]
        self.assertFalse(grab["manual_stops"] or grab["warm_cards"] or grab["adopted_sessions"])

    def test_manual_cli_stop_and_endpoint_guard(self):
        self.live[0] = ("demo-cli", "personal-a")
        self._manual_ready()
        with self.assertRaises(CLP.ColabPoolError) as err:
            self._manual_stop(session_name="demo-cli", endpoint="personal-b")
        self.assertEqual(err.exception.code, 409)
        self._manual_stop(session_name="demo-cli")
        cmd, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        pl = cmd["payload"]
        for bad in (dict(pl, manual_stop=False), dict(pl, endpoint=""), dict(pl, endpoint="personal-b")):
            self.assertFalse(self.daemon._exec_stop("fake", bad, None)["ok"])
        self.assertFalse(self.web_calls)
        self.assertTrue(self.daemon.handle_command(cmd)["confirmed"])
        self.assertEqual(self.web_calls, ["stop"])
        self.assertEqual(self.live, [("?", "personal-b")])

    def test_manual_stop_owner_route(self):
        from labmon import serve
        self._manual_ready()
        path = f"/api/colab/pools/{self.pid}/manual/stop"
        route = serve.route_of("POST", path)
        self.assertEqual(route.own, "colab_pool_owner")
        handler = mock.Mock()
        join_colab_pool(self.pid, "bob", who=self.owner, t=self.now)
        for actor in (_ident("bob"), _ident("boss", "admin")):
            with self.assertRaises(U.Denied) as err:
                serve.Handler._own_colab_pool_owner(handler, route, path, actor)
            self.assertEqual(err.exception.code, 403)
            with self.assertRaises(CLP.ColabPoolError) as refused:
                CLP.stop_manual_session(self.pid, who=actor, endpoint="personal-a", t=self.now)
            self.assertEqual(refused.exception.code, 403)
        detail = CLP.get_pool_host_view(self.pid, who=_ident("bob"), t=self.now)
        self.assertNotIn("web_guide", detail["grab_progress"])
        self.assertNotIn("stoppable", detail["manual_sessions"][0])
        self.assertNotIn("stop_pending", detail["manual_sessions"][0])
        self.assertTrue(serve.Handler._own_colab_pool_owner(handler, route, path, self.owner))
        with mock.patch.object(CLP.util, "now", return_value=self.now):
            getattr(serve.Handler, route.handler)(handler, path[5:], {"endpoint": "personal-a"}, self.owner)
        self.assertEqual(handler._json.call_args.args[0], 200)

    def test_manual_stop_local_ownership_changed(self):
        self._manual_ready()
        self._manual_stop(endpoint="personal-a")
        cmd, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.daemon.state.note_managed_session("different", dict(endpoint="personal-a", adopted=True))
        self.assertFalse(self.daemon.handle_command(cmd)["confirmed"])
        self.assertFalse(self.web_calls)
        self.assertIn("different", self.daemon.state.managed_sessions())
        grab = CLP.get_pool(self.pid)["provider_state"]["grab"]
        self.assertFalse(grab["manual_stops"] or grab["warm_cards"])

    def test_manual_stop_inflight_and_frozen(self):
        self.live[0] = ("demo-cli", "personal-a")
        self._manual_ready()
        with DB.colab_write_tx("模拟在途申请") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0])
            ps["grab"]["tasks"] = [dict(status="submitting", attempt=dict(session_name="demo-cli"))]
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))
        with self.assertRaises(CLP.ColabPoolError) as err:
            self._manual_stop(session_name="demo-cli")
        self.assertEqual(err.exception.code, 409)
        self.assertFalse(self._manual_view()[0]["stoppable"])
        with mock.patch.object(CLP, "is_pool_dispatch_frozen", return_value=True):
            with self.assertRaises(CLP.ColabPoolError) as blocked:
                self._manual_stop(endpoint="personal-b")
            self.assertEqual(blocked.exception.code, 409)

    def test_manual_protection(self):
        card = self.web_adopt()
        with self.assertRaises(CLP.ColabPoolError) as err:
            self._manual_stop(endpoint=card["endpoint"])
        self.assertEqual(err.exception.code, 409)
        with self.assertRaises(CLP.ColabPoolError) as err:
            self._manual_stop(endpoint="missing")
        self.assertEqual(err.exception.code, 404)

    def test_manual_queue_hardware(self):
        self._manual_ready()
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "test | echo ok # gpu=A100,L4", self.owner, self.now)
        card = self._manual_view()[0]
        self.assertFalse(card["queue_match"])
        self.assertEqual(card["queue_targets_text"], "A100 / L4")
        CLP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["next | echo ok # gpu=T4"], t=self.now)
        card = self._manual_view()[0]
        self.assertTrue(card["queue_match"])
        self.assertEqual(card["queue_targets_text"], "")

    def test_restart_with_expired_managed_sessions_allows_web_adoption(self):
        self.daemon.state.note_managed_session("expired", dict(endpoint="gone"))
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.assertTrue(self.web_adopt()["adopted"])
        self.assertIn("expired", self.daemon.state.managed_sessions())
        self.daemon.send_heartbeat()
        self.assertFalse(self.beats[-1][0]["sessions_ambiguous"])
        self.assertFalse(CH.ProviderLocalState(self.tmp / "host.json", self.pid).managed_sessions())

    def test_cancel_hold_survives_provider_restart_and_blocks_offline_stop(self):
        self.daemon.state.note_managed_session(self.name, dict(cancel_hold="target", guard_version=1))
        state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        local = state.managed_sessions()[self.name]
        with mock.patch.object(self.daemon, "_vm_status") as probe:
            self.daemon._offline_session(self.name, local, 1)
            self.assertFalse(self.daemon._verified_stop(self.name, {}, generation=1)["ok"])
            probe.assert_not_called()
        self.daemon.send_heartbeat()
        self.assertEqual(self.beats[-1][0]["prepare_cancel_protocol"], 2)

    def test_vm_status_uses_structured_error_kind(self):
        local = dict(instance_id="vm", launch_op_id="launch")
        with mock.patch.object(CH.CR, "exec_remote", return_value=dict(error="合成", error_kind="stop_changed")):
            with self.assertRaises(CH.CR.ProbeError) as error:
                self.daemon._vm_status(self.name, local)
            self.assertEqual(error.exception.kind, "stop_changed")

    def pending_receipts(self):
        self.daemon.reconciled = True
        base = dict(instance_id="vm", vm_launch_op_id="launch", lease_id="lease", lease_gen=1)
        ready = dict(base, state="ready", attempt_id="a", job_id=1, cwd_rel="src")
        cancelled = dict(base, state="prepare_cancelled", attempt_id="b", job_id=2)
        verified = dict(base, state="verified", attempt_id="c", job_id=3, folder_id="out", generation="g", final_gen="f")
        self.daemon.state.note_managed_session(self.name, dict(endpoint="managed", sync_receipt=verified,
                                               slot_receipts={"a": ready, "b": cancelled}))
        return self.daemon.state.managed_sessions()

    def test_session_failure_preserves_receipts_until_confirmed_empty_plan(self):
        before = self.pending_receipts()
        def unavailable(argv, timeout, stdin):
            self.assertEqual(argv[1], "sessions")
            return 1, "", "HTTP 503"
        with mock.patch.object(self.daemon, "runner", unavailable):
            code, reply = self.daemon.send_heartbeat()
        body, _ = self.beats[-1]
        self.assertEqual(code, 200)
        self.assertFalse(body["sessions_complete"])
        self.assertFalse(reply.get("sync_exchange_ok"))
        self.assertEqual(len(body["sync_receipts"]), 3)
        self.assertEqual(self.daemon.state.managed_sessions(), before)
        _, reply = self.daemon.send_heartbeat(sessions=[dict(name=self.name, endpoint="managed")])
        self.assertEqual(self.beats[-1][0]["sync_receipts"], body["sync_receipts"])
        self.assertIs(reply["sync_exchange_ok"], True)
        self.assertEqual(reply["sync_assignments"], [])
        self.assertFalse(self.daemon.auto_sync.receipts())

    def test_rotation_confirms_only_sent_versions(self):
        self.pending_receipts()
        d = self.daemon
        engine = d.auto_sync
        base = d.state.managed_sessions()[self.name]["slot_receipts"]["a"]
        slots = {str(i): dict(base, attempt_id=str(i), binding_generation=2, job_id=i+1) for i in range(34)}
        d.state.note_managed_session(self.name, dict(slot_receipts=slots, sync_receipt=slots["0"]))
        first = engine.receipts()
        self.assertEqual([r["attempt_id"] for r in first], list(slots)[:16])
        reply = dict(ok=True, reconcile_accepted=True, sync_exchange_ok=True, sync_assignments=[],
                     sync_deferred=list(slots)[:16], sync_ack_indices=[])
        def respond(batch):
            d._apply_sync_reply(reply, [], batch, complete=True, generation=d.recovery.generation)
        respond(first)
        engine.current[self.name, "33"] = dict(slots["33"], drive_stage="preparing", deadline=0)
        second = engine.receipts()
        self.assertEqual(len(second), 16)
        self.assertEqual([r["attempt_id"] for r in second[:2]], ["33", "16"])
        reply.update(sync_ack_indices=[1, 2], sync_deferred=[])
        slots["17"] = dict(slots["17"], binding_generation=3)
        d.state.note_managed_session(self.name, dict(slot_receipts=slots))
        respond(second)
        pending = d.state.managed_sessions()[self.name]["slot_receipts"]
        self.assertEqual(set(pending), set(slots) - {"16"})
        self.assertEqual(pending["17"]["binding_generation"], 3)
        self.assertIn("32", [r["attempt_id"] for r in engine.receipts()])
        reply.pop("sync_ack_indices")
        respond(first)
        self.assertEqual(d.state.managed_sessions()[self.name]["slot_receipts"], pending)

    def test_partial_exchange_preserves_deferred_and_unsent_receipts(self):
        self.pending_receipts()
        engine = self.daemon.auto_sync
        sent = engine.receipts()
        slots = self.daemon.state.managed_sessions()[self.name]["slot_receipts"]
        late = dict(slots["a"], attempt_id="d", job_id=4)
        self.daemon.state.note_managed_session(self.name, dict(slot_receipts={**slots, "d": late}))
        reply = dict(ok=True, reconcile_accepted=True, sync_exchange_ok=True, sync_assignments=[], sync_deferred=["a"], sync_ack_indices=[0, 2])
        self.daemon._apply_sync_reply(reply, [], sent, complete=True, generation=self.daemon.recovery.generation)
        self.assertEqual(engine.receipts(), [slots["a"], late])
        engine.reconcile([], [], sent=engine.receipts())
        self.assertFalse(engine.receipts())

    def test_unknown_plan_cannot_prune_receipts_even_on_startup(self):
        before = self.pending_receipts()
        reply = dict(ok=True, reconcile_accepted=True, sync_assignments=[])
        def respond(base, method, path, body, timeout):
            return 200, reply
        self.live = [("other", "other-ep")]
        with mock.patch.object(self.daemon.transport, "_requester", respond):
            self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
            self.assertEqual(self.daemon.state.managed_sessions(), before)
            for fields in (dict(sync_exchange_ok=False), dict(sync_exchange_ok=True, reconcile_accepted=False),
                           dict(sync_exchange_ok=True, reconcile_accepted=True, sync_assignments=None),
                           dict(sync_assignments=[{}])):
                reply.update(fields)
                self.daemon.send_heartbeat()
                self.assertEqual(self.daemon.state.managed_sessions(), before)

    def test_heartbeat_prunes_only_confirmed_missing_sessions(self):
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        state = self.daemon.state
        self.live = [("online", "present")]
        for name in ("online", "old", "pending", "active"):
            state.note_managed_session(name, dict(endpoint="present" if name == "online" else name))
        state.queue_pending_ack("ack", dict(op="keepalive", session_name="pending"), now=self.now)
        state.mark_inflight("op", dict(op="keepalive", session_name="active"))
        self.daemon.send_heartbeat(sessions=[], sessions_ok=False)
        self.assertEqual(len(state.managed_sessions()), 4)
        self.daemon.send_heartbeat()
        self.assertEqual(len(state.managed_sessions()), 4)
        self.daemon.send_heartbeat()
        self.assertEqual(set(state.managed_sessions()), {"online", "pending", "active"})
        state.clear_pending_ack("ack")
        state.mark_completed("op", {}, now=self.now)
        self.live.append(("?", "other"))
        self.daemon.send_heartbeat()
        self.assertEqual(set(state.managed_sessions()), {"online"})

    def test_missing_named_card_requires_distinct_known_endpoints(self):
        trust = CLP._sessions_snapshot_trustworthy
        grab = {"warm_cards": {"old": {"endpoint": "gone"}}}
        web = [{"name": "?", "endpoint": "new"}]
        self.assertTrue(trust(True, web, grab=grab)[0])
        for endpoint in ("gone", "", "bad/endpoint"):
            self.assertFalse(trust(True, web + [dict(name="?", endpoint=endpoint)], grab=grab)[0])
        self.assertFalse(trust(True, web, grab=grab, inflight=True)[0])
        for status in ("submitting", "needs_reconcile"):
            self.assertFalse(trust(True, web, grab=dict(grab, tasks=[dict(status=status)]))[0])
        grab["warm_cards"]["old"].clear()
        self.assertFalse(trust(True, web, grab=grab)[0])

    def _managed_heartbeat(self):
        card = self._managed_probe()
        _seed_created_card(self.pid, self.name)
        card["origin_op_id"] = "new-" + self.name
        self.daemon.state.note_managed_session(self.name, card)
        self.live = [(self.name, card["endpoint"]), ("outside", "other")]
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        return card

    def test_one_omission_retains_authority(self):
        """语法完整但少报一行，重启后仍可保活、交付和停卡。"""
        card = self._managed_heartbeat()
        host = self.daemon
        row = self.live.pop(0)
        host.send_heartbeat()
        host.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        saved = host.state.managed_sessions()[self.name]
        self.assertEqual({k: saved[k] for k in card}, card)
        self.assertEqual(self._launch_card()["missing_count"], 1)
        stop = dict(session_name=self.name, release_kind="manual", **card)
        self.assertFalse(host._exec_stop("pause", stop, None)["confirmed"])
        self.live.insert(0, row)
        host.send_heartbeat()
        self.assertFalse(self._launch_card().get("missing_count"))
        with mock.patch.object(CR, "exec_remote", return_value=dict(alive=True)):
            self.assertTrue(host.keepalive_due_sessions()[0]["alive"])
        job = dict(stop, mode="auto", drive_stage="running", pool_id=self.pid, vm_launch_op_id=card["launch_op_id"])
        self.assertIn(self.name, host.auto_sync._allowed_jobs([job], [dict(name=row[0], endpoint=row[1])], ()))
        with mock.patch.object(host, "_verified_stop", return_value=dict(confirmed=False)) as verify:
            host._exec_stop("resume", stop, None)
            verify.assert_called_once()

    def test_keepalive_list_omission_is_not_terminal(self):
        card = self._managed_heartbeat()
        self.daemon._remember_endpoint(self.name, card["endpoint"], self.daemon._session_cards())
        self.live.pop(0)
        result, = self.daemon.keepalive_due_sessions()
        self.assertEqual(result["status"], "probe_error")
        self.assertTrue(self.daemon._is_owned_locally(self.name, card))

    def test_stop_precheck_omission_cannot_revoke_credentials(self):
        card = self._managed_heartbeat()
        row = dict(name=self.name, endpoint=card["endpoint"])
        with mock.patch.object(CH, "list_colab_sessions", side_effect=[([], None, ""), ([row], None, "")]):
            ack = self.daemon._exec_stop("review", dict(card, session_name=self.name, release_kind="manual"), None)
        self.assertFalse(ack["confirmed"])
        self.assertTrue(self.daemon._is_owned_locally(self.name, card))

    def test_pending_stop_restart_cannot_prune_on_one_omission(self):
        card = self._managed_heartbeat()
        self.daemon.state.mark_inflight("stop", dict(card, op="stop", session_name=self.name, release_kind="manual"))
        self.live.pop(0)
        result, = self.daemon.reconcile_on_startup()["reconciled_ops"]
        self.assertFalse(result["confirmed"])
        self.assertIn(self.name, self.daemon.state.managed_sessions())

    def test_missing_confirmation_survives_lost_reply(self):
        self._managed_heartbeat()
        self.live.pop(0)
        host = self.daemon
        host.send_heartbeat()
        self.assertIn(self.name, host.state.managed_sessions())
        with mock.patch.object(host.state, "prune_managed_sessions"):
            _, reply = host.send_heartbeat()
        self.assertIn(self.name, reply["confirmed_gone"])
        self.assertFalse(CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"])
        host.send_heartbeat()
        self.assertNotIn(self.name, host.state.managed_sessions())

    def test_replacement_rejects_previous_confirmation(self):
        self._managed_heartbeat()
        self.live.pop(0)
        host = self.daemon
        host.send_heartbeat()
        with mock.patch.object(host.state, "prune_managed_sessions"):
            _, old = host.send_heartbeat()
        for key in ("instance_id", "origin_op_id", "launch_op_id", "endpoint"):
            host.state.note_managed_session(self.name, {key: "next"})
            with mock.patch.object(host.transport, "request", return_value=(200, old)):
                host.send_heartbeat()
            self.assertEqual(host.state.managed_sessions()[self.name][key], "next")
        host.send_heartbeat()
        self.assertIn(self.name, host.state.managed_sessions())
        host.send_heartbeat()
        self.assertNotIn(self.name, host.state.managed_sessions())

    def test_legacy_board_cannot_authorize_prune(self):
        self._managed_heartbeat()
        self.live.pop(0)
        with mock.patch.object(self.daemon.transport, "request", return_value=(200, dict(ok=True, reconcile_accepted=True))):
            for _ in range(3):
                self.daemon.send_heartbeat()
        self.assertIn(self.name, self.daemon.state.managed_sessions())

    def test_legacy_host_skips_first_prune_and_recovers(self):
        self._managed_heartbeat()
        body, reply = self.beats[-1]
        self.assertNotIn("provider_epoch", body)
        self.daemon.send_heartbeat()
        self.assertEqual(self.beats[-1][0]["provider_epoch"], reply["provider_epoch"])
        for seq, sessions in enumerate(([], body["sessions"], [], []), 3):
            legacy = dict(body, sample_seq=seq, sample_id=f"old-{seq}", sessions=sessions, observed_at=self.now+seq)
            legacy.pop("missing_sessions")
            result = CLP.handle_provider_heartbeat(self.pid, legacy, provider_id="p1", t=self.now+seq)
            self.assertEqual(result["reconcile_accepted"], seq in (4, 6))
            self.assertFalse(result["confirmed_gone"])

    def test_control_change_during_confirmation_defers_cleanup(self):
        self._managed_heartbeat()
        self.live.pop(0)
        host = self.daemon
        host.send_heartbeat()
        def switch(*args, **kwargs):
            response = self.request(*args, **kwargs)
            host.state.accept_control_gen(host.state.control_gen() + 1)
            return response
        with mock.patch.object(host.transport, "_requester", switch):
            _, reply = host.send_heartbeat()
            self.assertIn(self.name, reply["confirmed_gone"])
        host.send_heartbeat()
        self.assertIn(self.name, host.state.managed_sessions())
        host.send_heartbeat()
        self.assertNotIn(self.name, host.state.managed_sessions())

    def test_named_card_disappears_beside_unrelated_web_sessions(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        _seed_created_card(self.pid, self.name)
        self.live.append((self.name, "managed"))
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertEqual(self._launch_card()["endpoint"], "managed")
        self.live.pop()
        self.daemon.send_heartbeat()
        self.assertEqual(self._launch_card()["missing_count"], 1)
        self.daemon.send_heartbeat()
        view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertFalse(view["warm_cards"])
        self.assertEqual(view["provider_status"], "online")
        self.assertTrue(view["manual_sessions"][0]["adoptable"])

    def test_cli_releasing_waits_for_unknown_endpoint(self):
        self.live = [("manual", "personal-a")]
        self._manual_ready()
        CLP.adopt_manual_session(self.pid, "manual", who=self.owner, t=self.now)
        self.live = [("?", "personal-a")]
        self.daemon.send_heartbeat()
        CLP.release_warm_card(self.pid, session_name="manual", who=self.owner, t=self.now)
        self.live.append(("?", "external"))
        self.daemon.send_heartbeat()
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        self.assertEqual(self._launch_card()["state"], "releasing")
        self.assertFalse(self.web_calls)
        self.live[1] = ("outside", "external")
        self.daemon.send_heartbeat()
        self.now += 5
        stop, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual(stop["payload"]["session_name"], "manual")
        self.assertEqual(stop["payload"]["release_kind"], "manual")
        self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        self.assertEqual(self.web_calls, ["stop"])
        self.assertEqual(self.live, [("outside", "external")])

    def test_cli_probe_during_unknown_new_on_restart(self):
        self.live = [("manual", "personal-a")]
        self._manual_ready()
        CLP.adopt_manual_session(self.pid, "manual", who=self.owner, t=self.now)
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "demo | echo ok", self.owner, t=self.now)
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        cmd = self._poll_launch()
        op, pl = cmd["op_id"], cmd["payload"]
        rec = {k: pl[k] for k in ("session_name", "endpoint", "pool_id", "instance_id", "host_id",
                                  "adopted", "attach_by", "guard_version", "lease_id", "attempt_id", "lease_gen")}
        self.daemon.state.mark_inflight(op, dict(rec, op="launch_worker"))
        self.daemon.state.mark_inflight("pending", dict(op="new", session_name=self.name))
        self.live = [("?", "personal-a"), ("?", "external")]
        self.replies.extend([dict(rec, vm_launch_op_id=op, agent_pid=42, agent_starttime=7), dict(alive=True)])
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        result = self.daemon.reconcile_on_startup()
        probe, = [r for r in result["reconciled_ops"] if r["op_id"] == op]
        self.assertTrue(probe["ok"])
        self.assertEqual(self.beats[-1][0]["sessions"][0]["instance_id"], rec["instance_id"])
        self.assertEqual(self.beats[-1][0]["unnamed_session_count"], 1)
        self.assertIn("pending", self.daemon.state.pending_creates())
        self.assertEqual(self.web_calls, ["exec", "exec"])
        self.assertFalse(self.calls)

    def test_cli_adopt_restart_and_endpoint_operations(self):
        self.live = [("manual", "personal-a")]
        self._manual_ready()
        card = CLP.adopt_manual_session(self.pid, "manual", who=self.owner, t=self.now)["card"]
        self.daemon.send_heartbeat()
        self.live = [("?", card["endpoint"])]
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertEqual(self.beats[-1][0]["unnamed_session_count"], 0)
        self.assertFalse(self.daemon._is_owned_locally("manual"))
        self.assertFalse(self._manual_view())
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "demo | echo ok", self.owner, t=self.now)
        CLP.colab_grab_tick(self.pid, t=self.now)
        cmd = self._poll_launch()
        pl = cmd["payload"]
        self.assertEqual((pl["session_name"], pl["attach_by"], pl["adopted"]), ("manual", "name", True))
        status = {k: pl[k] for k in ("instance_id", "lease_gen", "lease_id", "attempt_id")}
        status.update(guard_version=1, vm_launch_op_id=cmd["op_id"])
        self.replies.extend([dict(pid=43, guard_version=1, guard_pid=44), dict(alive=True),
                             status, dict(status, release_claimed=True)])
        self.assertTrue(self.daemon.handle_command(cmd)["ok"])
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.daemon._recovered_endpoints.clear()
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertEqual(self.beats[-1][0]["sessions"][0]["instance_id"], pl["instance_id"])
        self.now += self.daemon.keepalive_s + 1
        self.assertTrue(self.daemon.keepalive_due_sessions()[0]["alive"])
        stop = dict(status, release_kind="manual", session_name="manual", adopted=True, endpoint=card["endpoint"], attach_by="name")
        for bad in (dict(stop, endpoint="other"), dict(stop, pool_id="colab:other"), dict(stop, instance_id="old")):
            self.assertFalse(self.daemon._exec_stop("bad", bad, None)["confirmed"])
        self.live.append(("other", "other"))
        self.assertTrue(self.daemon.handle_command(dict(op="stop", op_id="release", payload=stop))["confirmed"])
        self.assertEqual(self.web_calls, ["upload", "exec", "exec", "exec", "exec", "stop"])
        self.assertEqual(self.live, [("other", "other")])

    def _drive_launch_job(self, kind):
        from tests.test_colab_drive import _make_drive_opener
        from tests.test_colab_drive_setup import MemoryDrive
        host = self.daemon
        host.sharing.provider = CD.DriveAuthProvider(clock=lambda: 1, opener=_make_drive_opener(MemoryDrive()),
            credential_source=lambda: dict(access_token="tok-valid-1", expires_at=3200,
                                           granted_scopes=["https://www.googleapis.com/auth/drive"]))
        host.sharing.path = self.tmp / "drive.json"
        self.assertTrue(host.sharing.probe()["drive_sync_ready"])
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.enterContext(mock.patch.object(host.auto_sync.pool, "submit"))
        self.live = [] if kind == "pool" else [("?" if kind == "web" else "manual", "fixture-a")]
        if kind == "pool":
            host.reconciled = True
        else:
            self.assertTrue(host.reconcile_on_startup()["ok"])
        if kind == "web":
            CLP.adopt_manual_session(self.pid, endpoint="fixture-a", who=self.owner, t=self.now)
        elif kind == "named":
            CLP.adopt_manual_session(self.pid, "manual", who=self.owner, t=self.now)
        host.send_heartbeat(sessions=[] if kind == "pool" else None)
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok # gpu=T4 drive=demo", self.owner, t=self.now)
        result = CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]
        if kind == "pool":
            new, = result["dispatched"]
            self.name = new["session_name"]
            self.assertTrue(host.handle_command(dict(op_id=new["op_id"], op="new", payload=new))["ok"])
        host.send_heartbeat()
        job, = host.auto_sync.current.values()
        self.assertEqual(job["drive_stage"], "preparing")
        return job

    def _drive_cold_start(self, kind):
        from labmon import colab_kernel_ledger as ledger
        from tests.test_colab_auto_sync import cold_kernels
        job = self._drive_launch_job(kind)
        host = self.daemon
        with cold_kernels(self, host, job) as events:
            host.auto_sync.step(job)
            receipt, = host.auto_sync.receipts()
            self.assertEqual(receipt["state"], "ready")
            host.send_heartbeat(sessions=[dict(name=self.live[0][0], endpoint=job["endpoint"], accel="T4")])
            cmd = self._poll_launch(0)
            self.assertEqual(cmd["op_id"], job["vm_launch_op_id"])
            self.assertTrue(host.handle_command(cmd)["ok"])
        self.assertEqual(events, ["POST", "drive_sync", "DELETE control-1", "POST", "launch_detached", "DELETE control-2"])
        with ledger.locked(ledger.digest(job["endpoint"])) as book:
            self.assertEqual((book.record.state, book.record.generation), ("empty", 2))
            self.assertEqual(book.create_counts(book.record.updated), dict(create_count_60s=2, create_count_600s=2))
        self.assertTrue(self._launch_card()["process_started"])
        CLP.on_ephemeral_agent_synced(self._late_sync(self._launch_card()), t=self.now+2)
        self.assertEqual(self._launch_card()["state"], "busy")

    def test_web_drive_cold_start(self):
        self._drive_cold_start("web")

    def test_named_drive_cold_start(self):
        self._drive_cold_start("named")

    def test_pool_drive_cold_start(self):
        self._drive_cold_start("pool")

    def test_web_prepare_receipts_before_first_launch(self):
        host = self.daemon
        card = self.web_adopt()
        host.send_heartbeat()
        name = card["session_name"]
        binding = host.state.adoption_bindings()[name]
        live = [dict(name="?", endpoint=card["endpoint"])]
        sync = host.auto_sync
        job = dict(card, mode="auto", drive_stage="preparing", pool_id=self.pid, vm_launch_op_id="launch",
                   attempt_id="attempt", lease_id="lease", lease_gen=1, job_id=1)
        for shared in (False, True):
            with self.subTest(shared=shared):
                job["shared_slot"] = shared
                key = (name, job["attempt_id"]) if shared else name
                sync.active.add(key)
                sync.reconcile([job], live)
                with mock.patch.object(sync, "_transfer", return_value=dict(marker="SYNC_IN_OK", cwd_rel=".")):
                    sync.step(sync.current[key])
                sync.active.remove(key)
                receipt, = sync.receipts()
                self.assertEqual(receipt["state"], "ready")
                self.assertEqual(host._session_cards()[name], binding)
                self.assertFalse(host._local_ambiguous(live))
                self.assertEqual(CH._sessions_snapshot_trustworthy(True, live, grab={"warm_cards": host._session_cards()}),
                                 (True, None))
                self.assertIs(host._enrich_sessions(live)[0]["local_busy"], False)
                self.assertFalse(host._verify_reclaimed_via_sessions(name, card["endpoint"], sessions=live))
                self.assertTrue(host._is_owned_locally(name, job))
                self.assertEqual(host._keepalive_one("check", job)["error_kind"], "forbidden")
                self.assertEqual(host._exec_stop("stop", dict(session_name=name), None)["error_kind"], "forbidden")
                with mock.patch.object(host, "_launch_verified", return_value={"ok": True}) as launch:
                    self.assertTrue(host._exec_launch_worker("launch", job)["ok"])
                    launch.assert_called_once()
                sync.reconcile([], live, sent=[receipt])
                self.assertFalse(sync.receipts())
                self.assertEqual(host._session_cards()[name], binding)
                host.state.drop_managed_session(name)
                self.assertNotIn(name, host._session_cards())
                host.state.adoption_bindings({name: binding})

    def test_web_idle_instance_rollover(self):
        host = self.daemon
        card = self.web_adopt()
        name = card["session_name"]
        local = dict(adopted=True, attach_by="endpoint", endpoint=card["endpoint"],
                     instance_id=card["instance_id"], host_id=card["host_id"])
        host.state.note_managed_session(name, local)
        live = host._enrich_sessions([dict(name="?", endpoint=card["endpoint"])])
        self.assertIs(live[0]["local_busy"], False)
        job = dict(card, pool_id=self.pid, mode="auto", drive_stage="preparing", vm_launch_op_id="new",
                   prev_instance_id=card["instance_id"], instance_id="next", attempt_id="next-job")
        self.assertIn(name, host.auto_sync._allowed_jobs([job], live, ()))
        self.assertFalse(host._is_owned_locally(name, job))
        with mock.patch.object(host, "_launch_verified", return_value={"ok": True}):
            self.assertTrue(host._exec_launch_worker("new", job)["ok"])
        for fields in (dict(instance_id="third"), dict(attempt_id="busy"), dict(last_guard_state="active"),
                       dict(launch_op_id="running"), dict(remote_pid=100)):
            with self.subTest(fields=fields):
                host.state.drop_managed_session(name)
                host.state.note_managed_session(name, dict(local, **fields))
                self.assertFalse(host.auto_sync._allowed_jobs([job], live, ()))
                self.assertEqual(host._exec_launch_worker("new", job)["error_kind"], "forbidden")

    def test_web_receipt_restart_and_identity_conflicts(self):
        host = self.daemon
        card = self.web_adopt()
        name = card["session_name"]
        proof = dict(card, pool_id=self.pid)
        path = self.tmp / "host.json"
        receipt = dict(state="ready", attempt_id="attempt", instance_id=card["instance_id"])
        bindings = host.state.adoption_bindings({name: card})
        path.write_text(json.dumps(dict(pool_id=self.pid, sample_seq=host.state.data["sample_seq"],
                                        managed_sessions={name: dict(sync_receipt=receipt)},
                                        web_bindings=bindings)), encoding="utf-8")
        host.state = CH.ProviderLocalState(path, self.pid)
        self.assertFalse(host._local_ambiguous([dict(name="?", endpoint=card["endpoint"])]))
        self.assertTrue(host._is_owned_locally(name, proof))
        self.assertFalse(host._is_owned_locally(name))
        self.assertEqual(host._exec_stop("stop", dict(session_name=name), None)["error_kind"], "forbidden")
        for change in (dict(pool_id=None), dict(instance_id=None), dict(attach_by=None), dict(adopted=False),
                       dict(endpoint="other"), dict(pool_id="colab:other")):
            self.assertFalse(host._is_owned_locally(name, dict(proof, **change)))
        self.assertTrue(host.reconcile_on_startup()["ok"])
        for fields in (dict(identity_conflict=True), dict(adopted=False), dict(endpoint=card["endpoint"]),
                       dict(origin_op_id="new"), dict(launch_op_id="launch"), dict(guard_version=1),
                       dict(managed=False), dict(instance_id=card["instance_id"]), dict(unknown=None)):
            with self.subTest(fields=fields):
                host.state.drop_managed_session(name)
                host.state.adoption_bindings({name: card})
                local = dict(fields, sync_receipt=receipt)
                host.state.note_managed_session(name, local)
                self.assertEqual(host._session_cards()[name], local)
                self.assertFalse(host._is_owned_locally(name, proof))

    def test_web_receipt_guard_restore_needs_pending_launch(self):
        host = self.daemon
        card = self.web_adopt()
        name = card["session_name"]
        pending = dict(card, op="launch_worker", pool_id=self.pid)
        binding = dict(card, guard_version=1, vm_launch_op_id="launch")
        live = [dict(name="?", endpoint=card["endpoint"])]
        local = dict(sync_receipt=None, slot_receipts={"slot": dict(state="ready")})
        host.state.note_managed_session(name, local)
        host.state.restore_guard(name, local, dict(binding, launch_op_id="launch"), self.now)
        self.assertEqual(host.state.managed_sessions()[name], local)
        host.state.mark_inflight("launch", pending)
        self.assertEqual(host._session_cards()[name], pending)
        host._restore_guard_bindings([binding], live)
        restored = host.state.managed_sessions()[name]
        self.assertEqual(restored["slot_receipts"], local["slot_receipts"])
        self.assertEqual(restored["launch_op_id"], "launch")
        self.assertTrue(host._is_owned_locally(name))
        self.assertIsNone(host.state.get_inflight("launch"))
        host.state.adoption_bindings({name: card})
        self.assertEqual(host._session_cards()[name], restored)
        self.assertFalse(host._is_owned_locally(name, dict(pending, instance_id="other")))
        host.state.note_managed_session(name, dict(identity_conflict=True))
        self.assertFalse(host._is_owned_locally(name, pending))

    def test_web_adopt_launch_keepalive_and_guarded_stop(self):
        card = self.web_adopt()
        name = card["session_name"]
        self.daemon.send_heartbeat()
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "job | echo ok", self.owner, t=self.now)
        CLP.colab_grab_tick(self.pid, t=self.now)
        cmd = self._poll_launch()
        payload = cmd["payload"]
        self.assertEqual((payload["attach_by"], payload["session_name"]), ("endpoint", name))
        status = {k: payload[k] for k in ("instance_id", "lease_gen", "lease_id", "attempt_id")}
        status.update(guard_version=1, vm_launch_op_id=cmd["op_id"])
        self.setup_web_runner(dict(pid=43, guard_version=1, guard_pid=44), dict(alive=True),
                              status, dict(status, release_claimed=True))
        self.assertTrue(self.daemon.handle_command(cmd)["ok"])
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        beat, reply = self.beats[-1]
        self.assertEqual(beat["unnamed_session_count"], 1)
        self.assertTrue(reply["reconcile_accepted"])
        self.assertIn(name, self.daemon._live_names)
        self.assertTrue(self.daemon.handle_command(dict(op="keepalive", op_id="check-web",
                                                       payload=dict(session_name=name, remote_pid=43)))["alive"])
        stop = dict(status, release_kind="manual", session_name=name, adopted=True, endpoint="personal-a", attach_by="endpoint")
        self.assertFalse(self.daemon.handle_command(dict(op="stop", op_id="stop-web", payload=stop))["confirmed"])
        self.assertEqual(self.web_calls, ["upload", "exec", "exec"])
        self.live[1] = ("outside", "personal-b")
        self.assertTrue(self.daemon.handle_command(dict(op="stop", op_id="stop-web", payload=stop))["confirmed"])
        self.assertEqual(self.web_calls, ["upload", "exec", "exec", "exec", "exec", "stop"])
        self.assertEqual(self.live, [("outside", "personal-b")])
        self.assertNotIn(name, self.daemon.state.managed_sessions())

    def test_web_birth_from_complete_samples(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertTrue(all(not item.get("born_at") for item in self.beats[-1][0]["sessions"]))
        self.daemon.send_heartbeat(sessions=[], sessions_ok=False)
        self.live.append(("?", "web-new"))
        self.daemon.send_heartbeat()
        beat = self.beats[-1][0]
        born = beat["observed_at"]
        self.assertEqual([s.get("born_at") for s in beat["sessions"]], [None, None, born])
        self.daemon.send_heartbeat()
        card = CLP.adopt_manual_session(self.pid, endpoint="web-new", who=self.owner, t=self.now)["card"]
        self.assertEqual(card["born_at"], born)
        self.assertEqual(self._launch_card()["card_deadline"], born + 84600)

    def test_web_birth_preserves_source_and_ignores_stale_samples(self):
        send = self.daemon.send_heartbeat
        send(sessions=[])
        web = dict(name="?", endpoint="web-test", accel="T4")
        send(sessions=[web, web])
        self.assertFalse(self.beats[-1][0]["sessions_complete"])
        send(sessions=[web])
        beat = self.beats[-1][0]
        born = beat["observed_at"]
        self.assertEqual(beat["sessions"][0]["born_at"], born)
        send(sessions=[], sample_seq=beat["sample_seq"]-1, sample_id="late", observed_at=born-1)
        send(sessions=[web])
        self.assertEqual(self.beats[-1][0]["sessions"][0]["born_at"], born)
        send(sessions=[dict(web, started_at=born-60)])
        self.assertIsNone(self.beats[-1][0]["sessions"][0].get("born_at"))
        send(sessions=[dict(web, born_at=born-60)])
        self.assertEqual(self.beats[-1][0]["sessions"][0]["born_at"], born-60)
        send(sessions=[])
        self.assertNotIn(web["endpoint"], self.daemon._endpoint_births)
        send(sessions=[web])
        beat = self.beats[-1][0]
        self.assertEqual(beat["sessions"][0]["born_at"], beat["observed_at"])

    def test_adopted_card_returns_to_pool_timeout_after_first_lease(self):
        self.live = self.live[:1]
        web = self.web_adopt()
        self.assertIsNone(web["born_at"])
        CLP.update_pool_config(self.pid, {"idle_release_s": 86400}, who=self.owner, t=self.now)
        self.assertEqual(self._launch_card()["idle_release_s"], 86400)
        CLP.update_pool_config(self.pid, {"idle_release_s": 180}, who=self.owner, t=self.now)
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "job | echo ok # est_min=1", self.owner, t=self.now)
        view, = CLP.overview_pools_for_user(self.owner, snap={"generated": self.now, "hosts": []})
        job, = view["waiting"]
        item, = view["timeline"]["items"]
        self.assertEqual(item["lane_id"], web["host_id"])
        self.assertIsNone(view["timeline"]["lanes"][0]["card_deadline"])
        self.assertEqual(job["est_slot_host_id"], web["host_id"])
        self.assertIsNone(job.get("est_switch_ts"))
        tick = CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]
        self.assertFalse(tick.get("dispatched"))
        cmd, = _poll_and_sync_online(self.pid, self.now + 1)
        self.assertEqual(cmd["payload"]["host_id"], web["host_id"])
        self.assertEqual(cmd["payload"]["attach_by"], "endpoint")
        self.assertEqual(cmd["payload"]["idle_release_s"], 180)
        card = self._launch_card()
        self.assertEqual(card["state"], "busy")
        CLP.record_attempt_finish(card["attempt_id"], status="done", rc=0, t=self.now + 10)
        lease = {k: card[k] for k in ("lease_id", "lease_gen", "attempt_id")}
        CLP.on_ephemeral_agent_synced(dict(
            colab_pool=self.pid, host_id=card["host_id"], instance_id=card["instance_id"],
            pool_lease=dict(lease, warm_state="warm_idle", stage="cleaned"),
        ), t=self.now + 15)
        self.now += 15
        idle = self._launch_card()
        self.assertEqual((idle["state"], idle["idle_release_s"]), ("warm_idle", 180))
        self.assertEqual(CLP.overview_pools_for_user(self.owner)[0]["warm_cards"][0]["idle_release_s"], 180)
        self.now += 179
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertIn("空闲满 180 秒", self._launch_card()["release_reason"])

    def test_idle_web_release_and_cleanup(self):
        card = self.web_adopt()
        self.setup_web_runner()
        CLP.update_pool_config(self.pid, {"idle_release_s": 180}, who=self.owner, t=self.now)
        self.assertEqual(self._launch_card()["idle_release_s"], 900)
        self.assertEqual(CLP.overview_pools_for_user(self.owner)[0]["warm_cards"][0]["idle_release_s"], 900)
        self.now += 898
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self._launch_card()["state"], "warm_idle")
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        self.assertEqual(self._launch_card()["state"], "warm_idle")
        self.live[1] = ("outside", "personal-b")
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        commands = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        stop, = [c for c in commands if c["op"] == "stop"]
        self.assertIn("空闲满 900 秒", self._launch_card()["release_reason"])
        self.assertEqual(stop["payload"]["attach_by"], "endpoint")
        self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        self.assertEqual(self.web_calls, ["stop"])
        self.assertEqual(self.live, [("outside", "personal-b")])
        self.assertTrue(self.beats[-1][1]["reconcile_accepted"])
        grab = CLP.get_pool(self.pid)["provider_state"]["grab"]
        for key in ("adopted_sessions", "warm_cards"):
            self.assertNotIn(card["session_name"], grab[key])

    def test_restart_discards_old_automatic_stop_on_live_session(self):
        card = self.web_adopt()
        self.setup_web_runner()
        self.live[1] = ("outside", "personal-b")
        expired = dict(card, pool_id=self.pid, release_kind="delivery_expired")
        self.assertEqual(self.daemon._exec_stop("expired", expired, 1)["error_kind"], "stop_revalidate")
        for i, kind in enumerate((None, "automatic", "delivery_expired")):
            oid = f"old-{i}"
            rec = dict(card, op="stop", pool_id=self.pid)
            if kind:
                rec["release_kind"] = kind
            self.daemon.state.mark_inflight(oid, rec)
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            ack, = self.daemon.reconcile_on_startup()["reconciled_ops"]
            self.assertFalse(ack["confirmed"])
            self.assertEqual(ack["error_kind"], "stop_revalidate")
            self.assertFalse(self.daemon.state.inflight_items())
            self.assertFalse(self.daemon.reconcile_on_startup()["reconciled_ops"])
            self.assertFalse(self.web_calls)
            self.assertIn(("?", "personal-a"), self.live)

    def test_web_stop_crash_reconcile_and_unowned_refusal(self):
        card = self.web_adopt()
        self.setup_web_runner()
        bad = dict(card, endpoint="personal-b")
        for p in (bad, dict(card, adopted=False)):
            self.assertFalse(self.daemon.handle_command(dict(op="stop", op_id=str(p["adopted"]), payload=p))["ok"])
        self.assertFalse(self.web_calls)
        self.live[1] = ("outside", "personal-b")
        self.daemon.state.mark_inflight("web-release", dict(card, op="stop", pool_id=self.pid, release_kind="manual"))
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertEqual(self.web_calls, ["stop"])
        self.assertEqual(self.live, [("outside", "personal-b")])

    def test_web_binding_survives_partial_local_launch_record(self):
        card = self.web_adopt()
        self.live = [("?", card["endpoint"])]
        self.daemon.send_heartbeat()
        name = card["session_name"]
        receipt = dict(state="ready", attempt_id="attempt", instance_id=card["instance_id"])
        self.daemon.state.note_managed_session(name, dict(sync_receipt=receipt))
        self.daemon.state.mark_inflight("launch", dict(op="launch_worker", session_name=name))
        self.daemon.send_heartbeat()
        status = AG.provider_status(self.pid, t=self.now)
        self.assertTrue(status["sessions_complete"] and status["reconciled"])
        self.assertEqual(status["unnamed_session_count"], 0)
        self.assertFalse(self.daemon._is_owned_locally(name))
        self.live.append(("?", "unknown"))
        self.daemon.send_heartbeat()
        self.assertTrue(AG.provider_status(self.pid, t=self.now)["sessions_ambiguous"])
        self.live.pop()
        self.daemon.state.note_managed_session(name, dict(endpoint="different"))
        self.daemon.send_heartbeat()
        self.assertFalse(AG.provider_status(self.pid, t=self.now)["sessions_complete"])

    def test_idle_web_binding_survives_restart_during_new(self):
        card = self.web_adopt()
        self.live = [("?", "personal-a")]
        self.daemon.send_heartbeat()
        self.daemon.state.mark_inflight("new-demo", dict(op="new", session_name=self.name, cli_succeeded=True))
        self.live.append((self.name, "new-endpoint"))
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.assertFalse(self.daemon._is_owned_locally(card["session_name"]))
        result = self.daemon.reconcile_on_startup()
        self.assertTrue(result["ok"])
        self.assertEqual(result["reconciled_ops"][0]["endpoint"], "new-endpoint")
        self.assertEqual(self.beats[-1][0]["unnamed_session_count"], 0)
        self.assertFalse(self.calls)

    def test_web_missing_in_unassign_still_needs_complete_list(self):
        card = self.web_adopt()
        self.setup_web_runner()

        def runner(argv, timeout, stdin):
            if "-c" in argv:
                self.assertEqual(json.loads(stdin)["action"], "stop")
                return 0, json.dumps(["missing", ""]), ""
            return self.runner(argv, timeout, stdin)

        def stop():
            return CH.stop_colab_session(runner, "colab", card["session_name"], adopted=True,
                                         attach_by="endpoint", expected_endpoint="personal-a")

        self.assertFalse(stop()["confirmed"])
        self.live = [("?", "personal-b"), ("?", "personal-b")]
        self.assertFalse(stop()["confirmed"])
        self.live.pop()
        self.assertTrue(stop()["confirmed"])

    def test_dispatch_with_unnamed_sessions(self):
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=self.now)
        result = CLP.colab_grab_tick(self.pid, t=self.now, rng=random.Random(3))
        self.assertFalse(result["pools"][self.pid]["dispatched"])
        self.live = [("outside", "personal-b")]
        _, reply = self.daemon.send_heartbeat()
        self.assertIsNone(reply["tick"])
        cmd, = CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"]
        self.name = cmd["session_name"]
        self.assertTrue(self.daemon.handle_command(dict(op_id=cmd["op_id"], op="new", payload=cmd))["ok"])
        self.daemon.send_heartbeat()
        self.assertTrue(self.beats[-1][1]["reconcile_accepted"])
        self.assertEqual(self.beats[-1][0]["inflight_ops"], [])
        self.assertEqual(CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["provider_status"], "online")

    def test_start_create_release(self):
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        self.assertTrue(self.daemon.reconciled)
        status = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["provider"]
        self.assertEqual(status["unnamed_session_count"], 2)
        self.assertFalse(status["sessions_ambiguous"])
        payload = dict(session_name=self.name, accel="T4")
        self.assertFalse(self.daemon.handle_command(dict(op_id="frozen", op="new", payload=payload))["ok"])
        self.assertFalse(self.calls)
        self.live = [("external", "personal-b")]
        self.daemon.send_heartbeat()
        self.assertTrue(self.daemon.handle_command(dict(op_id="create", op="new", payload=payload))["ok"])
        self.daemon.send_heartbeat()
        with mock.patch.object(CR, "exec_remote", return_value={"alive": True}) as probe:
            beat = self.daemon.handle_command(dict(op_id="ping-card", op="keepalive", payload=dict(payload, remote_pid=23)))
            self.assertTrue(beat["ok"])
            self.assertEqual(probe.call_args.kwargs["server"], self.name)
        self.assertTrue(self.daemon.handle_command(dict(op_id="release", op="stop", payload=dict(payload, release_kind="manual")))["confirmed"])
        self.assertEqual([a[1] for a in self.calls], ["new", "stop"])
        for i, (body, reply) in enumerate(self.beats):
            self.assertTrue(body["sessions_complete"] and reply["reconcile_accepted"])
            self.assertEqual(body["unnamed_session_count"], 0 if i else 2)
        for target in ("?", "personal"):
            self.assertFalse(CH.stop_colab_session(self.runner, "colab", target)["ok"])
            for op in ("stop", "launch_worker", "keepalive"):
                cmd = dict(op_id=op+target, op=op, payload=dict(session_name=target, adopted=target == "?"))
                self.assertFalse(self.daemon.handle_command(cmd)["ok"])
        self.assertEqual(len(self.calls), 2)

    def _manual_launch(self, adopted=True):
        self.live = [("manual", "ep")]
        payload = dict(session_name="manual", endpoint="ep", guard_version=1, adopted=adopted, pool_id=self.pid, attach_by="name",
                       host_id="host", instance_id="vm", project="proj-a", agent_token="fake-agent-token")
        return dict(op_id="launch", op="launch_worker", payload=payload)

    def _cold_launch(self, *, batch=False):
        self.live = []
        self.daemon.reconciled = True
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=self.now)
        cmd, = CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"]
        self.name = cmd["session_name"]
        self.assertTrue(self.daemon.handle_command(dict(op_id=cmd["op_id"], op="new", payload=cmd))["ok"])
        if batch:
            AG.provider_enqueue(self.pid, "ping", {}, op_id="later", control_gen=3, t=self.now)
            return AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        return self._poll_launch(0)

    def _poll_launch(self, delay=5):
        self.now += delay
        launch, = [c for c in AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"] if c["op"] == "launch_worker"]
        return launch

    def _launch_card(self):
        return CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"][0]

    def _launch_reply(self, cmd, kind, **fields):
        pl = cmd["payload"]
        ack = dict(op="launch_worker", op_id=cmd["op_id"], ok=False, error_kind=kind,
                   retryable=kind == "lost", **{k: pl[k] for k in ("session_name", "endpoint", "host_id", "instance_id")})
        ack.update(fields)
        return CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]

    def test_local_probe_schedule_without_redelivery(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        cmd = self._cold_launch()
        oid, host = cmd["op_id"], self.daemon
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")) as remote:
            host.handle_command(cmd)
            for seq, delay in enumerate((5, 15, 30, 60, 120, 120)):
                saved = CH.ProviderLocalState(self.tmp / "host.json", self.pid).get_inflight(oid)
                self.assertEqual((saved["launch_probe_seq"], saved["launch_probe_next_at"]), (seq, self.now + delay))
                self.now += delay - 1
                host.poll_once()
                self.assertEqual(remote.call_count, seq + 1)
                self.now += 1
                host.poll_once()
                self.assertEqual(remote.call_count, seq + 2)
                self.assertEqual(self._launch_card()["last_probe_error_at"], self.now)
            self.now = saved["launch_probe_until"]
            host.poll_once()
            self.assertEqual([call.args[2] for call in remote.call_args_list], ["launch_detached"] + ["guard_status"] * 6)
        self.assertEqual(self._launch_card()["state"], "reconcile_hold")
        self.assertTrue(host.state.get_inflight(oid))

    def test_launch_diagnostics_owner_first_latest_and_lost(self):
        from tests.fixtures import join_colab_pool
        from labmon.colab_pool import pools
        cmd = self._cold_launch()
        first = dict(probe_stage="kernel_budget", probe_cause="create_limit_60s", exec_state="not_sent",
                     create_count_60s=2, create_count_600s=2)
        latest = dict(first, probe_cause="create_limit_600s", create_count_600s=4)
        def blocked(fields):
            payload = json.dumps(["控制内核 cooldown next_retry_at=0", dict(fields, stderr="SECRET")])
            with self.assertRaises(CR.ProbeError) as caught:
                CR._exec_result(*CC._reply(payload, "exec"), {})
            return caught.exception

        secret = "stderr https://endpoint.invalid/SECRET " + cmd["payload"]["agent_token"]
        missing = dict(guard_missing=True, instance_id=cmd["payload"]["instance_id"], vm_launch_op_id=cmd["op_id"])
        faults = [blocked(first), CR.ProbeError(secret, "timeout"), blocked(latest), missing]
        with mock.patch.object(CR, "exec_remote", side_effect=faults), mock.patch.object(CH, "_host_log") as log:
            acks = [self.daemon.handle_command(cmd)]
            self.assertEqual(CC.probe_fields(acks[0]), first)
            for delay in (5, 15, 30):
                acks.append(self.daemon.handle_command(self._poll_launch(delay)))
            self.assertEqual(acks[-1]["error_kind"], "lost")
            self.assertEqual(acks[1]["probe_stage"], "execute")
            self.assertEqual(acks[1]["exec_state"], "submitted_unknown")
            self.assertEqual(CC.probe_fields(acks[2]), latest)
            self.assertTrue(acks[0]["retryable"])
        join_colab_pool(self.pid, "bob", who=self.owner, t=self.now)
        def views(who):
            overview = next(p for p in CLP.overview_pools_for_user(who, snap={"generated": self.now})
                            if p["pool_id"] == self.pid)
            return CLP.get_pool_host_view(self.pid, who=who, t=self.now), overview

        for view in views(self.owner):
            card = view["warm_cards"][0]
            self.assertEqual(CC.probe_fields(card), latest)
            self.assertEqual((card["launch_probe_first_stage"], card["launch_probe_first_cause"]),
                             ("kernel_budget", "create_limit_60s"))
            self.assertEqual((card["probe_error_count"], card["launch_lost_count"], card["launch_probe_count"]), (2, 1, 4))
            self.assertEqual(card["launch_probe_code"], "lost")
            for marker in ("SECRET", "endpoint.invalid", cmd["payload"]["agent_token"]):
                self.assertNotIn(marker, str(log.call_args_list) + str(acks) + str(card))
        member = json.dumps(views(_ident("bob")))
        for field in (*pools.launch_diagnostics({}), "last_probe_error", "launch_probe_first_error_code"):
            self.assertNotIn(field, member)

    def test_legacy_and_untrusted_launch_ack(self):
        cmd = self._cold_launch()
        self._launch_reply(cmd, "probe_error")
        self.assertTrue(all(v is None for v in CC.probe_fields(self._launch_card()).values()))
        secret = "SECRET https://endpoint.invalid stderr"
        self._launch_reply(cmd, "probe_error", launch_probe_seq=1, reconciled=True, error=secret,
                           probe_stage=secret, probe_cause=[secret], exec_state=False,
                           create_count_60s=-1, create_count_600s=999)
        card = self._launch_card()
        self.assertNotIn("SECRET", str(card))
        self.assertTrue(all(card[k] is None for k in CC.probe_fields({})))

    def test_register_twice_waits_for_first_sync(self):
        with mock.patch.object(EP, "log_events") as log:
            cmd = self._cold_launch()
            with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("上传失败", before_exec=True)):
                self.daemon.handle_command(cmd)
            retry = self._poll_launch()
        self.assertEqual(retry["op_id"], cmd["op_id"])
        events = [e for call in log.call_args_list for e in call.args[0] if e["kind"] == "host_up"]
        self.assertEqual([e["msg"] for e in events], ["已登记临时 Agent，等待远端首次同步"] * 2)
        self.assertEqual(self._launch_card()["state"], "launching")
        self.assertFalse(EP.load_json(EP._file(cmd["payload"]["host_id"]), {}).get("synced_once"))

    def _kernel_block(self, until, cause="create_limit_60s"):
        fields = dict(probe_stage="kernel_budget", probe_cause=cause, exec_state="not_sent",
                      create_count_60s=2, create_count_600s=4 if cause == "create_limit_600s" else 2)
        reply = json.dumps([f"控制内核 cooldown next_retry_at={int(until)}", fields])
        with self.assertRaises(CR.ProbeError) as failure:
            CR._exec_result(*CC._reply(reply, "exec"), {})
        return failure.exception

    def test_launch_budget_wait_restarts_same_round_after_reopen(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        cmd = self._cold_launch()
        host, oid = self.daemon, cmd["op_id"]
        deadline = self._launch_card()["launch_deadline"]
        faults = [self._kernel_block(self.now + n) for n in (40, 60)]
        with mock.patch.object(CR, "exec_remote", side_effect=[*faults, dict(pid=43, guard_version=1, guard_pid=44)]) as remote:
            current = cmd
            for seq, delay in enumerate((40, 20)):
                ack = host.handle_command(current)
                self.assertEqual((ack["exec_state"], ack["probe_wait_s"]), ("not_sent", delay))
                card = self._launch_card()
                self.assertEqual(card["launch_probe_next_at"], self.now + delay)
                self.assertEqual((card["probe_error_count"], card["launch_lost_count"], card["launch_probe_count"]), (0, 0, seq+1))
                self.assertEqual(card["launch_deadline"], deadline)
                host.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
                AG._PROV_HUBS.clear()
                self.assertIsNone(host.state.get_inflight(oid))
                self.now += delay - 1
                host._probe_due_launches()
                self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
                self.assertEqual(remote.call_count, seq + 1)
                current = self._poll_launch(1)
                self.assertEqual(current["op_id"], oid)
                pl = current["payload"]
                self.assertEqual((pl["launch_retry"], pl["launch_probe_seq"], pl["probe_only"]), (0, seq + 1, False))
                self.assertEqual(pl["launch_budget_s"], deadline - self.now)
                for key in ("session_name", "instance_id", "endpoint", "host_id", "lease_id", "attempt_id"):
                    self.assertEqual(pl[key], cmd["payload"][key])
            self.assertTrue(host.handle_command(current)["ok"])
            self.assertTrue(host.handle_command(cmd)["ok"])
            self.assertEqual([call.args[2] for call in remote.call_args_list], ["launch_detached"] * 3)
        self.assertTrue(self._launch_card()["process_started"])

    def test_long_budget_wait_cannot_extend_launch_or_probe(self):
        cmd = self._cold_launch()
        self._change_launch(lambda c, g, v: v.update(launch_unverified=True))
        fault = self._kernel_block(self.now+474, "create_limit_600s")
        with mock.patch.object(CR, "exec_remote", side_effect=fault) as remote:
            ack = self.daemon.handle_command(cmd)
            self.assertEqual((ack["probe_wait_s"], ack["create_count_600s"]), (474, 4))
            self.now += 474
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self.daemon._probe_due_launches()
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            remote.assert_called_once()
        card = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        self.assertEqual((card["state"], card["launch_probe_code"]), ("reconcile_hold", "before_exec"))
        self.assertTrue(card["launch_unverified"])
        self.assertEqual((card["launch_retry"], card["launch_lost_count"]), (0, 0))

    def test_budget_wait_ack_replay_does_not_shift_or_upgrade(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        cmd = self._cold_launch()
        host = self.daemon
        until = self.now + 25
        fault = self._kernel_block(until)
        with mock.patch.object(CR, "exec_remote", side_effect=fault) as remote:
            with mock.patch.object(AG, "_provider_write_outbox_snapshot", side_effect=OSError("合成写入失败")):
                with self.assertRaises(OSError):
                    host.handle_command(cmd)
            host.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            _, ack = host.state.pending_ack_items()[0]
            self.now += 3
            host._flush_pending_acks()
            self.assertFalse(host.state.pending_ack_items())
            card = self._launch_card()
            self.assertEqual((card["launch_probe_next_at"], card["launch_probe_count"]), (until, 1))
            self.assertEqual(card["last_probe_error"], "控制内核阻断")
            self.assertTrue(CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["ignored"])
            self.assertIsNone(CLP.materialize_provider_command(self.pid, cmd, t=self.now))
            fresh = self._poll_launch(22)
            for change in (dict(probe_only=True), dict(endpoint="other"), dict(launch_probe_seq=2), dict(launch_retry=1)):
                stale = dict(fresh, payload=dict(fresh["payload"], **change))
                self.assertFalse(host.handle_command(stale)["ok"])
            remote.assert_called_once()
            self.assertEqual(self._launch_card()["launch_probe_count"], 1)

    def test_budget_on_readonly_probe_cannot_replay_submitted_launch(self):
        cmd = self._cold_launch()
        pl = cmd["payload"]
        status = dict(guard_version=1, instance_id=pl["instance_id"], vm_launch_op_id=cmd["op_id"],
                      agent_pid=42, agent_starttime=123)
        fields = dict(probe_stage="execute", probe_cause="connection_failed", exec_state="submitted_unknown")
        with self.assertRaises(CR.ProbeError) as failure:
            CR._exec_result(*CC._reply(json.dumps(["connection reset", fields]), "exec"), {})
        faults = [failure.exception, self._kernel_block(self.now+50), status, dict(alive=True)]
        with mock.patch.object(CR, "exec_remote", side_effect=faults) as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["exec_state"], "submitted_unknown")
            probe = self._poll_launch()
            self.assertTrue(probe["payload"]["probe_only"])
            ack = self.daemon.handle_command(probe)
            self.assertEqual((ack["exec_state"], ack["reconciled"]), ("not_sent", True))
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            self.now += 44
            self.daemon._probe_due_launches()
            self.assertEqual(remote.call_count, 2)
            follow = self._poll_launch(1)
            self.assertTrue(follow["payload"]["probe_only"])
            self.assertNotIn("agent_token", follow["payload"])
            self.assertTrue(self.daemon.handle_command(follow)["ok"])
            self.assertEqual([c.args[2] for c in remote.call_args_list],
                             ["launch_detached", "guard_status", "guard_status", "launch_check"])

    def test_old_kernel_ack_without_exec_state_stays_readonly(self):
        cmd = self._cold_launch()
        result = self._launch_reply(cmd, "probe_error", probe_stage="kernel_budget",
                                    probe_cause="cooldown", probe_wait_s=40)
        self.assertEqual((result["action"], result["retry_at"]), ("probe_retry", self.now + 40))
        self.assertIsNone(self._launch_card()["exec_state"])
        follow = self._poll_launch(40)
        self.assertTrue(follow["payload"]["probe_only"])
        self.assertNotIn("agent_token", follow["payload"])

    def test_launch_probe_respects_kernel_cooldown_and_pending_ack(self):
        cmd = self._cold_launch()
        host = self.daemon
        until = int(self.now + 40)
        fault = CR.ProbeError(f"控制内核 cooldown next_retry_at={until}", "kernel_blocked")
        with mock.patch.object(CR, "exec_remote", side_effect=fault) as remote:
            host.handle_command(cmd)
            self.assertEqual(self._launch_card()["launch_probe_next_at"], until)
            self.now += 5
            host.poll_once()
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            self.assertEqual(remote.call_count, 1)
            self.now = until
            with mock.patch.object(host.transport, "request", return_value=(503, {})):
                host.poll_once()
                self.now += 90
                host.poll_once()
                self.assertEqual(remote.call_count, 2)
                self.assertEqual(host.state.pending_ack_items()[0][1]["launch_probe_seq"], 1)

    def test_launch_tick_rebuilds_missing_probe_and_bounds_delivery(self):
        cmd = self._cold_launch()
        pl = cmd["payload"]
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")):
            self.daemon.handle_command(cmd)
        card = self._launch_card()
        # 模拟通道发件箱丢单，保留热卡预约与供给端本地在途记录。
        AG._PROV_HUBS.clear()
        AG._provider_outbox_file(self.pid).unlink()
        self.now = card["launch_deadline"]
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("复探不得重新注册")):
            probe = self._poll_launch(0)
            self.assertEqual(probe["op_id"], cmd["op_id"])
            self.assertIs(probe["payload"]["probe_only"], True)
            self.assertNotIn("agent_token", probe["payload"])
            for key in ("pool_id", "host_id", "endpoint", "instance_id", "session_name"):
                self.assertEqual(probe["payload"][key], pl[key])
                wrong = dict(probe, payload={**probe["payload"], key: "wrong"})
                self.assertIsNone(CLP.materialize_provider_command(self.pid, wrong, t=self.now))
            self.now = card["launch_deadline"] + CH.LAUNCH_PROBE_GRACE_S
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            self.assertEqual(self._launch_card()["state"], "reconcile_hold")

    def _unstarted_launch(self, cmd=None):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        cmd = cmd or self._cold_launch()
        fault = CR.ProbeError("启动回包丢失")
        fault.env_removed = True
        with mock.patch.object(CR, "exec_remote", side_effect=fault):
            self.daemon.handle_command(cmd)
        self.now = self._launch_card()["launch_deadline"]
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self._launch_card()["hold_from"], "launch_timeout")
        return cmd

    def _unstarted_probe(self, cmd, *, deliver=True):
        from tests.test_colab_relay import launch_probe_vm
        probe = launch_probe_vm(self.tmp)

        def remote(runner, binary, entry, args, **kwargs):
            self.assertEqual(entry, "guard_status")
            self.assertTrue(args["verify_unstarted"])
            return probe(args)

        host = self.daemon
        oid = cmd["op_id"]
        with mock.patch.object(CR, "exec_remote", side_effect=remote):
            if deliver:
                host.poll_once()
                return host.state.completed_result(oid)
            return host._probe_inflight_launch_worker(oid, host.state.get_inflight(oid))[0]

    def _assert_unreserved(self, cmd, state):
        card = self._launch_card()
        self.assertEqual(card["state"], state)
        self.assertFalse(DB.launch_reserved(card))
        self.assertFalse(any(card.get(k) for k in ("pending_job", "launch_op_id", "attempt_id", "job_id", "drive_stage")))
        self.assertFalse(self.daemon.state.get_inflight(cmd["op_id"]))
        self.assertFalse(self.daemon.state.pending_ack_items())
        grab = CLP.get_pool(self.pid)["provider_state"]["grab"]
        self.assertEqual(grab["processed_ops"][cmd["op_id"]]["result"]["action"], "requeued")
        self.assertFalse(any(item["op_id"] == cmd["op_id"] for item in grab["pending_outbox"]))
        self.assertNotIn(cmd["op_id"], json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])
        with DB.colab_read_conn() as conn:
            pl = cmd["payload"]
            self.assertEqual(conn.execute("SELECT state FROM colab_leases WHERE lease_id=?", (pl["lease_id"],)).fetchone()[0], "released")
            self.assertEqual(conn.execute("SELECT status FROM colab_jobs WHERE job_id=?", (pl["job_id"],)).fetchone()[0], "queued")
            self.assertFalse(conn.execute("SELECT 1 FROM colab_attempts").fetchone())

    def test_unstarted_probe_requeues_and_reuses(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd)
        self.assertEqual(ack["control_gen"], cmd["control_gen"])
        self._assert_unreserved(cmd, "warm_idle")
        with self.assertRaises(EP.EphemeralError):
            self._late_sync(cmd["payload"])
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        retry = self._poll_launch(0)
        self.assertEqual(retry["payload"]["job_id"], cmd["payload"]["job_id"])
        self.assertNotEqual(retry["payload"]["instance_id"], cmd["payload"]["instance_id"])
        for old in (ack, dict(ack, ok=True), dict(ack, error_kind="reclaimed")):
            CLP.handle_provider_ack(self.pid, old, provider_id="p1", t=self.now)
            self.assertEqual(self._launch_card()["launch_op_id"], retry["op_id"])

    def _blocked_unstarted(self):
        cmd = self._unstarted_launch()
        host = self.daemon
        host.state.mark_inflight("other", dict(op="stop", session_name="other-card"))
        host.send_heartbeat()
        ack = self._unstarted_probe(cmd)
        self._assert_still_reserved(cmd)
        self.assertTrue(self._pending_proof())
        self.assertNotIn("launch_probe_pending", self._launch_card())
        self.assertFalse(host.state.get_inflight(cmd["op_id"]) or host.state.pending_ack_items())
        self.assertNotIn(cmd["op_id"], json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])
        host.state.mark_completed("other", dict(ok=True), now=self.now)
        return cmd, ack

    def test_unstarted_tick_after_other_operation(self):
        cmd, ack = self._blocked_unstarted()
        count = self._launch_card()["launch_probe_count"]
        for delay in (5, 15, 120):
            CLP.colab_grab_tick(self.pid, t=self.now + delay)
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now + delay)["commands"])
        self.now += 121
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_unreserved(cmd, "warm_idle")
        self.assertEqual(self._launch_card()["launch_probe_count"], count)
        with self.assertRaises(EP.EphemeralError):
            self._late_sync(cmd["payload"])
        self.assertTrue(CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]["idempotent_replay"])

    def test_unstarted_replay_after_other_operation(self):
        cmd, ack = self._blocked_unstarted()
        self.daemon.send_heartbeat()
        detail = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]
        self.assertEqual(detail["action"], "requeued")
        self._assert_unreserved(cmd, "warm_idle")
        self.assertEqual(self._launch_card()["unstarted_count"], 1)

    def test_unstarted_received_during_lease_freeze(self):
        cmd = self._unstarted_launch()
        with mock.patch.object(LS, "ident", return_value="new-primary"):
            ack = self._unstarted_probe(cmd)
            self.assertTrue(CLP.get_pool(self.pid)["provider_state"]["grab"]["lease_frozen"])
            self._assert_still_reserved(cmd, ack)
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self.assertTrue(DB.launch_reserved(self._launch_card()))
            CLP.update_colab_grab_settings(self.pid, {"unfreeze": True}, who=self.owner, t=self.now)
            CLP.colab_grab_tick(self.pid, t=self.now)
            self._assert_unreserved(cmd, "warm_idle")

    def _pending_proof(self):
        return CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name].get("launch_probe_pending")

    def test_unstarted_waits_for_reconciliation(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        self.daemon.reconciled = False
        self.daemon.send_heartbeat()
        self.daemon._deliver_ack(cmd["op_id"], ack)
        self.assertTrue(self._pending_proof())
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertTrue(DB.launch_reserved(self._launch_card()))
        self.daemon.reconciled = True
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_unreserved(cmd, "warm_idle")

    def test_unstarted_heartbeat_while_ack_queued(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        host = self.daemon
        host.state.queue_pending_ack(cmd["op_id"], ack, now=self.now)
        host.send_heartbeat()
        self.assertTrue(self.beats[-1][0]["sessions"][0]["local_busy"])
        self.assertNotIn(cmd["op_id"], self.beats[-1][0]["inflight_ops"])
        host._flush_pending_acks()
        self._assert_still_reserved(cmd)
        host.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_unreserved(cmd, "warm_idle")

    def test_unstarted_attempt_blocks_even_while_provider_busy(self):
        cmd, ack = self._blocked_unstarted()
        self._change_launch(self._occupy_launch)
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertFalse(self._pending_proof())
        self._change_launch(lambda c, g, v: c.execute("DELETE FROM colab_attempts WHERE attempt_id='neighbor'"))
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_still_reserved(cmd, ack)

    def test_unstarted_sync_wins_during_wait(self):
        cmd, ack = self._blocked_unstarted()
        self._late_sync(cmd["payload"])
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now+3)
        self.assertEqual(self._launch_card()["state"], "busy")
        self.assertFalse(self._pending_proof())
        self.assertTrue(CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now+4)["detail"]["launched"])
        with DB.colab_read_conn() as conn:
            rows = conn.execute("SELECT attempt_id,status FROM colab_attempts").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(cmd["payload"]["attempt_id"], "running")])

    def test_unstarted_new_process_invalidates_proof(self):
        cmd, ack = self._blocked_unstarted()
        self.assertTrue(self._pending_proof())
        self.daemon.state.note_managed_session(self.name, dict(remote_pid=123))
        self.daemon.send_heartbeat()
        # 两次巡检之间进程又退出，空闲心跳不能恢复已失效的证明。
        self.assertFalse(self._pending_proof())
        self.daemon.state.note_managed_session(self.name, dict(remote_pid=None))
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_still_reserved(cmd, ack)

    def test_unstarted_identity_changes_during_wait(self):
        cmd, ack = self._blocked_unstarted()
        self.daemon.send_heartbeat()
        original = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        for key in ("launch_op_id", "launch_control_gen", "attempt_id", "lease_id", "lease_gen",
                    "launch_retry", "launch_probe_seq", "instance_id", "vm_launch_op_id", "endpoint"):
            with self.subTest(key=key):
                value = original[key] + 1 if type(original[key]) is int else "changed"
                self._change_launch(lambda c, g, v: g["warm_cards"].update({self.name: dict(original, **{key: value})}))
                CLP.colab_grab_tick(self.pid, t=self.now)
                self.assertFalse(self._pending_proof())
                self._assert_still_reserved(cmd, ack)

    def test_unstarted_frozen_alive_cancels_pending(self):
        cmd, ack = self._blocked_unstarted()
        self._change_launch(lambda c, g, v: g.update(lease_frozen=True))
        alive = dict(ack, ok=True, pid=123)
        alive.pop("unstarted")
        CLP.handle_provider_ack(self.pid, alive, provider_id="p1", t=self.now)
        CLP.update_colab_grab_settings(self.pid, {"unfreeze": True}, who=self.owner, t=self.now)
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertFalse(self._pending_proof())
        self._assert_still_reserved(cmd, ack)

    def test_unstarted_pending_trip_after_cache_eviction(self):
        cmd, ack = self._blocked_unstarted()
        def evict(conn, grab, card):
            grab["processed_ops"].pop(cmd["op_id"])
            card["unstarted_count"] = 2
        self._change_launch(evict)
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_unreserved(cmd, "releasing")
        self.assertEqual(self._launch_card()["release_kind"], "launch_failed")
        stop, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual(stop["op"], "stop")
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertEqual(self._launch_card()["stop_op_id"], stop["op_id"])

    def test_unstarted_window_expires_during_wait(self):
        cmd, ack = self._blocked_unstarted()
        self.now = self._launch_card()["launch_deadline"] + CH.LAUNCH_PROBE_GRACE_S
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertFalse(self._pending_proof())
        self._assert_still_reserved(cmd, ack)
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])

    def test_lost_without_proof_never_pending(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        ack.pop("unstarted")
        self.daemon._deliver_ack(cmd["op_id"], ack)
        count = self._launch_card()["launch_probe_count"]
        for delay in (15, 120, 300):
            self.now += delay
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self._assert_still_reserved(cmd, ack)
            self.assertFalse(self._pending_proof())
            self.assertEqual(self._launch_card()["launch_probe_count"], count)
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        self.assertFalse(self.daemon.state.inflight_items() or self.daemon.state.pending_ack_items())

    def test_unstarted_trip_uses_managed_stop(self):
        cmd = self._unstarted_launch()
        for count in (1, 2):
            self._unstarted_probe(cmd)
            self._assert_unreserved(cmd, "warm_idle")
            self.assertEqual(self._launch_card()["unstarted_count"], count)
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            cmd = self._unstarted_launch(self._poll_launch(0))
        ack = self._unstarted_probe(cmd)
        self._assert_unreserved(cmd, "releasing")
        self.assertEqual(self._launch_card()["release_kind"], "launch_failed")
        self.daemon.send_heartbeat()
        stop, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual(stop["op"], "stop")
        CLP.handle_provider_ack(self.pid, dict(ack, ok=True), provider_id="p1", t=self.now)
        self.assertEqual(self._launch_card()["stop_op_id"], stop["op_id"])
        self.live.append(("outside", "other"))
        from tests.test_colab_relay import launch_probe_vm
        def check(*args, **kwargs):
            return launch_probe_vm(self.tmp, apps=apps)(args[3])
        with mock.patch.object(CR, "exec_remote", side_effect=check):
            apps = "42, 1"
            self.assertFalse(self.daemon._verified_stop(self.name, stop["payload"])["confirmed"])
            self.assertEqual([call[1] for call in self.calls], ["new"])
            apps = ""
            self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertFalse(CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"])
        self.assertEqual([call[1] for call in self.calls], ["new", "stop"])

    def test_unstarted_first_sync_wins(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        rec = self._late_sync(cmd["payload"])
        self._unstarted_probe(cmd)
        self.assertFalse(self.daemon.state.get_inflight(cmd["op_id"]))
        for _ in range(2):
            detail = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now+3)["detail"]
            self.assertTrue(detail["launched"])
            CLP.on_ephemeral_agent_synced(rec, t=self.now+4)
        self.assertEqual(self._launch_card()["state"], "busy")
        with DB.colab_read_conn() as conn:
            rows = conn.execute("SELECT attempt_id,status FROM colab_attempts").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(cmd["payload"]["attempt_id"], "running")])
        self.assertFalse(json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])

    def _assert_still_reserved(self, cmd, ack=None):
        if ack is not None:
            CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        card = self._launch_card()
        self.assertEqual(card["state"], "reconcile_hold")
        self.assertEqual(card["pending_job"]["job_id"], cmd["payload"]["job_id"])
        self.assertTrue(DB.launch_reserved(card))
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT state FROM colab_leases WHERE lease_id=?", (cmd["payload"]["lease_id"],)).fetchone()
            self.assertEqual(row[0], "active")

    def _web_launch(self, *, previous=False, member=False):
        from tests.fixtures import join_colab_pool
        self.live = [("?", "personal-a")]
        card = self.web_adopt()
        self.name = card["session_name"]
        if previous:
            local = {k: card[k] for k in ("host_id", "endpoint", "instance_id", "adopted", "attach_by")}
            self.daemon.state.note_managed_session(self.name, local)
        if member:
            join_colab_pool(self.pid, "bob", who=self.owner, t=self.now)
        self.daemon.send_heartbeat()
        _enqueue_pool_job(self.pid, "proj-b" if member else "proj-a", "jobs.txt", "train | echo ok",
                          _ident("bob") if member else self.owner, t=self.now)
        CLP.colab_grab_tick(self.pid, t=self.now)
        return self._poll_launch(0)

    def test_web_receipt_only_settles_on_idle_heartbeat(self):
        cmd = self._web_launch()
        host = self.daemon
        receipt = dict(state="ready", attempt_id=cmd["payload"]["attempt_id"])
        host.state.note_managed_session(self.name, dict(sync_receipt=receipt))
        self.assertNotIn(self.name, host.state.managed_sessions(identities_only=True))
        self._unstarted_launch(cmd)
        ack = self._unstarted_probe(cmd, deliver=False)
        host.state.queue_pending_ack(cmd["op_id"], ack, now=self.now)
        host.send_heartbeat()
        self.assertIs(AG.provider_status(self.pid, t=self.now)["sessions"][0]["local_busy"], True)
        host._flush_pending_acks()
        self.assertTrue(self._pending_proof())
        host.state.adoption_bindings({})
        host.send_heartbeat()
        self.assertIsNone(AG.provider_status(self.pid, t=self.now)["sessions"][0]["local_busy"])
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_still_reserved(cmd)
        host.send_heartbeat()
        item, = AG.provider_status(self.pid, t=self.now)["sessions"]
        self.assertIs(item["local_busy"], False)
        self.assertIsNone(item["instance_id"])
        CLP.colab_grab_tick(self.pid, t=self.now)
        self._assert_unreserved(cmd, "warm_idle")

    def test_web_adopted_busy_requires_unique_binding(self):
        host = self.daemon
        card = self.web_adopt()
        name = card["session_name"]
        live = [dict(name="?", endpoint=card["endpoint"])]
        host.state.note_managed_session(name, dict(slot_receipts={"slot": dict(state="ready")}))
        def busy(rows=live):
            return host._enrich_sessions(rows)[0].get("local_busy")
        self.assertIsNone(busy())
        host.state.adoption_bindings({name: dict(card, pool_id="colab:other")})
        self.assertIsNone(busy())
        host.state.adoption_bindings({name: card})
        self.assertIsNone(busy(live * 2))
        self.assertIsNone(busy([dict(name="?", endpoint="other")]))
        self.assertIs(busy(), False)
        host.auto_sync.active.add((name, "slot"))
        self.assertIs(busy(), True)
        host.auto_sync.active.clear()
        for op in ("launch_worker", "stop", "drive_sync"):
            host.state.mark_inflight(op, dict(op=op, session_name="different", endpoint=card["endpoint"]))
            self.assertIs(busy(), True)
            host.state.mark_completed(op, {}, now=self.now)
        for field in ("control_active", "cancel_hold", "local_busy"):
            host.state.note_managed_session(name, dict(card, **{field: True}))
            self.assertIs(busy(), True)
            host.state.drop_managed_session(name)
        self.assertFalse(host._is_owned_locally(name))

    def test_web_idle_guard_cannot_hide_local_actions(self):
        host, card = self.daemon, self.web_adopt()
        name = card["session_name"]
        row = dict(name="?", endpoint=card["endpoint"])
        local = dict(card, launch_op_id="origin", last_guard_state="idle")

        def busy(**extra):
            host.state.note_managed_session(name, dict(local, **extra))
            return host._enrich_sessions([row])[0].get("local_busy")

        self.assertIs(busy(), False)
        for field in ("control_active", "cancel_hold", "stop_requested"):
            self.assertIs(busy(**{field: True}), True)
            host.state.drop_managed_session(name)
        for stage in ("cancel_prepare", "revoke"):
            host.auto_sync.current[name] = dict(session_name=name, drive_stage=stage)
            self.assertIs(busy(), True)
        host.auto_sync.current.clear()
        self.assertIs(busy(), False)

    def test_web_rollover_unstarted_after_restart(self):
        from tests.test_colab_relay import launch_probe_vm
        cmd = self._web_launch(previous=True)
        host, oid, pl = self.daemon, cmd["op_id"], cmd["payload"]
        self._unstarted_launch(cmd)
        host.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        rec = host.state.get_inflight(oid)
        self.assertEqual(rec["prev_instance_id"], pl["prev_instance_id"])
        self.assertNotEqual(rec["prev_instance_id"], pl["instance_id"])
        self.assertFalse(host._is_owned_locally(self.name, rec))
        self.assertFalse(host._is_owned_locally(self.name, dict(rec, prev_instance_id="other"), cold=True))
        self.assertFalse(host._exec_stop("stop", dict(rec, release_kind="manual"), None)["ok"])
        probe = launch_probe_vm(self.tmp)
        with mock.patch.object(CR, "exec_remote", side_effect=lambda *args, **kw: probe(args[3])) as remote:
            ack, = host.reconcile_on_startup()["reconciled_ops"]
            self.assertIn("unstarted", ack)
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["guard_status"])
        self._assert_unreserved(cmd, "warm_idle")
        self.assertEqual(self._launch_card()["instance_id"], pl["prev_instance_id"])
        card = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        retired = EP.load_json(EP._file(card["host_id"]), None)
        for conflict in (dict(synced_once=True), dict(instance_id="other"), dict(expected_launch_op_id="other"),
                         dict(closing=False), dict(state="online"), dict(gpus=[dict(mem_used=1)]),
                         dict(pool_lease={"lease_id": "other"}), dict(active_attempt_ids=["other"])):
            self.assertFalse(CH.guard._inactive_agent(card, dict(retired, **conflict)))
        host.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        retry = self._poll_launch(0)
        self.assertEqual(retry["payload"]["prev_instance_id"], pl["prev_instance_id"])
        self.assertNotEqual(retry["payload"]["instance_id"], pl["instance_id"])

    def test_web_pending_member_removed(self):
        cmd = self._unstarted_launch(self._web_launch(member=True))
        self.daemon.reconciled = False
        self.daemon.send_heartbeat()
        self._unstarted_probe(cmd)
        self.assertTrue(self._pending_proof())
        self._change_launch(lambda conn, g, c: conn.execute(
            "DELETE FROM colab_pool_members WHERE pool_id=? AND user='bob'", (self.pid,)))
        self.daemon.reconciled = True
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertFalse(self._pending_proof())
        card = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        self.assertTrue(DB.launch_reserved(card))
        self.assertEqual(card["pending_job"]["job_id"], cmd["payload"]["job_id"])
        self.assertFalse(card.get("stop_op_id"))

    def _early_proof(self, cmd):
        fault = CR.ProbeError("启动回包丢失")
        fault.env_removed = True
        with mock.patch.object(CR, "exec_remote", side_effect=fault):
            self.assertEqual(self.daemon.handle_command(cmd)["error_kind"], "probe_error")
        self.daemon.send_heartbeat()
        self.now += 5
        ack = self._unstarted_probe(cmd)
        self.assertIn("unstarted", ack)
        return ack

    def test_web_drive_ready_then_unstarted(self):
        job = self._drive_launch_job("web")
        self.name = job["session_name"]
        host = self.daemon
        with mock.patch.object(host.auto_sync, "_transfer", return_value=dict(marker="SYNC_IN_OK", cwd_rel=".")):
            host.auto_sync.step(job)
        host.auto_sync.active.discard(self.name)
        self.assertEqual(set(host.state.managed_sessions()[self.name]), {"sync_receipt"})
        self.assertNotIn(self.name, host.state.managed_sessions(identities_only=True))
        host.send_heartbeat()
        item, = AG.provider_status(self.pid, t=self.now)["sessions"]
        self.assertIs(item["local_busy"], False)
        cmd = self._unstarted_launch(self._poll_launch(0))
        self.assertEqual(self._launch_card()["drive_stage"], "ready")
        self._unstarted_probe(cmd)
        self._assert_unreserved(cmd, "warm_idle")

    def test_proved_retry_never_claimed_by_deadline(self):
        cmd = self._web_launch()
        ack = self._early_proof(cmd)
        pending = self._pending_proof()
        self.assertTrue(pending)
        self.assertTrue(CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]["ignored"])
        self.assertEqual(self._pending_proof(), pending)
        self.now = self._launch_card()["launch_deadline"]
        self.daemon.send_heartbeat()
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("过期禁止重签")):
            CLP.colab_grab_tick(self.pid, t=self.now)
            self._assert_unreserved(cmd, "warm_idle")
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])

    def test_proved_retry_first_sync_wins_before_claim(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        rec = self._late_sync(cmd["payload"])
        self.now += 5
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("已有真实同步")):
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        CLP.colab_grab_tick(self.pid, t=self.now)
        CLP.on_ephemeral_agent_synced(rec, t=self.now+1)
        self.assertEqual(self._launch_card()["state"], "busy")
        self.assertFalse(self._pending_proof())
        with DB.colab_read_conn() as conn:
            rows = conn.execute("SELECT attempt_id FROM colab_attempts").fetchall()
        self.assertEqual([r[0] for r in rows], [cmd["payload"]["attempt_id"]])

    def test_proved_then_not_sent_wait_expires(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        retry = self._poll_launch()
        with mock.patch.object(CR, "exec_remote", side_effect=self._kernel_block(self.now+10)) as remote:
            self.daemon.handle_command(retry)
            self.assertEqual(self._launch_card()["launch_probe_next_at"], self.now+10)
            self.now = self._launch_card()["launch_deadline"]
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self._assert_unreserved(cmd, "warm_idle")
            remote.assert_called_once()

    def test_web_gpu_or_output_blocks_launch_proof(self):
        from tests.test_colab_relay import launch_probe_vm
        cmd = self._unstarted_launch(self._web_launch())
        host, oid = self.daemon, cmd["op_id"]
        rec = host.state.get_inflight(oid)
        for reason in ("gpu", "output"):
            if reason == "output":
                dest = self.tmp / "leases" / rec["attempt_id"] / "out"
                dest.mkdir(parents=True)
                (dest / "result").touch()
            probe = launch_probe_vm(self.tmp, apps="42, 0" if reason == "gpu" else "")
            with mock.patch.object(CR, "exec_remote", side_effect=lambda *args, **kw: probe(args[3])):
                ack = host._probe_inflight_launch_worker(oid, rec)[0]
            self.assertTrue(ack["guard_missing"])
            self.assertNotIn("unstarted", ack)
            self._assert_still_reserved(cmd, ack)
            self.assertFalse(self._pending_proof())
            self.assertFalse(self._launch_card().get("stop_op_id"))

    def test_proved_launch_bounded_retry(self):
        cmd = self._web_launch()
        for count in (1, 2):
            self._early_proof(cmd)
            retry = self._poll_launch()
            self.assertEqual(retry["op_id"], cmd["op_id"])
            self.assertEqual(retry["payload"]["launch_retry"], count)
            cmd = retry
        self._early_proof(cmd)
        self._assert_unreserved(cmd, "warm_idle")

    def test_proved_launch_creation_after_deadline(self):
        from labmon import colab_kernel_ledger as ledger
        cmd = self._web_launch()
        clock = self.enterContext(ledger.util.freeze_clock(self.now))
        for t in (-100, -95, -30, -25):
            clock.set(self.now + t)
            with ledger.locked(ledger.digest(cmd["payload"]["endpoint"])) as book:
                generation = book.intent().generation
                book.clear(generation)
        clock.set(self.now)
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("禁止重签")):
            ack = self._early_proof(cmd)
            self.assertGreater(ack["probe_wait_s"], cmd["payload"]["launch_budget_s"])
            self._assert_unreserved(cmd, "warm_idle")
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+5)["commands"])

    def test_proved_then_not_sent_requeues(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        retry = self._poll_launch()
        self.assertEqual(retry["payload"]["launch_retry"], 1)
        deadline = self._launch_card()["launch_deadline"]
        with mock.patch.object(CR, "exec_remote", side_effect=self._kernel_block(deadline+90)) as remote:
            with mock.patch.object(self.daemon.transport, "request", return_value=(503, {})):
                ack = self.daemon.handle_command(retry)
            self.assertEqual(ack["exec_state"], "not_sent")
            self.now = deadline + 1
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            self.daemon.send_heartbeat()
            self.daemon._flush_pending_acks()
            self.assertTrue(self._pending_proof())
            self.daemon.send_heartbeat()
            CLP.colab_grab_tick(self.pid, t=self.now)
            self._assert_unreserved(cmd, "warm_idle")
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["launch_detached"])

    def test_unstarted_after_unverified_retry_stays_held(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        retry = self._poll_launch()
        self._change_launch(lambda c, g, v: v.update(launch_unverified=True))
        with mock.patch.object(CR, "exec_remote", side_effect=self._kernel_block(self.now + 600)):
            ack = self.daemon.handle_command(retry)
        self._assert_still_reserved(retry, ack)
        self.assertFalse(self._pending_proof())

    def test_unstarted_commit_rollback_and_replay(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        with mock.patch("labmon.colab_pool.grab._save_grab_in_tx", side_effect=RuntimeError("模拟写入中断")):
            with self.assertRaisesRegex(RuntimeError, "模拟写入中断"):
                CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        card = self._launch_card()
        self.assertTrue(DB.launch_reserved(card))
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT state FROM colab_leases WHERE lease_id=?", (card["lease_id"],)).fetchone()
        self.assertEqual(row[0], "active")
        self._unstarted_probe(cmd)
        self._assert_unreserved(cmd, "warm_idle")

    def test_unstarted_stop_in_channel(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        channel = AG._chan(cmd["payload"]["host_id"])
        with mock.patch.object(channel, "stop_requested", True):
            self._assert_still_reserved(cmd, ack)
        path = EP._file(cmd["payload"]["host_id"])
        rec = json.loads(path.read_text())
        path.write_text(json.dumps(dict(rec, want_stop=True)))
        self._assert_still_reserved(cmd, dict(ack, launch_probe_seq=2))

    def test_unstarted_proof_must_be_complete(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        proof = ack["unstarted"]
        changes = [dict(unstarted=None), dict(guard_missing=False), dict(control_gen=None), dict(control_gen=True),
                   dict(control_gen=ack["control_gen"]+1), dict(launch_retry=1), dict(online=True), dict(reconciled=False),
                   dict(agent_pid=5), dict(alive=True), dict(guard_pid=4), dict(active_slots=["busy"]), dict(lease_gen=3)]
        changes.extend({key: "other"} for key in ("endpoint", "host_id", "instance_id", "op_id", "pool_id", "session_name"))
        changes.extend(dict(unstarted={k: v for k, v in proof.items() if k != key}) for key in proof)
        changes.extend(dict(unstarted=dict(proof, **{k: v})) for k, v in (
            ("lease_id", "other"), ("lease_gen", 2), ("lease_gen", True), ("attempt_id", "other"),
            ("no_entry", 1), ("no_output", False), ("no_compute", False)))
        for seq, change in enumerate(changes, 1):
            with self.subTest(change=change):
                self._assert_still_reserved(cmd, dict(ack, launch_probe_seq=seq, **change))
        # 同一序号的普通 lost 不能遮住更强证明。
        CLP.handle_provider_ack(self.pid, dict(ack, launch_probe_seq=seq), provider_id="p1", t=self.now)
        self.assertEqual(self._launch_card()["state"], "warm_idle")

    def _change_launch(self, fn):
        from labmon.colab_pool import model
        with DB.colab_write_tx("合成启动冲突") as conn:
            ps = json.loads(model._provider_row(conn, self.pid)[0])
            g = ps["grab"]
            fn(conn, g, g["warm_cards"][self.name])
            model._save_grab_in_tx(conn, self.pid, ps, g, self.now)

    def test_unstarted_conflicts_fail_closed(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        changes = [dict(active_slots=["other"]), dict(active_attempt_ids=["other"]), dict(start_requests={"k": 1}),
                   dict(local_busy=True), dict(process_started=True), dict(compute_state="running"),
                   dict(result_state="pending"), dict(result_state="failed"), dict(drive_stage="finalizing"),
                   dict(sync_revoked=True), dict(revoked=True), dict(token_revoked=True), dict(stop_requested=True),
                   dict(manual_stop=True), dict(stop_op_id="stop"), dict(release_reason="停止"), dict(want_stop=True),
                   dict(launch_unverified=True), dict(lease_gen=2), dict(launch_control_gen=0), dict(vm_launch_op_id="other"), dict(launch_claimed="other"),
                   dict(hold_from="target_revoked"), dict(rescue_started_at=self.now), dict(result_held=True)]
        original = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        for seq, change in enumerate(changes, 1):
            with self.subTest(change=change):
                self._change_launch(lambda c, g, v: g["warm_cards"].update({self.name: dict(original, **change)}))
                self._assert_still_reserved(cmd, dict(ack, launch_probe_seq=seq))
                self.assertEqual(self._launch_card().get("stop_op_id"), change.get("stop_op_id"))
        self._change_launch(lambda c, g, v: g["warm_cards"].update({self.name: original}))
        self._change_launch(lambda c, g, v: g.update(lease_frozen=True))
        self._assert_still_reserved(cmd, dict(ack, launch_probe_seq=seq+1))

    def _occupy_launch(self, conn, grab, card):
        conn.execute("""INSERT INTO colab_attempts(attempt_id,pool_id,project,job_name,host_id,instance_id,status,start_ts)
                        VALUES('neighbor',?,'proj-a','other',?,?,'running',?)""",
                     (self.pid, card["host_id"], card["instance_id"], self.now))

    def test_unstarted_running_attempt_and_missing_reservation(self):
        cmd = self._unstarted_launch()
        ack = self._unstarted_probe(cmd, deliver=False)
        self._change_launch(self._occupy_launch)
        self._assert_still_reserved(cmd, ack)
        self._change_launch(lambda c, g, v: c.execute("DELETE FROM colab_attempts WHERE attempt_id='neighbor'"))
        self._change_launch(lambda c, g, v: v["pending_job"].update(lease_gen=9))
        self._assert_still_reserved(cmd, dict(ack, launch_probe_seq=2))
        self._change_launch(lambda c, g, v: v["pending_job"].update(lease_gen=1))
        self._change_launch(lambda c, g, v: c.execute("DELETE FROM colab_leases WHERE lease_id=?", (v["lease_id"],)))
        CLP.handle_provider_ack(self.pid, dict(ack, launch_probe_seq=3), provider_id="p1", t=self.now)
        self.assertTrue(DB.launch_reserved(self._launch_card()))
        self.assertFalse(self._launch_card().get("stop_op_id"))

    def test_held_lost_replay_then_real_sync(self):
        cmd = self._cold_launch()
        self.now = self._launch_card()["launch_deadline"] + 1
        self.assertEqual(self._launch_reply(cmd, "other")["action"], "held")
        before = self._launch_card()
        self.assertEqual(before["hold_from"], "launch_failed")
        self.now += 10
        result = self._launch_reply(cmd, "lost", launch_probe_seq=1)
        self.assertEqual((result["action"], result["launch_probe_code"]), ("held", "lost"))
        card = self._launch_card()
        self.assertEqual((card["launch_probe_at"], card["launch_probe_count"]), (self.now, 2))
        self.assertEqual(card["pending_job"], before["pending_job"])
        self.assertEqual(card["launch_claimed"], cmd["op_id"])
        self.assertEqual(card["state"], "reconcile_hold")
        self.now += 5
        self.assertTrue(self._launch_reply(cmd, "lost", launch_probe_seq=1)["idempotent_replay"])
        self.assertEqual(self._launch_card()["launch_probe_count"], 2)
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT job_id,attempt_id,state FROM colab_leases WHERE lease_id=?", (card["lease_id"],)).fetchone()
            self.assertEqual(tuple(row), (None, None, "active"))
            self.assertFalse(conn.execute("SELECT 1 FROM colab_attempts").fetchone())
        rec = self._late_sync(card)
        CLP.on_ephemeral_agent_synced(rec, t=self.now + 2)
        self.assertTrue(self._launch_reply(cmd, "lost", launch_probe_seq=2)["launched"])
        self.assertEqual(self._launch_card()["state"], "busy")
        with DB.colab_read_conn() as conn:
            rows = conn.execute("SELECT attempt_id FROM colab_attempts").fetchall()
            self.assertEqual([r[0] for r in rows], [card["attempt_id"]])
            row = conn.execute("SELECT attempt_id,state FROM colab_leases WHERE lease_id=?", (card["lease_id"],)).fetchone()
            self.assertEqual(tuple(row), (card["attempt_id"], "active"))

    def test_timeout_lost_consumes_outbox_without_retry(self):
        cmd = self._cold_launch()
        self._launch_reply(cmd, "probe_error")
        self.now = self._launch_card()["launch_deadline"]
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        probe = self._poll_launch(0)
        self.assertTrue(probe["payload"]["probe_only"])
        detail = self._launch_reply(cmd, "lost", launch_probe_seq=1)
        self.assertEqual(detail["action"], "held")
        self.assertFalse(json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])
        self.assertEqual(self._launch_card()["hold_from"], "launch_timeout")
        self.assertEqual(self._launch_card()["launch_probe_code"], "lost")
        self._late_sync(self._launch_card())
        self.assertTrue(self._launch_reply(cmd, "lost", launch_probe_seq=1)["launched"])
        self.assertEqual(self._launch_card()["state"], "busy")

    def test_restart_preserves_retry_and_identity(self):
        cmd = self._cold_launch()
        with mock.patch.object(CR, "exec_remote", side_effect=[CR.ProbeError("上传", before_exec=True), CR.ProbeError("瞬断")]):
            self.daemon.handle_command(cmd)
            retry = self._poll_launch()
            self.daemon.handle_command(retry)
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.now += 5
        self.live = [("outside", "other")]
        with mock.patch.object(self.daemon, "_verify_reclaimed_via_sessions", return_value=False):
            ack, = self.daemon.reconcile_on_startup()["reconciled_ops"]
        for k in ("launch_retry", "session_name", "endpoint", "host_id", "instance_id", "pool_id"):
            self.assertEqual(ack[k], retry["payload"][k])
        self.assertEqual((ack["launch_retry"], ack["error_kind"]), (1, "probe_error"))
        self.assertEqual(self._launch_card()["launch_probe_seq"], 1)
        self.assertTrue(self._launch_reply(cmd, "lost")["ignored"])
        self.assertEqual(self.daemon.state.get_inflight(cmd["op_id"])["launch_retry"], 1)

    def test_readonly_probe_does_not_block_update_or_confirmed_cleanup(self):
        card = self._managed_heartbeat()
        host = self.daemon
        rec = dict(card, op="launch_worker", pool_id=self.pid, host_id="host", session_name=self.name)
        host.state.mark_inflight("launch", rec)
        self.assertFalse(host._update_idle())
        self.live.pop(0)
        host.send_heartbeat()
        host.send_heartbeat()
        self.assertIn(self.name, host.state.managed_sessions())
        host.state.mark_inflight("launch", dict(rec, launch_probe_next_at=self.now+30, launch_probe_until=self.now+90))
        self.assertTrue(host._update_idle())
        host.send_heartbeat()
        self.assertNotIn(self.name, host.state.managed_sessions())
        self.assertIsNone(host.state.get_inflight("launch"))
        self.assertEqual(host.state.completed_result("launch")["error_kind"], "reclaimed")

    def test_launch_probe_after_higher_gen_holds_without_proof(self):
        cmd, later = self._cold_launch(batch=True)
        self.assertEqual((cmd["control_gen"], later["control_gen"]), (2, 3))
        oid = cmd["op_id"]
        missing = dict(guard_missing=True, instance_id=cmd["payload"]["instance_id"], vm_launch_op_id=oid)
        with mock.patch.object(CR, "exec_remote", side_effect=[
                CR.ProbeError("启动回包中断"), missing, dict(guard_version=1, guard_pid=55, pid=56)]) as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["error_kind"], "probe_error")
            self.assertTrue(self.daemon.state.get_inflight(oid))
            self.assertTrue(self.daemon.handle_command(later)["ok"])
            self.assertEqual(self.daemon.state.control_gen(), 3)
            AG._PROV_HUBS.clear()
            probe = self._poll_launch()
            self.assertEqual(probe["op_id"], oid)
            self.assertTrue(probe["payload"]["probe_only"])
            self.assertNotIn("agent_token", probe["payload"])
            self.assertEqual(self.daemon.handle_command(probe)["error_kind"], "lost")
            self.assertGreater(probe["control_gen"], 3)
            self.assertEqual(self.daemon.state.control_gen(), probe["control_gen"])
            self._assert_still_reserved(cmd)
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+5)["commands"])
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["launch_detached", "guard_status"])
        self.assertFalse(self._launch_card()["process_started"])

    def test_launch_probe_recovers_live_without_second_start(self):
        cmd = self._cold_launch()
        pl = cmd["payload"]
        status = dict(guard_version=1, instance_id=pl["instance_id"], vm_launch_op_id=cmd["op_id"],
                      agent_pid=42, agent_starttime=123)
        fault = CR.ProbeError("colab exec 退出码 7，操作超时 LABMON_AGENT_TOKEN=" + pl["agent_token"])
        with mock.patch.object(CR, "exec_remote", side_effect=[fault, status, {"alive": True}]) as remote, \
                mock.patch.object(CH, "_host_log") as log:
            ack = self.daemon.handle_command(cmd)
            error = self._launch_card()["last_probe_error"]
            self.assertIn("colab exec 退出码 7", error)
            self.assertIn("超时", error)
            self.assertIn(error, str(log.call_args_list))
            self.assertNotIn(pl["agent_token"], str(log.call_args_list) + str(ack) + error)
            self.assertNotIn("LABMON_AGENT_TOKEN", str(log.call_args_list) + str(ack) + error)
            follow = self._poll_launch()
            self.assertNotIn("agent_token", follow["payload"])
            self.assertTrue(self.daemon.handle_command(follow)["ok"])
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["launch_detached", "guard_status", "launch_check"])
        self.assertTrue(self._launch_card()["process_started"])
        EP.sync_agent_state(pl["host_id"], status={"running": [{"name": "train", "project": pl["project"]}]},
                            instance_id=pl["instance_id"], t=self.now)
        self.assertEqual(self._launch_card()["state"], "busy")

    def test_launch_missing_guard_never_restarts(self):
        cmd = self._cold_launch()
        missing = dict(guard_missing=True, instance_id=cmd["payload"]["instance_id"], vm_launch_op_id=cmd["op_id"])
        started = dict(guard_version=1, guard_pid=55, pid=56)
        with mock.patch.object(CR, "exec_remote", side_effect=[
                CR.ProbeError("远端输出缺少结果标记"), CR.ProbeError("瞬断"), missing, started]) as remote:
            self.daemon.handle_command(cmd)
            self.assertIn("缺少结果标记", self._launch_card()["last_probe_error"])
            self.assertEqual(self.daemon.handle_command(self._poll_launch())["status"], "probe_error")
            self.assertTrue(self.daemon.state.get_inflight(cmd["op_id"]))
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+14)["commands"])
            self.assertEqual(self.daemon.handle_command(self._poll_launch(15))["error_kind"], "lost")
            self.assertIsNone(self.daemon.state.get_inflight(cmd["op_id"]))
            self.assertEqual(self.daemon.handle_command(cmd)["error_kind"], "lost")
            with mock.patch.object(EP, "register_agent", side_effect=AssertionError("禁止重签")):
                self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+5)["commands"])
            self._assert_still_reserved(cmd)
            self.assertEqual(self._launch_card()["launch_retry"], 0)
            self.assertEqual([c.args[2] for c in remote.call_args_list],
                             ["launch_detached", "guard_status", "guard_status"])

    def test_bare_lost_never_registers_twice(self):
        with mock.patch.object(EP, "log_events") as log:
            cmd = self._web_launch()
            detail = self._launch_reply(cmd, "lost", launch_probe_seq=1)
            self.assertEqual(detail["action"], "held")
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+10)["commands"])
        self.assertEqual(len([e for call in log.call_args_list for e in call.args[0] if e["kind"] == "host_up"]), 1)
        self._assert_still_reserved(cmd)

    def test_launch_before_exec_bounded_retry(self):
        cmd = self._cold_launch()
        fault = CR.ProbeError("colab upload 操作超时", "timeout", before_exec=True)
        with mock.patch.object(CR, "exec_remote", side_effect=fault) as remote:
            self.assertTrue(self.daemon.handle_command(cmd)["retryable"])
            self.assertTrue(self.daemon.state.completed_result(cmd["op_id"])["retryable"])
            self.assertIsNone(self.daemon.state.get_inflight(cmd["op_id"]))
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now+4)["commands"])
            for retry in (1, 2):
                follow = self._poll_launch()
                self.assertEqual(follow["payload"]["launch_retry"], retry)
                self.assertTrue(self.daemon.handle_command(follow)["retryable"])
                self.assertIsNone(self.daemon.state.get_inflight(cmd["op_id"]))
            self.assertEqual(remote.call_count, 3)
        self.assertIn("colab upload", self._launch_card()["last_probe_error"])
        self.assertEqual(self._launch_card()["state"], "reconcile_hold")
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])

    def _timed_out_launch(self):
        cmd = self._cold_launch()
        ack = dict(op="launch_worker", op_id=cmd["op_id"], ok=True, session_name=self.name,
                   instance_id=cmd["payload"]["instance_id"])
        self.assertTrue(CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]["awaiting_online"])
        self.now = self._launch_card()["launch_deadline"]
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        grab = CLP.get_pool(self.pid)["provider_state"]["grab"]
        card = grab["warm_cards"][self.name]
        self.assertEqual((card["state"], card["hold_from"]), ("reconcile_hold", "launch_timeout"))
        self.assertEqual([task["status"] for task in grab["tasks"]], ["done"])
        self.assertFalse(grab["pending_outbox"])
        self.assertFalse(json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])
        self.assertFalse(grab["lease_frozen"])
        return card, ack

    def _billing_tick(self, advance=0):
        self.now += advance
        self.daemon.send_heartbeat()
        return CLP.colab_provider_health_tick(t=self.now)["notices"]

    def _billing_keys(self):
        return CLP.get_pool(self.pid)["provider_state"]["grab"]["supply"].get("launch_alerts", [])

    def test_launch_billing_timeout_dedup_offline_and_late_sync(self):
        card, _ = self._timed_out_launch()
        notify = self.enterContext(mock.patch("labmon.service.notify"))
        self.assertEqual(self._billing_tick(890), 0)
        with mock.patch.object(LS, "primary", return_value=False):
            self.assertEqual(CLP.colab_provider_health_tick(t=self.now + 10)["notices"], 0)
        self.assertFalse(self._billing_keys())
        self.assertEqual(self._billing_tick(10), 1)
        msg = notify.call_args.args[0][0]
        for part in (card["accel"], self.name, "15 分钟", "launch_timeout", "不要反复重启守护",
                     "先核实远端无运行进程和待存结果，再决定停机释卡"):
            self.assertIn(part, msg)
        self.assertEqual(notify.call_args.kwargs["to"], [self.owner.name])
        keys = [[card["instance_id"], card["launch_op_id"]]]
        self.assertEqual(self._billing_keys(), keys)
        DB.close_all(DB.db_path())
        AG._PROV_HUBS.clear()
        self.assertEqual(self._billing_tick(), 0)
        notify.assert_called_once()
        self.now += 1000
        CLP.colab_provider_health_tick(t=self.now)
        self.assertEqual(self._billing_keys(), keys)
        self.assertEqual(self._billing_tick(), 0)
        notify.reset_mock()
        CLP.on_ephemeral_agent_synced(self._late_sync(card), t=self.now + 2)
        self.assertEqual(self._billing_tick(3), 0)
        self.assertFalse(self._billing_keys())
        self.assertEqual(self._billing_tick(), 0)
        notify.assert_not_called()

    def test_launch_billing_probe_views_and_new_operation(self):
        cmd = self._cold_launch()
        start = self.now
        self._launch_reply(cmd, "probe_error")
        next_at = self._launch_card()["launch_probe_next_at"]
        view, = CLP.overview_pools_for_user(self.owner, snap={"generated": self.now})
        self.assertEqual(view["warm_cards"][0]["launch_probe_next_at"], next_at)
        self.now = self._launch_card()["launch_deadline"] + 1
        self._launch_reply(cmd, "lost", launch_probe_seq=1)
        held = self.now
        self.now += 1200
        notify = self.enterContext(mock.patch("labmon.service.notify"))
        CLP.colab_provider_health_tick(t=self.now)
        self.assertFalse(self._billing_keys())
        self.assertIsNone(self._launch_card()["launch_hold_billing"])
        self.assertEqual(self._billing_tick(), 1)
        self.assertIn("lost", notify.call_args.args[0][0])
        self._change_launch(lambda c, g, v: v.update(launch_probe_pending={"internal": True}))
        view, = CLP.overview_pools_for_user(self.owner, snap={"generated": self.now})
        pool = CLP.get_pool(self.pid, for_viewer=self.owner)
        self.assertNotIn("launch_probe_pending", json.dumps(pool))
        self.assertNotIn("launch_alerts", json.dumps(pool))
        from tests.fixtures import join_colab_pool
        join_colab_pool(self.pid, "bob", who=self.owner, t=self.now)
        m_view = next(p for p in CLP.overview_pools_for_user(_ident("bob"), snap={"generated": self.now})
                      if p["pool_id"] == self.pid)
        self.assertNotIn("launch_hold_billing", json.dumps(m_view["warm_cards"]))
        for card in (view["warm_cards"][0], self._launch_card()):
            self.assertNotIn("launch_probe_pending", card)
            self.assertEqual(card["launch_probe_first_error_at"], start)
            self.assertEqual(card["launch_probe_first_error_code"], "probe_error")
            self.assertEqual(card["launch_probe_at"], held)
            self.assertEqual(card["launch_probe_count"], 2)
            self.assertEqual(card["launch_probe_code"], "lost")
            self.assertEqual(card["launch_probe_hold_at"], held)
            self.assertIs(card["launch_hold_billing"], True)
        self._change_launch(lambda c, g, v: v.update(launch_op_id="next"))
        self.assertEqual(self._billing_tick(), 1)
        self.assertEqual(self._billing_keys(), [[cmd["payload"]["instance_id"], "next"]])
        self.assertEqual(self._billing_tick(), 0)

    def test_launch_billing_missing_instance_closes_silently(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self._timed_out_launch()
        with mock.patch("labmon.service.notify") as notify:
            self.assertEqual(self._billing_tick(901), 1)
            self.live = [("manual", "other")]
            self.assertEqual(self._billing_tick(), 0)
            self.assertIsNone(self._launch_card()["launch_hold_billing"])
            self.assertTrue(self._billing_keys())
            self.assertEqual(self._billing_tick(), 0)
            self.assertFalse(CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"])
            self.assertFalse(self._billing_keys())
            notify.assert_called_once()

    def test_launch_billing_short_hold_recovers_silently(self):
        card, _ = self._timed_out_launch()
        with mock.patch("labmon.service.notify") as notify:
            self.assertEqual(self._billing_tick(60), 0)
            CLP.on_ephemeral_agent_synced(self._late_sync(card), t=self.now + 2)
            self.assertEqual(self._billing_tick(1000), 0)
            notify.assert_not_called()

    def _late_sync(self, card):
        return EP.sync_agent_state(card["host_id"], status={"running": [{"name": "train", "project": "proj-a"}]},
                                   instance_id=card["instance_id"], t=self.now + 2, defer_pool_sync=True)["_pool_sync_rec"]

    def test_lease_switch_holds_late_sync_after_launch_timeout(self):
        card, ack = self._timed_out_launch()
        pending = card["pending_job"]
        with mock.patch.object(LS, "ident", return_value="new-primary"):
            frozen = CLP.is_pool_lease_frozen(self.pid, t=self.now + 1)
            rec = self._late_sync(card)
            result = CLP.on_ephemeral_agent_synced(rec, t=self.now + 2)
            CLP.colab_grab_tick(self.pid, t=self.now + 3)
            reply = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now + 4)
            saved = CLP.get_pool(self.pid)["provider_state"]["grab"]
            self.assertTrue(frozen)
            self.assertTrue(saved["lease_frozen"])
            self.assertEqual(saved["lease_owner"], "new-primary")
            self.assertTrue(result["frozen_held"])
            self.assertIsNone(result["committed"])
            self.assertTrue(reply["detail"]["frozen_held"])
            self.assertEqual(saved["warm_cards"][self.name]["pending_job"], pending)
            self.assertEqual(DB.launching_job_ids(saved), {pending["job_id"]})
            self.assertEqual(CLP._launching_queue_counts(saved), {pending["queue_id"]: 1})
            with DB.colab_read_conn() as conn:
                self.assertEqual(CLP._occupied_pool_slots_in_conn(conn, self.pid, saved, self.now + 4), 1)
                row = conn.execute("SELECT status,current_attempt_id FROM colab_jobs WHERE job_id=?", (pending["job_id"],)).fetchone()
                self.assertEqual(tuple(row), ("queued", None))
                self.assertIsNone(conn.execute("SELECT 1 FROM colab_attempts WHERE attempt_id=?", (pending["attempt_id"],)).fetchone())
            CLP.update_colab_grab_settings(self.pid, {"unfreeze": True}, who=self.owner, t=self.now + 5)
            committed = CLP.on_ephemeral_agent_synced(rec, t=self.now + 6)["committed"]
            self.assertEqual(committed["attempt_id"], pending["attempt_id"])
            self.assertTrue(committed["launched"])

    def test_inspection_recovers_synced_launch_after_timeout(self):
        card, _ = self._timed_out_launch()
        self._late_sync(card)
        CLP.colab_grab_tick(self.pid, t=self.now + 3)
        self.assertEqual(self._launch_card()["state"], "busy")
        self.assertEqual(json.loads(EP._file(card["host_id"]).read_text())["attempt_id"], card["pending_job"]["attempt_id"])

    def test_late_registration_failure_preserves_held_lease(self):
        card, _ = self._timed_out_launch()
        CLP._rollback_launch_reservation(self.pid, self.name, card["host_id"], card["instance_id"], self.now + 1,
                                         reason="重投注册失败", launch_op_id=card["launch_op_id"])
        with DB.colab_read_conn() as conn:
            lease = conn.execute("SELECT state FROM colab_leases WHERE lease_id=?", (card["lease_id"],)).fetchone()
            self.assertEqual(lease[0], "active")
        result = CLP.on_ephemeral_agent_synced(self._late_sync(card), t=self.now + 2)
        self.assertEqual(result["committed"]["lease_id"], card["lease_id"])

    def test_late_launch_ack_requires_agent_sync_after_timeout(self):
        card, ack = self._timed_out_launch()
        reply = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now + 1)
        self.assertTrue(reply["detail"].get("awaiting_online"))
        self.assertEqual(self._launch_card()["state"], "reconcile_hold")
        self._late_sync(card)
        reply = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now + 3)
        self.assertTrue(reply["detail"]["launched"])
        self.assertEqual(reply["detail"]["attempt_id"], card["pending_job"]["attempt_id"])

    def test_launch_deadline_cancels_pending_probe(self):
        cmd = self._cold_launch()
        deadline = self._launch_card()["launch_deadline"]
        self.now = deadline - 1
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")):
            self.daemon.handle_command(cmd)
        self.now = deadline
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self._launch_card()["state"], "reconcile_hold")
        commands = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertNotIn("stop", [c["op"] for c in commands])
        self.assertNotIn("launch_worker", [c["op"] for c in commands])

    def test_probe_without_local_record_never_launches(self):
        cmd = self._manual_launch()
        cmd["payload"]["probe_only"] = True
        with mock.patch.object(CR, "exec_remote") as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["status"], "probe_error")
            self.assertIsNone(self.daemon.state.completed_result(cmd["op_id"]))
            remote.assert_not_called()

    def test_launch_retry_restores_outbox_after_write_failure(self):
        cmd = self._cold_launch()
        with mock.patch.object(AG, "_provider_write_outbox_snapshot", side_effect=OSError("合成写入失败")):
            with self.assertRaises(OSError):
                self._launch_reply(cmd, "probe_error", retryable=True, exec_state="not_sent", probe_stage="upload_env")
        first = self._launch_card()
        self.assertEqual(first["launch_retry"], 1)
        self.now += 2
        reply = self._launch_reply(cmd, "probe_error", retryable=True, exec_state="not_sent", probe_stage="upload_env")
        self.assertTrue(reply["idempotent_replay"])
        self.assertEqual(self._launch_card()["launch_probe_count"], first["launch_probe_count"])
        retry = self._poll_launch(3)
        self.assertEqual(retry["payload"]["launch_retry"], 1)
        self.assertIs(retry["payload"]["probe_only"], False)

    def test_expired_execution_retry_is_cancelled(self):
        cmd = self._cold_launch()
        deadline = self._launch_card()["launch_deadline"]
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("上传", before_exec=True)) as remote:
            self.daemon.handle_command(cmd)
        self.assertEqual(self._launch_card()["last_probe_error_at"], self.now)
        self.now = deadline
        self.daemon.send_heartbeat()
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("过期禁止重签")):
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            CLP.colab_grab_tick(self.pid, t=self.now)
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now + 60)["commands"])
        self.assertEqual(self._launch_card()["state"], "reconcile_hold")
        remote.assert_called_once()

    def test_interrupted_ack_keeps_probe_only_and_old_replays_are_inert(self):
        cmd = self._cold_launch()
        host = self.daemon
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")), \
                mock.patch.object(host.transport, "request", return_value=(503, {})):
            host.handle_command(cmd)
        _, ack = host.state.pending_ack_items()[0]
        self.now += 5
        host._flush_pending_acks()
        before = self._launch_card()
        self.now += 3
        replay = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertTrue(replay["detail"]["idempotent_replay"])
        self.assertEqual(self._launch_card()["launch_probe_count"], before["launch_probe_count"])
        self.assertTrue(self._poll_launch(2)["payload"]["probe_only"])
        self.now += 1
        self._launch_reply(cmd, "probe_error", launch_probe_seq=1)
        count = self._launch_card()["launch_probe_count"]
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertEqual(self._launch_card()["launch_probe_count"], count)
        self.assertTrue(self._poll_launch(15)["payload"]["probe_only"])

    def test_first_adoption_lost_reply(self):
        cmd = self._manual_launch()
        status = dict(guard_version=1, instance_id="vm", vm_launch_op_id="launch", agent_pid=42, agent_starttime=123)
        with mock.patch.object(CR, "exec_remote", side_effect=[CR.ProbeError("瞬断"), status, {"alive": True}]) as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["status"], "probe_error")
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            self.assertNotIn("manual", self.daemon.state.managed_sessions())
            self.now += 5  # 重启也遵守原复核退避。
            result, = self.daemon.reconcile_on_startup()["reconciled_ops"]
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["pid"], 42)
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["launch_detached", "guard_status", "launch_check"])
            self.assertEqual(remote.call_args.args[3]["starttime"], 123)
        info = self.daemon.state.managed_sessions()["manual"]
        self.assertTrue(info["adopted"])
        self.assertEqual((info["remote_pid"], info["launch_op_id"]), (42, "launch"))
        self.assertIsNone(self.daemon.state.get_inflight("launch"))

    def test_guard_cpu_requires_matching_session(self):
        payload = dict(self._manual_launch()["payload"], accel="CPU", is_cpu_only=True)
        for accel in ("CPU", "T4", None):
            live = [dict(name="manual", endpoint="ep", accel=accel)]
            with self.subTest(accel=accel), mock.patch.object(CH, "list_colab_sessions", return_value=(live, None, 0)), \
                    mock.patch.object(CR, "exec_remote", return_value={"error": "合成启动"}) as remote:
                self.daemon._exec_launch_worker("launch", payload)
                binding = remote.call_args.args[3]["guard"]
                self.assertEqual(binding["accel"], "CPU" if accel == "CPU" else None)
                self.assertIs(binding["is_cpu_only"], True)

    def test_manual_launch_requires_persisted_adoption(self):
        cmd = self._manual_launch(adopted=False)
        with mock.patch.object(CR, "exec_remote") as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["error_kind"], "forbidden")
            self.daemon.state.mark_inflight("old", dict(op="launch_worker", session_name="manual",
                                                       instance_id="vm", guard_version=1, remote_pid=42))
            retry = dict(self._manual_launch(), op_id="old")
            self.assertEqual(self.daemon.handle_command(retry)["status"], "probe_error")
            remote.assert_not_called()
        self.assertNotIn("manual", self.daemon.state.managed_sessions())

    def test_failed_adoption_does_not_grant_ownership(self):
        cmd = self._manual_launch()
        status = dict(guard_version=1, instance_id="vm", vm_launch_op_id="retry", agent_pid=42, agent_starttime=123)
        with mock.patch.object(CR, "exec_remote", side_effect=[{"error": "未启动"}, CR.ProbeError("瞬断"), status, {"alive": False}]):
            self.assertFalse(self.daemon.handle_command(cmd)["ok"])
            self.assertIsNone(self.daemon.state.get_inflight("launch"))
            self.assertNotIn("manual", self.daemon.state.managed_sessions())
            cmd["op_id"] = "retry"
            self.assertEqual(self.daemon.handle_command(cmd)["status"], "probe_error")
            self.assertEqual(self.daemon.handle_command(cmd)["status"], "probe_error")
            self.now += 5
            self.assertEqual(self.daemon.handle_command(cmd)["error_kind"], "lost")
        self.assertIsNone(self.daemon.state.get_inflight("retry"))
        self.assertNotIn("manual", self.daemon.state.managed_sessions())

    def test_stop_revokes_pending_adoption(self):
        cmd = self._manual_launch()
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")) as remote:
            self.assertEqual(self.daemon.handle_command(cmd)["status"], "probe_error")
            self.live = [("other", "ep2")]
            stop = dict(op_id="stop", op="stop", payload=dict(cmd["payload"], release_kind="manual"))
            self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            self.live.append(("manual", "replacement"))
            self.assertFalse(self.daemon.handle_command(cmd)["ok"])
            remote.assert_called_once()
        self.assertNotIn("manual", self.daemon.state.managed_sessions())

    def test_ambiguous_startup_preserves_inflight(self):
        for op in ("new", "stop", "launch_worker"):
            self.daemon.state.mark_inflight(op, dict(op=op, session_name=self.name))
        rec = self.daemon.reconcile_on_startup()
        self.assertFalse(rec["ok"])
        self.assertEqual([op["op"] for op in rec["reconciled_ops"]], ["new"])
        self.assertIn("new", self.daemon.state.pending_creates())
        self.assertEqual({op for op, _ in self.daemon.state.inflight_items()}, {"stop", "launch_worker"})
        self.assertFalse(self.calls)

    def test_server_checks_missing_and_inflight_independently(self):
        sessions = [dict(name=n, endpoint=e) for n, e in self.live]
        for i in range(4):
            if i == 1:
                _seed_created_card(self.pid, self.name)
            now = self.now + 90 * i
            body = dict(_sample(now), sessions=sessions, reconciled=True, inflight_ops=["pending"] if not i else [])
            reply = CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=now)
            self.assertFalse(reply["reconcile_accepted"])
            view = CLP.get_pool_host_view(self.pid, who=self.owner, t=now)
            self.assertTrue(view["provider"]["sessions_ambiguous"])
            if i:
                self.assertFalse(view["warm_cards"][0].get("missing_count"))

    def _managed_probe(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.live = [("?", "personal-a")]
        card = dict(managed=True, adopted=False, endpoint="personal-a", origin_op_id="new",
                    instance_id="vm", launch_op_id="launch", remote_pid=42)
        self.daemon.state.note_managed_session(self.name, card)
        return card

    def test_reclaimed_keepalive_recovers_endpoint_and_stops(self):
        self._managed_probe()
        state = self.daemon.state
        with mock.patch.object(CH, "list_colab_sessions", wraps=CH.list_colab_sessions) as query, \
                mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("丢名", "reclaimed")), \
                mock.patch.object(state, "drop_managed_session") as drop:
            ack, = self.daemon.keepalive_due_sessions()
            self.assertEqual((ack["status"], ack["error_kind"], ack["alive"]), ("probe_error", "probe_error", None))
            query.assert_called_once()
            drop.assert_not_called()
        card = state.managed_sessions()[self.name]
        self.assertTrue(card["managed"])
        self.assertFalse(card["adopted"])
        self.assertNotEqual(card.get("attach_by"), "endpoint")
        self.setup_web_runner(dict(alive=True))
        self.now += self.daemon.keepalive_s + 1
        self.assertEqual(self.daemon.keepalive_due_sessions()[0]["status"], "alive")
        self.live.append(("?", "other"))
        pending = dict(op="stop", op_id="stop", payload=dict(session_name=self.name, release_kind="manual"))
        self.assertFalse(self.daemon.handle_command(pending)["confirmed"])
        self.assertEqual(self.web_calls, ["exec"])
        self.live[-1] = ("outside", "other")
        stopped = self.daemon.handle_command(dict(op="stop", op_id="stop", payload=dict(session_name=self.name, release_kind="manual")))
        self.assertTrue(stopped["confirmed"])
        self.assertEqual(self.web_calls, ["exec", "stop"])
        self.assertEqual(self.live, [("outside", "other")])
        self.assertNotIn(self.name, state.managed_sessions())

    def test_reclaimed_keepalive_requires_complete_list(self):
        self._managed_probe()
        duplicate = [dict(name="?", endpoint="other")] * 2
        for result in (([], "瞬断", "transient"), (duplicate, None, ""), ([], None, "")):
            with self.subTest(result=result), mock.patch.object(CH, "list_colab_sessions", return_value=result) as query, \
                    mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("丢名", "reclaimed")):
                self.now += self.daemon.keepalive_s + 1
                ack, = self.daemon.keepalive_due_sessions()
                query.assert_called_once()
                missing = result == ([], None, "")
                self.assertEqual(ack["status"], "reclaimed" if missing else "probe_error")
                self.assertEqual(self.name in self.daemon.state.managed_sessions(), not missing)

    def test_keepalive_no_extra_query(self):
        self._managed_probe()
        with mock.patch.object(CH, "list_colab_sessions") as query, mock.patch.object(CR, "exec_remote", side_effect=[
                CR.ProbeError("HTTP 503", "transient"), CR.ProbeError("瞬断", "probe_error"), dict(alive=True)]):
            for status in ("probe_error", "probe_error", "alive"):
                self.now += self.daemon.keepalive_s + 1
                self.assertEqual(self.daemon.keepalive_due_sessions()[0]["status"], status)
            query.assert_not_called()

    def test_reclaimed_inflight_and_restart_recover_endpoint(self):
        rec = dict(self._managed_probe(), op="launch_worker", session_name=self.name)
        self.daemon.state.mark_inflight("launch", rec)
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("丢名", "reclaimed")), \
                mock.patch.object(CH, "list_colab_sessions", wraps=CH.list_colab_sessions) as query:
            ack, done, keep = self.daemon._probe_inflight_launch_worker("launch", rec)
            self.assertEqual((ack["error_kind"], done, keep), ("probe_error", False, True))
            query.assert_called_once()
        self.daemon._recovered_endpoints.clear()
        self.setup_web_runner(dict(alive=True))
        with mock.patch.object(CH, "list_colab_sessions", wraps=CH.list_colab_sessions) as query:
            reply, = self.daemon.reconcile_on_startup()["reconciled_ops"]
            self.assertTrue(reply["ok"])
            query.assert_called_once()
        self.assertEqual(self.web_calls, ["exec"])

    def test_managed_endpoint_key_requires_unique_identity(self):
        from labmon.colab_pool.model import session_key
        card = self._managed_probe()
        item = dict(name="?", endpoint=card["endpoint"])
        cards = {self.name: card}
        self.assertEqual(session_key(item, cards), self.name)
        self.assertEqual(CLP._sessions_snapshot_trustworthy(True, [item], grab=dict(warm_cards=cards), inflight=True), (True, None))
        self.assertEqual(session_key(dict(item, name="different"), cards), "different")
        self.assertEqual(session_key(dict(item, endpoint="other"), cards), "?")
        cards[self.name + "-other"] = dict(card)
        self.assertEqual(session_key(item, cards), "?")
        self.assertFalse(CLP._sessions_snapshot_trustworthy(True, [item], grab=dict(warm_cards=cards))[0])

    def test_launch_reclaimed_conflicts_with_live_snapshot(self):
        cmd = self._cold_launch()
        self.live = [("?", "managed")]
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])
        oid = cmd["op_id"]
        body = dict(op="launch_worker", op_id=oid, ok=False, session_name=self.name,
                    instance_id=cmd["payload"]["instance_id"], error_kind="reclaimed")
        ack = CLP.handle_provider_ack(self.pid, body, provider_id="p1", t=self.now)
        self.assertEqual(ack["detail"]["action"], "probe_retry")
        self.assertEqual(ack["detail"]["status"], "probe_error")
        self.assertIn(oid, json.loads(AG._provider_outbox_file(self.pid).read_text())["items"])
        AG._PROV_HUBS.clear()
        probe = self._poll_launch()
        self.assertEqual(probe["op_id"], oid)
        self.assertTrue(probe["payload"]["probe_only"])
        self.assertEqual(probe["payload"]["launch_retry"], 0)
        self.assertNotIn("agent_token", probe["payload"])
        card = CLP.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"][self.name]
        self.assertEqual((card["state"], card["last_probe_error"]), ("launching", "probe_error"))
        self.assertIsNotNone(AG.token_info(card["host_id"]))
        self.daemon.state.mark_completed(oid, body, now=self.now)
        with mock.patch.object(CR, "exec_remote") as remote:
            fresh = self.daemon.handle_command(probe)
            self.assertEqual((fresh["error_kind"], fresh["launch_probe_seq"]), ("probe_error", 1))
            self.assertEqual(self._launch_card()["launch_probe_code"], "probe_error")
            self.assertEqual(self.daemon.state.completed_result(oid)["error_kind"], "reclaimed")
            remote.assert_not_called()

    def test_local_renamed_or_replaced_card(self):
        self.live.append(("?", "managed"))
        self.daemon.state.note_managed_session(self.name, dict(endpoint="managed", origin_op_id="new"))
        self.assertFalse(self.daemon.reconcile_on_startup()["ok"])
        self.live[-1] = (self.name, "replacement")
        self.assertFalse(self.daemon.reconcile_on_startup()["ok"])
        self.assertFalse(self.calls)

    def test_stop_cannot_confirm_if_endpoint_becomes_unnamed(self):
        def runner(argv, timeout, stdin):
            return 0, "[?] managed | Hardware: T4" if argv[1] == "sessions" else "", ""
        res = CH.stop_colab_session(runner, "colab", self.name, expected_endpoint="managed", wait=lambda _: None)
        self.assertFalse(res["confirmed"])

    def test_startup_query_failure_reports_safe_reason(self):
        with mock.patch.object(CH, "list_colab_sessions", return_value=([], "ProxyError synthetic-detail", "transient")):
            self.assertFalse(self.daemon.reconcile_on_startup()["ok"])
        status = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertEqual(status["provider_status"], "reconciling")
        self.assertIn("ProxyError", status["provider"]["sessions_error"])
        self.assertNotIn("synthetic-detail", status["provider"]["sessions_error"])

    def test_bad_identities(self):
        for key in ("endpoint", "name", "instance_id"):
            sessions = [dict(name=n, endpoint=e) for n, e in self.live]
            for i, item in enumerate(sessions):
                item.update(name=f"manual-{i}")
                item[key] = "duplicate"
            self.assertFalse(CLP._sessions_snapshot_trustworthy(True, sessions)[0])
        self.assertFalse(CLP._sessions_snapshot_trustworthy(True, [dict(name="?")])[0])

    def _guarded_stop(self):
        self.live = [(self.name, "managed")]
        self.daemon.state.note_managed_session(self.name, dict(origin_op_id="create", endpoint="managed"))
        payload = dict(session_name=self.name, endpoint="managed", instance_id="instance", host_id="host",
                       guard_version=1, lease_id="lease", lease_gen=7, attempt_id="last")
        status = dict(payload, vm_launch_op_id="physical", compute_state="ended", result_state="confirmed")
        return dict(op_id="release", op="stop", payload=dict(payload, release_kind="manual")), status

    def test_cancel_claim_requires_vm_confirmation(self):
        stop, status = self._guarded_stop()
        d = self.daemon
        d.reconciled = True
        self.live.append(("personal", "other"))
        local = dict(launch_op_id="physical", instance_id="instance", host_id="host", guard_version=1, recovery_keep="last")
        d.state.note_managed_session(self.name, local)
        request = dict(status, generation=2, cancel_probe_id="check", execution_gen=6, reset_gen=7)
        stop["payload"].update(vm_launch_op_id="physical", cancel_identity=request)
        status.update(cancel_identity=request, recovery_cancel_protocol=1, recovery_keep=True, lease_gen=6)
        for bad in (dict(recovery_cancel_protocol=0), dict(cancel_identity={}), dict(lease_gen=8)):
            with mock.patch.object(d, "_vm_status", return_value=dict(status, **bad)):
                self.assertEqual(d._verified_stop(self.name, stop["payload"])["error_kind"], "stop_lease")
        with mock.patch.object(d, "_vm_status", side_effect=[status, dict(status, release_claimed=True)]) as remote:
            self.assertFalse(d._verified_stop(self.name, stop["payload"])["ok"])
            self.assertEqual(remote.call_args.kwargs["cancel_identity"], request)
        self.assertFalse(self.calls)
        self.assertTrue(d.state.managed_sessions()[self.name]["recovery_keep"])
        claimed = dict(status, recovery_keep=False, release_claimed=True)
        with mock.patch.object(d, "_vm_status", side_effect=[status, claimed]):
            self.assertTrue(d._verified_stop(self.name, stop["payload"])["confirmed"])
        self.assertFalse(d.state.managed_sessions()[self.name]["recovery_keep"])
        self.assertEqual([call[1] for call in self.calls], ["stop"])

    def test_recovery_checks_endpoint_and_blocks_stop_after_restart(self):
        stop, status = self._guarded_stop()
        self.daemon.reconciled = True
        self.daemon.state.note_managed_session(self.name, dict(launch_op_id="physical", instance_id="instance", host_id="host"))
        job = dict.fromkeys(CH.RECOVERY_REQUEST, "demo")
        job.update(status, phase="probe_pending", pool_id=self.pid, origin_op_id="create")
        with mock.patch.object(CR, "exec_recovery", return_value=job) as launch:
            self.daemon._recover_agent(dict(job, endpoint="wrong"), self.daemon.recovery.generation)
            launch.assert_not_called()
            self.daemon._recover_agent(job, self.daemon.recovery.generation)
            launch.assert_called_once()
        self.assertEqual(len(self.daemon._recovery_report()["recovery_receipts"]), 1)
        self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
        self.assertFalse(self.daemon.handle_command(stop).get("confirmed"))
        self.assertFalse(self.calls)
        watch = self.daemon.watchdog
        watch.observe_board(ok=False, mono=0)
        watch.observe_google(ok=True, mono=watch.threshold)
        status.update(control_age_s=watch.threshold, recovery_keep=True)
        self.assertEqual(watch.decide(status, now=watch.threshold), "hold")

    def test_stop_after_missing_launch_reply_and_hot_reuse(self):
        stop, status = self._guarded_stop()
        launch = dict(op_id="physical", op="launch_worker",
                      payload=dict(stop["payload"], project="proj-a", agent_token="fake", attempt_id="first", lease_gen=1))
        with mock.patch.object(CR, "exec_remote", side_effect=[CR.ProbeError("瞬断"), status,
                                                             dict(status, release_claimed=True)]) as remote:
            self.assertEqual(self.daemon.handle_command(launch)["status"], "probe_error")
            self.assertNotIn("guard_version", self.daemon.state.managed_sessions()[self.name])
            self.daemon.state = CH.ProviderLocalState(self.tmp / "host.json", self.pid)
            self.live.append(("personal", "other"))
            self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
            self.assertEqual([c.args[2] for c in remote.call_args_list], ["launch_detached", "guard_status", "guard_status"])
            claim = remote.call_args.args[3]
            self.assertEqual((claim["vm_launch_op_id"], claim["lease_gen"], claim["attempt_id"]), ("physical", 7, "last"))
            self.assertTrue(claim["claim"])
        self.assertEqual([a[1] for a in self.calls], ["stop"])
        self.assertNotIn(self.name, self.daemon.state.managed_sessions())
        self.assertIsNone(self.daemon.state.get_inflight("physical"))

    def test_guard_repair_and_stop_refusals(self):
        stop, status = self._guarded_stop()
        self.daemon.state.note_managed_session(self.name, dict(launch_op_id="physical", instance_id="instance"))
        failures = []
        for i, replies in enumerate(([dict(status, lease_gen=6)], [dict(status, instance_id="other")],
                                     [status, dict(status, release_claimed=False)], [status, dict(status, lease_gen=8, release_claimed=True)])):
            with mock.patch.object(CR, "exec_remote", side_effect=replies):
                ack = self.daemon.handle_command(dict(stop, op_id=f"release-{i}"))
                self.assertFalse(ack["confirmed"])
                failures.append(ack["error"])
                if i < 2:
                    self.assertNotIn("guard_version", self.daemon.state.managed_sessions()[self.name])
        self.assertEqual(len(set(failures)), 4)
        local = CH.ProviderLocalState(self.tmp / "host.json", self.pid).managed_sessions()[self.name]
        self.assertEqual((local["guard_version"], local["lease_gen"]), (1, 7))
        self.assertFalse(self.calls)

    def test_stop_reclaimed_requires_fresh_list(self):
        stop, status = self._guarded_stop()
        stop["payload"]["vm_launch_op_id"] = "physical"
        def reclaimed(*args, **kwargs):
            self.live = [("personal", "other")]
            raise CR.ProbeError("隐藏", kind="reclaimed")
        with mock.patch.object(CR, "exec_remote", side_effect=reclaimed):
            self.assertTrue(self.daemon.handle_command(stop)["confirmed"])
        self.assertFalse(self.calls)

    def test_reconcile_single_session_failover(self):
        self.live = [(self.name, "managed")]
        d = self.daemon
        d.reconciled = True
        d._observe_board(0, False)
        d._observe_board(200, True)
        self.assertFalse(d.reconciled)

        def request(base, method, path, body, timeout):
            if base == "https://a.invalid":
                return 503, {}
            return self.request(base, method, path, body, timeout)

        d.transport = CH.BoardTransport(["https://a.invalid", "https://b.invalid"], "fake", requester=request)
        d.transport.on_result = d._observe_board
        before = d.recovery.generation
        result = d.reconcile_on_startup()
        body, reply = self.beats[-1]
        self.assertTrue(reply["reconcile_accepted"])
        self.assertEqual(len(body["sessions"]), 1)
        self.assertTrue(result["ok"])
        self.assertEqual(d.recovery.generation, before)
        self.assertFalse(d.recovery.pending.is_set())

    def test_heartbeat_repairs_only_confirmed_physical_launch(self):
        from labmon.colab_pool import leases
        d = self.daemon
        self.live = []
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=self.now)
        cmd, = CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"]
        self.name = cmd["session_name"]
        d.reconciled = True
        self.assertTrue(d.handle_command(dict(op_id=cmd["op_id"], op="new", payload=cmd))["ok"])
        launch, = [c for c in AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"] if c["op"] == "launch_worker"]
        pl = launch["payload"]
        with mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("瞬断")):
            self.assertEqual(d.handle_command(launch)["status"], "probe_error")
        self.assertFalse(d.send_heartbeat()[1]["guard_bindings"])
        EP.sync_agent_state(pl["host_id"], status={"running": [{"name": pl["job_name"], "project": pl["project"]}]},
                            instance_id=pl["instance_id"], t=self.now)
        lease = {k: pl[k] for k in ("instance_id", "attempt_id", "lease_id", "lease_gen", "guard_version")}
        lease.update(pool_id=self.pid, warm_state="busy", stage="running", guard_state="active")
        leases._reconcile_pool_lease_sync(self.pid, pl["host_id"], pl["instance_id"], {"pool_lease": lease}, self.now)
        _, response = d.send_heartbeat()
        binding, = response["guard_bindings"]
        info = d.state.managed_sessions()[self.name]
        self.assertEqual((info["guard_version"], info["launch_op_id"], info["instance_id"]), (1, launch["op_id"], pl["instance_id"]))
        self.assertIsNone(d.state.get_inflight(launch["op_id"]))
        self.assertTrue(d.state.completed_result(launch["op_id"])["ok"])
        d.state.drop_managed_session(self.name)
        d._restore_guard_bindings([binding], self.beats[-1][0]["sessions"])
        self.assertNotIn(self.name, d.state.managed_sessions())

    def test_reconcile_does_not_bypass_pending_stale_or_ambiguous(self):
        self.live = [(self.name, "managed")]
        d = self.daemon
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for flag in ("stale_sample", "duplicate_sample", "reconcile_accepted"):
            reply = dict(ok=True, **{flag: flag != "reconcile_accepted"})
            with mock.patch.object(d, "send_heartbeat", return_value=(200, reply)):
                self.assertFalse(d.reconcile_on_startup()["ok"])
        d.state.queue_pending_ack("ping", dict(op_id="ping", op="ping", ok=True), now=self.now)
        with mock.patch.object(d, "_flush_pending_acks", return_value=0):
            self.assertFalse(d.reconcile_on_startup()["ok"])
            self.assertTrue(self.beats[-1][1]["reconcile_accepted"])
        self.assertTrue(d.reconcile_on_startup()["ok"])
        self.assertFalse(d.state.pending_ack_items())
        _seed_created_card(self.pid, self.name)
        self.live = [("?", "managed")]
        self.assertFalse(d.reconcile_on_startup()["ok"])
        self.assertFalse(self.beats[-1][0]["sessions_ambiguous"])
        self.assertFalse(self.beats[-1][1]["reconcile_accepted"])
        self.live = [(self.name, "managed")]
        self.assertTrue(d.reconcile_on_startup()["ok"])

    def test_dead_guard_process_needs_real_lease_and_empty_worker(self):
        import os
        import sys
        from labmon import colab_vm_guard as guard, labmon_agent
        if os.name != "posix":
            self.skipTest("看门狗使用文件锁")
        stop, state = self._guarded_stop()
        stop["payload"]["vm_launch_op_id"] = "physical"
        self.live.append(("personal", "other"))
        root = self.tmp / "vm"
        worker = root / "hosts" / "host"
        worker.mkdir(parents=True)
        state.update(worker_home=str(root), ckpt_dir=str(root / "ckpt"), idle_release_s=60, cleaned=True)
        guard.publish_guard_state(root, state)
        def remote(_runner, _bin, entry, args, **kwargs):
            self.assertEqual(entry, "guard_status")
            return CH.LE.guard_status(args)
        self.enterContext(mock.patch.dict(sys.modules, labmon_agent=labmon_agent))
        self.enterContext(mock.patch.object(CH.LE, "_guard_script", return_value=str(root / "guard.py")))
        self.enterContext(mock.patch.object(CR, "exec_remote", side_effect=remote))
        (root / "guard.py").write_bytes(CR.guard_script_bytes())
        write_atomic(worker / "status.json", '{"running":[{"attempt_id":"other"}]}')
        self.assertEqual(self.daemon.handle_command(stop)["error_kind"], "stop_claim")
        self.assertFalse(self.calls)
        write_atomic(worker / "status.json", '{"running":[]}')
        self.assertTrue(self.daemon.handle_command(dict(stop, op_id="retry"))["confirmed"])
        self.assertTrue(guard.read_guard_state(root)["release_claimed"])
        self.assertEqual([a[1] for a in self.calls], ["stop"])

    def test_preflight_and_probe_failure_keep_guard_closed(self):
        stop, status = self._guarded_stop()
        d = self.daemon
        stop["payload"].update(vm_launch_op_id="physical")
        with mock.patch.object(CR, "exec_remote") as remote:
            self.live = [(self.name, "new-endpoint")]
            self.assertEqual(d.handle_command(stop)["error_kind"], "stop_endpoint")
            self.live = [(self.name, "managed")]
            self.assertEqual(d._verified_stop(self.name, dict(stop["payload"], pool_id="colab:other"))["error_kind"], "forbidden")
            remote.assert_not_called()
            remote.side_effect = [status]
            self.assertEqual(d._verified_stop(self.name, dict(stop["payload"], lease_id=None))["error_kind"], "stop_lease")
            for reply, kind in ((CR.ProbeError("隐藏"), "stop_guard"), (CR.ProbeError("隐藏", "reclaimed"), "stop_unconfirmed"),
                                (dict(status, guard_version=0), "stop_guard_version")):
                remote.side_effect = [reply]
                result = d._verified_stop(self.name, stop["payload"])
                self.assertEqual(result["error_kind"], kind)
                self.assertNotIn("隐藏", str(result))
                self.assertFalse(result["confirmed"])
        self.assertNotIn("guard_version", d.state.managed_sessions()[self.name])
        self.assertFalse(self.calls)

    def test_recovery_during_sampling_invalidates_only_that_round(self):
        d = self.daemon
        self.live = [(self.name, "managed")]
        d.reconciled = True
        d._observe_board(503, False)
        d._observe_board(200, True)
        self.assertFalse(d.reconciled)
        def moved(*args):
            d.recovery.request_recovery("网络接口变化")
            return self.runner(*args)
        with mock.patch.object(d, "runner", side_effect=moved):
            self.assertFalse(d.reconcile_on_startup()["ok"])
        self.assertTrue(self.beats[-1][1]["reconcile_accepted"])
        d._observe_board(503, False)
        self.assertTrue(d.reconcile_on_startup()["ok"])
        self.assertFalse(d.recovery.pending.is_set())

    def test_reconcile_list_404_pauses_before_alert(self):
        d = self.daemon
        self.assertTrue(d.reconcile_on_startup()["ok"])
        with mock.patch.object(d, "runner", return_value=(1, "", "HTTP 404 session not found")):
            for expected in ("online", "reconciling"):
                self.assertEqual(d.reconcile_on_startup()["error_kind"], "transient")
                view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
                self.assertFalse(view["provider_online"])
                self.assertEqual(view["provider_status"], expected)
                self.assertEqual(view["provider"]["sessions_error"], "连接抖动 · 404")
        self.assertTrue(d.reconcile_on_startup()["ok"])


class ColabReleaseOfflineSyncTest(MediumTest):
    """Issue #1515：供给侧确认停机/回收/消失后，即时退役在线临时 Agent 并放行归档与项目视图。"""

    def _spawn_online_card(self, sname: str, *, t: float = T0) -> tuple[str, U.Ident, str, str, str]:
        pid, alice, _ = _seed_pool_env(self)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "j1 | python train.py", alice, t=t)
        _seed_created_card(pid, sname, t=t)
        _heartbeat_and_tick(
            pid,
            {"reconciled": True, "sessions_ok": True, "sample_id": "s-1", "sample_seq": 1, "observed_at": t + 5,
             "sessions": [{"name": sname, "endpoint": "e1", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=t + 5,
        )
        p1 = _poll_and_sync_online(pid, t + 6)[0]
        return pid, alice, p1["payload"]["host_id"], p1["payload"]["instance_id"], p1["payload"]["attempt_id"]

    def _archive_snaps(self, t: float) -> tuple[dict, dict]:
        psnap = {"generated": t, "lanes": [{"unfinished": 0}], "no_work_since": t - 10}
        glob = {"generated": t, "hosts": []}
        return psnap, glob

    def test_provider_stop_ack_retires_online_agent_and_unblocks_archive(self) -> None:
        from labmon import fleetops as FO
        pid, alice, hid, iid, aid = self._spawn_online_card("labmon-pool-alice-rel1")
        wakes: list[int] = []
        FO.set_wake_hook(lambda: wakes.append(1))
        self.addCleanup(lambda: FO.clear_wake_hook())
        # 仅距最后一次心跳 3 秒（远未到 ttl_s=180s），且未同步 managed_release/closing
        t_hb = T0 + 10
        EP.sync_agent_state(hid, status={"running": [{"name": "j1", "attempt_id": aid, "project": "proj-a", "t0": T0 + 6}]}, instance_id=iid, t=t_hb)
        AG.sync(hid, {"status": {"running": []}, "clock": int(t_hb)}, instance_id=iid, t=t_hb)
        psnap, glob = self._archive_snaps(t_hb + 3)
        self.assertIn("还有在线临时主机", PJ.archive_block("proj-a", psnap, glob, t=t_hb + 3) or "")
        # 进入 releasing（模拟空闲释放 idle_release_s 或手动释卡）并由供给侧确认 stop
        with DB.colab_write_tx("置热卡为 releasing") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-rel1"].update(state="releasing", stop_op_id="stop-rel-1")
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        CLP.handle_provider_ack(
            pid, {"op_id": "stop-rel-1", "op": "stop", "ok": True, "confirmed": True,
                  "session_name": "labmon-pool-alice-rel1", "host_id": hid, "instance_id": iid},
            provider_id="p1", t=t_hb + 3,
        )
        t_chk = t_hb + 3
        rec = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertEqual((rec["state"], rec["released"], rec["closing"]), ("down", True, True))
        self.assertFalse(any(j.get("status") == "running" for j in rec.get("jobs") or []))
        self.assertIsNone(AG.token_info(hid))
        self.assertFalse(AG._state_file(hid).exists())
        self.assertEqual(EP.online_for_project("proj-a", t_chk), [])
        self.assertIsNone(PJ.archive_block("proj-a", psnap, glob, t=t_chk))
        ov_hosts, ov_ended = EP.overview_hosts([], {}, {}, t_chk)
        self.assertFalse(any(h["id"] == hid for h in ov_hosts))
        self.assertTrue(any(e["id"] == hid and e["released"] for e in ov_ended))
        with mock.patch.object(CLP.util, "now", return_value=t_chk):
            pool_v = CLP.overview_pools_for_user(alice)[0]
        self.assertEqual((pool_v["warm_cards"], pool_v["manual_online"]), ([], []))
        self.assertTrue(wakes)
        # 迟到的旧实例心跳不得复活已释放实例
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.sync_agent_state(hid, status={"running": []}, instance_id=iid, t=t_chk + 1)
        self.assertEqual(cm.exception.code, 409)

    def test_keepalive_reclaimed_does_not_retire_live_endpoint(self):
        from labmon.colab_pool import grab
        name = "labmon-pool-alice-demo"
        pid, _, hid, iid, aid = self._spawn_online_card(name)
        card = CLP.get_pool(pid)["provider_state"]["grab"]["warm_cards"][name]
        body = dict(status="reclaimed", session_name=name, instance_id=iid, attempt_id=aid,
                    launch_op_id=card.get("vm_launch_op_id") or card["launch_op_id"])
        with DB.colab_read_conn() as conn:
            before = tuple(conn.execute("SELECT * FROM colab_attempts WHERE attempt_id=?", (aid,)).fetchone())
        ack = grab._handle_keepalive_ack(pid, "lost", body, T0 + 9)
        with DB.colab_read_conn() as conn:
            self.assertEqual(tuple(conn.execute("SELECT * FROM colab_attempts WHERE attempt_id=?", (aid,)).fetchone()), before)
        self.assertEqual((ack["status"], ack["alive"]), ("probe_error", None))
        kept = CLP.get_pool(pid)["provider_state"]["grab"]["warm_cards"][name]
        self.assertEqual((kept["state"], kept["attempt_id"], kept["last_probe_error"]), (card["state"], aid, "probe_error"))
        self.assertFalse(json.loads(EP._file(hid).read_text()).get("released"))
        self.assertIsNotNone(AG.token_info(hid))

    def test_reclaimed_and_missing_session_retire_online_agent_immediately(self) -> None:
        pid, _alice, hid, iid, _aid = self._spawn_online_card("labmon-pool-alice-rel2")
        with DB.colab_write_tx("读取卡身份") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            card = ps["grab"]["warm_cards"]["labmon-pool-alice-rel2"]
            lop, cur_aid = card.get("vm_launch_op_id") or card.get("launch_op_id"), card.get("attempt_id")
        # 单次空快照尚不足以退役，保活再确认 reclaimed 后立即退役。
        AG.provider_record_heartbeat(pid, dict(_sample(T0 + 8), reconciled=True, sessions=[]), provider_id="p1", t=T0 + 8)
        self.assertTrue(EP.online_for_project("proj-a", T0 + 8))
        CLP.handle_provider_ack(
            pid, {"op_id": "ka-rec-1", "op": "keepalive", "status": "reclaimed",
                  "session_name": "labmon-pool-alice-rel2", "instance_id": iid,
                  "launch_op_id": lop, "attempt_id": cur_aid},
            provider_id="p1", t=T0 + 9,
        )
        rec = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertEqual((rec["state"], rec["released"], rec["closing"]), ("down", True, True))
        self.assertEqual(EP.online_for_project("proj-a", T0 + 9), [])
        # 第二张热卡：在供给侧 sessions 列表消失满 2 次后立刻退役
        CLP.queue_add(_ident("alice"), "proj-a", pid, "jobs.txt", ["j2 | python train2.py"], t=T0 + 10)
        _seed_created_card(pid, "labmon-pool-alice-miss", t=T0 + 10)
        _heartbeat_and_tick(
            pid, {"reconciled": True, "sessions_ok": True, "sample_id": "s-2", "sample_seq": 2, "observed_at": T0 + 11,
                  "sessions": [{"name": "labmon-pool-alice-miss", "endpoint": "e2", "accel": "A100", "high_mem": True}]},
            provider_id="p1", t=T0 + 11,
        )
        p2 = _poll_and_sync_online(pid, T0 + 12)[0]
        hid2, iid2 = p2["payload"]["host_id"], p2["payload"]["instance_id"]
        self.assertEqual(len(EP.online_for_project("proj-a", T0 + 13)), 1)
        for seq, ts in ((3, T0 + 14), (4, T0 + 16)):
            _heartbeat_and_tick(
                pid, {"reconciled": True, "sessions_ok": True, "sample_id": f"s-{seq}", "sample_seq": seq, "observed_at": ts, "sessions": []},
                provider_id="p1", t=ts,
            )
        rec2 = json.loads(EP._file(hid2).read_text(encoding="utf-8"))
        self.assertEqual((rec2["state"], rec2["released"], rec2["closing"]), ("down", True, True))
        self.assertEqual(EP.online_for_project("proj-a", T0 + 16), [])
        self.assertIsNone(AG.token_info(hid2))
        self.assertNotEqual(iid2, iid)

    def test_old_instance_release_never_clears_reused_host_or_other_pool(self) -> None:
        pid, alice, hid, old_iid, _aid = self._spawn_online_card("labmon-pool-alice-reuse")
        # 模拟同 host_id 已被新 instance_id 接替在线
        new_iid = "inst-new-999"
        new_tok, _ = EP.register_agent(
            {"project": "proj-a", "host_id": hid, "instance_id": new_iid, "colab_pool": pid, "accel": "A100"},
            who=alice.name, who_role="admin", t=T0 + 12,
        )
        AG.sync(hid, {"status": {"running": []}, "clock": int(T0 + 13)}, instance_id=new_iid, t=T0 + 13)
        # 迟到的旧 instance_id 停止确认与补偿清理绝不误伤新实例
        with DB.colab_write_tx("注入旧实例 cleanup") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()[0])
            CLP._queue_cleanup_in_tx(ps["grab"], hid, old_iid, T0 + 14)
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pid))
        CLP.flush_pool_side_effects(pid, t=T0 + 14)
        cur = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertEqual((cur["instance_id"], cur["state"], cur["released"]), (new_iid, "online", False))
        self.assertIsNotNone(AG.auth({"Authorization": f"Bearer {new_tok['agent_token']}"}, t=T0 + 14))
        self.assertTrue(AG._state_file(hid).exists())
        self.assertEqual([r["instance_id"] for r in EP.online_for_project("proj-a", T0 + 14)], [new_iid])
        # 跨池校验：其他池即使传入相同 (hid, new_iid) 也不得退役本池实例
        self.assertFalse(EP.confirm_managed_release(hid, new_iid, pool_id="colab:bob", provider_stopped=True, t=T0 + 15))
        self.assertEqual(json.loads(EP._file(hid).read_text(encoding="utf-8"))["state"], "online")

    def test_direct_stop_preserves_running_job_usage_in_sqlite_and_summary(self) -> None:
        pid, alice, hid, iid, aid = self._spawn_online_card("labmon-pool-alice-usage")
        t_start = T0 + 6
        t_stop = t_start + 1800
        EP.sync_agent_state(
            hid,
            status={
                "info": {"gpus": [{"i": 0, "uuid": "gpu-u0", "name": "A100", "util": 90, "used": 1000, "total": 40000}]},
                "running": [{"name": "j1", "attempt_id": aid, "project": "proj-a", "gpus": ["gpu-u0"], "t0": t_start}],
            },
            meta={"accel": "A100", "cu_rate": 10.0},
            instance_id=iid,
            t=t_start + 2,
        )
        # 在线实例仍有 running 任务时被供给侧直接确认停机
        self.assertTrue(EP.confirm_managed_release(hid, iid, pool_id=pid, provider_stopped=True, t=t_stop))
        rec = json.loads(EP._file(hid).read_text(encoding="utf-8"))
        self.assertEqual((rec["state"], rec["released"], rec["closing"]), ("down", True, True))
        self.assertFalse(any(j.get("status") == "running" for j in rec.get("jobs") or []))
        psnap, glob = self._archive_snaps(t_stop)
        self.assertIsNone(PJ.archive_block("proj-a", psnap, glob, t=t_stop))
        # 重复确认不得重复写 usage 行
        self.assertFalse(EP.confirm_managed_release(hid, iid, pool_id=pid, provider_stopped=True, t=t_stop + 10))
        rows = [r for _h, r in DB.query_usage(host=hid, ephemeral_only=True, ephemeral_queue=EP.EPHEMERAL_QUEUE)]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["n"], row["p"], row["st"], row["attempt_id"]), ("j1", "proj-a", "failed", aid))
        self.assertEqual((row["s"], row["t"]), (t_start, round(t_stop)))
        self.assertGreaterEqual(row["t"], row["s"])
        self.assertEqual(row["cu_rate"], 10.0)
        # 实例变为 down 后 usage_summary 仍完整统计该段时长、卡时与 CU，且不重复计入
        summ = EP.usage_summary(alice, days=7, now=t_stop + 60)
        self.assertEqual((summ["total_hours"], summ["total_gpu_hours"], summ["total_cu"]), (0.5, 0.5, 5.0))
        self.assertEqual((summ["jobs_failed"], summ["jobs_running"]), (1, 0))

    def test_release_usage_no_dup_after_timeout_and_same_sec_boundary(self) -> None:
        pid, alice, hid, iid, aid = self._spawn_online_card("labmon-pool-alice-dup")
        t_start = T0 + 6
        EP.sync_agent_state(
            hid,
            status={"running": [{"name": "j1", "attempt_id": aid, "project": "proj-a", "t0": t_start}]},
            meta={"accel": "A100", "cu_rate": 6.0},
            instance_id=iid,
            t=t_start + 1,
        )
        # 先超时转 down 结转过一次，再确认停机不得重复写入 usage
        EP.tick(t=t_start + 300)
        self.assertTrue(EP.confirm_managed_release(hid, iid, pool_id=pid, provider_stopped=True, t=t_start + 320))
        rows = [r for _h, r in DB.query_usage(host=hid, ephemeral_only=True, ephemeral_queue=EP.EPHEMERAL_QUEUE)]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["s"], rows[0]["t"]), (t_start, round(t_start + 300)))
        # 同秒小数起点立即确认停机时，end_ts >= start_ts 不倒挂
        hid2, iid2 = "colab-edge-sec", "inst-edge-sec"
        t_edge = round(T0 + 10.4, 3)
        EP.register_agent(
            {"project": "proj-a", "host_id": hid2, "instance_id": iid2, "colab_pool": pid, "accel": "L4", "cu_rate": 4.0},
            who=alice.name, who_role="admin", t=T0,
        )
        EP.sync_agent_state(
            hid2,
            status={"running": [{"name": "j-edge", "attempt_id": "att-edge", "project": "proj-a", "t0": t_edge}]},
            instance_id=iid2,
            t=t_edge,
        )
        self.assertTrue(EP.confirm_managed_release(hid2, iid2, pool_id=pid, provider_stopped=True, t=t_edge))
        edge_rows = [r for _h, r in DB.query_usage(host=hid2, ephemeral_only=True, ephemeral_queue=EP.EPHEMERAL_QUEUE)]
        self.assertEqual(len(edge_rows), 1)
        self.assertGreaterEqual(edge_rows[0]["t"], edge_rows[0]["s"])

    def test_sync_agent_closing_preserves_running_job_usage(self) -> None:
        pid, alice, _hid, _iid, _aid = self._spawn_online_card("labmon-pool-alice-close")
        for idx, rel_flag in enumerate((True, False)):
            hid, iid = f"colab-cls-{idx}", f"inst-cls-{idx}"
            t_s, t_e = T0 + 100 + idx * 4000, T0 + 1900 + idx * 4000
            EP.register_agent(
                {"project": "proj-a", "host_id": hid, "instance_id": iid, "accel": "L4", "cu_rate": 4.0},
                who=alice.name, who_role="admin", t=t_s - 5,
            )
            EP.sync_agent_state(
                hid,
                status={"running": [{"name": f"jc-{idx}", "project": "proj-a", "t0": t_s}]},
                instance_id=iid,
                t=t_s,
            )
            EP.sync_agent_state(
                hid,
                status={"running": [{"name": f"jc-{idx}", "project": "proj-a", "t0": t_s}]},
                meta={"closing": True, "released": rel_flag, "release_pending": False},
                instance_id=iid,
                t=t_e,
            )
            rows = [r for _h, r in DB.query_usage(host=hid, ephemeral_only=True, ephemeral_queue=EP.EPHEMERAL_QUEUE)]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["n"], rows[0]["st"], rows[0]["s"], rows[0]["t"]), (f"jc-{idx}", "failed", round(t_s), round(t_e)))
        summ = EP.usage_summary(alice, days=7, now=T0 + 6000)
        self.assertEqual((summ["total_hours"], summ["total_cu"], summ["jobs_failed"]), (1.0, 4.0, 2))
        self.assertTrue(pid)


class ColabGrabTimeoutFallbackTest(MediumTest):
    """#1561：关闭 colab new 盲重试、区分申请超时/瞬态抖动、多档位连续 2 次暂避顺延。"""

    def _setup_pool(self, targets: list[dict[str, Any]], *, interval_s: int = 180) -> tuple[str, Any, str]:
        pid, alice, prov_tok = _seed_pool_env(self)
        CLP.update_colab_grab_settings(pid, {"interval_s": interval_s, "targets": targets}, who=alice, t=T0)
        _enqueue_pool_job(pid, "proj-a", "jobs.txt", "run_fb | python train.py", alice, t=T0)
        return pid, alice, prov_tok

    def _fail_and_reconcile(
        self, pid: str, op_id: str, fail_t: float, rec_t: float, err_kind: str, detail: str, *, via_ack: bool = False,
    ) -> dict[str, Any]:
        fail_res = CLP.handle_grab_new_result(
            pid, op_id, {"ok": False, "error_kind": err_kind, "error": detail}, t=fail_t,
        )
        if via_ack:
            return CLP.handle_provider_ack(
                pid,
                {"op_id": fail_res["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [],
                 "sample_id": f"s-{rec_t}", "observed_at": rec_t, "sample_seq": int(rec_t)},
                provider_id="p1", t=rec_t,
            )
        return CLP.handle_provider_heartbeat(
            pid, {**_sample(rec_t), "reconciled": True, "sessions_ok": True, "sessions": []},
            provider_id="p1", t=rec_t,
        )

    def test_exec_new_forces_zero_assign_retries_and_keeps_request_timeout(self) -> None:
        pid, _alice, prov_tok = _seed_pool_env(self)
        seen_envs: list[dict[str, str]] = []
        logs: list[str] = []

        def env_runner(argv, timeout, stdin_text, *, env=None):
            seen_envs.append(dict(env or {}))
            if len(seen_envs) == 1:
                raise CH.subprocess.TimeoutExpired(argv, 90.0)
            return 1, "", "SSLError: UNEXPECTED_EOF_WHILE_READING"

        d = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://p.local"], token=prov_tok, state_path=self.tmp / "fb.json",
            runner=env_runner, requester=lambda *_: (200, {"ok": True}), clock=lambda: T0 + 10, sleep=lambda _: None,
        )
        payload = {"session_name": "labmon-pool-alice-t1", "accel": "A100", "high_mem": False}
        with mock.patch.dict(CH.os.environ, {}, clear=False):
            CH.os.environ.pop("COLAB_CLI_ASSIGN_RETRIES", None)
            CH.os.environ.pop("COLAB_CLI_REQUEST_TIMEOUT", None)
            ack1 = d._exec_new("new-1", payload, 1)
        self.assertEqual(seen_envs[0]["COLAB_CLI_ASSIGN_RETRIES"], "0")
        self.assertEqual(seen_envs[0]["COLAB_CLI_REQUEST_TIMEOUT"], "60")
        self.assertEqual((ack1["error_kind"], ack1["error"]), ("timeout", "申请超时 · TimeoutExpired · 90s"))
        with mock.patch.object(CH, "_host_log", side_effect=logs.append):
            d._deliver_ack("new-1", ack1)
        self.assertTrue(any("error_kind=timeout，申请超时 · TimeoutExpired · 90s" in ln for ln in logs))

        with mock.patch.dict(CH.os.environ, {"COLAB_CLI_ASSIGN_RETRIES": "2", "COLAB_CLI_REQUEST_TIMEOUT": "30"}, clear=False):
            ack2 = d._exec_new("new-2", {"session_name": "labmon-pool-alice-t2", "accel": "A100"}, 2)
            self.assertEqual(CH.os.environ["COLAB_CLI_ASSIGN_RETRIES"], "2")
        self.assertEqual(seen_envs[1]["COLAB_CLI_ASSIGN_RETRIES"], "0")
        self.assertEqual(seen_envs[1]["COLAB_CLI_REQUEST_TIMEOUT"], "30")
        self.assertEqual(ack2["error_kind"], "transient")
        self.assertIn("连接抖动", ack2["error"])

    def test_multi_tier_cools_after_two_missing_reconciles_and_falls_back(self) -> None:
        self.assertEqual(CLP.GRAB_TRANSIENT_TIER_FAIL_THRESHOLD, 2)
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}, {"accel": "L4", "high_mem": False}])
        rng = random.Random(5)
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        self._fail_and_reconcile(pid, op1, T0 + 2, T0 + 5, "timeout", "申请超时 · TimeoutExpired · 90s")
        v1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["grab"]
        self.assertNotIn("A100:std", v1["tier_cool"])
        self.assertIn("上次申请超时 · TimeoutExpired · 90s", v1["tasks"][0]["last_note"])

        # 第二次断连经 sessions 回执确认，下个巡检周期顺延 L4。
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 185), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 185)
        op2 = CLP.colab_grab_tick(pid, t=T0 + 185, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        self._fail_and_reconcile(pid, op2, T0 + 187, T0 + 190, "transient", "连接抖动 · SSLError", via_ack=True)
        v2 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 190)["grab"]
        self.assertEqual(v2["tier_cool"]["A100:std"], round(T0 + 190) + 180)
        self.assertEqual(v2["next_check_at"], round(T0 + 370))
        self.assertIn("按巡检间隔重试", v2["tasks"][0]["last_note"])
        with DB.colab_read_conn() as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
        self.assertNotIn("A100:std", ps["grab"]["tier_transient_streak"])

        self.assertFalse(CLP.colab_grab_tick(pid, t=T0 + 191)["pools"][pid]["dispatched"])
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 370), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 370)
        d3 = CLP.colab_grab_tick(pid, t=T0 + 370, rng=rng)["pools"][pid]["dispatched"]
        self.assertEqual((len(d3), d3[0]["accel"]), (1, "L4"))

    def test_other_tier_unlock_does_not_shorten_disconnect_retry(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}, {"accel": "L4", "high_mem": False}])
        with DB.colab_write_tx("预设 L4 冷却") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
            ps["grab"]["tier_cool"] = {"L4:std": round(T0 + 210)}
            ps["grab"]["tier_transient_streak"] = {"A100:std": 1}
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid))
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(7))["pools"][pid]["dispatched"][0]["op_id"]
        self._fail_and_reconcile(pid, op1, T0 + 185, T0 + 190, "timeout", "申请超时 · 90s")
        v = CLP.get_pool_host_view(pid, who=alice, t=T0 + 190)["grab"]
        self.assertEqual(v["tier_cool"]["A100:std"], round(T0 + 190) + 180)
        self.assertEqual(v["next_check_at"], round(T0 + 370))
        self.assertIn("按巡检间隔重试", v["tasks"][0]["last_note"])

    def test_single_tier_uses_pool_interval_after_two_missing_reconciles(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}])
        rng = random.Random(9)
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        self._fail_and_reconcile(pid, op1, T0 + 2, T0 + 5, "timeout", "申请超时 · 90s")
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 185), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 185)
        op2 = CLP.colab_grab_tick(pid, t=T0 + 185, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        self._fail_and_reconcile(pid, op2, T0 + 187, T0 + 190, "timeout", "申请超时 · 90s")
        v = CLP.get_pool_host_view(pid, who=alice, t=T0 + 190)["grab"]
        self.assertEqual(v["tier_cool"]["A100:std"], round(T0 + 190) + 180)
        self.assertEqual(v["next_check_at"], round(T0 + 190) + 180)
        self.assertIn("按巡检间隔重试", v["tasks"][0]["last_note"])
        self.assertNotIn("顺延下一档", v["tasks"][0]["last_note"])
        with DB.colab_read_conn() as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
        self.assertEqual(ps["grab"]["tier_transient_streak"], {})

    def _pending_a100(self, existing=None):
        pid, owner, _ = self._setup_pool([{"accel": "A100", "high_mem": False}])
        if existing:
            AG.provider_record_heartbeat(pid, {**_sample(T0 + 1), "reconciled": True, "sessions": existing},
                                         provider_id="p1", t=T0 + 1)
            self.assertFalse(CLP.colab_grab_tick(pid, t=T0 + 1)["pools"][pid]["dispatched"])
            # 实际容量门禁会阻止派单。仅在此构造携带既有端点的申请，后续核对走真实心跳。
            with mock.patch.object(CLP.grab, "_new_occupancy", return_value=0):
                dispatched = CLP.colab_grab_tick(pid, t=T0 + 2)["pools"][pid]["dispatched"]
        else:
            dispatched = CLP.colab_grab_tick(pid, t=T0 + 2)["pools"][pid]["dispatched"]
        op, = dispatched
        self.assertEqual(op["accel"], "A100")
        CLP.handle_grab_new_result(pid, op["op_id"], {"ok": False, "error_kind": "timeout"}, t=T0 + 3)
        return pid, owner

    def _sessions_beat(self, pid, rows, age=4):
        now = T0 + age
        return CLP.handle_provider_heartbeat(pid, {**_sample(now), "reconciled": True, "sessions": rows},
                                              provider_id="p1", t=now)

    def test_prior_web_sessions_do_not_block_reconcile(self):
        rows = [dict(name="?", endpoint=ep, accel="A100") for ep in ("web-b", "web-a")]
        pid, owner = self._pending_a100(rows)
        task, = CLP.get_pool_host_view(pid, who=owner, t=T0 + 3)["grab"]["tasks"]
        self.assertEqual(task["attempt"]["baseline_endpoints"], ["web-a", "web-b"])
        status = AG.provider_status(pid, t=T0 + 3)
        for flag in ("sessions_ok", "online", "has_sample_identity", "sessions_complete"):
            self.assertIsNone(CLP.model.anonymous_baseline({**status, flag: False}, {}))
        self._sessions_beat(pid, rows)
        task, = CLP.get_pool_host_view(pid, who=owner, t=T0 + 4)["grab"]["tasks"]
        self.assertEqual(task["status"], "waiting")

    def test_other_hardware_and_ended_web_sessions_do_not_block_reconcile(self):
        pid, owner = self._pending_a100()
        rows = [dict(name="?", endpoint=f"web-{i}", accel=accel, status=status)
                for i, (accel, status) in enumerate([("CPU", "ACTIVE"), ("T4", "RUNNING"),
                                                      ("A100", "STOPPED"), ("A100", "disconnected")])]
        self._sessions_beat(pid, rows)
        task, = CLP.get_pool_host_view(pid, who=owner, t=T0 + 4)["grab"]["tasks"]
        self.assertEqual(task["status"], "waiting")
        self.assertFalse(CLP.colab_grab_tick(pid, t=T0 + 5)["pools"][pid]["dispatched"])

    def test_new_matching_web_session_is_private_and_clears_after_recheck(self):
        pid, owner = self._pending_a100()
        member = _ident("bob")
        join_colab_pool(pid, member.name, who=owner, t=T0 + 3)
        ep = "web-synthetic-12345678"
        rows = [dict(name="?", endpoint="web-cpu", accel="CPU"),
                dict(name="?", endpoint=ep, accel="a100", status="connecting")]
        self._sessions_beat(pid, rows)
        rows[-1]["status"] = "ACTIVE"
        self._sessions_beat(pid, rows, 5)
        view = CLP.get_pool_host_view(pid, who=owner, t=T0 + 5)
        task, = view["grab"]["tasks"]
        self.assertEqual((task["status"], task["last_reason"]), ("needs_reconcile", "anonymous_endpoint"))
        att = task["attempt"]
        self.assertEqual((att["manual_endpoint"], att["manual_accel"], att["baseline_endpoints"]), (ep, "A100", []))
        self.assertIn("未命名的网页实例（A100 · 12345678）", task["last_note"])
        self.assertIn("「重新核对」", task["last_note"])
        self.assertTrue(view["grab_progress"]["has_reconcile_attention"])
        progress, = view["grab_progress"]["tasks"]
        self.assertEqual((progress["manual_accel"], progress["manual_endpoint_short"]), ("A100", "12345678"))
        self.assertNotIn(ep, json.dumps(progress))
        self.assertEqual(view["manual_sessions"][0]["endpoint_short"], progress["manual_endpoint_short"])
        for viewer in (owner, member):
            pool = next(x for x in CLP.overview_pools_for_user(viewer) if x["pool_id"] == pid)
            note = pool["grab_progress"]["tasks"][0]["last_note"]
            self.assertEqual(pool["grab_attention"]["msg"], note)
            if viewer == owner:
                self.assertEqual(note, task["last_note"])
            else:
                self.assertIn("池主确认归属", note)
                for data in (pool, CLP.get_pool_host_view(pid, who=viewer, t=T0 + 5)):
                    for key in ("manual_accel", "manual_endpoint", "baseline_endpoints", "12345678"):
                        self.assertNotIn(key, json.dumps(data))
        self._sessions_beat(pid, [], 6)
        task, = CLP.get_pool_host_view(pid, who=owner, t=T0 + 6)["grab"]["tasks"]
        self.assertEqual(task["status"], "waiting")
        self.assertNotIn("manual_endpoint", task["attempt"])
        self.assertNotIn("manual_accel", task["attempt"])

    def test_unreported_web_hardware_still_blocks(self):
        pid, owner = self._pending_a100()
        self._sessions_beat(pid, [dict(name="?", endpoint="short")])
        progress = CLP.get_pool_host_view(pid, who=owner, t=T0 + 4)["grab_progress"]
        task, = progress["tasks"]
        self.assertEqual(task["last_reason"], "anonymous_endpoint")
        self.assertFalse(task["reconciling_quiet"])
        self.assertIsNone(task["manual_accel"])
        self.assertNotIn("short", task["last_note"])
        self.assertEqual(len(task["manual_endpoint_short"]), 8)

    def test_reconcile_alerts_immediately_once_for_conflicts_and_offline(self):
        pid, owner = self._pending_a100()
        view = CLP.get_pool_host_view(pid, who=owner, t=T0 + 4)
        task, = view["grab"]["tasks"]
        for online, reason in ((False, "reconcile_timeout"), (True, "anonymous_endpoint"), (True, "identity_conflict")):
            current = dict(task, last_reason=reason)
            events = []
            for age in (4, 5):
                CLP.grab._expire_pending_grabs(pid, {"tasks": [current]}, T0 + age, T0 + age, online, events=events)
            event, = events
            self.assertIn("确认归属" if online else "供给端离线", event["msg"])
            self.assertNotIn("180 秒", event["msg"])
        with mock.patch.object(LS, "ident", return_value="alternate"), mock.patch.object(CLP.grab, "log_events") as log:
            CLP.colab_grab_tick(pid, t=T0 + 5)
            self.assertTrue(any("整池冻结" in event["msg"] for event in log.call_args.args[0]))

    def test_anonymous_hardware_and_status_rules(self):
        rows = [dict(name="?", endpoint=f"web-{i}", accel=accel, status=status)
                for i, (accel, status) in enumerate([("T4", "PENDING"), ("UNKNOWN", "starting"), ("v5e1", ""),
                                                      ("CPU", "connected"), ("A100", "ended")])]
        def candidates(target):
            return list(CLP.model.conflicting_anonymous_sessions(rows, {}, target_accel=target))

        self.assertEqual(candidates("V5E1"), [("web-1", None), ("web-2", "v5e1")])
        self.assertEqual(candidates(None), candidates("CPU"))
        self.assertEqual(len(candidates("CPU")), 4)

    def test_quiet_reconcile_suppresses_events_until_overdue(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}])
        logged: list[dict[str, Any]] = []
        with mock.patch.object(CLP.grab, "log_events", side_effect=lambda evs, *_a: logged.extend(evs)):
            # 1) 例行 transient 进入与确认未开出恢复：0 条 events
            op1 = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]["op_id"]
            self._fail_and_reconcile(pid, op1, T0 + 2, T0 + 5, "transient", "Connection reset")
            self.assertEqual(logged, [])
            # 2) 例行 timeout 进入不写 events；179 秒 内不报；满 180 秒 去重只报 1 次；恢复时补 1 条
            AG.provider_record_heartbeat(pid, {**_sample(T0 + 185), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 185)
            op2 = CLP.colab_grab_tick(pid, t=T0 + 185)["pools"][pid]["dispatched"][0]["op_id"]
            CLP.handle_grab_new_result(pid, op2, {"ok": False, "error_kind": "timeout", "error": "Timeout"}, t=T0 + 187)
            AG.provider_record_heartbeat(pid, {**_sample(T0 + 365), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 365)
            CLP.colab_grab_tick(pid, t=T0 + 366)
            self.assertEqual(logged, [])
            CLP.colab_grab_tick(pid, t=T0 + 367)
            CLP.colab_grab_tick(pid, t=T0 + 380)
            self.assertEqual(len(logged), 1)
            self.assertIn("等待核对已满 180 秒", logged[0]["msg"])
            self.assertTrue(CLP.get_pool_host_view(pid, who=alice, t=T0 + 380)["grab"]["tasks"][0].get("reconcile_warned"))
            CLP.handle_provider_heartbeat(
                pid, {**_sample(T0 + 385), "reconciled": True, "sessions_ok": True, "sessions": []},
                provider_id="p1", t=T0 + 385,
            )
            self.assertEqual(len(logged), 2)
            self.assertIn("已安全重置回守候", logged[1]["msg"])

    def test_reconcile_keeps_events_for_lost_submit_timeout_and_found_session(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}])
        logged: list[dict[str, Any]] = []
        with mock.patch.object(CLP.grab, "log_events", side_effect=lambda evs, *_a: logged.extend(evs)):
            # 1) 回执丢失 lost：进入与恢复均保留审计日志
            op1 = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]["op_id"]
            self._fail_and_reconcile(pid, op1, T0 + 2, T0 + 5, "lost", "conn reset")
            self.assertEqual(len(logged), 2)
            self.assertIn("回执丢失", logged[0]["msg"])
            # 2) submitting 等待回执超时：写 reconcile_at 与 1 条日志，手工 reconcile 不重置 reconcile_at
            logged.clear()
            AG.provider_record_heartbeat(pid, {**_sample(T0 + 185), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 185)
            d2 = CLP.colab_grab_tick(pid, t=T0 + 185)["pools"][pid]["dispatched"][0]
            sub_to_t = T0 + 185 + CLP.GRAB_SUBMIT_TIMEOUT_S
            CLP.colab_grab_tick(pid, t=sub_to_t)
            t2 = CLP.get_pool_host_view(pid, who=alice, t=sub_to_t)["grab"]["tasks"][0]
            self.assertEqual((t2["status"], t2["attempt"]["reconcile_at"], len(logged)), ("needs_reconcile", round(sub_to_t, 3), 1))
            CLP.control_colab_grab_task(pid, "reconcile", t2["id"], who=alice, t=sub_to_t + 20)
            t2_after = CLP.get_pool_host_view(pid, who=alice, t=sub_to_t + 20)["grab"]["tasks"][0]
            self.assertEqual(t2_after["attempt"]["reconcile_at"], round(sub_to_t, 3))
            # 3) 对账真正发现已开会话：照常记录审计日志
            logged.clear()
            CLP.handle_provider_heartbeat(
                pid,
                {**_sample(sub_to_t + 25), "reconciled": True, "sessions_ok": True,
                 "sessions": [{"name": d2["session_name"], "accel": "A100", "high_mem": False, "origin_op_id": d2["op_id"], "endpoint": "ep1"}]},
                provider_id="p1", t=sub_to_t + 25,
            )
            self.assertTrue(any("对账确认已分配" in e["msg"] for e in logged), logged)

    def test_reconcile_attention_grace_window_and_triggers(self) -> None:
        from labmon.colab_pool.views import _grab_attention_view, _grab_progress_view
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}])
        op1 = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op1, {"ok": False, "error_kind": "transient", "error": "SSL EOF"}, t=T0 + 2)
        with DB.colab_read_conn() as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
        grab = ps["grab"]
        eff = [{"accel": "A100", "high_mem": False}]
        for age in (10, 60, 120, 179, 180):
            now = T0 + 2 + age
            AG.provider_record_heartbeat(pid, {**_sample(now), "reconciled": True, "sessions": []}, provider_id="p1", t=now)
            quiet = age < 180
            self.assertEqual(_grab_attention_view(grab, now=now, provider_online=True) is None, quiet)
            self.assertEqual(CLP.pools.pool_host_summary(pid, pstate=ps, t=now)["grab_summary"]["attention"], int(not quiet))
            progress = _grab_progress_view(grab, eff, now, provider_online=True)
            self.assertTrue(progress["has_reconcile_block"])
            self.assertEqual(progress["has_reconcile_attention"], not quiet)
            self.assertEqual(progress["tasks"][0]["reconciling_quiet"], quiet)
            self.assertEqual(CLP.get_pool_host_view(pid, who=alice, t=now)["grab"]["tasks"][0]["reconciling_quiet"], quiet)
        # 离线、冻结、缺少核对时间或清理失败时立即提示。
        self.assertIsNotNone(_grab_attention_view(grab, now=T0 + 10, provider_online=False))
        self.assertIsNotNone(_grab_attention_view({**grab, "lease_frozen": True}, now=T0 + 10, provider_online=True))
        self.assertIsNotNone(_grab_attention_view({"tasks": [{"id": "old", "status": "needs_reconcile"}]}, now=T0 + 10, provider_online=True))
        self.assertIsNotNone(_grab_attention_view({"tasks": [{"id": "cf", "status": "cleanup_failed"}]}, now=T0 + 10, provider_online=True))

    def _read_streaks(self, pid: str) -> dict[str, int]:
        with DB.colab_read_conn() as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
        return dict(ps["grab"].get("tier_transient_streak") or {})

    def _seed_streaks(self, pid: str, streaks: dict[str, int]) -> None:
        with DB.colab_write_tx("写入瞬态计数") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
            ps["grab"]["tier_transient_streak"] = dict(streaks)
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid))

    def test_streak_clears_on_success_explicit_refusal_and_target_change(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}, {"accel": "L4", "high_mem": False}], interval_s=30)
        self._seed_streaks(pid, {"A100:std": 1, "L4:std": 1})
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=random.Random(11))["pools"][pid]["dispatched"][0]["op_id"]
        CLP.handle_grab_new_result(pid, op1, {"ok": False, "http_code": 412, "error_kind": "capacity"}, t=T0 + 2)
        self.assertEqual(self._read_streaks(pid), {"L4:std": 1})

        # 目标变更清空全部计数；规范化迁移固定规格旧键
        CLP.update_colab_grab_settings(pid, {"targets": [{"accel": "A100", "high_mem": False}, {"accel": "T4", "high_mem": False}]}, who=alice, t=T0 + 3)
        self.assertEqual(self._read_streaks(pid), {})
        norm = CLP.model._norm_colab_grab({"tier_transient_streak": {"L4:hm": 1, "A100:std": 0}})
        self.assertEqual(norm["tier_transient_streak"], {"L4:std": 1})

        # 成功开卡（A100 解冷后派发 A100）仅清理对应档位计数，不误清 T4
        self._seed_streaks(pid, {"A100:std": 1, "T4:std": 1})
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 35), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 35)
        d2 = CLP.colab_grab_tick(pid, t=T0 + 35, rng=random.Random(12))["pools"][pid]["dispatched"][0]
        self.assertEqual(d2["accel"], "A100")
        CLP.handle_grab_new_result(pid, d2["op_id"], {"ok": True, "session_name": d2["session_name"], "accel": "A100", "high_mem": False}, t=T0 + 37)
        self.assertEqual(self._read_streaks(pid), {"T4:std": 1})
        # update_pool_config 改 gpu_order（在无显式 grab.targets 时）也清空计数
        CLP.update_colab_grab_settings(pid, {"targets": None}, who=alice, t=T0 + 38)
        self._seed_streaks(pid, {"T4:std": 1})
        CLP.update_pool_config(pid, {"gpu_order": ["L4", "T4"]}, who=alice, t=T0 + 39)
        self.assertEqual(self._read_streaks(pid), {})

    def test_success_clears_active_503_cooldown_only_for_allocated_tier(self):
        pid, owner, _ = self._setup_pool([{"accel": "T4"}, {"accel": "L4"}], interval_s=15)
        op, = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"]
        with DB.colab_write_tx("模拟同档在途申请先收到拒单") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
            ps["grab"]["tier_transient_streak"] = {"503:T4:std": 6, "503:L4:std": 3}
            ps["grab"]["tier_cool"] = {"T4:std": T0 + 180, "L4:std": T0 + 30}
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid))
        result = dict(ok=True, session_name=op["session_name"], accel="T4", high_mem=False)
        CLP.handle_grab_new_result(pid, op["op_id"], result, t=T0 + 2)
        self.assertEqual(self._read_streaks(pid), {"503:L4:std": 3})
        view = CLP.get_pool_host_view(pid, who=owner, t=T0 + 2)["grab"]
        self.assertEqual(view["tier_cool"], {"L4:std": T0 + 30})

    def test_service_unavailable_refused_without_reconcile(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100"}, {"accel": "L4"}], interval_s=20)
        raw = "ColabRequestError: Failed to issue request POST https://colab.example/assign: Service Unavailable"
        self._seed_streaks(pid, {"A100:std": 1})
        op = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"][0]
        result = CLP.handle_grab_new_result(pid, op["op_id"], dict(error_kind="other", error=raw), t=T0 + 2)
        self.assertEqual((result["action"], result["next_tier"]), ("cooled_503", 2))
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 2)["grab"]
        task, = view["tasks"]
        self.assertEqual((task["status"], task["err_count"], task["backoff_stage"]), ("waiting", 1, 0))
        self.assertIn("HTTP 503", task["last_note"])
        self.assertNotIn("colab.example", task["last_note"])
        self.assertEqual(self._read_streaks(pid), {"503:A100:std": 1})
        self.assertLessEqual(abs(view["tier_cool"]["A100:std"] - T0 - 22), 3)
        retry, = CLP.colab_grab_tick(pid, t=T0 + 2)["pools"][pid]["dispatched"]
        self.assertEqual((retry["task_id"], retry["accel"]), (task["id"], "L4"))

    def test_503_via_http_code_only_respects_other_tier_cooling(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100"}, {"accel": "L4"}])
        with DB.colab_write_tx("预设 L4 冷却") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone()[0])
            ps["grab"]["tier_cool"] = {"L4:std": round(T0 + 50)}
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid))
        op, = CLP.colab_grab_tick(pid, t=T0)["pools"][pid]["dispatched"]
        result = CLP.handle_grab_new_result(pid, op["op_id"], dict(error_kind="transient", http_code=503), t=T0 + 2)
        self.assertEqual(result["action"], "cooled_503")
        view = CLP.get_pool_host_view(pid, who=alice, t=T0 + 2)["grab"]
        self.assertEqual(view["next_check_at"], T0 + 50)
        self.assertLessEqual(abs(view["tier_cool"]["A100:std"] - T0 - 182), 27)

    def test_legacy_503_summary_shares_tier_cooldown(self) -> None:
        # 兼容历史落盘 att（无 failure_http_code，仅 failure_summary 含 503）
        pid2, alice2, _ = self._setup_pool([{"accel": "A100", "high_mem": False}, {"accel": "L4", "high_mem": False}], interval_s=15)
        self._seed_streaks(pid2, {"503:A100:std": 3})
        op2 = CLP.colab_grab_tick(pid2, t=T0, rng=random.Random(24))["pools"][pid2]["dispatched"][0]["op_id"]
        f2 = CLP.handle_grab_new_result(pid2, op2, {"ok": False, "error_kind": "transient", "error": "SSLError"}, t=T0 + 2)
        with DB.colab_write_tx("模拟历史 att") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid2,)).fetchone()[0])
            att = ps["grab"]["tasks"][0]["attempt"]
            att.pop("failure_http_code", None)
            att["failure_summary"] = "网络瞬态抖动 · 503"
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), pid2))
        CLP.handle_provider_ack(
            pid2,
            {"op_id": f2["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [],
             "sample_id": "s-503-legacy", "observed_at": T0 + 5, "sample_seq": int(T0 + 5)},
            provider_id="p1", t=T0 + 5,
        )
        v2 = CLP.get_pool_host_view(pid2, who=alice2, t=T0 + 5)["grab"]
        self.assertLessEqual(abs(v2["tier_cool"]["A100:std"] - T0 - 65), 9)
        self.assertEqual(v2["next_check_at"], T0 + 5)
        self.assertEqual(self._read_streaks(pid2), {"503:A100:std": 4})
        self.assertIn("HTTP 503", v2["tasks"][0]["last_note"])

    def test_non_503_transient_still_requires_two_reconciles(self) -> None:
        pid, alice, _ = self._setup_pool([{"accel": "A100", "high_mem": False}, {"accel": "L4", "high_mem": False}])
        rng = random.Random(25)
        op1 = CLP.colab_grab_tick(pid, t=T0, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        f1 = CLP.handle_grab_new_result(
            pid, op1, {"ok": False, "error_kind": "transient", "http_code": 502, "error": "Bad Gateway"}, t=T0 + 2,
        )
        CLP.handle_provider_ack(
            pid,
            {"op_id": f1["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [],
             "sample_id": "s-502-1", "observed_at": T0 + 5, "sample_seq": int(T0 + 5)},
            provider_id="p1", t=T0 + 5,
        )
        v1 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 5)["grab"]
        self.assertNotIn("A100:std", v1["tier_cool"])
        self.assertEqual(self._read_streaks(pid), {"A100:std": 1})
        # 第二次 502 在下个巡检周期顺延 L4
        AG.provider_record_heartbeat(pid, {**_sample(T0 + 185), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 185)
        op2 = CLP.colab_grab_tick(pid, t=T0 + 185, rng=rng)["pools"][pid]["dispatched"][0]["op_id"]
        f2 = CLP.handle_grab_new_result(
            pid, op2, {"ok": False, "error_kind": "transient", "http_code": 502, "error": "Bad Gateway"}, t=T0 + 187,
        )
        CLP.handle_provider_ack(
            pid,
            {"op_id": f2["reconcile_op_id"], "op": "sessions", "ok": True, "sessions": [],
             "sample_id": "s-502-2", "observed_at": T0 + 190, "sample_seq": int(T0 + 190)},
            provider_id="p1", t=T0 + 190,
        )
        v2 = CLP.get_pool_host_view(pid, who=alice, t=T0 + 190)["grab"]
        self.assertEqual(v2["tier_cool"]["A100:std"], round(T0 + 190) + 180)
        self.assertIn("按巡检间隔重试", v2["tasks"][0]["last_note"])
        self.assertEqual(self._read_streaks(pid), {})


class ColabHostAuthPassthroughTest(MediumTest):
    """#1570：colab_host 全链路（CLI、守护、服务启动参数）透传 --colab-auth。"""

    def test_host_helpers_and_daemon_passthrough_auth(self) -> None:
        self.assertEqual(
            CH.build_colab_new_argv("colab", "labmon-pool-a-1", accel="T4", colab_config="/c.json", colab_auth="ADC"),
            ["colab", "--config", "/c.json", "--auth", "adc", "new", "-s", "labmon-pool-a-1", "--gpu", "T4"],
        )
        seen: list[list[str]] = []

        def runner(argv: list[str], _to: float, _si: str | None) -> tuple[int, str, str]:
            seen.append(list(argv))
            sub = CC._subcommand(argv)
            if sub == "sessions":
                return 0, EMPTY + "\n", ""
            if sub == "usage":
                return 0, "Current balance: 80.00 CU\nUsage rate: 0.00 CU/hr\nActive assignments: 0\n", ""
            if sub == "stop":
                return 0, "[colab] Session terminated.\n", ""
            return 0, '{"ok": true}', ""

        CH.list_colab_sessions(runner, "colab", colab_auth="ADC", wait=lambda _: None)
        CH.read_colab_usage(runner, "colab", colab_auth="adc", wait=lambda _: None)
        CH.stop_colab_session(runner, "colab", "labmon-pool-a-1", colab_auth="adc", wait=lambda _: None)
        self.assertEqual([a[:4] for a in seen], [
            ["colab", "--auth", "adc", "sessions"],
            ["colab", "--auth", "adc", "usage"],
            ["colab", "--auth", "adc", "stop"],
            ["colab", "--auth", "adc", "sessions"],
        ])
        seen.clear()
        pid, _alice, tok = _seed_pool_env(self)
        daemon = CH.ColabHostDaemon(
            pool_id=pid, urls=["https://b.local"], token=tok, colab_config="/c.json", colab_auth="ADC",
            runner=runner, requester=lambda *_a: (200, {"ok": True}), sleep=lambda _: None,
        )
        self.assertEqual(daemon.colab_auth, "adc")
        daemon._sample_sessions()
        daemon.handle_command({"op_id": "op-u1", "op": "usage", "payload": {}})
        self.assertEqual(seen[0], ["colab", "--config", "/c.json", "--auth", "adc", "sessions"])
        self.assertEqual(seen[1], ["colab", "--config", "/c.json", "--auth", "adc", "usage"])
        with mock.patch.object(CH.CD, "run_remote_drive_action", return_value={"ok": True}) as m_drv:
            daemon.state.note_managed_session("labmon-pool-alice-1", {"managed": True, "origin_op_id": "o1"})
            daemon._exec_drive_sync("op-d1", {"session_name": "labmon-pool-alice-1", "action": "push_out", "args": {}})
        self.assertEqual(m_drv.call_args.kwargs["colab_auth"], "adc")
        seen.clear()
        with mock.patch.object(CH.CR, "exec_remote", return_value={"alive": True}) as m_ex:
            daemon._keepalive_one("op-k1", {"session_name": "labmon-pool-alice-1", "remote_pid": 42})
            daemon._probe_inflight_launch_worker("op-l1", {"session_name": "labmon-pool-alice-1", "remote_pid": 42})
        self.assertEqual([c.kwargs["colab_auth"] for c in m_ex.call_args_list], ["adc", "adc"])

    def test_host_cli_and_service_args_persist_auth(self) -> None:
        fixtures.isolated(self)
        args = CH.build_host_run_args(pool_id="colab:alice", urls=["https://b.local"], token_file=Path("/t.tok"), colab_auth="ADC")
        self.assertEqual(args[-2:], ["--colab-auth", "adc"])
        plist = plistlib.loads(CH.build_launchd_plist("colab:alice", args, Path("/h.log")))
        self.assertEqual(plist["ProgramArguments"][-2:], ["--colab-auth", "adc"])
        unit = CH.build_systemd_unit("colab:alice", args, Path("/h.log"))
        self.assertIn("--colab-auth adc", unit)
        with mock.patch.object(CH, "install_service", return_value={"ok": True, "manager": "launchd", "config_path": "p", "log": "l"}) as m_inst:
            self.assertEqual(CH.host_cli(["install", "--pool", "colab:alice", "--url", "https://b.local",
                                          "--token", "lmcp_syn", "--colab-auth", "ADC"]), 0)
        self.assertEqual(m_inst.call_args.kwargs["colab_auth"], "adc")
        with mock.patch.object(CH.EP, "find_colab_bin", return_value="colab"), \
                mock.patch.object(CH.CC, "configure_managed_proxy"), \
                mock.patch.object(CH, "ColabHostDaemon") as m_cls:
            m_cls.return_value.run_forever.return_value = 0
            self.assertEqual(CH.host_cli(["run", "--pool", "colab:alice", "--url", "https://b.local",
                                          "--token", "lmcp_syn", "--colab-auth", "adc", "--once"]), 0)
        self.assertEqual(m_cls.call_args.kwargs["colab_auth"], "adc")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            CH.host_cli(["install", "--pool", "colab:alice", "--colab-auth", "bad"])


class ColabHostWeaknetPolishTest(SmallTest):
    """Issue #1582：解耦开/关卡后慢统计阻塞、_stats_loop 指数退避与 _flush_pending_acks 解单条 500 队头阻塞。"""

    def _make_daemon(self, tmp_path: Path, *, requester=None, runner=None, clock=None, drive_auth=None, pool_root: str | None = None) -> CH.ColabHostDaemon:
        return CH.ColabHostDaemon(
            pool_id="colab:alice",
            urls=["https://board.local"],
            token="lmcp_synthetic",
            pool_root=pool_root,
            drive_auth=drive_auth,
            state_path=tmp_path / "state.json",
            runner=runner or (lambda *_a: (0, "", "")),
            requester=requester or (lambda *_a: (200, {"ok": True})),
            clock=clock or (lambda: T0),
            sleep=lambda _: None,
        )

    def test_exec_new_and_stop_do_not_block_on_slow_usage(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            hb_bodies: list[dict[str, Any]] = []
            def req(_b: str, _m: str, path: str, body: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
                if path.endswith("/heartbeat"):
                    hb_bodies.append(dict(body or {}))
                return 200, {"ok": True}
            def runner(argv: list[str], _to: float, _si: str | None, **_kw: Any) -> tuple[int, str, str]:
                if "new" in argv:
                    return 0, "[colab] Created session.\n", ""
                if "stop" in argv:
                    return 0, "[colab] Session terminated.\n", ""
                if "sessions" in argv:
                    if len(hb_bodies) == 0:
                        return 0, "[labmon-pool-alice-a1] ep-1 | Hardware: T4 | Shape: STANDARD | Variant: GPU\n", ""
                    return 0, EMPTY + "\n", ""
                return 0, "", ""
            d = self._make_daemon(Path(td), requester=req, runner=runner)
            d.reconciled = True
            d._stats_fail_streak = 3
            d._stats_next_due = T0 + 240.0
            with mock.patch.object(CC, "MIN_INTERVAL", 0), \
                 mock.patch.object(CH, "read_colab_usage", side_effect=AssertionError("main thread must not read usage")), \
                 mock.patch.object(EP, "read_drive_quota", side_effect=AssertionError("main thread must not read drive")):
                ack_new = d._exec_new("new-1", {"session_name": "labmon-pool-alice-a1", "accel": "T4"}, 1)
                self.assertTrue(ack_new["ok"])
                self.assertTrue(d._stats_force and d._stats_wake.is_set())
                self.assertEqual((d._stats_fail_streak, d._stats_next_due), (0, 0.0))
                self.assertEqual(d._stats_wait_timeout(), 0.0)
                d._stats_wake.clear()
                d._stats_force = False
                d._stats_fail_streak = 2
                d._stats_next_due = T0 + 120.0
                ack_stop = d._exec_stop("stop-1", {"session_name": "labmon-pool-alice-a1", "origin_op_id": "new-1", "release_kind": "manual"}, 2)
                self.assertTrue(ack_stop["confirmed"])
                self.assertTrue(d._stats_force and d._stats_wake.is_set())
                self.assertEqual((d._stats_fail_streak, d._stats_next_due), (0, 0.0))
            self.assertEqual(len(hb_bodies), 2)
            self.assertTrue(all("usage" not in b for b in hb_bodies))

    def test_handle_command_unnamed_sample_refreshes_stats_async(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            hb_bodies: list[dict[str, Any]] = []
            def req(_b: str, _m: str, path: str, body: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
                if path.endswith("/heartbeat"):
                    hb_bodies.append(dict(body or {}))
                return 200, {"ok": True}
            d = self._make_daemon(Path(td), requester=req)
            d.reconciled = True
            fake_ack = {"op_id": "op-u1", "op": "new", "ok": True, "_sample": ([], "s-1", 1, T0)}
            with mock.patch.object(d, "_exec_new", return_value=fake_ack), \
                 mock.patch.object(CH, "read_colab_usage", side_effect=AssertionError("must be async")), \
                 mock.patch.object(EP, "read_drive_quota", side_effect=AssertionError("must be async")):
                d.handle_command({"op_id": "op-u1", "op": "new", "payload": {"session_name": "labmon-pool-alice-x1"}})
            self.assertTrue(d._stats_force and d._stats_wake.is_set())
            self.assertEqual(len(hb_bodies), 1)
            self.assertNotIn("usage", hb_bodies[0])

    def test_stats_proxy_change_interrupts_backoff(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            now = [T0]
            d = self._make_daemon(Path(td), clock=lambda: now[0], runner=CC.transport)
            d.reconciled = True
            states = [(1, False), (1, False), (1, True), (2, True)]
            with mock.patch.object(CC, "proxy_fingerprint", side_effect=states) as probe, \
                 mock.patch.object(d, "_refresh_cli_version"), \
                 mock.patch.object(CH, "read_colab_usage", return_value=(None, "失败", "proxy")) as read:
                for calls in (1, 1, 2, 3):
                    d._refresh_usage_and_drive_cache()
                    self.assertEqual(read.call_count, calls)
                    self.assertEqual(d._stats_fail_streak, 1)
                    self.assertEqual(d._stats_health["usage"]["fail_streak"], calls)
                    now[0] += 5
                self.assertEqual(d.send_heartbeat(sessions=[])[0], 200)
                self.assertEqual(probe.call_count, 4)

    def test_usage_and_drive_health_independent_and_sanitized(self):
        import tempfile

        now = [T0]
        replies = [(None, "private.invalid", "auth"), ({"balance": 0}, None, ""),
                   (None, "private.invalid", "proxy"), (None, None, "ok"), ({"balance": 1}, None, "")]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(CH, "_host_log") as log, \
             mock.patch.object(CH, "read_colab_usage", side_effect=replies), \
             mock.patch.object(EP, "read_drive_quota", side_effect=[{"total_gb": 20}, OSError("private.invalid")]) as drive:
            d = self._make_daemon(Path(td), pool_root="pool", drive_auth=mock.Mock(), clock=lambda: now[0])
            d.send_heartbeat(sessions=[], include_usage=True)
            self.assertEqual(d._last_usage_sync, T0)
            self.assertIsNone(d._stats_health["usage"]["last_success_at"])
            self.assertEqual(d._stats_health["usage"]["error_kind"], "auth")
            self.assertEqual(d._stats_health["drive"]["last_success_at"], T0)
            now[0] += 1
            d._refresh_usage_and_drive_cache(force=True)
            self.assertEqual(d._stats_health["usage"]["fail_streak"], 0)
            self.assertEqual(d._stats_health["usage"]["last_success_at"], T0 + 1)
            previous = d._stats_health["drive"]
            self.assertEqual((previous["error_kind"], previous["fail_streak"], previous["last_success_at"]), ("other", 1, T0))
            now[0] += 1
            d._refresh_usage_and_drive_cache(force=True, usage_only=True)
            self.assertEqual(d._stats_health["usage"]["error_kind"], "proxy")
            now[0] += 1
            self.assertFalse(d.handle_command(dict(op="usage", op_id="manual", payload={}))["ok"])
            self.assertEqual(d._stats_health["usage"]["fail_streak"], 2)
            self.assertEqual(d._stats_health["usage"]["last_success_at"], T0 + 1)
            now[0] += 1
            self.assertTrue(d.handle_command(dict(op="usage", op_id="again", payload={}))["ok"])
            self.assertEqual(d._stats_health["usage"]["last_success_at"], T0 + 4)
            self.assertEqual(d._stats_health["drive"], previous)
            self.assertEqual(drive.call_count, 2)
            self.assertNotIn("private.invalid", str(log.mock_calls))
            self.assertIn("连续失败=2", str(log.mock_calls))

    def test_drive_quota_error_is_visible_only_to_stats_caller(self):
        import tempfile

        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        with tempfile.TemporaryDirectory() as td, mock.patch.object(CD, "_quota_client") as client:
            auth = mock.Mock()
            client.return_value.get_about_quota.side_effect = CD.DriveAuthError("token_expired")
            self.assertIsNone(CD.read_drive_quota(auth_provider=auth, quiet=True))
            d = self._make_daemon(Path(td), pool_root="pool", drive_auth=auth)
            d._refresh_usage_and_drive_cache(force=True)
            self.assertEqual(d._stats_health["drive"]["error_kind"], "auth")
            self.assertEqual(d._stats_health["usage"]["error_kind"], "other")

    def test_stats_backoff_progression_and_reset(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            now = [T0]
            calls = [0]
            def fail_usage(*_a: Any, **_kw: Any) -> tuple[None, str, str]:
                calls[0] += 1
                return None, "timeout", "timeout"
            d = self._make_daemon(Path(td), clock=lambda: now[0])
            d.reconciled = True
            delays: list[float] = []
            with mock.patch.object(CH, "read_colab_usage", side_effect=fail_usage):
                for _ in range(6):
                    d._refresh_usage_and_drive_cache(force=False)
                    delays.append(d._stats_next_due - now[0])
                    self.assertEqual(d._stats_wait_timeout(), CC.PROXY_TTL)
                    d._stats_wake.clear()
                    self.assertEqual(d.send_heartbeat(sessions=[], include_usage=False)[0], 200)
                    self.assertFalse(d._stats_wake.is_set())
                    prev_calls = calls[0]
                    d._refresh_usage_and_drive_cache(force=False)
                    self.assertEqual(calls[0], prev_calls)
                    now[0] = d._stats_next_due
            self.assertEqual(delays, [60.0, 120.0, 120.0, 120.0, 120.0, 120.0])
            d._request_stats_refresh()
            self.assertEqual((d._stats_fail_streak, d._stats_next_due, d._stats_force), (0, 0.0, True))
            self.assertEqual(d._stats_wait_timeout(), 0.0)
            with mock.patch.object(CH, "read_colab_usage", return_value=({"balance": 12.0}, None, "ok")):
                d._refresh_usage_and_drive_cache(force=False)
            self.assertEqual((d._stats_fail_streak, d._stats_next_due, d._stats_force), (0, 0.0, False))
            self.assertEqual(d._pending_usage, {"balance": 12.0})

    def test_stats_backoff_on_drive_failure_and_concurrent_force(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            d = self._make_daemon(Path(td), pool_root="labmon-pool", drive_auth=mock.Mock())
            with mock.patch.object(CH, "read_colab_usage", return_value=({"balance": 9.0}, None, "ok")), \
                 mock.patch.object(EP, "read_drive_quota", side_effect=OSError("drive down")):
                d._refresh_usage_and_drive_cache(force=True)
            self.assertEqual(d._pending_usage, {"balance": 9.0})
            self.assertEqual((d._stats_fail_streak, d._stats_next_due), (1, T0 + 60.0))

            d._stats_fail_streak = 0
            d._stats_next_due = 0.0
            def slow_fail_then_force(*_a: Any, **_kw: Any) -> tuple[None, str, str]:
                d._request_stats_refresh()
                return None, "timeout", "timeout"
            with mock.patch.object(CH, "read_colab_usage", side_effect=slow_fail_then_force):
                d._refresh_usage_and_drive_cache(force=False, usage_only=True)
            self.assertEqual((d._stats_fail_streak, d._stats_next_due, d._stats_force), (0, 0.0, True))

    def test_drive_failure_retries_at_backoff_even_after_usage_saved(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            now = [T0]
            usage_calls = [0]
            drive_calls = [0]
            def ok_usage(*_a: Any, **_kw: Any) -> tuple[dict[str, float], None, str]:
                usage_calls[0] += 1
                return {"balance": 9.0}, None, "ok"
            def flaky_drive(*_a: Any, **_kw: Any) -> dict[str, Any]:
                drive_calls[0] += 1
                if drive_calls[0] == 1:
                    raise OSError("drive down")
                return {"total_gb": 100.0, "scan": {"pool_summary": {"shared": 10, "by_user": {}, "trash": 0}}}
            d = self._make_daemon(
                Path(td), pool_root="labmon-pool", drive_auth=mock.Mock(), clock=lambda: now[0],
                requester=lambda *_a: (200, {"ok": True, "usage_saved": True, "drive_saved": True}),
            )
            d.reconciled = True
            with mock.patch.object(CH, "read_colab_usage", side_effect=ok_usage), \
                 mock.patch.object(EP, "read_drive_quota", side_effect=flaky_drive):
                d._refresh_usage_and_drive_cache(force=False)
                self.assertEqual((usage_calls[0], drive_calls[0], d._stats_next_due), (1, 1, T0 + 60.0))
                self.assertEqual(d.send_heartbeat(sessions=[], include_usage=False)[0], 200)
                self.assertEqual(d._last_usage_sync, T0)
                now[0] = T0 + 30.0
                d._stats_wake.clear()
                self.assertEqual(d._stats_wait_timeout(), CC.PROXY_TTL)
                self.assertEqual(d.send_heartbeat(sessions=[], include_usage=False)[0], 200)
                self.assertFalse(d._stats_wake.is_set())
                d._refresh_usage_and_drive_cache(force=False)
                self.assertEqual((usage_calls[0], drive_calls[0]), (1, 1))
                now[0] = T0 + 60.0
                self.assertEqual(d._stats_wait_timeout(), 0.0)
                self.assertEqual(d.send_heartbeat(sessions=[], include_usage=False)[0], 200)
                self.assertTrue(d._stats_wake.is_set())
                d._refresh_usage_and_drive_cache(force=False)
                self.assertEqual((usage_calls[0], drive_calls[0]), (2, 2))
                self.assertEqual((d._stats_fail_streak, d._stats_next_due), (0, 0.0))
                self.assertIsNotNone(d._pending_drive_summary)
                self.assertEqual(d.send_heartbeat(sessions=[], include_usage=False)[0], 200)
                now[0] = T0 + 120.0
                d._refresh_usage_and_drive_cache(force=False)
                self.assertEqual((usage_calls[0], drive_calls[0]), (2, 2))

    def test_ack_failure_only_blocks_its_instance_and_generation(self):
        import tempfile

        seen = []
        def request(base, method, path, body, timeout):
            if method == "POST":
                seen.append(body["op_id"])
                return (503 if body["op_id"] == "a" else 200), {}
            self.assertIn("pending_acks=", path)
            return 200, dict(commands=[
                dict(op_id=oid, op="stop", payload=dict(instance_id=iid), control_gen=gen)
                for oid, iid, gen in (("again", "one", 4), ("same-gen", "three", 1), ("free", "two", 5))])

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        d = self._make_daemon(root, requester=request)
        for oid, iid, gen in (("a", "one", 1), ("b", "one", 2), ("c", "two", 3)):
            d.state.queue_pending_ack(oid, dict(op="stop", op_id=oid, instance_id=iid, control_gen=gen), now=T0)
        d = self._make_daemon(root, requester=request)
        d.reconciled = True
        with mock.patch.object(d, "handle_command", side_effect=lambda c: c["op_id"]):
            self.assertEqual(d.poll_once(), ["free"])
        self.assertEqual(seen, ["a", "c"])
        self.assertEqual([oid for oid, _ in d.state.pending_ack_items()], ["a", "b"])
        with mock.patch.object(d.transport, "request", return_value=(200, {})) as send:
            self.assertEqual(d._flush_pending_acks(), 2)
        self.assertEqual([c.args[2]["op_id"] for c in send.call_args_list], ["a", "b"])

    def test_flush_pending_acks_keeps_pool_barrier_after_instance_failure(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            codes = {"op-1": 500, "op-2": 200, "op-3": 503, "op-4": 200}
            seen: list[str] = []
            def req(_b: str, _m: str, path: str, body: dict[str, Any] | None, _to: float) -> tuple[int, dict[str, Any]]:
                if path == "/api/colab/provider/ack":
                    op_id = str((body or {}).get("op_id") or "")
                    seen.append(op_id)
                    return codes[op_id], {}
                raise AssertionError(f"unexpected path: {path}")
            d = self._make_daemon(Path(td), requester=req)
            d.reconciled = True
            for op_id in ("op-1", "op-2"):
                d.state.queue_pending_ack(op_id, dict(op_id=op_id, op="stop", instance_id=op_id, ok=True), now=T0)
            self.assertEqual(d._flush_pending_acks(), 1)
            self.assertEqual(seen, ["op-1", "op-2"])
            self.assertEqual([k for k, _ in d.state.pending_ack_items()], ["op-1"])
            # 创建无实例标识，不能越过早先的停卡，后续也不得越过创建。
            for op_id in ("op-3", "op-4"):
                d.state.queue_pending_ack(op_id, dict(op_id=op_id, op="new", ok=True), now=T0)
            seen.clear()
            codes["op-1"] = 0
            self.assertEqual(d.poll_once(), [])
            self.assertEqual(seen, ["op-1"])
            self.assertEqual([k for k, _ in d.state.pending_ack_items()], ["op-1", "op-3", "op-4"])
            seen.clear()
            codes["op-1"] = 200
            self.assertEqual(d.poll_once(), [])
            self.assertEqual(seen, ["op-1", "op-3"])
            self.assertEqual([k for k, _ in d.state.pending_ack_items()], ["op-3", "op-4"])


class ColabPendingCreateTest(MediumTest):
    """真实领单、供给端落盘、回执与看板事务，只替代 CLI 和 HTTP。"""

    def setUp(self):
        self.pid, self.owner, self.token = _seed_pool_env(self)
        self.now = T0 + 1
        self.path = self.tmp / "provider.json"
        self.calls = []
        self.live = []
        self.result = (1, "", "ENOSPC: failed to save session")
        self.drop_ack = self.list_failed = False
        self.restart()
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "demo | echo ok # max_cu=3", self.owner, t=self.now)
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.cmd = self.poll("new")
        self.oid = self.cmd["op_id"]
        self.name = self.cmd["payload"]["session_name"]

    def restart(self):
        self.daemon = CH.ColabHostDaemon(
            pool_id=self.pid, urls=["http://127.0.0.1"], token=self.token, state_path=self.path,
            runner=self.runner, requester=self.request, clock=lambda: self.now, sleep=lambda _: None)
        self.assertTrue(self.daemon.reconcile_on_startup()["ok"])

    def runner(self, argv, timeout, stdin, *, env=None):
        if argv[1] == "sessions":
            if self.list_failed:
                return 1, "", "invalid list"
            return 0, "".join(f"[{name}] {ep} | Hardware: A100 | Shape: HIGH_RAM\n" for name, ep in self.live) or EMPTY, ""
        if argv[1] == "usage":
            return 0, "Current balance: 90 CU\n", ""
        if argv[1] == "version":
            return 0, "colab 0.8.1", ""
        if "-c" in argv:
            call = json.loads(stdin)
            self.calls.append(call["action"])
            self.assertEqual((call["action"], call["endpoint"]), ("stop", "ep-demo"))
            self.live.clear()
            return 0, json.dumps(["ok", ""]), ""
        self.calls.append(argv[1])
        self.assertEqual(argv[1], "new")
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def request(self, base, method, path, body, timeout):
        self.now += 1
        if path.endswith("/heartbeat"):
            return 200, CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now)
        self.assertTrue(path.endswith("/ack"))
        reply = CLP.handle_provider_ack(self.pid, body, provider_id="p1", t=self.now)
        return (503, {}) if self.drop_ack else (200, reply)

    def poll(self, op):
        cmds = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual([x["op"] for x in cmds], [op])
        return cmds[0]

    def task(self):
        return CLP.get_provider_state(self.owner.name)["grab"]["tasks"][0]

    def occupancy(self):
        from labmon.colab_pool.billing import _reserved_cu_in_conn
        grab = CLP.get_provider_state(self.owner.name)["grab"]
        with DB.colab_read_conn() as conn:
            return (CLP._occupied_pool_slots_in_conn(conn, self.pid, grab, self.now),
                    _reserved_cu_in_conn(conn, self.pid, self.now))

    def assert_pending(self):
        state = CH.ProviderLocalState(self.path, self.pid)
        self.assertFalse(state.inflight_items())
        self.assertIsNone(state.completed_result(self.oid))
        evidence = state.data["pending_creates"][self.oid]
        self.assertEqual(evidence["session_name"], self.name)
        self.assertEqual(evidence["ack"]["op_id"], self.oid)
        self.assertTrue(evidence["ack"]["error_kind"])
        self.assertTrue(evidence["started_at"])
        task = self.task()
        self.assertEqual(task["status"], "needs_reconcile")
        self.assertTrue(task["attempt"]["submit_sent"])
        self.assertFalse(task["attempt"]["refused"])
        self.assertEqual(self.occupancy(), (1, 3))
        self.assertEqual(self.calls, ["new"])

    def test_invalid_accel_refused_before_cli(self):
        self.cmd["payload"]["accel"] = "invalid"
        self.assertEqual(self.daemon.handle_command(self.cmd)["error_kind"], "config")
        self.assertEqual(self.task()["status"], "tripped")
        self.assertFalse(self.calls)
        self.assertTrue(self.task()["attempt"]["refused"])
        self.assertFalse(self.daemon.state.pending_creates())
        self.assertEqual(self.occupancy(), (0, 0))

    def test_missing_cli_waits_for_owner_repair(self):
        self.result = FileNotFoundError("CLI")
        self.daemon.handle_command(self.cmd)
        self.assertTrue(self.task()["attempt"]["refused"])
        self.assertEqual(self.occupancy(), (0, 0))
        self.assertTrue(self.daemon.state.completed_result(self.oid))
        self.now += 181
        self.daemon.send_heartbeat()
        self.assertEqual(self.task()["status"], "tripped")
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        CLP.control_colab_grab_task(self.pid, "resume", self.task()["id"], who=self.owner, t=self.now)
        self.now += 181
        self.daemon.send_heartbeat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertNotEqual(self.poll("new")["op_id"], self.oid)

    def test_timeout_replay_and_confirmed_absence(self):
        self.result = CH.subprocess.TimeoutExpired(["new"], 90)
        self.drop_ack = True
        self.daemon.handle_command(self.cmd)
        self.assertTrue(self.daemon.state.pending_ack_items())
        self.assert_pending()
        self.drop_ack = False
        self.daemon._flush_pending_acks()
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.daemon.handle_command(self.poll("sessions"))
        self.assertEqual(self.task()["status"], "waiting")
        self.assertEqual(self.occupancy(), (0, 0))
        self.assertFalse(self.daemon.state.pending_creates())
        self.restart()
        self.assertNotIn(self.oid, self.daemon.state.data["pending_creates"])
        self.daemon.handle_command(self.cmd)
        self.assertEqual(self.calls, ["new"])
        self.assertEqual(self.task()["status"], "waiting")

    def test_save_failure_requires_manual_stop_by_exact_endpoint(self):
        self.live = [(self.name, "ep-demo")]
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.daemon.handle_command(self.poll("sessions"))
        self.now += 180
        self.restart()
        self.check_manual("同名")
        with self.assertRaises(CLP.ColabPoolError):
            CLP.stop_manual_session(self.pid, self.name, who=self.owner, t=self.now)
        with self.assertRaises(CLP.ColabPoolError):
            CLP.stop_manual_session(self.pid, self.name, endpoint="ep-other", who=self.owner, t=self.now)
        self.manual_stop(self.name)

    def check_manual(self, reason):
        self.assert_pending()
        self.assertIn("请池主", self.task()["last_note"])
        self.assertIn("「重新核对」", self.task()["last_note"])
        self.assertIn(reason, self.task()["last_note"])
        self.assertFalse(self.daemon.state.managed_sessions())
        self.assertFalse(CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"])
        view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertTrue(view["manual_sessions"][0]["stoppable"])
        self.assertTrue(view["grab_progress"]["has_reconcile_attention"])
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])

    def manual_stop(self, name):
        CLP.stop_manual_session(self.pid, name, endpoint="ep-demo", who=self.owner, t=self.now)
        with mock.patch.object(CC, "assignment_python", return_value=Path("cli-python")):
            self.assertTrue(self.daemon.handle_command(self.poll("stop"))["confirmed"])
        self.assertEqual(self.calls, ["new", "stop"])
        self.assertEqual(self.occupancy(), (0, 0))
        self.assertFalse(self.daemon.state.data["pending_creates"])

    def test_owner_adopts_pending_web_card_in_only_slot(self):
        CLP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner, t=self.now)
        self.live = [("?", "ep-demo")]
        self.daemon.handle_command(self.cmd)
        self.daemon.handle_command(self.poll("sessions"))
        self.daemon.send_heartbeat()
        self.check_manual("未命名的网页实例")
        view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertTrue(view["manual_sessions"][0]["adoptable"])
        with mock.patch.object(CLP.util, "now", return_value=self.now):
            pool, = CLP.overview_pools_for_user(self.owner, snap={"generated": self.now})
        self.assertTrue(pool["manual_sessions"][0]["adoptable"])
        for action in (CLP.adopt_manual_session, CLP.stop_manual_session):
            with self.assertRaises(CLP.ColabPoolError) as denied:
                action(self.pid, endpoint="ep-demo", who=None, t=self.now)
            self.assertEqual(denied.exception.code, 403)
        result = CLP.adopt_manual_session(self.pid, endpoint="ep-demo", who=self.owner, t=self.now)
        self.assertEqual(result["card"]["state"], "launching")
        self.assertEqual(self.task()["status"], "done")
        self.assertNotIn("manual_endpoint", self.task()["attempt"])
        self.assertEqual(self.occupancy(), (1, 3))
        self.assertTrue(CLP.adopt_manual_session(self.pid, endpoint="ep-demo", who=self.owner, t=self.now)["already_adopted"])
        replay = CLP.handle_grab_new_result(self.pid, self.oid, {"ok": True}, t=self.now)
        self.assertTrue(replay["idempotent_replay"])
        self.daemon.send_heartbeat()
        self.assertFalse(self.daemon.state.pending_creates())
        self.assertEqual(self.calls, ["new"])
        cmd = self.poll("launch_worker")
        identity = {k: cmd["payload"][k] for k in ("session_name", "endpoint", "instance_id", "adopted", "attach_by")}
        self.daemon.state.mark_inflight(cmd["op_id"], dict(identity, op="launch_worker"))
        self.daemon.send_heartbeat()
        status = AG.provider_status(self.pid, t=self.now)
        self.assertTrue(status["sessions_complete"] and status["reconciled"])
        self.assertEqual(status["unnamed_session_count"], 0)
        self.assertEqual(self.occupancy(), (1, 3))

    def test_web_stop_ack_requires_fresh_absence_before_retry(self):
        self.live = [("?", "ep-demo")]
        self.daemon.handle_command(self.cmd)
        self.daemon.handle_command(self.poll("sessions"))
        self.daemon.send_heartbeat()
        self.check_manual("未命名的网页实例")
        CLP.stop_manual_session(self.pid, endpoint="ep-demo", who=self.owner, t=self.now)
        cmd = self.poll("stop")
        ack = dict(op_id=cmd["op_id"], op="stop", session_name=cmd["payload"]["session_name"],
                   endpoint="ep-demo", manual_stop=True, ok=True, confirmed=True)
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertEqual(self.occupancy(), (1, 3))
        self.assertEqual(self.task()["status"], "needs_reconcile")
        for action in (CLP.adopt_manual_session, CLP.stop_manual_session):
            with self.assertRaises(CLP.ColabPoolError):
                action(self.pid, endpoint="ep-demo", who=self.owner, t=self.now)
        self.live.clear()
        self.daemon.send_heartbeat()
        self.assertEqual(self.occupancy(), (0, 0))
        self.assertNotIn("manual_endpoint", self.task().get("attempt") or {})
        self.assertNotEqual(self.task()["status"], "needs_reconcile")
        self.assertEqual(self.calls, ["new"])

    def test_multiple_web_candidates_and_inflight_keep_reservation(self):
        CLP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner, t=self.now)
        self.live = [("?", "ep-demo"), ("?", "ep-other")]
        self.daemon.handle_command(self.cmd)
        self.daemon.handle_command(self.poll("sessions"))
        self.daemon.send_heartbeat()
        self.check_manual("未命名的网页实例")
        view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertFalse(any(s["adoptable"] for s in view["manual_sessions"]))
        for ep in ("ep-demo", "ep-other"):
            with self.assertRaises(CLP.ColabPoolError):
                CLP.adopt_manual_session(self.pid, endpoint=ep, who=self.owner, t=self.now)
        self.live.pop()
        self.daemon.state.mark_inflight(self.oid, dict(op="new", session_name=self.name))
        self.daemon.send_heartbeat()
        status = AG.provider_status(self.pid, t=self.now)
        self.assertIn(self.oid, status["inflight_ops"])
        for action in (CLP.adopt_manual_session, CLP.stop_manual_session):
            with self.assertRaises(CLP.ColabPoolError):
                action(self.pid, endpoint="ep-demo", who=self.owner, t=self.now)
        self.assertEqual(self.occupancy(), (1, 3))
        self.assertEqual(self.calls, ["new"])

    def test_503_recovers_named_vm_without_second_new(self):
        self.result = (1, "", "HTTP 503 Service Unavailable")
        self.live = [(self.name, "ep-demo")]
        with mock.patch.object(self.daemon, "runner", wraps=self.runner) as run:
            ack = self.daemon.handle_command(self.cmd)
        self.assertTrue(ack["ok"])
        self.assertEqual([c.args[0][1] for c in run.call_args_list if c.args[0][1] in ("new", "sessions")], ["new", "sessions"])
        self.assertEqual((ack["session_name"], ack["endpoint"]), (self.name, "ep-demo"))
        self.assertFalse(self.daemon.state.pending_creates())
        self.assertEqual(self.daemon.state.managed_sessions()[self.name]["origin_op_id"], self.oid)
        card = CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"][self.name]
        self.assertEqual((card["origin_op_id"], card["endpoint"]), (self.oid, "ep-demo"))
        self.daemon.handle_command(self.cmd)
        self.assertEqual(self.calls, ["new"])

    def check_503_refusal(self, response):
        self.result = (1, "", "HTTP 503 after 5 seconds")
        def runner(argv, timeout, stdin, *, env=None):
            if argv[1] != "sessions":
                return self.runner(argv, timeout, stdin)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
            if isinstance(response, Exception):
                raise response
            return response
        self.daemon.mono_ns = iter([0, 4_999_999_999]).__next__
        with mock.patch.object(self.daemon, "runner", side_effect=runner) as run:
            ack = self.daemon.handle_command(self.cmd)
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["new", "sessions"])
        self.assertEqual((ack["error_kind"], ack["http_code"]), ("unavailable", 503))
        self.assertEqual(ack["assign_ms"], 4999)
        self.assertEqual(self.task()["status"], "waiting")
        self.assertTrue(self.task()["attempt"]["refused"])
        self.assertFalse(self.daemon.state.pending_creates())
        self.assertEqual(self.occupancy(), (0, 0))
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])

    def test_503_empty_check_returns_refusal(self):
        self.check_503_refusal((0, EMPTY, ""))

    def test_503_ignores_unrelated_sessions(self):
        self.check_503_refusal((0, "[other] ep-other | Hardware: A100", ""))

    def test_503_check_does_not_retry_transient_failure(self):
        self.check_503_refusal((1, "", "HTTP 503"))

    def test_503_check_timeout_returns_refusal(self):
        self.check_503_refusal(CH.subprocess.TimeoutExpired(["colab", "sessions"], 5))

    def test_503_denylist_trips_account_without_another_cli_call(self):
        self.result = (1, "", 'HTTP 503 {"outcome":5}')
        with mock.patch.object(self.daemon, "runner", wraps=self.runner) as run:
            ack = self.daemon.handle_command(self.cmd)
        run.assert_called_once()
        self.assertEqual(ack["error_kind"], "account_disabled")
        self.assertFalse(self.daemon.state.pending_creates())
        view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        task, = view["grab_progress"]["tasks"]
        self.assertEqual((task["status"], task["trip_kind"], task["backoff_stage"]), ("tripped", "account_disabled", 0))
        self.assertIn("账号风控", task["last_err"])
        self.assertIn("黑名单", task["last_err"])
        self.now += 3600
        self.daemon.send_heartbeat()
        self.assertFalse(CLP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"])
        self.assertEqual(self.calls, ["new"])

    def test_503_never_claims_existing_endpoint_by_new_name(self):
        self.daemon.send_heartbeat(sessions=[dict(name="other", endpoint="ep-demo", accel="A100")])
        self.result = (1, "", "HTTP 503")
        self.live = [(self.name, "ep-demo")]
        ack = self.daemon.handle_command(self.cmd)
        self.assertFalse(ack["ok"])
        self.assertFalse(self.daemon.state.managed_sessions())
        self.assert_pending()
        self.assertEqual(self.task()["last_reason"], "identity_conflict")

    def test_503_with_anonymous_endpoint_cannot_reopen(self):
        self.result = (1, "", "HTTP 503")
        self.live = [("?", "ep-demo")]
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.assertEqual(self.task()["last_reason"], "anonymous_endpoint")
        self.daemon.handle_command(self.poll("sessions"))
        self.now += 180
        self.restart()
        self.check_manual("未命名的网页实例")

    def test_success_with_only_anonymous_endpoint_can_recover(self):
        self.result = (0, "", "")
        self.live = [("?", "ep-demo")]
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.restart()
        self.daemon.handle_command(self.poll("sessions"))
        self.daemon.send_heartbeat()
        self.check_manual("未命名的网页实例")
        self.manual_stop("")

    def test_success_first_list_failed_then_restart_binds_original_op(self):
        self.result = (0, "", "")
        self.list_failed = True
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.list_failed = False
        self.live = [(self.name, "ep-demo")]
        self.restart()
        self.assertEqual(self.calls, ["new"])
        self.assertFalse(self.daemon.state.data["pending_creates"])
        self.assertEqual(self.daemon.state.managed_sessions()[self.name]["origin_op_id"], self.oid)
        card = CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"][self.name]
        self.assertEqual((card["origin_op_id"], card["endpoint"], card["state"]), (self.oid, "ep-demo", "launching"))
        self.daemon.handle_command(self.cmd)
        self.assertEqual(self.calls, ["new"])

    def test_crash_before_result_is_not_creation_proof(self):
        self.daemon.state.mark_inflight(self.oid, dict(op="new", session_name=self.name, started_at=self.now))
        self.live = [(self.name, "ep-demo")]
        self.restart()
        self.assertFalse(self.daemon.state.managed_sessions())
        self.assertIn("请池主", self.task()["last_note"])
        self.assertIn("「重新核对」", self.task()["last_note"])
        self.daemon.handle_command(self.cmd)
        self.assertFalse(self.calls)

    def test_legacy_success_without_endpoint_does_not_block_anonymous_recovery(self):
        state = self.daemon.state
        state.mark_inflight(self.oid, dict(op="new", session_name=self.name, started_at=self.now))
        state.note_managed_session(self.name, dict(managed=True, origin_op_id=self.oid))
        legacy = json.loads(self.path.read_text())
        legacy.pop("pending_creates")
        self.path.write_text(json.dumps(legacy))
        self.live = [("?", "ep-demo")]
        self.restart()
        self.daemon.send_heartbeat()
        self.assertIn("未命名的网页实例", self.task()["last_note"])
        self.assertTrue(self.daemon.state.pending_creates()[self.oid]["cli_succeeded"])
        self.assertFalse(self.daemon.state.managed_sessions())
        self.live = [(self.name, "ep-demo")]
        self.daemon.send_heartbeat()
        self.assertFalse(self.daemon.state.pending_creates())
        self.assertEqual(self.daemon.state.managed_sessions()[self.name]["origin_op_id"], self.oid)
        self.assertFalse(self.calls)

    def test_unverified_success_ack_keeps_reservation(self):
        reply = CLP.handle_provider_ack(self.pid, dict(op="new", op_id=self.oid, ok=True, session_name=self.name),
                                        provider_id="p1", t=self.now)
        self.assertEqual(reply["detail"]["action"], "needs_reconcile")
        self.assertEqual(self.occupancy(), (1, 3))
        self.assertFalse(CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"])

    def test_success_ack_lost_before_board_receives_it(self):
        self.result = (0, "", "")
        self.live = [(self.name, "ep-demo")]
        self.daemon.transport._requester = lambda *args: (503, {})
        self.assertTrue(self.daemon.handle_command(self.cmd)["ok"])
        self.assertEqual(self.task()["status"], "submitting")
        self.restart()
        self.daemon.handle_command(self.cmd)
        self.assertEqual(self.calls, ["new"])
        self.assertEqual(self.poll("launch_worker")["payload"]["session_name"], self.name)
        self.assertFalse(self.daemon.state.pending_ack_items())

    def test_timeout_then_trusted_binding_cannot_transfer_to_replacement(self):
        self.result = CH.subprocess.TimeoutExpired(["new"], 90)
        self.daemon.handle_command(self.cmd)
        self.assert_pending()
        self.daemon.state.note_managed_session(self.name, dict(managed=True, endpoint="ep-original", origin_op_id=self.oid))
        self.live = [(self.name, "ep-other")]
        self.daemon.send_heartbeat()
        self.assertIn("请池主", self.task()["last_note"])
        self.assertIn("「重新核对」", self.task()["last_note"])
        self.assert_pending()
        self.live = [(self.name, "ep-original")]
        self.daemon.send_heartbeat()
        self.assertFalse(self.daemon.state.pending_creates())
        card = CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"][self.name]
        self.assertEqual((card["origin_op_id"], card["endpoint"]), (self.oid, "ep-original"))
        self.assertEqual(self.calls, ["new"])

    def test_only_exact_saved_endpoint_can_recover_missing_name(self):
        self.daemon.handle_command(self.cmd)
        self.daemon.state.note_managed_session(self.name, dict(managed=True, endpoint="ep-known", origin_op_id=self.oid))
        self.live = [("?", "ep-known")]
        self.restart()
        self.assertFalse(self.daemon.state.pending_creates())
        card = CLP.get_provider_state(self.owner.name)["grab"]["warm_cards"][self.name]
        self.assertEqual((card["origin_op_id"], card["endpoint"]), (self.oid, "ep-known"))
        self.assertEqual(self.calls, ["new"])
