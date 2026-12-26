"""纯 Python Google Drive OAuth 客户端、两级 Client ID 自动发现与看板接口全离线回归测试（#1239）。"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

from labmon import backup, colab_drive, colab_drive_sync as CDS, drive_oauth as DO, ephemeral as EP
from tests import fixtures
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.test_colab_drive import FakeDriveState, _make_drive_opener

SAMPLE_CID = "123456789012-syntheticoauthclient.apps.googleusercontent.com"
SAMPLE_SECRET = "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12345"
BOARD_CID = "987654321098-boardteamclientid0000.apps.googleusercontent.com"
BOARD_SECRET = "GOCSPX-BoardTeamDesktopSecret67890"


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class _MockTokenOpener:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, str]] = []

    def open(self, req: urllib.request.Request, timeout: float = 0) -> _FakeResp:
        body = (req.data or b"").decode("utf-8")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
        self.calls.append(form)
        return self._handler(req.full_url, form)


def _http_call(port: int, method: str, path: str, *, token: str = "", body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        raw = b""
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method in ("POST", "PUT", "PATCH", "DELETE"):
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw if body is not None else None, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = data
        return resp.status, hdrs, parsed
    finally:
        conn.close()


class DriveOAuthLockTest(LargeTest):
    def test_commit_excludes_other_process_until_cache_publication(self):
        path = fixtures.mkdtemp(self, prefix="labmon-oauth-lock-") / "auth.json"
        DO.save_local_token(dict(refresh_token="synthetic-refresh"), token_path=path)
        snapshot = DO.load_local_token(path)
        # 子进程只探测空锁文件，不传递授权内容。
        program = """
import sys
from labmon.worker.osutil import file_lock
try:
    with file_lock(sys.argv[1], nonblocking=True):
        pass
except BlockingIOError:
    sys.exit(3)
