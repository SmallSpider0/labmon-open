"""推演：同伴放行试算与容量恢复。"""
from typing import Optional
from . import res_index as _R
from .. import common as _C, crash as _CR, keepalive as _K, pure as _P, sched as _S
from ..pure import _fin, _norm_cr_spec, _rel_t1
from .base import _apply_sim_gates, _check_budget, _iint, _init_card_cap, _init_ufull, _util_gate_mode, ext_paused
from .rate import _cr_sig, _cut_bar_retry, _dur_cut_on, _prefer_cards, _ps_cr_of, _ps_dur_info
from .snapshot import _apply_ext_reg, _norm_ext_reg, _restore_clock, _room_count
from .wake import HostVersions, count
from .snapshot import room_key, shared_room, sim_snapshot  # noqa: F401


_UNSET = object()


class _RoomHost:
    """积压推演里的一台消费者：shared_room 拼回的快照（形状同 Worker.snapshot，字段见 sched._place）。本机 plan 的各行原样当在跑的，
    积压排上的按 acct_job 记账加进来；放不放得下全由 place 判（place 方法），支持按目标机型号 model 查表估时（#920）。"""

    def __init__(self, v, drop_book=False, work=None):
        self.work = work
        cards = v.get("cards") or ()
        mem = v.get("mem")
        km = v.get("keep") if isinstance(v.get("keep"), dict) else {}
        hm = v.get("hw") if isinstance(v.get("hw"), dict) else {}
        ocpu_v = float(v["ocpu"]) if (_fin(v.get("ocpu")) and float(v["ocpu"]) > 0) else None
        card_rows = []
        for i, tot, fr, f in cards:
            tot_f = float(tot)
            hv = hm.get(str(i))
            has_vq = _fin(hv) and float(hv) > tot_f + 1e-6
            hw_f = float(hv) if has_vq else tot_f
            card_rows.append({
                "i": i, "uuid": "c%d" % i, "total": hw_f, "hw_total": hw_f, "free": float(fr),
                "keep": float(km[str(i)]) if (_fin(km.get(str(i))) and float(km[str(i)]) > 0) else 0.0,
                **({"vram_cap": tot_f} if has_vq else {}),
                "other": 0.0, "ka": "k" in f,
                "backend": "mps" if "m" in f else "rocm" if "r" in f else None, "unacct_busy": "x" in f,
                "unacct_mb": _C.UNACCT_VRAM_MB if "v" in f else 0.0,
            })
        ext_ours = [
            {"name": str(ex[0] or "旧任务"), "gpus": ["c%d" % i for i in ex[1] if _iint(i)], "hold": False}
            for ex in v.get("ext_ours") or ()
            if isinstance(ex, (list, tuple)) and len(ex) >= 2 and isinstance(ex[1], (list, tuple))
        ]
        self.versions: Optional[HostVersions] = None
        self.reserved = {}
        self.steps = v["steps"] if isinstance(v.get("steps"), dict) else {}
        self.repairs = dict(v.get("repairs") or {})  # 已发布的预约。at 每次探测只复制届时仍有效的部分
        self.S: dict = {"scratch_room": v.get("scratch_room"), "scratch_margin": v.get("scratch_margin"),
                  "pol": _P.limit_view(v), "cards": card_rows, "gpu_blocked": bool(v.get("gpu_blocked")),
                  "ngpus": v.get("ng"), "os": v.get("os"), "room": mem and mem[0], "margin": mem[1] if mem else 0.0, "limit": mem and mem[2],
                  "mem_anon": v.get("mem_anon"), "ram_shrink_off": v.get("ram_shrink_off"),
                  "cpu_cap": v.get("cap"), "cpu_room": v.get("cpu"), "jobs": [], "ext": ext_ours, "gp": [], "cpu": ocpu_v, "tags": dict(v.get("tags") or {}),
                  "holds": {}, "owner": {"c%d" % i for i, _, _, f in cards if "o" in f}, "unacct": {"c%d" % i for i, _, _, f in cards if "u" in f},
                  "unacct_info": {"c%d" % i: {"busy": True} for i, _, _, f in cards if "x" in f},
                  "ext_busy": {"c%d" % i for i, _, _, f in cards if "e" in f},
                  "ext_theirs": {"c%d" % i for i, _, _, f in cards if "t" in f}, "who": "对方",
                  "kept": bool(v.get("kept")), "guest": bool(v.get("kept") or v.get("guest")),
                  "ufull_init": {}, "sim_util_gate": True, "par_t": {}, "par_hi": {},
                  "cut": tuple(v["cut"]) if v.get("cut") else None, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}
        self.renew_resume = v.get("renew_resume")
        self.model = v.get("model")
        self.ext_reg = _norm_ext_reg(v.get("ext_reg"))
        self.ext_t = float(self.ext_reg[0]) if self.ext_reg else None
        self._S_reg = None
        uf_cards = {"c%d" % i for i, _, _, f in cards if "f" in f}
        self.ext_n = max(int(v.get("ext_n") or 0) or len(self.S["owner"] | self.S["unacct"]), 1 if (self.ext_reg and self.ext_reg[4]) else 0)
        self.own, self.waiters = [], {}      # waiters {(项目, 积压任务): (在等它的本机行下标…)}
        hw = v.get("hw_vram")
        self.hw_vram = (float(hw) if isinstance(hw, (int, float)) and not isinstance(hw, bool) and hw > 0
                        else (min((c.get("total") or 0.0) for c in self.S["cards"]) / 1024.0 if self.S["cards"] else None))
        self.nrun = _room_count(v, "nrun")
        rh_map = v.get("ram_hint") if isinstance(v.get("ram_hint"), dict) else {}
        et_map = v.get("est_t1") if isinstance(v.get("est_t1"), dict) else {}
        ju_map = v.get("job_util") if isinstance(v.get("job_util"), dict) else {}
        rc_map = v.get("reclaim") if isinstance(v.get("reclaim"), dict) else {}
        vr_set = set(v.get("vrel") or ()) if isinstance(v.get("vrel"), list) else set()
        d0_map = v.get("ps_d0") if isinstance(v.get("ps_d0"), dict) else {}
        pk_map = v.get("ps_k") if isinstance(v.get("ps_k"), dict) else {}
        cr_map = v.get("ps_cr") if isinstance(v.get("ps_cr"), dict) else {}
        pr_map = v.get("proj") if isinstance(v.get("proj"), dict) else {}
        live_cards = v.get("live_cards") if isinstance(v.get("live_cards"), dict) else {}
        self.unk_n = 0
        self.own_index = {}  # 原行号 → 过滤坏行后的下标；旁表按原行号读取，推演按 own 下标访问
        nkeep = _room_count(v, "nkeep")
        cut_n = nkeep if nkeep is not None and nkeep >= (self.nrun or 0) else self.nrun
        for n, y in _P.decode_room_jobs(v.get("jobs"), cut_n if drop_book else None):
            self.own_index[n] = len(self.own)
            gs = ["c%d" % i for i in y["gpus"]]
            rh = rh_map.get(str(n))
            u_y = {"cores": 0.0} if y["idle"] else {}
            if isinstance(rh, (list, tuple)) and len(rh) >= 2:
                u_y = dict(u_y, ram_peak=float(rh[1]))
                y["ram_src"] = rh[0]
            et = et_map.get(str(n))
            extra_y = {"scratch": (v.get("scratch") or {}).get(str(n), 0.0)}
            if y["t1"] is None and _fin(et):
                extra_y["est_t1"], extra_y["est_end"] = float(et), True
                if not y["hold"]:
                    self.unk_n += 1
            jv = ju_map.get(str(n))
            if _fin(jv) and float(jv) > 0:
                extra_y["util"] = float(jv)
            rvs = rc_map.get(str(n))
            if isinstance(rvs, list):
                cleaned_r = []
                for e in rvs:
                    if isinstance(e, (list, tuple)) and len(e) >= 3 and _fin(e[0]) and _fin(e[2]):
                        cleaned_r.append([float(e[0]), e[1], float(e[2])])
                        if e[1] == "vram" and len(e) >= 4 and _fin(e[3]) and float(e[3]) > 0:
                            extra_y["_vtail_s"] = float(e[3])
                if cleaned_r:
                    extra_y["reclaim"] = cleaned_r
            if n in vr_set:
                extra_y["vrel"] = True
            d0_v = d0_map.get(str(n))
            if _fin(d0_v) and float(d0_v) > 0:
                extra_y["_ps_d0"] = float(d0_v)
            pk_v = pk_map.get(str(n))
            if isinstance(pk_v, dict):
                km = {int(k): float(fv) for k, fv in pk_v.items() if str(k).isdigit() and _fin(fv) and float(fv) > 0}
                if km:
                    extra_y["_ps_k"] = km
            cr_n = _norm_cr_spec(cr_map.get(str(n)))
            if cr_n is not None:
                extra_y["_ps_cr"] = cr_n
            pr_y = pr_map.get(str(n))
            fair = (v.get("fair_jobs") or {}).get(str(n))
            if fair:
                extra_y.update(_P.fair_fields(fair), pool=fair.get("pool"))
            clock = (v.get("run_clocks") or {}).get(str(n))
            if clock:
                _restore_clock(clock, extra_y, u_y, gs)
            n_cards = live_cards.get(str(n))
            if y["hold"] or n in vr_set:
                n_cards = 0.0
            elif not _fin(n_cards):
                vr_l = y["vram"]
                vr = sum(vr_l) / (1024.0 * len(gs)) if gs and isinstance(vr_l, list) else 0.0
                n_cards = _S.card_share(y["ngpu"], vr, y.get("excl"), self.hw_vram, _S.snap_ngpus(self.S), jv)
            identity = (v.get("run_lanes") or {}).get(str(n))
            self.own.append(dict(y, key="_room%d" % n, lane=identity, list_id=identity, project=pr_y if isinstance(pr_y, str) and pr_y else None,
                                 gpus=gs, vram=dict(zip(gs, y["vram"])), hold=bool(y["hold"]),
                                 use=u_y, cards=n_cards, **extra_y))
            for p, w in y.get("wait") or ():
                self.waiters[(p, w)] = self.waiters.get((p, w), ()) + (self.own_index[n],)
        if self.nrun is not None:
            self.nrun = sum(i < self.nrun for i in self.own_index)
        _init_ufull(self.S, self.own, uf_cards, limit=self.nrun)
        self.card_cap = {"c%s" % k: int(val) for k, val in v["cc"].items() if str(k).isdigit() and _iint(val) and val > 0} if isinstance(v.get("cc"), dict) else None
        self._cu_raw = {"c%s" % k: float(val) for k, val in v["cu"].items() if str(k).isdigit() and _fin(val)} if isinstance(v.get("cu"), dict) else {}
        self.cap_init_lanes, self.cap_until, self.cap_self_lanes, self._cc_ready = {}, dict(self._cu_raw), set(), False
        self.jobs, self.ends_at, self.ver, self.memo, self.why, self.code, self.firm, self.res = [], [], 0, {}, None, None, True, False
        self._cap_stamp, self._cap_waits = None, {}
        self.reset_index()
        self.expired = float("inf")

    def future(self, t):
        if self.index:
            return [at for at in self.index.starts if at > t]
        return sorted(y["t0"] for y in self.own if y["t0"] is not None and y["t0"] > t)

    def instant(self, t):
        return not (self.waiters or self.repairs or self.S["cut"] or any((y["t0"] or t) > t for y in self.own))

    @staticmethod
    def _cap_key(x):
        if x.get("hold") or x.get("per_host") or x.get("wpar_lim") is not None or x.get("gpar"):
            return
        if (x.get("dur") or 0) > 0:
            allowed = x.get("allowed")
            return (x.get("lane") or x["key"], x["ngpu"], None if allowed is None else tuple(allowed),
                    x.get("cap_new"), x.get("par"), x.get("par_lvl"))

    def _note_gate(self, x, t):
        if self.code != "card_cap" or not self.instant(t):
            return
        # 并行观察窗也看空卡，增删留卡不会推进占用版本。
        if self._cap_stamp != (t, self.ver, self.reserved):
            self._cap_stamp = t, self.ver, self.reserved.copy()
            self._cap_waits.clear()
        key = self._cap_key(x)
        if key:
            self._cap_waits[key] = self.why

    def cap_wait(self, x, t):
        """同刻同车道的卡数门槛与行名、耗时无关。未来占位和依赖跳过会改变可见任务。"""
        if self._cap_stamp == (t, self.ver, self.reserved):
            return self._cap_waits.get(self._cap_key(x))

    def probe(self, x, t, end=None, **kw):
        why = self.cap_wait(x, t)
        if why:
            self.why, self.code, self.firm, self.res = why, "card_cap", True, False
            return
        return self.place(x, t, end, **kw)

    def reset_index(self):
        self.index = _R.index(self)

    def released(self, dirty, done, changed, own):
        if self.index and (dirty or done or changed or own):
            self.index.changed(dirty, reset=True)

    def init_cc(self, now):
        self.cap_init_lanes, self.cap_until = _init_card_cap(self.own, self.card_cap, self._cu_raw, now, limit=self.nrun)
        self.cap_self_lanes = {next(iter(ls)) for ls in self.cap_init_lanes.values() if len(ls) == 1}
        self._cc_ready = True
        if self.index:
            self.index.line = None

    def _base_snap(self, t) -> dict:
        if self.ext_reg and t >= self.ext_t:
            if self._S_reg is None:
                s0 = self.S
                s2 = dict(s0, cards=[dict(c) for c in s0["cards"]], owner=set(s0["owner"]), unacct=set(s0["unacct"]),
                          unacct_info=dict(s0.get("unacct_info") or {}))
                for sk in ("ext_busy", "ext_theirs"):
                    if isinstance(s0.get(sk), set):
                        s2[sk] = set(s0[sk])
                _apply_ext_reg(s2, self.ext_reg)
                self._S_reg = s2
            return self._S_reg
        return self.S

    def ext_paused(self, t):
        return ext_paused(self.ext_reg, t)

    def apply_ext_reg(self, t):
        if not self.ext_reg or t < self.ext_t:
            return False
        self.S = self._base_snap(t)
        self._S_reg = self.ext_reg = self.ext_t = None
        self.ver += 1
        self.memo.clear()
        return True

    def times(self):
        """本机 plan 的各行释放、稳态回收与外部占用回归事件时刻：积压推演的事件。"""
        ts = [at for y in self.own if (at := _rel_t1(y)) is not None]
        if self.renew_resume:
            ts.append(self.renew_resume)
        ts += [ev[0] for y in self.own for ev in (y.get("reclaim") or ())]
        return ts + self._gates()

    def _gates(self):
        ts = []
        ts.extend(h["until"] for h in self.repairs.values())
        ts.extend(last + _C.PAR_STEP_S for last in self.S["par_t"].values())
        if self.ext_t is not None:
            ts.append(self.ext_t)
        ts += [u for u in self.cap_until.values() if _fin(u)]
        return ts

    def skip(self, x):
        """放积压行 x 时不算占用的本机 plan 行（下标）：它们（直接或隔几层 after=）在等 x，本来就要 x 跑完才开跑；
        算进去就成了依赖反馈，几遍推演越推越晚（Codex 审查 P2）。对别的积压行它们照常占着（第四次复盘）。"""
        return self.waiters.get((x.get("project"), x.get("name")), ())

    def active_at(self, t):
        if t >= self.expired:
            return []
        return [_S.reclaimed_job(y, t) for y in self.own if (y["t0"] is None or y["t0"] <= t) and ((at := _rel_t1(y)) is None or at > t)]

    def _jobs_at(self, t, end, sk):
        own = () if t >= self.expired else self.own
        if sk:
            own = [y for n, y in enumerate(own) if n not in sk]
        rows = [_S.reclaimed_job(y, t) for y in own if ((at := _rel_t1(y)) is None or at > t)
                and (end is None or y["t0"] is None or y["t0"] < end)]
        if self.jobs:
            self._append_jobs(rows, t, end)
        return rows

    def _append_jobs(self, rows, t, end):
        # 已放行行由活动堆维护。遇到回收、未来释放或结束边界时逐行判。
        if end is None or (self.index and (self.jobs[-1]["t0"] or t) <= t < end):
            if self.versions and (not self.versions.events.heap or self.versions.events.heap[0][0] > t + 1e-9):
                rows.extend(self.jobs)
                return
            self._remaining(rows, t)
            return
        rows.extend(_S.reclaimed_job(y, t) for y in self.jobs if ((at := _rel_t1(y)) is None or at > t)
                    and (y["t0"] is None or y["t0"] < end))

    def _remaining(self, rows, t):
        for y in self.jobs:
            at = y["t1"] if y["t1"] is not None else _rel_t1(y)
            if at is None or at > t:
                rows.append(_S.reclaimed_job(y, t) if y.get("reclaim") else y)

    def at(self, t, end=None, x=None, readonly=False):
        """t 起跑、end 前跑完的一行眼里的快照（#920/#921）。"""
        S, sk = self._base_snap(t), self.skip(x) if x is not None else ()
        S["jobs"] = self.index.snapshot(self, t, end, sk, readonly) if self.index else self._jobs_at(t, end, sk)
        S["holds"], S["gholds"] = _CR.active(self.repairs, t), {}
        if self.reserved:
            S["holds"].update(self.reserved)
        return S

    def spec_for(self, x, cache=None):
        """按目标物理机型号 self.model 适配任务 x 的 dur / cut / c_ref（#920/#962）。"""
        curve = x.get("durk")
        if x.get("hold") or not self.model or not getattr(curve, "_has_model", False):
            return x
        dur, cut, ref = x.get("dur"), x.get("cut"), x.get("c_ref", 1.0)
        # 与分档时长共用求解器缓存。空元组表示原规格，无需复制当前行。
        key = ("spec", id(curve), self.model, dur, cut, frozenset(ref.items()) if isinstance(ref, dict) else ref)
        diff = cache.get(key) if cache is not None else None
        if diff is None:
            dm, dc, _ = _ps_dur_info(curve, 1, self.model, dur, cut, cache, fallback_cr=ref)
            cr = _ps_cr_of(curve, dm, self.model, cache, fallback_cr=ref)
            diff = (dm, dc, cr) if dm != dur or dc != cut or _cr_sig(cr) != _cr_sig(ref) else ()
            if cache is not None:
                cache[key] = diff
        if not diff:
            return x
        dm, dc, cr = diff
        result = dict(x, dur=dm, cut=dc)
        if cr is None:
            result.pop("c_ref", None)
        else:
            result["c_ref"] = cr.copy() if isinstance(cr, dict) else cr
        return result

    def place(self, x, t, end=None, _spec_done=False, cache=None, gpu_cpu_dyn=0.0, bar_u=None, indices=None, exact=False):
        """x 此刻在这台放不放得下（准入核心 place 判）：返回 (快照, 卡, 预计结束) 或 None（原因记在 why）。"""
        count(self.work, "place_calls")
        if self.ext_paused(t):
            self.why, self.code, self.firm, self.res = "借来的主机：对方超出预留，暂不放行", "ext_gpu", True, False
            return None
        xh = x if _spec_done else self.spec_for(x, cache=cache)
        if (xh["dur"] is not None and not _fin(xh["dur"])) or (end is not None and not _fin(end)):
            self.why, self.code, self.firm, self.res = "预计时长无效", None, False, False
            return None
        e = end if end is not None else None if xh["dur"] is None else t + xh["dur"] * 60
        self.firm = True
        if self.card_cap and not self._cc_ready:
            self.init_cc(t)
        while True:
            _check_budget()
            S = self.at(t, e, xh, True)
            xh_c, gate_code, why_g = _apply_sim_gates(xh, S, t, card_cap=self.card_cap,
                                              cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes)
            if xh_c is None:
                self.why, self.code, self.res = why_g, gate_code or "card_cap", False
                self._note_gate(x, t)
                return None
            if indices:
                xh_c = _prefer_cards(xh_c, indices, S, cache, self.model, exact=exact)
            cs, why, res = _S.evaluate_candidate(xh_c, S, t, dyn=gpu_cpu_dyn)
            if cs is None:
                self.why, self.code, self.res = why, S.get("code"), bool(res)
                return None
            self.firm, self.res = False, False
            if end is not None:
                return S, cs, end
            cut_u = S.get("cut")
            # 空卡沿用 _fit 的首次屏障判定。拼卡直接复核有效分钟数，避免从绝对时刻反算丢精度。
            limit = bar_u if cs else None
            if cut_u or S["holds"] or limit is not None:
                cs, d, _, fcode, fwhy, fres = _cut_bar_retry(xh_c, S, t, cs, cut_u=cut_u, bar_u=limit,
                                                             model=self.model, cache=cache)
                if cs is None:
                    self.why, self.code, self.res = fwhy, fcode or "cut", bool(fres)
                    return None
            else:
                d, _ = _dur_cut_on(xh_c, S, cs, model=self.model, cache=cache)
            t1 = None if d is None else t + d * 60
            if t1 is not None and not _fin(t1):
                self.why, self.code = "预计时长无效", None
                return None
            if e is None or (t1 is not None and t1 <= e):
                return S, cs, t1
            e = t1

    def _events(self, xh, t, end_lim, events):
        if events is _UNSET and self.index:
            events = self.index.window(self, xh, t, end_lim)
        if events is not _UNSET and events is not None:
            return (), events
        live = self._live(xh, t)
        times = [_rel_t1(y) for y in live]
        times.extend(ev[0] for y in live for ev in y.get("reclaim") or ())
        times.extend(self._gates())
        return live, {u for u in times if u is not None and t < u <= end_lim}

    def _live(self, xh, t):
        sk = set(self.skip(xh))
        live = [y for n, y in enumerate(self.own) if n not in sk and ((at := _rel_t1(y)) is None or at > t)]
        live += [y for y in self.jobs if (at := _rel_t1(y)) is None or at > t]
        return live

    def reservation(self, x, t, end_lim, cache, key):
        idx = self.index
        events = idx.window(self, x, t, end_lim) if idx and key is not None else None
        stamp = None
        if events is not None and idx:
            if not events:
                count(self.work, "ready_pruned")
                return None
            stamp = idx.witness(self, x, events[0])
            if stamp is not None and idx.confirmed.get(key) == stamp:
                count(self.work, "ready_hits")
                return 0, float(events[0] - t)
        count(self.work, "ready_calls")
        rt = self.ready_at(x, t, end_lim, cache, events)
        if idx and events and stamp is not None and rt == (0, float(events[0] - t)):
            idx.confirmed[key] = stamp
        return rt

    def _probe_event(self, xh, ev_t, cache):
        count(self.work, "ready_probes")
        return self.place(xh, ev_t, _spec_done=True, cache=cache) is not None

    def ready_at(self, x, t, end_lim, cache=None, events=_UNSET):
        """沿本机未结束任务释放点与稳态回收事件前瞻最早可满足等待，返回 (0, wait_s)/(1, unk_n)/None（#920/#921）。"""
        sv = (self.why, self.code, self.firm, self.res)
        try:
            xh = self.spec_for(x, cache=cache)
            if xh["dur"] is not None and not _fin(xh["dur"]):
                return None
            live, evs_set = self._events(xh, t, end_lim, events)
            # 这里只裁去已经到点的事件，实际时长留给选卡时复核。
            cut_u = None if xh["hold"] else self.S.get("cut")
            if cut_u and _P.cut_block(t, cut_u, 0):
                return None
            evs = sorted(ev for ev in evs_set if not cut_u or not _P.cut_block(ev, cut_u, 0))
            for ev_t in evs:
                if self._probe_event(xh, ev_t, cache):
                    return (0, float(ev_t - t))
            unk = [y for y in live if _rel_t1(y) is None and not y.get("hold") and not _C.idle_job(y)]
            unk_ext = [ex for ex in (self.S.get("ext") or ()) if isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex)]
            if unk or unk_ext:
                known = [y for y in live if _rel_t1(y) is not None]
                hold_ext = [ex for ex in (self.S.get("ext") or ()) if not (isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex))]
                unk_n = len(unk) + len(unk_ext)
                for ev_t in [t] + evs:
                    if self.ext_paused(ev_t):
                        continue
                    S0: dict = dict(self._base_snap(ev_t), ext=hold_ext)
                    xh_u = xh
                    e = None if xh_u["dur"] is None else ev_t + xh_u["dur"] * 60
                    while True:
                        _check_budget()
                        S0["jobs"] = [_S.reclaimed_job(y, ev_t) for y in known if _rel_t1(y) > ev_t and (e is None or y["t0"] is None or y["t0"] < e)]
                        S0["holds"], S0["gholds"] = {}, {}
                        ug_u = _util_gate_mode(xh_u, S0["jobs"])
                        cs_u = _S.place(dict(xh_u, _util_gate=ug_u) if ug_u else xh_u, S0, ev_t)[0]
                        if cs_u is None:
                            break
                        if not cut_u:
                            return (1, unk_n)
                        cs_u, d_u, _, _, _, _ = _cut_bar_retry(dict(xh_u, _util_gate=ug_u) if ug_u else xh_u, S0, ev_t, cs_u,
                                                               cut_u=cut_u, model=self.model, cache=cache)
                        if cs_u is None:
                            break
                        t1_u = None if d_u is None else ev_t + d_u * 60
                        if t1_u is not None and not _fin(t1_u):
                            break
                        if e is None or (t1_u is not None and t1_u <= e):
                            return (1, unk_n)
                        e = t1_u
            return None
        finally:
            self.why, self.code, self.firm, self.res = sv

    def until(self, t):
        """t 之后这台第一次腾出资源或触发稳态回收的时刻（没有为无穷）：放不下的行到那时再试。"""
        if self.index:
            return self.index.until(self, t)
        return min((u for u in self._times() if u > t), default=float("inf"))

    def _times(self):
        ts = self.times() + [at for y in self.jobs if (at := _rel_t1(y)) is not None]
        ts += [ev[0] for y in self.jobs for ev in (y.get("reclaim") or ())]
        return ts


