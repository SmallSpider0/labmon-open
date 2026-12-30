"""客户端与看板共用的终端展示、主机列表筛选。"""
from __future__ import annotations

import unicodedata
from typing import Any, Callable, Iterable, Mapping, Sequence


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


def task_names(js: list[str], *, unit: str = "格", show_count: bool = False) -> str:
    names = "、".join(js[:3])
    if len(js) > 3:
        return f"{names} 等 {len(js)} {unit}"
    return f"{names} 共 {len(js)} {unit}" if show_count and len(js) > 1 else names


def task_lease_message(names: list[str], risk: dict, fmt_time: Callable[[float], str]) -> str:
    """提单、项目页及通知共用。多条只举前三个名字，时长与时刻以首条为例。"""
    who = task_names(names, unit="项", show_count=True)
    boundary = "强续窗口" if risk["force"] else "平台到期"
    edge = f"{fmt_time(risk['cutoff_ts'])} {boundary}"
    if risk["multiple"]:
        edge = f"候选机最晚 {edge}"
    if risk["kind"] == "unknown":
        return f"{who} 已运行至少 24 小时，结束时间未知。{edge}，请核查最新断点。"
    if risk["kind"] == "long":
        need = f"预计需 {risk['duration_s'] / 3600:g} 小时，" if len(names) == 1 else ""
        return f"{who} {need}超过单期上限 {risk['limit_s'] / 3600:g} 小时（{edge}）。请拆分任务或确认能从断点续跑。"
    when = f"预计 {fmt_time(risk['eta_ts'])} 结束，" if len(names) == 1 else ""
    action = "在跑任务可能中断，请尽快保存断点" if risk["running"] else "排队任务本期预计跑不完，请调整安排"
    return f"{who} {when}{edge}。{action}。"


def queue_add_message(host: str, jobs: str, added: list[str], before: str | None) -> str:
    pos = f"（插在 {before} 前）" if before else ""
    return f"向 {host} 的 {jobs} 追加 {len(added)} 条任务{pos}：{'、'.join(added[:5])}" + (f" 等 {len(added)} 条" if len(added) > 5 else "")


def queue_warnings(groups: dict[str, list[dict]], fmt_time: Callable[[float], str]) -> list[dict]:
    return [{"kind": kind, "count": len(rows), "tasks": rows,
             "message": task_lease_message([row["name"] for row in rows], rows[0], fmt_time)}
            for kind, rows in groups.items()]


def queue_add_summary(parts: list[dict], fields: dict, fmt_time: Callable[[float], str]) -> dict:
    """沿用末次回执里的清单总数，按提交顺序合并本次新增、租期提醒和 Colab 回执。"""
    if len(parts) == 1:
        return parts[0]
    result = parts[-1].copy()
    added = result["added"] = [name for part in parts for name in part["added"]]
    for key in ("job_ids", "target_blocks"):
        if any(key in part for part in parts):
            result[key] = {name: value for part in parts for name, value in part.get(key, {}).items()}
    groups: dict[str, list[dict]] = {}
    for part in parts:
        for warning in part.get("warnings", []):
            groups.setdefault(warning["kind"], []).extend(warning["tasks"])
    if groups:
        result["warnings"] = queue_warnings(groups, fmt_time)
    host, jobs = result.get("host", fields["host"]), result.get("jobs", fields["jobs"])
    before = result.get("before", fields.get("before"))
    msg = queue_add_message(host, jobs, added, before)
    # 第一行是单块摘要，后面是服务端给出的逐任务提示。
    outputs = [part.get("out", "").partition("\n") for part in parts]
    first = queue_add_message(host, jobs, parts[0]["added"], before)
    title = outputs[0][0]
    prefix = title.removesuffix(first) if title.endswith(first) else "[labmon] "
    result["out"] = f"{prefix}{msg}\n" + "".join(tail for _, _, tail in outputs)
    return result
