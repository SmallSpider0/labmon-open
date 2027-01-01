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
from tests.sizes import LargeTest, MediumTest, SmallTest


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
            CC.run(["colab", "stop", "-s", "demo"], timeout=5)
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
            self.assertEqual(env["NO_PROXY"], ".example,localhost,127.0.0.1,::1")
            self.assertIn("HTTP_PROXY", CC.process_env({}))
            read.assert_called_once()
        CC._proxy_cache = (0, {})
        self.assertNotIn("HTTPS_PROXY", CC.process_env({}))

    def test_win32_registry_proxy_and_override(self):
        import sys
        import types
        import urllib.request

        class _Key:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=1,
            OpenKey=lambda *_a: _Key(),
            QueryValueEx=lambda _k, name: ("localhost;*.internal;<local>;127.0.0.1;*.internal", 1) if name == "ProxyOverride" else ("", 1),
        )
        reg = {"http": "http://proxy.example:7890", "https": "http://proxy.example:7890"}
        self.enterContext(mock.patch.object(CC, "_platform", return_value="win32"))
        self.enterContext(mock.patch.object(CC, "_proxy_cache", (0, {})))
        self.enterContext(mock.patch.object(CC, "_proxy_known", False))
        self.enterContext(mock.patch.dict(sys.modules, {"winreg": fake_winreg}))
        with mock.patch.object(urllib.request, "getproxies_registry", return_value=reg, create=True):
            env = CC.process_env({"http_proxy": "explicit"}, managed=True, board_hosts=["board.example"])
        self.assertEqual(env["HTTP_PROXY"], "http://proxy.example:7890")
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.example:7890")
        self.assertNotIn("http_proxy", env)
        self.assertEqual(env["NO_PROXY"], "localhost,.internal,127.0.0.1,board.example,::1")
        self.assertEqual(env["no_proxy"], env["NO_PROXY"])
        self.assertTrue(CC._proxy_known)

    def test_win32_socks_only_and_disable_clears_stale(self):
        import urllib.request

        socks_reg = {
            "http": "socks4://tunnel.example:1080",
            "https": "socks4://tunnel.example:1080",
            "ftp": "socks4://tunnel.example:1080",
        }
        old_env = {"HTTP_PROXY": "http://old.example:80", "https_proxy": "http://old.example:80", "ALL_PROXY": "socks5://old.example:1080"}
        self.enterContext(mock.patch.object(CC, "_platform", return_value="win32"))
        self.enterContext(mock.patch.object(CC, "_proxy_cache", (0, {})))
        self.enterContext(mock.patch.object(CC, "_proxy_known", False))
        with mock.patch.object(urllib.request, "getproxies_registry", side_effect=[socks_reg, {}], create=True):
            env1 = CC.process_env(old_env, managed=True)
            self.assertNotIn("HTTP_PROXY", env1)
            self.assertNotIn("HTTPS_PROXY", env1)
            self.assertEqual(env1["ALL_PROXY"], "socks4://tunnel.example:1080")
            CC._proxy_cache = (0, CC._proxy_cache[1])
            env2 = CC.process_env(old_env, managed=True)
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                self.assertNotIn(name, env2)
        CC._proxy_cache = (0, {})
        CC._proxy_known = False
        with mock.patch.object(urllib.request, "getproxies_registry", side_effect=OSError("denied"), create=True):
            env3 = CC.process_env(old_env, managed=True)
            self.assertEqual(env3["HTTP_PROXY"], "http://old.example:80")
            self.assertFalse(CC._proxy_known)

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
            self.assertIn(CC._session(argv), CC._local.held)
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
                with history.open("a", encoding="utf-8") as stream:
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

    def test_stop_cli_preserves_releasing_without_verified_mapping(self):
        from labmon import colab_launch as CL
        self.assertEqual(CL.stop_cli(host_id="h1"), 2)
        calls: list[dict] = []
        sync_cfgs: list[str | None] = []
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
                mock.patch.object(EP, "sync_colab_usage", side_effect=lambda **kw: sync_cfgs.append(kw.get("colab_config")) or 0), \
                mock.patch.object(EP, "cleanup_cli", side_effect=lambda **kw: calls.append(kw) or 0):
            self.assertEqual(CL.stop_cli(colab_config="/tmp/c.json", host_id="h1", instance_id="i1",
                                         runner=lambda *a, **k: (0, "ok", "")), 0)
            self.assertEqual(calls, [])
            self.assertEqual(sync_cfgs, ["/tmp/c.json"])

    def test_jobwatch_binding_order_and_sqlite_upgrade(self):
        from labmon import waits
        t = 1800002000.0
        snap_path = projects.out_dir("demo") / "snapshot.json"
        ov_path = state.state_dir() / "overview.json"
        state.save_json(ov_path, {"wake": []})
        # T01: 首次等待旧 unknown + 新 done，不绑定旧尝试
        state.save_json(snap_path, {"generated": t, "jobs": [
            {"id": "x", "status": "unknown", "host": "h1", "attempt_id": "old", "end_ts": t - 100},
            {"id": "x", "status": "done", "host": "h2", "attempt_id": "new", "end_ts": t},
        ]})
        w1 = waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), ["x"], overview=ov_path)
        res1 = w1.check()[("demo", "x")]
        self.assertEqual(res1["st"], "done")
        self.assertNotIn(("demo", "x"), w1.attempts)
        # T02 & T03: 已绑定 new，后续出现 unknown/old 或 running/b 均保留 new 不重绑
        state.save_json(snap_path, {"generated": t, "jobs": [{"id": "x", "status": "running", "host": "h2", "attempt_id": "new"}]})
        w2 = waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), ["x"], overview=ov_path)
        self.assertEqual(w2.check()[("demo", "x")]["st"], "running")
        self.assertEqual(w2.attempts[("demo", "x")], "new")
        state.save_json(snap_path, {"generated": t + 10, "jobs": [
            {"id": "x", "status": "unknown", "host": "h1", "attempt_id": "old", "end_ts": t - 50},
            {"id": "x", "status": "running", "host": "h3", "attempt_id": "b"},
        ]})
        self.assertEqual(w2.check()[("demo", "x")]["st"], "unknown")
        self.assertEqual(w2.attempts[("demo", "x")], "new")
        # T04 & T05: 正逆序一致，且快照 unknown + SQLite 同尝试 done 能结束等待
        DB.keep_usage("h2", [{"t": t + 20, "s": t - 5, "n": "x", "p": "demo", "root": "/r", "queue": "q",
                              "st": "done", "attempt_id": "a1", "min": 1.0, "ngpu": 1}], t=t + 25)
        state.save_json(snap_path, {"generated": t + 30, "jobs": [
            {"id": "x", "status": "unknown", "host": "h2", "attempt_id": "a1", "end_ts": t + 10},
        ]})
        outs = [waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), seq, overview=ov_path).check()[("demo", "x")]["st"]
                for seq in (["x", "y"], ["y", "x"])]
        self.assertEqual(outs, ["done", "done"])

    def test_evidence_permutations_and_worker_dep_merge(self):
        from labmon import waits
        from labmon.worker import deps as WD, pure as WP
        # T06: failed/50 + unknown/100 + done/200 -> done
        psnap = {"jobs": [
            {"id": "j", "status": "failed", "host": "h1", "attempt_id": "a", "end_ts": 50},
            {"id": "j", "status": "unknown", "host": "h2", "attempt_id": "b", "end_ts": 100},
        ]}
        self.assertEqual(waits._job_state_core(psnap, "j", [("h3", {"st": "done", "t": 200, "attempt_id": "c"})])["st"], "done")
        # T07: 同时间同尝试 unknown/done 全排列均为 done；不同尝试全排列均为 unknown
        same = [{"id": "j", "status": "unknown", "host": "h1", "attempt_id": "a", "end_ts": 100},
                {"id": "j", "status": "done", "host": "h1", "attempt_id": "a", "end_ts": 100}]
        self.assertEqual([waits._job_state_core({"jobs": p}, "j", [])["st"] for p in (same, list(reversed(same)))], ["done", "done"])
        diff = [{"id": "j", "status": "unknown", "host": "h1", "attempt_id": "a", "end_ts": 100},
                {"id": "j", "status": "done", "host": "h2", "attempt_id": "b", "end_ts": 100}]
        self.assertEqual([waits._job_state_core({"jobs": p}, "j", [])["st"] for p in (diff, list(reversed(diff)))], ["unknown", "unknown"])
        # T08-T11: 本盘 unknown + 看板更新终态 / 本盘真实 todo / 残留 .done 标记
        w = object.__new__(WD.DepsMixin)
        w.host, w.todo, w.peer_todo, w.marks = "h1", [], [], {("demo", "u"): "done"}
        w.hist = [{"project": "demo", "name": "u", "rc": "unknown", "t1": 100, "attempt_id": "a1"}]
        w.hist_since = lambda at: (None, 1)
        w.shared_root = lambda: "/r"
        last, loc_idx, where, _ = w._dep_disk_state([], 150)
        self.assertEqual(loc_idx[("demo", "u")], "unknown")
        bd_done = {"valid": True, "t": 210, "stale": False, "age": 0.0, "jobs": {("demo", "u"): {"st": "done", "t1": 200, "host": "h2"}}}
        idx_d, _, _ = w._merge_board_deps(loc_idx, last, dict(where), [], bd_done, [], set(), 210)
        self.assertEqual(idx_d[("demo", "u")], "done")
        bd_fail = {"valid": True, "t": 210, "stale": False, "age": 0.0, "jobs": {("demo", "u"): {"st": "failed", "t1": 200, "host": "h2"}}}
        idx_f, _, _ = w._merge_board_deps(loc_idx, last, dict(where), [], bd_fail, [], set(), 210)
        self.assertEqual(idx_f[("demo", "u")], "failed")
        idx_todo = WP.merge_dep_state(None, None, None, [], [], [("demo", "u")],
                                      board_jobs={("demo", "u"): {"st": "done", "t1": 200, "host": "h2"}}, board_t=210)
        self.assertEqual(idx_todo[("demo", "u")], "pending")

    def test_sqlite_unknown_upgrade_and_exact_delete(self):
        t = 1800003000.0
        # T12: 同尝试 unknown 补报 done 原子更新且不重复记账
        DB.keep_usage("h1", [{"t": t, "s": 1.1, "n": "x", "p": "demo", "root": "/r", "queue": "q",
                              "st": "unknown", "attempt_id": "a", "min": 60.0, "ngpu": 1, "gpu": "L4"}], t=t + 1)
        DB.keep_usage("h1", [{"t": t + 10, "s": 1.1, "n": "x", "p": "demo", "root": "/r", "queue": "q",
                              "st": "done", "attempt_id": "a", "min": 60.0, "ngpu": 1, "gpu": "L4"}], t=t + 11)
        # 禁止 done 逆向降级为 unknown
        DB.keep_usage("h1", [{"t": t + 20, "s": 1.1, "n": "x", "p": "demo", "root": "/r", "queue": "q",
                              "st": "unknown", "attempt_id": "a", "min": 60.0, "ngpu": 1, "gpu": "L4"}], t=t + 21)
        rows = DB.query_usage(host="h1", name="x", attempt_id="a")
        self.assertEqual([(r["st"], r["t"]) for _, r in rows], [("done", t + 10)])
        self.assertEqual(DB.project_totals(["demo"])["demo"]["jobs"], 1)
        # T13: 同秒不同 attempt_id 撤销其一，另一条完整保留
        DB.keep_usage("h1", [
            {"t": t + 30, "s": 2.1, "n": "y", "p": "demo", "root": "/r", "queue": "q", "st": "failed", "attempt_id": "a1", "min": 1.0, "ngpu": 1},
            {"t": t + 31, "s": 2.2, "n": "y", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a2", "min": 1.0, "ngpu": 1},
        ], t=t + 32)
        self.assertEqual(DB.drop_usage_rows("h1", {(2, "y", "/r", "q", "a1")}), 1)
        left = DB.query_usage(host="h1", name="y")
        self.assertEqual([(r["attempt_id"], r["st"]) for _, r in left], [("a2", "done")])

    def test_release_edge_cases_and_display(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        # T15: 迟到旧确认不误清同名新离线实例
        hid = "edge-inst"
        EP.register_agent(dict(project="demo", host_id=hid, instance_id="new-inst"), who="tester")
        rec = state.load_json(EP._file(hid), {})
        rec["state"] = "down"
        state.save_json(EP._file(hid), rec)
        with self.assertRaises(EP.EphemeralError):
            EP.cleanup(hid, who="tester", owned_projects={"demo"}, confirm_released=True, instance_id="old-inst")
        # T16 & T18: 托管排空失败可恢复，且 remove_project 保留 releasing
        hid2 = "edge-managed"
        res2, _ = EP.register_agent(dict(project="demo", host_id=hid2, instance_id="m1"), who="tester")
        ident2 = AG.auth({"Authorization": "Bearer " + res2["agent_token"]}, sync_only=True)
        AG.sync(hid2, {"ephemeral_meta": {"closing": True, "released": False, "managed_release": True, "drained": False}},
                instance_id=ident2.instance_id, token_hash=ident2.token_hash)
        EP.remove_project("demo")
        self.assertTrue(EP._file(hid2).is_file())
        self.assertFalse(EP.confirm_managed_release(hid2, "m1"))
        self.assertTrue(EP.confirm_managed_release(hid2, "m1", force_undrained=True))
        # T17: worker 停止失败不调 unassign
        unassigned = []
        ag = LA.EphemeralAgent(["https://board.example"], "demo", "edge-stop", "", started_at=100,
                               worker_dir=str(self.root), unassign_fn=lambda: unassigned.append(1) or True)
        ag._want_unassign = True
        with mock.patch.object(ag, "_op_worker_stop", return_value={"ok": False}), \
                mock.patch.object(ag, "_read_status_local"), \
                mock.patch.object(ag, "_flush_pending_tails", return_value=True), \
                mock.patch.object(ag, "sync_once", return_value=(True, 200)):
            ag._shutdown()
        self.assertEqual(unassigned, [])
        self.assertFalse(ag._drained)
        # T19: _groups 含 unknown 显示「结果待确认」
        snap = {"jobs": [{"id": "j1", "group": "g1", "status": "unknown", "hold": False}], "groups": []}
        collect._groups({"groups": [{"id": "g1", "label": "G1", "color": "#2563eb"}], "auto_groups": False}, snap, {}, {})
        self.assertEqual(snap["groups"][0]["status"], "结果待确认")

    def test_cli_parsing_classification_and_budget(self):
        # T20: 千位分隔符、ANSI、更新提示与 Inactive 边界
        txt = "[colab] 0.8.0 -> 0.8.1\n\x1b[32mCurrent balance: 1,234.50 CU\x1b[0m\nInactive assignments: 3\n"
        parsed = EP.parse_colab_usage(txt)
        self.assertEqual(parsed, {"balance": 1234.5})
        # T21: HTTP 状态与无关数字混合分类
        self.assertEqual(CC.classify_error("Retry in 400 ms, HTTP 429"), "limited")
        self.assertEqual(CC.classify_error("HTTP 429 no active session"), "limited")
        # T23: 探测重试受 deadline 约束
        slept, calls = [], []
        now = time.monotonic()
        rc, _, _ = CC.colab(lambda a, to, s: (calls.append(to), (1, "", "HTTP 429"))[1],
                            ["colab", "exec"], 30.0, entry="launch_check",
                            wait=slept.append, deadline=now + 1.0)
        self.assertEqual((rc, len(calls), slept), (1, 1, []))

    def test_worker_adopt_and_periodic_sync_config(self):
        # T14: worker adopt 接管保留 attempt_id
        from labmon.worker import core as WC
        worker = WC.Worker.__new__(WC.Worker)
        worker.qenv = lambda _: {"LABMON_ATTEMPT_ID": "new"}
        q = {"env": "env"}
        self.assertEqual(worker._queue_attempt_id(q, {"attempt_id": "old"}), "old")
        self.assertEqual(worker._queue_attempt_id(q, {}), "new")
        # T22: PeriodicSync 透传 colab_config 与 colab_auth
        seen: list[tuple[str | None, str | None]] = []
        with mock.patch.object(EP, "sync_colab_usage", side_effect=lambda **kw: seen.append((kw.get("colab_config"), kw.get("colab_auth"))) or 0):
            now = [100.0]
            ps = EP.PeriodicSync("colab", colab_config="/tmp/custom.json", colab_auth="adc", every=10.0, clock=lambda: now[0])
            now[0] = 111.0
            self.assertTrue(ps.tick())
            self.assertEqual(seen, [("/tmp/custom.json", "adc")])

    def test_sqlite_same_batch_drift_collision_and_5tuple_replace(self):
        t = 1800004000.0
        # P1-01: 空库同批 unknown -> done 不翻倍记账
        DB.keep_usage("h1", [
            {"t": t, "s": 10.1, "n": "j", "p": "demo", "root": "/r", "queue": "q", "st": "unknown", "attempt_id": "a", "min": 60.0, "ngpu": 1, "gpu": "L4"},
            {"t": t + 5, "s": 10.1, "n": "j", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a", "min": 60.0, "ngpu": 1, "gpu": "L4"},
        ], t=t + 6)
        self.assertEqual(len(DB.query_usage(host="h1", name="j")), 1)
        tot = DB.project_totals(["demo"])["demo"]
        self.assertEqual((tot["jobs"], tot["gpu_h"]), (1, 1.0))
        # P1-02: 同 s 不同 attempt_id 均落盘；同 attempt_id s 漂移 0.01s 不插第二条
        DB.keep_usage("h1", [
            {"t": t + 10, "s": 20.0, "n": "k", "p": "demo", "root": "/r", "queue": "q", "st": "unknown", "attempt_id": "a1", "min": 1.0, "ngpu": 1},
            {"t": t + 11, "s": 20.0, "n": "k", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a2", "min": 1.0, "ngpu": 1},
        ], t=t + 12)
        DB.keep_usage("h1", [
            {"t": t + 15, "s": 20.01, "n": "k", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a1", "min": 1.0, "ngpu": 1},
        ], t=t + 16)
        got = sorted((r["attempt_id"], r["st"]) for _, r in DB.query_usage(host="h1", name="k"))
        self.assertEqual(got, [("a1", "done"), ("a2", "done")])
        # P1-03: 5 元组 replace_keys 仅替换目标尝试，保留同秒另一尝试
        DB.keep_usage("h1", [
            {"t": t + 20, "s": 3.1, "n": "m", "p": "demo", "root": "/r", "queue": "q", "st": "failed", "attempt_id": "a", "min": 1.0, "ngpu": 1},
            {"t": t + 21, "s": 3.2, "n": "m", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "b", "min": 1.0, "ngpu": 1},
        ], t=t + 22)
        DB.keep_usage("h1", [
            {"t": t + 25, "s": 3.1, "n": "m", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a", "min": 1.0, "ngpu": 1},
        ], t=t + 26, replace_keys={(3, "m", "/r", "q", "a")})
        self.assertEqual(sorted((r["attempt_id"], r["st"]) for _, r in DB.query_usage(host="h1", name="m")), [("a", "done"), ("b", "done")])

    def test_conflict_no_bind_void_attempt_and_order_parity(self):
        from labmon import waits
        from labmon.worker import deps as WD
        t = 1800005000.0
        snap_path = projects.out_dir("demo") / "snapshot.json"
        ov_path = state.state_dir() / "overview.json"
        state.save_json(ov_path, {"wake": []})
        # P1-04: 同时刻不同尝试矛盾终态返回 unknown 且不绑定任一尝试
        state.save_json(snap_path, {"generated": t, "jobs": [
            {"id": "c", "status": "done", "host": "h1", "attempt_id": "a", "end_ts": t},
            {"id": "c", "status": "failed", "host": "h2", "attempt_id": "b", "end_ts": t},
        ]})
        wc = waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), ["c"], overview=ov_path)
        self.assertEqual(wc.check()[("demo", "c")]["st"], "unknown")
        self.assertNotIn(("demo", "c"), wc.attempts)
        w = object.__new__(WD.DepsMixin)
        w.hist_since = lambda _: (None, 1)
        for seq in ([{"project": "demo", "name": "c", "rc": "0", "t1": 100, "attempt_id": "a"},
                     {"project": "demo", "name": "c", "rc": "1", "t1": 100, "attempt_id": "b"}],
                    [{"project": "demo", "name": "c", "rc": "1", "t1": 100, "attempt_id": "b"},
                     {"project": "demo", "name": "c", "rc": "0", "t1": 100, "attempt_id": "a"}]):
            w.hist = seq
            self.assertEqual(w.hist_last()[("demo", "c")][0], "unknown")
        # P2-01: 快照旧 done/100 + SQLite 新 failed/200，单等与同等结果一致
        DB.keep_usage("h2", [{"t": t + 200, "s": t + 190, "n": "x", "p": "demo", "root": "/r", "queue": "q", "st": "failed", "min": 1.0, "ngpu": 1}], t=t + 205)
        state.save_json(snap_path, {"generated": t + 100, "jobs": [{"id": "x", "status": "done", "host": "h1", "end_ts": t + 100}]})
        self.assertEqual([waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), s, overview=ov_path).check()[("demo", "x")]["st"] for s in (["x"], ["x", "y"])],
                         ["failed", "failed"])
        # P2-02: 已绑定 a，尝试 b 的作废事件不结束等待
        state.save_json(snap_path, {"generated": t + 300, "jobs": [{"id": "v", "status": "running", "host": "h1", "attempt_id": "a"}]})
        wv = waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), ["v"], overview=ov_path)
        self.assertEqual(wv.check()[("demo", "v")]["st"], "running")
        state.save_json(ov_path, {"wake": [{"key": "void:h1:v:1", "job": ["demo", "v"], "attempt_id": "b", "msg": "other"}]})
        self.assertEqual(wv.check()[("demo", "v")]["st"], "running")

    def test_shutdown_worker_exit_unmatched_running_and_cli_bounds(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        # P1-05: worker 进程未退出时绝不调 unassign
        unassigned = []
        ag = LA.EphemeralAgent(["https://board.example"], "demo", "live-w", "", started_at=100,
                               worker_dir=str(self.root), unassign_fn=lambda: unassigned.append(1) or True)
        ag._want_unassign = True
        ag._worker_stop_wait_s = 0.0
        with mock.patch.object(ag, "_read_status_local", return_value={"pid": 999999}), \
                mock.patch.object(ag, "_op_worker_stop", return_value={"ok": True}), \
                mock.patch.object(LA.os, "kill", return_value=None), \
                mock.patch.object(ag, "_flush_pending_tails", return_value=True), \
                mock.patch.object(ag, "sync_once", return_value=(True, 200)):
            ag._shutdown()
        self.assertEqual(unassigned, [])
        self.assertFalse(ag._drained)
        # P2-04: 旧 running 在新 status 消失且无终态历史，closing 时保留为 unknown 并记 lost_jobs
        hid = "lost-run"
        res, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="i1"), who="tester")
        ident = AG.auth({"Authorization": "Bearer " + res["agent_token"]}, sync_only=True)
        AG.sync(hid, {"status": {"running": [{"name": "r1", "project": "demo", "t0": 100}]}}, instance_id=ident.instance_id, token_hash=ident.token_hash)
        AG.sync(hid, {"status": {"running": []}, "ephemeral_meta": {"closing": True, "released": False}}, instance_id=ident.instance_id, token_hash=ident.token_hash)
        rec = state.load_json(EP._file(hid), {})
        self.assertEqual([j["id"] for j in rec["lost_jobs"]], ["r1"])
        self.assertIn(("r1", "unknown"), [(j["id"], j["status"]) for j in rec["jobs"]])
        # P2-05 & P2-06: Previous balance / 2.5 active / request id 429 / 已过期 deadline 不启动探测
        self.assertEqual(EP.parse_colab_usage("Previous balance: 42\nCurrent balance: 88.5 CU\nActive assignments: 2.5\n"), {"balance": 88.5})
        self.assertEqual(EP.parse_colab_usage("Previous active assignments: 2\nCurrent balance: 10 CU\n"), {"balance": 10.0})
        self.assertEqual(CC.classify_error("request id 429 failed"), "other")
        self.assertEqual(CC.classify_error("barcode 429 invalid"), "other")
        ran = []
        rc, _, _ = CC.colab(lambda a, to, s: ran.append(to) or (0, "", ""), ["colab", "exec"], 30.0,
                            entry="launch_check", deadline=time.monotonic() - 1.0)
        self.assertEqual((rc, ran), (-1, []))

    def test_store_unlimited_avoidance_mixed_and_cross_sync_running(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        t = 1800006000.0
        # P1-02 & P1-03: 68 个同起点不同 attempt_id 全部落盘，且偏移后仍按 attempt_id 精准删除
        batch = [{"t": t + i, "s": 2.5, "n": "many", "p": "demo", "root": "/r", "queue": "q",
                  "st": "done", "attempt_id": f"a{i}", "min": 1.0, "ngpu": 1} for i in range(68)]
        DB.keep_usage("h1", batch, t=t + 70)
        self.assertEqual(len(DB.query_usage(host="h1", name="many")), 68)
        self.assertEqual(DB.drop_usage_rows("h1", {(999, "many", "/r", "q", "a67")}), 1)
        self.assertEqual(len(DB.query_usage(host="h1", name="many")), 67)
        # 带身份与无身份混写两种顺序均对称落盘 2 条
        for idx, seq in enumerate(([("with", "x1"), ("none", None)], [("none", None), ("with", "x2")])):
            nm = f"mix{idx}"
            for _, aid in seq:
                row = {"t": t + 100, "s": 5.0, "n": nm, "p": "demo", "root": "/r", "queue": "q", "st": "done", "min": 1.0, "ngpu": 1}
                if aid:
                    row["attempt_id"] = aid
                DB.keep_usage("h1", [row], t=t + 101)
            self.assertEqual(len(DB.query_usage(host="h1", name=nm)), 2)
        # P2-04: running -> 非 closing 空状态排空 -> closing 仍保留 lost_jobs 与 unknown
        hid = "cross-sync"
        res, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="i1"), who="tester")
        ident = AG.auth({"Authorization": "Bearer " + res["agent_token"]}, sync_only=True)
        AG.sync(hid, {"status": {"running": [{"name": "r2", "project": "demo", "t0": 100, "attempt_id": "att2"}]}},
                instance_id=ident.instance_id, token_hash=ident.token_hash)
        AG.sync(hid, {"status": {"running": []}}, instance_id=ident.instance_id, token_hash=ident.token_hash)
        AG.sync(hid, {"status": {"running": []}, "ephemeral_meta": {"closing": True, "released": False}},
                instance_id=ident.instance_id, token_hash=ident.token_hash)
        rec = state.load_json(EP._file(hid), {})
        self.assertEqual([j["id"] for j in rec["lost_jobs"]], ["r2"])
        self.assertIn(("r2", "unknown"), [(j["id"], j["status"]) for j in rec["jobs"]])

    def test_nan_six_perms_strict_void_and_active_boundary(self):
        import itertools
        from labmon import waits
        from labmon.worker import deps as WD
        t = 1800007000.0
        # P1-02: NaN / inf 安全跳过不死循环
        DB.keep_usage("h1", [
            {"t": t, "s": float("nan"), "n": "nan1", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "a", "min": 1.0, "ngpu": 1},
            {"t": t, "s": float("inf"), "n": "inf1", "p": "demo", "root": "/r", "queue": "q", "st": "done", "attempt_id": "b", "min": 1.0, "ngpu": 1},
        ], t=t + 1)
        self.assertEqual(DB._fold_usage_params_batch([(None, {"st": "done"})]), [])
        self.assertEqual(DB.query_usage(host="h1", name="nan1"), [])
        # P1-04: 6 种全排列 hist_last 均返回 done；_overlay_ephemeral 双向一致
        rows = [
            {"project": "demo", "name": "p", "rc": "unknown", "t1": 100, "attempt_id": "a"},
            {"project": "demo", "name": "p", "rc": "0", "t1": 100, "attempt_id": "b"},
            {"project": "demo", "name": "p", "rc": "0", "t1": 100, "attempt_id": "a"},
        ]
        for perm in itertools.permutations(rows):
            w = object.__new__(WD.DepsMixin)
            w.hist_since = lambda _: (None, 1)
            w.hist = list(perm)
            self.assertEqual(w.hist_last()[("demo", "p")][0], "done")
        r_a = {"host_id": "ha", "project": "demo", "state": "down", "released": True, "last_seen": t, "down_at": t,
               "jobs": [{"id": "q", "status": "unknown", "attempt_id": "a", "end_ts": t}, {"id": "q", "status": "done", "attempt_id": "a", "end_ts": t}]}
        r_b = {"host_id": "hb", "project": "demo", "state": "down", "released": True, "last_seen": t, "down_at": t,
               "jobs": [{"id": "q", "status": "unknown", "attempt_id": "b", "end_ts": t}, {"id": "q", "status": "done", "attempt_id": "b", "end_ts": t}]}
        for order in ([r_a, r_b], [r_b, r_a]):
            self.assertEqual(waits.board_deps_snapshot(ephemeral_recs=order, projects={"demo"}, t=t + 5)["jobs"][("demo", "q")]["st"], "done")
        # P2-02: 已绑定 a 收到无 attempt_id 的同名作废事件不判 voided
        snap_path, ov_path = projects.out_dir("demo") / "snapshot.json", state.state_dir() / "overview.json"
        state.save_json(ov_path, {"wake": []})
        state.save_json(snap_path, {"generated": t, "jobs": [{"id": "v2", "status": "running", "host": "h1", "attempt_id": "a"}]})
        wv = waits.JobWatch({"id": "demo"}, projects.out_dir("demo"), ["v2"], overview=ov_path)
        self.assertEqual(wv.check()[("demo", "v2")]["st"], "running")
        state.save_json(ov_path, {"wake": [{"key": "void:h1:demo:v2:1", "job": ["demo", "v2"], "msg": "anon"}]})
        self.assertEqual(wv.check()[("demo", "v2")]["st"], "running")
        # P2-05 & P2-06: 0pending 跳过命中后续真实 2；默认 transport 过期 deadline 直接超时
        self.assertEqual(EP.parse_colab_usage("Active assignments: 0pending\nActive assignments: 2\n"), {"active": 2})
        self.assertEqual(CC.colab(CC.transport, ["colab", "exec"], 30.0, entry="launch_check", deadline=time.monotonic() - 1.0)[0], -1)

    def test_pending_drop_retry_missing_pid_and_unmatched_timeout(self):
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        t = 1800008000.0
        # P1-03: pending_drop_keys 持久化，DB 失败重试后仍能撤销旧合成行并清理
        hid = "drop-retry"
        res, _ = EP.register_agent(dict(project="demo", host_id=hid, instance_id="i1"), who="tester", t=t)
        ident = AG.auth({"Authorization": "Bearer " + res["agent_token"]}, sync_only=True)
        AG.sync(hid, {"status": {"running": [{"name": "j1", "project": "demo", "t0": t, "attempt_id": "a1"}]}},
                instance_id=ident.instance_id, token_hash=ident.token_hash, t=t + 1)
        EP.tick(t + 500)
        self.assertEqual(len(DB.query_usage(host=hid, name="j1")), 1)
        with mock.patch.object(DB, "keep_usage", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                AG.sync(hid, {"usage": [{"t0": t, "t1": t + 510, "name": "j1", "project": "demo", "rc": "0", "attempt_id": "a1"}]},
                        instance_id=ident.instance_id, token_hash=ident.token_hash, t=t + 515)
        self.assertTrue(state.load_json(EP._file(hid), {}).get("pending_drop_keys"))
        AG.sync(hid, {"usage": [{"t0": t, "t1": t + 510, "name": "j1", "project": "demo", "rc": "0", "attempt_id": "a1"}]},
                instance_id=ident.instance_id, token_hash=ident.token_hash, t=t + 520)
        self.assertFalse(state.load_json(EP._file(hid), {}).get("pending_drop_keys"))
        self.assertEqual([r["st"] for _, r in DB.query_usage(host=hid, name="j1")], ["done"])
        # P1-05: 曾启动过 worker 但状态与 worker.pid 均缺失时绝不调 unassign
        unassigned = []
        ag = LA.EphemeralAgent(["https://board.example"], "demo", "miss-pid", "", started_at=100,
                               worker_dir=str(self.root), unassign_fn=lambda: unassigned.append(1) or True)
        ag._want_unassign = ag._worker_ever_started = True
        with mock.patch.object(ag, "_read_status_local", return_value=None), \
                mock.patch.object(ag, "_op_worker_stop", return_value={"ok": True, "out": "stopped"}), \
                mock.patch.object(ag, "_flush_pending_tails", return_value=True), \
                mock.patch.object(ag, "sync_once", return_value=(True, 200)):
            ag._shutdown()
        self.assertEqual((unassigned, ag._drained), ([], False))
        # P2-04: 21 条 unmatched_running 在空同步后直接超时不截断，全部转 unknown 并记 lost_jobs
        hid2 = "unmatch-tmo"
        res2, _ = EP.register_agent(dict(project="demo", host_id=hid2, instance_id="i2"), who="tester", t=t)
        ident2 = AG.auth({"Authorization": "Bearer " + res2["agent_token"]}, sync_only=True)
        runs = [{"name": f"u{i}", "project": "demo", "t0": t, "attempt_id": f"a{i}"} for i in range(21)]
        AG.sync(hid2, {"status": {"running": runs}}, instance_id=ident2.instance_id, token_hash=ident2.token_hash, t=t + 1)
        AG.sync(hid2, {"status": {"running": []}}, instance_id=ident2.instance_id, token_hash=ident2.token_hash, t=t + 2)
        EP.tick(t + 500)
        rec2 = state.load_json(EP._file(hid2), {})
        self.assertEqual(len(rec2["lost_jobs"]), 21)
        self.assertIn("u0", {j["id"] for j in rec2["lost_jobs"]})


class ShellProbeTest(LargeTest):
    def test_offline_install_shell_fallback(self):
        # T24: 真实 POSIX sh 执行离线安装解释器探测回退
        from labmon import dist
        with mock.patch.object(dist, "wheel", return_value=("labmon.whl", b"x", "a" * 40)):
            parts = dist.install_sh("https://board.example", None, True, "a" * 40)
        script = next(p for p in parts if 'PY=""' in p)
        lines = script.splitlines()
        i0 = lines.index('PY=""')
        i1 = lines.index("done", i0) + 1
        snip = "\n".join(lines[i0:i1])
        r = subprocess.run(["sh", "-eu", "-c", f'PYTHON="/no such/py"\n{snip}\necho "$PY"'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip())
