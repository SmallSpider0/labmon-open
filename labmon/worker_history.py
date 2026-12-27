"""看板侧跨主机资源与时长历史。worker 下发与托管池准入共用增量索引和水印。"""
from __future__ import annotations

import heapq
from typing import TYPE_CHECKING, Iterator

from . import store as DB
from .state import load_json, state_dir
from .store import USAGE_KEEP_S
from .worker.common import RATIO_N
from .worker.pure import base_name, normalize_hist_resets

if TYPE_CHECKING:
    _HistKey = tuple[str | None, str | None, str, str | None]
    _HistFlat = list[tuple[float, int, _HistKey]]
    _HistIndex = tuple[dict[tuple[str, _HistKey], list[tuple[float, int]]],
                       dict[tuple[str, str | None], _HistFlat], dict[str, float]]

HIST_SHARED_MAX = 300                # 转送给独立主机 hist_shared.json 的历史总条数封顶（#114）


def load_board_hist_resets(now: float | None = None) -> list[dict]:
    """读取看板本机保存的资源与时长水印副本（供独立主机 _hist_payload 透传兜底，#300）。"""
    raw = load_json(state_dir() / "hist_reset.json", {})
    rules = raw.get("rules") if isinstance(raw, dict) else []
    return normalize_hist_resets(rules, now=now)


HIST_ROW_KEYS = ("min", "ram_peak", "vram_peak", "vram_card_peak", "cores_peak", "oom")    # 用量行带了其中之一才转送（估时与资源峰值要用，#889 补 vram_card_peak）


def lane_admission(entries: dict, consumers, project: str, root: str, jobs: str) -> dict:
    """使用同一清单已采集的准入证据，避免为读接口查远端。"""
    from .worker.pure import same_list
    result: dict = {}
    for hid in consumers:
        st = (entries.get(hid) or {}).get("status") or {}
        for ln in st.get("todo") or ():
            if (ln.get("project") == project and ln.get("root") and ln.get("queue")
                    and same_list({"root": ln["root"], "jobs": ln["queue"]}, root, jobs)):
                for name, minutes in (ln.get("admission") or {}).items():
                    result[name] = max(result.get(name) or 0, minutes or 0) or None
    return result


def precheck_jobs(ctx: dict, items: list[dict], now: float) -> dict:
    """本盘已采到的成功记录用于提交预检。缺少实测时留给共享盘锁内确认。"""
    from . import config as CF
    from .worker import pure, sched
    project = ctx["project"]
    hosts = CF.active_hosts()
    homes = {CF.home_key(h) for h in hosts if h["id"] in ctx["targets"]}
    sources = {h["id"] for h in hosts if CF.home_key(h) in homes}
    rows, resets = resource_history("", {project}, now, sources=sources)
    groups = sched.hist_index(rows, resets, dur=True).admit
    observed = {}
    for item in items:
        name = item["name"]
        if pure.is_hold(name):
            continue
        job = dict(item["job"], project=project, name=name)
        minutes = pure.admit_minutes(groups, job)
        if minutes and not sched.accepts_job(ctx, job, minutes):
            raise CF.ConfigError("任务没有同时满足硬件与单格时长上限的主机，请核实 est_min 或改投其他池")
        if minutes and minutes > (job.get("est_min") or 0):
            observed[name] = minutes
    return observed


def _hist_key(r: dict) -> _HistKey:
    """独立机历史转送里的“同类”：(project, tag, base_name, gpu)，每类留最近 RATIO_N 条（#282）。"""
    return (r.get("p"), r.get("tag"), base_name(r.get("n") or ""), r.get("gpu"))


def _hist_add(idx: _HistIndex, rows: list[tuple[int, str, dict]]) -> None:
    """独立机历史转送的增量索引（store.usage_index 的 "hist"）：idx = (groups, flat, meta)。
    groups {(来源主机, 同类键): [(-t, 行 id)]} 每台每类只留最近 RATIO_N 条；flat {(来源主机, 项目): [(-t, 行 id, 同类键)]} 是该台该项目各类留下的合在一起、从新到旧排好；
    meta {"pruned": 上次按保留期淘汰的时刻}（_hist_prune）。"""
    groups, flat, _ = idx
    touched = set()
    for rid, src, r in rows:
        if not any(r.get(k) is not None for k in HIST_ROW_KEYS):
            continue
        key = (src, _hist_key(r))
        groups.setdefault(key, []).append((-(r.get("t") or 0), rid))
        touched.add(key)
    for key in touched:
        groups[key].sort()
        del groups[key][RATIO_N:]
    _hist_flat(idx, {(key[0], key[1][0]) for key in touched})


def _hist_flat(idx: _HistIndex, pairs: set[tuple[str, str | None]]) -> None:
    """按 groups 重排这几个 (来源主机, 项目) 的 flat；一类都不剩的去掉。"""
    groups, flat, _ = idx
    for src, p in pairs:
        lst = sorted((nt, rid, key[1]) for key, g in groups.items() if key[0] == src and key[1][0] == p for nt, rid in g)
        if lst:
            flat[(src, p)] = lst
        else:
            flat.pop((src, p), None)


