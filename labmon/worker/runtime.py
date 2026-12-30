"""任务时限。启动握手保存规则，状态快照保存单调时钟检查点。"""
import json

from . import common as C
from . import pure as P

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
    job.update({k: old[k] for k in (*LIMITS, "timeout_hit", "timeout_kind", "overrun_triggered", "overrun_at") if k in old})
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
    evidence = {}
    job["admit_min"] = P.admit_minutes(groups, job, evidence=evidence)
    code = P.job_block(pol, job, q=q)
    if limit and evidence["admit_overrun_min"] > limit:
        job["overrun"] = True
    job["_canary"] = canary_key(job, limit, evidence["known_short"])
    return code


def canary_key(job, limit, known):
    if limit and not known and not job.get("hold") and not P.is_hold(job["name"]):
        return job.get("_bn") or P.base_name(job["name"])


def canary_block(key, busy, reserve=False):
    """真认领只查在跑行，选窗时还要计入本轮已选的首行。"""
    if key:
        if key in busy:
            return P.CANARY_WAIT
        if reserve:
            busy.add(key)


def forecast_block(pol, lane, active):
    """按清单和执行池复用试跑窗口。推演不自行生成成功样本。"""
    project = lane["project"]
    rule = P.job_policy(pol, lane)
    limit = None if P.limit_exempt(rule, project) else rule.get("max_job_min")
    busy = {P.base_name(n) for n in active if n} if limit else set()

    def blocked(job):
        code = P.job_block(pol, job, project, lane)
        return code or canary_block(canary_key(job, limit, job.get("known_short")), busy, reserve=True)
    return blocked


def due(j, elapsed, mn):
    """只有任务本人声明的墙钟时限会触发终止。"""
    advance(j, mn)
    wall = j.get("timeout_min")
    if P._fin(wall) and wall > 0 and elapsed >= wall * 60:
        return "task_wall", wall


def reached(j):
    limit = j.get("pool_max_job_min")
    return bool(limit and not j.get("overrun_triggered") and not j.get("fenced")
                and j.get("equiv_run_s", 0) >= limit * 60)


def overrun_message(row):
    return "%s 等效运行已达本池 %g 分钟上限，任务继续运行。本池已拦截后续同类，其他合规池可接手。预计还要很久时请检查任务或移池。" % (
        row["name"], row["pool_max_job_min"])


def overrun_row(worker, j, now, elapsed):
    """首次触线就固定样本。即使写盘重试也不混入后来的时长和退出结果。"""
    q = j.get("q") or {}
    # 共享行接管时的 t0 可能是认领时间，用清单和认领代次标识本次启动。
    start = (q.get("key"), j["attempt"]) if j.get("attempt") else P.epoch_tok(j["t0"])
    key = "overrun:" + P.sync_content_hash([worker.host, j["project"], j["name"], j.get("pid"), start])[:32]
    # 零时长独立行，不占真实结算键。shared_hist 使依赖和公平记账只消费最终结果。
    return dict(usage(j, elapsed), host=worker.host, project=j["project"], name=j["name"], tag=j.get("tag"),
                pool=j.get("pool") or q.get("shared"), attempt=j.get("attempt"), attempt_id=key,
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
    worker.event("job_overrun", overrun_message(row), project=j["project"], name=j["name"], pool=row["pool"],
                 attempt_id=key, severity="info", category="project_alert")


def overrun_fields(j):
    return {"overrun_triggered": True, "overrun_at": j["overrun_at"]} if j.get("overrun_triggered") else {}


def checkpoint(j, elapsed, mn):
    advance(j, mn)
    return dict(frozen(j), mono_elapsed=elapsed, equiv_mono=j["equiv_mono"], equiv_run_s=j["equiv_run_s"],
                equiv_rate=j.get("equiv_rate", 1.0), equiv_run_min=j["equiv_run_s"] / 60,
                timeout_kind=j.get("timeout_kind"), **overrun_fields(j))


def usage(j, elapsed):
    hit = j.get("timeout_hit") or {}
    equiv = hit.get("equiv_run_s", j.get("equiv_run_s", elapsed))
    row = dict(frozen(j), equiv_run_s=equiv, equiv_run_min=equiv / 60, mono_elapsed=hit.get("elapsed_s", elapsed),
               timeout_kind=j.get("timeout_kind"), **overrun_fields(j))
    if hit or (j.get("killing") or {}).get("kind") == "timeout":
        row.update(fail_reason="timeout", timeout_kind=j.get("timeout_kind") or "task_wall")
    return row


def message(j):
    hit = j.get("timeout_hit") or {}
    return "硬超时终止 %s（timeout_min=%g，已跑墙钟 %.1fm / 等效独跑 %.1fm）" % (
        j["name"], hit.get("limit_min") or j.get("timeout_min") or 0,
        hit.get("elapsed_s", 0) / 60, hit.get("equiv_run_s", 0) / 60)
