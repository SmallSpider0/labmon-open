"""命令行与看板共用的操作名、输入校验和响应约定。"""
from __future__ import annotations

import json
import re
import unicodedata

OVR = {"pause": ("add", "pause"), "resume": ("rm", "pause"), "unpause": ("rm", "pause"), "focus": ("add", "focus"), "unfocus": ("rm", "focus"),
       "drain": ("add", "drain"), "undrain": ("rm", "drain")}
WORKER_ACTS = ("start", "stop", "status", "add", "rm", "limit", "fit", "clean", "reset-hist")
JOB_BAD_RC = 4        # wait --job 都有了结果、但不全是成功（失败、作废、找不到、不会再跑）的退出码；1 是新告警，2、3 已被参数错、配置错占着
HOLD_MAX = 25         # 长轮询一次最多挂这么久（秒）：短于代理读取超时

QUEUE_MAX_BYTES = 256 * 1024   # 队列写接口请求体上限
MAX_BATCH_LINES = 500          # 单次追加、移除、挪行、重跑的任务数上限
QUEUE_CHUNK_BYTES = QUEUE_MAX_BYTES * 3 // 4
_ITEM_SEPARATOR = ", "

HOST_MAINT_ACTIONS = ("manual", "install_and_reboot", "refresh_pause")
ESCALATE_REASONS = {"auth_or_external": "授权或外部操作", "decision_gate": "等待决策",
                    "stalled": "进展停滞", "safety_stop": "安全暂停"}
ESCALATE_HOLDINGS = {"blocked": "warn", "partial": "info"}
DIAG_SECTIONS = ("process", "caches", "storage", "hosts", "forecast", "colab", "events")
MAINTENANCE_ID = r"[a-zA-Z0-9_-]{8,96}"


def request_bytes(value: object) -> bytes:
    """HTTP 发送与队列分块共用同一套 JSON 编码。"""
    return json.dumps(value, ensure_ascii=False, separators=(_ITEM_SEPARATOR, ": ")).encode("utf-8")


def queue_add_chunks(fields: dict, rows: list[tuple[int, str]]) -> list[tuple[int, int]]:
    """一次预检所有行，返回左闭右开的任务下标区间。保留原始行号供续交定位。"""
    base = len(request_bytes({**fields, "lines": []}))
    separator = len(_ITEM_SEPARATOR.encode())
    chunks = []
    start, size = 0, base
    for i, (number, line) in enumerate(rows):
        n = len(request_bytes(line))
        if base + n > QUEUE_MAX_BYTES:
            raise ValueError(f"第 {number} 行单独提交需 {base + n} 字节，超过请求体上限 {QUEUE_MAX_BYTES} 字节，未提交任何任务")
        # 一条完整任务可单独用到硬上限，不能拆开命令。
        if i > start and (i - start >= MAX_BATCH_LINES or size + separator + n > QUEUE_CHUNK_BYTES):
            chunks.append((start, i))
            start, size = i, base
        size += n + (separator if i > start else 0)
    chunks.append((start, len(rows)))
    return chunks


def parse_queue_target(spec: str) -> tuple[str, str]:
    """解析 <host|pool|pool:<id>|colab:<owner>>:<jobs> 目标写法（queue move 的 --from/--to 与 queue new 的 --env-from 共用）。"""
    s = (spec or "").strip()
    if s.startswith("colab:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[1].strip() and parts[2].strip():
            return f"colab:{parts[1].strip()}", parts[2].strip()
        if len(parts) == 2 and parts[1].strip():
            raise ValueError(f"目标缺少清单文件名：{spec}（Colab 池应写为 colab:<账号名>:<清单文件名>，如 {spec}:jobs.txt）")
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>|colab:<账号名>>:<清单文件名>）")
    if s.startswith("pool:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return f"pool:{parts[1]}", parts[2]
        if len(parts) == 2 and parts[1]:
            p1 = parts[1].strip()
            # 合法池名不含点或斜杠。旧式默认池清单可按文件名消歧，无需读取本机配置。
            if ".txt" not in p1 and "/" not in p1:
                raise ValueError(f"目标缺少清单文件名：{spec}（命名池应写为 pool:<id>:<清单文件名>，如 {spec}:jobs.txt）")
            return "pool", p1
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    host, sep, jobs = s.partition(":")
    if not sep or not host.strip() or not jobs.strip():
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    return host.strip(), jobs.strip()


class Denied(Exception):
    """不让做：code 是 HTTP 状态码（401 没登录或凭据失效、403 没权限或改口令时原口令不对、400/404/409 输入不对或不能做、429 锁着），
    msg 是给人看的一句；extra 为可选附加字段（如 need_setup / setup_expired，绝不含凭据原文）。"""

    lang = "auto"

    def __init__(self, code: int, msg: str, extra: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.extra = code, msg, dict(extra) if extra else {}


_SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:lm|lmcp|lma)_[\w-]{32,}|\bGOCSPX-[\w-]+|\bBearer\s+[\w.~+/=-]+"
    r"|(?:\b[\w-]{0,48}(?:password|passwd|api[_-]?key|token|secret|webhook(?:_url)?)['\"]?\s*[:=]\s*|"
    r"--(?:password|api-key|token|secret|webhook)\s+)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.I | re.S)


def observation_text(value: str) -> str:
    """观测输出和运维原因检查共用的文本脱敏规则。"""
    if len(value) < 6 or not any(c in value for c in ("=", ":", "-", " ", "_", "\t")):
        return value
    return _SECRET_TEXT.sub("[已隐藏]", value)


def validate_reason(reason: object) -> str:
    if (not isinstance(reason, str) or not 4 <= len(reason.strip()) <= 200
            or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in reason)
            or observation_text(reason) != reason
            or re.search(r"(?i)(?:密码|口令|令牌|密钥|cookie|authorization|token|secret|password|api[_-]?key)\s*[:：= ]|\b(?:gh[pousr]_|sk-)[\w-]{8,}", reason)):
        raise Denied(400, "原因须为 4–200 字的单行文字，请勿填写凭据")
    return reason.strip()
