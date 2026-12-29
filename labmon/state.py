"""本机状态目录与状态文件的底层读写：别的模块都建在它上面（只复用 worker.pure 的纯函数，支持 Python 3.8）。

    状态根目录：$LABMON_STATE（缺省 ~/.local/state/labmon）（state_root；tools/issue_watch.py 的已见列表直接放这里）
    状态目录：<状态根目录>/overview/（state_dir）
        snapshot.json   工作台最近一次的全局快照（snapshot_owner 写，各处经 snapshot() 读）
        其余文件见 overview.py、fleet.py、records.py 的说明

- 按文件缓存读出的内容：file_sig 判文件变没变（来自 worker.pure）；
- JSON 状态文件：load_json、cached_json（按路径与 file_sig 缓存顶层字典并返回浅拷贝，嵌套内容只读）、save_json（原子写入 write_atomic：先写临时文件再改名，读的一方不会读到半截）、snapshot（委托 cached_json）；
- JSONL（逐行记录，供 tell / series / disk / fleet 等低频纯文件使用）：parse_rows（来自 worker.pure.parse_jsonl）、load_rows、iter_rows（流式逐行读取不驻留内存）、read_rows_since / cached_rows_since（逆向窗口读取与增量滑窗）、cached_rows / cached_rows_state（按路径与 file_sig 增量 seek(offset) 追读缓存，带槽位与总原始字节预算及顶层 key intern）、append_rows / append_row（按保留期修剪；续写的进程内互斥按路径）。
  高频热表（events / hostlog / usage / history）已迁入内置 SQLite WAL（labmon/store.py）。
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, OrderedDict as OrderedDictType, Tuple, Union

from .worker.pure import file_sig, parse_jsonl as parse_rows, read_jsonl_from as _read_jsonl_from, scan_jsonl  # noqa: F401 — 与 worker 共用唯一实现

# JSONL 各类事件与快照字段由调用方定义。类型别名在远端 3.8 导入时也会求值。
_JsonRow = Dict[str, Any]
_FileSig = Tuple[int, int, int]
_Rows = Tuple[_JsonRow, ...]
_RowCache = Tuple[_FileSig, int, _Rows, _Rows]

_SNAP_CACHE_LOCK = threading.Lock()
_SNAP_CACHE_MAX = 16
# path -> (sig, parsed_dict)
_SNAP_CACHE: OrderedDictType[str, Tuple[_FileSig, _JsonRow]] = OrderedDict()

_ROWS_CACHE_LOCK = threading.Lock()
_ROWS_CACHE_MAX = 48
_ROWS_CACHE_MAX_BYTES = 16 * 1024 * 1024     # _ROWS_CACHE 原始文件总字节预算（16 MiB，#530）
_TAIL_CHUNK_BYTES = 64 * 1024                # read_rows_since 逆向按块扫描块大小（64 KiB，#530）
# path -> (sig, offset, base_rows, all_rows)
# offset 恒落在最后一个 b"\n" 之后（或 0），base_rows 为 [0, offset) 完整行，all_rows 另含末尾未换行残片（若有）
_ROWS_CACHE: OrderedDictType[str, _RowCache] = OrderedDict()


def state_root() -> Path:
    """本机状态的根目录；只在这里读 LABMON_STATE。"""
    return Path(os.environ.get("LABMON_STATE", "~/.local/state/labmon")).expanduser()


def state_dir() -> Path:
    return state_root() / "overview"


def load_json(path: Path, default: object) -> Any:
    """读状态文件；没有或坏了返回 default。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def load_json_strict(path: Path, default: object) -> Any:
    """严格读状态文件：文件不存在返回 default；文件已存在但损坏/无法解析时抛出 ValueError，绝不静默返回空默认值。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    data = json.loads(text)
    if default is not None and isinstance(default, dict) and not isinstance(data, dict):
        raise ValueError(f"状态文件 {path.name} 顶层不是 JSON 对象")
    return data


_FLIGHT_LOCK = threading.Lock()
_FLIGHTS: Dict[tuple, threading.Event] = {}


@contextmanager
def cache_flight(key: tuple) -> Iterator[bool]:
    """同键只让一人构建。其余请求等结束后自行复核版本，不传递结果。"""
    with _FLIGHT_LOCK:
        event = _FLIGHTS.get(key)
        leader = event is None
        if event is None:
            event = _FLIGHTS[key] = threading.Event()
    if not leader:
        event.wait()
        yield False
        return
    try:
        yield True
    finally:
        with _FLIGHT_LOCK:
            del _FLIGHTS[key]
            event.set()


def _snap_cache_get(key: str, sig: _FileSig) -> Optional[_JsonRow]:
    with _SNAP_CACHE_LOCK:
        hit = _SNAP_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _SNAP_CACHE.move_to_end(key)
            return dict(hit[1])
    return None


def cached_json(path: Path, default: Optional[_JsonRow] = None) -> Optional[_JsonRow]:
    """按完整路径与 file_sig 做进程内只读缓存的 JSON 字典读取（全局快照 snapshot() 与项目快照 Project.snapshot() 共用，#526）。
    返回顶层浅拷贝防止调用方顶层赋值污染缓存；文件不存在、损坏或顶层非 dict 时返回 default（且不缓存）。"""
    key = str(path)
    while True:
        sig = file_sig(path)
        if sig is None:
            with _SNAP_CACHE_LOCK:
                _SNAP_CACHE.pop(key, None)
            return default
        hit = _snap_cache_get(key, sig)
        if hit is not None:
            return hit
        with cache_flight((id(_SNAP_CACHE), key)) as leader:
            if not leader:
                continue
            # 首次未命中到登记之间，另一读者可能已经写回。
            hit = _snap_cache_get(key, sig)
            if hit is not None:
                return hit
            raw = load_json(path, None)
            if not isinstance(raw, dict):
                return default
            if file_sig(path) == sig:
                with _SNAP_CACHE_LOCK:
                    _SNAP_CACHE[key] = (sig, raw)
                    _SNAP_CACHE.move_to_end(key)
                    while len(_SNAP_CACHE) > _SNAP_CACHE_MAX:
                        _SNAP_CACHE.popitem(last=False)
            return dict(raw)


def overview_snapshot_path() -> Path:
    return state_dir() / "snapshot.json"


def snapshot() -> _JsonRow:
    """工作台的全局快照（嵌套对象由缓存共享，改动前须复制）；还没有就是空字典。
    按完整路径与 file_sig 做进程内只读缓存，返回顶层浅拷贝防止 live_snapshot() 等调用方顶层赋值污染缓存。"""
    got = cached_json(overview_snapshot_path(), None)
    return got if isinstance(got, dict) else {}


def write_atomic(path: Path, text: Union[str, bytes, bytearray], mode: Optional[int] = None, *,
                 with_sig: bool = False) -> Optional[_FileSig]:
    """整文件覆盖写（状态文件、JSONL 修剪、主机清单、页面、头像等二进制文件）：先写临时文件再改名，读的一方不会读到半截，
    进程被杀在半途也不会丢整个文件。目录没有就建。mode：临时文件一建出来就是这个权限（账号文件 users.json、头像写 0o600，
    不先以缺省权限落盘再改）。临时文件名带随机串、以点开头：不占同目录里别的文件的名字（推上来的 done_when 文件可以叫 x.tmp，#161），
    两个线程同时写同一个文件也各用各的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    raw = isinstance(text, (bytes, bytearray))
    if mode is None:
        if raw:
            tmp.write_bytes(text)
        else:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)                   # umask 会削掉 os.open 给的权限，这里按 mode 定死（Windows 无 fchmod 时跳过）
        with os.fdopen(fd, "wb" if raw else "w", encoding=None if raw else "utf-8", newline=None if raw else "\n") as f:
            f.write(text)
    # 从本次写出的文件取签名，避免改名后误取另一写端刚替换的版本。
    sig = file_sig(tmp, strict=True) if with_sig else None
    os.replace(tmp, path)
    return sig


