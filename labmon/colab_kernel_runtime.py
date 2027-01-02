"""只在 CLI 的隔离解释器加载上游库。代理信息随进程销毁。"""
from __future__ import annotations

import base64
import queue
import re
from importlib import import_module
from urllib.parse import urlsplit

from . import util
from . import colab_kernel_ledger as ledger


def assignments(config, auth):
    common = import_module("colab_cli.common")
    state = common.State()
    state.config_path = config or None
    if auth:
        state.auth_provider = common.AuthProvider(auth)
    return state, list(state.client.list_assignments())


def _named_targets(state, name):
    return {s.endpoint for n, s in state.store.list().items() if not name or n == name}


def resolve_assignment(state, rows, endpoint="", name="", key=""):
    """只读本地名称映射。上游 resolve_session 会同步并改写会话文件。"""
    if key:
        matches = [a for a in rows if ledger.digest(a.endpoint) == key]
    else:
        targets = {endpoint} if endpoint else _named_targets(state, name)
        matches = [a for a in rows if a.endpoint in targets]
    if not matches:
        return None
    row, = matches
    ledger.digest(row.endpoint)
    return row


def assignment_action(state, rows, p):
    if p["action"] == "sessions":
        names = {s.endpoint: s.name for s in state.store.list().values()}
        return "\n".join(
            f"[{names.get(a.endpoint, '?')}] {a.endpoint} | Hardware: {a.accelerator.value}"
            f" | Shape: {a.machine_shape.name} | Variant: {a.variant.name}" for a in rows
        ) or "[colab] No active sessions found on server."
    row = resolve_assignment(state, rows, p["endpoint"], p["name"])
    if row is None:
        return None
    if p["action"] == "stop":
        state.client.unassign(row.endpoint)
        return ""
    info = row.runtime_proxy_info
    session = import_module("colab_cli.state").SessionState(
        name=row.endpoint, endpoint=row.endpoint, url=info.url, token=info.token)
    contents = import_module("colab_cli.contents").ContentsClient(session)
    if p["action"] == "upload":
        contents.upload(*p["paths"])
    else:
        _env_file(contents, p)
    return ""


def _env_file(contents, p):
    """临时环境走既有 Contents 通道，补删不依赖控制内核。"""
    path = p["path"]
    if not re.fullmatch(r"/content/\.labmon_env_[0-9a-f]{32}", path):
        raise ValueError()
    if p["action"] == "upload_env":
        data = base64.b64encode(p["source"].encode()).decode("ascii")
        contents._request("PUT", path, json_data=dict(name=path.split("/")[-1], path=path, type="file",
                                                       format="base64", content=data, chunk=1))
    elif p["action"] == "remove_env":
        try:
            contents._request("DELETE", path)
        except FileNotFoundError:
            pass
    else:
        raise ValueError()


def _missing(response):
    if response.status_code not in (404, 410):
        return False
    # 代理错误页、登录页和非 Jupyter 错误不证明内核消失。
    message = response.json().get("message")
    return isinstance(message, str) and bool(re.search(r"kernel|内核", message, re.I))


def _message(client, receive, request_id, idle, deadline):
    until = min(deadline, util.monotonic() + idle) if idle > 0 else deadline
    while client.connection_ready.is_set():
        left = until - util.monotonic()
        if left <= 0:
            raise TimeoutError()
        try:
            msg = receive(timeout=min(1, left))
        except queue.Empty:
            continue
        if msg["header"]["msg_type"] == "status" and msg["content"].get("execution_state") in ("dead", "restarting"):
            raise RuntimeError()
        if msg["parent_header"].get("msg_id") == request_id:
            return msg
    raise ConnectionError()


def execute_request(client, source, idle, deadline, *, probe=None):
    """Jupyter 为每次 execute 分配新消息 ID。无关消息也不得刷新空闲计时。"""
    code = f"exec({source!r}, {{'__name__': '__main__'}})"
    if probe is not None:
        probe["exec_state"] = "submitted_unknown"
    request_id = client.execute(code, allow_stdin=False, store_history=False)
    if not request_id:
        raise ValueError()
    output = []
    while True:
        msg = _message(client, client.get_iopub_msg, request_id, idle, deadline)
        kind, content = msg["header"]["msg_type"], msg["content"]
        if kind == "error":
            raise RuntimeError()
        if kind == "stream" and content["name"] == "stdout":
            output.append(content["text"])
        if kind == "status" and content["execution_state"] == "idle":
            break
    reply = _message(client, client.get_shell_msg, request_id, idle, deadline)
    if probe is not None:
        probe["exec_state"] = "reply_received"
    if reply["header"]["msg_type"] != "execute_reply" or reply["content"]["status"] != "ok":
        raise RuntimeError()
    return "".join(output)


