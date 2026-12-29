"""平台操作交接、会话摘要、续租与恢复判定。"""

from __future__ import annotations

import math
from typing import Any, Mapping, cast

LEASE_PERIOD_TOL_S = 600         # 同一租期期号 lease_end 的判定容差（秒，与 renew.py 的 kept 一致）
RECOVER_DOWN_TOL_S = 60          # 同一次掉线事件 down_since 的判定容差（秒，#321）
OP_GRACE_S = 240                 # 平台操作刚收尾或中途已发停/提请求后的交接宽限窗（4 分钟，覆盖容器重启与首次采集交接，#1150）
_OP_GRACE_KINDS = frozenset({"renew", "recover", "swap", "move", "open", "grab", "merge"})


def op_view(kind: str, *, names: Mapping[str | None, str], admin: bool = True, label_override: str | None = None) -> dict[str, str]:
    """在途平台操作与交接状态的唯一展示/脱敏口径（#562/#1150）：
    - 管理员保留完整操作类型与文案（有显式交接标签 label_override 时沿用，如“续租交接中”）；
    - 普通用户仅保留通用状态（renew → 续租中，其余平台操作统一脱敏为 maint / 维护中），不泄露他人隐私或管理调度细节。"""
    k = str(kind or "").strip()
    if admin:
        lbl = str(label_override or "").strip() or (f"{names.get(k, k)}中" if k else "平台操作中")
        return {"kind": k, "label": lbl}
    if k == "renew":
        return {"kind": "renew", "label": "续租中"}
    return {"kind": "maint", "label": "维护中"}


def _busy_ids(o: dict) -> set[str]:
    """主机登记和操作中新增的登记共用单机完成时刻。"""
    if not o.get("active"):
        return set()
    done = o.get("done_at")
    ids = {str(i) for key in ("ids", "extra_ids") for i in o.get(key) or [] if i}
    return ids.difference(done) if isinstance(done, dict) else ids


def _opt_ts(v: object) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def _same_period(end1: float | str | None, end2: float | str | None) -> bool:
    return bool(end1 and end2 and abs(float(end1) - float(end2)) < LEASE_PERIOD_TOL_S)


def _renew_skipped(ar: dict, sid: str, hid: str, end: float) -> bool:
    skips = ar.get("skip") or {}
    return any(_same_period((skips.get(k) or {}).get("lease_end"), end) for k in {sid, hid})


def _fleet_low_load(smp: dict, cfg: dict) -> bool:
    """组内他人机除保活外的 CPU / 内存是否处于低负载（复用 [fleet] share 阈值，避免误杀纯 CPU / 内存实验，#319）。"""
    if smp.get("share") is False:
        return False
    sh = cfg.get("share") or {"cpu": 0.3, "mem": 0.3}
    cr, cq = smp.get("cpu_real"), smp.get("cpu_quota")
    if cr is not None and cq and cr / cq >= sh.get("cpu", 0.3):
        return False
    mr = smp.get("mem_anon") if smp.get("mem_anon") is not None else smp.get("mem_real")
    mem = smp.get("mem")
    ml = (mem.get("limit") if isinstance(mem, dict) else None) or smp.get("mem_limit")
    if mr is not None and ml and mr / ml >= sh.get("mem", 0.3):
        return False
    return True


def _external_gpu_proc(status: dict) -> bool:
    return any(p.get("owner") not in ("job", "keepalive") and not p.get("ka")
               for p in status.get("gpu_procs") or () if isinstance(p, dict))


def _ignore_renew_lw(s: dict, cfg: dict | None, pid: str | None) -> bool:
    """温和续租是否忽略常规本地盘写入，不涉及不可自愈的文件依赖。"""
    return pid is not None or bool(s.get("mine") and (cfg or {}).get("auto_renew_ignore_mine_lw"))


def _tried_mode(ar: dict, sid: str, end: float, mode: str) -> dict | None:
    """取同一主机同一期号在指定段（gentle / force）的尝试记录；换期自动返回 None。"""
    rec = (ar.get("tried") or {}).get(sid)
    if not isinstance(rec, dict) or not _same_period(rec.get("lease_end"), end):
        return None
    sub = rec.get(mode)
    return sub if isinstance(sub, dict) else None


