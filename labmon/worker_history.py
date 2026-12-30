"""看板侧跨主机资源与时长历史。worker 下发与托管池准入共用增量索引和水印。"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from functools import lru_cache
import heapq
from typing import TYPE_CHECKING, Iterable, Iterator

from . import store as DB
from .state import load_json, state_dir
from .store import USAGE_KEEP_S
from .worker.common import RATIO_N
from .worker.pure import RUNTIME_FIELDS, base_name, normalize_hist_resets

if TYPE_CHECKING:
    _HistKey = tuple[str | None, str | None, str, str | None]
    _HistFlat = list[tuple[float, int, _HistKey]]
    _HistPair = tuple[str, str | None]
    _HistBucket = dict[_HistKey, list[tuple[float, int]]]
    _HistIndex = tuple[dict[_HistPair, _HistBucket], dict[_HistPair, _HistFlat], dict[str, float]]

HIST_SHARED_MAX = 300                # 转送给独立主机 hist_shared.json 的历史总条数封顶（#114）


def load_board_hist_resets(now: float | None = None) -> list[dict]:
    """读取看板本机保存的资源与时长水印副本（供独立主机 _hist_payload 透传兜底，#300）。"""
    raw = load_json(state_dir() / "hist_reset.json", {})
    rules = raw.get("rules") if isinstance(raw, dict) else []
    return normalize_hist_resets(rules, now=now)


HIST_ROW_KEYS = ("overrun_triggered", "timeout_kind", "min", "ram_peak", "vram_peak", "vram_card_peak", "cores_peak", "oom")    # 用量行带了其中之一才转送（估时与资源峰值要用，#889 补 vram_card_peak）


def lane_limit_waits(st: dict, project: str, root: str, jobs: str) -> Iterator[dict]:
    from .worker.pure import CANARY_WAIT, same_list
    for w in st.get("waiting") or ():
        if (w.get("project") == project and w.get("code") in (CANARY_WAIT, "job_too_long") and w.get("root") and w.get("queue")
                and same_list({"root": w["root"], "jobs": w["queue"]}, root, jobs)):
            yield w


def lane_admission(entries: dict, consumers, project: str, root: str, jobs: str, *, overruns: dict | None = None, canaries: dict | None = None, migrations: dict | None = None, joint: str | None = None) -> dict:
    """使用同一清单已采集的准入证据，避免为读接口查远端。"""
    from .worker.pure import same_list
    result: dict = {}
    for hid in consumers:
        st = (entries.get(hid) or {}).get("status") or {}
        if canaries is not None:
            for w in lane_limit_waits(st, project, root, jobs):
                canaries.setdefault(w["name"], {})[hid] = w
        for ln in st.get("todo") or ():
            if (ln.get("project") == project and ln.get("root") and ln.get("queue")
                    and same_list({"root": ln["root"], "jobs": ln["queue"]}, root, jobs)):
                if migrations is not None and joint and ln.get("joint") == joint:
                    migrations.update(ln.get("migrations") or {})
                if overruns is not None:
                    for name, minutes in (ln.get("admit_overrun_min") or {}).items():
                        overruns[name] = max(overruns.get(name, 0), minutes)
                        result[name] = max(result.get(name) or 0, minutes)
                for name, minutes in (ln.get("admission") or {}).items():
                    result[name] = max(result.get(name) or 0, minutes or 0) or None
    return result


_hist_base_name = lru_cache(maxsize=4096)(base_name)


def _hist_key(r: dict) -> _HistKey:
    """独立机历史转送里的“同类”：(project, tag, base_name, gpu)，每类留最近 RATIO_N 条（#282）。"""
    return (r.get("p"), r.get("tag"), _hist_base_name(r.get("n") or ""), r.get("gpu"))


def _hist_add(idx: _HistIndex, rows: list[tuple[int, str, dict]]) -> None:
    """按（来源主机，项目）分桶，每类留最近 RATIO_N 条，批末只重排有变化的桶。"""
    buckets, _, _ = idx
    touched: dict[_HistPair, set[_HistKey]] = {}
    for rid, src, r in rows:
        for field in HIST_ROW_KEYS:
            if r.get(field) is not None:
                break
        else:
            continue
        key = _hist_key(r)
        pair = (src, key[0])
        buckets.setdefault(pair, {}).setdefault(key, []).append((-(r.get("t") or 0), rid))
        touched.setdefault(pair, set()).add(key)
    for pair, keys in touched.items():
        for key in keys:
            group = buckets[pair][key]
            group.sort()
            del group[RATIO_N:]
    _hist_flat(idx, touched)


def _hist_flat(idx: _HistIndex, pairs: Iterable[_HistPair]) -> None:
    """按结束时刻倒序、行 id 升序合并桶内各类，空桶连同排序结果一起移除。"""
    buckets, flat, _ = idx
    for pair in pairs:
        bucket = buckets[pair]
        if bucket:
            flat[pair] = sorted((nt, rid, key) for key, group in bucket.items() for nt, rid in group)
        else:
            del buckets[pair]
            flat.pop(pair, None)


HIST_PRUNE_S = 3600     # 转送索引按保留期淘汰过期项的间隔：表里按保留期删最旧的行不让 usage_index 重建，不淘汰的话过期的类会一直留在内存里


