"""AMD SMI 采样。只依赖标准库，SSH 探针和接入自检也下发这份源码。"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time


class SampleError(ValueError):
    """只向状态传递固定短码。"""


def cli():
    system = os.environ.get("LABMON_OS") or sys.platform
    return shutil.which("amd-smi") or (shutil.which("rocm-smi") if system.startswith("linux") else None)


def has_rocm(info):
    """当前或上次成功的卡表可以提供后端证据。"""
    cards = info.get("gpus")
    return info.get("gpu_backend") == "rocm" or (isinstance(cards, (list, tuple)) and any(
        isinstance(g, dict) and g.get("backend") == "rocm" for g in cards))


def detected(info):
    """设备节点只证明有设备，不从设备文件读取遥测。"""
    return has_rocm(info) or bool(cli() or os.path.exists("/dev/kfd"))


def _get(obj, *keys):
    if isinstance(obj, dict):
        for k in keys:
            if k in obj:
                return obj[k]
    return None


def number(value, *, unit=None):
    """SMI 卡表 MB 按 MiB 解释，进程裸值为字节。未知值不参与计算。"""
    src = unit
    if isinstance(value, dict):
        src = value.get("unit") or unit
        value = value.get("value")
    if isinstance(value, str):
        match = re.fullmatch(r"([+\d.eE-]+)\s*([a-zA-Z%]*)", value.strip())
        if not match:
            return None
        value, suffix = match.groups()
        src = suffix or src
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(n) or n < 0:
        return None
    if unit == "%":
        return n if src == "%" and n <= 100 else None
    if unit is None:
        return n if not src else None
    scale = {"B": 1 / 1048576, "BYTES": 1 / 1048576, "KIB": 1 / 1024, "KB": 1 / 1024,
             "MIB": 1, "MB": 1, "GIB": 1024, "GB": 1024}.get(str(src).upper())
    return n * scale if scale and math.isfinite(n * scale) else None


def _index(value):
    if not re.fullmatch(r"[0-9]{1,10}", str(value)):
        raise SampleError("invalid")
    return int(value)


def _rows(payload):
    data = payload.get("gpu_data") if isinstance(payload, dict) else payload
    if _get(payload, "error", "errors") or not isinstance(data, list) or not data:
        raise SampleError("invalid")
    rows = {}
    for row in data:
        if _get(row, "error", "errors"):
            raise SampleError("invalid")
        i = _index(_get(row, "gpu", "gpu_id", "index"))
        if i in rows:
            raise SampleError("identity_unverified")
        rows[i] = row
    return rows


def _text(value):
    if isinstance(value, str) and value.strip().upper() not in ("", "N/A", "NOT_SUPPORTED", "NOT SUPPORTED", "UNKNOWN", "NONE", "NULL"):
        return value.strip()
    return ""


def _identity(row):
    uid = _text(_get(row, "uuid", "gpu_uuid"))
    bdf = _text(_get(row, "bdf", "pci_bdf", "bus_id")).lower()
    if not re.fullmatch(r"(?:[0-9a-f]{4,8}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", bdf):
        bdf = ""
    return uid, bdf


def static_cards(payload, identities=None):
    rows = _rows(payload)
    ids = _rows(identities) if identities is not None else rows
    if ids.keys() != rows.keys():
        raise SampleError("identity_unverified")
    cards, seen, buses = [], set(), set()
    for i, row in rows.items():
        uid, bus = _identity(row)
        other, pci = _identity(ids[i])
        if (uid and other and uid != other) or (bus and pci and bus != pci):
            raise SampleError("identity_unverified")
        bus = bus or pci
        uid = uid or other or ("rocm-" + bus if bus else "")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", uid) or uid in seen or (bus and bus in buses):
            raise SampleError("identity_unverified")
        seen.add(uid)
        buses.add(bus)
        name = _text(_get(row.get("asic"), "market_name", "name")) or _text(_get(row, "market_name", "name", "gpu_name"))
        total = number(_get(row.get("vram"), "size", "vram_size", "total"), unit="MiB")
        cards.append(dict(i=i, uuid=uid, name=name or "AMD GPU", backend="rocm", total=total, bdf=bus))
    return sorted(cards, key=lambda c: c["i"])


def _match(payload, cards):
    rows = _rows(payload)
    if rows.keys() != {c["i"] for c in cards}:
        raise SampleError("identity_unverified")
    for card in cards:
        row = rows[card["i"]]
        uid, bus = _identity(row)
        if (uid and uid != card["uuid"]) or (bus and card.get("bdf") and bus != card["bdf"]):
            raise SampleError("identity_unverified")
        yield card, row


def metric_cards(payload, static):
    out = []
    for card, row in _match(payload, static):
        mem = _get(row, "mem_usage", "memory_usage")
        raw = _get(mem, "total_vram", "vram_total", "total_vram_mem")
        total = number(raw, unit="MiB") if raw is not None else card.get("total")
        used = number(_get(mem, "used_vram", "vram_used", "used_vram_mem"), unit="MiB")
        # 字节计数须能放进有符号 64 位。
        if not total or used is None or used > total or total >= 2 ** 43:
            raise SampleError("invalid")
        raw = _get(mem, "free_vram", "vram_free", "available_vram")
        free = number(raw, unit="MiB") if raw is not None else total - used
        if free is None or free > total - used + 1 or free > total:
            raise SampleError("invalid")
        util = number(_get(_get(row, "usage", "engine_usage"), "gfx_activity", "gfx", "gfx_usage"), unit="%")
        result = dict(card, total=total, used=used, free=free, util=util)
        result.pop("bdf", None)
        out.append(result)
    return out


_EMPTY = ("No running processes detected", "No running processes detected.", "No running processes")


def process_rows(payload, cards):
    out = {}
    for card, row in _match(payload, cards):
        records = _get(row, "process_list", "processes")
        if records in _EMPTY or (isinstance(records, list) and len(records) == 1 and (records[0] in _EMPTY or _get(records[0], "process_info") in _EMPTY)):
            continue
        if not isinstance(records, list):
            raise SampleError("process_unavailable")
        for entry in records:
            proc = entry.get("process_info", entry) if isinstance(entry, dict) else None
            pid = _index(_get(proc, "pid", "process_id"))
            mem = _get(_get(proc, "memory_usage"), "vram_mem", "vram")
            mb = number(mem, unit="B")
            raw = mem.get("value") if isinstance(mem, dict) else mem
            if mb is None and raw is not None and (not isinstance(raw, str) or _text(raw)):
                raise SampleError("invalid")
            key = pid, card["uuid"]
            if not pid or (key in out and out[key] != mb):
                raise SampleError("invalid")
            out[key] = mb
    return [(pid, mb, uid) for (pid, uid), mb in out.items()]


class Sampler:
    """每个 CLI 路径一份静态身份。动态数据只交给当轮调用者。"""

    def __init__(self, path, run, *, clock=time.monotonic):
        self.clock = clock
        self.path = path
        self.run = run
        self.static = []
        self.simple = False
        self.deadline = 0.0

    def _read(self, *args):
        left = self.deadline - self.clock()
        if left <= 0:
            raise SampleError("timeout")
        try:
            result = self.run([self.path, *args, "--json"], min(2.0, left))
        except subprocess.TimeoutExpired:
            raise SampleError("timeout") from None
        except OSError:
            raise SampleError("invalid") from None
        if not isinstance(result.stdout, str) or len(result.stdout) > 4194304 or "\ufffd" in result.stdout:
            raise SampleError("invalid")
        if result.returncode:
            if len(args) > 1 and re.search(r"unrecognized arguments|unknown option|no such option|invalid choice",
                                           (result.stderr or "") + (result.stdout or ""), re.I):
                self.simple = True
                return self._read("metric")
            raise SampleError("invalid")
        try:
            return json.loads(result.stdout)
        except (ValueError, RecursionError):
            raise SampleError("invalid") from None

    def cards(self, *, recheck=False):
        # 放行前的显存与进程复查沿用本轮截止时间。
        if not recheck:
            self.deadline = self.clock() + 6
        if not self.path or os.path.basename(self.path).lower().startswith("rocm-smi"):
            raise SampleError("cli_missing")
        try:
            if not self.static:
                data = self._read("static")
                ids = self._read("list") if any(not any(_identity(r)) for r in _rows(data).values()) else None
                self.static = static_cards(data, ids)
            data = self._read("metric") if self.simple else self._read("metric", "--mem-usage", "--usage")
            return metric_cards(data, self.static)
        except SampleError:
            self.static = []
            raise

    def processes(self):
        try:
            if not self.static:
                raise SampleError("process_unavailable")
            return process_rows(self._read("process"), self.static)
        except SampleError as exc:
            self.static = []
            if str(exc) in ("timeout", "identity_unverified"):
                raise
            raise SampleError("process_unavailable") from None


def labels(cards):
    return ["%s, %g MiB" % (g["name"], g["total"]) for g in cards]


def describe(path, run):
    """接入自检只输出型号与容量，命令失败时保留短码。"""
    try:
        cards = Sampler(path, run).cards()
        return labels(cards)
    except SampleError as exc:
        return ["AMD GPU (%s)" % exc]