def _pending_grace_jobs(run_jobs: list[dict], prev_keys: set[str]) -> tuple[list[tuple[str, dict]], list[str]]:
    pending_jobs: list[tuple[str, dict]] = []
    skip_bnd: list[str] = []
    for j in run_jobs:
        smode = str(j.get("stop") or "boundary").strip()
        jname = str(j.get("name") or "?")
        if smode != "term" and not smode.startswith("file:"):
            skip_bnd.append(jname)
            continue
        t0_raw = j.get("t0")
        t0_s = (
            str(round(float(t0_raw)))
            if isinstance(t0_raw, (int, float)) and not isinstance(t0_raw, bool) and math.isfinite(float(t0_raw))
            else ""
        )
        jkey = f"{j.get('project') or ''}/{jname}:{j.get('pid')}:{t0_s}"
        if jkey in prev_keys:
            continue
        pending_jobs.append((jkey, j))
    return pending_jobs, skip_bnd


def _recover_risks(d: dict) -> set[str]:
    """冷备可能早于提交意图。仅有已启用的策略也需要先人工核对。"""
    pending = {sid for sid, rec in (d.get("policies") or {}).items() if rec.get("enabled")}
    pending.update(sid for sid, tr in (d.get("tried") or {}).items() if tr.get("ok") is not True)
    return pending.union(d.get("platform_fault") or {}, d.get("retry") or {})


def _pending_recover_ids(ar: dict, *, include_preflight: bool = False) -> set[str]:
    """定时唤醒和抢卡让路共用，冷却只控制查询时间，不解除原池优先权。"""
    pending = (ar["platform_fault"].keys() | ar["retry"].keys()) - ar["tried"].keys()
    if include_preflight:
        # 重启后未提交的准备记录由恢复巡检回收，在此之前普通单仍需让路。
        pending.update(sid for sid, tr in ar["tried"].items() if _unsent_preflight(tr))
    return pending - ar["skip"].keys() - ar["paused"].keys()


def _is_submit_hard_tripped(rec: dict | None) -> bool:
    """判断 tried 记录是否属于已发送/可能已发送提交的硬熔断（唯一实现，#1096）。
    兼容代码（可删：待全量节点 auto_recover.json 迁移为带 submit_sent 字段且 2027-06-01 后可删）：
    旧格式缺少 submit_sent 字段且 ok=False 的记录保守视为硬熔断，绝不自动清掉重提。"""
    if not isinstance(rec, dict) or not rec:
        return False
    if rec.get("submit_sent") is True:
        return True
    if rec.get("phase") in ("submitting", "submitted", "uncertain", "restoring", "succeeded"):
        return True
    if rec.get("ok") is None and rec.get("submit_sent") is not False:
        return True
    if "submit_sent" not in rec and rec.get("ok") is False:
        return True
    return False


def _is_unresolved_submit(rec: dict | None) -> bool:
    """判断 tried 记录是否属于尚未确认落地（ok 非 True）的已发提交硬熔断（唯一实现，#1150）：
    跨事件永久拦截自动拉起、自动续租（含临期强续）与借用归还暂缓，仅在确认新采样在线（online_at > submit_t）或人工善后后解除。"""
    return bool(isinstance(rec, dict) and rec.get("ok") is not True and _is_submit_hard_tripped(rec))


def _pending_fallback(tr: dict) -> bool:
    """新机登记接管后，源机仍可能有服务恢复熔断，但不再预留第二份资源。"""
    return bool(_is_unresolved_submit(tr) and (tr.get("tier") or 1) > 1 and tr.get("target_pool")
                and not (tr.get("new_sid") and tr.get("new_job_id")))


def _same_down(rec: dict | None, since: float | None) -> bool:
    return bool(isinstance(rec, dict) and rec.get("since") and since and abs(float(rec["since"]) - float(since)) < RECOVER_DOWN_TOL_S)


def _recover_warned(ar: dict, sid: str, since: float | None, kind: str) -> bool:
    prev = (ar.get("warned") or {}).get(sid)
    if not _same_down(prev, since):
        return False
    kinds = prev.get("kinds") if isinstance(prev.get("kinds"), list) else []
    return prev.get("kind") == kind or kind in kinds


def _unsent_preflight(tr: dict) -> bool:
    return tr.get("phase") == "preflight" and tr.get("submit_sent") is False


def _is_op_active_for(cur_op: dict | None, *ids: str) -> bool:
    if not isinstance(cur_op, dict) or not cur_op.get("active"):
        return False
    if str(cur_op.get("kind") or "").strip() not in _OP_GRACE_KINDS:
        return False
    return not _busy_ids(cur_op).isdisjoint(ids)


def _confirmed_down_since(info: tuple[bool, int, float | None], now: float, down_s: float) -> float | None:
    online, fails, since = info
    return since if not online and fails >= 2 and since and now - since >= down_s else None


