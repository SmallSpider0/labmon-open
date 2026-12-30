"""按已解析的访问范围裁剪快照，归集可见项目、人员与账号。"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass
class Access:
    """普通用户能看、能动的：projects 他是主人的项目（含已归档的），allowed 主机清单里列着他的主机，hosts 是页面上给他看的主机（allowed 加上他的项目有车道的）。"""
    projects: set
    allowed: set
    hosts: set
    hidden: set[str] = field(default_factory=set)  # 旧车道、本人登记和项目事件也不能恢复的主机


# 本人持有服务器的字段白名单（#211、#224）：剥离 lease_cut、using、reserve、known_hosts 等平台/借用内部字段
SELF_FLEET_KEYS = ("id", "platform_fault", "platform_stopped", "holder", "job", "label", "ssh", "port", "pool", "public", "mine",
                   "last", "error", "down", "fails", "since", "started",
                   "lease_end", "last_job", "state", "lw",
                   "strip", "h0", "idle_h", "s7", "s30", "guard", "manage")
SELF_BORROW_KEYS = ("since", "until", "returning", "returned", "by")


VIEW_DONE_MAX = 20          # 视图层每台主机最多下发最近 20 条已完成记录（覆盖首页 10 条与主机页 15 条，不改落盘快照，#518）


def _clean_with(items: list | None, own_names: set[str]) -> list:
    """脱敏 with_gpu / with_host 列表：保留本人任务名与系统固定文案，其余（他人任务名）统一替换为「他人任务」并保序去重。"""
    out: list = []
    for x in items or []:
        if not isinstance(x, str):
            continue
        if x in own_names or x == "GPU 保活" or x.startswith(("labmon 之外", "外部（")):
            v = x
        else:
            v = "他人任务"
        if v not in out:
            out.append(v)
    return out


def _norm_prog_num(v: int | float) -> int | float:
    """规范化进度纯数值：整数保持 int，有限小数保留合理精度，绝不透出字符串或布尔。"""
    if type(v) is int:
        return v
    fv = float(v)
    return int(fv) if fv.is_integer() else round(fv, 4)


def _clean_done_row(r: dict, own_names: set[str]) -> dict:
    """本人项目已完成任务保留全量字段，仅清洗 with_gpu / with_host 中的他人任务名。"""
    if "with_gpu" not in r and "with_host" not in r:
        return r
    nr = dict(r)
    if "with_gpu" in r:
        nr["with_gpu"] = _clean_with(r.get("with_gpu"), own_names)
    if "with_host" in r:
        nr["with_host"] = _clean_with(r.get("with_host"), own_names)
    return nr


def _clean_after(after: list | None, own: set) -> list:
    """脱敏推演 after 列表（[[项目, 任务]]）：非本人前置任务替换为 [None, '他人任务'] 并保序去重，
    供 _clean_host（status.plan.lanes[].jobs[].after）与 clean_occ（本人 occ[].after）共用（#442）。"""
    out: list = []
    for item in after or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            v = [item[0], item[1]] if item[0] in own else [None, "他人任务"]
            if item[0] in own and len(item) > 2 and item[2] == "any":
                v.append("any")
        elif isinstance(item, str):
            p = item.split("/", 1)[0] if "/" in item else None
            v = item if p in own else [None, "他人任务"]
        else:
            continue
        if v not in out:
            out.append(v)
    return out


def _barriers(rows):
    return {(w.get("project"), w.get("name")): w for w in rows
            if isinstance(w.get("pos"), dict) and w["pos"].get("barrier")}


def _clean_host_borrow(b: dict, own: set, *, admin: bool = False) -> dict:
    """裁剪快照主机项上的 borrow：管理员在可见主机上保留完整借用上下文（away / back / for / late）；
    普通用户剔除 away、脱敏 back 进程明细，for/late 仅留本人项目。"""
    if admin:
        return dict(b)
    out = {k: b[k] for k in (*SELF_BORROW_KEYS, "holder", "light", "swap", "until_bad", "for", "cutoff", "why",
                             "now", "back", "back_since", "tight", "overdue", "keep", "other", "late", "late_do", "late_say") if k in b}
    if isinstance(out.get("for"), list):
        kept = [p for p in out["for"] if p in own]
        if kept:
            out["for"] = kept
        else:
            out.pop("for", None)
    if isinstance(out.get("late"), list):
        out["late"] = [w for w in out["late"] if isinstance(w, dict) and w.get("project") in own]
    if isinstance(out.get("back"), list) and out["back"]:
        out["back"] = ["对方正在使用"]
    return out


