"""任务时限。启动握手保存规则，状态快照保存单调时钟检查点。"""
import json
import os
import re

from . import common as C
from . import pure as P
from .move_state import intent, move_block

LIMITS = P.FROZEN_LIMITS


def frozen(job):
    return {k: job.get(k) for k in LIMITS}


def token(job):
    """普通清单 current 的可选尾列，联合清单用同一组字段随认领代次保存。"""
    return " rt:" + json.dumps(list(frozen(job).values()), separators=(",", ":"))


def recover(fields):
    for field in fields[6:]:
        if field.startswith("rt:"):
            try:
                values = json.loads(field[3:])
                if isinstance(values, list) and len(values) == len(LIMITS) and all(
                        n is None or (P._fin(n) and n > 0) for n in values):
                    return dict(zip(LIMITS, values))
            except ValueError:
                pass
    return {}


def advance(j, mn, rate=None):
    """先结清旧速率，再应用本次采样。没有可靠拼卡证据的区间按独跑补计。"""
    last = j.get("equiv_mono", j.get("mono_t0", mn))
    delta = max(0.0, mn - last)
    j["equiv_run_s"] = j.get("equiv_run_s", j.get("mono_base", 0.0)) + delta * j.get("equiv_rate", 1.0)
    j["equiv_mono"] = max(mn, last)
    if rate is not None:
        j["equiv_rate"] = rate


def resume(worker, job, old, now, mn):
    """同次开机优先按各任务自己的检查点计算间隙，其他任务的超时落盘不会挪动基点。"""
    prev_bid, cur_bid = getattr(worker, "_prev_boot_id", None), C.boot_id()
    same_boot = not prev_bid or not cur_bid or prev_bid == cur_bid
    elapsed = old.get("mono_elapsed")
    checkpoint = old.get("equiv_mono", getattr(worker, "_prev_status_mono", None))
    if P._fin(elapsed) and elapsed >= 0:
        gap = 0.0
        if same_boot:
            if P._fin(checkpoint) and mn >= checkpoint:
                gap = mn - checkpoint
            elif P._fin(getattr(worker, "_prev_status_t", None)):
                gap = max(0.0, now - worker._prev_status_t)
        base = elapsed + gap
        equiv = old.get("equiv_run_s", elapsed) + gap
    else:
        base = equiv = max(0.0, now - job["t0"])
    job.update(mono_t0=mn, mono_base=base, equiv_mono=mn, equiv_run_s=equiv)
    job.update({k: old[k] for k in (*LIMITS, "cmd_sig", "known_short", "timeout_hit", "timeout_kind", "overrun_triggered", "overrun_at") if k in old})
    if isinstance(old.get("killing"), dict):
        job["killing"] = dict(old["killing"])
        if not same_boot and job["killing"].get("mono_term") is not None:
            job["killing"]["mono_term"] = mn
    return same_boot


def guard(pol, job, groups, q=None):
    """放行、选窗和锁内复查共享一份证据。tag 可以拦截，不能替基础名证明成功。"""
    job.update(P.run_limits(pol, job, q))
    limit = job["pool_max_job_min"]
    job.pop("overrun", None)
    job.pop("_trial_wait", None)
    job.update(_canary=None, _maintenance_move=False)
    if not limit:
        job.pop("_trial_slot", None)
        job.pop("known_short", None)
        job["admit_min"] = job.get("est_min")
        return P.job_block(pol, job, q=q)
    rule = P.job_policy(pol, q or job.get("q") or job)
    own = P.trial_owners(pol)
    job.update(fair_owner=own.get(job.get("project")), cmd_sig=P.command_sig({"cmd": job["cmd"]} if job.get("cmd") else job))
    evidence = {}
    job["admit_min"] = P.admit_minutes(groups, job, evidence=evidence)
    lane = q or job.get("q") or {}
    floor = lane.get("_floors", {}).get(P.base_name(job["name"]))
    if floor:
        job["admit_min"] = max(job["admit_min"] or 0, floor)
        evidence["admit_overrun_min"] = max(evidence["admit_overrun_min"], floor)
    job["known_short"] = evidence["known_short"]
    rec = intent(lane, job["name"], job.get("cmd"))
    move = rec and rec["row"]["migration"]
    excluded = move_block(rule, move, job["project"])
    job["_maintenance_move"] = bool(excluded and move.get("maintenance"))
    code = excluded or P.job_block(pol, job, q=q)
    if code:
        job["_trial_wait"] = code == P.CANARY_WAIT or P.trial_banned(rule, job, job["project"])
    if evidence["admit_overrun_min"] > limit:
        job["overrun"] = True
    _trial_slot(job, rule, limit)
    return code