def _is_same_mine_holder(old: Mapping[str, Any] | None, new_srv: Mapping[str, Any] | None) -> bool:
    """仅同持有人自用受管机允许自动替换项目可用算力中的旧主机 ID。"""
    if not old or not new_srv or not old.get("mine") or not new_srv.get("mine"):
        return False
    old_h = str(old.get("holder") or "").strip()
    new_h = str(new_srv.get("holder") or "").strip()
    return bool(old_h and new_h and old_h.casefold() == new_h.casefold())


def _in_grace(since: float, ts: float, lok: float | None) -> bool:
    """允许采集起点早于交接，首次成功采集后立即解除。"""
    return -60 <= ts - since < OP_GRACE_S and not (lok is not None and lok > since)


def current_grace(o: dict, cands: list[str], ts: float, lok: float | None,
                  names: Mapping[str | None, str]) -> tuple[dict[str, Any] | None, bool]:
    """返回当前交接状态及是否跳过旧归档。提交前退避仍须检查续租记录。"""
    if not isinstance(o, dict):
        return None, False
    is_active = bool(o.get("active"))
    kind = str(o.get("kind") or "").strip()
    ids = [str(i) for i in (o.get("ids") or []) if i]
    extra_ids = [str(i) for i in (o.get("extra_ids") or []) if i]
    raw_srv = o.get("servers")
    srv_map: dict[str, Any] = raw_srv if isinstance(raw_srv, dict) else {}
    raw_done_at = o.get("done_at")
    done_at_map: dict[str, Any] = raw_done_at if isinstance(raw_done_at, dict) else {}
    known_ids = list(dict.fromkeys([*ids, *extra_ids, *(str(k) for k in done_at_map if k)]))
    matched = next((c for c in cands if c in known_ids), None)
    if kind not in _OP_GRACE_KINDS or matched is None:
        return None, False
    srv_flags = srv_map.get(matched)
    flags = srv_flags if isinstance(srv_flags, dict) else {}
    per_host_done = _opt_ts(done_at_map.get(matched))
    if flags.get("no_handoff"):
        return None, True
    # 单机完成时间优先，后续批次失败不影响已交接的主机。
    if per_host_done is None and is_active:
        return None, False
    end_t = per_host_done or _opt_ts(o.get("ended")) or _opt_ts(o.get("done"))
    if end_t is None or not _in_grace(end_t, ts, lok):
        return None, False
    op_name = names.get(kind, kind)
    interrupted = per_host_done is None and bool(o.get("error"))
    allow_rec = False
    why = f"{op_name}刚完成，等待主机恢复连接"
    if interrupted:
        if not any(flags.get(k) for k in ("stop_sent", "stopped", "submit_sent", "up")):
            return None, False
        allow_rec = bool((flags.get("stop_sent") or flags.get("stopped"))
                         and not flags.get("submit_sent") and not flags.get("up"))
        why = (f"{op_name}中断交接中，等待恢复或自动拉起" if allow_rec
               else f"{op_name}中断交接中，等待确认新作业状态")
    return {
        "kind": kind,
        "label": f"{op_name}交接中",
        "why": why,
        "since": end_t,
        "until": end_t + OP_GRACE_S,
        "phase": "interrupted" if interrupted else "handoff",
        "allow_recover": allow_rec,
    }, False


def archived_grace(archived: dict[str, Any] | None, cands: list[str], ts: float, lok: float | None) -> dict[str, Any] | None:
    if isinstance(archived, dict):
        for c in cands:
            g = archived.get(c)
            if not isinstance(g, dict):
                continue
            g_since = _opt_ts(g.get("since"))
            g_until = _opt_ts(g.get("until"))
            if (g_since is not None and g_until is not None
                    and _in_grace(g_since, ts, lok) and ts < g_until):
                return dict(g)
    return None


def renew_grace(rst: dict, cands: list[str], ts: float, lok: float | None) -> dict[str, Any] | None:
    done_map = (rst.get("done") or {}) if isinstance(rst, dict) else {}
    for cid in cands:
        rec = done_map.get(cid)
        if not isinstance(rec, dict):
            continue
        done_t = _opt_ts(rec.get("t"))
        if done_t is not None and _in_grace(done_t, ts, lok):
            return {
                "kind": "renew",
                "label": "续租交接中",
                "why": "续租刚完成，等待主机首次采集",
                "since": done_t,
                "until": done_t + OP_GRACE_S,
                "phase": "handoff",
                "allow_recover": False,
            }
    return None


