"""worker 开并行车道评估（fit / fit_list / FitHost）。"""
import glob
import json
import math
import os
from copy import copy

from . import common as _C
from . import crash as _CR
from . import keepalive as _K
from . import measure as _M
from . import pure as _P
from . import queue as _Q
from . import runtime as _RT
from . import sched as _S
from . import deps as _DP
from .forecast_room import consumer_list, host_can_hold


def known_lists(p):
    """fit 用：登记过的清单 [(主机, 队列, 清单行 list_jobs)]：本机（p）的在前，别的主机（共享 HOME 下的 hosts/*/queues）按主机名排在后面，
    各按登记文件名的顺序；最后是共享登记目录（hosts/<池伪主机或 domain>/shared，#581、#671 B4）里的，主机为入口 id、队列带 shared（认领来源 id）。一次 fit 调用只读一遍。"""
    mine = _P.path_key(p.queues)
    dirs = [p.queues] + sorted(d for d in glob.glob(os.path.join(_C.HOME, "hosts", "*", "queues")) if _P.path_key(d) != mine)
    out = [(os.path.basename(os.path.dirname(d)), q, _Q.list_jobs(q)) for d in dirs for q in _Q.registry(d)[0]]
    for d in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", _P.SHARED_SUB))):
        ph = os.path.basename(os.path.dirname(d))
        if _P.is_shared_host(ph):
            for q in _Q.registry(d)[0]:
                q["shared"] = _P.source_of(ph)
                out.append((ph, q, _Q.list_jobs(q)))
    view = _FitView(p, {})
    pol = view.policy()
    allowed = _P.allowed_projects(pol, os.environ.get("LABMON_RESTRICT_PROJECTS") == "1")
    out.extend((_P.DOMAIN, q, _Q.list_jobs(q)) for q in _Q.joint_queues(p.host, pol, allowed))
    return out


def list_row(lists, name, project=None):
    """known_lists 里叫 name 的那一行，取第一条；写了 project 的只认这个项目的清单。返回 (主机, 队列, 命令)，找不到为 None。"""
    for host, q, rows in lists:
        cmd = None if project and q["project"] != project else _Q.job_cmd(q, name, rows)
        if cmd is not None:
            return host, q, cmd
    return None


def fit_snapshot(st):
    """fit 用：一台主机的 status.json → 准入核心 place 认的资源快照（字段见 _place；与 Worker.snapshot 同形）。
    卡的空闲取状态的 room.gpus（已扣在跑任务的记账与给对方留的），加回保活占的（放任务前 worker 先停保活；停不了的 keepalive.stuck 不加回，#102），给对方留的照 room.keep（整卡封顶要扣）；在跑的只记内存与核（显存已扣在卡上），
    room、cpu_room 是 labmon 全停时能给的（room 加回在跑的记账：ram_need、cpu_need 按它封顶）；tag 上限照 limits；对方超出预留与有停不了保活的卡
    照 room.owner 不放（旧 worker 没写为空）。独占任务留着的卡、成组成员留着的资源照 room.holds、room.gholds 还原（place 按它们挡、按留到的时刻许回填，
    同真放行；旧 worker 没写为空，#592）。"""
    room, info = st.get("room") or {}, _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok"))
    ka_st = st.get("keepalive") or {}
    ka_stuck = ka_st.get("stuck")
    ka_ctl = ka_st.get("ctl", True)
    u2i = {str(g["uuid"]): g["i"] for g in info.get("gpus") or [] if isinstance(g, dict) and g.get("uuid") is not None and g.get("i") is not None}
    acct = lambda j, k: (j.get("acct") or {}).get(k) or 0.0
    mem_info = info.get("mem") if isinstance(info.get("mem"), dict) else {}
    jobs = [{"key": "run:%d" % i, "project": j.get("project"), "name": j["name"], "t0": j.get("t0"), "t1": None, "gpus": j.get("gpus") or [],
             "list_id": _P.list_key(j.get("root"), j.get("queue")),
             "vram": {}, "ram": acct(j, "ram"), "cpu": acct(j, "cpu"), "excl": j.get("excl"), "tag": j.get("tag"), "hold": bool(j.get("hold")),
             "ram_src": (j.get("est") or {}).get("ram_src"), "ram_shrunk": j.get("ram_shrunk"),
             **({"ram_no_shrink": True} if _S.ram_job_oom_locked(j, mem_info) else {}),
             "ngpu": len(j.get("gpus") or []), "use": j.get("use") or {}, "cards": 0.0} for i, j in enumerate(st.get("running") or [])]
    for i, j in enumerate(jobs):
        j["scratch"] = (room.get("scratch") or {}).get(str(i), 0.0)
    by = {j["name"]: j for j in jobs}
    ka = _K.ka_reclaim_vram(st)
    gp = [dict(g, _j=by.get(g.get("job")) if g.get("owner") == "job" else None)
          for g in st.get("gpu_procs") or []
          if not _K.ka_proc_reclaimable(g, ka_ctl, ka_stuck, u2i)]
    unacct_set = set(room.get("unacct") or ())
    paused = [c for c in (st.get("info") or {}).get("gpus") or () if c.get("uuid") in unacct_set]
    pause_note = _S._retained_pause(paused)
    busy_cards = _P.unacct_busy_cards(st, maintenance=False)
    unacct_info = {g["uuid"]: {"mb": g.get("unacct_mb") or 0.0, "util": g.get("util"), "busy": True, "kind": g.get("unacct_kind", "external"),
                               "why": g.get("unacct_why") or "外部（如宿主机）占卡"}
                   for g in info.get("gpus") or [] if g.get("uuid") in busy_cards}
    vram_caps, rkeep = room.get("vram_cap") or {}, room.get("keep") or {}
    cards = [{"i": g["i"], "uuid": g["uuid"], "total": g.get("total") or 0.0, "keep": rkeep.get(g["uuid"], 0.0),
              "other": 0.0 if g.get("unacct_kind") in _P.UNSPLIT_VRAM and not st.get("guest") else g.get("unacct_mb") or 0.0,
              "ka": False, "backend": g.get("backend"), "unacct_kind": g.get("unacct_kind"),
              "unacct_mb": g.get("unacct_mb") or 0.0, "unacct_busy": g.get("uuid") in busy_cards,
              "unacct_why": g.get("unacct_why") or "",
              **({"vram_cap": float(vram_caps[g["uuid"]])} if vram_caps.get(g["uuid"]) else {}),
              **({"hw_free": max(0.0, min(g["free"] - rkeep.get(g["uuid"], 0.0) + ka.get(g["uuid"], 0.0), vram_caps[g["uuid"]] if vram_caps.get(g["uuid"]) else 1e18))}
                 if g.get("free") is not None else {}),
              "free": (room.get("gpus") or {}).get(g["uuid"], g.get("free") or 0.0) + ka.get(g["uuid"], 0.0)} for g in info.get("gpus") or []]
    return {"scratch_room": room.get("scratch_room") if _C.SCRATCH_CAP in (st.get("caps") or ()) else None,
            "scratch_margin": room.get("scratch_margin"), "cards": cards, "gpu_blocked": bool(info.get("gpu_blocked")), "ngpus": len(cards), "os": info.get("os"), "limit": mem_info.get("limit"),
            "gpu_pause": (",".join(str(c["i"]) for c in paused), pause_note) if pause_note else None,
            "mem_anon": mem_info.get("anon"), "oom_kill": mem_info.get("oom_kill"),
            "ram_oom_cool": _S.ram_in_oom_cool(room, st.get("t")), "ram_shrink_off": room.get("ram_shrink_off"),
            "room": None if room.get("ram") is None else room["ram"] + sum(j["ram"] for j in jobs), "margin": room.get("margin") or 0,
            "cpu_cap": room.get("cpu_cap"), "cpu_room": None if room.get("cpu") is None else room["cpu"] + sum(j["cpu"] for j in jobs),
            "jobs": jobs, "ext": st.get("external") or [], "gp": gp, "cpu": room.get("other_cpu"), "tags": (st.get("limits") or {}).get("tags") or {},
            "holds": {k: dict(v, cards=list(v.get("cards") or []), until=v.get("until")) for k, v in (room.get("holds") or {}).items() if isinstance(v, dict)},
            "owner": set(room.get("owner") or []), "unacct": unacct_set, "unacct_info": unacct_info,
            "who": "对方" if st.get("guest") else "labmon 之外的进程",
            "guest": bool(st.get("guest")), "kept": bool((st.get("guest") or {}).get("keep")), "cut": None, "brief": False, "gangs": {}, "gfirst": {},
            "gholds": {k: {"key": k, "gang": tuple(h["gang"]), "name": h.get("name"), "until": h.get("until"), "job": h["job"]}
                       for k, h in (room.get("gholds") or {}).items() if isinstance(h, dict) and h.get("gang") and isinstance(h.get("job"), dict)}}