HIST_PRUNE_S = 3600     # 转送索引按保留期淘汰过期项的间隔：表里按保留期删最旧的行不让 usage_index 重建，不淘汰的话过期的类会一直留在内存里


def _hist_prune(idx: _HistIndex, cut: float, t: float) -> None:
    """把结束时刻早于 cut（保留期外）的项从转送索引里去掉，一类都不剩的整类删掉；每 HIST_PRUNE_S 秒至多一次。"""
    groups, _, meta = idx
    if t - meta.get("pruned", 0.0) < HIST_PRUNE_S:
        return
    meta["pruned"] = t
    pairs = set()
    for key in list(groups):
        lst = groups[key]
        keep = [e for e in lst if -e[0] >= cut]
        if len(keep) != len(lst):
            pairs.add((key[0], key[1][0]))
            if keep:
                groups[key] = keep
            else:
                del groups[key]
    _hist_flat(idx, pairs)


def _hist_stream(flat: _HistFlat, src: str) -> Iterator[tuple[float, str, int, _HistKey]]:
    """归并用：给一台的 flat 每条带上来源主机，惰性地出（只走到挑够为止）。"""
    for nt, rid, key in flat:
        yield nt, src, rid, key


def _hist_pick(hid: str, target_pids: set[str], t: float, sources: set[str] | None = None) -> list[tuple[str, dict]]:
    """独立机 hid 要转送的历史行 [(来源主机, 用量行)]，从新到旧：别的主机上 target_pids 的、30 天内的，每类最近 RATIO_N 条，合计最多 HIST_SHARED_MAX 条。
    各来源的 flat 按（结束时刻从新到旧、主机名、行 id）归并着走，挑够就停，只取回被选中的那几行（store.usage_rows_by_id）；
    挑法与逐行全扫一致（一行能进某类的最近 RATIO_N 条，必在它那台的该类最近 RATIO_N 条里）。取回时行已被删（替换、修剪）就重建索引再挑一次。"""
    cut = t - USAGE_KEEP_S
    for attempt in (0, 1):
        with DB.USAGE_INDEX_LOCK:
            idx: _HistIndex | None = DB.usage_index("hist", lambda: ({}, {}, {}), _hist_add)
            if idx is None:
                return []
            _hist_prune(idx, cut, t)
            flat = idx[1]
            streams = [_hist_stream(flat[(src, p)], src) for src, p in sorted(flat, key=lambda k: (k[0], k[1] or ""))
                       if src != hid and p in target_pids and (sources is None or src in sources) and flat[(src, p)]]
            counts: dict[tuple, int] = {}
            chosen = []
            for nt, src, rid, key in heapq.merge(*streams):
                if -nt < cut:
                    break
                if counts.get(key, 0) >= RATIO_N:
                    continue
                counts[key] = counts.get(key, 0) + 1
                chosen.append((nt, src, rid))
                if len(chosen) >= HIST_SHARED_MAX:
                    break
        got = DB.usage_rows_by_id(rid for _, _, rid in chosen)
        if all(rid in got and -(got[rid][1].get("t") or 0) == nt for nt, _, rid in chosen):
            return [got[rid] for _, _, rid in chosen]
        DB.usage_index_drop("hist")
        if attempt:
            return [got[rid] for _, _, rid in chosen if rid in got]
    return []


def resource_history(hid: str, target_pids: set[str], t: float, *, sources: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """跨机历史与重置水印，供 worker 下发与 Colab 拼卡估算共用。"""
    resets = [r for r in load_board_hist_resets(now=t) if r.get("project") in target_pids]
    picked = _hist_pick(hid, target_pids, t, sources)
    rows = []
    for src_hid, r in picked:
        row = {
            "host": src_hid, "t0": r["s"], "t1": r["t"], "project": r["p"], "name": r["n"],
            "min": r.get("min"), "est_min": r.get("est_min"), "tag": r.get("tag"),
            "gpu": r.get("gpu"), "conc": r.get("conc"), "ram_peak": r.get("ram_peak"),
            "vram_peak": r.get("vram_peak"), "vram_card_peak": r.get("vram_card_peak"), "cores_peak": r.get("cores_peak"),
            "give": r.get("give"), "oom": r.get("oom"), "rc": r.get("rc"),
            "kind": r.get("kind") or "queue", "gpus": r.get("g") or [],
        }
        if r.get("ngpu") is not None:
            row["ngpu"] = r["ngpu"]
        if r.get("est") is not None:
            row["est"] = r["est"]
        if r.get("cpus") is not None:
            row["cpus"] = r["cpus"]
        for k in ("v_back", "v_tail"):         # GPU 段（#582）：独立主机的 vram_tail_ok 按 v_back 判同类能不能让出显存
            if r.get(k) is not None:
                row[k] = r[k]
        if r.get("root"):
            row["root"] = r["root"]
        if r.get("queue"):
            row["queue"] = r["queue"]
        if r.get("st") == "stop":
            row["requeued"] = True
        rows.append(row)
    rows.sort(key=lambda x: (x.get("t1") or 0, x.get("host") or "", x.get("name") or ""))
    return rows, resets
