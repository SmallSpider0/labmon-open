"""Issue #1196：管理员定向提醒实验会话（POST /api/admin/tell 与 CLI labmon tell）单测。"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import sys
import threading
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "off")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from labmon import __main__ as CLI  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as W  # noqa: E402
from tests import fixtures as FX  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402


def _post_json(port: int, path: str, payload: dict, *, tok: str | None = None,
               cookie: str | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = {"Content-Type": "application/json"}
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    if cookie:
        hdrs["Cookie"] = f"{U.COOKIE}={cookie}"
    try:
        conn.request("POST", path, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
    finally:
        conn.close()


class _FakeProjectCollector:
    """模拟 Board.projects[pid] 采集器，仅验证 wake.set() 被触发。"""

    def __init__(self) -> None:
        self.wake = threading.Event()


class AdminTellHttpTest(MediumTest):
    """POST /api/admin/tell 权限、校验、唤醒、审计与 wait/check 闭环测试。"""

    def setUp(self) -> None:
        self.root = FX.isolated(self, primary=True)
        self.srv = FX.board(self, scopes=("admin",), name="boss", role="admin")
        self.port = self.srv.server_address[1]
        self.adm_tok = FX.make_token("boss", "admin", ("admin",))
        self.adm_ro = FX.make_token("boss", "admin", ("read",))
        self.user_tok = FX.make_token("alice", "user", ("project",))
        code = FX.add_account("boss2", "admin")
        self.adm_cookie, _ = U.setup("boss2", code, "boss-pass-1234", "lan", "test")
        PJ.put_config("p-demo", 'id = "p-demo"\ntitle = "Demo"\n', {}, owner="alice")
        self.proj_col = _FakeProjectCollector()
        self.srv.board.projects["p-demo"] = self.proj_col

    def test_admin_token_and_session_send_wake_audit_and_wait_check(self) -> None:
        """管理员令牌与浏览器会话均发送成功，写入 records.told()、唤醒采集与 wait、记录审计。"""
        self.srv.board.overview.wake.clear()
        self.proj_col.wake.clear()
        st, body = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "  请切换至备机  "}, tok=self.adm_tok)
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project"], "p-demo")
        self.assertIn("管理员（boss）", body["msg"])
        self.assertIn("请切换至备机", body["msg"])
        self.assertTrue(self.proj_col.wake.is_set())
        self.assertTrue(self.srv.board.overview.wake.is_set())

        # records.told() 包含该条提醒，且写进全局快照 wake 后，wait_check 与 check_told 均可收到
        told_rows = RC.told()
        self.assertEqual(len(told_rows), 1)
        self.assertTrue(told_rows[0]["key"].startswith("page:admin:p-demo:"))
        self.assertEqual(told_rows[0]["projects"], ["p-demo"])
        self.assertEqual(told_rows[0]["msg"], body["msg"])

        ov_path = self.root / "overview.json"
        ST.save_json(ov_path, {"generated": 1760000000, "wake": told_rows})
        cfg = PJ.load_cfg("p-demo")
        sf = self.root / "wait_state.json"
        got_check = W.check_told(cfg, sf, overview=ov_path, remember=True)
        self.assertEqual(got_check, [body["msg"]])
        self.assertEqual(W.check_told(cfg, sf, overview=ov_path, remember=True), [])

        # 管理员浏览器会话也可用，且新会话消息能触发 wait_check 唤醒
        st2, body2 = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "二轮提醒"}, cookie=self.adm_cookie)
        self.assertEqual(st2, 200)
        ST.save_json(ov_path, {"generated": 1760000001, "wake": RC.told()})
        wakes = W._wakes("p-demo", None, overview=ov_path)
        self.assertIn(body2["msg"], wakes.values())

        # 审计事件落盘（新在前，分别由 boss 与 boss2 发出）
        audits = [e for e in RC.records(view="ops") if e.get("kind") == "admin_tell"]
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0]["project"], "p-demo")
        self.assertEqual({e["by"] for e in audits}, {"boss", "boss2"})

    def test_auth_and_standby_rejected(self) -> None:
        """非管理员、只读管理员令牌返回 403，匿名返回 401，备节点返回 409 standby。"""
        st_anon, _ = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "hi"})
        self.assertEqual(st_anon, 401)
        st_user, _ = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "hi"}, tok=self.user_tok)
        self.assertEqual(st_user, 403)
        st_ro, _ = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "hi"}, tok=self.adm_ro)
        self.assertEqual(st_ro, 403)
        with mock.patch.object(LS, "primary", return_value=False):
            st_sb, body_sb = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "hi"}, tok=self.adm_tok)
            self.assertEqual(st_sb, 409)
            self.assertTrue(body_sb.get("standby"))

    def test_validation_404_and_400(self) -> None:
        """不存在/已归档项目 404，空消息/超长/含 NUL/非法 project 400。"""
        st_nf, _ = _post_json(self.port, "/api/admin/tell", {"project": "no-such", "msg": "hi"}, tok=self.adm_tok)
        self.assertEqual(st_nf, 404)
        for bad in (
            {"project": "", "msg": "hi"},
            {"project": "p-demo", "msg": ""},
            {"project": "p-demo", "msg": "   \n\t  "},
            {"project": "p-demo", "msg": "a" * 1001},
            {"project": "p-demo", "msg": "bad\x00msg"},
            {"project": "p-demo", "msg": 123},
        ):
            st, _ = _post_json(self.port, "/api/admin/tell", bad, tok=self.adm_tok)
            self.assertEqual(st, 400, bad)
        # 恰好 1000 字符应放行
        st_ok, _ = _post_json(self.port, "/api/admin/tell", {"project": "p-demo", "msg": "x" * 1000}, tok=self.adm_tok)
        self.assertEqual(st_ok, 200)


class AdminTellCliTest(SmallTest):
    """CLI `labmon tell <project> <msg...>` 参数解析、admin 令牌调用与回执输出测试。"""

    def test_cli_tell_multiword_and_quoted(self) -> None:
        """多词自动拼接与引号消息均走 admin=True 调 POST /api/admin/tell 并打印中文回执。"""
        calls: list[tuple] = []

        def fake_call(method, path, body=None, **kw):
            calls.append((method, path, body, kw))
            return {"ok": True, "project": body["project"], "msg": f"管理员（boss） 12-16 14:10：{body['msg']}"}

        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", side_effect=fake_call), contextlib.redirect_stdout(buf):
            rc1 = CLI.main(["tell", "p-demo", "请先停掉", "多余实验"])
            rc2 = CLI.main(["tell", "p-demo", "引号里的完整消息"])
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][:3], ("POST", "/api/admin/tell", {"project": "p-demo", "msg": "请先停掉 多余实验"}))
        self.assertTrue(calls[0][3].get("admin"))
        self.assertEqual(calls[1][2]["msg"], "引号里的完整消息")
        out = buf.getvalue()
        self.assertIn("已向项目 p-demo 发送提醒", out)
        self.assertIn("请先停掉 多余实验", out)
        self.assertIn("引号里的完整消息", out)

    def test_cli_tell_local_validation(self) -> None:
        """纯空白或超长消息本地拦截并返回退出码 3。"""
        err = io.StringIO()
        with mock.patch.object(CLI, "_call") as m_call, contextlib.redirect_stderr(err):
            rc_blank = CLI.main(["tell", "p-demo", "   "])
            rc_long = CLI.main(["tell", "p-demo", "a" * 1001])
        self.assertEqual((rc_blank, rc_long), (3, 3))
        m_call.assert_not_called()
        self.assertIn("1 到 1000 字", err.getvalue())


if __name__ == "__main__":
    import unittest
    unittest.main()