def _trial_slot(job, rule, limit):
    job["_canary"] = canary_key(job, limit, job["known_short"], rule, job.get("project"))
    if job["_canary"] and rule.get("pool"):
        serial = job["project"] in rule.get("trial_serial", ())
        job.setdefault("_trial_wait", serial)
        job["_trial_slot"] = (rule["pool"], P.trial_owner(job), serial, P.trial_family(job)[1])
    else:
        job.pop("_trial_slot", None)


def guard_reason(job, code, fallback):
    if code == "job_too_long" and job.get("_maintenance_move"):
        return P.MAINTENANCE_WHY
    if job.get("overrun"):
        return P.OVERRUN_WHY
    return P.TRIAL_WHY if code in (P.CANARY_WAIT, "job_too_long") and job.get("_trial_wait") else fallback


def canary_key(job, limit, known, rule=None, project=None):
    if not limit or known or job.get("hold") or P.is_hold(job["name"]):
        return
    base = job.get("_bn") or P.base_name(job["name"])
    if not rule or not (rule.get("pool") or rule.get("limit_pool_id")):
        return base
    if project in rule.get("trial_serial", ()):
        return (base, ("trial",))
    sig = P.trial_family(job)[1]
    return (base, ("script", sig)) if sig else base


def active_canary_keys(names, rows=(), rule=None):
    """把在跑任务基础名和脚本试跑键统一展开为占座集合。"""
    keys = {P.base_name(n) for n in names if n}
    if names and rows and rule and (rule.get("pool") or rule.get("limit_pool_id")):
        wanted = set(names)
        for n, cmd in rows:
            if n in wanted and not P.is_hold(n):
                sig = P.trial_family({"name": n, "cmd": cmd})[1]
                if sig:
                    keys.add(("script", sig))
    return keys


def canary_block(key, busy, reserve=False):
    """真认领只查在跑行，选窗时还要计入本轮已选的首行。"""
    if key:
        keys = key if isinstance(key, tuple) else (key,)
        if any(k in busy for k in keys):
            return P.CANARY_WAIT
        if reserve:
            busy.update(keys)


def forecast_block(pol, lane, active, pool=None, *, memo=None):
    """按清单和执行池复用试跑窗口。推演不自行生成成功样本。"""
    project = lane["project"]
    rule = P.job_policy(pol, lane)
    if pool and not (rule.get("pool") or rule.get("limit_pool_id")):
        rule = dict(rule, pool=pool)
    limit = None if P.limit_exempt(rule, project) else P.active_limit(rule.get("max_job_min"))
    busy = {P.base_name(n) for n in active if n} if limit else set()

    moves = lane.get("moves")

    def static(job):
        code = move_block(rule, moves.get(job["name"]), project) if moves else None
        code = code or P.job_block(pol, job, project, lane)
        return code, None if code else canary_key(job, limit, job.get("known_short"), rule, project)

    def blocked(job, reserve=True):
        # 同一遍、同一清单和执行策略只解析一次行规格。试跑占座每次重新判定。
        if memo is None:
            code, key = static(job)
        else:
            name = job["name"]
            if name not in memo:
                memo[name] = static(job)
            code, key = memo[name]
        return code or canary_block(key, busy, reserve=reserve and not job.get("joint_error"))
    return blocked


def due(j, elapsed, mn):
    """只有任务本人声明的墙钟时限会触发终止。"""
    advance(j, mn)
    wall = j.get("timeout_min")
    if P._fin(wall) and wall > 0 and elapsed >= wall * 60:
        return "task_wall", wall


