"""人工介入待办、推送和接口的隔离验证。"""
import io
import json
import os
from contextlib import redirect_stdout
from threading import Event
from types import SimpleNamespace
from unittest import mock

from tests import fixtures
from tests.sizes import MediumTest
from labmon import __main__ as cli, escalate as E, projects, push, serve, service, state, users, util

PATH = "/api/projects/demo/escalations"
BODY = dict(key="eval:scope", reason="decision_gate", holding="blocked", summary=" 评估范围 ", ask="确认\n范围")


class EscalateTest(MediumTest):
    def setUp(self):
        tmp = fixtures.isolated(self, lan="on")
        os.environ["LABMON_NOTIFY_DIR"] = str(tmp)
        self.token = fixtures.make_token("u1", "user", ("read", "project"))
        projects.put_config("demo", 'id = "demo"\n', owner="u1")
        self.proj = serve.Project("demo")
        self.out = self.proj.out
        self.clock = self.enterContext(util.freeze_clock(86400 * 20000 + 16 * 3600))  # 东八区零点
        self.sent = self.enterContext(mock.patch.object(push, "one"))
        os.environ.pop("LABMON_NO_NOTIFY")

    def enable(self, **kw):
        service.set_user_push("u1", dict(push="ntfy", ntfy=dict(topic="demo"), escalate_push=True, **kw))

    def request(self, path=PATH, body=None, status=200, token=None):
        code, _, raw = fixtures.memory_request(path, token or self.token, body=body)
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def submit(self, **kw):
        return self.request(body=dict(BODY, **kw))["escalation"]

    def test_validate_and_idle(self):
        for bad in (dict(reason=[]), dict(reason="other"), dict(holding="urgent"), dict(severity="warn"),
                    dict(key="x/"), dict(key=""), dict(key="x"*65), dict(summary=" "), dict(summary="天"*81),
                    dict(ask="\0"), dict(ask="天"*121)):
            self.request(body=dict(BODY, **bad), status=400)
        self.assertEqual(self.request()["open_count"], 0)
        self.assertEqual(E.rows(self.out, retry=True), [])
        self.assertFalse((self.out / ".labmon").exists())

    def test_default_and_reopen(self):
        service.set_user_push("u1", dict(push="ntfy", ntfy=dict(topic="demo"), dnd_enabled=True))
        item = self.submit()
        self.assertEqual((item["summary"], item["ask"]), ("评估范围", "确认 范围"))
        self.assertEqual((item["delivery_result"], item["suppressed_reason"], item["pending_push"]),
                         ("suppressed", "escalate_disabled", False))
        self.assertEqual(self.request(PATH + "?open=1")["escalations"], [item])
        self.assertEqual(self.submit()["suppressed_reason"], "escalate_disabled")
        for already in (False, True):
            result = self.request(PATH + "/resolve", dict(key=item["key"]))
            self.assertEqual(result["already_resolved"], already)
            self.assertEqual(result["escalation"]["resolved_by"], "u1")
        self.request(PATH + "/resolve", dict(key="missing"), 404)
        self.assertNotEqual(self.submit()["id"], item["id"])
        self.sent.assert_not_called()

    def test_upgrade_and_limit(self):
        self.enable()
        item = self.submit(holding="partial")
        self.assertEqual((item["severity"], item["suppressed_reason"]), ("info", "info_muted"))
        self.assertEqual(self.submit(holding="partial")["delivery_result"], "deduped")
        warn = self.submit(reason="safety_stop")
        self.assertEqual((warn["id"], warn["severity"], warn["delivery_result"]), (item["id"], "warn", "sent"))
        self.assertEqual(self.submit(summary="更新")["suppressed_reason"], "already_open")
        service.set_user_push("u1", dict(include_info=True))
        self.assertEqual(self.submit(key="b", holding="partial")["delivery_result"], "sent")
        self.assertEqual(self.submit(key="c")["suppressed_reason"], "rate_limited")
        self.assertEqual(self.sent.call_count, 2)
        self.clock.advance(3600)
        self.assertEqual(self.submit(key="d")["delivery_result"], "sent")

    def test_dnd_tick_resolve_and_expire(self):
        self.enable(dnd_enabled=True)
        for key in ("a", "b", "c"):
            self.assertTrue(self.submit(key=key)["pending_push"])
        self.assertTrue(self.submit(key="b", summary="更新")["pending_push"])
        self.request(PATH + "/resolve", dict(key="a"))
        self.clock.advance(8 * 3600)
        with mock.patch.object(serve.C, "collect", return_value={"alerts": []}):
            for _ in range(2):
                self.assertIsNone(self.proj.once())
        self.assertEqual(self.sent.call_count, 2)
        self.assertFalse(any(i["pending_push"] for i in E.rows(self.out)))
        self.clock.advance(16 * 3600)
        old = self.submit(key="d")
        self.clock.advance(E.TTL)
        self.assertEqual(E.rows(self.out, only_open=True, retry=True), [])
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(self.request()["escalations"][-1]["status"], "expired")
        self.assertNotEqual(self.submit(key="d")["id"], old["id"])

    def test_idle_dnd_retry(self):
        self.enable(dnd_enabled=True)
        self.clock.advance(8 * 3600 - 60)
        self.assertTrue(self.submit()["pending_push"])
        self.assertIsNone(self.proj.once())
        self.sent.assert_not_called()
        self.clock.advance(60)
        with mock.patch.object(serve.C, "build", wraps=serve.C.build) as build:
            self.assertIsNone(self.proj.once())
            build.assert_not_called()
        self.sent.assert_called_once()
        item = self.request()["escalations"][0]
        self.assertEqual((item["delivery_result"], item["pending_push"]), ("sent", False))

    def test_cancel_pending_and_failure(self):
        self.enable(dnd_enabled=True)
        self.assertTrue(self.submit()["pending_push"])
        service.set_user_push("u1", dict(escalate_push=False))
        item = E.rows(self.out, retry=True)[0]
        self.assertEqual((item["pending_push"], item["suppressed_reason"]), (False, "escalate_disabled"))
        self.enable(dnd_enabled=False)
        self.sent.side_effect = OSError("合成失败")
        self.assertEqual(self.submit(key="b")["delivery_result"], "failed")
        self.sent.side_effect = None
        self.assertEqual(self.submit(key="c")["delivery_result"], "sent")
        self.assertEqual(self.submit(key="d")["delivery_result"], "sent")

    def test_muted_and_admin(self):
        self.enable(mute=["project_alert"])
        admin = fixtures.make_token()
        self.request(body=BODY, token=admin, status=403)
        result = self.request(body=BODY)
        self.request(PATH + "/resolve", dict(key=BODY["key"]), 403, admin)
        self.assertEqual(result["suppressed_reason"], "muted")
        self.assertFalse(result["escalation"]["pending_push"])
        self.sent.assert_not_called()
        old = service.push_version(["u1"])
        service.set_user_push("u1", dict(escalate_push=False))
        self.assertNotEqual(old, service.push_version(["u1"]))

    def test_snapshot_and_access(self):
        other = fixtures.make_token("u2", "user", ("read", "project"))
        for path, body in ((PATH, None), (PATH, BODY), (PATH + "/resolve", dict(key=BODY["key"]))):
            self.request(path, body, 403, other)
        with mock.patch.object(E.lease, "primary", return_value=False):
            self.request(body=BODY, status=409)
        state.save_json(self.out / "snapshot.json", dict(id="demo", generated=util.now(), jobs=[], lanes=[], groups=[]))
        board = SimpleNamespace(shutdown_ev=Event(), projects={"demo": self.proj}, min_client_commit=None, secure=False)
        def snap():
            code, _, raw = fixtures.memory_request("/p/demo/snapshot.json?lite=1", self.token, board=board)
            self.assertEqual(code, 200, raw)
            return json.loads(raw)
        self.enable(dnd_enabled=True)
        before = snap()
        item = self.submit()
        self.assertEqual(snap()["escalations"], [item])
        self.assertNotEqual(snap()["content_rev"], before["content_rev"])
        self.clock.advance(8 * 3600)
        E.rows(self.out, retry=True)
        self.assertEqual(snap()["escalations"][0]["delivery_result"], "sent")
        self.clock.advance(E.TTL)
        self.assertEqual(snap()["escalations"], [])

    def test_cli(self):
        def call(method, path, body):
            self.assertEqual(method, "GET" if body is None else "POST")
            with redirect_stdout(io.StringIO()):
                return self.request(path, body)
        self.enterContext(mock.patch.object(cli.client, "call", call))
        def run(action, *args):
            with redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(cli.main(["escalate", action, "--project", "demo", *args]), 0)
            return json.loads(buf.getvalue())
        self.assertEqual(run("open", *(x for k, v in BODY.items() for x in ("--" + k, v)))["status"], "open")
        self.assertEqual(run("list", "--open")["open_count"], 1)
        self.assertEqual(run("resolve", "--key", BODY["key"])["status"], "resolved")
        self.assertEqual(run("list", "--open")["escalations"], [])

    def test_prefs(self):
        code = users.reset("u1", "测试")
        cookie, _ = users.setup("u1", code, "demo-pass-123", "lan")
        self.token = fixtures.make_token("u1", "user", ("read", "project"))
        def prefs(body=None):
            status, _, raw = fixtures.memory_request("/api/notify/prefs", None, body=body, headers={"Cookie": f"{users.COOKIE}={cookie}"})
            self.assertEqual(status, 200, raw)
            return json.loads(raw)
        self.assertFalse(prefs()["escalate_push"])
        self.assertTrue(prefs(dict(escalate_push=True))["escalate_push"])
        self.assertTrue(prefs(dict(include_info=True))["escalate_push"])
        self.assertEqual(self.submit()["suppressed_reason"], push.NO_PUSH_CODE)
        service.set_user_push("u1", dict(push="ntfy", ntfy=dict(topic="demo")))
        self.assertTrue(prefs()["escalate_push"])