def _hist_prune(idx: _HistIndex, cut: float, t: float) -> None:
    """把结束时刻早于 cut（保留期外）的项从转送索引里去掉，一类都不剩的整类删掉；每 HIST_PRUNE_S 秒至多一次。"""
    buckets, _, meta = idx
    if t - meta.get("pruned", 0.0) < HIST_PRUNE_S:
        return
    meta["pruned"] = t
    pairs = set()
    for pair, bucket in buckets.items():
        for key, group in list(bucket.items()):
            keep = [e for e in group if -e[0] >= cut]
            if len(keep) != len(group):
                pairs.add(pair)
                if keep:
                    bucket[key] = keep
                else:
                    del bucket[key]
    if pairs:
        meta["pruned_cut"] = cut
    _hist_flat(idx, pairs)


def _hist_stream(flat: _HistFlat, src: str) -> Iterator[tuple[float, str, int, _HistKey]]:
    """归并用：给一台的 flat 每条带上来源主机，惰性地出（只走到挑够为止）。"""
    for nt, rid, key in flat:
        yield nt, src, rid, key


# 同一目标只保留最近一次选择。窗口前移到最早一行的结束时刻（含）前，入选集合不变。
_PICKS: OrderedDict[tuple, tuple[tuple, float, float, list[tuple[str, dict]]]] = OrderedDict()


def _hist_pick(hid: str, target_pids: set[str], t: float) -> list[tuple[str, dict]]:
    key = hid, frozenset(target_pids)
    ver = DB.usage_sig(), HIST_SHARED_MAX, RATIO_N, USAGE_KEEP_S
    cut = t - USAGE_KEEP_S
    with DB.USAGE_INDEX_LOCK:
        hit = _PICKS.get(key)
        if hit and hit[0] == ver and hit[1] <= cut <= hit[2]:
            _PICKS.move_to_end(key)
        else:
            hit = None
    if hit:
        picked = hit[3]
    else:
        picked = _pick_rows(hid, target_pids, t)
        if DB.usage_sig() == ver[0]:
            last = (picked[-1][1].get("t") or 0) if picked else float("inf")
            with DB.USAGE_INDEX_LOCK:
                _PICKS[key] = ver, cut, last, picked
                _PICKS.move_to_end(key)
                while len(_PICKS) > 64:
                    _PICKS.popitem(last=False)
    # usage 是 JSON，只有容器字段需要深拷贝。
    return [(src, {k: deepcopy(v) if isinstance(v, (dict, list)) else v for k, v in row.items()})
            for src, row in picked]


def _pick_rows(hid: str, target_pids: set[str], t: float) -> list[tuple[str, dict]]:
    """独立机 hid 要转送的历史行 [(来源主机, 用量行)]，从新到旧：别的主机上 target_pids 的、30 天内的，每类最近 RATIO_N 条，合计最多 HIST_SHARED_MAX 条。
    各来源的 flat 按（结束时刻从新到旧、主机名、行 id）归并着走，挑够就停，只取回被选中的那几行（store.usage_rows_by_id）；
    挑法与逐行全扫一致（一行能进某类的最近 RATIO_N 条，必在它那台的该类最近 RATIO_N 条里）。取回时行已被删（替换、修剪）就重建索引再挑一次。"""
    cut = t - USAGE_KEEP_S
    for attempt in (0, 1):
        with DB.USAGE_INDEX_LOCK:
            idx: _HistIndex | None = DB.usage_index("hist", lambda: ({}, {}, {}), _hist_add, any_keys=HIST_ROW_KEYS)
            if idx is None:
                return []
            if cut < idx[2].get("pruned_cut", cut):  # 回放旧快照时，前一次裁掉的类可能重新落入窗口
                DB.usage_index_drop("hist")
                idx = DB.usage_index("hist", lambda: ({}, {}, {}), _hist_add, any_keys=HIST_ROW_KEYS)
                if idx is None:
                    return []
            _hist_prune(idx, cut, t)
            flat = idx[1]
            streams = [_hist_stream(flat[(src, p)], src) for src, p in sorted(flat, key=lambda k: (k[0], k[1] or ""))
                       if src != hid and p in target_pids and flat[(src, p)]]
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
        if not chosen:
            return []
        got = DB.usage_rows_by_id(rid for _, _, rid in chosen)
        if all(rid in got and -(got[rid][1].get("t") or 0) == nt for nt, _, rid in chosen):
            return [got[rid] for _, _, rid in chosen]
        DB.usage_index_drop("hist")
        if attempt:
            return [got[rid] for _, _, rid in chosen if rid in got]
    return []


def resource_history(hid: str, target_pids: set[str], t: float) -> tuple[list[dict], list[dict]]:
    """跨机历史与重置水印，供 worker 下发与 Colab 拼卡估算共用。"""
    resets = [r for r in load_board_hist_resets(now=t) if r.get("project") in target_pids]
    picked = _hist_pick(hid, target_pids, t)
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
        scope = ("pool", "shared", "fair_id", "attempt_id") if r.get("pool") or r.get("shared") else ()
        for k in ("ngpu", "est", "cpus", "fair_owner", *scope, "stop_reason", "attempt", "v_back", "v_tail", *RUNTIME_FIELDS):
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
