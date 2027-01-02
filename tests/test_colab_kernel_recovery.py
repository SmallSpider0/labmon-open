"""真实隔离子进程的失效 ID、信号、超时与跨进程收敛。"""
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from labmon import colab_cli as CC, colab_kernel_ledger as L
from tests.sizes import LargeTest
from tests.test_colab_cli import AssignmentFixture


class RecoveryTest(AssignmentFixture, LargeTest):
    def use_transport(self):
        bootstrap = f"import sys; sys.path.insert(0, {str(self.exe.parent)!r})\n" + CC._ASSIGNMENT_SCRIPT
        self.enterContext(patch.object(CC, "_ASSIGNMENT_SCRIPT", bootstrap))
        self.enterContext(patch.dict(os.environ, COLAB_CLI_REQUEST_TIMEOUT="17"))

    def test_stale_native_id_and_concurrent_aliases(self):
        original = self.sessions.read_bytes()
        self.use_transport()

        def probe(name):
            argv = [str(self.exe), "--config", "demo", "--auth", "adc", "exec", "-s", name]
            return CC.colab(CC.transport, argv, 10, "probe", entry="guard_status")

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(probe, ["first", "second"] * 11))
        self.assertEqual(results, [(0, "probe", "")] * 22)
        self.assertEqual(original, self.sessions.read_bytes())
        events = self.events.read_text().splitlines()
        self.assertEqual(events.count("POST /api/kernels"), 1)
        self.assertEqual(events.count("GET /api/kernels/control"), 21)
        self.assertFalse(any("obsolete" in e or "notebook" in e or "DELETE" in e for e in events))
        self.assertEqual(self.call("exec", source="transfer"), (0, "transfer", ""))
        self.assertEqual(self.events.read_text().splitlines()[-5:],
                         ["disconnect", "DELETE /api/kernels/control", "POST /api/kernels", "disconnect", "DELETE /api/kernels/control"])

    def test_circuit_open_env_cleanup_uses_contents_without_kernel(self):
        from labmon import colab_relay as relay
        with L.locked(L.digest("web-a")) as book:
            book.intent()
        self.use_transport()
        runner = CC.endpoint_runner(CC.transport, "web-a")
        with self.assertRaisesRegex(relay.ProbeError, "create_unknown"):
            relay.exec_source_with_env(runner, str(self.exe), lambda _: "probe", env={"DEMO_TOKEN": "synthetic"},
                                       colab_config="demo", colab_auth="adc", entry="launch_detached")
        self.assertEqual(self.events.read_text().splitlines(), ["PUT env", "DELETE env"])
        self.assertNotIn("synthetic", book.path.read_text())

    def test_budget_reaches_parent_process(self):
        from labmon import colab_relay as relay
        with L.locked(L.digest("web-a")) as book:
            for _ in range(2):
                r = book.intent()
                book.change(r.generation, "starting", kernel_id="managed")
                book.clear(r.generation)
        for _ in range(2):
            with self.assertRaises(relay.ProbeError) as failure:
                relay._exec_result(*self.call("exec", source="probe", entry="launch_detached"), {})
            self.assertTrue(failure.exception.before_exec)
            self.assertEqual(failure.exception.diagnostics("execute"),
                             dict(probe_stage="kernel_budget", probe_cause="create_limit_60s",
                                  create_count_60s=2, create_count_600s=2, exec_state="not_sent"))
            with L.locked(book.key) as reopened:
                self.assertEqual(reopened.record, book.record)
        self.assertFalse(self.events.exists())

    def test_late_response_never_creates_twice(self):
        result = self.call("exec", source="late", timeout=2, entry="guard_status")
        self.assertEqual(result[-1], "timeout")
        for _ in range(3):
            self.assertIn("create_unknown", self.call("exec", source="probe", entry="guard_status")[-1])
        self.assertEqual(self.events.read_text().splitlines(), ["POST /api/kernels"])

    def test_guard_inspect_timeout_retires_starting_before_parent_limit(self):
        with patch.object(CC, "cleanup_due") as compensate:
            result = self.call("exec", source="slow_handshake", timeout=6, entry="guard_inspect")
        self.assertEqual(result, (1, "", "timeout"))
        compensate.assert_not_called()
        self.assertEqual(result[-1].probe["probe_stage"], "ws_connect")
        self.assertEqual(result[-1].probe["exec_state"], "not_sent")
        self.assertEqual(self.events.read_text().splitlines(),
                         ["POST /api/kernels", "disconnect", "DELETE /api/kernels/control"])
        with L.locked(L.digest("web-a")) as book:
            self.assertEqual((book.record.state, book.record.create_failures), ("empty", 1))

    def test_delete_500_across_processes(self):
        self.assertEqual(self.call("exec", source="500"), (0, "500", ""))
        for _ in range(3):
            self.assertIn("delete_pending", self.call("exec", source="500")[-1])
        self.assertEqual(self.events.read_text().splitlines(), ["POST /api/kernels", "disconnect", "DELETE /api/kernels/control"])
        with L.locked(L.digest("web-a")) as book:
            self.assertEqual(len(book.record.attempts), 1)
            self.assertGreater(book.record.delete_after, 0)