def save_json(path: Path, obj: object, *, with_sig: bool = False) -> Optional[_FileSig]:
    """原子写入紧凑 JSON。需要复用本次写入的内容时可同时取文件签名。"""
    return write_atomic(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")), with_sig=with_sig)


_LOCKS: Dict[str, threading.Lock] = {}          # 续写 JSONL 的进程内锁，按路径（看板的几个线程会同时记事件）
_LOCKS_GUARD = threading.Lock()


def _lock(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(path), threading.Lock())


def load_rows(path: Path) -> List[_JsonRow]:
    return parse_rows(path.read_text(encoding="utf-8")) if path.exists() else []


def iter_rows(path: Path) -> Iterator[_JsonRow]:
    """流式逐行读取 JSONL（唯一实现，不驻留内存，跳过坏行，与 parse_rows 行为一致，#530）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except ValueError:
                    pass
    except OSError:
        return


def _timestamp(row: _JsonRow, key: str, default: float = 0.0) -> float:
    v = row.get(key)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def _reverse_window(path: Path, size: int, since: float, key: str, slack: float):
    """按完整行逆向读块，保留原始字节数。只对基本有序的日志早停，发现逆序则继续向前。"""
    pos = offset = size
    carry = b""
    tail: _Rows = ()
    items: List[Tuple[_JsonRow, int]] = []
    ordered, oldest = True, math.inf
    with open(path, "rb") as fh:
        while pos:
            start = max(0, pos - _TAIL_CHUNK_BYTES)
            fh.seek(start)
            buf = fh.read(pos - start) + carry
            pos = start
            cut = buf.find(b"\n") + 1 if pos else 0
            if pos and not cut:
                carry = buf
                continue
            carry, block = buf[:cut], buf[cut:]
            if not block:
                continue
            if not block.endswith(b"\n"):
                end = block.rfind(b"\n") + 1
                offset -= len(block) - end
                _, _, tail = _parse_jsonl_chunk(block[end:], offset)
                block = block[:end]
            for line in reversed(block.split(b"\n")):
                if not line:
                    continue
                for row in parse_rows(line.decode("utf-8", errors="replace")):
                    if not isinstance(row, dict):
                        continue
                    t = _timestamp(row, key, math.nan)
                    if math.isnan(t):
                        t = 0.0
                        ordered = False
                    else:
                        ordered = ordered and t <= oldest
                        oldest = t
                    if t >= since:
                        items.append((row, len(line) + 1))
            if ordered and oldest < since - slack:
                break
    items.reverse()
    return offset, items, tail, ordered


def read_rows_since(path: Path, since: float, *, ts_key: str = "t", slack: float = 3600.0) -> List[_JsonRow]:
    """基本单调追加的日志窗口。按结束写入、按开始筛选的用量明细禁止早停。"""
    try:
        _, items, tail, _ = _reverse_window(path, path.stat().st_size, since, ts_key, slack)
    except OSError:
        return []
    return [r for r, _ in items] + [r for r in tail if isinstance(r, dict) and _timestamp(r, ts_key) >= since]


class _Window(NamedTuple):
    sig: _FileSig
    offset: int
    coverage_start: float
    rows: List[Tuple[_JsonRow, int]]
    tail: _Rows
    raw_bytes: int
    ordered: bool


_WINDOWS: OrderedDictType[tuple, _Window] = OrderedDict()


def _advance_window(path: Path, sig: _FileSig, since: float, key: str, slack: float,
                    hit: Optional[_Window]) -> Optional[_Window]:
    if hit and sig == hit.sig and since == hit.coverage_start:
        return hit
    if hit and since >= hit.coverage_start and (sig == hit.sig or (
            sig[0] == hit.sig[0] and sig[1] >= hit.sig[1] and sig[2] > hit.sig[2])):
        offset, items, tail, ordered = hit.offset, hit.rows, hit.tail, hit.ordered
        retained = hit.raw_bytes - (hit.sig[2] - offset)
        if sig != hit.sig:
            actual, offset, batch, stable = scan_jsonl(path, offset, sig[0])
            if not stable or actual != sig or batch is None:
                return None
            tail = ()
            if offset < sig[2]:
                actual, chunk, stable = _read_jsonl_from(path, offset, sig[0])
                if not stable or actual != sig or chunk is None:
                    return None
                _, _, tail = _parse_jsonl_chunk(chunk, offset)
            items = items.copy()
            for i, (at, row) in enumerate(batch):
                end = batch[i + 1][0] if i + 1 < len(batch) else offset
                if items and _timestamp(items[-1][0], key) > _timestamp(row, key):
                    ordered = False
                items.append((row, end - at))
                retained += end - at
        if ordered:
            i = 0
            while i < len(items) and _timestamp(items[i][0], key) < since:
                retained -= items[i][1]
                i += 1
            if i:
                items = items[i:]
        else:
            items = [pair for pair in items if _timestamp(pair[0], key) >= since]
            retained = sum(n for _, n in items)
    else:
        offset, items, tail, ordered = _reverse_window(path, sig[2], since, key, slack)
        retained = sum(n for _, n in items)
    tail = tuple(r for r in tail if isinstance(r, dict) and _timestamp(r, key) >= since)
    return _Window(sig, offset, since, items, tail, retained + sig[2] - offset, ordered)


def cached_rows_since(path: Path, since: float, *, ts_key: str = "t", slack: float = 3600.0) -> List[_JsonRow]:
    """滑窗返回独立列表，行及嵌套值只读。签名不稳时重试，不发布混合版本。"""
    key = (os.getpid(), os.path.abspath(path), ts_key, slack)
    retries = 0
    while retries < 3:
        with cache_flight((id(_WINDOWS), key)) as leader:
            if not leader:
                continue
            sig = file_sig(path)
            with _ROWS_CACHE_LOCK:
                hit = _WINDOWS.pop(key, None)
            if sig is None:
                return []
            try:
                win = _advance_window(path, sig, since, ts_key, slack, hit)
            except OSError:
                win = None
            if win is None or file_sig(path) != sig:
                retries += 1
                continue
            if win.raw_bytes <= _ROWS_CACHE_MAX_BYTES:
                with _ROWS_CACHE_LOCK:
                    _WINDOWS[key] = win
                    total = sum(w.raw_bytes for w in _WINDOWS.values())
                    while len(_WINDOWS) > _ROWS_CACHE_MAX or total > _ROWS_CACHE_MAX_BYTES:
                        total -= _WINDOWS.popitem(last=False)[1].raw_bytes
            return [r for r, _ in win.rows] + list(win.tail)
    return read_rows_since(path, since, ts_key=ts_key, slack=slack)


def _intern_rows(rows: List[_JsonRow]) -> _Rows:
    """对进入 _ROWS_CACHE 的字典行顶层字符串键做 sys.intern()，减少大量重复字段名对象开销（#530）。"""
    return tuple(
        {sys.intern(k) if isinstance(k, str) else k: v for k, v in r.items()}
        if isinstance(r, dict) else r
        for r in rows
    )


def _parse_jsonl_chunk(chunk: bytes, offset: int) -> Tuple[int, _Rows, _Rows]:
    """解析从字节偏移 offset 起读到的 JSONL 块，返回 (new_offset, complete_rows, tail_rows)。
    半行保护：若尾部不以 b"\\n" 结尾，new_offset 仅推进到最后一个 b"\\n" 之后，绝不越过半行；
    末尾残片仅临时解析进 tail_rows 参与本次返回，下轮追读仍从 new_offset 重读。"""
    if not chunk:
        return offset, (), ()
    last_nl = chunk.rfind(b"\n")
    if last_nl >= 0:
        new_offset = offset + last_nl + 1
        complete = _intern_rows(parse_rows(chunk[:last_nl + 1].decode("utf-8", errors="replace")))
        rem = chunk[last_nl + 1:]
    else:
        new_offset = offset
        complete = ()
        rem = chunk
    tail = _intern_rows(parse_rows(rem.decode("utf-8", errors="replace"))) if rem else ()
    return new_offset, complete, tail


def cached_rows_state(path: Path) -> Tuple[Optional[_FileSig], _Rows, _Rows, bool]:
    """JSONL 增量追读缓存唯一实现（#509/#518）：按路径与 file_sig 缓存已解析行，同 inode 尾部追加时经 seek(offset) 增量追读。
    返回 (sig, base_rows, all_rows, stable)；仅当 stable 为真时读取窗口内文件未发生并发变动，可安全缓存。
    注意：返回元组中的字典为只读共享视图，调用方绝不可原地修改。"""
    key = str(path)
    sig = file_sig(path)
    if sig is None:
        with _ROWS_CACHE_LOCK:
            _ROWS_CACHE.pop(key, None)
        return None, (), (), False
    with _ROWS_CACHE_LOCK:
        hit = _ROWS_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _ROWS_CACHE.move_to_end(key)
            return sig, hit[2], hit[3], True

    # 命中条件 2（安全尾部追加）：同 inode、size 增长、mtime_ns 非倒退且 offset 合法
    can_inc = (
        hit is not None
        and hit[0][0] == sig[0]
        and sig[2] > hit[0][2]
        and sig[1] >= hit[0][1]
        and hit[1] <= sig[2]
    )
    if can_inc:
        if TYPE_CHECKING:
            assert hit is not None
        sig_now, chunk, stable = _read_jsonl_from(path, hit[1], expect_ino=hit[0][0])
        if sig_now is None:
            with _ROWS_CACHE_LOCK:
                _ROWS_CACHE.pop(key, None)
            return None, (), (), False
        if chunk is not None:
            new_offset, comp, tail = _parse_jsonl_chunk(chunk, hit[1])
            new_base = hit[2] + comp
            new_all = new_base + tail if tail else new_base
        else:
            can_inc = False

    if not can_inc:
        sig_now, chunk, stable = _read_jsonl_from(path, 0)
        if sig_now is None or chunk is None:
            with _ROWS_CACHE_LOCK:
                _ROWS_CACHE.pop(key, None)
            return None, (), (), False
        new_offset, new_base, tail = _parse_jsonl_chunk(chunk, 0)
        new_all = new_base + tail if tail else new_base

    cacheable = stable and file_sig(path) == sig_now
    if cacheable:
        with _ROWS_CACHE_LOCK:
            if sig_now[2] > _ROWS_CACHE_MAX_BYTES:
                _ROWS_CACHE.pop(key, None)
            else:
                _ROWS_CACHE[key] = (sig_now, new_offset, new_base, new_all)
                _ROWS_CACHE.move_to_end(key)
                total_bytes = sum(v[0][2] for v in _ROWS_CACHE.values())
                while len(_ROWS_CACHE) > _ROWS_CACHE_MAX or (len(_ROWS_CACHE) > 1 and total_bytes > _ROWS_CACHE_MAX_BYTES):
                    _, evicted = _ROWS_CACHE.popitem(last=False)
                    total_bytes -= evicted[0][2]
    return sig_now, new_base, new_all, cacheable


def cached_rows(path: Path) -> _Rows:
    """按路径与 file_sig 缓存 JSONL 已解析行（线程安全、支持尾部增量追读、文件改写/替换/删除立即失效）。
    返回只读元组，调用方不得原地修改其中元素。"""
    return cached_rows_state(path)[2]


def append_rows(path: Path, rows: List[_JsonRow], keep: Optional[float] = None, t: float = 0, slack: float = 86400) -> None:
    """批量续写多行；rows 为空时直接返回。文件末尾有写到一半的半行时先补换行，半行留作坏行（读时跳过、整理时丢掉）。
    keep 不为 None 时按保留期整理（首行比保留期还早 slack 秒时去掉保留期以前的，按 t，小时累计按 h）。
    同一文件的续写与整理在进程内按路径互斥：整理是“读全文 → 修剪 → 覆盖”，不锁的话别的线程同时追加的行会丢。"""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with _lock(path):
        with open(path, "a+b") as fh:
            if fh.seek(0, os.SEEK_END) > 0:       # 上次写到一半被打断（服务被杀）留下没换行的半行：先补个换行，别把这批第一行接在它后面一起变成坏行
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    text = "\n" + text
            fh.write(text.encode("utf-8"))
        if keep is None:
            return
        with open(path, encoding="utf-8") as fh:
            r0 = parse_rows(fh.readline())
        t0 = r0[0].get("t", r0[0].get("h")) if r0 else None
        if t0 is None or t0 < t - keep - slack:
            # 逐行筛选，直接保留原行字节，避免同时驻留整月的样本对象和重编码文本。
            kept = bytearray()
            with open(path, "rb") as src:
                for line in src:
                    parsed = parse_rows(line.decode("utf-8"))
                    if parsed and parsed[0].get("t", parsed[0].get("h", 0)) >= t - keep:
                        kept.extend(line)
            write_atomic(path, kept)


def append_row(path: Path, row: _JsonRow, keep: Optional[float] = None, t: float = 0, slack: float = 86400) -> None:
    """续写一行（委托 append_rows）。"""
    append_rows(path, [row], keep=keep, t=t, slack=slack)


HOST_TRANSIENT_KEYS = (
    "fails", "since", "down", "last_ok", "ok_streak", "link_muted", "link_recovered", "disk_low",
    "work_since", "gpu_idle", "gpu_idle_jobs",
    "instance_id", "inst_since",
    "postprocess_jobs", "postprocess_exempt", "postprocess_since", "postprocess_key",
    "idle_since",
)


def last_probe_path(sd: Path, hid: str) -> Path:
    """主机探针磁盘缓存唯一路径（last_probe_<hid>.json）。"""
    return sd / f"last_probe_{re.sub(r'[^A-Za-z0-9_.-]', '_', hid)}.json"


@contextmanager
def project_state_lock(sd: Path) -> Iterator[None]:
    """项目 .labmon/state.json 与 last_probe_*.json 的叶子锁（仅作最内层锁，严禁在其内再拿 HOSTS_LOCK / PJ._reg_locked）。"""
    from .worker.osutil import file_lock
    with _lock(sd / "state.json"), file_lock(sd / "state.lock"):
        yield


def valid_probe_ts(val: object) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) and f > 0 else None