class _FitView(_S.SchedMixin):
    """单次查询的只读视图。只读策略、同盘同行和依赖，不启动 Worker 或采样。"""

    def __init__(self, p, info, standalone=False):
        self.p, self.host, self.info = p, p.host, info
        self.standalone, self.peer_t = standalone, -math.inf


class FitHost:
    """从状态还原资源，假设开的车道按 acct_job 记入快照后再判下一行。"""

    def __init__(self, host, st, hist, eta, resets=None, *, trial_cache=None):
        self.host, self.st, self.hist, self.eta, self.resets = host, st, hist, eta, resets
        self.info, self.ovr = _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok")), st.get("overrides") or []
        self.view = _FitView(_C.Paths(host), self.info, bool(st.get("standalone")))
        self.pol = self.view.policy(persist=False)
        if _S.has_job_limits(self.pol):
            cache = {} if trial_cache is None else trial_cache
            cache[host] = st
            _S.trial_policy(self.pol, _S.hist_index(hist, resets, dur=True), (), _S.trial_snapshots(self.pol, host, cache))
        self.allowed = _P.allowed_projects(self.pol, os.environ.get("LABMON_RESTRICT_PROJECTS") == "1")
        self.S = fit_snapshot(st)
        self.S["pol"] = self.pol
        u10 = st.get("util10") or {}
        self.cards = [dict(c, util=u10.get(c["uuid"])) for c in self.S["cards"]]
        self.slack = _S.gpu_slack(self.cards, st.get("running") or [], st.get("throttle"), self.S["cpu_cap"], hist=self.hist, resets=self.resets)
        self.lanes, self.say, self.why = [], [], None     # 这次假设开的 [(任务, 卡号)] 与各行的说明；最近一行没开成的原因
        self.solo = {}                                    # 这次分给只有提示值的行的卡 {uuid: 任务}（之后哪一行都不与它同卡；"" 键是不用卡的那种占了整台，sched.solo_cards）
        self.last_nofit = False                           # 最近一次 open 是否因整机硬件放不下（nofit）拒放

    def card_lines(self, project=None):
        """各卡此刻的样子（可用显存、利用率、在跑谁、CPU 受限）、这台的 CPU 配额与记账（cpu_line，#112）与限流：fit 先列出来。
        给了 project（fit --list）时，非本项目的在跑任务只报聚合数（他项 N 跑），不输出他人任务名（#197）。"""
        free, out = _S.card_free(self.S), []
        if self.S.get("gpu_blocked"):
            out.extend(_M.unacct_lines(self.st) or [_S.WHY["gpu_blocked"][0]])
        by_proj = {j["name"]: j.get("project") for j in self.S["jobs"]} if project is not None else None
        for c in self.cards:
            if project is None:
                jobs = [j["name"] for j in self.S["jobs"] if c["uuid"] in j["gpus"]]
                on_card = "（在跑 %s）" % "、".join(jobs) if jobs else "（无在跑任务）"
            else:
                mine = [j["name"] for j in self.S["jobs"] if c["uuid"] in j["gpus"] and j.get("project") == project]
                other_n = sum(1 for j in self.S["jobs"] if c["uuid"] in j["gpus"] and j.get("project") != project and not j.get("hold"))
                bits = (["在跑 " + "、".join(mine)] if mine else []) + (["他项 %d 跑" % other_n] if other_n else [])
                on_card = "（%s）" % "；".join(bits) if bits else "（无在跑任务）"
            b = self.slack["bound"].get(c["uuid"])
            if b and by_proj is not None:
                b = [(n if by_proj.get(n) == project else "他项任务", avg, cap) for n, avg, cap in b]
            note = _M.unacct_note(c, c["uuid"] in self.S["unacct"])
            is_mps = c.get("backend") == "mps"
            util_s = "%d%%" % c["util"] if c["util"] is not None else ("—（MPS）" if is_mps else "—（样本不够）")
            out.append("卡 %d%s：可用 %.1f GiB，近 10 分钟利用率 %s%s%s%s" % (
                c["i"], " (MPS)" if is_mps else "", max(0.0, free[c["uuid"]]) / 1024, util_s,
                on_card, "；" + note if note else "",
                "；%s 跑满了给的核（CPU 受限）" % "、".join("%s %.1f/%d 核" % x for x in b) if b else ""))
        if _S.cpu_line(self.st):
            out.append(_S.cpu_line(self.st))
        if self.slack["throttle"] is not None:
            out.append(self.slack["throttle"])
        return out

    def live_cpu(self):
        """这台在跑满 CPU_LIVE_SHRINK_S 的实测峰值轨迹（供 estimate 的 cpu_shrink，与 worker 同口径）。"""
        return _S.live_cpu_rows(self.st.get("running") or (), self.S["cpu_cap"], self.info.get("gpus") or ())

    def req(self, q, n, cmd, project):
        """清单 q 里叫 n 的一行（命令 cmd）在这台上的样子：(请求 r, 资源估计 e, place 认的 x)。q 是别的主机上登记的，--gpus 限卡只在那台上算。"""
        r = _Q.queue_req(q, _Q.job_of(n, cmd))
        if project:
            r["project"] = project
        e = _S.estimate(self.hist, r, live=self.live_cpu(), resets=self.resets)
        # 时长同真放行（queue_durs）：按此刻放一个新任务会遇到的同卡并行数（最空的那张卡，同 k_now；这次假设开的也算）与在跑同类的进度挑记录
        kn = _P.k_now(self.S["cards"], self.S["jobs"])
        d = _S.duration(self.hist, r, self.model(), kn, self.runs(r), resets=self.resets)
        return r, e, self.spec(r, e, d, q["gpus"] if q.get("_host") == self.host else None)

    def spec(self, r, e, d, allowed):
        if _P.active_limit(_P.job_policy(self.pol, r.get("q")).get("max_job_min")):
            _RT.guard(self.pol, r, _S.hist_index(self.hist, self.resets, dur=True).admit)
        else:
            r["admit_min"] = (d or {}).get("admit_min", r.get("est_min"))
        d = _S.cut_info(d)
        x = _P.job_spec(self.info, r["name"], r, e, d and d["min"], cut=d and d["cut"], c_ref=_S.dur_c_ref(d))
        return dict(x, **_S.quota_fields(r.get("q")), **({"shared": r["q"]["shared"]} if (r.get("q") or {}).get("shared") else {}), key="fit:%s" % r["name"], project=r["project"], allowed=allowed, cut_src=_S.cut_source(d))

    def model(self):
        return _P.gpu_model(self.info)

    def runs(self, r):
        """这台在跑的同类（项目 + 去掉种子编号的名字）按进度估的总长（模块级 run_tot，与 worker 同口径；看板写来的 eta.json），不含它自己。"""
        p = self.eta.get("prog")
        prog = set(p) if isinstance(p, list) else set()
        return [m for y, m in _S.run_tot(self.st.get("running") or [], self.eta.get("jobs") or {}, self.eta.get("t") or 0, prog).get((r["project"], _C.base_name(r["name"])), [])
                if y != r["name"]]

    def project_hit(self, project):
        return _P.project_hit(self.allowed, project) or _S.override_reason(self.ovr, {"project": project}, _C.time.time(), ("drain", "guest", "pause", "target_pause"))

    def blocked(self, project):
        """这台此刻不开新车道的整台原因：持有人限制项目、持久的临时指令挡住这个项目（drain、只给别的项目用、暂停，override_hit 的 lasting）、
        借来的主机上对方的内存或 CPU 超出预留、刚回落（真放行的 guest_block，状态的 guest.block）、容器在限流，
        以及真放行 place 的 pre 里挡整台的内存闸门与本地盘闸门（状态的 gate.on、disk_gate.on，#592）；没有为 None。"""
        hit = self.project_hit(project)
        if hit:
            return hit[1]
        if (self.st.get("gate") or {}).get("on"):
            return "内存闸门开着，这台暂停放行 → 不开新车道"
        dg = self.st.get("disk_gate") or {}
        if dg.get("on"):
            return (dg.get("why") or "磁盘闸门：本地盘空间不足，暂停放新任务") + " → 不开新车道"
        block = (self.st.get("guest") or {}).get("block")       # 只有内存、CPU 超出（或刚回落）挡整台；某张卡超出的经 room.owner 只挡那张
        if block:
            return block + " → 这台不开新车道"
        if self.slack["throttle"] is not None:
            return self.slack["throttle"] + " → 不开新车道：先减线程（按 LABMON_CPUS 设线程数与 DataLoader 进程数）"
        return None

    def admission(self, r, x):
        return _P.job_block(self.pol, x)

    def queue_block(self, r, x, t):
        """这一行此刻资源放得下，按这台真放行的排队规则会不会让位：与真放行同一个 admit（公平份额、屏障与回填）排一遍，
        会让位返回原因，不会为 None（算力池以前只按资源说“立刻可放行”，搬过去被屏障挡住，下一轮又搬走）。
        这台在等的请求取状态里有排位（pos）的那些（被临时指令、依赖挡住的不参与排队，同真放行），各自照上一轮的结论：没放行，
        卡在资源上的只有当时的屏障（pos.barrier），它预计何时放行取 pos.until（worker 记的 shadow；推不出为 None，一律让位）。
        这一行当新来的加进去：开始等的时刻为此刻（搬来的清单在那台 worker 上从头计时）；这台本来就在等的同一行（同清单同名）沿用它的 since、不重复算。
        调度设置读这台的 sched.json（Worker.policy，同真放行），用量取状态的 share.use，优先取它的 focus 临时指令。
        原因里别的项目只说“他项任务”，不写项目与任务名。"""
        code = self.admission(r, x)
        if code:
            return _RT.guard_reason(r, code, _S.WHY[code][1])
        if _P.barrier_of(self.st, t) is None:
            return None                                   # 没有屏障：在等的上一轮都没放行，资源放得下的新来的照放
        me = {"kind": "queue", "key": x["key"], "project": x["project"], "name": x["name"], "since": t, "dur": x["dur"],
              "ngpu": x.get("ngpu", 0), "excl": x.get("excl"),
              "ram": x.get("ram"), "ram_src": x.get("ram_src"), "tag": x.get("tag"),
              "charge": _S.charge_hours(x.get("cards", 0), x["dur"])}
        me["lane"] = x.get("lane")
        reqs = []
        for i, wt in enumerate(self.st.get("waiting") or []):
            pos, since = wt.get("pos"), wt.get("since")
            if not isinstance(pos, dict) or not wt.get("name") or not isinstance(since, (int, float)) or isinstance(since, bool):
                continue
            if (wt.get("project") == r["project"] and wt["name"] == r["name"] and r.get("root")
                    and _P.same_list({"root": wt.get("root"), "jobs": wt.get("queue")}, r["root"], r["queue"])):
                me["since"] = min(float(since), t)        # 这台本来就在等的这一行：用它自己的 since
                continue
            u = pos.get("until")
            reqs.append({"kind": wt.get("kind") or "queue", "key": ("wait", i), "project": wt.get("project"), "name": wt["name"],
                         "since": float(since), "dur": None,
                         "ngpu": wt["gpu_n"] if wt.get("gpu_n") is not None else (0 if _C.is_hold(wt["name"]) else 1),
                         "excl": wt.get("excl"), "est": wt.get("est"), "tag": wt.get("tag"), "_code": wt.get("code"),
                         **({"no_hold": pos["hold_host"]} if pos.get("hold_host") else {}),
                         "_why": wt.get("why") or "", "_bar": bool(pos.get("barrier")),
                         "_until": float(u) if isinstance(u, (int, float)) and not isinstance(u, bool) else None})
        w, pol = self.view, self.pol
        sh = self.st.get("share") or {}
        if not _S.same_scope(sh, pol):
            if sh.get("fair_scope") or pol.get("fair_scope"):
                return "公平份额策略同步中"
            sh = {}
        use = {k: float(v) for k, v in (sh.get("use") or {}).items() if isinstance(v, (int, float))}
        cuse = {k: float(v) for k, v in sh["cuse"].items() if isinstance(v, (int, float))} if isinstance(sh.get("cuse"), dict) else None
        contended = sh.get("contended") if "contended" in sh else None
        w.peers(t, every=0)
        all_runs = [row for row in (sh.get("run") or ()) if isinstance(row, (list, tuple)) and len(row) >= 4] + w.peer_runs(pol, local=True)
        if cuse is not None:
            # 加入新请求 me 后用唯一 contended_from 重算竞争态：若因此从独用跃迁为竞争，经唯一 usage_cuse 补记同口径在跑任务的未来段
            wait_projs = (set(sh["wait"]) if isinstance(sh.get("wait"), list)
                          else _S.wait_gpu_projs(wt for wt in (self.st.get("waiting") or ()) if isinstance(wt, dict) and isinstance(wt.get("pos"), dict)))
            wait_projs |= w.peer_wait_projs(pol) | _S.wait_gpu_projs([me])
            new_contended = bool(contended) or _S.contended_from(pol, all_runs, wait_projs, now=t)
            if not contended and new_contended:
                fut_runs = [(row[0], row[1], max(row[2], t), row[3], [])
                            for raw in all_runs if (row := _S.fair_run(raw, pol)) and row[0] and row[1] > 0 and (row[3] is None or row[3] > t)]
                if fut_runs:
                    cuse = _S.usage_cuse(fut_runs, t, pol["hl"], base=cuse, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
            contended = new_contended
        focus = {o.get("target") for o in self.ovr if o.get("kind") == "focus"}
        # 状态里有排位的行已经过时长准入，此处只复算公平顺位。
        ranks = {k: v for k, v in pol.items() if k not in ("claim", "max_job_min")}
        out = _S.admit(reqs + [me], focus, ranks, use, t,
                       lambda q: None if q is me else (q["_why"], q["_bar"]), lambda b: b.get("_until"),
                       cuse=cuse, contended=contended, holds=dict(self.S["holds"]))
        hit = next(((why, pos) for q, why, pos in out if q is me), None)
        if hit is None:
            return None
        bp, bn = (hit[1].get("behind") or [None, None])[:2]
        b = next((q for q, _, _ in out if q is not me and q["_bar"] and q["project"] == bp and q["name"] == bn), None)
        if b is None:
            return hit[0]
        return "这台%s已等 %d 分钟（等了 %d 分钟以上的不再被越过），%s → 排在它后面，此刻不放" % (
            " %s 的 %s " % (bp, bn) if bp == x["project"] else "他项任务",
            (t - b["since"]) / 60, pol["cap"] / 60,
            "它预计 %s 能放行，这一行%s跑不完" % (_C.short_tz(b["_until"]), "预计 %d 分钟、那之前" % x["dur"] if x["dur"] is not None else "不知道要跑多久、算作那之前")
            if b["_until"] else "它何时能放行推不出，后面的一律让位")

    def open(self, r, e, x, t, row=True):
        """为这一行再开一条车道放不放得下：放得下返回说明并把它记进快照（acct_job）；放不下返回 (None, 原因)。
        判断就是 place；fit 只多两条：估计只有提示值的（没有实测）只放空卡、不与别的任务同卡（不用卡的只在这台没有 labmon 任务时开；
        这次 fit 先分了它，后面的行也不与它同卡、同台：solo）；
        利用率低的卡上在跑的任务被 CPU 卡住时不在那张卡上开（gpu_slack）。"""
        self.last_nofit = False
        if (reason := _S.quota_wait(x, self.S)):
            return None, reason
        why = self.blocked(x["project"])
        code = self.admission(r, x)
        if code:
            self.last_nofit = True
            return None, _RT.guard_reason(r, code, _S.WHY[code][1])
        if r.get("_canary") and r.get("q"):
            q = r["q"]
            key = _P.list_key(q["root"], q["jobs"])
            busy = {_P.base_name(j["name"]) for j in self.S["jobs"] if j.get("list_id") == key and j.get("project") == r["project"]}
            if _RT.canary_block(r["_canary"], busy):
                return None, _RT.guard_reason(r, _P.CANARY_WAIT, _S.WHY[_P.CANARY_WAIT][1])
        hit = None if why else _S.override_reason(self.ovr, x, t, ("deadline",), (x.get("cut"), x.get("cut_src")), known=x["dur"] is not None)
        if why or hit:
            return None, why or hit[1]
        if "" in self.solo:
            return None, "这次已把没有实测的 %s 分到这台（只在这台没有别的 labmon 任务时开） → 不再与它同开" % self.solo[""]
        S, gpu = self.S, x["ngpu"] > 0
        if S["holds"]:
            x = dict(x, lane=(r.get("q") or {}).get("key"))
        src_s = e["src" if gpu else "ram_src"]
        hint = _S.is_hint_src(src_s)
        free = _S.card_free(S)
        S0 = _S.probe_snapshot(S)
        full = _S.evaluate_candidate(x, S0, t)
        if full[0] is None and (S0["code"] or "").startswith("nofit"):    # labmon 全停也放不下（nofit）：这台跑不了，排在已有车道后面也不会跑（#94）
            self.last_nofit = True
            return None, full[1] + " → 这台跑不了"
        sel = _S.solo_cards(S, x, hint, [c["i"] for c in S["cards"] if (x["allowed"] is None or c["i"] in x["allowed"])
                                         and c["uuid"] not in self.slack["bound"]] if gpu else None, self.solo)
        if gpu:
            cs, why, _ = _S.evaluate_candidate(dict(x, allowed=sel), S, t, probe=True)
            solo = [self.solo[u] for u in (c["uuid"] for c in (full[0] or [])) if u in self.solo]
            if cs is None and solo and not hint:
                return None, "这次已把没有实测的 %s 分到卡 %s → 不与它同卡" % ("、".join(solo), ",".join(str(c["i"]) for c in full[0] if c["uuid"] in self.solo))
        elif sel == []:
            cs, why = None, None
        else:
            cs, why = full[0], full[1]
        if cs is None:
            if full[0] is None:
                return None, full[1]
            c = full[0][0] if full[0] else None
            b = self.slack["bound"].get(c["uuid"]) if c else None
            if b and not hint:
                left = _S.cpu_free(S)
                by_proj = {j["name"]: j.get("project") for j in S["jobs"]}
                b_show = [(n if not x.get("project") or by_proj.get(n) == x["project"] else "他项任务", avg, cap) for n, avg, cap in b]
                return None, "卡 %d 近 10 分钟利用率 %d%%，低是因为在跑的 %s跑满了给它的核 → 不在这张卡上开新车道：先给它那条车道加核（清单行 cpus=）%s" % (
                    c["i"], next(x_["util"] for x_ in self.cards if x_["uuid"] == c["uuid"]),
                    "、".join("%s（近 10 分钟平均 %.1f 核，给了 %d 核）" % y for y in b_show),
                    "；这台还能给 %.0f 核" % left if left is not None and left >= 1 else "；这台已没有余核，瓶颈在 CPU")
            if hint and src_s != "提示值":
                return None, "%s → 不开新车道（%s），排在已有车道后面" % (
                    src_s,
                    "没有自身实测的只放空卡、不与别的任务同卡：卡上都有任务在跑" if gpu else "没有自身实测的只在这台没有 labmon 任务在跑时开")
            k, v = ("vram", r["vram"]) if gpu else ("ram", r["ram"])
            return None, "%s，%s → 不开新车道（%s），排在已有车道后面%s" % (
                ("没有同 tag、同名任务的实测" if row else "没有同类任务的历史") if v else
                "没有同类任务的历史%s" % ("（按 tag、去掉种子编号后的名字、同一条队列找）" if row else ""),
                "清单写了 %s=%g，还没有实测%s" % (k, v, "（同一条清单里别的任务的历史不用）" if row else "") if v else "估不出%s" % ("显存" if gpu else "内存"),
                "没有实测的只放空卡、不与别的任务同卡：卡上都有任务在跑" if gpu else "没有实测的只在这台没有 labmon 任务在跑时开",
                "；名字各异的同类任务写同一个 tag= 就认得出" if row and not r["tag"] else "")
        why = self.queue_block(r, x, t)
        if why:                                           # 资源放得下，排队规则下仍要让位（屏障），同真放行不放
            return None, why
        rneed, rsrc = _S.ram_need(x, S)
        need, csrc = _S.cpu_need(x, S)
        if gpu:
            c = cs[0]
            k = _P.k_now([c], S["jobs"])     # 与 worker 同口径：这台的型号、在跑同类按进度估的（eta.json）
            d = _S.duration(self.hist, r, self.model(), k, self.runs(r), resets=self.resets, require_eta=True)
            util = next(y["util"] for y in self.cards if y["uuid"] == c["uuid"])
            need_mb = _S.card_need(x, c) if x.get("vram_floor") else _S.need_mb(x["vram"])
            say = "卡 %s 可用 %.1f GiB，要 %.1f GiB（%s，含另留的 1 GiB）；近 10 分钟利用率 %s%s%s" % (
                ",".join(str(y["i"]) for y in cs), free[c["uuid"]] / 1024, need_mb / 1024, x["src"], "%d%%" % util if util is not None else "—",
                "；它单跑时利用率约 %d%%" % e["util"] if e["util"] is not None else "", "；同卡 %d 条时约要 %.0f 分钟（%s）" % (k, d["min"], d["src"]) if d else "")
        else:
            say = "不用 GPU，内存要 %.0f GiB（%s）、%d 核（%s）" % (rneed, rsrc, need, csrc)
        placed = _S.apply_charge(x, S=S, cs=cs, t=t)
        if r.get("_canary") and r.get("q"):
            placed["list_id"] = _P.list_key(r["q"]["root"], r["q"]["jobs"])
        S["jobs"].append(placed)
        _CR.take(S["holds"], x, t)
        self.lanes.append((r["name"], [y["i"] for y in cs]))
        if hint:                                          # 没有实测的不与别的同卡（同一次 fit 后面分的也算）
            _S.solo_note(self.solo, x, cs, r["name"])
        return say, None


class _FitDeps(_DP.DepsMixin, _FitView):
    """把本机也当作同行，读取它的其它清单；不改变调用方的路径。"""

    def __init__(self, p, q, rows, hist, dep_miss):
        super().__init__(copy(p), {})
        self.p.status = ""  # 不排除本机的 status.json
        self.ovr, self.running, self.hist, self.qest = [], {}, hist, {}
        self.peer_st, self.gone = {}, set()
        self.qlists = {q["key"]: (None, [(n, _Q.row_hints(n, c)) for n, c in rows])}
        self.dep_miss, self.dead_deps, self._dead_deps_now, self._slot_deps = dep_miss, {}, None, {}


def fit_deps(p, q, rows, hist, now):
    """从本机新鲜状态还原 dep_miss，按真放行的依赖闭包和推演的基础结束表判断。"""
    dep_miss = {}
    st, _ = fit_status(p, p.host, now)
    if st:
        for item in st.get("dep_miss") or ():
            if isinstance(item, (list, tuple)) and len(item) >= 3 and item[0] and item[1] and isinstance(item[2], (int, float)):
                dep_miss[(item[0], item[1])] = float(item[2])
    w = _FitDeps(p, q, rows, hist, dep_miss)
    w.dep_state([q], now)
    w.ends = w.dep_base_ends()                # 与推演共用同一份基础依赖结束表：等待原因写“预计几点”（#166）
    return w


def fit_status(p, host, now):
    """fit 读一台的 status.json：(状态, 原因)；读不到或超过 STATUS_STALE_S 没更新的状态为 None、原因写明。"""
    try:
        st = json.loads(_C.read(p.status, "{}") or "{}")
    except ValueError:
        st = {}
    if not st.get("t"):
        return None, "%s 的 worker 没写过状态" % host
    if now - st["t"] > _C.STATUS_STALE_S:
        return None, "%s 的 worker 没在跑（状态 %d 分钟没更新）" % (host, (now - st["t"]) / 60)
    return st, None


def fit_eta(p):
    try:
        return json.loads(_C.read(p.eta, "{}") or "{}")
    except ValueError:
        return {}


def fit(p, names, project=None):
    """要不要为这些任务在这台上开并行车道（labmon worker fit 主机 任务…）：每行与真放行同一个请求、同一份准入 place（FitHost.open），
    判可以的按 acct_job 记进快照再判下一个。卡的利用率只列出来、不据此劝阻（#67：到 100% 的卡上小任务并行 4 条与 6 条每条一样快）；
    利用率低的卡上在跑的被 CPU 卡住、容器在限流时说先加核、先减线程（gpu_slack，#37）。可以开的写同类在那张卡上并行 k 条时约要多久。
    请求按登记过的清单里那一行拼（known_lists → list_row → job_of → queue_req；tag、同队列、cpus=、gpus= 照清单行，项目取登记的）；
    清单里找不到的只按名字找同类（项目缺省取同名任务最近一次的）。"""
    now = _C.time.time()
    st, why = fit_status(p, p.host, now)
    if st is None:
        print("%s：先 labmon worker start，再判断" % why)
        return 2
    hist = _C.load_hist({}, host=p.host) or []
    resets = _C.load_hist_resets({}, host=p.host, standalone=os.environ.get("LABMON_STANDALONE") == "1") or []
    fh = FitHost(p.host, st, hist, fit_eta(p), resets=resets)
    if not fh.cards:
        print("看不到 GPU")
        return 2
    for x in fh.card_lines(project):
        print(x)
    lists = known_lists(p)
    for n in names:
        row = list_row(lists, n, project)
        if row:
            host, q, cmd = row
            where = "（清单：%s 上 %s/%s）" % (host, os.path.basename(q["root"].rstrip("/\\")), q["jobs"])
            r, e, x = fh.req(dict(q, _host=host), n, cmd, None)
        else:
            proj = project or next((_C.hist_key(h, "name")[1] for h in reversed(hist)
                                    if _C.base_name(h.get("name") or "") == _C.base_name(n) and (h.get("project") or h.get("root"))), None)
            where = "（清单里没找到这一行，按名字估；先把它追加到已登记的清单（比如占着卡的那条末尾）再问）"
            r = _Q.new_req("queue", None, proj, n)
            e = _S.estimate(hist, r, live=fh.live_cpu(), resets=resets)
            d = _S.duration(hist, r, fh.model(), resets=resets)
            x = fh.spec(r, e, d, None)
        say, why = fh.open(r, e, x, now, bool(row))
        print("%s：%s%s" % (n, "可以开车道并行：" + say if say else why if "→" in why else why + " → 排在已有车道后面", where))
    return 0


def fit_list(p, root, jobs, project, hosts):
    """一条清单里还会跑、互不依赖的行此刻能在几台主机上再开几条车道（labmon worker fit 主机 ROOT JOBS --list --project P，#35 B）：
    行取清单文件里没标完（.done、.failed）、不在哪台跑着的（rows_left）；单列、不分的：前置还没满足的（after= 没跑成功、afterany= 没跑完、等不来、成环，
    同真放行的 dep_block，fit_deps）、有别的行写了依赖等着它的（挪走后等它的何时开始会变，dep_waiters）、gang=、占位任务（#144）。
    主机是 hosts（看板按共用 worker 目录的在用主机给，config.home_peers；不给只看这台），在这台上读它们的 status.json（共享 HOME，不多连 ssh），
    状态过期的写明没算。联合清单仅试放获授权的主机，按池偏好、卡数和已分车道数排序，判断同单行的 fit（FitHost.open）；
    哪台都放不下的到此为止，其余排在后面。只回答此刻放得下多少：怎么拆清单、开不开由实验会话定。"""
    now = _C.time.time()
    if not _P.is_abs_path(root):
        root = os.path.abspath(root)
    path = _P.list_path(root, jobs)
    key = _P.path_key(path)
    lists = known_lists(p)
    reg = next(((h, q, rows) for h, q, rows in lists if _P.same_list(q, root, jobs)), None)
    if reg:
        q = dict(reg[1], _host=reg[0])
        if project and q["project"] != project:
            print("%s 登记在 %s 上，属于项目 %s，不是 %s" % (path, reg[0], q["project"], project))
            return 2
        rows = reg[2]
        if q.get("shared") and not q.get("joint") and not q.get("per_host") and not q.get("_limit_error"):  # 算力池共享清单（#581）：池内各台逐行认领，不用拆清单开车道
            print("%s 是算力池 %s 的共享清单：池内各台逐行认领，全池最多同时跑 par=%d 行，不用拆清单开车道；要多跑几行同时起，调 par（labmon queue par）"
                  % (path, q["shared"], q["par"]))
            return 0
    else:
        if not project:
            print("这条清单还没登记：写 --project <看板项目 id>")
            return 2
        q = _Q.load_queue({"_slug": _Q.qslug(root, jobs), "root": root, "jobs": jobs, "project": project})
        rows = _Q.list_jobs(q)
    if not q.get("_env_ok", True):
        print("读不到环境文件 %s" % _Q.env_path(q["root"], q["jobs"]))
        return 2
    if q.get("_limit_error"):
        print(q["_limit_error"])
        return 2
    if not q.get("_jobs_ok", True) or (not rows and not os.path.exists(q["jobs_path"])):
        print("读不到清单 %s" % path)
        return 2
    hist, fhs, skip = _C.load_hist({}, host=p.host) or [], [], {}
    resets = _C.load_hist_resets({}, host=p.host, standalone=os.environ.get("LABMON_STANDALONE") == "1") or []
    running, by_host, trial_cache = set(), {}, {}
    limit = q.get("per_host")
    joint = bool(q.get("joint"))
    pref = joint
    for h in dict.fromkeys(hosts or [p.host]):
        hp = _C.Paths(h)
        if limit and reg and not q.get("shared") and h != reg[0]:
            continue
        if joint and (h not in q["_hosts"] or os.path.exists(hp.stopped)):
            continue
        st, why = fit_status(hp, h, now)
        if st is None:
            skip[h] = why
            continue
        by_host[h] = {j["name"] for j in st.get("running") or [] if _P.list_key(j.get("root"), j.get("queue")) == key}
        running.update(by_host[h])
        if limit and (_P.PER_HOST_CAP not in (st.get("caps") or ()) or
                      (q.get("shared") and not joint and not _P.consumes(st, q["shared"], q["project"]))):
            skip[h] = "未确认认领资格或单机上限能力"
            continue
        fh = FitHost(h, st, hist, fit_eta(hp), resets=resets, trial_cache=trial_cache)
        if joint:
            if fh.pol.get("pool") != q["_hosts"][h] or consumer_list(st, q, h) is None:
                continue
            pref = pref and _P.host_pref_ready(fh.pol, st.get("caps")) and _P.host_pref_ready(st.get("share"), st.get("caps"))
        hit = fh.project_hit(q["project"])
        if hit or (not joint and not limit and not fh.cards):
            skip[h] = "%s：%s" % (h, hit[1] if hit else "看不到 GPU")
        else:
            fhs.append(fh)                        # 在限流的照样列出来（各行都写先减线程）
    gone = set()                                  # 看板说已归还的主机（returned.json，各台一样）：容器没了，它放的任务也没了
    for h in {p.host, *hosts}:
        try:
            gone |= set(json.loads(_C.read(_C.Paths(h).returned, "{}") or "{}").get("hosts") or [])
        except (ValueError, AttributeError, TypeError):
            pass
    try:
        current = _Q.read_current(q["state"], strict=bool(limit), require_host=bool(limit))
    except OSError:
        print("无法确认在跑行归属，暂不试放")
        return 2
    for cur in current:          # 状态目录里在跑的（并行清单有几行，#147）：放它的主机状态过期了（worker 停了、崩了）任务照样可能在跑，不能再分
        if not (cur[3] and cur[3] in gone):       # 放它的主机已归还的不算（算力池借的主机换了容器、清单回池里，#25；同 run_elsewhere）
            running.add(cur[0])
            by_host.setdefault(cur[3], set()).add(cur[0])
    ms, pend = _Q.rows_left(q["state"], rows, None)
    if ms is None and os.path.exists(q["state"]):
        print("读不到状态目录 %s" % q["state"])
        return 2
    pend = _Q.first_rows(pend)
    pend = [(n, c) for n, c in pend.items() if n not in running]
    skip = list(skip.values())
    apart, todo = [], []
    dw = fit_deps(p, q, rows, hist, now)
    waiters = dw.dep_waiters()
    for n, c in pend:
        h = _Q.job_of(n, c)
        dep = dw.dep_block(dict(h, project=q["project"], name=n), now)    # 前置都满足了（after= 跑成功、afterany= 跑完）的照常分，同真放行
        ws = sorted(set(x if p_ == q["project"] else ("他项任务" if project else "%s/%s" % (p_, x)) for p_, x in waiters.get((q["project"], n), ())))
        what = ("占位" if _C.is_hold(n) else "成组 gang=%s" % h["gang"] if h["gang"] else dep[1] if dep
                else "%s 写了 after= 等着它" % "、".join(ws)[:200] if ws else None)
        (apart if what else todo).append((n, c, what))
    print("清单 %s（%s，项目 %s）：还会跑 %d 行%s" % (path, "登记在 %s 上" % reg[0] if reg else "还没登记", q["project"], len(pend),
                                             "，在跑 %s" % "、".join(sorted(running)) if running else ""))
    if limit:
        print("总并发 %d · 每机最多 %d" % (q["par"], limit))
    elif (q.get("par") or 1) > 1:
        print("这条清单写了 par=%d：登记的那台上同时最多跑 %d 行，卡有余量时 worker 自己补，不用为这台拆清单（下面算的是还能再开几条车道）" % (q["par"], q["par"]))
    if apart:
        if len(apart) > 3:
            shown = "、".join("%s（%s）" % (n, w) for n, _, w in apart[:3])
            print("不分的 %d 行（留在原处）：%s 等共 %d 行" % (len(apart), shown, len(apart)))
        else:
            print("不分的 %d 行（留在原处）：%s" % (len(apart), "、".join("%s（%s）" % (n, w) for n, _, w in apart)))
    if skip:
        print("没算：" + "；".join(skip))
    if not fhs:
        print("没有能算的主机")
        return 2
    for fh in fhs:
        fh.other = _P.other_load(fh.st, q["project"])
        fh.pre = fh.card_lines(q["project"])      # 卡的样子是开车道之前的（非本项目任务脱敏）
        used = len(by_host[fh.host])
        if _P.per_host_full(limit, used):
            fh.why = _P.per_host_wait(limit, used)
    # 整条清单的试放还要计入其他主机的 current、PID 0 和本轮已选行。
    busy = {}
    def pool_key(h):
        return q["_hosts"].get(h) if joint else q.get("shared")
    for host, names in by_host.items():
        busy.setdefault(pool_key(host), set()).update(_P.base_name(n) for n in names)
    left = list(todo)
    skipped = []
    while left and (not limit or len(running) + len(todo) - len(left) - len(skipped) < q["par"]):
        n, c, _ = left[0]
        ng_need = _Q.job_of(n, c)["ngpu"]
        ordered = _S.eligible_hosts(fhs, ng_need, lambda f: len(f.cards), explain=True,
                                    joint=pref, policy=lambda f: f.pol, project=q["project"],
                                    tie=lambda f: (len(f.lanes), f.other["running"] + f.other["queued"], f.other["until"] or 0.0))

        guarded = []
        def probe(fh):
            used = len(by_host[fh.host]) + len(fh.lanes)
            if _P.per_host_full(limit, used):
                fh.why = _P.per_host_wait(limit, used)
                return None
            r, e, x = fh.req(q, n, c, None)
            code = fh.admission(r, x) or _RT.canary_block(r.get("_canary"), busy[pool_key(fh.host)])
            if code:
                guarded.append(code)
                fh.why = "%s：%s" % (n, _RT.guard_reason(r, code, _S.WHY[code][1]))
                return None
            if joint and not host_can_hold(fh.st, q["shared"], q["project"], key, n, now=now, dur_min=x.get("cut"),
                                           known=x["dur"] is not None, joint_q=q, admit_min=x.get("admit_min"), scratch=x.get("scratch")):
                return None
            say, why = fh.open(r, e, x, now)
            if say:
                _RT.canary_block(r.get("_canary") or _P.base_name(n), busy[pool_key(fh.host)], reserve=True)
                fh.say.append("  %s ← 卡 %s：%s" % (n, ",".join(map(str, fh.lanes[-1][1])), say) if x["ngpu"] else "  %s（不用 GPU）：%s" % (n, say))
                return fh
            fh.why = "%s：%s" % (n, why)
        if _S.select_placement(ordered, probe) is None:
            if not guarded:
                break
            skipped.append(left.pop(0))
            continue
        left.pop(0)
    left = skipped + left
    for fh in fhs:
        hint = _P.other_load_text(fh.other, now=now, show_until=True)
        print("== %s%s ==" % (fh.host, "（%s）" % hint if hint else ""))
        for x in fh.pre:
            print("  " + x)
        if fh.lanes:
            print("  可再开 %d 条车道：" % len(fh.lanes))
            for x in fh.say:
                print("  " + x)
        if fh.why:
            print("  %s不再开：%s" % ("" if fh.lanes else "一条也", fh.why))
    got = sum(len(fh.lanes) for fh in fhs)
    if limit:
        print("合计可再开 %d 行" % got)
    elif joint:
        print("联合清单由各池逐行认领，不用拆清单。当前资源试放可容纳 %d 行，实际并发受 par 限制。" % got)
    elif got:
        tail = "余 %d 行（%s…）留原清单或均摊" % (len(left), left[0][0]) if left else "无剩余行"
        print("合计可再开 %d 条车道（本机调 par=N，跨机剪行并 worker add，见 lists.md）；%s" % (got, tail))
    else:
        print("此刻哪台都不再开车道：%s" % ("这些行排在已有车道后面" if todo else "没有能分的行"))
    return 0