def joint_host_pool(st, q, host):
    """预约和联合推演只采纳登记允许且当前执行池一致的同伴。"""
    pool = q["_hosts"].get(host)
    return pool if pool and (st.get("share") or {}).get("pool") == pool else None


def shared_list_rows(st, q, paths=None):
    """按规范路径匹配。单次查询按需扫描，批量采集按同伴建索引，同路径保留上报顺序。"""
    rows = st.get("shared_lists") or ()
    if paths is None:
        return (x for x in rows if _P.same_list(q, x.get("root"), x.get("jobs")))
    if not q.get("root") or not q.get("jobs"):
        return ()
    if id(st) not in paths:
        index = paths[id(st)] = {}
        for x in rows:
            index.setdefault(_P.list_key(x.get("root"), x.get("jobs")), []).append(x)
    return paths[id(st)].get(_P.list_key(q["root"], q["jobs"]), ())


def consumer_list(st, q, host, paths=None):
    """推演和多机试放只采纳同一清单、同代授权、同执行池的消费者。"""
    meta = q.get("joint")
    if not _P.consumes(st, q["shared"], q["project"] if meta else None, joint=meta) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return None
    row = next(iter(shared_list_rows(st, q, paths)), None)
    if not row or row.get("drain") or bool(row.get("joint")) != bool(meta):
        return None
    if meta and (row.get("joint") != q["key"] or row.get("generation") != q["generation"]
                 or not joint_host_pool(st, q, host)):
        return None
    return row


