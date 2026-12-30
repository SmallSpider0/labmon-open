"""远端单文件脚本组装。脚本与 AMD 解析器必须来自同一来源。"""
from __future__ import annotations

from typing import Callable

from .labmon_agent import _inline_amd, _package_source


def standalone(name: str, read: Callable[[str], str] = _package_source, *, script: str | None = None) -> str:
    src = read(name) if script is None else script
    return _inline_amd(src, read)
