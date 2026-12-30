"""临时机和用量接口共用的输入校验。"""
from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Literal, overload


HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class EphemeralError(Exception):
    """临时主机上报校验或状态异常，带 HTTP 状态码。"""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


if TYPE_CHECKING:
    @overload
    def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: Literal[False]) -> float: ...

    @overload
    def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None: ...


def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None:
    if val is None:
        if allow_none:
            return None
        raise EphemeralError(400, f"缺少 {label}")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise EphemeralError(400, f"{label} 须为数字")
    x = float(val)
    if not math.isfinite(x):
        raise EphemeralError(400, f"{label} 须为有限数字")
    if lo is not None and x < lo:
        raise EphemeralError(400, f"{label} 不能小于 {lo}")
    if hi is not None and x > hi:
        raise EphemeralError(400, f"{label} 不能大于 {hi}")
    return x


def _fnum(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None


def _single_line(raw: str, label: str) -> str:
    if "\x00" in raw or any(0xD800 <= ord(c) <= 0xDFFF for c in raw):
        raise EphemeralError(400, f"{label} 含非法字符")
    text = " ".join(raw.replace("\r", "\n").splitlines()).strip()
    return "".join(c for c in text if ord(c) >= 32)


if TYPE_CHECKING:
    @overload
    def _clean_text(raw: object, label: str, limit: int, *, required: Literal[True], truncate: bool = False) -> str: ...

    @overload
    def _clean_text(raw: object, label: str, limit: int, *, required: bool = False, truncate: bool = False) -> str | None: ...


def _clean_text(raw: object, label: str, limit: int, *, required: bool = False, truncate: bool = False) -> str | None:
    if raw is None:
        if required:
            raise EphemeralError(400, f"缺少 {label}")
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{label} 须为字符串")
    text = _single_line(raw, label)
    if required and not text:
        raise EphemeralError(400, f"{label} 不能为空")
    if len(text) > limit:
        if truncate:
            return text[:limit]
        raise EphemeralError(400, f"{label} 长度不能超过 {limit} 字符")
    return text or None