def host_can_hold(st, pid, project, list_pk=None, name=None, *, now=None, dur_min=_UNSET, known=True, joint_q=None, admit_min=None, scratch=0.0, requeue=False):
    """共有算力池/域单点预约排空（#798/#908）的候选主机资格唯一判定：
    主机状态 st 健康且正在消费来源 pid 下项目 project 的共享清单、已报 shared_room，无满盘闸门（disk_gate）、
    内存闸门（gate）、借用整机退让（guest.block）或挡住该项目的持久临时指令（drain / pause / guest target / 已过或不足以跑完的 deadline），
    且该清单与该行在 st 上未被整条阻塞或行级前置条件挡住（shared_lists.drain / !take、waiting 的 miss / held / dep / elsewhere）时返回 True。"""
    # 仅有在跑行时没有积压推演快照。移池用同一轮状态中的策略，资源由 FitHost 实测复核。
    if not isinstance(st, dict) or not (st.get("room") if requeue else st.get("shared_room")):
        return False
    if (joint_q or {}).get("per_host") and _P.PER_HOST_CAP not in (st.get("caps") or ()):
        return False
    view = st if requeue else peer_room(st)
    if scratch and not requeue and _S.scratch_block({"scratch": scratch}, dict(view or {}, jobs=[], brief=True)):
        return False
    if not view or _P.job_block(view, dict(name=name, admit_min=admit_min), project, joint_q or {"shared": pid}):
        return False
    pool = pid
    meta = joint_q.get("joint") if isinstance(joint_q, dict) else None
    if meta and isinstance(joint_q, dict):
        pool = joint_host_pool(st, joint_q, st.get("host"))
        if (not pool
                or (now is not None and now - (st.get("t") or 0) > _C.STATUS_STALE_S)):
            return False
    if not _P.consumes(st, pid, project, joint=meta) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return False
    if (st.get("disk_gate") or {}).get("on") or (st.get("gate") or {}).get("on"):
        return False
    if (st.get("guest") or {}).get("block"):
        return False
    raw_t = now if now is not None else st.get("t")
    t_ref = float(raw_t) if _fin(raw_t) and raw_t > 0 else 0.0
    overrides = [o for o in st.get("overrides") or () if isinstance(o, dict)]
    if _P.override_hit(overrides, project, t_ref, shared=pool, skip_deadline=True):
        return False
    cut = _P.cutoff(o for o in overrides if _fin(o.get("at")) and o["at"] > 0)
    if cut:
        # 未传时长只核截止是否已到；明确传 None 表示无估时，须看所有截止的许可。
        if dur_min is not _UNSET and dur_min is not None and not _fin(dur_min):
            return False
        if dur_min is _UNSET or (not t_ref and dur_min is not None):
            dur_min = 0
        if _P.cut_block(t_ref, cut, dur_min, known=known):
            return False
    if list_pk:
        for sl in st.get("shared_lists") or ():
            if isinstance(sl, dict) and sl.get("pool") == pid and _P.path_key(_P.list_path(sl.get("root"), sl.get("jobs"))) == list_pk:
                if meta and isinstance(joint_q, dict) and (sl.get("joint") != meta["id"] or sl.get("generation") != joint_q["generation"]):
                    return False
                if sl.get("drain") or not (sl.get("take") or (sl.get("idle_claim") if requeue else sl.get("empty"))):
                    return False
                break
        else:
            if meta:
                return False
        for w in st.get("waiting") or ():
            if not isinstance(w, dict) or w.get("kind", "queue") != "queue":
                continue
            if not (w.get("root") and w.get("queue")):
                continue
            if _P.path_key(_P.list_path(w.get("root"), w.get("queue"))) != list_pk:
                continue
            wn = w.get("name")
            if wn is None:
                return False
            if name is not None and wn == name and (
                    w.get("miss") or w.get("held") or w.get("dep") or w.get("elsewhere")
                    or _P.policy_wait(w)):
                return False
    return True