def reached(j):
    limit = P.active_limit(j.get("pool_max_job_min"))
    return bool(limit and not j.get("overrun_triggered") and not j.get("fenced")
                and j.get("equiv_run_s", 0) >= limit * 60)


def overrun_message(row):
    if row.get("migration"):
        return migration_message(row["name"], migration_view(row["migration"], ()))
    return "%s 等效运行已达本池 %g 分钟上限，任务继续运行。短时池收紧试跑，后续同类改道。%s" % (
        row["name"], row["pool_max_job_min"], P.TRIAL_GUIDE)


def overrun_row(worker, j, now, elapsed):
    """首次触线就固定样本。即使写盘重试也不混入后来的时长和退出结果。"""
    q = j.get("q") or {}
    # 共享行接管时的 t0 可能是认领时间，用清单和认领代次标识本次启动。
    start = (q.get("key"), j["attempt"]) if j.get("attempt") else P.epoch_tok(j["t0"])
    key = "overrun:" + P.sync_content_hash([worker.host, j["project"], j["name"], j.get("pid"), start])[:32]
    # 零时长独立行，不占真实结算键。shared_hist 使依赖和公平记账只消费最终结果。
    return dict(usage(j, elapsed), fair_owner=j.get("fair_owner"), host=worker.host, project=j["project"], name=j["name"], tag=j.get("tag"),
                pool=j.get("pool") or q.get("shared"), shared=q.get("shared"), attempt=j.get("attempt"), attempt_id=key,
                t0=now, t1=now, min=0, gpu_s=0, ngpu=0, gpus=[], rc="unknown", shared_hist=True,
                kind="overrun", overrun_at=now, overrun_triggered=True)


def publish(worker, j, row):
    """先把证据写进同盘历史。重启时即使状态快照落后，也能按本次启动找回。"""
    key = row["attempt_id"]
    worker.reload_hist()
    prior = next((h for h in reversed(worker.hist) if h.get("attempt_id") == key), None)
    if prior:
        j.update(overrun_triggered=True, overrun_at=prior["overrun_at"])
        return
    worker.usage_add(row)
    j.update(overrun_triggered=True, overrun_at=row["overrun_at"])
    worker.event(event_kind(row), overrun_message(row), project=j["project"], name=j["name"], pool=row["pool"],
                 attempt_id=key, severity="info", category="project_alert")


def event_kind(row):
    return "job_migrate" if row.get("migration") else "job_overrun"


def overrun_fields(j):
    result = {"overrun_triggered": True, "overrun_at": j["overrun_at"]} if j.get("overrun_triggered") else {}
    if j.get("migration"):
        result["migration"] = j["migration"]
    return result


def checkpoint(j, elapsed, mn):
    advance(j, mn)
    return dict(frozen(j), **{k: j[k] for k in ("cmd_sig", "known_short") if k in j}, mono_elapsed=elapsed, equiv_mono=j["equiv_mono"], equiv_run_s=j["equiv_run_s"],
                equiv_rate=j.get("equiv_rate", 1.0), equiv_run_min=j["equiv_run_s"] / 60,
                timeout_kind=j.get("timeout_kind"), **overrun_fields(j))


def usage(j, elapsed):
    hit = j.get("timeout_hit") or {}
    equiv = hit.get("equiv_run_s", j.get("equiv_run_s", elapsed))
    row = dict(frozen(j), equiv_run_s=equiv, equiv_run_min=equiv / 60, mono_elapsed=hit.get("elapsed_s", elapsed),
               timeout_kind=j.get("timeout_kind"), **overrun_fields(j))
    if sig := P.command_sig(j):
        row["cmd_sig"] = sig
    if hit or (j.get("killing") or {}).get("kind") == "timeout":
        row.update(fail_reason="timeout", timeout_kind=j.get("timeout_kind") or "task_wall")
    return row


def message(j):
    hit = j.get("timeout_hit") or {}
    return "硬超时终止 %s（timeout_min=%g，已跑墙钟 %.1fm / 等效独跑 %.1fm）" % (
        j["name"], hit.get("limit_min") or j.get("timeout_min") or 0,
        hit.get("elapsed_s", 0) / 60, hit.get("equiv_run_s", 0) / 60)


