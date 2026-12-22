"""看板计划投影入口。只对同盘快照选版，保留原探针与 worker 状态。"""
from . import caps
from .worker import plan_view as protocol


def by_host(entries: dict) -> dict:
    states = {h: e["status"] for h, e in entries.items() if isinstance(e.get("status"), dict)
              and not e.get("_plan_selected")}
    if not states:
        return entries
    homes = {h: caps.shared_home_of_entry(entries[h]) for h in states}
    offline = {h for h in states if entries[h].get("worker_up") is False
               or any(entries[h].get(k) for k in ("stale", "error", "returned", "stopped", "lan_off"))}
    out = dict(entries)
    for h, st in protocol.project(states, homes, offline).items():
        view = {k: v for k, v in st.items() if k not in ("plan_peers", "plan_index")}
        out[h] = dict(entries[h], status=view, _plan_selected=True)
    return out


def hosts(entries: list) -> list:
    projected = by_host({e["id"]: e for e in entries if e.get("id")})
    return [projected.get(e.get("id"), e) for e in entries]


def version(st: dict) -> str | None:
    """页面只用不透明版本，旧状态和未知格式均不透传原始标识。"""
    meta = st.get("plan_meta") or {}
    if meta.get("plan_version"):
        return protocol.digest([meta.get("component_id"), meta["plan_version"]])
    return None