def _trim_done(rows: list[dict]) -> list[dict]:
    """截留最近 VIEW_DONE_MAX 条已完成记录，不原地修改入参列表。"""
    if len(rows) <= VIEW_DONE_MAX:
        return list(rows)
    if all((rows[i].get("t1") or 0) <= (rows[i + 1].get("t1") or 0) for i in range(len(rows) - 1)):
        return list(rows[-VIEW_DONE_MAX:])
    return sorted(rows, key=lambda r: r.get("t1") or 0)[-VIEW_DONE_MAX:]


def _occ_host_plan_pins(rows, plan_until, *, now=None, pin_plans=None, max_pins=8) -> set[int]:
    """首屏没有未来预测时，按卡选最早行。多卡共用行号，纯 CPU 独占一个槽位。"""
    first: dict[int | None, tuple[float, int]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("st") != "plan":
            continue
        raw_t0, raw_t1 = row.get("t0"), row.get("t1")
        if not (isinstance(raw_t0, (int, float)) and not isinstance(raw_t0, bool) and math.isfinite(raw_t0)):
            continue
        if not (isinstance(raw_t1, (int, float)) and not isinstance(raw_t1, bool) and math.isfinite(raw_t1)):
            continue
        t0, t1 = float(raw_t0), float(raw_t1)
        if t1 <= t0 or (now is not None and t1 <= now):
            continue
        if t0 < plan_until or (pin_plans and (row.get("p"), row.get("n")) in pin_plans):
            return set()
        candidate = (t0, index)
        for slot in row.get("g") or (None,):
            if slot not in first or candidate < first[slot]:
                first[slot] = candidate
    return {index for _, index in heapq.nsmallest(max_pins, set(first.values()))}


def _is_other_work(w: dict, person: str, borrowed: bool, other_jobs: set[str]) -> bool:
    """这条 sample.work 是否属于借用方/他人池任务（需脱敏）。保留 keepalive 与本人进程。"""
    if w.get("kind") == "keepalive":
        return False
    if w.get("label") in other_jobs:
        return True
    owner = w.get("owner")
    if owner and owner != person:
        return True
    if borrowed:
        if not owner:
            return True
        if any("labmon" in str(c) for c in (w.get("chain") or [])) or str(w.get("cwd") or "").startswith("/tmp/labmon"):
            return True
    return False


def _sanitize_work(w: dict, borrowed: bool) -> dict:
    """脱敏借用方/他人任务：仅保留 kind/mb/n/etime 与通用标签，剥离 names/cwd/chain/owner/rule/pid。"""
    return {"kind": w.get("kind"), "label": "借用方任务" if borrowed else "他人任务",
            "mb": w.get("mb"), "n": w.get("n"), "etime": w.get("etime")}


def _clean_srv(x: dict, person: str, snap: dict, acc: Access) -> dict:
    """一台本人持有的服务器按白名单投影（#211）：保留实时资源、保活守护、租期、逐小时条与借用人名；
    剥离 reserve/using/lease_cut/borrow.for/away；借用中与自用主机上的他人任务脱敏。"""
    out = {k: x[k] for k in SELF_FLEET_KEYS if k in x}
    b = x.get("borrow")
    active_borrow = isinstance(b, dict) and bool(b.get("since")) and not b.get("returned")
    if isinstance(b, dict):
        cb = {k: b[k] for k in SELF_BORROW_KEYS if k in b}
        if active_borrow and "returning" not in cb:
            he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
            ret = ((he or {}).get("borrow") or {}).get("returning")
            if ret:
                cb["returning"] = ret
        out["borrow"] = cb
    else:
        out["borrow"] = None
    # 自用主机上跑着他人项目时，认出这些任务名并脱敏顶层 work 与 sample.work
    other_jobs: set[str] = set()
    if x.get("mine"):
        he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
        other_jobs = {j.get("name") for j in ((he or {}).get("status") or {}).get("running") or []
                      if j.get("name") and j.get("project") and j.get("project") not in acc.projects}
        if "work" in x and isinstance(x["work"], list):
            out["work"] = [{"kind": "job", "label": "他人任务", "mb": w.get("mb")}
                           if w.get("kind") == "job" and w.get("label") in other_jobs else w
                           for w in x["work"]]
    smp = x.get("sample")
    if isinstance(smp, dict):
        ws = smp.get("work")
        if isinstance(ws, list) and (active_borrow or other_jobs):
            ws = [_sanitize_work(w, active_borrow) if _is_other_work(w, person, active_borrow, other_jobs) else w for w in ws]
            out["sample"] = {**smp, "work": ws}
        else:
            out["sample"] = smp
    else:
        out["sample"] = None
    return out


def _self_fleet(fl: dict | None, person: str | None, snap: dict, acc: Access) -> dict | None:
    """普通用户看到的本人持有服务器视图（#211）：仅保留 holder == person 的 servers 与 mine，
    顶层 ops=None、holders=[]、quota=None、scope="self"，unknown 仅留本人服务器项。未绑人员或名下无服务器返回 None。"""
    if not isinstance(fl, dict) or not person or fl.get("error"):
        return None
    servers = [_clean_srv(x, person, snap, acc) for x in fl.get("servers") or [] if isinstance(x, dict) and x.get("holder") == person]
    mine = [_clean_srv(x, person, snap, acc) for x in fl.get("mine") or [] if isinstance(x, dict) and x.get("holder") == person]
    if not servers and not mine:
        return None
    own_ids = {x["id"] for x in servers + mine}
    borrowed_ids = {x["id"] for x in servers if isinstance(x.get("borrow"), dict) and x["borrow"].get("since") and not x["borrow"].get("returned")}
    unknown = []
    for u in fl.get("unknown") or []:
        if u.get("id") not in own_ids:
            continue
        if u.get("id") in borrowed_ids:
            unknown.append({"id": u["id"], "holder": u.get("holder"), "kind": u.get("kind", "unknown"),
                            "label": u.get("label"), "mb": u.get("mb"), "n": u.get("n")})
        else:
            unknown.append(u)
    return {"scope": "self", "ops": None, "servers": servers, "mine": mine, "holders": [], "quota": None,
            "unknown": unknown, "interval": fl.get("interval"), "share": fl.get("share"), "names": fl.get("names")}


def _host_projects(h: Mapping[str, Any]) -> set[str]:
    """提取单台主机快照上本机实际出现的项目 ID（不含跨主机汇总的 status.share，防止共享 worker_home 串入纯私有项目，#550）。"""
    pids: set[str] = set()
    for r in h.get("done") or []:
        if isinstance(r, dict) and r.get("project"):
            pids.add(str(r["project"]))
    st = h.get("status")
    if not isinstance(st, dict):
        return pids
    for key in ("running", "external", "waiting", "queues", "todo", "voided"):
        for item in st.get(key) or []:
            if isinstance(item, dict) and item.get("project"):
                pids.add(str(item["project"]))
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if isinstance(ln, dict) and ln.get("project"):
            pids.add(str(ln["project"]))
    for gp in st.get("gpu_procs") or []:
        if isinstance(gp, dict) and gp.get("project"):
            pids.add(str(gp["project"]))
    return pids


def _admin_private_projects(snap: dict | None, own_projects: set[str], detail_hosts: set[str]) -> set[str]:
    """计算仅在非 detail_hosts（隐藏私有主机 + 他人个人共享机）上出现的纯私有项目集合（唯一实现，#550），
    供 _clean_host（裁剪共享 worker_home 公共机的 status.share）与 _clean_sched 共用。"""
    if not isinstance(snap, dict):
        return set()
    pub_projs: set[str] = set()
    priv_projs: set[str] = set()
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            continue
        if str(h["id"]) in detail_hosts:
            pub_projs |= _host_projects(h)
        else:
            priv_projs |= _host_projects(h)
    for hid, rows in (snap.get("occ") or {}).items():
        if not isinstance(rows, list):
            continue
        target = pub_projs if str(hid) in detail_hosts else priv_projs
        for r in rows:
            # 远景桶的发布机不一定是项目实际执行机，不能据此给私有项目开放明细。
            if isinstance(r, dict) and r.get("st") != "far" and not r.get("pool_plan") and r.get("p"):
                target.add(str(r["p"]))
    for x in snap.get("regs") or []:
        if not isinstance(x, dict):
            continue
        target = pub_projs if str(x.get("host")) in detail_hosts else priv_projs
        for q in x.get("queues") or []:
            if isinstance(q, dict) and q.get("project"):
                target.add(str(q["project"]))
    return priv_projs - pub_projs - own_projects


def _clean_sched_flag(flag, allowed_hosts: set[str]):
    """过滤调度项 focus / paused 中不可见主机的 hosts 与 by 引用（#550）。"""
    if not isinstance(flag, dict):
        return flag
    hs = flag.get("hosts")
    if not isinstance(hs, list):
        return dict(flag)
    kept = [h for h in hs if str(h) in allowed_hosts]
    if not kept:
        return None
    nf = {**flag, "hosts": kept}
    if isinstance(flag.get("by"), dict):
        nf["by"] = {k: v for k, v in flag["by"].items() if str(k) in allowed_hosts}
    return nf


def _sched_rows(base: dict, projects: list[dict]) -> dict:
    """汇总只计本次投影可见的项目。"""
    if "unique_queued" in base:
        base = dict(base, unique_queued=sum(p.get("queued") or 0 for p in projects))
    return dict(base, projects=projects)


def _collect_view_projects(out: dict, base: set[str], *, raw_occ: dict | None = None) -> set[str]:
    """收集管理员可见资源视图（hosts / occ（含裁剪前完整 7 天公共/池主机 occ） / sched / pool / regs）中出现的所有项目 ID，供 colors 与 proj_meta 补齐（#550）。"""
    pids = set(base)
    for h in out.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        pids |= _host_projects(h)
        b = h.get("borrow")
        if isinstance(b, dict):
            for p in b.get("for") or []:
                if p:
                    pids.add(str(p))
            for w in b.get("late") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    for occ_src in (out.get("occ"), raw_occ):
        if isinstance(occ_src, dict):
            for rows in occ_src.values():
                if isinstance(rows, list):
                    for r in rows:
                        if isinstance(r, dict) and r.get("p"):
                            pids.add(str(r["p"]))
    for p in (out.get("sched") or {}).get("projects") or []:
        if isinstance(p, dict) and p.get("id"):
            pids.add(str(p["id"]))
    for x in out.get("regs") or []:
        if isinstance(x, dict):
            for q in x.get("queues") or []:
                if isinstance(q, dict) and q.get("project"):
                    pids.add(str(q["project"]))
    for p in (out.get("pool") or {}).get("pools") or []:
        if isinstance(p, dict):
            for w in (p.get("queue") or {}).get("items") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    return pids


def _pool_entries(pool_map: dict) -> list[str]:
    return sorted(p["host_id"] for p in pool_map.values() if p.get("hosts"))


def _add_person_name(target: set[str], val: Any) -> None:
    """将合法非空成员名加入集合（排除共享盘「公共」与通用匿名占位词）。"""
    if isinstance(val, str):
        s = val.strip()
        if s and s not in ("公共", "*", "其他成员", "他人", "其他/已退池"):
            target.add(s)


def _collect_occ_people(occ: Mapping[str, Any] | None, target: set[str]) -> None:
    if not isinstance(occ, Mapping):
        return
    for rows in occ.values():
        if not isinstance(rows, list):
            continue
        for r in rows:
            if isinstance(r, Mapping):
                _add_person_name(target, r.get("person"))


def _collect_host_people(hosts: Any, target: set[str]) -> None:
    if not isinstance(hosts, list):
        return
    for h in hosts:
        if not isinstance(h, Mapping):
            continue
        _add_person_name(target, h.get("holder"))
        for row in (h.get("shared_board") or {}).get("user_stats") or ():
            _add_person_name(target, row.get("name"))
        b = h.get("borrow")
        if isinstance(b, Mapping):
            _add_person_name(target, b.get("by"))
        st = h.get("status")
        if not isinstance(st, Mapping):
            continue
        for key in ("running", "external", "waiting", "plan", "gpu_procs"):
            rows = st.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                _add_person_name(target, row.get("person"))
                pos = row.get("pos")
                if isinstance(pos, Mapping):
                    _add_person_name(target, pos.get("behind_person"))


def _collect_view_people(out: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """从已投影脱敏的视图响应中分别收集合法可见的白名单规范人员名与账号名（绝不读取原始未裁剪快照，也不把规范人名与账号名混为一谈）。"""
    vis_people: set[str] = set()
    vis_accounts: set[str] = set()
    _collect_host_people(out.get("hosts"), vis_people)
    _collect_occ_people(out.get("occ"), vis_people)
    pmeta = out.get("proj_meta")
    if isinstance(pmeta, Mapping):
        for m in pmeta.values():
            if isinstance(m, Mapping):
                _add_person_name(vis_people, m.get("person"))
    for acc_row in out.get("accounts") or ():
        if isinstance(acc_row, Mapping):
            _add_person_name(vis_people, acc_row.get("person"))
            _add_person_name(vis_accounts, acc_row.get("name"))
    sched_obj = out.get("sched")
    if isinstance(sched_obj, Mapping):
        for p in sched_obj.get("projects") or ():
            if isinstance(p, Mapping):
                _add_person_name(vis_people, p.get("person"))
    pool_obj = out.get("pool")
    if isinstance(pool_obj, Mapping):
        for p in pool_obj.get("pools") or ():
            if not isinstance(p, Mapping):
                continue
            for r in p.get("user_stats") or ():
                if isinstance(r, Mapping):
                    _add_person_name(vis_people, r.get("name"))
                    _add_person_name(vis_accounts, r.get("user"))
            for m in p.get("members") or ():
                _add_person_name(vis_accounts, m)
            mw = p.get("member_weights")
            if isinstance(mw, Mapping):
                for k in mw:
                    _add_person_name(vis_accounts, k)
            q = p.get("queue")
            if isinstance(q, Mapping):
                for w in q.get("items") or ():
                    if isinstance(w, Mapping):
                        _add_person_name(vis_people, w.get("person"))
                        pos = w.get("pos")
                        if isinstance(pos, Mapping):
                            _add_person_name(vis_people, pos.get("behind_person"))
    for cp in out.get("colab_pools") or ():
        if not isinstance(cp, Mapping):
            continue
        _add_person_name(vis_accounts, cp.get("owner"))
        for m in cp.get("members") or ():
            _add_person_name(vis_accounts, m)
        for ms in cp.get("member_stats") or ():
            if isinstance(ms, Mapping):
                _add_person_name(vis_accounts, ms.get("user"))
        cmw = cp.get("member_weights")
        if isinstance(cmw, Mapping):
            for k in cmw:
                _add_person_name(vis_accounts, k)
        ds = cp.get("drive_summary")
        if isinstance(ds, Mapping):
            for u in ds.get("by_user") or ():
                if isinstance(u, Mapping):
                    _add_person_name(vis_accounts, u.get("user"))
                    _add_person_name(vis_accounts, u.get("name"))
    dk = out.get("disk")
    if isinstance(dk, Mapping):
        _add_person_name(vis_people, dk.get("person"))
        for o in dk.get("owners") or ():
            if isinstance(o, Mapping) and o.get("person") and not o.get("public"):
                _add_person_name(vis_people, o.get("name"))
        for bp in dk.get("by_person") or ():
            if isinstance(bp, Mapping):
                _add_person_name(vis_people, bp.get("name"))
        dk_cols = dk.get("colors")
        if isinstance(dk_cols, Mapping):
            for k in dk_cols:
                _add_person_name(vis_people, k)
    fl = out.get("fleet")
    if isinstance(fl, Mapping):
        for s in fl.get("servers") or ():
            if isinstance(s, Mapping):
                _add_person_name(vis_people, s.get("holder"))
                b = s.get("borrow")
                if isinstance(b, Mapping):
                    _add_person_name(vis_people, b.get("by"))
        fl_people = fl.get("people")
        if isinstance(fl_people, list):
            for fp in fl_people:
                if isinstance(fp, Mapping):
                    _add_person_name(vis_people, fp.get("name"))
                else:
                    _add_person_name(vis_people, fp)
        elif isinstance(fl_people, Mapping):
            for k in fl_people:
                _add_person_name(vis_people, k)
    return vis_people, vis_accounts


def _joint_row(row: dict, views: dict, hosts: set | None = None) -> dict:
    meta = row.get("joint")
    if not meta:
        return row
    rid = meta.get("id") if isinstance(meta, dict) else meta
    clean = {k: v for k, v in row.items() if k not in ("pools", "allowed_pools", "joint_fences", "fences", "hosts", "plan_meta")}
    clean.update(views.get(rid, dict(joint=rid, pools=[], joint_state="blocked")))
    if clean["joint_state"] != "blocked":
        clean.pop("no_consumer_confirmed", None)
    if rid not in views:
        for key in ("root", "queue", "jobs", "read_via", "where"):
            clean.pop(key, None)
    if hosts is not None and clean.get("read_via") not in hosts:
        clean.pop("read_via", None)
    # 授权可能先于项目快照撤回。旧车道不能再列出消费机。
    if clean["joint_state"] == "blocked":
        hosts = set()
    if hosts is not None:
        if "consumers" in clean:
            clean["consumers"] = [h for h in clean["consumers"] if h in hosts]
        if "consumer_spans" in clean:
            clean["consumer_spans"] = {h: span for h, span in clean["consumer_spans"].items() if h in hosts}
    return clean


def _view_reg_queues(rows: list[dict] | None, projects: set[str] | None, views: dict) -> list[dict] | None:
    if rows is None:
        return None
    out = []
    for q in rows:
        if projects is not None and q.get("project") not in projects:
            continue
        meta = q.get("joint")
        if meta and (meta.get("id") if isinstance(meta, dict) else meta) not in views:
            continue
        out.append(_joint_row(q, views))
    return out