"""

        def probe():
            return subprocess.run(
                [sys.executable, "-c", program, str(path) + ".lock"], cwd=Path(__file__).resolve().parents[1],
                timeout=10, capture_output=True,
            ).returncode

        with DO.commit_local_refresh(snapshot, dict(access_token="synthetic-fresh"), token_path=path):
            self.assertEqual(probe(), 3)
        self.assertEqual(probe(), 0)


class DriveOAuthParseAndDiscoveryTest(SmallTest):
    def setUp(self) -> None:
        self.tmp = fixtures.mkdtemp(self, prefix="labmon-doauth-")
        DO.invalidate_board_client_cache()

    def test_logout_delete_failure_is_private_and_does_not_notify(self):
        path = self.tmp / "auth.json"
        record = dict(refresh_token="synthetic-refresh", client_secret="synthetic-secret")
        DO.save_local_token(record, token_path=path)
        called = []
        for failure in (PermissionError, OSError):
            out, err = io.StringIO(), io.StringIO()
            with (patch.object(Path, "unlink", side_effect=failure(str(record))),
                  contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                  self.assertNoLogs(level="DEBUG")):
                with self.assertRaises(DO.DriveOAuthError) as ctx:
                    DO.clear_local_token(token_path=path)
                for args in (["--logout"], ["--logout", "--json"]):
                    rc = DO.drive_login_cli(args, token_path=path, notify_board_auth=called.append)
                    self.assertNotEqual(rc, 0)
            output = str(ctx.exception) + out.getvalue() + err.getvalue()
            self.assertFalse(any(value in output for value in record.values()))
            result = json.loads(out.getvalue())
            self.assertFalse(result["ok"])
            self.assertFalse(result["logged_out"])
            self.assertEqual(result["code"], "logout_failed")
            self.assertIn("失败", err.getvalue())
            self.assertTrue(path.is_file())
            self.assertFalse(called)

    def test_refresh_http_error_does_not_echo_response(self):
        def reject(url, form):
            body = json.dumps(dict(access_token="synthetic-unknown", **form)).encode()
            raise urllib.error.HTTPError(url, 401, "拒绝", {}, io.BytesIO(body))

        with self.assertRaises(DO.DriveOAuthError) as ctx, self.assertNoLogs(level="DEBUG"):
            DO.refresh_access_token(client_id="synthetic-client", client_secret="synthetic-secret",
                                    refresh_token="synthetic-refresh", opener=_MockTokenOpener(reject))
        self.assertFalse("synthetic-" in str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_logout_missing_is_idempotent(self):
        path = self.tmp / "missing" / "auth.json"
        calls = []
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = DO.drive_login_cli(["--logout", "--json"], token_path=path, notify_board_auth=calls.append)
            result = json.loads(out.getvalue())
            self.assertEqual(rc, 0)
            self.assertTrue(result["ok"] and result["logged_out"])
            self.assertFalse(result["removed"])
        self.assertEqual(calls, [False, False])
        self.assertFalse(path.exists())

    def test_same_login_after_logout_fences_old_snapshot(self):
        path = self.tmp / "auth.json"
        record = dict(refresh_token="synthetic-refresh")
        DO.save_local_token(record, token_path=path)
        before = DO.load_local_token(path)
        self.assertTrue(DO.clear_local_token(token_path=path))
        DO.save_local_token(record, token_path=path)
        with self.assertRaises(DO.DriveOAuthError):
            with DO.commit_local_refresh(before, dict(access_token="synthetic-late"), token_path=path):
                self.fail("旧登录不能发布缓存")
        self.assertFalse("access_token" in DO.load_local_token(path))

    def test_callback_theme(self) -> None:
        for ok, color in ((True, "#4cc38a"), (False, "#ff6b6b")):
            page = DO._callback_html("授权", "结果", ok=ok).decode()
            self.assertIn("color-scheme:light dark", page)
            dark = page.split("@media (prefers-color-scheme: dark)", 1)[1]
            self.assertIn("background:#121519;color:#e6e8ec", dark)
            self.assertIn("h1{color:" + color + "}", dark)

    def test_parse_installed_flat_and_reject_invalid(self) -> None:
        installed = {
            "installed": {
                "client_id": SAMPLE_CID,
                "client_secret": SAMPLE_SECRET,
                "auth_uri": DO.DEFAULT_AUTH_URI,
                "token_uri": DO.DEFAULT_TOKEN_URI,
            }
        }
        p1 = DO.parse_oauth_client_payload(json.dumps(installed))
        self.assertEqual(p1["client_id"], SAMPLE_CID)
        self.assertEqual(p1["client_secret"], SAMPLE_SECRET)
        p2 = DO.parse_oauth_client_payload({"raw_json": json.dumps(installed), "app_name": " Labmon Drive "})
        self.assertEqual(p2["app_name"], "Labmon Drive")
        p3 = DO.parse_oauth_client_payload({"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET})
        self.assertEqual(p3["token_uri"], DO.DEFAULT_TOKEN_URI)
        self.assertTrue(DO.mask_client_id(SAMPLE_CID).startswith("123456…"))
        with self.assertRaisesRegex(ValueError, "Web 应用"):
            DO.parse_oauth_client_payload({"web": {"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET}})
        with self.assertRaisesRegex(ValueError, "Google 官方 HTTPS"):
            DO.parse_oauth_client_payload({"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET, "token_uri": "https://evil.example/token"})

    def test_two_level_client_discovery_precedence(self) -> None:
        local_p = self.tmp / "drive_oauth_client.json"
        board_calls = 0

        def _fetch():
            nonlocal board_calls
            board_calls += 1
            return {"configured": True, "client_id": BOARD_CID, "client_secret": BOARD_SECRET, "app_name": "TeamDrive"}

        # 1. 本机缺失 -> 自动回退看板团队配置
        cfg_b, src_b = DO.resolve_oauth_client(client_path=local_p, board_fetcher=_fetch)
        self.assertEqual(src_b, "board")
        self.assertEqual(cfg_b["client_id"], BOARD_CID)
        self.assertEqual(board_calls, 1)

        # 2. 本机配置存在 -> 本机优先，不请求看板
        DO.save_local_client({"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET}, client_path=local_p)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(local_p.stat().st_mode), 0o600)
        cfg_l, src_l = DO.resolve_oauth_client(client_path=local_p, board_fetcher=_fetch)
        self.assertEqual(src_l, "local")
        self.assertEqual(cfg_l["client_id"], SAMPLE_CID)
        self.assertEqual(board_calls, 1)

        # 3. 两级都缺失 -> 稳定错误码 oauth_client_missing
        local_p.unlink()
        with self.assertRaises(DO.DriveOAuthError) as ctx:
            DO.resolve_oauth_client(client_path=local_p, board_fetcher=lambda: {"configured": False})
        self.assertEqual(ctx.exception.code, "oauth_client_missing")

    def test_invalid_grant_refresh_yields_token_expired_guide(self) -> None:
        def _fail(url: str, form: dict[str, str]):
            body = json.dumps({"error": "invalid_grant", "error_description": "Token has been expired or revoked."}).encode("utf-8")
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))

        opener = _MockTokenOpener(_fail)
        with self.assertRaises(DO.DriveOAuthError) as ctx:
            DO.refresh_access_token(
                client_id=SAMPLE_CID,
                client_secret=SAMPLE_SECRET,
                refresh_token="1//expired-rt",
                opener=opener,
                sleep=lambda _: None,
            )
        self.assertEqual(ctx.exception.code, "token_expired")
        self.assertIn("labmon colab drive-login", str(ctx.exception))
        self.assertIn("发布应用", str(ctx.exception))

        # DriveAuthProvider 刷新命中 invalid_grant 时同样保留 token_expired 错误码
        tok_p = self.tmp / "tok.json"
        DO.save_local_token({
            "access_token": "old-at",
            "refresh_token": "1//expired-rt",
            "expires_at": 100.0,
            "scope": DO.DRIVE_SCOPE,
            "client_id": SAMPLE_CID,
            "client_secret": SAMPLE_SECRET,
        }, token_path=tok_p)
        prov = colab_drive.DriveAuthProvider(token_path=tok_p, opener=opener, clock=lambda: 500.0)
        with self.assertRaises(colab_drive.DriveAuthError) as pctx:
            prov.local_auth()
        self.assertEqual(pctx.exception.code, "token_expired")


class DriveOAuthPkceCliTest(MediumTest):
    def setUp(self) -> None:
        self.tmp = fixtures.mkdtemp(self, prefix="labmon-pkce-")
        self.client_p = self.tmp / "drive_oauth_client.json"
        self.token_p = self.tmp / "drive_oauth.json"
        DO.invalidate_board_client_cache()

    def _make_exchange_opener(self) -> _MockTokenOpener:
        def _exchange(url: str, form: dict[str, str]) -> _FakeResp:
            self.assertEqual(form["grant_type"], "authorization_code")
            self.assertGreaterEqual(len(form["code_verifier"]), 43)
            return _FakeResp({
                "access_token": "ya29.pkce-ok-1",
                "refresh_token": "1//pkce-rt-1",
                "expires_in": 3600,
                "scope": DO.DRIVE_SCOPE,
                "token_type": "Bearer",
            })

        return _MockTokenOpener(_exchange)

    def _make_browser_driver(self, seen: list[int]):
        def _fake_browser(auth_url: str) -> bool:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
            self.assertEqual(qs["code_challenge_method"], ["S256"])
            self.assertEqual(qs["access_type"], ["offline"])
            self.assertEqual(qs["scope"], [DO.DRIVE_SCOPE])
            redirect, state = qs["redirect_uri"][0], qs["state"][0]

            # 回环服务已在独立线程运行，同步记完两次响应再返回，避免断言抢先读取 seen。
            try:
                urllib.request.urlopen(f"{redirect}?state=wrong&code=bad", timeout=5)
            except urllib.error.HTTPError as exc:
                exc.read()
                seen.append(exc.code)
            with urllib.request.urlopen(f"{redirect}?state={urllib.parse.quote(state)}&code=auth-code-ok", timeout=5) as r:
                r.read()
                seen.append(r.status)
            return True

        return _fake_browser

    def test_pkce_loopback_and_client_file(self) -> None:
        raw_dl = self.tmp / "gcloud_desktop.json"
        raw_dl.write_text(json.dumps({"installed": {"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET}}), encoding="utf-8")
        seen: list[int] = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch("sys.stdin", io.StringIO("")):
            rc = DO.drive_login_cli(
                ["--client-file", str(raw_dl), "--timeout", "10"],
                client_path=self.client_p,
                token_path=self.token_p,
                open_browser=self._make_browser_driver(seen),
                opener=self._make_exchange_opener(),
                clock=lambda: 1000.0,
                sleep=lambda _: None,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [400, 200])
        self.assertIn("高级 → 转至应用（不安全）→ 继续", buf.getvalue())
        self.assertTrue(self.client_p.is_file() and self.token_p.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.token_p.stat().st_mode), 0o600)

    def test_status_logout_and_no_browser(self) -> None:
        DO.save_local_client({"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET, "app_name": "LabDrive"}, client_path=self.client_p)
        DO.save_local_token({
            "access_token": "ya29.ok",
            "refresh_token": "1//rt-ok",
            "expires_at": 1500.0,
            "scope": DO.DRIVE_SCOPE,
            "client_id": SAMPLE_CID,
            "client_secret": SAMPLE_SECRET,
        }, token_path=self.token_p)
        st_buf = io.StringIO()
        with contextlib.redirect_stdout(st_buf):
            rc_st = DO.drive_status_cli(["--json"], client_path=self.client_p, token_path=self.token_p, clock=lambda: 1050.0)
        self.assertEqual(rc_st, 0)
        st = json.loads(st_buf.getvalue())
        self.assertTrue(st["logged_in"])
        self.assertEqual(st["client_source"], "local")
        self.assertNotIn(SAMPLE_SECRET, st_buf.getvalue())

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            self.assertEqual(DO.drive_login_cli(["--logout", "--json"], client_path=self.client_p, token_path=self.token_p), 0)
        self.assertFalse(self.token_p.exists())
        self.assertTrue(self.client_p.exists())

        # --no-browser 打印授权 URL 且不调浏览器打开器
        browser_called: list[str] = []
        nb_buf = io.StringIO()
        with contextlib.redirect_stdout(nb_buf):
            res = DO.run_pkce_login(
                client={"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET, "app_name": "LabDrive"},
                token_path=self.token_p,
                no_browser=True,
                timeout_s=10.0,
                open_browser=lambda u: browser_called.append(u),
                on_auth_url=lambda u, _p: self._make_browser_driver([])(u),
                opener=self._make_exchange_opener(),
                clock=lambda: 2000.0,
                sleep=lambda _: None,
            )
        self.assertTrue(res["ok"])
        self.assertFalse(browser_called)

    def test_no_browser_json_emits_auth_url_on_stderr_and_pure_json_stdout(self) -> None:
        DO.save_local_client({"client_id": SAMPLE_CID, "client_secret": SAMPLE_SECRET, "app_name": "LabDrive"}, client_path=self.client_p)
        seen_urls: list[str] = []
        driver = self._make_browser_driver([])

        class _StderrWatcher(io.StringIO):
            def write(self, s: str) -> int:
                n = super().write(s)
                for line in s.splitlines():
                    if line.startswith("https://accounts.google.com/"):
                        seen_urls.append(line.strip())
                        driver(line.strip())
                return n

        out_buf = io.StringIO()
        err_buf = _StderrWatcher()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = DO.drive_login_cli(
                ["--no-browser", "--json", "--timeout", "10"],
                client_path=self.client_p,
                token_path=self.token_p,
                open_browser=lambda _u: self.fail("--no-browser 不得调用浏览器"),
                opener=self._make_exchange_opener(),
                clock=lambda: 2000.0,
                sleep=lambda _: None,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_urls), 1)
        self.assertIn("高级 → 转至 LabDrive（不安全）→ 继续", err_buf.getvalue())
        self.assertIn("ssh -L ", err_buf.getvalue())
        parsed = json.loads(out_buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertNotIn(SAMPLE_SECRET, out_buf.getvalue())
        self.assertNotIn(SAMPLE_SECRET, err_buf.getvalue())


class BoardDriveOAuthApiTest(MediumTest):
    def setUp(self) -> None:
        fixtures.isolated(self, lan="on")
        DO.invalidate_board_client_cache()
        self.srv = fixtures.board(self, scopes=("read", "project", "admin"), name="boss", role="admin")
        self.port = self.srv.server_address[1]
        self.tok_admin = fixtures.make_token("boss", "admin", ("read", "project", "admin"))
        self.tok_user = fixtures.make_token("alice", "user", ("read", "project"))

    def test_permissions_masking_dual_order_and_backup_skip(self) -> None:
        url = "/api/colab/drive-oauth-client"
        # 未登录 401
        self.assertEqual(_http_call(self.port, "GET", url)[0], 401)
        self.assertEqual(_http_call(self.port, "GET", f"{url}?for=cli")[0], 401)
        # 普通用户写/删 403
        self.assertEqual(_http_call(self.port, "POST", url, token=self.tok_user, body={"client_id": BOARD_CID, "client_secret": BOARD_SECRET})[0], 403)
        self.assertEqual(_http_call(self.port, "DELETE", url, token=self.tok_user)[0], 403)

        # 公网入口管理员禁写（lan=True 路由在公网入口隐身返回 404）
        self.srv.entry = "public"
        self.assertEqual(_http_call(self.port, "POST", url, token=self.tok_admin, body={"client_id": BOARD_CID, "client_secret": BOARD_SECRET})[0], 404)
        self.assertEqual(_http_call(self.port, "DELETE", url, token=self.tok_admin)[0], 404)
        self.srv.entry = "lan"

        # 内网管理员保存 Google Cloud 原始 installed JSON，响应绝不回显明文 secret
        installed = {"installed": {"client_id": BOARD_CID, "client_secret": BOARD_SECRET}}
        st, _, saved = _http_call(self.port, "POST", url, token=self.tok_admin, body={"raw_json": json.dumps(installed), "app_name": "LabDrive"})
        self.assertEqual(st, 200)
        self.assertTrue(saved["configured"])
        self.assertNotIn("client_secret", saved)
        self.assertNotIn(BOARD_SECRET, json.dumps(saved))
        self.assertEqual(saved["app_name"], "LabDrive")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(DO.board_client_path().stat().st_mode), 0o600)

        # 顺序 A：先 admin 后 user；顺序 B：先 user 后 admin，默认 GET 绝不泄露 secret 且 can_manage 正确隔离
        for tok, expect_manage in ((self.tok_admin, True), (self.tok_user, False), (self.tok_user, False), (self.tok_admin, True)):
            st_g, _, body_g = _http_call(self.port, "GET", url, token=tok)
            self.assertEqual(st_g, 200)
            self.assertEqual(body_g["can_manage"], expect_manage)
            self.assertNotIn("client_secret", body_g)
            self.assertEqual(body_g["client_id_masked"], DO.mask_client_id(BOARD_CID))
            self.assertNotIn("client_id", body_g)
            self.assertNotIn(BOARD_SECRET, json.dumps(body_g))

        # CLI 拉取端点（?for=cli）向已登录普通成员下发桌面客户端标识并禁缓存
        st_c, hdrs_c, body_c = _http_call(self.port, "GET", f"{url}?for=cli", token=self.tok_user)
        self.assertEqual(st_c, 200)
        self.assertEqual(body_c["client_id"], BOARD_CID)
        self.assertEqual(body_c["client_secret"], BOARD_SECRET)
        self.assertIn("no-store", hdrs_c.get("cache-control", ""))

        # 团队客户端配置不进冷备
        self.assertIn(DO.BOARD_CLIENT_FILENAME, backup.SKIP)
        self.assertTrue(backup._skip(DO.board_client_path(), DO.BOARD_CLIENT_FILENAME))
        with patch.object(backup.DP, "head", return_value="deadbeef"):
            self.assertNotIn(DO.BOARD_CLIENT_FILENAME.encode("utf-8"), backup.make_bytes())

        # 删除后清空
        st_d, _, cleared = _http_call(self.port, "DELETE", url, token=self.tok_admin)
        self.assertEqual(st_d, 200)
        self.assertFalse(cleared["configured"])

    def test_drive_auth_api_auth_validation_lease_and_me(self) -> None:
        from labmon import users as U
        tok_read = fixtures.make_token("alice", "user", ("read",))
        url = "/api/account/drive-auth"
        # 未登录 401，仅 read 作用域 403
        self.assertEqual(_http_call(self.port, "POST", url, body={"authorized": True})[0], 401)
        self.assertEqual(_http_call(self.port, "POST", url, token=tok_read, body={"authorized": True})[0], 403)
        # 拒绝非布尔与多余凭据字段
        self.assertEqual(_http_call(self.port, "POST", url, token=self.tok_user, body={"authorized": "yes"})[0], 400)
        self.assertEqual(_http_call(self.port, "POST", url, token=self.tok_user, body={"authorized": True, "refresh_token": "secret"})[0], 400)
        # 先保存 google_email，验证写/清 drive_auth_at 不覆盖已有邮箱与 revision
        U.set_google_email("alice", "alice@example.test")
        # 备机返回 409 standby
        with patch("labmon.lease.primary", return_value=False):
            st_sb, _, b_sb = _http_call(self.port, "POST", url, token=self.tok_user, body={"authorized": True})
        self.assertEqual(st_sb, 409)
        self.assertTrue(b_sb.get("standby"))
        # 主节点写入并随 GET /api/me 暴露
        st_on, _, b_on = _http_call(self.port, "POST", url, token=self.tok_user, body={"authorized": True})
        self.assertEqual(st_on, 200)
        self.assertIsInstance(b_on["drive_auth_at"], float)
        self.assertGreater(b_on["drive_auth_at"], 0)
        st_me, _, me = _http_call(self.port, "GET", "/api/me", token=self.tok_user)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["drive_auth_at"], b_on["drive_auth_at"])
        self.assertEqual(U.get_google_email("alice")["google_email"], "alice@example.test")
        self.assertEqual(U.get_google_email("alice")["revision"], 1)
        # 清空
        st_off, _, b_off = _http_call(self.port, "POST", url, token=self.tok_user, body={"authorized": False})
        self.assertEqual(st_off, 200)
        self.assertIsNone(b_off["drive_auth_at"])
        self.assertIsNone(_http_call(self.port, "GET", "/api/me", token=self.tok_user)[2]["drive_auth_at"])
        self.assertEqual(U.get_google_email("alice")["google_email"], "alice@example.test")

    def test_drive_login_cli_enter_prompt_i18n_and_silent_notify(self) -> None:
        tmp = fixtures.mkdtemp(self, prefix="labmon-dguide-")
        cp, tp = tmp / "client.json", tmp / "token.json"
        DO.save_local_client({"client_id": BOARD_CID, "client_secret": BOARD_SECRET, "app_name": "LabDrive"}, client_path=cp)
        zh = DO.first_login_browser_hint("LabDrive", lang="zh-CN")
        en = DO.first_login_browser_hint("LabDrive", lang="en")
        for needle in ("为什么弹警告", "安不安全", "怎么点", "0600", "LabDrive", "高级 → 转至 LabDrive（不安全）→ 继续"):
            self.assertIn(needle, zh)
        for needle in ("Why the warning", "Is it safe", "What to click", "0600", "LabDrive", "Advanced → Go to LabDrive (unsafe) → Continue"):
            self.assertIn(needle, en)

        # Ctrl+C 取消：先展示说明、等回车、不打开浏览器
        events: list[str] = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc_cancel = DO.drive_login_cli(
                ["--timeout", "5"], client_path=cp, token_path=tp, lang="en",
                prompt_enter=lambda msg: (_ for _ in ()).throw(KeyboardInterrupt()),
                open_browser=lambda _u: events.append("browser"),
            )
        self.assertEqual(rc_cancel, 130)
        self.assertEqual(events, [])
        self.assertIn("Why the warning", buf.getvalue())

        # 成功按回车后才打开浏览器，并仅向 /api/account/drive-auth 发送 {"authorized": true}（绝不含 token）
        pkce = DriveOAuthPkceCliTest("run")
        pkce.token_p = tp
        seen_calls: list[tuple[str, str, dict | None]] = []

        def _fake_board_call(method: str, path: str, body: dict | None = None, **kw):
            seen_calls.append((method, path, body))
            st, _, resp = _http_call(self.port, method, path, token=self.tok_admin, body=body)
            self.assertEqual(st, 200)
            return resp

        with patch("labmon.client.call", side_effect=_fake_board_call):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc_ok = DO.drive_login_cli(
                    ["--timeout", "10"], client_path=cp, token_path=tp, lang="zh-CN",
                    prompt_enter=lambda _m: events.append("enter"),
                    open_browser=lambda u: (events.append("browser"), pkce._make_browser_driver([])(u))[0],
                    opener=pkce._make_exchange_opener(), clock=lambda: 3000.0, sleep=lambda _: None,
                )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(events, ["enter", "browser"])
        self.assertEqual(seen_calls, [("POST", "/api/account/drive-auth", {"authorized": True})])
        self.assertIsInstance(_http_call(self.port, "GET", "/api/me", token=self.tok_admin)[2]["drive_auth_at"], float)

        # notify 异常静默跳过不影响 --logout 返回 0
        with contextlib.redirect_stdout(io.StringIO()):
            rc_out = DO.drive_login_cli(
                ["--logout"], client_path=cp, token_path=tp,
                notify_board_auth=lambda _v: (_ for _ in ()).throw(RuntimeError("offline")),
            )
        self.assertEqual(rc_out, 0)

    def test_default_board_auth_notifier_without_client_toml(self) -> None:
        from labmon import client as CL
        cfg_dir = fixtures.mkdtemp(self, prefix="labmon-notoml-")
        conf_p = cfg_dir / "client.toml"
        tok_p = cfg_dir / "client.token"
        self.assertFalse(conf_p.exists())
        env = {"LABMON_CLIENT": str(conf_p), "LABMON_TOKEN": ""}
        # 1. 无 client.toml 且无本机令牌：静默跳过，不发请求
        with patch.dict(os.environ, env, clear=False), patch.object(CL, "call") as m_call:
            os.environ.pop("LABMON_TOKEN", None)
            DO._default_board_auth_notifier(True)
            m_call.assert_not_called()
        # 2. 无 client.toml 但有 client.token：沿用默认本机入口正常发送 POST /api/account/drive-auth
        tok_p.write_text(self.tok_user + "\n", encoding="utf-8")
        with patch.dict(os.environ, env, clear=False), \
             patch.object(CL.dist, "version", return_value="test"), \
             patch.object(CL.config, "lan_url", return_value=(f"http://127.0.0.1:{self.port}", None)):
            os.environ.pop("LABMON_TOKEN", None)
            DO._default_board_auth_notifier(True)
        me_on = _http_call(self.port, "GET", "/api/me", token=self.tok_user)[2]
        self.assertIsInstance(me_on["drive_auth_at"], float)
        with patch.dict(os.environ, env, clear=False), \
             patch.object(CL.dist, "version", return_value="test"), \
             patch.object(CL.config, "lan_url", return_value=(f"http://127.0.0.1:{self.port}", None)):
            os.environ.pop("LABMON_TOKEN", None)
            DO._default_board_auth_notifier(False)
        self.assertIsNone(_http_call(self.port, "GET", "/api/me", token=self.tok_user)[2]["drive_auth_at"])


class PurePythonDriveOpsTest(MediumTest):
    def setUp(self) -> None:
        fixtures.isolated(self, lan="off")
        self.tmp = fixtures.mkdtemp(self, prefix="labmon-pydrive-")
        self.fake = FakeDriveState(valid_tokens={"ya29.member-1"})
        self.opener = _make_drive_opener(self.fake)
        self.provider = colab_drive.DriveAuthProvider(
            credential_source=lambda: {"access_token": "ya29.member-1", "expires_at": 1_900_000_000.0, "scope": DO.DRIVE_SCOPE},
            opener=self.opener,
            clock=lambda: 1_899_990_000.0,
        )
        self.client = CDS.DriveV3Client(token_provider=self.provider.make_token_provider(), opener=self.opener, sleep=lambda _: None)

    def test_pure_python_ls_quota_breakdown_and_trash_cleanup(self) -> None:
        pool_root = self.fake.add_folder("root", "labmon_pool")
        proj_dir = self.fake.add_folder(pool_root, "projects")
        demo_dir = self.fake.add_folder(proj_dir, "demo")
        self.fake.add_file(demo_dir, "model.pt", b"x" * 2048)
        self.fake.add_file("root", "old.bin", b"y" * 1024)
        tid = self.fake.add_file("root", "deleted.bin", b"z" * 4096)
        self.fake.items[tid]["trashed"] = True

        # list_dir_entries / list_tree_entries / get_about_quota / read_drive_quota / scan_drive_breakdown / drive_cleanup_cli
        entries = self.client.list_dir_entries(["labmon_pool", "projects", "demo"])
        self.assertEqual([e["name"] for e in entries], ["model.pt"])
        tree, terr = self.client.list_tree_entries(["labmon_pool"])
        self.assertIsNone(terr)
        self.assertTrue(any(e["Path"] == "projects/demo/model.pt" for e in (tree or [])))
        quota = self.client.get_about_quota()
        self.assertEqual(int(quota["storageQuota"]["usageInDriveTrash"]), 4096)

        q_ep = EP.read_drive_quota(auth_provider=self.provider, opener=self.opener, scan=True, pool_root="labmon_pool")
        self.assertIsNotNone(q_ep)
        self.assertEqual(q_ep["remote"], "drive")
        self.assertEqual(q_ep["total_gb"], 15.0)
        self.assertIn("pool_summary", q_ep["scan"])
        bd = EP.scan_drive_breakdown(self.client, pool_root="labmon_pool")
        self.assertIsNotNone(bd)
        self.assertEqual(bd["scope"], "labmon_only")
        self.assertIn("pool_summary", bd)
        buf = io.StringIO()
        with patch.object(EP, "sync_colab_usage", return_value=0), contextlib.redirect_stdout(buf):
            rc = EP.drive_cleanup_cli(auth_provider=self.provider, opener=self.opener)
        self.assertEqual(rc, 0)
        self.assertNotIn(tid, self.fake.items)

        # labmon colab drive ls
        member_client = CDS.DriveV3Client(
            token_provider=self.provider.make_token_provider(),
            root_folder_id=demo_dir,
            opener=self.opener,
            sleep=lambda _: None,
        )
        pool_info = {"pools": [{"pool_id": "colab:alice", "drive_scope_level": "full", "my_drive": {"state": "shared", "folder_id": demo_dir}}]}
        ls_buf = io.StringIO()
        with patch("labmon.client.call", return_value=pool_info), \
             patch.object(colab_drive, "DriveAuthProvider", return_value=self.provider), \
             patch.object(CDS, "DriveV3Client", return_value=member_client), \
             contextlib.redirect_stdout(ls_buf):
            rc_ls = colab_drive.drive_cli(["ls", "colab:alice"])
        self.assertEqual(rc_ls, 0)
        self.assertIn("model.pt", ls_buf.getvalue())

    def test_scan_only_queries_named_roots_and_skips_shortcuts(self):
        private = self.fake.add_folder("root", "private")
        self.fake.add_file(private, "never-list.bin", b"hidden")
        root = self.fake.add_folder("root", "labmon")
        self.fake.add_shortcut("root", "labmon_pool", private)
        self.fake.add_shortcut(root, "cache", private)
        data = self.fake.add_folder(root, "datasets")
        self.fake.add_file(data, "fake/subdir.bin", b"x")
        self.fake.add_file(self.fake.add_folder(data, "demo"), "sample.bin", b"abc")
        skipped = self.fake.add_folder(root, "unlisted")
        with patch.object(self.client, "list_children_raw", wraps=self.client.list_children_raw) as listing:
            scan = EP.scan_drive_breakdown(self.client, pool_root="private", live_bytes=10)
        parents = {call.args[0] for call in listing.call_args_list if not call.kwargs.get("names")}
        self.assertFalse({"root", private, skipped} & parents)
        self.assertEqual(scan["shared_dirs"][0]["subdirs"], [dict(name="demo", bytes=3, files=1)])
        self.assertNotIn("private", json.dumps(scan))
        self.assertIsNone(EP.scan_drive_breakdown(self.client, pool_root="labmon_pool", quiet=True))
        self.assertEqual(self.client.list_tree_entries(["labmon_pool"]), (None, "not_dir"))
        for _, url, _ in self.fake.requests:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("q", [""])[0]
            self.assertIn("in parents", query)
            self.assertNotIn(f"'{private}' in parents", query)
            if any(f"'{fid}' in parents" in query for fid in ("root", root)):
                self.assertIn("name =", query)

    def test_fixed_layers_query_only_allowed_names_and_count_bound_targets(self):
        root = self.fake.add_folder("root", "labmon_pool")
        users = self.fake.add_folder(root, "users")
        bob = self.fake.add_folder(users, "bob")
        shared = self.fake.add_folder(root, "shared")
        team = self.fake.add_folder(bob, "team")
        self.fake.add_file(self.fake.add_folder(team, "experiment"), "result", b"123")
        self.fake.add_file(self.fake.add_folder(bob, "experiment"), "secret", b"1234")
        for parent in (root, shared, bob, team):
            self.fake.add_file(self.fake.add_folder(parent, "private"), "unlisted", b"x")
        targets = {bob: ["team/experiment", "experiment"], "wrong": ["private"]}
        scan = EP.scan_drive_breakdown(self.client, pool_root="labmon_pool", drive_targets=targets)
        row = scan["pool_summary"]["by_user"]["bob"]
        self.assertEqual(row["bytes"], 7)
        self.assertFalse(row.get("project_dirs"))
        self.assertNotIn("experiment", json.dumps(scan))
        expected = {root: {"users", "shared"}, shared: {"cache", "datasets", "weights", "envs"},
                    bob: {"projects", "incoming", "team", "experiment"}, team: {"experiment"}}
        got = {k: set() for k in expected}
        import re
        for _, url, _ in self.fake.requests:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
            for parent in expected:
                if f"'{parent}' in parents" in query:
                    self.assertIn("name =", query)
                    got[parent].update(re.findall(r"name = '([^']+)'", query))
        self.assertEqual(got, expected)

    def test_duplicate_user_directories_hide_projects(self):
        root = self.fake.add_folder("root", "labmon_pool")
        users = self.fake.add_folder(root, "users")
        for project in ("first", "second"):
            bob = self.fake.add_folder(users, "bob")
            projects = self.fake.add_folder(bob, "projects")
            self.fake.add_file(self.fake.add_folder(projects, project), "f", b"12")
        scan = EP.scan_drive_breakdown(self.client, pool_root="labmon_pool")
        row = scan["pool_summary"]["by_user"]["bob"]
        self.assertEqual(row["bytes"], 4)
        self.assertNotIn("folder_id", row)
        self.assertFalse(row.get("project_dirs"))
        self.assertFalse(row.get("projects"))

    def test_unsafe_components_are_counted_by_id(self):
        root = self.fake.add_folder("root", "labmon")
        folder = self.fake.add_folder(root, "cache")
        self.fake.add_file(folder, "direct/file", b"1234")
        for name in ("part/a", "..", r"part\b"):
            self.fake.add_file(self.fake.add_folder(folder, name), "a/b", b"12")
        self.fake.add_shortcut(folder, "skip", root)
        projects = self.fake.add_folder(root, "projects")
        self.fake.add_file(self.fake.add_folder(projects, "unsafe/project"), "a/b", b"x")
        scan = EP._norm_drive_scan(EP.scan_drive_breakdown(self.client))
        self.assertEqual(scan["project_dirs"], [dict(name="其他", bytes=1, files=1, subdirs=[])])
        row = scan["shared_dirs"][0]
        self.assertEqual((row["bytes"], row["files"]), (10, 4))
        self.assertEqual(row["subdirs"], [dict(name="其他", bytes=6, files=3)])

    def test_cache_separates_identity_and_resolved_pool(self):
        def quota():
            return EP.read_drive_quota(auth_provider=self.provider, opener=self.opener, pool_root="labmon_pool", quiet=True)

        def add_pool(name):
            root = self.fake.add_folder("root", "labmon_pool")
            shared = self.fake.add_folder(root, "shared")
            cache = self.fake.add_folder(shared, "cache")
            self.fake.add_file(self.fake.add_folder(cache, name), "f", b"12")
            return root

        root = add_pool("previous")
        self.assertIn("previous", json.dumps(quota()))
        self.fake.items[root]["name"] = "detached"
        root = add_pool("current")
        self.assertNotIn("previous", json.dumps(quota()))
        self.fake.permission_id = "next"
        with patch.object(EP, "scan_drive_breakdown", return_value=None):
            self.assertNotIn("current", json.dumps(quota()))
            self.fake.permission_id = ""
            self.assertNotIn("current", json.dumps(quota()))

    def test_account_rotation_while_scanning_disables_fallback(self):
        root = self.fake.add_folder("root", "labmon")
        cache = self.fake.add_folder(root, "cache")
        self.fake.add_file(self.fake.add_folder(cache, "old"), "f", b"x")
        self.assertIn("old", json.dumps(EP.read_drive_quota(auth_provider=self.provider, opener=self.opener)))

        def rotate(method, url, headers, body):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("q", [""])[0]
            if f"'{cache}' in parents" in query:
                self.fake.permission_id = "new"
                return 401, b"{}", {}

        self.fake.faults.append(rotate)
        sample = EP.read_drive_quota(auth_provider=self.provider, opener=self.opener, scan=True, quiet=True)
        self.assertIsNone(sample["scan"])

    def test_list_tree_keeps_member_owned_files_and_excludes_unrelated_shared(self) -> None:
        pool_root = self.fake.add_folder("root", "labmon_pool", owner="me")
        users_dir = self.fake.add_folder(pool_root, "users", owner="me")
        bob_dir = self.fake.add_folder(users_dir, "bob", owner="me")
        bob_proj = self.fake.add_folder(bob_dir, "projects", owner="bob")
        bob_demo = self.fake.add_folder(bob_proj, "demo", owner="bob")
        self.fake.add_file(bob_demo, "ckpt.pt", b"m" * 4096, owner="bob")
        # 外部与当前 My Drive 根目录无关的「与我共享」文件应被排除
        self.fake.add_file("", "unrelated_shared.bin", b"u" * 8192, owner="carol")

        self.assertEqual(self.client.list_tree_entries(), (None, "missing_root"))
        all_entries, err = self.client.list_tree_entries(["labmon_pool"])
        self.assertIsNone(err)
        paths = {e["Path"]: e["Size"] for e in (all_entries or [])}
        self.assertEqual(paths.get("users/bob/projects/demo/ckpt.pt"), 4096)
        self.assertNotIn("unrelated_shared.bin", paths)

        # 池主按人汇总准确统计成员上传的 bob 文件，不因 owner != me 漏计为 0
        bd = EP.scan_drive_breakdown(self.client, pool_root="labmon_pool", pool_members=["alice", "bob"])
        self.assertIsNotNone(bd)
        by_user = (bd["pool_summary"].get("by_user") or {})
        self.assertEqual(by_user.get("bob", {}).get("bytes"), 4096)

        # 成员视角（root_folder_id=bob_dir，祖先目录归池主）同样完整列举
        member_client = CDS.DriveV3Client(
            token_provider=self.provider.make_token_provider(),
            root_folder_id=bob_dir,
            opener=self.opener,
            sleep=lambda _: None,
        )
        m_entries, m_err = member_client.list_tree_entries()
        self.assertIsNone(m_err)
        self.assertTrue(any(e["Path"] == "projects/demo/ckpt.pt" and e["Size"] == 4096 for e in (m_entries or [])))

    def _clock_opener(self, inner, steps: list[float], now: list[float], timeouts: list[float]):
        seq = list(steps)

        class _ClockOpener:
            def open(self, req: urllib.request.Request, timeout: float = 0):
                timeouts.append(float(timeout))
                resp = inner.open(req, timeout=timeout)
                now[0] += seq.pop(0) if seq else 0.0
                return resp

        return _ClockOpener()

    def test_list_tree_deadline_bounds_request_timeout_retries_and_last_page(self) -> None:
        pool_root = self.fake.add_folder("root", "labmon_pool")
        self.fake.add_file(pool_root, "a.bin", b"a" * 10)
        self.fake.add_file(pool_root, "b.bin", b"b" * 10)
        self.fake.page_limit = 1
        now, timeouts = [100.0], []
        mk = lambda op, steps, slp=lambda _: None: CDS.DriveV3Client(
            token_provider=self.provider.make_token_provider(),
            opener=self._clock_opener(op, steps, now, timeouts),
            timeout=30, sleep=slp, monotonic=lambda: now[0],
        )
        # 1. 多页扫描单次请求 timeout 被剩余时间截断且超时返回 timeout
        self.assertEqual(mk(self.opener, [0.5, 3.5, 2.0, 2.0]).list_tree_entries(["labmon_pool"], timeout_s=5.0), (None, "timeout"))
        self.assertTrue(any(t <= 1.05 for t in timeouts), f"单次请求 timeout 应受剩余截止时间约束：{timeouts}")

        # 2. HTTP 503 重试延迟超过剩余截止时间时立即中止、零 sleep、返回 timeout
        now[0], sleeps = 200.0, []
        self.fake.faults.append(lambda m, u, h, b: (503, b'{"error":"busy"}', {}) if "/files?" in u else None)
        self.assertEqual(mk(self.opener, [0.2, 0.2], sleeps.append).list_tree_entries(["labmon_pool"], timeout_s=0.5), (None, "timeout"))
        self.assertEqual(sleeps, [])

        # 3. 空盘最后一页返回 {"files": []} 但请求期间单调时钟推进 100s，timeout_s=1 必须返回 (None, "timeout") 而非 ([], None)
        self.fake.faults.clear()
        now[0] = 300.0
        empty_op = _make_drive_opener(FakeDriveState(valid_tokens={"ya29.member-1"}))
        self.assertEqual(mk(empty_op, [100.0]).list_tree_entries(["labmon_pool"], timeout_s=1.0), (None, "timeout"))

    def test_scan_401_refresh_auth_error_discards_unbound_cache_and_keeps_cu_sync(self) -> None:
        from labmon import state as ST
        # 1. 预置一条历史 Drive 占用扫描缓存
        cache_p = EP._drive_cache_file()
        cache_p.parent.mkdir(parents=True, exist_ok=True)
        ST.save_json(cache_p, {
            "drive": {
                "live_bytes": 100,
                "scanned_at": 1_899_000_000.0,
                "pool_root": "",
                "scan": {"at": 1_899_000_000.0, "scope": "full", "projects": {"demo": 1.25}, "shared": {}, "other_drive_gb": 0.5, "trashed_gb": 0.1},
            }
        })
        # 2. /about 200 成功，随后 /files 401 且强制刷新抛 DriveAuthError(token_expired)
        calls = [0]

        def _cred_src():
            calls[0] += 1
            if calls[0] == 1:
                return {"access_token": "ya29.member-1", "expires_at": 1_900_000_000.0, "scope": DO.DRIVE_SCOPE}
            raise colab_drive.DriveAuthError(DO.INVALID_GRANT_GUIDE, code="token_expired")

        prov = colab_drive.DriveAuthProvider(credential_source=_cred_src, opener=self.opener, clock=lambda: 1_899_990_000.0)
        self.fake.faults.append(lambda m, u, h, b: (401, b'{"error":"revoked"}', {}) if "/files" in u else None)
        self.fake.add_file("root", "live.bin", b"x" * 1024)
        q = EP.read_drive_quota(auth_provider=prov, opener=self.opener, scan=True, quiet=True)
        self.assertIsNotNone(q)
        self.assertEqual(q["total_gb"], 15.0)
        self.assertIsNone(q["scan"])

        # 3. 串联 sync_colab_usage：扫描期 401 刷新失败绝不阻断 CU 摘要上传
        calls[0] = 0
        prov2 = colab_drive.DriveAuthProvider(credential_source=_cred_src, opener=self.opener, clock=lambda: 1_899_990_000.0)
        posted: list[dict] = []
        fake_proc = types.SimpleNamespace(returncode=0, stdout="Current balance: 88.5 CU\nUsage rate: 2.0 CU/hr\nActive assignments: 1\n", stderr="")
        with patch.object(EP, "find_colab_bin", return_value="/fake/colab"), \
             patch.object(EP.CC, "run", return_value=fake_proc), \
             patch.object(colab_drive, "has_local_drive_auth", return_value=True), \
             patch.object(colab_drive, "DriveAuthProvider", return_value=prov2), \
             patch("labmon.client.call", side_effect=lambda m, p, body=None, **kw: posted.append(body) or {"ok": True, "online_count": 1}):
            rc = EP.sync_colab_usage(quiet_drive=True, scan_drive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["balance"], 88.5)
        self.assertIsNone(posted[0]["drive"]["scan"])

    def test_repo_colab_drive_cli_examples_parse_against_real_argparse(self) -> None:
        # 1. 验证 drive pull 拒绝 --project、接受 --src；drive fetch 接受 --project
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                colab_drive.drive_cli(["pull", "--local", "--pool", "colab:boss", "--project", "demo", "--dst", "./out"])
        # 2. 直接从真实 argparse 解析器提取各子命令合法选项，校验前端/文档/README/skill 示例零漂移
        drive_subparsers = next(
            act.choices for act in colab_drive.build_drive_parser()._actions if getattr(act, "choices", None)
        )
        known_flags = {
            "drive-login": {"--client-file", "--no-browser", "--logout", "--status", "--timeout", "--json"},
            "drive-status": {"--client-file", "--no-browser", "--logout", "--status", "--timeout", "--json"},
            "drive-setup": {"--pool", "--pool-root", "--json"},
            "drive-cleanup": {"--colab-bin"},
            **{
                name: {opt for act in sp._actions for opt in act.option_strings if opt.startswith("--")}
                for name, sp in drive_subparsers.items()
            },
        }
        self.assertIn("--ckpt-remote", known_flags["push-ckpt"])
        self.assertNotIn("--dst-remote", known_flags["push-ckpt"])
        pat = re.compile(r"labmon colab (?:(drive-login|drive-status|drive-setup|drive-cleanup)|drive (push-ckpt|push-out|ls|push|fetch|pull))\b([^\n`\"']*)")
        for rel in ("labmon/overview_js/account.js", "labmon/overview_js/colab.js", "README.md", "README.en.md",
                    "docs/onboarding.md", "docs/onboarding.en.md", "docs/api.md", "docs/workbench.md",
                    "skills/lab-experiments/SKILL.md", "skills/lab-experiments/colab.md"):
            text = (fixtures.ROOT / rel).read_text(encoding="utf-8")
            for m in pat.finditer(text):
                sub = m.group(1) or m.group(2)
                tail = re.split(r"[；;|）)），,]", m.group(3))[0]
                for flag in re.findall(r"--[a-z][a-z0-9-]*", tail):
                    self.assertIn(flag, known_flags[sub], f"{rel} 中的 `labmon colab {sub}` 使用了不支持的参数 {flag}")

    def test_oauth_opener_for_env_uses_win32_registry_and_isolates_host_env(self) -> None:
        from labmon import colab_cli as CC

        def _proxies(opener: urllib.request.OpenerDirector) -> dict[str, str]:
            found = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
            return dict(found[0].proxies) if found else {}

        dirty = {"HTTP_PROXY": "http://host.example:9999", "HTTPS_PROXY": "http://host.example:9999"}
        with patch.dict(os.environ, dirty, clear=False), \
             patch.object(urllib.request, "getproxies", side_effect=AssertionError("不应穿透宿主机 getproxies")), \
             patch.object(CC, "_platform", return_value="win32"), \
             patch.object(CC, "_proxy_cache", (0, {})), \
             patch.object(CC, "_proxy_known", False):
            with patch.object(urllib.request, "getproxies_registry", return_value={}, create=True):
                self.assertEqual(_proxies(DO._default_opener(env={})), {})
            CC._proxy_cache = (0, {})
            socks_only = {"http": "socks4://tunnel.example:1080", "https": "socks4://tunnel.example:1080"}
            with patch.object(urllib.request, "getproxies_registry", return_value=socks_only, create=True):
                self.assertEqual(_proxies(DO._default_opener(env={})), {})
            CC._proxy_cache = (0, {})
            reg = {"http": "http://reg.example:7890", "https": "http://reg.example:7890"}
            with patch.object(urllib.request, "getproxies_registry", return_value=reg, create=True):
                self.assertEqual(_proxies(DO._default_opener(env={})), reg)
        self.assertEqual(_proxies(DO.oauth_opener_for_env({})), {})
