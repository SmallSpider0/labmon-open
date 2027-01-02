"""按请求隔离消息，验证受管创建、复用、退役和清理失败。"""
import json
import math
import time
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from labmon import colab_cli as CC, colab_kernel as K, colab_kernel_ledger as L, colab_kernel_runtime as R
from labmon import colab_auto_sync, colab_relay as relay, util
from tests.sizes import SmallTest
from tests.test_colab_kernel_ledger import isolate


def response(code, kid="owned"):
    return Obj(status_code=code, json=lambda: dict(id=kid, message="内核不存在"))


class RuntimeTest(SmallTest):
    def setUp(self):
        self.key = isolate(self)
        self.clock = self.enterContext(util.freeze_clock(1000))
        info = Obj(url="https://proxy.invalid", token="fixture-secret")
        self.rt = R.Runtime(Obj(endpoint="fixture-a", runtime_proxy_info=info), time.monotonic() + 60)
        self.events = []
        self.replies = {"POST": response(201), "GET": response(200), "DELETE": response(204)}
        self.rt._fetch = self.fetch
        self.rt.connect = Mock()
        self.rt.execute = Mock(return_value="完成")

    def fetch(self, method, kid="", **kwargs):
        self.events.append((method, kwargs.get("resource", kid)))
        reply = self.replies[method]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def execute(self, reuse=True):
        return K.execute_managed(self.rt, "合成源码", 5, reuse=reuse)

    def record(self):
        with L.locked(self.key) as book:
            return book.record

    def tearDown(self):
        self.assertTrue(all(kid == "owned" for method, kid in self.events if method == "DELETE"))
        for path in L.directory().glob("*"):
            for value in ("fixture-secret", "proxy.invalid", "Authorization", "合成源码", "完成"):
                self.assertNotIn(value, path.read_text())

    def test_reuse_missing_and_explicit_replacement(self):
        for _ in range(22):
            self.assertEqual(self.execute(), "完成")
        self.assertEqual(self.events, [("POST", "")] + [("GET", "owned")] * 21)
        self.replies["GET"] = response(404)
        self.assertEqual(self.rt.attach_only("owned"), "missing")
        self.assertEqual(self.events[-1], ("GET", "owned"))
        self.execute()
        self.assertEqual(self.events[-2:], [("GET", "owned"), ("POST", "")])
        self.assertEqual(self.record().generation, 2)
        with self.assertRaisesRegex(L.Blocked, "cooldown"):
            self.execute(False)
        self.assertEqual(self.record().state, "ready")

    def test_transient_attach_never_creates(self):
        for answer in (response(500), TimeoutError(), response(200, "notebook")):
            self.replies["GET"] = answer
            self.assertEqual(self.rt.attach_only("owned"), "transient")
        self.assertEqual(self.events, [("GET", "owned")] * 3)
        self.rt.connect.assert_not_called()

    def test_isolation_and_id_before_handshake(self):
        def handshake(kid):
            data = json.loads(next(L.directory().glob("*.json")).read_text())
            self.assertEqual((data["state"], data["kernel_id"]), ("starting", "owned"))

        self.rt.connect.side_effect = handshake
        self.execute()
        self.execute(False)
        self.assertEqual(self.events, [("POST", ""), ("DELETE", "owned")] * 2)
        self.assertEqual(self.record().state, "empty")

    def unknown(self):
        with self.assertRaisesRegex(L.Blocked, "create_unknown") as caught:
            self.execute()
        self.assertNotIn("fixture-secret", str(caught.exception))
        r = self.record()
        self.assertEqual((r.state, r.kernel_id), ("create_unknown", ""))
        self.assertEqual(caught.exception.next_retry_at, math.ceil(r.create_after))
        self.assertEqual(CC.kernel_retry(str(caught.exception)), math.ceil(r.create_after))
        return r

    def test_unknown_response_blocks_until_cooldown(self):
        for reply in (TimeoutError("fixture-secret"), response(201, "../notebook"), response(500),
                      Obj(status_code=201, json=Mock(side_effect=ValueError("fixture-secret")))):
            self.key = isolate(self)
            self.events.clear()
            self.replies["POST"] = reply
            r = self.unknown()
            self.assertEqual(r.create_after, self.clock.time() + 60)
            self.clock.set(r.create_after - 0.01)
            self.assertEqual(self.unknown(), r)
            self.assertEqual(self.events, [("POST", "")])

    def test_unknown_failed_health_probe_backs_off_without_post(self):
        self.replies["POST"] = response(500)
        first = r = self.unknown()
        for reply, delay in [(response(500), 120), (TimeoutError(), 240), (response(302), 300), (OSError(), 300)]:
            self.clock.set(r.create_after)
            self.replies["GET"] = reply
            r = self.unknown()
            self.assertEqual(r.create_after, self.clock.time() + delay)
            self.assertEqual(r.attempts, first.attempts)
            self.assertEqual(self.unknown(), r)
        self.assertEqual(self.events, [("POST", "")] + [("GET", "status")] * 4)

    def test_unknown_healthy_recovery_keeps_quota_until_execution(self):
        self.replies["POST"] = TimeoutError()
        r = self.unknown()
        self.clock.set(r.create_after)
        with L.locked(self.key) as book:
            K.reconcile_endpoint(book, self.rt)
            self.assertEqual((book.record.state, book.record.attempts, book.record.create_failures),
                             ("empty", r.attempts, 1))
        self.replies["POST"] = response(201)
        self.rt.execute.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.execute()
        r = self.record()
        self.assertEqual((len(r.attempts), r.create_failures), (2, 2))
        self.clock.set(r.create_after)
        self.rt.execute.side_effect = None
        self.assertEqual(self.execute(), "完成")
        r = self.record()
        self.assertEqual((len(r.attempts), r.create_failures, r.create_after), (3, 0, 0))
        self.assertEqual(self.events, [("POST", ""), ("GET", "status"), ("POST", ""), ("DELETE", "owned"), ("POST", "")])

    def test_budget_blocks_before_execute_and_reaches_relay(self):
        def blocked(cause, short, long, retry_at):
            self.rt.execute.reset_mock()
            with self.assertRaises(L.Blocked) as caught:
                self.execute(False)
            self.rt.execute.assert_not_called()
            data = json.dumps([K._error(caught.exception), self.rt.probe])
            with self.assertRaises(relay.ProbeError) as failure:
                relay._exec_result(*CC._reply(data, "exec"), {})
            exc = failure.exception
            self.assertTrue(exc.before_exec)
            self.assertEqual((exc.kind, exc.next_retry_at), ("kernel_blocked", retry_at))
            self.assertEqual(exc.diagnostics("execute"), dict(probe_stage="kernel_budget", probe_cause=cause,
                             exec_state="not_sent", create_count_60s=short, create_count_600s=long))
            summary = CC.failure_summary(str(exc), "probe_error")
            self.assertEqual(CC.failure_summary(summary, "probe_error"), "控制内核阻断")

        for _ in range(2):
            self.execute(False)
        blocked("create_limit_60s", 2, 2, 1060)
        self.clock.advance(60)
        for _ in range(2):
            self.execute(False)
        blocked("create_limit_600s", 2, 4, 1600)
        self.clock.advance(600)
        self.replies["POST"] = response(429)
        with self.assertRaises(L.Blocked):
            self.execute(False)
        blocked("cooldown", 1, 1, math.ceil(self.record().create_after))

    def test_probe_fields_closed_and_legacy(self):
        secret = "stderr SECRET https://endpoint.invalid/token"
        bad = dict(probe_stage=[secret], probe_cause=secret, exec_state=123, create_count_60s=True,
                   create_count_600s=5, stderr=secret)
        self.assertEqual(CC.probe_fields(bad), dict.fromkeys(set(bad) - {"stderr"}))
        for value in (-1, 5, "1", 1.0, {}, None):
            self.assertIsNone(CC.probe_fields(dict(create_count_60s=value))["create_count_60s"])
        self.assertEqual(CC.probe_fields({}), CC.probe_fields(bad))
        with self.assertRaises(relay.ProbeError) as caught:
            relay._exec_result(*CC._reply(json.dumps([secret, bad]), "exec"), {})
        self.assertNotIn("SECRET", str(caught.exception) + str(caught.exception.diagnostics("execute")))

    def test_unknown_quota_blocks_even_health_probe_until_window_opens(self):
        for _ in range(3):
            self.execute(False)
            self.clock.advance(60)
        self.replies["POST"] = response(500)
        r = self.unknown()
        self.clock.set(r.create_after)
        self.events.clear()
        with self.assertRaisesRegex(L.Blocked, "cooldown") as caught:
            self.execute()
        self.assertEqual(caught.exception.next_retry_at, 1600)
        self.assertEqual(self.record(), r)
        self.assertEqual(self.events, [])
        self.replies["POST"] = response(201)
        self.clock.set(1600)
        self.assertEqual(self.execute(), "完成")
        self.assertEqual(self.events, [("GET", "status"), ("POST", "")])
        self.assertEqual(self.record().attempts, [1060, 1120, 1180, 1600])

    def test_native_id_is_never_adopted_even_from_bad_post(self):
        self.rt.native = {"notebook"}
        self.replies["POST"] = response(201, "notebook")
        with self.assertRaisesRegex(L.Blocked, "create_unknown"):
            self.execute()
        self.rt.connect.assert_not_called()
        self.assertEqual(self.record().state, "create_unknown")
        self.assertEqual(self.events, [("POST", "")])

    def test_untrusted_proxy_absence_and_late_generation(self):
        for message in ("Not found", "missing proxy"):
            self.replies["GET"] = Obj(status_code=404, json=lambda: dict(message=message))
            self.assertEqual(self.rt.attach_only("owned"), "transient")
        self.execute()
        self.clock.advance(601)
        self.execute()
        with L.locked(self.key) as book:
            with self.assertRaisesRegex(L.Blocked, "stale"):
                self.rt.delete_owned(book, 1)
            self.assertEqual((book.record.generation, book.record.state), (2, "ready"))
        self.assertEqual(self.events.count(("DELETE", "owned")), 1)

    def test_pending_keeps_success_and_retries_only_delete(self):
        self.replies["DELETE"] = response(500)
        self.assertEqual(self.execute(False), "完成")
        for answer in (503, 502, 504, 429, 401, 403, 200, TimeoutError(), 410):
            r = self.record()
            self.assertEqual(r.state, "delete_pending")
            self.assertGreater(r.delete_after, self.clock.time())
            before = list(self.events)
            with self.assertRaisesRegex(L.Blocked, "delete_pending"):
                self.execute()
            self.assertEqual(before, self.events)
            self.clock.set(r.delete_after)
            self.replies["DELETE"] = response(answer) if type(answer) is int else answer
            with L.locked(self.key) as book:
                self.assertEqual(K.retire_kernel(book, self.rt, r.generation), answer == 410)
        self.assertEqual(self.record().state, "empty")
        self.assertEqual(self.events.count(("POST", "")), 1)

    def test_wrong_endpoint_and_untrusted_absence(self):
        self.execute()
        with L.locked(self.key) as book:
            book.change(1, "delete_pending")
            with patch.object(self.rt, "key", L.digest("other")), self.assertRaises(L.Blocked):
                self.rt.delete_owned(book, 1)
            self.assertEqual(self.events, [("POST", "")])
            self.replies["DELETE"] = Obj(status_code=404, json=Mock(side_effect=ValueError()))
            self.assertFalse(self.rt.delete_owned(book, 1))
            self.assertEqual(book.record.state, "delete_pending")

    def test_exception_backoff_and_no_cli_replay(self):
        self.rt.connect.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.execute()
        with self.assertRaises(L.Blocked) as error:
            self.execute()
        self.assertEqual(self.events, [("POST", ""), ("DELETE", "owned")])
        self.assertGreater(CC.kernel_retry(str(error.exception)), 1000)
        action = Mock(return_value=(1, "", str(error.exception)))
        with patch.object(CC, "_last", {}):
            CC.colab(action, ["colab", "exec"], 5, entry="guard_status", wait=self.fail)
        action.assert_called_once()

    def test_child_budget_uses_local_clock_and_reserves_cleanup(self):
        runner = Mock(return_value=(0, '["ok", "完成"]', ""))
        call = CC.endpoint_runner(runner, "fixture-a", python="python")
        with util.freeze_monotonic(9000):
            self.assertEqual(call(["colab", "exec"], 30, "pass", entry="guard_inspect"), (0, "完成", ""))
        p = json.loads(runner.call_args.args[2])
        self.assertNotIn("deadline", p)
        self.assertEqual(p["budget"], 30)
        row = Obj(endpoint="fixture-a", runtime_proxy_info=Obj(url=self.rt.url, token=self.rt.token))
        state = Obj(store=Obj(list=lambda: {}))
        with util.freeze_monotonic(100) as clock, \
                patch.object(R, "assignments", return_value=(state, [row])), patch.object(K, "execute_managed") as run:
            K._run(p, Mock())
            rt = run.call_args.args[0]
            self.assertEqual(rt.deadline, 128)
            clock.advance(28)
            self.assertGreater(rt.remaining(cleanup=True), 0)
            self.assertLess(rt.remaining(cleanup=True), 2)
            with self.assertRaises(TimeoutError):
                rt.connect("owned")
            with self.assertRaises(TimeoutError):
                rt.execute("pass", 30)
            with self.assertRaises(TimeoutError), L.locked(self.key) as book:
                rt.create_once(book)
            self.assertEqual(self.record().generation, 0)

    def test_execute_state_and_parse_failure(self):
        client, probe = Mock(), {}
        client.execute.side_effect = TimeoutError("SECRET")
        with self.assertRaises(TimeoutError):
            R.execute_request(client, "pass", 5, time.monotonic()+10, probe=probe)
        self.assertEqual(probe, {"exec_state": "submitted_unknown"})
        client.execute.side_effect = None
        client.execute.return_value = "new"
        client.get_iopub_msg.return_value = dict(parent_header=dict(msg_id="new"), header=dict(msg_type="status"),
                                                content=dict(execution_state="idle"))
        client.get_shell_msg.return_value = dict(parent_header=dict(msg_id="new"), header=dict(msg_type="execute_reply"),
                                                content=dict(status="error"))
        with self.assertRaises(RuntimeError):
            R.execute_request(client, "pass", 5, time.monotonic()+10, probe=probe)
        self.assertEqual(probe, {"exec_state": "reply_received"})
        with self.assertRaises(relay.ProbeError) as failure:
            relay._exec_result(0, "SECRET", "stderr SECRET", {})
        fields = failure.exception.diagnostics("execute")
        self.assertEqual((fields["probe_stage"], fields["probe_cause"], fields["exec_state"]),
                         ("parse_reply", "invalid_reply", "reply_received"))
        self.assertNotIn("SECRET", str(failure.exception))

    def test_late_messages_and_markers(self):
        def msg(mid, kind, **content):
            return dict(parent_header=dict(msg_id=mid), header=dict(msg_type=kind), content=content)

        def output(mid):
            text = relay._BEGIN_MARK + json.dumps(dict(result=mid)) + relay._END_MARK
            return msg(mid, "stream", name="stdout", text=text)

        client = Mock()
        client.execute.return_value = "new"
        client.get_iopub_msg.side_effect = [msg("old", "status", execution_state="idle"), output("new"),
                                           output("old"), msg("new", "status", execution_state="idle")]
        client.get_shell_msg.side_effect = [msg("old", "execute_reply", status="error"), msg("new", "execute_reply", status="ok")]
        result = R.execute_request(client, "pass", 5, time.monotonic()+10)
        self.assertEqual(relay.parse_marked_json(result), dict(result="new"))
        self.assertFalse(client.execute.call_args.kwargs["store_history"])

    def test_auto_sync_honors_endpoint_cooldown(self):
        auto = colab_auto_sync.AutoSync(Mock())
        self.addCleanup(auto.pool.shutdown)
        job = dict(drive_stage="running")
        auto.current["key"] = job
        with util.freeze_monotonic(10):
            exc = relay.ProbeError(str(L.Blocked("cooldown", 1120)))
            auto._record_retry("key", job, "guard_transport_error", "guard_inspect", exc.next_retry_at)
            self.assertEqual(auto.retry["key"][1], 130)
