"""临时机和用量接口共用的输入校验。"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Literal, overload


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