def peer_room(st):
    """旧版同行可能同时发布旧房间和查询失败标志，不能据旧房间准入。"""
    view = st.get("shared_room")
    if st.get("job_limit_error") or (view and st.get("job_limit_revision") != view.get("job_limit_revision")):
        return None
    if view and "scratch_room" in view and _C.SCRATCH_CAP not in (st.get("caps") or ()):
        view = dict(view, scratch_room=None)
    if view and _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpu_blocked"):
        return dict(view, gpu_blocked=True)
    return view


def room_run_snap(st, t_ref):
    """将 peer 状态 st 还原为仅含此刻在跑任务与外部实况的 place 快照（#798）：
    复用 _RoomHost(shared_room)，按 nrun（旧版 worker 缺 nrun 时按 t0 <= t_ref + 1）剔除私有队列未来 plan 行，
    并补入 st.gpu_procs（外部进程与停不了的保活）、st.room.other_cpu 与 st.external，使 intruders 判定与真放行 100% 等价。"""
    view = peer_room(st)
    if not isinstance(view, dict):
        return None
    H = _RoomHost(view)
    if H.nrun is not None:
        raw_jobs = H.own[:H.nrun]
    else:
        raw_jobs = [y for y in H.own if y["t0"] is None or y["t0"] <= t_ref + 1.0]
    jobs = [y for y in raw_jobs if y["t1"] is None or y["t1"] > t_ref]
    uid_to_c = {}
    uid_to_i = {}
    for g in _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpus") or ():
        if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None:
            uid_to_c[g["uuid"]] = "c%d" % g["i"]
            uid_to_i[g["uuid"]] = g["i"]
    ka_stuck = (st.get("keepalive") or {}).get("stuck")
    gp = []
    for g in st.get("gpu_procs") or ():
        if not isinstance(g, dict):
            continue
        ow = g.get("owner")
        if ow == "other" or (ow == "keepalive" and _K.ka_card_stuck(ka_stuck, uid_to_i.get(g.get("uuid")))):
            gp.append(dict(g, uuid=uid_to_c.get(g.get("uuid"), g.get("uuid")), _j=None))
    if "external" in st:
        ext = []
        for e in st.get("external") or ():
            if not isinstance(e, dict):
                continue
            ext.append(dict(e, gpus=[uid_to_c.get(u, u) for u in (e.get("gpus") or ())], hold=bool(e.get("hold"))))
    else:
        ext = list(H.S.get("ext") or ())
    other_cpu = (st.get("room") or {}).get("other_cpu")
    unknown = "run_lanes" not in view or any(not y.get("list_id") for y in jobs)
    return dict(H.S, jobs=jobs, unknown_lanes=unknown, ext=ext, gp=gp, cpu=other_cpu, holds=dict(H.repairs), gholds={}, brief=True, sim_util_gate=False, ufull_init={})


