"""远端单文件脚本组装。脚本与 AMD 解析器必须来自同一来源。"""
from __future__ import annotations

import pkgutil
from typing import Callable

_MARK = "_amd = None  # 单文件注入点"


def _local(name: str) -> str:
    data = pkgutil.get_data("labmon", name)
    if data is None:
        raise FileNotFoundError(name)
    return data.decode("utf-8")


def standalone(name: str, read: Callable[[str], str] = _local, *, script: str | None = None) -> str:
    src = read(name) if script is None else script
    if _MARK not in src:
        return src  # 已提交的旧版探针自带全部依赖。
    parser = read("worker/amd.py")
    inline = "import types\n_amd = types.ModuleType('amd')\nexec(%r, vars(_amd))" % parser
    return src.replace(_MARK, inline, 1)
