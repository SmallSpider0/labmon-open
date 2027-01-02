"""合成 Drive、CLI 与单调时钟，覆盖自动同步的控制步骤和传输预算。"""
import hashlib
import http.client
import io
import json
import re
import select
import subprocess
import time
import urllib.request
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from labmon import colab_auto_sync as auto, colab_cli as CC, colab_drive as CD, colab_drive_sync as DS, colab_relay as CR
from tests import fixtures
from tests.sizes import SmallTest
from tests.test_colab_drive import _http_resp, _make_drive_opener
from tests.test_colab_drive_setup import MemoryDrive


class DriveBudget(SmallTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.clock = fixtures.Clock(fixed=1000)
        self.enterContext(patch.object(DS, "VM_ROOT", self.root))
        self.drive = MemoryDrive()
        self.opener = _make_drive_opener(self.drive)
        pool = self.drive.add_folder("root", "pool")
        users = self.drive.add_folder(pool, "users")
        user = self.drive.add_folder(users, "member")
        self.payload = dict(action="prepare", automatic=True, user="member", run_id="vm", attempt_id="att",
                            pool_root="pool", pool_folder_id=pool, users_id=users, folder_id=user, job_id=7,
                            jobs_name="jobs.txt", remote_spec="pool/users/member/p", pull=True,
                            ckpt_remote_spec="pool/users/member/p/checkpoints/7", access_token="tok-valid-1")

    def test_bind_then_pull_share_deadline(self):
        real = self.opener.open
        for budget, expected in ((5, [5, 3, 1]), (7, [7, 5, 3, 1]), (0, [])):
            seen = []

            def request(req, timeout):
                seen.append(timeout)
                self.clock.advance(2)
                return real(req, timeout=timeout)

            with self.subTest(budget=budget), patch.object(self.opener, "open", request):
                with self.assertRaises(DS.DriveSyncError) as err:
                    DS.run_action(dict(self.payload, deadline_s=budget), opener=self.opener, monotonic=self.clock.time)
                self.assertEqual(err.exception.kind, "timeout")
                self.assertEqual(seen, expected)
                self.assertFalse((self.root / "leases/att").exists())

    def test_managed_metadata_retry_limit(self):
        with patch.object(self.opener, "open", side_effect=TimeoutError) as request, patch.object(DS, "_retry_delay", return_value=0):
            with self.assertRaises(DS.DriveSyncError):
                DS.run_action(dict(self.payload, deadline_s=278), opener=self.opener)
        self.assertEqual(request.call_count, 2)
        self.assertLessEqual(request.call_args.kwargs["timeout"], 30)

    def stream_stub(self, budget, events):
        env = self.root / "env.json"
        env.write_text(json.dumps({DS.TOKEN_ENV_KEY: "tok-private"}))
        script = self.root / "script.py"
        script.write_bytes(b"")
        source = CD._build_remote_stub(env_path=str(env), payload=dict(deadline_s=budget, automatic=True),
                                       script_path=str(script), expected_sha=hashlib.sha256(b"").hexdigest(), script_zb64=None)
        out, child = io.StringIO(), Mock()
        child.stdin, child.returncode = Mock(), 0
        child.poll.side_effect = lambda: 0 if child.wait.called else None
        child.stdout.read1.side_effect = [data for _, data in events]
        timeline = iter(events)
        observed = []

        def ready(readers, writers, errors, timeout):
            self.assertFalse(env.exists())
            observed.append(out.getvalue())
            delay, _ = next(timeline)
            self.clock.advance(min(delay, timeout))
            return (readers if delay < timeout else [], [], [])

        with patch.object(subprocess, "Popen") as spawn, patch.object(select, "select", ready), redirect_stdout(out):
            spawn.return_value.__enter__.return_value = child
            exec(source, {})
        self.assertLess(json.loads(child.stdin.write.call_args.args[0])["deadline_s"], budget)
        self.assertNotIn("private", out.getvalue())
        return CR.parse_marked_json(out.getvalue()), observed, child

    def test_stream_heartbeats_before_json(self):
        pulse = b"__LABMON_SYNC_HB__\n"
        events = [(0, pulse[:-1] + b" tok-private /tmp/private.ckpt\n")]
        events += [(15, pulse)] * 10 + [(0, b'{"ok":true}\n'), (0, b"")]
        result, observed, child = self.stream_stub(268, events)
        self.assertEqual(self.clock.time(), 1150)
        self.assertTrue(result["ok"])
        self.assertEqual(observed[1:12], [pulse.decode() * n for n in range(11)])
        child.kill.assert_not_called()

    def test_idle_and_total_timeouts_reap_child(self):
        for budget, events, elapsed in ((268, [(120, b"")], 60), (268, [(19, b"__LABMON_SYNC_HB__\n"), (90, b"")], 79), (23, [(0, b"__LABMON_SYNC_HB__\n"), (60, b"")], 23)):
            self.clock.set(1000)
            result, _, child = self.stream_stub(budget, events)
            self.assertFalse(result["ok"])
            self.assertEqual(result["kind"], "timeout")
            self.assertTrue(elapsed - 1 < self.clock.time() - 1000 <= elapsed)
            child.kill.assert_called_once()

    def engine(self, runner):
        name = "session-private"
        job = dict(self.payload, session_name=name, pool_id="pool-private", submitted_by="member", instance_id="vm",
                   lease_gen=1, lease_id="lease", vm_launch_op_id="launch", project="p", relative_dir="p",
                   drive_stage="preparing", deadline=time.monotonic()+278, assigned_at=1)
        provider = CD.DriveAuthProvider(clock=lambda: 1, opener=self.opener, credential_source=lambda: dict(
            access_token="tok-valid-1", expires_at=3200, scope="https://www.googleapis.com/auth/drive"))
        config = dict(self.payload, quota_project="", root_folder_id=self.payload["pool_folder_id"],
                      identity=hashlib.sha256(b"owner").hexdigest())
        host = SimpleNamespace(colab_config=None, colab_auth=None, colab_bin="colab", pool_id=job["pool_id"], reconciled=True,
                               runner=runner, state=Mock(), stop_ev=Mock(),
                               sharing=SimpleNamespace(runtime=(provider, config)))
        host.stop_ev.is_set.return_value = False
        host.state.managed_sessions.return_value = {}
        engine = auto.AutoSync(host)
        self.addCleanup(engine.pool.shutdown)
        engine.current[name] = job
        self.enterContext(patch.object(CC, "_last", {}))
        self.enterContext(patch.object(CC, "MIN_INTERVAL", 0))
        self.enterContext(patch.object(CD.EP, "find_colab_bin", return_value="colab"))
        return engine, job

    def test_remote_error_preserves_retryable_and_status(self):
        engine, job = self.engine(self.fail)
        error = DS.DriveSyncError("合成限流", kind="rate_limit", retryable=True, status=403)
        out = io.StringIO()
        with patch.object(DS, "run_action", side_effect=error), patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out):
            self.assertEqual(DS.main(), 1)
        replies = [json.loads(out.getvalue())]
        with patch.object(CR, "exec_source_with_env", side_effect=replies), self.assertRaises(DS.DriveSyncError) as caught:
            engine._transfer(job, "prepare")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.status, 403)
        self.assertIsNone(auto._failure_reason(caught.exception))

    def test_revoked_after_account_check_never_uploads(self):
        engine, job = self.engine(self.fail)
        original = CD._check_managed_auth

        def revoke(check, auth):
            original(check, auth)
            engine.current.clear()

        with patch.object(CD, "_check_managed_auth", revoke), patch.object(CR, "exec_source_with_env") as remote:
            with self.assertRaises(CD.DriveAuthError):
                engine._transfer(job, "prepare")
            remote.assert_not_called()

    def test_one_managed_request_installs_or_reuses_verified_script(self):
        engine, job = self.engine(self.fail)
        script = self.root / "drive_sync.py"
        env = self.root / "env.json"
        original = CD._build_remote_stub

        def build(**kw):
            return original(**dict(kw, script_path=str(script)))

        def invoke(runner, exe, source, **kw):
            self.assertEqual(kw["entry"], "drive_sync")
            env.write_text(json.dumps(kw["env"]))
            stub = source(str(env))
            self.assertNotIn("tok-valid-1", stub)
            out = io.StringIO()
            with patch.object(subprocess, "Popen") as spawn, redirect_stdout(out):
                proc = spawn.return_value.__enter__.return_value
                proc.returncode = 0
                proc.stdout.read1.side_effect = [b'{"ok":true,"marker":"SYNC_IN_OK","cwd_rel":"."}\n', b""]
                with patch.object(select, "select", return_value=([proc.stdout], [], [])):
                    exec(stub, {})
            self.assertFalse(env.exists())
            self.assertEqual(script.read_bytes(), CD.sync_script_info()[0])
            self.assertEqual(spawn.call_args.args[0][-1], str(script))
            self.assertNotIn("tok-valid-1", out.getvalue())
            return CR.parse_marked_json(out.getvalue())

        with patch.object(CD, "_build_remote_stub", build), patch.object(CR, "exec_source_with_env", side_effect=invoke) as remote:
            for count in (1, 2, 3):
                if count == 2:
                    script.write_bytes(b"outdated")
                before = script.stat().st_ino if script.exists() else None
                self.assertEqual(engine._transfer(job, "prepare")["marker"], "SYNC_IN_OK")
                self.assertEqual(remote.call_count, count)
                if count == 3:
                    self.assertEqual(script.stat().st_ino, before)

    def test_refresh_must_recheck_drive_account(self):
        engine, job = self.engine(self.fail)
        provider, config = engine.host.sharing.runtime
        replies = [dict(ok=False, kind="auth")]
        accounts = [dict(user=dict(permissionId=who)) for who in ("owner", "different")]
        credentials = [dict(access_token=value) for value in ("old", "fresh")]
        with patch.object(provider, "export_vm_auth", side_effect=credentials), \
                patch.object(DS.DriveV3Client, "_request_json", side_effect=accounts) as about, \
                patch.object(CR, "exec_source_with_env", side_effect=replies) as remote, self.assertRaises(CD.DriveAuthError):
            engine._transfer(job, "prepare")
        self.assertEqual(about.call_count, 2)
        remote.assert_called_once()
        self.assertEqual(remote.call_args.kwargs["env"][DS.TOKEN_ENV_KEY], "old")

    def test_half_open_then_ready(self):
        calls = []
        start = self.clock.time()
        with patch("labmon.colab_host._host_log") as log, \
                patch.object(self.opener, "open", wraps=self.opener.open) as requests:
            engine, job = self.engine(lambda *a: self.run_cli(calls, *a))
            host, name = engine.host, job["session_name"]
            engine._work(name, job)
            host.state.note_managed_session.assert_not_called()
            delay = engine.retry[name][1] - time.monotonic()
            self.assertTrue(4 <= delay <= 6)
            self.clock.advance(delay)
            self.assertLess(self.clock.time() - start, 85)
            engine._work(name, job)
        self.assertEqual(len([c for c in requests.call_args_list if "/about?" in c.args[0].full_url]), 2)
        self.assertEqual(host.state.note_managed_session.call_args.args[1]["sync_receipt"]["state"], "ready")
        self.assertLess(self.clock.time() - start, 278)
        self.assertEqual([k for k, _ in calls], ["upload", "exec", "cleanup", "upload", "exec"])
        for key, limit in calls:
            if key == "exec":
                self.assertTrue(150 < limit <= 273)
            else:
                self.assertTrue(0 < limit <= dict(upload=20, cleanup=15)[key])
        logs = str(log.call_args_list)
        for field in ("stage=prepare", "attempt=2", "step=upload", "step=exec", "timeout"):
            self.assertIn(field, logs)
        for value in ("private", "tok-valid-1", "/tmp", "member", "@", "os.unlink"):
            self.assertNotIn(value, logs)

    def run_cli(self, calls, argv, timeout, source):
        if "upload" in argv:
            calls.append(("upload", timeout))
            self.clock.advance(3)
            return 0, "", ""
        self.assertNotIn("tok-valid-1", source)
        if source.startswith("import os"):
            calls.append(("cleanup", timeout))
            return 0, "", ""
        self.assertIn(".labmon_env_", source)
        calls.append(("exec", timeout))
        idle = float(argv[argv.index("--timeout") + 1])
        self.assertEqual(idle, 60)
        if sum(key == "exec" for key, _ in calls) == 1:
            self.clock.advance(idle)
            return 1, "", "Timeout waiting for output: no message from the kernel for 60s."
        self.clock.advance(150)
        result = dict(ok=True, marker="SYNC_IN_OK", cwd_rel=".")
        return 0, CR._BEGIN_MARK + json.dumps(result) + CR._END_MARK, ""

    def test_all_stages_keep_total_budget_after_upload(self):
        for action in ("prepare", "push_ckpt", "push_out"):
            def run(argv, timeout, source):
                if "upload" in argv:
                    return 0, "", ""
                if source.startswith("import os"):
                    return 0, "", ""
                if ".labmon_env_" in source:
                    self.assertEqual(float(argv[argv.index("--timeout")+1]), 60)
                    self.assertTrue(260 < timeout <= 273)
                    budget = float(re.search(r'"deadline_s": ([0-9.]+)', source).group(1))
                    self.assertTrue(255 < budget <= 270)
                    self.clock.advance(150)
                    return 0, "__LABMON_SYNC_HB__\n" * 10 + CR._BEGIN_MARK + '{"ok":true}' + CR._END_MARK, ""
                self.fail("受管同步不应单独探测脚本")

            with self.subTest(action=action):
                engine, job = self.engine(run)
                self.assertTrue(engine._transfer(dict(job, job_name="sample"), action)["ok"])

    def test_pushes_share_remaining_time_after_binding(self):
        guard = self.root / "guard/vm"
        guard.mkdir(parents=True)
        identity = dict(lease_id="lease", lease_gen=1, attempt_id="att", vm_launch_op_id="launch", project="p")
        (guard / "guard.json").write_text(json.dumps(dict(identity, instance_id="vm", submitted_by="member", sync_mode="auto")))
        ckpt = self.root / "ckpt"
        ckpt.mkdir()
        (ckpt / ".sync_token").write_text("v1")
        (ckpt / "weights").write_bytes(b"x")
        (self.root / "output").mkdir()
        (self.root / "job.log").write_text("done")
        real = self.opener.open

        def request(req, timeout):
            seen.append(timeout)
            self.clock.advance(2)
            return real(req, timeout=timeout)

        for action in ("push_ckpt", "push_out"):
            seen = []
            data = dict(self.payload, **identity, action=action, deadline_s=7, ckpt_src_dir=str(ckpt),
                        base_dir=str(self.root), dest_remote_spec="pool/users/member/p/runs/7")
            with self.subTest(action=action), patch.object(self.opener, "open", request):
                with self.assertRaises(DS.DriveSyncError) as err:
                    DS.run_action(data, opener=self.opener, monotonic=self.clock.time)
                self.assertEqual(err.exception.kind, "timeout")
                self.assertEqual(seen, [7, 5, 3, 1])

    def test_stream_chunks_and_retry_after(self):
        client = DS.DriveV3Client("tok-valid-1", managed=True, deadline=1100, monotonic=self.clock.time,
                                  progress=DS._heartbeat(self.clock.time), opener=self.opener, sleep=self.clock.advance, multipart_max_bytes=1, resumable_chunk_bytes=2)
        path = self.root / "part"
        path.write_bytes(b"abcdef")
        real = self.opener.open
        limits = []

        def request(req, timeout):
            if req.get_method() == "PUT":
                limits.append(timeout)
                self.clock.advance(25)
            return real(req, timeout=timeout)

        out = io.StringIO()
        with patch.object(self.opener, "open", request), redirect_stdout(out):
            client.upload_file(path, "root")
        self.assertEqual(out.getvalue(), "__LABMON_SYNC_HB__\n" * 3)
        self.assertEqual(limits, [90, 75, 50])
        with patch.object(self.opener, "open", side_effect=TimeoutError) as request_mock, \
                patch.object(DS, "_retry_delay", return_value=26), self.assertRaises(DS.DriveSyncError) as err:
            client.list_children_raw("root")
        self.assertEqual(err.exception.kind, "timeout")
        self.assertEqual(request_mock.call_count, 1)
        self.assertEqual(self.clock.time(), 1075)

    def test_upload_reports_completed_writes_before_response(self):
        for method, limit in (("PUT", 90), ("POST", 20), ("PATCH", 20)):
            with self.subTest(method=method):
                self.check_upload(method, limit)

    def check_upload(self, method, limit):
        self.clock.set(1000)
        out = io.StringIO()
        data = b"x" * (DS.RESUMABLE_CHUNK_BYTES if method == "PUT" else 32768)
        events = []

        def request(req, timeout):
            self.assertEqual(timeout, limit)
            self.assertEqual(len(req.data), len(data))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            handler = urllib.request.HTTPHandler()
            handler.add_parent(opener)
            handler.http_request(req)
            conn = http.client.HTTPConnection(req.host, blocksize=len(data) // 4)
            conn.sock = Mock()
            sent = []

            def send(buf):
                if sent:
                    self.assertEqual(out.getvalue().count(DS.SYNC_HEARTBEAT), len(sent) - 1)
                    self.clock.advance(19)
                sent.append(buf)

            conn.sock.sendall.side_effect = send
            conn.request(method, req.selector, req.data, dict(req.header_items()))
            self.assertIn(f"content-length: {len(data)}\r\n".encode(), sent[0].lower())
            self.assertNotIn(b"transfer-encoding", sent[0].lower())
            self.assertEqual(b"".join(sent[1:]), data)
            self.assertEqual(out.getvalue(), (DS.SYNC_HEARTBEAT + "\n") * 4)
            events.extend((19, line.encode()) for line in out.getvalue().splitlines(True))
            return _http_resp(req.full_url, 200, b"")

        client = DS.DriveV3Client("tok", managed=True, progress=DS._heartbeat(self.clock.time), opener=self.opener)
        with patch.object(self.opener, "open", request), redirect_stdout(out):
            client._request_raw(method, DS.DRIVE_UPLOAD_BASE + "/files?uploadType=multipart" if method != "PUT"
                                else DS.DRIVE_UPLOAD_BASE + "/session", data=data)
        result, _, child = self.stream_stub(268, events + [(0, b'{"ok":true}\n'), (0, b"")])
        self.assertTrue(result["ok"])
        child.kill.assert_not_called()

    def test_download_bytes_reports_partial_reads(self):
        fid = self.drive.add_file("root", "manifest", b"abcd")
        out = io.StringIO()
        client = DS.DriveV3Client("tok-valid-1", managed=True, progress=DS._heartbeat(self.clock.time), opener=self.opener)
        real = self.opener.open

        def request(req, timeout):
            self.assertEqual(timeout, 20)
            resp = real(req, timeout=timeout)

            def chunk(size):
                buf = resp.read(1)
                if buf:
                    self.clock.advance(19)
                return buf

            resp.read1 = chunk
            return resp

        with patch.object(self.opener, "open", request), redirect_stdout(out):
            self.assertEqual(client.download_bytes(fid), b"abcd")
        self.assertEqual(out.getvalue(), (DS.SYNC_HEARTBEAT + "\n") * 4)

    def test_large_download_emits_only_progress(self):
        project = self.drive.add_folder(self.payload["folder_id"], "p")
        ckpt = self.drive.add_folder(self.drive.add_folder(project, "checkpoints"), "7")
        generation = self.drive.add_folder(self.drive.add_folder(ckpt, DS.GENERATIONS_DIR), "v1")
        data = b"x" * 150
        fid = self.drive.add_file(generation, "private.ckpt", data)
        meta = dict(id=fid, size=len(data), md5=hashlib.md5(data).hexdigest())
        manifest = dict(generation="v1", files={"private.ckpt": meta})
        self.drive.add_file(ckpt, DS.MANIFEST_NAME, json.dumps(manifest).encode())
        real = self.opener.open
        out = io.StringIO()
        downloads = []

        def request(req, timeout):
            resp = real(req, timeout=timeout)
            if f"/files/{fid}?" not in req.full_url:
                return resp
            downloads.append(fid)
            read = resp.read

            def chunk(size):
                self.clock.advance(1)
                return read(1)

            resp.read1 = chunk
            return resp

        args = dict(self.payload, deadline_s=260, max_workers=1)
        with patch.object(DS, "_build_opener", return_value=self.opener), patch.object(self.opener, "open", request), \
                patch("sys.stdin", io.StringIO(json.dumps(args))), redirect_stdout(out):
            self.assertEqual(DS.main(monotonic=self.clock.time), 0, out.getvalue())
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[:-1], ["__LABMON_SYNC_HB__"] * 10)
        self.assertEqual(json.loads(lines[-1])["marker"], "SYNC_IN_OK")
        self.assertEqual(downloads, [fid])
        self.assertEqual((self.root / "leases/att/ckpt/private.ckpt").read_bytes(), data)

    def test_expired_download_does_not_replace(self):
        fid = self.drive.add_file("root", "sample", b"abc")
        path = self.root / "sample"
        path.write_bytes(b"old")
        real = self.opener.open

        def expired(req, timeout):
            self.assertEqual(timeout, 0.01, "毫秒余量不可向上取整")
            self.clock.advance(1)
            return real(req, timeout=timeout)

        self.clock.set(0)
        client = DS.DriveV3Client("tok-valid-1", managed=True, deadline=0.01, monotonic=self.clock.time, opener=self.opener)

        with patch.object(self.opener, "open", expired), self.assertRaises(DS.DriveSyncError) as err:
            client.download_file(self.drive.meta_of(self.drive.items[fid]), path)
        self.assertEqual(err.exception.kind, "timeout")
        self.assertEqual(path.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("*.part")))

    def test_oauth_retry_cannot_borrow_time(self):
        token = self.root / "auth.json"
        token.write_text(json.dumps(dict(refresh_token="refresh", client_id="test", client_secret="secret")))
        pause = Mock()
        provider = CD.DriveAuthProvider(token_path=token, opener=self.opener, sleep=pause)
        with patch.object(self.opener, "open", side_effect=TimeoutError) as request, self.assertRaises(DS.DriveSyncError) as err:
            provider.run_with_auth(self.fail, managed_check=lambda _: True, deadline=time.monotonic() + .5)
        self.assertEqual(err.exception.kind, "timeout")
        self.assertEqual(request.call_count, 1)
        self.assertLessEqual(request.call_args.kwargs["timeout"], .5)
        pause.assert_not_called()

    def test_probe_hit_cannot_run_sync(self):
        script = self.root / "cached.py"
        script.write_bytes(b"")
        source = CD._build_remote_stub(env_path=None, payload={}, script_path=str(script),
                                       expected_sha=hashlib.sha256(b"").hexdigest(), script_zb64=None)
        out = io.StringIO()
        with patch.object(subprocess, "Popen") as spawn, redirect_stdout(out):
            exec(source, {})
        spawn.assert_not_called()
        self.assertEqual(CR.parse_marked_json(out.getvalue()), dict(ok=True, need_script=False))

    def test_untrusted_error_fields(self):
        secret = "private@example.invalid /tmp/token"
        error = type("private", (DS.DriveSyncError,), {})(secret, kind=secret)
        with patch("labmon.colab_host._host_log") as log:
            auto._SyncLog(dict(pool_id=secret, session_name=secret, drive_stage="cancel_prepare"), 1)("guard_reserve", error)
        self.assertIn("step=guard_reserve", str(log.call_args))
        self.assertIn("stage=cancel_prepare", str(log.call_args))
        self.assertIn("kind=other", str(log.call_args))
        self.assertNotIn("private", str(log.call_args))

    def test_managed_check_required_before_upload(self):
        runner = Mock()
        provider = CD.DriveAuthProvider(clock=lambda: 1, credential_source=lambda: dict(
            access_token="tok-valid-1", expires_at=3200, scope="https://www.googleapis.com/auth/drive"))
        args = dict(self.payload, ckpt_dest_dir=str(self.root))
        for check in (None, lambda auth: False):
            with self.assertRaises(CD.DriveAuthError), patch.object(CD.EP, "find_colab_bin", return_value="colab"):
                CD.run_remote_drive_action("prepare", args, auth_provider=provider, runner=runner,
                                           server="test", managed_check=check)
        runner.assert_not_called()

    def test_short_window_reserves_cleanup_even_when_upload_times_out(self):
        calls = []

        def runner(argv, timeout, source):
            calls.append(timeout)
            if "upload" in argv:
                raise subprocess.TimeoutExpired("upload", timeout)
            self.assertIn("os.unlink", source)
            self.assertLessEqual(float(argv[-1]), timeout)
            return 0, "", ""

        with patch.object(CC, "_last", {}), patch.object(CC, "MIN_INTERVAL", 0), self.assertRaises(CR.ProbeError) as err:
            CR.exec_source_with_env(runner, "colab", lambda _: "pass", env={"EXAMPLE_TOKEN": "secret"},
                                    entry="drive_sync", deadline=time.monotonic()+12, timeout=278)
        self.assertEqual(err.exception.kind, "timeout")
        self.assertEqual(len(calls), 2)
        self.assertTrue(0 < calls[0] <= 7 and 0 < calls[1] <= 12)