def probe_cleared_map(state: object) -> Dict[str, float]:
    raw = state.get("probe_cleared") if isinstance(state, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, float] = {}
    for k, v in raw.items():
        ts = valid_probe_ts(v)
        if ts is not None:
            out[str(k)] = ts
    return out


def clear_host_probe_cache(hid: str, *, now: float) -> int:
    """清理所有已登记项目（含已归档项目）下主机 hid 的 last_probe_<hid>.json 僵尸缓存，
    并安全重置各项目 state.json["hosts"][hid] 瞬态运行字段（保留历史统计/累计用量与其他主机状态，#1505）。
    写入 probe_cleared[hid] 代际时间戳，防止并发采集把旧缓存或旧瞬态状态盖回磁盘。返回受影响的项目数。"""
    target = str(hid or "").strip()
    if not target:
        return 0
    root = state_root() / "projects"
    if not root.is_dir():
        return 0
    ts = round(float(now), 3)
    cleaned = 0
    log = logging.getLogger(__name__)
    for proj_dir in sorted(root.iterdir()):
        if not proj_dir.is_dir():
            continue
        sd = proj_dir / "out" / ".labmon"
        if not sd.is_dir():
            continue
        try:
            with project_state_lock(sd):
                lp = last_probe_path(sd, target)
                lp_existed = lp.exists()
                if lp_existed:
                    lp.unlink(missing_ok=True)
                sf = sd / "state.json"
                sf_existed = sf.exists()
                if not lp_existed and not sf_existed:
                    continue
                if sf_existed:
                    try:
                        raw_st = json.loads(sf.read_text(encoding="utf-8"))
                    except ValueError as exc:
                        log.warning("清理项目 %s 的主机 %s 状态跳过损坏 state.json（%s）", proj_dir.name, target, type(exc).__name__)
                        if lp_existed:
                            cleaned += 1
                        continue
                else:
                    raw_st = {}
                if not isinstance(raw_st, dict):
                    if lp_existed:
                        cleaned += 1
                    continue
                hosts = raw_st.get("hosts")
                if isinstance(hosts, dict) and isinstance(hosts.get(target), dict):
                    hs = hosts[target]
                    for k in HOST_TRANSIENT_KEYS:
                        hs.pop(k, None)
                    if not hs:
                        hosts.pop(target, None)
                cleared = raw_st.setdefault("probe_cleared", {})
                if not isinstance(cleared, dict):
                    cleared = {}
                    raw_st["probe_cleared"] = cleared
                prev_ts = valid_probe_ts(cleared.get(target)) or 0.0
                cleared[target] = max(prev_ts, ts)
                save_json(sf, raw_st)
                cleaned += 1
        except OSError as exc:
            log.warning("清理项目 %s 的主机 %s 探针缓存失败（%s）", proj_dir.name, target, type(exc).__name__)
    return cleaned