def watch(job, out):
    """只从本次启动分隔行之后读取。重启前未作出决定的试跑不凭旧日志补推。"""
    if (P.active_limit(job.get("pool_max_job_min")) and job.get("joint") and not job.get("timeout_min")
            and job["q"].get("_migration_limits") and job["name"] not in job["q"].get("_moves", {})):
        try:
            st = os.fstat(out.fileno())
        except OSError:
            return
        job["_steps"] = dict(inode=st.st_ino, offset=st.st_size, points=[])


_STEP = re.compile(rb"\bPROGRESS[ \t]+([0-9]{1,15})/([0-9]{1,15})\b")


def read_steps(job, s):
    path = os.path.join(job["q"]["logs"], job["name"] + ".log")
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        if st.st_ino != s["inode"] or not 0 <= st.st_size - s["offset"] <= 131072:
            raise ValueError
        f.seek(s["offset"])
        data = f.read(st.st_size - s["offset"])
    end = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1
    s["offset"] += end
    if b"PHASE" in data and any(P.parse_phase(line.decode("utf-8", "replace")) not in (None, "running")
                                for line in data[:end].splitlines()):
        raise ValueError
    before = s.get("step", 0)
    for m in _STEP.finditer(data, 0, end):
        k, total = map(int, m.groups())
        if not total or k < s.get("step", 0) or total != s.get("total", total) or 4*k >= total:
            raise ValueError
        s.update(step=k, total=total)
    return before != s.get("step", 0)


def sample(job, mn, suspended):
    """每次只读新增完整行。中间换段、轮转或缺页就放弃本次预测，重复刷同一步不续期。"""
    s = job.get("_steps")
    if not s or not P.active_limit(job.get("pool_max_job_min")) or mn < s.get("next", 0):
        return
    s["next"] = mn + 30
    elapsed = job["equiv_run_s"] - suspended
    if elapsed > 3600 or job.get("overrun_triggered"):
        job.pop("_steps")
        return
    try:
        advanced = read_steps(job, s)
    except (OSError, ValueError):
        job.pop("_steps")
        return
    if not advanced or (job.get("use") or {}).get("sus_on"):
        return
    return projection(s["points"], elapsed, s["step"], s["total"], job["pool_max_job_min"])


def projection(points, elapsed, step, total, limit):
    """首个正样本之前的冷启动不计，首个五分钟也丢弃。其后连续三段取最快速度，避免慢段抬高外推。"""
    if points and elapsed - points[-1][0] < 300:
        return
    points.append((elapsed, step))
    if len(points) < 5 or not 1200 <= elapsed <= 3600 or 4*step >= total:
        return
    rates = []
    for (a, i), (b, k) in zip(points[-4:], points[-3:]):
        if b - a > 600 or k - i < 3:
            return
        rates.append((k - i) / (b - a))
    # 最慢段每步耗时最多比最快段长四分之一。
    fast = max(rates)
    projected = (elapsed + (total - step) / fast) / 60
    if fast <= 1.25 * min(rates) and projected >= 4 * limit:
        return dict(equiv_run_min=elapsed / 60, projected_min=projected, intervals=len(rates),
                    step=step, total=total, limit_min=limit)


def migration_view(move, pools=None):
    result = {k: v for k, v in move.items() if k not in ("from_pool", "target_pool") or pools is None or v in pools}
    if pools is not None and "previous_pools" in result:
        result["previous_pools"] = [p for p in result["previous_pools"] if p in pools]
    return result


def migration_message(name, move):
    if move.get("maintenance"):
        return "%s %s" % (name, P.MAINTENANCE_WHY)
    state = "正在停下重排" if move["state"] == "stopping" else "已重排，等待长时池"
    return ("%s 自动移池（%s → %s），%s。等效已跑 %.1f 分钟，进度 %d/%d，连续 %d 段外推 %.1f 分钟，"
            "本池上限 %g 分钟。无需重提。" % (
                name, move.get("from_pool") or "短时池", move.get("target_pool") or "长时池", state,
                move["equiv_run_min"], move["step"], move["total"], move["intervals"],
                move["projected_min"], move["limit_min"]))
