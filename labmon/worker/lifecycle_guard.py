"""本机认领在启动握手与进程组退出之间的资源归属。"""
from . import common as C
from . import measure as M
from . import pure as P
from . import queue as Q
from . import sched as S


def launch_resources(worker, job, cards):
    """与认领代次一起落盘。复用快照的资源单位和有效独占范围，不保存命令或环境。"""
    q = job["q"]
    info = worker.info
    est = job.get("est") or S.estimate([], job)
    spec = P.job_spec(info, job["name"], job, est, None)
    spec.update(key=Q.run_key(q, job["name"]), lane=q["key"], project=q["project"])
    cap = M.cpu_cap(info.get("cpu_quota"), info.get("cpu_quota_src"))
    return S.acct_job(spec, cards, C.time.time(), None, cap, info.get("gpus") or ())


def pending_start(worker, q, cur):
    """无法确认退出时只占资源，不把 PID 0 交给采样、发信号和运行计费。"""
    name, _, t0, _, attempt = cur
    key = (q["key"], name, attempt)
    saved = Q.recover_fair(q, cur).get("launch")
    if not saved:
        # 旧记录缺少选卡信息或恢复文件暂不可读，不能凭空指定一张卡。
        saved = launch_resources(worker, Q.new_req("queue", q["key"], q["project"], name, q=q, ngpu=0, excl="host"), [])
    worker._pending_starts[key] = dict(saved, t0=t0, **S.quota_fields(q))


def reconcile(worker, q, claims):
    """实盘确认已隔离才释放。已握手的认领由接管成功或收尾时接替占位。"""
    pending = worker._pending_starts
    for key in list(pending):
        lane, name, attempt = key
        if lane == q["key"] and not any(Q.is_claim(c, name, c[1], worker.host, attempt) for c in claims):
            del pending[key]


def group_pending(worker, job, now, *, local=True, same_boot=True, adopting=False):
    """主进程已经退出。接管先恢复占用，常规收尾负责清理孤儿，沿用既有停止宽限。"""
    if not local or not same_boot or not job.get("pid") or worker._pid_reused(job):
        return False
    if not worker._pgrp_alive(job):
        return False
    if adopting or job.get("killing"):
        return True
    if not worker.begin_kill(job, False, "worker", now, kind="orphan"):
        return True
    for _ in range(5):
        if not worker._pgrp_alive(job):
            job.pop("killing", None)
            return False
        C.time.sleep(0.01)
    worker.wlog("%s 主进程已退出但仍有残留子进程，已发 SIGTERM 清理（宽限 %ds 后强杀）" % (job["name"], int(C.KILL_GRACE_S)))
    return True