def session_summary(*, now: float, logged_in: bool, at: float | None, until: float | None,
                    ps: dict, rl: dict, auto_relogin: bool, lead_h: float, cool_min: int,
                    mem_manual_out: bool, max_attempts: int) -> dict:
    """根据已读取的探活和续登状态生成展示摘要。"""
    warn_s = lead_h * 3600
    # 短寿令牌防反复登录护栏：已知签发总时长 ttl 时将临期窗口钳位至不超过 ttl*0.5（≥600s），避免 lead_h>=ttl 导致每 30m 重登风暴
    eff_warn_s = min(warn_s, max(600.0, (until - at) * 0.5)) if (at is not None and until is not None and until > at) else warn_s
    if logged_in:
        if until is not None and until - now <= 600:
            st = "expired"
        elif until is not None and until - now <= eff_warn_s:
            st = "expiring"
        else:
            st = "ok"
    else:
        st = "expired" if ps.get("lost_at") else "none"
    tripped = bool(rl.get("tripped"))
    cool_until = rl.get("cooldown_until")
    in_cool = bool(cool_until and float(cool_until) > now)
    manual_logout = (bool(rl.get("manual_logout")) or mem_manual_out) and not logged_in
    bo_raw = rl.get("backoff") if isinstance(rl.get("backoff"), dict) else None
    bo_att = int(bo_raw.get("attempts") or 0) if bo_raw else 0
    bo_next = bo_raw.get("next_retry_at") if bo_raw else None
    in_backoff = bool(not tripped and not in_cool and not manual_logout and auto_relogin and bo_att > 0 and bo_next is not None)
    if tripped:
        rl_state = "tripped"
    elif in_cool:
        rl_state = "cooldown"
    elif manual_logout:
        rl_state = "manual_logout"
    elif in_backoff:
        rl_state = "backoff"
    elif not auto_relogin:
        rl_state = "off"
    else:
        rl_state = "ok"
    backoff_info = (
        {
            "attempts": bo_att,
            "max_attempts": max_attempts,
            "next_retry_at": round(float(cast(float, bo_next))),
            "last_error": cast(dict, bo_raw).get("last_error"),
            "at": cast(dict, bo_raw).get("at"),
        }
        if in_backoff
        else None
    )
    return {
        "logged_in": logged_in, "at": at, "until": until, "state": st,
        "probe_t": ps.get("probe_t"), "probe_err": ps.get("probe_err"),
        "lost_at": ps.get("lost_at") if st == "expired" else None,
        "lost_why": ps.get("lost_why") if st == "expired" else None,
        "auto_relogin": auto_relogin, "lead_h": lead_h, "cool_min": cool_min,
        "relogin_at": rl.get("at"), "relogin_reason": rl.get("reason"),
        "relogin_state": rl_state,
        "tripped": tripped,
        "tripped_at": rl.get("tripped_at") if tripped else None,
        "tripped_why": rl.get("tripped_why") if tripped else None,
        "tripped_kind": rl.get("tripped_kind") if tripped else None,
        "cooldown_until": round(float(cast(float, cool_until))) if in_cool else None,
        "cooldown_why": rl.get("cooldown_why") if in_cool else None,
        "backoff": backoff_info,
        "manual_logout": manual_logout,
    }


def renew_enabled(cfg: dict, pid: str | None, pm: dict[str, dict], hc: dict | None) -> tuple[bool, str | None]:
    """池内按主机、池、全局顺序取开关，池外仅允许单机关闭。"""
    h_ar = hc.get("auto_renew") if isinstance(hc, dict) else None
    if pid is not None:
        if isinstance(h_ar, bool):
            return h_ar, pid
        p_ar = (pm.get(pid) or {}).get("auto_renew")
        if isinstance(p_ar, bool):
            return p_ar, pid
        return bool(cfg.get("pool_auto_renew", True)), pid
    if h_ar is False:
        return False, None
    return bool(cfg.get("auto_renew")), None


def host_last_ok(sid: str, hid: str, worker_side: bool, hosts_by_id: dict[str, dict],
                 fleet_sts: dict[str, dict], health_map: dict[str, dict] | None) -> float | None:
    if worker_side:
        e = hosts_by_id.get(hid)
        if isinstance(e, dict):
            hl = e.get("health")
            if isinstance(hl, dict):
                v = _opt_ts(hl.get("last_ok"))
                if v is not None:
                    return v
        if health_map is not None:
            v = _opt_ts((health_map.get(hid) or {}).get("last_ok"))
            if v is not None:
                return v
        return None
    fst = fleet_sts.get(sid) or {}
    smp = fst.get("sample")
    return _opt_ts(smp.get("t")) if isinstance(smp, dict) else None