def host_ready_wait(S_run, x, t_ref, *, immediate=False):
    """计算一台主机在仅含此刻在跑任务的快照 S_run 下，自其自身时钟参考时刻 t_ref 起预计最早何时能满足任务 x（#798）：
    复用 sched.place。immediate 只查此刻，失败返回 None。其余情况继续遍历已知结束事件点。
    返回：
    - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0.0 表示此刻立即可放行）；
    - (1, unk_n)：硬件、外部条件与已知任务截止约束（cut）均满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住；
    - None：本机硬件放不下（nofit_*）、外部进程占着（*_theirs / ext_gpu）、无卡、超推演视界或腾空前已过截止（cut）。"""
    if not S_run or (x.get("per_host") and S_run.get("unknown_lanes")):
        return None
    x_probe = dict(x, allowed=None, no_hold=None, hold_eta=None)
    cur_jobs = [y for y in (S_run.get("jobs") or ()) if y["t1"] is None or y["t1"] > t_ref]
    repairs = _CR.active(S_run.get("holds"), t_ref)
    S0 = dict(S_run, jobs=list(cur_jobs), holds=dict(repairs), gholds={}, brief=True)
    cs, _, res = _S.place(x_probe, S0, t_ref)
    if cs is not None:
        return (0, 0.0)
    if immediate or (not res and S0.get("code") not in ("tag", "crash_hold", "per_host")):
        return None
    unk = [y for y in cur_jobs if y["t1"] is None and not y.get("hold") and not _C.idle_job(y)]
    unk_ext = [ex for ex in (S_run.get("ext") or ()) if isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex)]
    hold_ext = [ex for ex in (S_run.get("ext") or ()) if not (isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex))]
    unk_n = len(unk) + len(unk_ext)
    if x_probe.get("excl") == "host" and not repairs:
        active = [y for y in cur_jobs if not y.get("hold") and not _C.idle_job(y)]
        if active or unk_ext:
            t_known = max((y["t1"] for y in active if y["t1"] is not None), default=t_ref)
            if t_known < t_ref:
                t_known = t_ref
            if t_known - t_ref > _C.FORECAST_S:
                return None
            if not unk_n:
                rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > t_known]
                Si = dict(S_run, jobs=rem, holds=dict(repairs), gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Si, t_known)
                if cs is not None:
                    return (0, float(t_known - t_ref))
                if Si.get("code") == "cut" or not rem:
                    return None
            else:
                # 未知与已知混跑（含未知时长旧队列 S_run["ext"]）：保留已知活跃任务最早腾空时刻 t_known 校验截止与外部约束，避免过截止主机误入未知档
                rem_k = [y for y in cur_jobs if y["t1"] is not None and y["t1"] > t_known]
                Se = dict(S_run, jobs=rem_k, ext=hold_ext, holds=dict(repairs), gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Se, t_known)
                if cs is not None:
                    return (1, unk_n)
                if Se.get("code") == "cut" or not rem_k:
                    return None
    times = sorted({y["t1"] for y in cur_jobs if y["t1"] is not None and y["t1"] > t_ref}
                   | {h["until"] for h in repairs.values()})
    for ev_t in times:
        if ev_t - t_ref > _C.FORECAST_S:
            break
        rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > ev_t]
        Si = dict(S_run, jobs=rem, holds=dict(repairs), gholds={}, brief=True)
        cs, _, _ = _S.place(x_probe, Si, ev_t)
        if cs is not None:
            return (0, float(ev_t - t_ref))
        if Si.get("code") == "cut":
            break
    if unk_n:
        # 乐观假设未知时长任务（含本方旧队列 S_run["ext"]）先结束，但保留全部已知在跑任务及其最早腾空时刻与截止约束（cut）
        known_only = [y for y in cur_jobs if y["t1"] is not None]
        for ev_t in [t_ref] + [u for u in times if u - t_ref <= _C.FORECAST_S]:
            rem_k = [y for y in known_only if y["t1"] > ev_t]
            Se = dict(S_run, jobs=rem_k, ext=hold_ext, holds=dict(repairs), gholds={}, brief=True)
            cs, _, _ = _S.place(x_probe, Se, ev_t)
            if cs is not None:
                return (1, unk_n)
            if Se.get("code") == "cut":
                break
    return None
