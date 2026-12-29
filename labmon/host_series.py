"""看板主机曲线。常规主机按 UTC 日追加，临时主机与 Colab 共用单文件。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from itertools import groupby
import math
import os
from pathlib import Path
import re
from typing import Generator, Iterator

from . import state as S
from .worker.osutil import file_lock

_PART = re.compile(r"[0-9]{8}(?:-[0-9]{2})?\.jsonl")


def _paths(base: Path, hid: str) -> tuple[Path, Path]:
    if not isinstance(hid, str) or not re.fullmatch(r"\w[\w.-]*", hid) or hid.endswith("."):
        raise ValueError("主机标识无效")
    root, old = base / hid, base / f"{hid}.jsonl"
    if base.is_symlink() or root.is_symlink() or old.is_symlink():
        raise ValueError("曲线路径不能是符号链接")
    return root, old


@contextmanager
def _guard(root: Path):
    lock = root.parent / f".{root.name}.lock"
    with S._lock(lock), file_lock(lock):
        yield


@lru_cache(maxsize=512)
def _bounds(name: str) -> tuple[int, int] | None:
    if not _PART.fullmatch(name):
        return None
    hourly = "-" in name
    try:
        dt = datetime.strptime(name[:-6], "%Y%m%d-%H" if hourly else "%Y%m%d")
    except ValueError:
        return None
    if dt.strftime("%Y%m%d-%H" if hourly else "%Y%m%d") != name[:-6]:
        return None
    start = int(dt.replace(tzinfo=timezone.utc).timestamp())
    return start, start + (3600 if hourly else 86400)


def _parts(root: Path) -> Iterator[tuple[Path, int, int]]:
    if root.is_dir() and not root.is_symlink():
        with os.scandir(root) as entries:
            for item in sorted(entries, key=lambda e: e.name):
                span = _bounds(item.name)
                if span and item.is_file(follow_symlinks=False):
                    yield Path(item.path), *span


def _sources(root: Path) -> Iterator[Path]:
    # 外部恢复可能同时带来单文件和独立分片。旧样本单独发布，避免覆盖同日分片。
    frozen = root / ".legacy"
    if frozen.is_dir() and not frozen.is_symlink():
        yield frozen
    yield root


def _version(path: Path) -> list[int]:
    """严格取签名，按落盘 JSON 数组的形式比对。"""
    sig = S.file_sig(path, strict=True)
    assert sig is not None
    return list(sig)


def _published(root: Path, old: Path) -> Path | None:
    sig = _version(old)
    for src in _sources(root):
        marker = src / ".published"
        if S.load_json_strict(marker, None) == sig:
            return marker
    return None


def _files(root: Path, old: Path, since: float) -> Iterator[Path]:
    # 旧文件兼容在所有节点迁移后可删。发布标记和分片同目录切换，清理前不双读。
    if old.is_file() and not _published(root, old):
        yield old
    for src in _sources(root):
        for path, _, end in _parts(src):
            if end > since:
                yield path


def _has_series(root: Path, old: Path) -> bool:
    return root.is_dir() or old.is_file()


def series_signature(base_dir: Path, hid: str) -> tuple:
    """包含文件名和各自签名，原地追加不会改变目录时间。非法请求不创建锁文件。"""
    try:
        root, old = _paths(base_dir, hid)
        if not _has_series(root, old):
            return ()
        with _guard(root):
            legacy = ((old.name, S.file_sig(old)),) if old.is_file() else ()
            return legacy + tuple((str(p.relative_to(root)), S.file_sig(p)) for src in _sources(root) for p, _, _ in _parts(src))
    except (ValueError, OSError):
        return ()


def iter_window(base_dir: Path, hid: str, since: float) -> Generator[dict, None, None]:
    """月窗逐行消费，读锁覆盖整个版本，避免切换时重复或漏读。"""
    root, old = _paths(base_dir, hid)
    if not _has_series(root, old):
        return
    with _guard(root):
        for path in _files(root, old, since):
            for row in S.iter_rows(path):
                if isinstance(row, dict) and S._timestamp(row, "t") >= since:
                    yield row


def read_window(base_dir: Path, hid: str, since: float, *, slack: float = 3600,
                sharded: bool = True) -> list[dict]:
    root, old = _paths(base_dir, hid)
    if not _has_series(root, old):
        return []
    with _guard(root):
        paths = _files(root, old, since) if sharded else (old,)
        # 单日内可能因时钟回拨跨块乱序，最多补读边界日，之前的日分片不打开。
        return [row for p in paths for row in S.cached_rows_since(p, since, slack=slack if p == old else 86400)]


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y%m%d.jsonl")


def _samples(path: Path) -> Iterator[tuple[float, bytes]]:
    """迁移和裁剪必须透传读错误，避免将读取失败误判为空文件。"""
    with path.open("rb") as src:
        for line in src:
            for row in S.parse_rows(line.decode("utf-8", errors="replace")):
                if isinstance(row, dict) and math.isfinite(t := S._timestamp(row, "t", math.nan)):
                    yield t, line if line.endswith(b"\n") else line + b"\n"


def _migrate(root: Path, old: Path) -> None:
    if not old.is_file():
        return
    if marker := _published(root, old):
        old.unlink()
        marker.unlink()
        return
    destination = root / ".legacy" if root.exists() else root
    if destination.exists() or destination.is_symlink():
        raise ValueError("曲线迁移目标已存在")
    stage = root.parent / f".{root.name}.migrate"
    if stage.is_symlink():
        raise ValueError("迁移目录无效")
    stage.mkdir(exist_ok=True)
    for p, _, _ in _parts(stage):
        p.unlink()
    expected: dict[str, int] = {}
    sig = _version(old)
    for name, samples in groupby(_samples(old), key=lambda pair: _day(pair[0])):
        target = stage / name
        if target.is_symlink():
            raise ValueError("迁移分片路径无效")
        with target.open("ab") as out:
            for _, line in samples:
                out.write(line)
                expected[name] = expected.get(name, 0) + 1
    for name, count in expected.items():
        actual = sum(1 for t, _ in _samples(stage / name) if _day(t) == name)
        if actual != count:
            raise OSError("主机曲线迁移校验失败")
    if sig != _version(old):
        raise OSError("迁移期间原文件变化")
    S.save_json(stage / ".published", sig)
    os.replace(stage, destination)
    old.unlink()
    (destination / ".published").unlink()


def _prune(root: Path, cutoff: float, slack: float) -> None:
    # 向下取整，最多多留一小时。仅边界分片按小时原子裁剪。
    unit = min(3600, slack)
    edge = math.floor(cutoff / unit) * unit if unit > 0 else cutoff
    marker = root / ".cutoff"
    for path, start, end in _parts(root):
        if end <= edge:
            path.unlink()
        elif start < edge:
            version = {"edge": edge, "name": path.name, "sig": _version(path)}
            if S.cached_json(marker) == version:
                continue
            kept = b"".join(line for t, line in _samples(path) if t >= edge)
            if not kept:
                path.unlink()
            else:
                if len(kept) != path.stat().st_size:
                    S.write_atomic(path, kept)
                    version["sig"] = _version(path)
                S.save_json(marker, version)


def append_sample(base_dir: Path, hid: str, row: dict, keep_s: float, now_t: float,
                  slack: float = 3600, *, sharded: bool = True) -> None:
    root, old = _paths(base_dir, hid)
    with _guard(root):
        if not sharded:
            S.append_row(old, row, keep_s, now_t, slack)
            return
        _migrate(root, old)
        path = root / _day(row["t"])
        if path.is_symlink():
            raise ValueError("分片路径无效")
        S.append_row(path, row)
        for src in _sources(root):
            _prune(src, now_t - keep_s, slack)


def remove_series(base_dir: Path, hid: str, *, sharded: bool = True) -> None:
    root, old = _paths(base_dir, hid)
    if not _has_series(root, old):
        return
    with _guard(root):
        if old.is_file():
            old.unlink()
        if sharded:
            stage = root.parent / f".{root.name}.migrate"
            for src in (*_sources(root), stage):
                if not src.is_dir() or src.is_symlink():
                    continue
                for path, _, _ in _parts(src):
                    path.unlink()
                for name in (".published", ".cutoff"):
                    (src / name).unlink(missing_ok=True)
                if not any(src.iterdir()):
                    src.rmdir()