class SignalTest(AssignmentFixture, LargeTest):
    REQUIRES = ("posix",)

    def test_sigterm_sigkill_recover_exactly_once(self):
        for signal in ("SIGTERM", "SIGKILL"):
            with self.subTest(signal=signal):
                self.reset_state()
                self.events.write_text("")
                self.assertLess(self.call("exec", source=signal)[0], 0)
                self.wait_deleted()
                with L.locked(L.digest("web-a")) as book:
                    self.assertEqual(book.record.state, "empty")
                CC.cleanup_due(str(self.exe), "demo", "adc", runner=self.child, wait=2)
                self.assertEqual(self.events.read_text().splitlines(), ["POST /api/kernels", "DELETE /api/kernels/control"])


# 安装了 CLI 时直接运行原版 StateStore、ColabRuntime 和 KernelHttpManager，只替换联网边界。
_UPSTREAM = """
import os, sys, json
from types import SimpleNamespace as Obj
from unittest.mock import patch
from requests import Response, HTTPError
from colab_cli.state import StateStore
from colab_cli.runtime import ColabRuntime
from jupyter_kernel_client import manager
from jupyter_kernel_client.wsclient import KernelWebSocketClient
sys.path.insert(0, sys.argv[1])
from labmon import colab_kernel as K, colab_kernel_runtime as R

path = sys.argv[2]
original = open(path, 'rb').read()
state = Obj(store=StateStore(path))
info = Obj(token="fixture", url="https://example.invalid")
row = Obj(endpoint="fixture", runtime_proxy_info=info)
events = []
def fetch(url, method, **kw):
    events.append((method, url.rsplit("/", 1)[-1]))
    r = Response()
    r.url = url
    if url.endswith("/obsolete"):
        r.status_code = 404
        raise HTTPError(response=r)
    r.status_code = 201 if method == "POST" else 200
    r._content = b'{"id":"controlled","execution_state":"idle"}'
    return r

with patch.object(manager, "fetch", fetch), patch.object(KernelWebSocketClient, "start_channels"), \\
        patch.object(ColabRuntime, "_apply_ws_hook"):
    old = state.store.get("first").kernel_id
    upstream = ColabRuntime(url=info.url, token=info.token, kernel_id=old)
    assert upstream.kernel_client.id == "controlled" and upstream.kernel_id == "obsolete"
    upstream.stop(shutdown_kernel=False)
    assert events == [("GET","obsolete"), ("POST","kernels")], events
    events.clear()
    with patch.object(R.Runtime, "connect"), patch.object(R.Runtime, "execute", return_value="ok"):
        for _ in range(21):
            rt = R.Runtime(R.resolve_assignment(state, [row], name="first"), 1e12)
            assert K.execute_managed(rt, "pass", 1, reuse=True) == "ok"
    assert events == [("POST","kernels")] + [("GET","controlled")]*20, events
    assert original == open(path, "rb").read()
"""


_FETCH_CONTRACT = """
import inspect, sys
from types import SimpleNamespace as Obj
from unittest.mock import patch
from requests import Response, Session
from jupyter_kernel_client.manager import fetch
sys.path.insert(0, sys.argv[1])
from labmon import colab_kernel_runtime as R

info = Obj(token="fixture", url="https://example.invalid")
rt = R.Runtime(Obj(endpoint="fixture", runtime_proxy_info=info), 1e12)
url = info.url + "/api/status"
inspect.signature(fetch).bind(url, token=info.token, method="GET", headers=rt.headers, timeout=10, allow_redirects=False)
reply = Response()
reply.url, reply.status_code, reply._content = url, 200, b'{"kernels":1}'
with patch.object(Session, "send", return_value=reply) as send:
    res = rt._fetch("GET", resource="status")
    assert res is reply and res.url == url and not res.history and res.status_code == 200 and res.json()["kernels"] == 1
    assert rt.probe_health()
    reply.status_code = 500
    assert rt._fetch("GET", resource="status") is reply and not rt.probe_health()
    reply.status_code = 200
    reply.history = [Response()]
    assert not rt.probe_health()
    for args, kwargs in send.call_args_list:
        request, = args
        assert request.method == "GET" and request.url == url and kwargs["allow_redirects"] is False
"""


class UpstreamTest(AssignmentFixture, LargeTest):
    def run_upstream(self, script):
        python = CC.assignment_python("colab")
        if not python:
            self.skipTest("本机未安装可隔离导入的 Colab CLI")
        args = [str(python), "-IB", "-c", script, str(Path(CC.__file__).resolve().parents[1]), str(self.sessions)]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_real_cli_contract(self):
        self.sessions.write_text('{"first":{"name":"first","url":"https://example.invalid","token":"fixture",'
                                 '"endpoint":"fixture","kernel_id":"obsolete"}}')
        self.run_upstream(_UPSTREAM)

    def test_real_fetch_contract(self):
        self.run_upstream(_FETCH_CONTRACT)