def failure_cause(exc):
    if isinstance(exc, ledger.Blocked):
        return exc.probe_cause
    if isinstance(exc, TimeoutError) or type(exc).__name__ in ("ReadTimeout", "ConnectTimeout", "WebSocketTimeoutException"):
        return "timeout"
    if isinstance(exc, ConnectionError) or type(exc).__name__ in ("ConnectionError", "SSLError", "ProxyError"):
        return "connection_failed"
    return "execution_error"


class Runtime:
    def __init__(self, row, deadline, *, native=(), cleanup_deadline=None):
        self.probe = {}
        self.native = native
        self.key = ledger.digest(row.endpoint)
        info = row.runtime_proxy_info
        self.url = info.url.rstrip("/")
        url = urlsplit(self.url)
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment or not info.token:
            raise ValueError()
        self.token = info.token
        self.headers = {"X-Colab-Client-Agent": "colab-cli", "X-Colab-Runtime-Proxy-Token": info.token}
        self.deadline = deadline
        self.cleanup_deadline = deadline if cleanup_deadline is None else cleanup_deadline
        self.client = None

    def remaining(self, *, cleanup=False):
        left = (self.cleanup_deadline if cleanup else self.deadline) - util.monotonic()
        if left <= 0:
            raise TimeoutError()
        return min(10, left)

    def _fetch(self, method, kid="", *, resource="kernels", **kwargs):
        target = self.url + "/api/" + resource + ("/" + kid if kid else "")
        fetch = import_module("jupyter_kernel_client.manager").fetch
        try:
            response = fetch(target, method=method, token=self.token, headers=self.headers,
                             timeout=self.remaining(cleanup=method == "DELETE"), allow_redirects=False, **kwargs)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if response is None:
                raise
        if response.url != target or response.history:
            raise ValueError()
        return response

    def probe_health(self):
        try:
            return self._fetch("GET", resource="status").status_code == 200
        except Exception:
            return False

    def create_once(self, book):
        if self.key != book.key:
            raise ledger.Blocked("endpoint")
        with ledger.creation_slot():
            self.remaining()
            gen = book.intent().generation
            self.probe["probe_stage"] = "kernel_create"
            try:
                response = self._fetch("POST", json={"name": "python3", "path": None})
                if response.status_code in (400, 401, 403, 429):
                    r = book.failed(gen, "empty")
                    raise ledger.Blocked("cooldown", r.create_after)
                kid = response.json()["id"]
                if response.status_code != 201 or not ledger.valid_id(kid) or kid == self.token or kid in self.native:
                    raise ValueError()
            except ledger.Blocked:
                raise
            except Exception:
                r = book.failed(gen, "create_unknown")
                raise ledger.Blocked(r.state, r.create_after) from None
            return book.change(gen, "starting", kernel_id=kid)

    def attach_only(self, kid):
        self.probe["probe_stage"] = "kernel_attach"
        if not ledger.valid_id(kid) or kid in self.native:
            return "transient"
        try:
            response = self._fetch("GET", kid)
            if _missing(response):
                return "missing"
            if response.status_code == 200 and response.json()["id"] == kid:
                self.connect(kid)
                return "ready"
        except Exception as exc:
            self.probe["probe_cause"] = failure_cause(exc)
        return "transient"

    def connect(self, kid):
        self.probe["probe_stage"] = "ws_connect"
        # 直接连接 channels。KernelClient.start 在 GET 404 后会自动 POST。
        self.remaining()
        ws = import_module("jupyter_kernel_client.wsclient")
        endpoint = "wss" + self.url[5:] + "/api/kernels/" + kid + "/channels"
        self.client = ws.KernelWebSocketClient(endpoint=endpoint, headers=self.headers, timeout=self.remaining(),
                                               subprotocol=ws.JupyterSubprotocol.DEFAULT)
        self.client.start_channels()
        if not self.client.connection_ready.is_set():
            raise TimeoutError()

    def execute(self, source, idle):
        self.remaining()
        text = execute_request(self.client, source, idle, self.deadline, probe=self.probe)
        if self.token in text or self.url in text or "colab-runtime-proxy-token" in text.lower():
            raise ValueError()
        return text

    def disconnect(self):
        if self.client is not None:
            # 握手超时后不能让上游再次按原超时等待连接线程退出。
            self.client.timeout = max(0, min(1, self.deadline - util.monotonic()))
            self.client.stop_channels()

    def delete_owned(self, book, generation):
        r = book.verify(generation)
        if book.key != self.key or r.state != "delete_pending" or r.kernel_id in self.native:
            raise ledger.Blocked("stale")
        if r.delete_after > util.now():
            return False
        # 发请求前登记重试时刻，进程卡死或被杀也不能立刻重复轰炸。
        book.pending(generation)
        try:
            response = self._fetch("DELETE", r.kernel_id)
            if response.status_code != 204 and not _missing(response):
                return False
        except Exception:
            return False
        book.clear(generation)
        return True
