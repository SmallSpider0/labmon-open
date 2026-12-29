"""客户端与看板共用的终端展示、主机列表筛选。"""
from __future__ import annotations

import unicodedata
from typing import Any, Iterable, Mapping, Sequence


def disp_width(s: str) -> int:
    """计算终端等宽显示宽度（全角/宽字符按 2 计，唯一实现）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def pad_cell(s: str, width: int) -> str:
    """按终端显示宽度右补空格（唯一实现）。"""
    return s + (" " * max(0, width - disp_width(s)))


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, indent: str = "  ") -> list[str]:
    """统一终端中文宽字符对齐表格渲染（`labmon host list` 与 `labmon colab pools` 共用）。"""
    widths = [disp_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], disp_width(cell))

    def _fmt(cols: Sequence[str]) -> str:
        return indent + " | ".join(
            pad_cell(cols[i], widths[i]) if i < len(cols) - 1 else cols[i]
            for i in range(len(cols))
        ).rstrip()

    sep = indent + "-+-".join("-" * w for w in widths)
    return [_fmt(headers), sep, *(_fmt(r) for r in rows)]


def _as_mapping(val: object) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _nonneg_int_or_zero(val: object) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def is_colab_pool_available(pool: Mapping[str, Any]) -> bool:
    """判断一条 Colab 池记录是否属于已接入/可用的池（唯一实现）：
    - 合法 pool_id 须为 `colab:<账号>`；
    - 服务端为全新账号合成的未落盘虚拟默认池（virtual=True）若无供给端配置/在线、无余额、无队列、无租约且非共享，则不计入可用池；
    - 已持久化池（virtual=False 或旧版未带 virtual 字段）一律视为可用池。"""
    if not isinstance(pool, Mapping):
        return False
    pid = pool.get("pool_id")
    if not isinstance(pid, str) or not pid.startswith("colab:") or len(pid) <= 6:
        return False
    if pool.get("virtual") is not True:
        return True
    if pool.get("shared") or pool.get("is_owner") is False or str(pool.get("role") or "").lower() == "member":
        return True
    hsum = _as_mapping(pool.get("host_summary"))
    pinfo = _as_mapping(hsum.get("provider_info"))
    if (
        hsum.get("provider_online")
        or pool.get("provider_online")
        or pinfo.get("online")
        or pinfo.get("configured")
        or _nonneg_int_or_zero(hsum.get("warm_cards_count")) > 0
        or _nonneg_int_or_zero(hsum.get("active_cards_count")) > 0
    ):
        return True
    pstate = _as_mapping(pool.get("provider_state"))
    if pstate.get("balance") is not None or pstate.get("updated") or pool.get("balance") is not None:
        return True
    if _nonneg_int_or_zero(pool.get("queues_count")) > 0 or _nonneg_int_or_zero(pool.get("active_leases")) > 0:
        return True
    jc = _as_mapping(pool.get("job_counts"))
    return any(_nonneg_int_or_zero(v) > 0 for v in jc.values())


def filter_available_colab_pools(
    pools: Iterable[object],
    *,
    include_uninitialized: bool = False,
) -> list[dict[str, Any]]:
    """筛选合法且可用的 Colab 池列表（唯一实现；`include_uninitialized=True` 时保留未接入虚拟默认池）。"""
    out: list[dict[str, Any]] = []
    for p in pools:
        if not isinstance(p, Mapping):
            continue
        pid = p.get("pool_id")
        if not isinstance(pid, str) or not pid.startswith("colab:") or len(pid) <= 6:
            continue
        if include_uninitialized or is_colab_pool_available(p):
            out.append(dict(p))
    return out
