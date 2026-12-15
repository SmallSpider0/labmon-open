"""Colab 后端契约，全部使用离线文件与进程替身。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from labmon import agent as AG, colab_cli as CC, colab_relay as CR, dist, ephemeral as EP
from labmon import labmon_agent as LA, collect, projects, state, store as DB, users
from tests import fixtures as FX
from tests.sizes import SmallTest, MediumTest


class AdapterTest(SmallTest):
    def test_read_only_backoff(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for entry in ("launch_check", "relay_probe", "launch_detached", "relay_signal", ""):
            for cause in ("429", "502", "503", "504", "SSL EOF"):
                calls = mock.Mock(return_value=(1, "", cause))
                waits = []
                CC.colab(calls, ["colab", "exec"], 10, entry=entry, wait=waits.append)
                safe = entry in ("launch_check", "relay_probe")
                self.assertEqual(calls.call_count, 3 if safe else 1)
                self.assertEqual(waits, list(CC.BACKOFF) if safe else [])
        for cause, kind in (("412", "capacity"), ("400", "ineligible"), ("429", "limited"),
                            ("network is unreachable", "offline"), ("session not found", "reclaimed"),
                            ("SSL: CERTIFICATE VERIFY FAILED", "other")):
            self.assertEqual(CC.classify_error(cause), kind)

    def test_mutations_never_retry_even_with_probe_label(self):
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for op in ("create", "upload", "stop"):
            runner = mock.Mock(return_value=(1, "", "503"))
            CC.colab(runner, ["colab", op], 5, entry="launch_check", wait=self.fail)
            runner.assert_called_once()
        with mock.patch.object(CC, "transport", return_value=(1, "", "429")) as call:
            CC.run(["rclone", "cleanup", "demo:"], timeout=5)
            call.assert_called_once()

    def test_proxy_reload_respects_explicit_env(self):
        scan = "HTTPEnable : 1\nHTTPProxy : proxy.example\nHTTPPort : 8080\n"
        scan += "HTTPSEnable : 1\nHTTPSProxy : proxy.example\nHTTPSPort : 8080\n"
        scan += "SOCKSEnable : 1\nSOCKSProxy : tunnel.example\nSOCKSPort : 1080\nExceptionsList : <array> {\n0 : *.example\n}"
        self.enterContext(mock.patch.object(CC.sys, "platform", "darwin"))
        self.enterContext(mock.patch.object(CC, "_proxy_cache", (0, {})))
        read = self.enterContext(mock.patch.object(subprocess, "check_output", side_effect=[scan, ""]))
        with mock.patch.object(CC, "PROXY_TTL", 60):
            env = CC.process_env({"http_proxy": "explicit", "LABMON_TOKEN": "fake"})
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("LABMON_TOKEN", env)
            self.assertEqual(env["HTTPS_PROXY"], "http://proxy.example:8080")
            self.assertEqual(env["ALL_PROXY"], "socks5://tunnel.example:1080")
            self.assertEqual(env["NO_PROXY"], ".example")
            self.assertIn("HTTP_PROXY", CC.process_env({}))
            read.assert_called_once()
        CC._proxy_cache = (0, {})
        self.assertNotIn("HTTPS_PROXY", CC.process_env({}))

    def test_install_python_order(self):
        with mock.patch.object(dist, "wheel", return_value=("demo.whl", b"", "a" * 40)):
            _, script = dist.install_sh("https://board.example", None, True, None)
        order = next(s.strip() for s in (FX.ROOT / "install.sh").read_text().splitlines() if "for cand in" in s)
        self.assertIn(order, script)


class CredentialTest(MediumTest):
    def test_session_cooldown_is_independent(self):
        self.enterContext(mock.patch.object(CC, "_last", {}))
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0.03))
        starts = []

        def runner(argv, timeout, source):
            starts.append(time.monotonic())
            self.assertTrue(CC._sessions[CC._session(argv)].locked())
            return 0, "", ""

        for sid in ("a", "b", "a"):
            CC.colab(runner, ["colab", "exec", "-s", sid], 10)
        self.assertEqual(set(CC._last), {("", "a"), ("", "b")})
        self.assertGreaterEqual(starts[2] - starts[0], 0.029)

    def test_upload_and_remote_unlink(self):
        root = FX.isolated(self)
        history = root / "history"
        marker = "synthetic-marker-for-test"
        env = {"LABMON_AGENT_TOKEN": marker, "LABMON_TOKEN": marker}
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for mode in ("ok", "invalid", "spawn_error", "upload_error", "lost_reply"):
            paths = []
            log = io.StringIO()

            def runner(argv, timeout, source):
                with history.open("a") as stream:
                    stream.write(repr((argv, source)))
                if "upload" in argv:
                    local = Path(argv[-2])
                    self.assertEqual(local.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads(local.read_text()), env)
                    self.assertTrue(argv[-1].startswith("/content/.labmon_env_"))
                    dest = root / Path(argv[-1]).name
                    paths.extend([local, dest])
                    dest.write_bytes(b"{" if mode == "invalid" else local.read_bytes())
                    return int(mode == "upload_error"), "", marker
                self.assertFalse(paths[0].exists())
                if mode == "lost_reply" and "launch_detached" in source:
                    return 1, marker, marker
                exec(source.replace(argv_prefix, str(root) + "/"), {})
                return 0, log.getvalue(), ""

            def spawn(*args, **kwargs):
                self.assertFalse(paths[1].exists())
                self.assertEqual(kwargs["env"]["LABMON_AGENT_TOKEN"], marker)
                if mode == "spawn_error":
                    raise ValueError(marker)
                return mock.Mock(pid=99999999)

            argv_prefix = "/content/"
            with redirect_stdout(log), redirect_stderr(log), mock.patch.object(subprocess, "Popen", side_effect=spawn):
                try:
                    res = CR.exec_remote(runner, "colab", "launch_detached", {"env": env, "argv": ["demo"], "log": str(root / "out")})
                    self.assertEqual("error" in res, mode != "ok")
                    self.assertNotIn(mode, ("lost_reply", "upload_error"))
                except CR.ProbeError as exc:
                    self.assertIn(mode, ("lost_reply", "upload_error"))
                    self.assertNotIn(marker, str(exc))
            self.assertFalse(any(p.exists() for p in paths))
            self.assertNotIn(marker, history.read_text() + log.getvalue())
        with self.assertRaises(ValueError):
            CR.build_remote_py_source("launch_detached", {"env": env})


class ReleaseTest(MediumTest):
    def setUp(self):
        self.root = FX.isolated(self)
        projects.put_config("demo", 'id = "demo"\n', {}, None, owner="tester")

    def test_push_snapshot_usage_attempt(self):
        t = 1800000000.0
        job = dict(id="train", status="running", attempt_id="new", start_ts=t - 10)
        body = dict(project="demo", host_id="example", instance_id="first", client_t=t, jobs=[job])
        EP.push(body, who="tester", t=t)
        probe, _ = EP.as_probe("example", t=t)
        _, jobs = collect.parse_ephemeral_queue(probe["queues"]["ephemeral:example"], t)
        self.assertEqual(jobs[0]["attempt_id"], "new")
        job.update(status="done", end_ts=t+10)
        EP.push(dict(body, client_t=t+10), who="tester", t=t+10)
        self.assertEqual(DB.query_usage(name="train", attempt_id="old"), [])
        [(host, row)] = DB.query_usage(name="train", attempt_id="new")
        self.assertEqual((host, row["st"], row["attempt_id"]), ("example", "done", "new"))

    def test_real_history_flush_before_release(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        hid = "example"
        result, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="first"), who="tester")
        headers = {"Authorization": "Bearer " + result["agent_token"]}
        sent = []

        def sync(body, status, probe, degraded):
            sent.append((len(body["usage"]), bool(body["log_lines"]), body["ephemeral_meta"]["closing"]))
            ident = AG.auth(headers, sync_only=True)
            resp, _, _ = AG.sync(hid, body, instance_id=ident.instance_id, token_hash=ident.token_hash)
            return 200, resp

        ag = LA.EphemeralAgent(["https://board.example"], "demo", hid, "", worker_dir=str(self.root),
                               started_at=time.time(), unassign_fn=lambda: True)
        ag._first_sync = False
        ag._skip_probe_once = ag._want_unassign = True
        path = Path(ag._host_dir())
        path.mkdir(parents=True, exist_ok=True)
        (path / "worker.log").write_text("synthetic\n")
        t = time.time()
        lines = [json.dumps(dict(t0=t-i-1, t1=t-i, name=f"job{i}", project="demo", attempt_id=f"a{i}",
                                 rc="unknown" if i == 0 else "0")) for i in range(125)]
        (path / "usage.jsonl").write_text("\n".join(lines) + "\n")
        with mock.patch.object(ag, "_op_worker_stop"), mock.patch.object(ag, "_read_status_local"), \
                mock.patch.object(ag, "_send_sync", side_effect=sync), mock.patch.object(ag, "_apply_sync_response", return_value=False):
            ag._shutdown()
        self.assertEqual(sent[:3], [(0, False, False), (120, True, False), (5, True, False)])
        self.assertEqual([c for _, _, c in sent], [False, False, False, True, True])
        self.assertEqual(len(DB.query_usage(host=hid)), 125)
        self.assertEqual(DB.query_usage(host=hid, attempt_id="a0")[0][1]["st"], "unknown")
        rec = state.load_json(EP._file(hid), {})
        self.assertTrue(rec["released"])
        self.assertIn(("a0", "unknown"), [(j["attempt_id"], j["status"]) for j in rec["jobs"]])

    def test_manual_order_and_disconnection(self):
        for mode in ("ok", "fail", "exception", "offline", "managed", "undrained"):
            events = []
            def release():
                events.append("unassign")
                if mode == "exception":
                    raise OSError
                return mode == "ok"

            with mock.patch.dict(os.environ, {"LABMON_MANAGED_RELEASE": str(int(mode == "managed"))}):
                ag = LA.EphemeralAgent(["https://board.example"], "demo", "example", "", started_at=100,
                                       worker_dir=str(self.root), unassign_fn=release)
            ag._want_unassign = True
            def sync():
                meta = ag._build_ephemeral_meta()
                events.append((meta["closing"], meta["released"]))
                return (False, 401) if mode == "offline" else (True, 200)

            with mock.patch.object(ag, "_op_worker_stop"), mock.patch.object(ag, "_read_status_local"), \
                    mock.patch.object(ag, "_flush_pending_tails", side_effect=lambda **kw: events.append("flush") or mode != "undrained"), \
                    mock.patch.object(ag, "sync_once", side_effect=sync):
                ag._shutdown()
            expected = ["flush", (True, False)]
            if mode in ("ok", "fail", "exception"):
                expected.append("unassign")
            if mode == "ok":
                expected.append((True, True))
            self.assertEqual(events, expected)

    def test_server_release_and_token(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        for mode in ("managed", "manual", "legacy"):
            hid = "example-" + mode
            res, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="first"), who="tester")
            headers = {"Authorization": "Bearer " + res["agent_token"]}
            def send(**meta):
                ident = AG.auth(headers, sync_only=True)
                AG.sync(hid, {"ephemeral_meta": dict(closing=True, **meta)}, instance_id=ident.instance_id, token_hash=ident.token_hash)
                return state.load_json(EP._file(hid), {})

            if mode != "legacy":
                rec = send(released=False, managed_release=mode == "managed")
                self.assertEqual(rec["state"], "releasing")
                self.assertFalse(rec["released"])
                self.assertIsNone(EP.active_agent_host(hid))
                self.assertIsNotNone(AG.auth(headers, sync_only=True))
                with self.assertRaises(users.Denied):
                    AG.auth(headers)
                with self.assertRaises(EP.EphemeralError):
                    EP.sync_agent_state(hid, instance_id="first", meta={})
            if mode == "managed":
                with self.assertRaises(EP.EphemeralError):
                    send(released=True)
                self.assertFalse(EP.confirm_managed_release(hid, "old"))
                self.assertTrue(EP.confirm_managed_release(hid, "first"))
                rec = state.load_json(EP._file(hid), {})
            else:
                rec = send(released=True)
            self.assertTrue(rec["released"])
            with self.assertRaises(users.Denied):
                AG.auth(headers, sync_only=True)

    def test_old_unknown_never_overrides_newer_terminal_in_either_order(self):
        from labmon import waits
        t = 1800001000.0
        old_rec = {
            "host_id": "colab-old", "project": "demo", "state": "down", "released": True,
            "last_seen": t - 100, "down_at": t - 100,
            "jobs": [{"id": "train", "status": "unknown", "attempt_id": "a1", "end_ts": t - 100}],
        }
        new_rec = {
            "host_id": "colab-new", "project": "demo", "state": "down", "released": True,
            "last_seen": t, "down_at": t,
            "jobs": [{"id": "train", "status": "done", "attempt_id": "a2", "end_ts": t}],
        }
        for order in ([old_rec, new_rec], [new_rec, old_rec]):
            snap = waits.board_deps_snapshot(ephemeral_recs=order, projects={"demo"}, t=t + 5)
            dep = snap["jobs"][("demo", "train")]
            self.assertEqual((dep["st"], dep["host"], dep.get("attempt_id")), ("done", "colab-new", "a2"))
        # 反向场景：新尝试为 unknown，旧尝试为 done，两种顺序均应保持 pending 防旧结果误放行
        older_done = dict(new_rec, last_seen=t - 200, down_at=t - 200,
                          jobs=[{"id": "train", "status": "done", "attempt_id": "a0", "end_ts": t - 200}])
        for order in ([old_rec, older_done], [older_done, old_rec]):
            snap = waits.board_deps_snapshot(ephemeral_recs=order, projects={"demo"}, t=t + 5)
            dep = snap["jobs"][("demo", "train")]
            self.assertEqual((dep["st"], dep["host"], dep.get("attempt_id")), ("pending", "colab-old", "a1"))
        # 同类点 _job_state_core：快照含旧 unknown 与更新 done 时返回 done
        psnap = {"jobs": [
            {"id": "train", "status": "unknown", "host": "colab-old", "attempt_id": "a1", "end_ts": t - 100},
            {"id": "train", "status": "done", "host": "colab-new", "attempt_id": "a2", "end_ts": t},
        ]}
        self.assertEqual(waits._job_state_core(psnap, "train", [])["st"], "done")

    def test_manual_releasing_recovery_and_guards(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        hid = "example-recover"
        res, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="inst-1"), who="tester")
        headers = {"Authorization": "Bearer " + res["agent_token"]}
        ident = AG.auth(headers, sync_only=True)
        AG.sync(hid, {"ephemeral_meta": {"closing": True, "released": False}}, instance_id=ident.instance_id, token_hash=ident.token_hash)
        # 默认清理、缺少 instance_id、错误 instance_id 及同名重注册均被拒绝
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"})
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True)
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True, instance_id="wrong")
        with self.assertRaises(EP.EphemeralError):
            EP.register_agent(dict(project="demo", host_id=hid, instance_id="inst-2"), who="tester")
        # 核实后带 confirm_released + 正确 instance_id 可确认释卡、吊销旧令牌并恢复同名注册
        out = EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True, instance_id="inst-1")
        self.assertEqual(out["removed"], [hid])
        with self.assertRaises(users.Denied):
            AG.auth(headers, sync_only=True)
        res2, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="inst-2"), who="tester")
        self.assertEqual(res2["instance_id"], "inst-2")
        # 在线实例与托管 releasing 实例均不得通过人工确认清理跳过
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True, instance_id="inst-2")
        ident2 = AG.auth({"Authorization": "Bearer " + res2["agent_token"]}, sync_only=True)
        AG.sync(hid, {"ephemeral_meta": {"closing": True, "released": False, "managed_release": True}},
                instance_id=ident2.instance_id, token_hash=ident2.token_hash)
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True, instance_id="inst-2")

    def test_stop_cli_confirms_manual_release_only_on_success(self):
        from labmon import colab_launch as CL
        self.assertEqual(CL.stop_cli(host_id="h1"), 2)
        calls: list[dict] = []
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
                mock.patch.object(EP, "sync_colab_usage", return_value=0), \
                mock.patch.object(EP, "cleanup_cli", side_effect=lambda **kw: calls.append(kw) or 0):
            self.assertEqual(CL.stop_cli(host_id="h1", instance_id="i1", runner=lambda *a, **k: (1, "", "err")), 3)
            self.assertEqual(calls, [])
            self.assertEqual(CL.stop_cli(host_id="h1", instance_id="i1", runner=lambda *a, **k: (0, "ok", "")), 0)
            self.assertEqual(calls, [{"host_id": "h1", "instance_id": "i1", "confirm_released": True}])
