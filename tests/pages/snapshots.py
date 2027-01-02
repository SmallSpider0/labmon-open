"""页面测试用的快照：按真实快照的字段形状构造（overview.json、项目的 snapshot.json 与 events.json），内容全是假名。

三份工作台快照、三份项目快照：
    normal  覆盖面够的一份：自用主机 + 借来的主机、两个项目、运行中 / 等待（排位、预计开始、屏障、被挡住、推演里排不上）/ 跑完的任务、
            推演 plan、调度 sched、组内服务器几台（在跑、只有保活、掉线、关机、空闲）、共享盘、告警、临时指令
    evil    normal 里的项目名、任务名、主机名、人名、日志行、告警、里程碑等都带上 BAD（标签、&、引号、<!--、<script>）
    sparse  字段大量缺省：worker 没部署的、worker 停着（没有 plan / share，列表都空）的、本机不在内网的；组内服务器与共享盘读不了（error 兜底）；
            项目页上探针失败的主机、已归还的主机、缺清单的车道，没有任务、没有计划项
另有一对高并行短任务的（project_dense、overview_dense，在 EXTRA 里，离线预览 --kind dense）：时间线近景定宽用（Issue #49）；
一份大量小规模并行的项目快照（project_many，在 EXTRA 里，离线预览 --kind many）：计划项与运行中的紧凑视图用（Issue #69）。
普通用户看到的工作台快照（overview_user，在 EXTRA 里，离线预览 --as user）：normal 经 users.view 只留可见的主机与项目（#167）。
时刻字段按约定：running[].t0、done[].t0 / t1、项目快照的 *_ts、事件的 started 都是 epoch 秒；generated 取现在，tsNear 的“今天”才成立。
"""
from __future__ import annotations

import copy
import time

from labmon import caps as CP, disk as DK
from labmon.colab_pool.model import COLAB_ACCEL_SPECS
from labmon.config import STALE_PAD_S, STALE_RUNS, cfg_spec, host_defaults, host_kind, host_platform, host_quiet_offline, host_share, host_shared_users, host_transport, is_standalone, member_owner, stale_limit
from labmon.fleet import local_writes
from labmon import hostcheck as HC
from labmon.overview import EVENT_CATS, EVENT_KINDS, gpu_busy, occ_meta
from labmon.users import Access, Ident, view
from labmon.worker.pure import wait_state_info

BAD = "<i id=x>&\"'<!--<script>alert(1)</script>"
H = 3600.0
NOW = float(int(time.time()))        # 整秒：页面上 ts() 与 node 里算的期望值一致
# 借用的约定还的时刻：一周后 18:37（精确到分，Issue #9）；晚于对方租期截止（NOW + 6 天），截止仍取租期
UNTIL = time.mktime(time.localtime(NOW + 7 * 86400)[:3] + (18, 37, 0, 0, 0, -1))


def _with_caps(h: dict, *, pool_map: dict | None = None, pool_label: str | None = None, holder: str | None = None) -> dict:
    """为离线测试快照的主机条目统一补齐真实 caps 与 tags（与 overview._host_entry / ephemeral.overview_hosts 同口径，#690 U2）。"""
    CP.attach_caps(h, pool_map=pool_map, pool_label=pool_label, holder=holder)
    return h


def _series(n: int, lim: float, gpus: int) -> list[dict]:
    # 前一半是旧行（看板 11-08 前存的，没有 thr、nfs、busy；11-17 前的卡没有第 4 项吃满程度，#51），后一半带主机压力与吃满程度
    return [{"t": NOW - (n - k) * 600, "mem": 2.0 + (k % 7) * 0.5, "anon": 1.0 + (k % 7) * 0.3, "lim": lim, "cpu": 1.0 + (k % 3),
             **({"thr": float(k % 4), "nfs": 0.5 + (k % 6) * 6, "busy": float(k % 10) * 3} if k >= n // 2 else {}),
             "gpu": [[20000 + 100 * (k % 9), 46068, 90.0 - (k % 5)] + ([0.0 if g else 70.0 + k % 9] if k >= n // 2 else []) for g in range(gpus)]} for k in range(n)]


def pool_series(pid: str = "shared", range_key: str = "24h", *, admin: bool = True, now: float = NOW, gpus: int = 4, hosts_total: int = 2) -> dict:
    """合成算力池历史用量响应（24h / 7d / 30d，含少量空桶断线与双视角占用分布，供离线预览与契约单测共用，#1153）。"""
    import math

    from labmon.pool import POOL_SERIES_RANGES
    bucket_s, n = POOL_SERIES_RANGES[range_key]
    end_ts = int(now // bucket_s) * bucket_s
    start_ts = end_ts - n * bucket_s
    ts = [start_ts + i * bucket_s for i in range(n)]
    gap_set = {n // 5, n // 5 + 1} if n >= 20 else set()
    vram_tot_val = round(max(1, gpus) * 48.0, 1)
    cpu_tot_val = round(max(1, hosts_total) * 32.0, 1)
    mem_tot_val = round(max(1, hosts_total) * 128.0, 1)

    gpu_arr: list[float | None] = []
    vram_pct: list[float | None] = []
    vram_used: list[float | None] = []
    vram_total: list[float | None] = []
    cpu_pct: list[float | None] = []
    cpu_used: list[float | None] = []
    cpu_total: list[float | None] = []
    mem_pct: list[float | None] = []
    mem_used: list[float | None] = []
    mem_total: list[float | None] = []
    hosts_n: list[int] = []

    for i in range(n):
        if i in gap_set:
            for arr in (gpu_arr, vram_pct, vram_used, vram_total, cpu_pct, cpu_used, cpu_total, mem_pct, mem_used, mem_total):
                arr.append(None)
            hosts_n.append(0)
            continue
        wave = 0.5 + 0.35 * math.sin(i * 0.14) + 0.12 * math.cos(i * 0.05)
        g_v = round(max(6.0, min(98.0, 18.0 + 74.0 * wave)), 1)
        vp = round(max(10.0, min(96.0, 24.0 + 66.0 * wave)), 1)
        vu = round(vram_tot_val * vp / 100.0, 1)
        cp = round(max(8.0, min(94.0, 20.0 + 58.0 * (0.5 + 0.4 * math.sin(i * 0.11 + 0.6)))), 1)
        cu = round(cpu_tot_val * cp / 100.0, 1)
        mp = round(max(15.0, min(92.0, 30.0 + 46.0 * (0.5 + 0.35 * math.cos(i * 0.09)))), 1)
        mu = round(mem_tot_val * mp / 100.0, 1)
        gpu_arr.append(g_v)
        vram_pct.append(vp)
        vram_used.append(vu)
        vram_total.append(vram_tot_val)
        cpu_pct.append(cp)
        cpu_used.append(cu)
        cpu_total.append(cpu_tot_val)
        mem_pct.append(mp)
        mem_used.append(mu)
        mem_total.append(mem_tot_val)
        hosts_n.append(hosts_total)

    def _avg_pk(vals: list[float | None]):
        pts = [(i, v) for i, v in enumerate(vals) if v is not None]
        if not pts:
            return None, None, None, None
        avg_v = round(sum(v for _, v in pts) / len(pts), 1)
        pi, pv = max(pts, key=lambda x: x[1])
        return avg_v, pv, ts[pi], pi

    ga, gp, gts, _ = _avg_pk(gpu_arr)
    va, vp_k, vts, vi = _avg_pk(vram_pct)
    cua, cupk, cu_ts, _ = _avg_pk(cpu_used)
    cpa, cppk, cp_ts, ci = _avg_pk(cpu_pct)
    ma, mp_k, mts, mi = _avg_pk(mem_pct)

    bh = bucket_s / 3600.0
    g_scale = max(1.0, float(gpus))
    a_g = [round(g_scale * (0.38 + 0.16 * math.sin(i * 0.12)), 2) if i not in gap_set else 0.0 for i in range(n)]
    b_g = [round(g_scale * (0.24 + 0.12 * math.cos(i * 0.15)), 2) if i not in gap_set else 0.0 for i in range(n)]
    c_g = [round(g_scale * (0.12 + 0.08 * math.sin(i * 0.2 + 1.0)), 2) if i not in gap_set and i % 3 != 0 else 0.0 for i in range(n)]
    a_c = [round(v * 6.0, 2) for v in a_g]
    b_c = [round(v * 5.0, 2) for v in b_g]
    c_c = [round(v * 4.0, 2) for v in c_g]

    if admin:
        usage: dict = {
            "scope": "admin",
            "members": [
                {"key": "boss", "label": "boss", "gpu_h": round(sum(a_g) * bh, 2), "cpu_h": round(sum(a_c) * bh, 2), "gpu": a_g, "cpu": a_c},
                {"key": "amy", "label": "OWNER", "gpu_h": round(sum(b_g) * bh, 2), "cpu_h": round(sum(b_c) * bh, 2), "gpu": b_g, "cpu": b_c},
                {"key": "bob", "label": "PERSON3", "gpu_h": round(sum(c_g) * bh, 2), "cpu_h": round(sum(c_c) * bh, 2), "gpu": c_g, "cpu": c_c},
            ],
        }
    else:
        oth_g = [round(a_g[i] + c_g[i], 2) for i in range(n)]
        oth_c = [round(a_c[i] + c_c[i], 2) for i in range(n)]
        usage = {
            "scope": "user",
            "members": [],
            "mine": {"gpu_h": round(sum(b_g) * bh, 2), "cpu_h": round(sum(b_c) * bh, 2), "gpu": b_g, "cpu": b_c},
            "others": {"gpu_h": round(sum(oth_g) * bh, 2), "cpu_h": round(sum(oth_c) * bh, 2), "gpu": oth_g, "cpu": oth_c},
        }

    return {
        "id": pid,
        "range": range_key,
        "generated": now,
        "start": start_ts,
        "end": end_ts,
        "bucket_s": bucket_s,
        "ts": ts,
        "hosts_total": hosts_total,
        "covered_buckets": sum(1 for x in hosts_n if x > 0),
        "metrics": {
            "gpu": gpu_arr,
            "vram_pct": vram_pct,
            "vram_used": vram_used,
            "vram_total": vram_total,
            "cpu_pct": cpu_pct,
            "cpu_used": cpu_used,
            "cpu_total": cpu_total,
            "mem_pct": mem_pct,
            "mem_used": mem_used,
            "mem_total": mem_total,
            "hosts_n": hosts_n,
        },
        "summary": {
            "gpu": {"avg": ga, "peak": gp, "peak_ts": gts},
            "vram": {"avg_pct": va, "peak_pct": vp_k, "peak_used": vram_used[vi] if vi is not None else None, "peak_total": vram_total[vi] if vi is not None else None, "peak_ts": vts},
            "cpu": {"avg_used": cua, "avg_pct": cpa, "peak_used": cupk, "peak_used_ts": cu_ts,
                    "peak_pct": cppk, "peak_pct_ts": cp_ts,
                    "peak_pct_used": cpu_used[ci] if ci is not None else None,
                    "peak_ts": cp_ts if cp_ts is not None else cu_ts},
            "mem": {"avg_pct": ma, "peak_pct": mp_k, "peak_used": mem_used[mi] if mi is not None else None, "peak_total": mem_total[mi] if mi is not None else None, "peak_ts": mts},
        },
        "usage": usage,
        "person_colors": {},
    }


def _dur(name: str, mins: float, cls: str) -> dict:
    return {"min": mins, "src": "同类近 3 次 实际/估时 ×0.90", "k": 0.9, "cls": cls}


def _done(name: str, project: str, rc: str, t0: float, t1: float, root: str, queue: str, **kw) -> dict:
    return {"min": round((t1 - t0) / 60, 1), "kind": "queue", "root": root, "queue": queue, "project": project, "name": name, "tag": None,
            "rc": rc, "gpus": ["GPU-aaaa-0"], "est": {"ram": 1.3, "vram": 10.2, "src": "同队列 近 1 次峰值 ×1.1", "ram_src": "同队列 近 1 次峰值 ×1.1"},
            "excl": None, "ram_peak": 1.1, "vram_peak": 11374.0, "cores_mean": 1.0, "with_gpu": [], "with_host": [], "link": project,
            "cores_peak": 1.4, "rd_peak": 210.5, "wr_peak": 12.0, "rd_b": 48 * 2 ** 30, "wr_b": 3 * 2 ** 30, "cpus": None, "io": None,
            "t0": t0, "t1": t1, **kw}


def _host_a() -> dict:
    """自用主机 srv-a：两张卡、两条队列、运行中两个（一个有进度，一个占位）、等待五条（各种排位情形）。"""
    root_a, q_a = "/data/me/proj-a/q1", "jobs/q1.txt"
    root_b, q_b = "/data/me/proj-b/q", "jobs/b.txt"
    use = {"t": NOW - 4, "ticks": 2400, "nproc": 3, "ram": 1.29, "ram_peak": 2.1, "vram": 20500.0, "vram_peak": 20500.0,
           "vram_by": {"GPU-aaaa-0": 20500.0}, "with_host": [], "with_gpu": [], "cores": 1.0, "cpu_s": 2419.4, "wall_s": 2416.3,
           "util_s": 30386.4, "util_wall": 2416.3, "util_mean": 13, "rchar": 51539607552, "wchar": 2147483648, "rd": 35.2, "wr": 0.4,
           "rd_b": 51539607552, "wr_b": 2147483648, "rd_peak": 180.3, "wr_peak": 9.8, "cores_peak": 2.6, "pw": [NOW - 30, 2390.0, 51000000000, 2100000000]}
    est = {"ram": 5.8, "vram": 20.9, "util": 59, "src": "同 tag 近 5 次峰值 ×1.1", "ram_src": "同 tag 近 5 次峰值 ×1.1", "cpus": 4, "cpu_src": "提示值"}
    running = [
        {"kind": "queue", "queue": q_a, "root": root_a, "project": "proj-a", "name": "alpha_train_s1", "pid": 2001, "gpus": ["GPU-aaaa-0"],
         "tag": "record", "hold": False, "stop": "boundary", "use": use, "cmd": "python train.py --seed 1", "est": est,
         "acct": {"ram": 5.83, "vram": 21453, "cpu": 4.0}, "io_sus": NOW - 20 * 60, "log": "logs/alpha_train_s1.log", "tail": ["step 40/100", "loss 0.31"], "vram": 42.0,
         "excl": None, "est_min": 300.0, "oom0": None, "owner_gpu": None, "wait": 1.6, "link": "proj-a", "cpus": 4.0, "io": "heavy",
         # 项目看板按进度算的预计结束故意比推演的 t1 晚一小时：总览的「预计全部跑完」只取推演
         "prog": {"progress": [40, 100], "eta_ts": NOW + 9 * H, "eta_source": "近期速度", "rate_per_min": 2.5, "dur_min": 300.0}, "t0": NOW - 2 * H},
        {"kind": "queue", "queue": q_b, "root": root_b, "project": "proj-b", "name": "hold_until_data", "pid": 2003, "gpus": [], "tag": None,
         "hold": True, "stop": "boundary", "use": {"t": NOW - 4, "nproc": 1, "ram": 0.1, "ram_peak": 0.1, "vram": 0, "vram_peak": 0, "with_host": [], "with_gpu": [], "cores": 0.0},
         "cmd": "bash wait_data.sh", "est": None, "acct": None, "log": None, "tail": [], "vram": None, "excl": None, "est_min": 900.0,
         "oom0": None, "owner_gpu": None, "wait": 0.0, "link": "proj-b", "t0": NOW - 30 * 60,
         # 写了 after= 的占位任务：项目看板的预计结束取自推演（等的任务预计结束里最晚的）
         "prog": {"eta_ts": NOW + H, "eta_source": "等 proj-a 的 alpha_train_s1、beta_eval_s7 跑完", "dur_min": 90.0}},
        # 有进度行、还算不出速度（第一段只有一个步数 > 0 的采样）：详情写“暂无速度（进度 i/N）”，不写“没有进度行”（#17）
        {"kind": "queue", "queue": q_a, "root": root_a, "project": "proj-a", "name": "alpha_warm_s3", "pid": 2005, "gpus": ["GPU-aaaa-0"],
         "tag": None, "hold": False, "stop": "boundary", "use": {"t": NOW - 4, "nproc": 1, "ram": 1.2, "ram_peak": 1.4, "vram": 3000.0, "vram_peak": 3100.0,
                                                                "with_host": [], "with_gpu": [], "cores": 0.9},
         "cmd": "python train.py --seed 3", "est": None, "acct": None, "log": "logs/alpha_warm_s3.log", "tail": ["PROGRESS 400/21050"], "vram": 3.0,
         "excl": None, "est_min": 160.0, "oom0": None, "owner_gpu": None, "wait": 0.2, "link": "proj-a", "t0": NOW - 104 * 60,
         "prog": {"progress": [400, 21050], "eta_ts": NOW + 35 * 60, "eta_source": "估时（进度刚开始）", "dur_min": 139.4}}]
    w = lambda name, project, root, queue, why, since, pos, start, held=None, excl=None, miss=False, dep=None, cpu_wait=None: {  # noqa: E731
        "kind": "queue", "queue": queue, "root": root, "project": project, "name": name, "excl": excl,
        "est": {"ram": 5.8, "vram": 20.9, "src": "提示值", "ram_src": "同队列 近 2 次峰值 ×1.1", "cpus": 8, "cpu_src": "同名 近 3 次峰值 ×1.1"} if name else None,
        "why": why, "since": since, "miss": miss, "held": held, "dep": dep, "pos": pos, "start": start, "cpu_wait": cpu_wait}
    waiting = [
        w("alpha_train_s2", "proj-a", root_a, q_a, "显存不够：GPU-aaaa-0 余 24 GiB，要 21 GiB 且需独占整卡", NOW - 40 * 60,
          {"n": 1, "focus": True, "ratio": 18.9, "barrier": True}, NOW + 3 * H, excl="gpu"),
        w("alpha_train_s3", "proj-a", root_a, q_a, "等屏障放行", NOW - 10 * 60,
          {"n": 2, "focus": True, "ratio": 18.9, "barrier": False, "behind": ["proj-a", "alpha_train_s2"]}, NOW + 5 * H),
        # 推演里排不上；一直因 CPU 被挡了 15 分钟（worker 满 10 分钟才写 cpu_wait）：工作台出告警
        w("beta_eval_s1", "proj-b", root_b, q_b, "CPU 不够：要 8 核（同名 近 3 次峰值 ×1.1），按记账只剩 2.0 核（配额 17）", NOW - 20 * 60,
          {"n": 3, "focus": False, "ratio": 1.6, "barrier": False}, None, cpu_wait=900),
        w("beta_eval_s2", "proj-b", root_b, q_b, "被临时指令挡住：pause", None, None, None, held="pause"),
        w("beta_eval_s3", "proj-b", root_b, q_b, "等的 beta_prep 跑失败了，不会放行：修好后用 labmon queue retry 重跑它即接着等；不等了就删掉这一行的 after=",
          None, None, None, dep="failed"),                                                                                  # 卡在依赖上
        w(None, "proj-b", "/data/me/proj-b/old", "jobs/old.txt", "被旧 gpu_queue 占着", NOW - H, None, None),                   # 整条队列受阻
        w("alpha_need_w0", "proj-a", root_a, q_a, "缺本地文件：/tmp/cache/w0.pt（续租、容器重启会清空本地盘；补好文件，或在命令里先 [ -f 文件 ] || 重新生成）", NOW - 300, None, None, miss=True)]
    plan = {"t": NOW - 60, "lanes": [
        {"root": root_a, "queue": q_a, "project": "proj-a", "kind": "queue", "stuck": None, "stuck_dep": None, "jobs": [
            {"name": "alpha_train_s1", "t0": NOW - 2 * H, "t1": NOW + 8 * H, "gpus": [0], "run": True},
            {"name": "alpha_train_s2", "t0": NOW + 3 * H, "t1": NOW + 5 * H, "gpus": [1]},
            {"name": "alpha_train_s3", "t0": NOW + 5 * H, "t1": NOW + 7 * H, "gpus": [1], "after": [["proj-b", "beta_eval_s7"]]}]},
        {"root": root_b, "queue": q_b, "project": "proj-b", "kind": "queue", "stuck": "推演到 7 天后还没轮到", "stuck_dep": None, "jobs": [
            {"name": "hold_until_data", "t0": NOW - 30 * 60, "t1": NOW + H, "gpus": [], "run": True,
             "deps": [["proj-a", "alpha_train_s1"], ["proj-b", "beta_eval_s7"]]}]}]}
    status = {
        "t": NOW - 4, "pid": 4242, "host": "srv-a",
        "info": {"gpus": [{"i": 0, "uuid": "GPU-aaaa-0", "name": "NVIDIA RTX A6000", "total": 46068.0, "used": 21000.0, "free": 25068.0, "util": 95.0},
                          {"i": 1, "uuid": "GPU-aaaa-1", "name": "NVIDIA RTX A6000", "total": 46068.0, "used": 900.0, "free": 45168.0, "util": 3.0}],
                 "nproc": 144, "mem": {"limit": 122.0, "used": 19.9, "anon": 4.5, "src": "cgroup", "peak": 31.5, "failcnt": 0.0, "oom_kill": None},
                 "cpu_quota": 17.0, "cpu_ns": 201382373909614, "disk": [{"path": "/data/me", "free": 200.6, "total": 1024.0}],
                 "started": NOW - 2 * 86400, "cpu_used": 3.2, "rootfs": {"used": 27.4, "total": 750.0, "fs": "overlay", "ok": True, "shm": 0.3},
                 # 主机压力（Worker.press）：CPU 被限流 38.5%；共享盘此刻比基线慢、样本还不够一天（基线取 20 ms）；本地盘有点忙；3.10 内核没有 PSI
                 "press": {"thr": 38.5, "psi": None,
                           "nfs": {"path": "/data", "addr": "192.0.2.7", "ms": 31.4, "ops": 12.3, "mib": 40.2, "base": 20.0, "n": 120, "need": 288, "floor": 20, "min_ops": 2, "slow": True},
                           "disk": {"dev": "nvme0n1", "busy": 37.5, "await": 0.8}}},
        "gpu_procs": [{"hpid": 1001, "pid": 2001, "mb": 20500.0, "uuid": "GPU-aaaa-0", "comm": "python", "owner": "job", "job": "alpha_train_s1"},
                      {"hpid": 1002, "pid": 2002, "mb": 700.0, "uuid": "GPU-aaaa-1", "comm": "python", "owner": "keepalive"},
                      {"hpid": 1003, "pid": 2004, "mb": 150.0, "uuid": "GPU-aaaa-1", "comm": "jupyter", "owner": "other"}],
        "gate": {"on": False, "at": 0.9}, "limits": {"tags": {"record": 1}},
        "overrides": [{"kind": "pause", "target": "proj-b", "until": None, "at": NOW - 2 * H},                  # 只给这台下的（--host）
                      {"kind": "focus", "target": "proj-a", "until": NOW + 6 * H, "global": True}],            # 项目级的（主机清单 [sched.focus]，#96）
        "local": {"t": NOW - 30, "jobs": [{"project": "proj-a", "job": "alpha_train_s3", "files": ["/tmp/cache/a.pt"], "bytes": 3e9, "heal": True, "how": "copy"},
                                           {"project": "proj-b", "job": "beta_eval_s1", "files": ["/tmp/y/b.bin"], "bytes": 1e8, "heal": False, "how": None}]},
        # 本地盘（#149，worker 的 LocalDisk.summary）：labmon 各项目的缓存与单格临时、labmon 目录的总占用、开机以来 labmon 之外新写的各目录（字节）
        "storage": {"t": NOW - 3000, "local": {"proj-a": {"cache": 1.5e10, "scratch": 2e9}, "proj-b": {"cache": 0, "scratch": 0}}, "own": 1.72e10,
                    "wrote": {"since": NOW - 2 * 86400, "b": 1.02e10, "n": 5210, "pending": 0, "t": NOW - 600, "more": [3, 1.5e8],
                              "top": [["/root/.cache/huggingface/hub", 5.2e9, NOW - 3 * H], ["/root/work/ckpt", 3.1e9, NOW - 1200], ["/opt/conda/pkgs", 1.55e9, NOW - 40 * H],
                                      ["/root/.", 2e8, NOW - 86400]]},
                    "projects": {"/data/me/proj-a": "proj-a", "/data/me/proj-b": "proj-b"}},
        "voided": [{"name": "beta_x", "project": "proj-b", "t": NOW - 9 * H, "why": "独占期间同卡出现别的进程", "how": "void", "kind": "queue"}],
        "kafight": None, "watchdogs": {"frozen": [], "seen": []},
        # CPU 持续被配额限流 25 分钟（Worker.throttle，#39）：alpha_train_s1 给 4 核、1 分钟窗口实测 9.2 核
        "throttle": {"since": NOW - 1504, "for": 1500, "thr": 38.5, "alert": True, "over": [{"project": "proj-a", "name": "alpha_train_s1", "cores": 9.2, "give": 4}], "other": 0.3},
        "guest": None, "util10": {"GPU-aaaa-0": 95, "GPU-aaaa-1": 3},
        # 吃满程度（#51）：卡 1 此刻只有保活（顶到 99%），按 0 算
        "gpu_busy": {"GPU-aaaa-0": {"now": 95.0, "m10": 88.4, "h1": 72.3, "cov": 3600}, "GPU-aaaa-1": {"now": 0, "m10": 0.0, "h1": 4.2, "cov": 3600, "ka": 99.0}}, "disk": {"root": "/data/share", "mine": True, "now": None, "since": NOW - 100,
                                                                              "yield": "共享盘慢（此刻 31 ms/次，本机基线 20）"},
        "room": {"ram": 97.5, "margin": 8.0, "gpus": {"GPU-aaaa-0": 24000.0, "GPU-aaaa-1": 44000.0}, "cpu": 12.5, "cpu_cap": 17},
        "queues": [{"root": root_a, "jobs": q_a, "gpus": None, "project": "proj-a", "stop": "boundary", "empty": False,
                    "dur": {"alpha_train_s2": _dur("alpha_train_s2", 120, "alpha_train"), "alpha_train_s3": _dur("alpha_train_s3", 120, "alpha_train")}},
                   {"root": root_b, "jobs": q_b, "gpus": "0", "project": "proj-b", "stop": "boundary", "empty": True, "dur": {}}],
        "plan": plan,
        "share": {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {"proj-b": 2}, "use": {"proj-a": 18.9, "proj-b": 3.2}, "run": [["proj-a", 1.0, NOW - 2 * H, NOW + 8 * H]]},
        "running": running, "external": [], "waiting": waiting}
    return {"id": "srv-a", "label": "srv-a（A6000）", "error": None, "status_error": None, "status": status, "lan_off": False, "auto": True,
            "lw": local_writes(status["info"]["rootfs"], status["storage"]["wrote"], status["storage"]["own"]),     # overview._annotate
            "platform": {"job": "ME"}, "clock": int(NOW), "stopped": None, "age": 4.0, "worker_up": True,
            "health": {"state": "ok", "fails": 0, "since": None, "why": None}, "lease_end": NOW + 5 * 86400, "auto_res": {"at": NOW + 4 * 86400, "off": False}, "renew": None,
            "log": ["2026-11-07 07:37:49 开始 alpha_train_s1（GPU 0 GPU-aaaa-0）", "2026-11-07 07:40:01 等待 alpha_train_s2：显存不够"],
            "done": [_done("alpha_train_s0", "proj-a", "0", NOW - 5 * H, NOW - 4.5 * H, root_a, q_a, with_host=["beta_old"]),
                     _done("beta_eval_s0", "proj-b", "1", NOW - 7 * H, NOW - 6 * H, root_b, q_b),
                     _done("alpha_hold_0", "proj-a", "0", NOW - 8 * H, NOW - 7.5 * H, root_a, q_a, excl="gpu", with_gpu=["beta_eval_s0"])],
            "series": _series(60, 122.0, 2)}


def _host_b() -> dict:
    """借来的组内服务器 srv-b：一张卡、一个 proj-b 任务在跑（没有进度，预计结束要取推演里的 run 条）、guest 与约定归还的指令。
    OWNER 说好约定时间前不用（borrow_away，#30）：指令的 keep 带 away，worker 状态的 guest.away 还没作废。"""
    root, q = "/data/me/proj-b/q2", "jobs/b2.txt"
    cutoff = NOW + 6 * 86400
    keep = {"vram": 2.0, "ram": 14.5, "cpu": 1.0, "peak": {"vram": 7.5, "ram": 9.2, "cpu": 1.5}, "n": 208, "bump": 1.0, "hold": False, "away": UNTIL}
    borrow = {"holder": "OWNER", "since": NOW - 16 * H, "until": UNTIL, "for": ["proj-b"], "light": True, "away": UNTIL, "cutoff": cutoff,
              "why": "OWNER 的租期到期，提前 1 小时", "returning": None, "now": False, "back": [], "tight": None, "overdue": False, "keep": keep,
              "other": {"vram": {}, "ram": 0.5, "cpu": 0.1}, "swap": None,
              # 约定归还挡住、这台不会再放的清单（borrow.late_jobs，取下面 waiting 里 held 为 deadline 的）：工作台告警
              "late": [{"project": "proj-b", "root": root, "queue": "jobs/b3.txt", "name": "beta_big_s1", "why": "约定归还 11-14 09:00 前跑不完（估 330 分钟）", "n": 2}],
              "late_do": "换到别的在用主机（labmon worker add）；截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它",   # borrow.late_do
              "late_say": "截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它，由实验会话换到别的在用主机"}   # late_do(user=True)
    status = {
        "t": NOW - 6, "pid": 9757, "host": "srv-b",
        "info": {"gpus": [{"i": 0, "uuid": "GPU-bbbb-0", "name": "NVIDIA RTX A6000", "total": 49140.0, "used": 6754.0, "free": 42386.0, "util": 90.0}],
                 "nproc": 144, "mem": {"limit": 61.0, "used": 2.2, "anon": 0.8, "src": "cgroup", "peak": 3.0, "failcnt": 0.0, "oom_kill": None},
                 "cpu_quota": 7.0, "cpu_ns": 1, "disk": [], "started": NOW - 86400, "cpu_used": 1.1, "rootfs": {"used": 13.9, "total": 750.0, "fs": "overlay", "ok": True},
                 # 新内核有 PSI；这一分钟共享盘没有读写（ms 为空），基线已按 14 天样本算；没找到本地盘的设备、cgroup 没有限流计数
                 "press": {"thr": None, "psi": {"cpu": 0.4, "io": 2.1, "memory": 0.0},
                           "nfs": {"path": "/data", "addr": None, "ms": None, "ops": 0.0, "mib": 0.0, "base": 26.8, "n": 3900, "need": 288, "floor": 20, "min_ops": 2, "slow": False},
                           "disk": None}},
        "gpu_procs": [{"hpid": 3001, "pid": 3002, "mb": 6700.0, "uuid": "GPU-bbbb-0", "comm": "python", "owner": "job", "job": "beta_eval_s7"}],
        "gate": {"on": False, "at": 0.9}, "limits": {},
        "overrides": [{"kind": "guest", "target": "proj-b", "until": None, "at": NOW - 86400, "keep": keep},
                      {"kind": "deadline", "target": "borrow", "until": cutoff, "at": cutoff},
                      {"kind": "focus", "target": "proj-a", "until": NOW + 6 * H, "global": True}],
        "local": {"t": NOW - 30, "jobs": []},
        "storage": {"t": NOW - 3000, "local": {"proj-b": {"cache": 1.2e10, "scratch": 0}}, "own": 1.2e10, "projects": {"/data/me/proj-b": "proj-b"},
                    "wrote": {"since": NOW - 16 * H, "b": 1.7e9, "n": 12, "pending": 1, "t": NOW - 900, "more": [0, 0], "top": [["/root/beta_out", 1.6e9, NOW - H], ["/tmp/.", 1e8, NOW - 2 * H]]}},
        "voided": [], "guest": {"keep": keep, "other": {"vram": {}, "ram": 0.5, "cpu": 0.1}, "back": [], "quiet": [], "tight": None, "hit": 0,
                  "away": {"until": UNTIL, "end": None, "why": None}},
        "kafight": {"t": NOW - 600, "n": 1, "who": "不是经 ka.sh 拉起的；暂停了看门狗 PID 4242（bash keepalive_final_check.sh：提到保活程序，在循环里），还卡时恢复"},
        "keepalive": {"ctl": True, "why": None, "stuck": {"t0": NOW - 2 * H, "n": 160, "why": "ka.sh stop 退出码 1：另一个调用者正持着锁"}},   # #102：要卡时停不了
        "watchdogs": {"frozen": [{"pid": 4242, "start": 123, "cmd": "bash keepalive_final_check.sh", "cwd": "/root/demo_eval/exp", "why": "提到保活程序，在循环里", "t": NOW - 600}],
                      "seen": [{"pid": 4300, "start": 456, "cmd": "python3 check.py", "cwd": "/root", "why": "提到保活程序，没见循环"}]},
        "util10": {"GPU-bbbb-0": 90}, "gpu_busy": {"GPU-bbbb-0": {"now": 90.0, "m10": 86.0, "h1": 85.5, "cov": 1200}}, "disk": None, "room": {"ram": 40.0, "margin": 8.0, "gpus": {"GPU-bbbb-0": 20000.0}, "cpu": 4.8, "cpu_cap": 7},
        "queues": [{"root": root, "jobs": q, "gpus": None, "project": "proj-b", "stop": "boundary", "empty": False, "dur": {}}],
        "plan": {"t": NOW - 50, "lanes": [{"root": root, "queue": q, "project": "proj-b", "kind": "queue", "stuck": None, "stuck_dep": None, "jobs": [
            {"name": "beta_eval_s7", "t0": NOW - H, "t1": NOW + 2 * H, "gpus": [0], "run": True},
            {"name": "beta_eval_s8", "t0": NOW + 2 * H, "t1": NOW + 4 * H, "gpus": [0]}]}]},
        "share": {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {"proj-b": 2}, "use": {"proj-a": 18.9, "proj-b": 3.2}, "run": [["proj-b", 1.0, NOW - H, NOW + 2 * H]]},
        "running": [{"kind": "queue", "queue": q, "root": root, "project": "proj-b", "name": "beta_eval_s7", "pid": 3002, "gpus": ["GPU-bbbb-0"], "tag": None,
                     "hold": False, "stop": "boundary", "use": {"t": NOW - 6, "nproc": 2, "ram": 2.3, "ram_peak": 2.5, "vram": 6700.0, "vram_peak": 6900.0,
                                                                  "with_host": [], "with_gpu": ["stray_proc"], "cores": 1.2},
                     "cmd": "python eval.py --seed 7",
                     "est": {"ram": 3.0, "vram": 7.0, "util": 80, "src": "提示值", "ram_src": "提示值", "cpus": 1, "cpu_src": "缺省 1 核"},
                     "acct": {"ram": 3.0, "vram": 7168, "cpu": 1.2}, "vrel": None,
                     "log": "logs/beta_eval_s7.log", "tail": ["eval batch 3"], "vram": 7.0, "excl": None, "est_min": 180.0, "oom0": None, "owner_gpu": None,
                     "wait": 0.5, "link": "proj-b", "t0": NOW - H}],
        "external": [], "waiting": [{"kind": "queue", "queue": "jobs/b3.txt", "root": root, "project": "proj-b", "name": "beta_big_s1", "excl": None, "est": None,
                                     "why": "约定归还 11-14 09:00 前跑不完（估 330 分钟）", "since": NOW - 600, "cpus": None, "io": None, "cpu_wait": None,
                                     "miss": False, "held": "deadline", "dep": None, "pos": None, "start": None}]}
    return {"id": "srv-b", "label": "srv-b", "error": None, "status_error": None, "status": status, "lan_off": False, "auto": True, "platform": None,
            "lw": local_writes(status["info"]["rootfs"], status["storage"]["wrote"], status["storage"]["own"]),
            "clock": int(NOW), "stopped": None, "age": 6.0, "worker_up": True, "health": {"state": "ok", "fails": 0, "since": None, "why": None},
            "lease_end": cutoff + H, "renew": None, "borrow": borrow,
            "log": ["2026-11-07 08:50:36 worker 启动 PID=9757 主机=srv-b（容器 2026-11-06 08:58:01 启动）"],
            "done": [_done("beta_eval_s6", "proj-b", "0", NOW - 3 * H, NOW - 1.2 * H, root, q)], "series": _series(30, 61.0, 1)}


def _strip(kind: str) -> list:
    return [[kind, 0.8] if k % 9 else None for k in range(168)]


def _stats(job: float, ka: float) -> dict:
    return {"n": 264, "hours": 46, "frac": {"job": job, "unknown": 0.0, "keepalive": ka, "idle": round(1 - job - ka, 3), "down": 0.0},
            "h": {"job": round(46 * job, 1), "unknown": 0.0, "keepalive": round(46 * ka, 1), "idle": 0.0, "down": 0.0},
            "share": 0.8, "share_h": 37.1, "util_job": 91.2, "vram_job": 19286, "cpu_real": 0.21, "mem_real": 6.3}


def _server(sid: str, holder: str, state: str | None, **kw) -> dict:
    sample = None if state in (None, "off", "down") else {
        "state": state, "work": [] if state == "idle" else [{"kind": "job" if state == "job" else "keepalive", "label": "train.py" if state == "job" else "keep_alive.py",
                                                            "rule": None, "top": 100, "mb": 6748, "n": 1, "names": ["train.py · --lr 0.1", "train.py · --lr 0.2"],
                                                            "cwd": f"/data/share/{holder.lower()}/exp", "chain": ["bash run.sh"], "args": "python train.py", "etime": 48967, "cpu_s": 4.0, "pid": 100,
                                                            **({"owner": holder, "ka_word": f"/data/share/{holder.lower()}/exp/train.py"} if state == "job" else {})}],
        "util": 82.3, "util_real": 82.3 if state == "job" else 0, "vram": 6754.0, "vram_total": 46068.0, "vram_real": 6754.0 if state == "job" else 0,
        "vram_ka": 0 if state == "job" else 6748, "cpu": 1.69, "cpu_real": 1.0, "cpu_quota": 17.0, "nproc": 144.0,
        "mem": {"limit": 122.0, "used": 9.2, "anon": 1.0}, "mem_real": 5.9, "mem_anon": 0.0, "mem_ka": 3.3, "share": state != "job",
        "gpus": [{"i": 0, "uuid": f"GPU-{sid}-0", "name": "NVIDIA RTX A6000", "used": 6754.0, "total": 46068.0, "util": 82.3}],
        "started": NOW - 3 * 86400, "root": {"total": 750.0, "used": kw.pop("root_gb", 0.4), "fs": "overlay", "ok": True}, "vscode": state == "idle", "terms": 1, "guard": None,
        "t": int(NOW - 300)}
    wrote = kw.pop("wrote", None)
    base = {"id": sid, "holder": holder, "job": holder, "label": holder, "ssh": "root@192.0.2.9", "port": 15100 + len(sid), "pool": "pool-public", "public": True,
            "gpus": len(sample["gpus"]) if sample else 1,
            "last": NOW - 300, "error": None, "down": None, "fails": 0, "since": None, "started": NOW - 3 * 86400, "lease_end": NOW + 4 * 86400,
            "last_job": NOW - 100, "state": state, "sample": sample, "strip": _strip(state or "idle"), "h0": int(NOW // 3600 * 3600) - 167 * 3600, "idle_h": 0,
            "s7": _stats(0.2, 0.7), "s30": _stats(0.3, 0.6), "guard": {"on": False, "status": "off", "since": None}, "borrow": None, "using": "",
            "manage": {"on": False, "auto": False, "opt_out": False, "hosted": False, "account": None, "can_toggle": False, "worker_up": False, "state": "no_account", "blocked": False, "why": "未开通看板账号，保持只读"},
            "reserve": {"vram": 2.0, "ram": 6.6, "cpu": 1.0, "peak": {"vram": 7.5, "ram": 9.2, "cpu": 1.5}, "n": 208, "bump": 1.0}}
    base.update(kw)
    base["lease_cut"] = base["lease_end"] - H if base["lease_end"] else None     # 对方租期截止（borrow.cutoff：到期前 1 小时）
    base["lw"] = local_writes(sample["root"], wrote) if sample else None         # fleet.server_lw
    return base


def _fleet(mine_host: dict) -> dict:
    boot = lambda sid, holder: {  # noqa: E731
        "image": "registry.local/lab/ubuntu:" + holder.lower(), "ip": "192.0.2.9", "ports": {"22": "15158"}, "cpu": 17, "memory": 122, "disk": 750, "gpu": 1,
        "container": "c" * 12, "role_id": "r" * 8, "pool": "pool-public", "created": "2026-11-05 10:36:50", "gpu_uuids": [f"GPU-{sid}-0"], "holder": holder, "job": holder,
        "src": "平台核对", "t": NOW - 86400, "job_id": "j" * 8, "clone_job": "j" * 8, "clone_t": NOW - 2 * 86400, "has_clone": True,
        "run_cmd": "/etc/init.d/ssh restart && sleep infinity", "volumes": ["/nfs/lab → /data/share（rw）"]}
    person = lambda slots: {  # noqa: E731
        "image": "registry.local/lab/ubuntu:base", "run_cmd": "/etc/init.d/ssh restart && sleep infinity", "note": None, "src": "job", "saved": True,
        "t": NOW - 86400, "slots": slots}
    servers = [
        _server("srv-b", "OWNER", "job", lease_end=NOW + 6 * 86400 + H, guard={"on": False, "status": "borrowed"},
                borrow={"since": NOW - 16 * H, "until": UNTIL, "for": ["proj-b"], "by": "ME", "away": UNTIL, "returned": None}, reserve=None,
                manage={"on": False, "auto": False, "opt_out": False, "hosted": False, "account": "owner", "can_toggle": False, "worker_up": True, "state": "borrowed", "blocked": False, "why": "当前处于借用中，归还后按本人设置恢复"},
                strip=[["job", 0.0, ["ME"]] if k >= 152 else ["keepalive", 0.8] for k in range(168)]),
        # 本地盘开机以来写了 6.2 GiB（过门槛）：探针扫出的各目录
        _server("srv-d", "PERSON3", "keepalive", idle_h=15, lease_end=NOW + 20 * H, using="VS Code 远程连着", root_gb=6.2,
                wrote={"since": NOW - 3 * 86400, "t": NOW - 1800, "b": 6.0e9, "n": 812, "partial": False, "pending": 0, "err": None, "more": [5, 2e8],
                       "top": [["/root/data/out/run1", 4.0e9, NOW - 5 * H], ["/root/.vscode-server", 1.2e9, NOW - 2 * H], ["/home/u/.cache/pip", 6e8, NOW - 50 * H]]},
                manage={"on": False, "auto": False, "opt_out": True, "hosted": False, "account": "person3", "can_toggle": True, "worker_up": False, "state": "opt_out", "blocked": False, "why": "已切为仅监控（不自动拉起 worker）"},
                guard={"on": True, "status": "ours", "since": NOW - 2 * H, "t": NOW - H, "until": NOW + 5 * 60, "by": "看板", "at": NOW - H}),
        _server("srv-e", "PERSON4", "down", down="连不上：timeout",
                platform_fault={"src": "auto", "since": NOW - H, "t": NOW - 900, "reason": "SSH 持续失联，平台作业仍在运行或排队"}, since=NOW - H, last=NOW - H, fails=3, lease_end=NOW + 2 * 86400, strip=[None] * 168,
                guard={"on": True, "status": "fail", "fail": {"msg": "ssh 失败"}, "at": NOW + 600, "since": NOW - H}, reserve=None),
        _server("srv-g", "PERSON6", "idle", pool="pool-private", public=False, guard={"on": True, "status": "wait", "since": NOW - 30 * 60, "at": NOW + 30 * 60}),
        _server("srv-h", "PERSON7", "job", guard={"on": False, "status": "off", "since": None}, reserve=None),
        _server("srv-i", "PERSON8", "down", down="连不上：Connection refused", platform_stopped=True, can_remove=True,
                since=NOW - 2 * H, last=NOW - 2 * H, fails=6, lease_end=None, strip=[None] * 168,
                guard={"on": False, "status": "off", "since": None}, reserve=None)]
    # 自用主机（#58）：字段与组内服务器同名，sample 与探针的 analyze 同形（fleet.from_worker 由 worker 状态换出：按任务归组、不带 pid、没有保活进程树单独的量）
    info = mine_host["status"]["info"]
    mine = [{"id": "srv-a", "holder": "ME", "job": "ME", "label": mine_host["label"], "pool": "pool-private", "ssh": "root@192.0.2.1", "port": 15155, "mine": True, "public": False,
             "gpus": len(info["gpus"]),
             "state": "job", "lease_end": mine_host["lease_end"], "work": [{"kind": "job", "label": "alpha_train_s1", "mb": None}, {"kind": "unknown", "label": "jupyter", "mb": 150.0}],
             "last": mine_host["status"]["t"], "error": None, "down": None, "since": None, "started": info["started"], "guard": {"on": False, "status": "worker"},
             "sample": {"state": "job", "util": 49.0, "util_real": 49.0, "vram": 21900.0, "vram_total": 92136.0, "vram_real": 20650.0, "vram_ka": 700.0,
                        "cpu": 3.2, "cpu_real": 3.2, "cpu_quota": 17.0, "nproc": 144, "mem": info["mem"], "mem_real": 19.9, "mem_ka": None, "share": False,
                        "gpus": [{**{k: g[k] for k in ("i", "uuid", "name", "used", "total", "util")}, "busy": mine_host["status"]["gpu_busy"].get(g["uuid"])} for g in info["gpus"]],
                        "root": info["rootfs"],
                        "started": info["started"],
                        "work": [{"kind": "job", "label": "alpha_train_s1", "mb": 20500, "n": 1, "names": [], "etime": 7200, "cwd": "/data/me/proj-a/q1", "owner": "ME"},
                                 {"kind": "job", "label": "labmon 之外：jupyter", "mb": 150, "n": 1, "names": [], "etime": None, "cwd": None, "owner": "ME"},
                                 {"kind": "keepalive", "label": "保活", "mb": 700, "n": 1, "names": [], "etime": None, "cwd": None}]},
             "strip": _strip("job"), "h0": int(NOW // 3600 * 3600) - 167 * 3600, "idle_h": 0, "s7": _stats(0.9, 0.05), "s30": _stats(0.85, 0.1),
             "lw": mine_host["lw"]}]
    holders = [{"holder": h, "servers": [s], **_stats(0.3, 0.6), "borrowed": [], "lent": []}
               for h, s in (("PERSON3", "srv-d"), ("PERSON4", "srv-e"), ("PERSON6", "srv-g"), ("GONE", "srv-z"))]
    # 借卡（#52）：ME 借 OWNER 的 srv-b 16 小时，OWNER 那边这段记成“借出”；ME 的自用主机 srv-a 也有用量
    holders += [{"holder": "ME", "servers": ["srv-a"], **_stats(0.88, 0.1), "hours": 62, "borrowed": [{"id": "srv-b", "from": "OWNER", "h": 16.0}], "lent": []},
                {"holder": "OWNER", "servers": ["srv-b"], **_stats(0.0, 0.65), "borrowed": [], "lent": [{"id": "srv-b", "to": "ME", "h": 16.0}]}]
    holders[-1]["frac"].update(idle=0.0, lent=0.35)
    holders[-1]["h"].update(lent=16.0)
    holders[-1]["util_job"] = None
    return {"ops": {"t": NOW, "boot": {"srv-b": {**boot("srv-b", "OWNER"), "spec": "s2a"}, "srv-d": {**boot("srv-d", "PERSON3"), "spec": "s2a"},
                                       "srv-i": {**boot("srv-i", "PERSON8"), "job_id": "j_stopped_i", "spec": "s2a"},
                                       "srv-a": {**boot("srv-a", "ME"), "pool": "pool-private", "spec": "s1"}},
                    "platform": {"t": NOW - 600, "user": "lab", "running": [
                        {"id": "j" * 8, "name": "OWNER", "pool": "pool-public", "created": "2026-11-05 10:36:50", "left": "6d 11h", "sid": "srv-b"},
                        {"id": "j_own_4gpu", "name": "ME-4gpu", "pool": "pool-private", "created": "2026-11-06 09:00:00", "left": "5d 18h", "sid": None,
                         "ip": "192.0.2.1", "ssh": "root@192.0.2.1", "port": 15160, "gpu": 4,
                         "image": "registry.local/lab/ubuntu:me", "suggested_id": "1-15160", "suggested_holder": "ME"},
                        {"id": "j_member_unlisted", "name": "PERSON3-2", "pool": "pool-public", "created": "2026-11-06 10:00:00", "left": "6d 2h", "sid": None,
                         "ip": "192.0.2.2", "ssh": "root@192.0.2.2", "port": 15162, "gpu": 1,
                         "image": "registry.local/lab/ubuntu:base", "suggested_id": "2-15162", "suggested_holder": "PERSON3"},
                    ],
                                 "stopped": ["srv-i"],
                                 "stopped_evidence": {"srv-i": {"source": "roles", "confirmed_at": NOW - 600, "job_id": "j_stopped_i", "identity_ok": True}},
                                 "issues": ["PERSON4 的作业在平台上找不到", "PERSON8（srv-i）：平台上没有运行中的 PERSON8（pool-public）"], "changes": []},
                    "op": None, "session": {"logged_in": True, "at": NOW - 86400, "until": NOW + 86400, "state": "ok", "auto_relogin": True, "relogin_state": "ok", "backoff": None, "probe_t": NOW - 3600, "probe_err": None, "lost_at": None, "lost_why": None},
                    "names": {"sync": "与平台核对", "renew": "续租", "ka": "开保活", "off": "关机", "swap": "换人", "move": "换节点", "open": "开机", "merge": "合并多卡", "borrow": "借来用", "recover": "自动拉起",
                              "grab": "自动抢卡", "grab_reconcile": "抢卡核对", "grab_resolve": "抢卡善后"},
                    "guard": {"idle_min": 60, "watch_min": 5},
                    "auto_renew": {"enabled": False, "pool_enabled": True, "window_h": 24, "drain_h": 2,
                                   "force_warn_min": 60, "grace_stop_min": 40, "force_renew_min": 30,
                                   "ignore_mine_lw": False, "skip": {}, "tried": {}, "grace_stop": {}, "blocked": {}},
                    "auto_recover": {"enabled": False, "down_min": 3, "skip": {}, "tried": {}, "cooldown": {}},
                    "people": {"ME": person(["srv-a"]), "OWNER": person(["srv-b"]), "PERSON3": person(["srv-d"]), "PERSON4": person(["srv-e"]),
                               "PERSON5": person([]), "PERSON6": person(["srv-g"]), "PERSON8": person(["srv-i"]), "NEWBIE": {**person([]), "src": "default", "note": "下个月来"}},
                    "defaults": {"image": "registry.local/lab/ubuntu:base", "run_cmd": "/etc/init.d/ssh restart && sleep infinity", "saved": True},
                    "pools": {"pool-private": {"private": True, "ref": "srv-a", "spec": "s1", "hosts": [],
                                               "specs": [{"specificationId": "s1", "specificationName": "priv-1GPU", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
                                               "avail_gpus": 2, "exhausted": False,
                                               "nodes": ["root@192.0.2.1"]},
                              "pool-public": {"private": False, "ref": "srv-b", "spec": "s2a", "hosts": [],
                                              "specs": [{"specificationId": "s2a", "specificationName": "nodeA-1GPU", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
                                                        {"specificationId": "s2b", "specificationName": "nodeB-1GPU", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
                                              "avail_gpus": 2, "exhausted": False,
                                              "nodes": ["root@192.0.2.9", "root@192.0.2.10"]}},
                    "pools_t": NOW - 86400, "volumes": [{"path": "/nfs/lab", "name": "lab"}], "port_range": [15151, 15199]},
            "servers": servers, "mine": mine, "holders": holders,
            "unknown": [{"id": "srv-d", "holder": "PERSON3", "kind": "unknown", "label": "宿主机 PID 777（容器里找不到）", "mb": 5000, "cwd": None, "chain": [], "names": []}],
            "quota": {"private": 3, "private_servers": 2, "private_stopped": 0, "private_max": 4, "public": 4, "public_servers": 4, "public_stopped": 1, "public_max": 2, "private_pools": ["pool-private"]},
            "interval": 600, "share": {"vram": 0.3, "util": 30, "cpu": 0.3, "mem": 0.3},
            "names": {"job": "实验", "unknown": "未识别", "keepalive": "只有保活", "idle": "空闲", "down": "掉线"}}


def local_disk_host(hid: str) -> dict:
    """合成独立机心跳，预览和页面测试统一经 local_view 生成树。"""
    gib = 2 ** 30
    t = NOW - 120
    private = hid == "workstation"
    root = "/work"
    folder = "projects/orbit" if private else "users/alice/projects/orbit"
    project = dict(dir=folder, b=22 * gib, m=NOW - 1800, d24=2 * gib, top=[["ckpts", 22 * gib, NOW - 1800]])
    tmp = dict(cache=int(8.2 * gib), scratch=int(2.3 * gib), m=NOW - 3600)
    work = dict(root=root, t=t, projects={"orbit": project}, common=dict(tmp=tmp["cache"] + tmp["scratch"]), public_units=[])
    if not private:
        def member(hot, cold, partial=False):
            return dict(b=hot * gib, m=t if hot else None, top=[["notes", hot * gib, t]] if hot else [],
                        ext_b=cold * gib, ext_partial=partial,
                        ext=[dict(name="d_drive", b=cold * gib, m=t - 86400, is_dir=True, partial=partial)])

        work["users"] = {"alice": member(0, 180), "bob": member(12, 320), "carol": member(0, 1500, True)}
        work["common"].update(datasets=4 * gib, other=2 * gib)
        work["ext_mounts"] = [dict(path="/mnt/ext", total=int(5.5 * 2 ** 40), used=int(3.4 * 2 ** 40), free=int(2.1 * 2 ** 40))]
        work["public_units"] = [
            dict(u="datasets/.", b=4 * gib, ext_b=90 * gib, n=12, m=NOW - 7200, cold=0, t=t, partial=True, children=[
                dict(name="local-cache", b=4 * gib, n=12, m=NOW - 7200, cold=0, is_dir=True),
                dict(name="corpus-ext", b=90 * gib, n=1200, m=NOW - 86400 * 30, cold=30 * gib, is_dir=True, external=True)]),
            dict(u="weights/.", b=0, ext_b=int(7.5 * gib), n=0, m=None, cold=0, t=t, partial=True, children=[
                dict(name="encoder-ext", b=int(7.5 * gib), n=3, m=NOW - 86400 * 95, cold=int(7.5 * gib), is_dir=True, external=True)])]
    work["b"] = project["b"] + sum(work["common"].values()) + sum(r["b"] for r in work.get("users", {}).values())
    return dict(id=hid, standalone=True, data_root=root, owner="boss" if private else None,
                status=dict(storage=dict(work=work, local={"orbit": tmp})))


def _local_domain(hid: str) -> dict:
    work = local_disk_host(hid)["status"]["storage"]["work"]
    df = dict(total=5.0e11, free=3.1e11, used=1.9e11, t=work["t"])
    return DK.domain_summary(dict(work, domain_id="local:" + hid, kind="local", host=hid, df=df,
                                  at=work["t"], pending=0, work_b=work["b"]))


def _disk() -> dict:
    owner = lambda name, b, **kw: {  # noqa: E731
        "name": name, "person": True, "public": False, "dirs": [name.lower()], "b": b, "n": 150237, "m": NOW - 900, "cold": 2e8, "d24": 7e9, "d7": 8.5e9,
        "t0": NOW - 3600, "pending": 0, "limit": None, "over": False,
        "units": [{"u": f"{name.lower()}/archives", "b": b * 0.4, "n": 167, "m": NOW - 16000, "cold": 0, "d24": 4.6e9, "d7": 5e9, "t": NOW - 2000, "s": 12, "due": NOW + 3600, "top": [["big.tar", 3e10]],
                   "children": [{"name": "aurora", "b": b * 0.25, "n": 98, "m": NOW - 16000, "cold": 0, "is_dir": True},
                                {"name": "pebble", "b": b * 0.12, "n": 49, "m": NOW - 86400 * 100, "cold": b * 0.12, "is_dir": True}]},
                  {"u": f"{name.lower()}/codex-remote-batch/snapshots/run_20261107_seed0_lr3e4_bs256_warmup2000_long", "b": b * 0.1, "n": 9, "m": NOW - 5000, "cold": 3e9, "d24": 1e9, "d7": 1e9,
                   "t": NOW - 4000, "s": 3, "due": NOW + 3600, "top": [["step_120000.ckpt", 1e10]]},  # 长目录名：表格不被撑出横向滚动（#108）
                  {"u": f"{name.lower()}/new", "b": None, "n": None, "m": None, "cold": None, "d24": None, "d7": None, "t": None}],
        "spark": [[NOW - 86400 * 3, b * 0.95], [NOW - 86400, b * 0.98], [NOW, b]], **kw}
    d = {"domain_id": "@shared", "root": "/data/share", "scanner": "srv-a", "at": NOW - 60, "df": {"total": 1.1e12, "free": 2.2e11, "used": 8.75e11, "t": NOW},
         "worker_home_dirs": ["labmon"],
         "domains": [
             {"domain_id": "@shared", "kind": "shared", "df": {"total": 1.1e12, "free": 2.2e11, "used": 8.75e11, "t": NOW}, "at": NOW - 60, "pending": 3},
             {"domain_id": "bay", "kind": "shared", "df": {"total": 2.0e12, "free": 9.0e11, "used": 1.1e12, "t": NOW - 90}, "at": NOW - 90, "pending": 0},
             _local_domain("gpu-ext"), _local_domain("workstation"),
         ],
         "owners": [owner("OWNER", 1.78e11, limit=200), owner("ME", 1.2e11, limit=100, over=True), owner("PERSON3", 5e10),
                    {"name": "公共", "person": False, "public": True, "dirs": [".vscode-server", "datasets", "envs", "labmon", "weights"], "b": 4.5e10, "n": 460, "m": NOW - 5000, "cold": 1.2e10, "d24": 1.5e9, "d7": 2e9, "t0": NOW - 7000, "pending": 0, "limit": None, "over": False,
                     "units": [
                         {"u": "weights/llama-8b", "b": 2.2e10, "n": 18, "m": NOW - 86400 * 10, "cold": 0, "d24": 0, "d7": 0, "t": NOW - 6000, "s": 4, "due": NOW + 3600, "top": [["model.safetensors", 1.6e10]]},
                         {"u": "datasets/imagenet", "b": 1.2e10, "n": 240, "m": NOW - 86400 * 120, "cold": 1.2e10, "d24": 0, "d7": 0, "t": NOW - 6500, "s": 6, "due": NOW + 3600, "top": [["train.tar", 1e10]]},
                         {"u": "envs/pt24", "b": 6e9, "n": 120, "m": NOW - 5000, "cold": 0, "d24": 1.5e9, "d7": 2e9, "t": NOW - 5000, "s": 2, "due": NOW + 3600, "top": [["site-packages", 4e9]]},
                         {"u": "envs/.", "b": 0, "n": 1, "m": NOW - 5000, "cold": 0, "d24": 0, "d7": 0, "t": NOW - 5000, "s": 1, "due": NOW + 3600,
                          "children": [
                              {"name": "pt24-link", "b": 0, "n": 0, "m": None, "cold": 0, "is_dir": True, "symlink": True},
                              {"name": "README.md", "b": 0, "n": 1, "m": NOW - 5000, "cold": 0, "is_dir": False},
                          ]},
                         {"u": "datasets/.", "b": 0, "n": 1, "m": NOW - 6500, "cold": 0, "d24": 0, "d7": 0, "t": NOW - 6500, "s": 1, "due": NOW + 3600,
                          "children": [{"name": "MANIFEST.json", "b": 0, "n": 1, "m": NOW - 6500, "cold": 0, "is_dir": False}]},
                         {"u": "labmon/hosts", "b": 2e9, "n": 42, "m": NOW - 120, "cold": 0, "d24": 0, "d7": 0, "t": NOW - 7000, "s": 1, "due": NOW + 3600, "top": [["status.json", 1e6]]},
                         {"u": ".vscode-server/extensions", "b": 3e9, "n": 40, "m": NOW - 86400 * 40, "cold": 0, "d24": 0, "d7": 0, "t": NOW - 7000, "s": 1, "due": NOW + 3600, "top": []},
                     ], "spark": [[NOW - 86400 * 3, 4e10], [NOW - 86400, 4.05e10], [NOW, 4.2e10]]},
                    {"name": "stray_dir", "person": False, "public": False, "dirs": ["stray_dir"], "b": 0, "n": 0, "m": None, "cold": 0, "d24": 0, "d7": 0, "t0": None, "pending": 3, "limit": None, "over": False, "units": [], "spark": []},
                    {"name": "EXPORT_GONE", "person": False, "public": False, "dirs": [], "b": 0, "n": 0, "m": None, "cold": 0, "d24": -5e9, "d7": -5e9, "t0": None, "pending": 0, "limit": None, "over": False, "units": [], "spark": []}],
         "eta": 11.8, "eta7": 13.1, "units": 339, "pending": 3, "unscanned": 5e10, "d24": 1.9e10, "d7": 2.3e10, "cold": 2.3e11,
         "hist": [[NOW - k * 6 * 3600, 8.4e11 + k * 1e9] for k in range(28, -1, -1)], "warn_gb": 30, "soon_days": 3, "burst_gb": 30,
         "names": ["ME", "OWNER", "PERSON3"], "owners_set": {"stray_dir": "OWNER"}, "public_dirs": ["datasets", "envs", "labmon", "weights"], "now": "/data/share/owner/x",
         "ours": {"base": "/data/share/me", "dirs": [{"u": "/data/share/me/proj-a", "name": "proj-a", "b": 5.7e10, "t": NOW - 3000, "p": "proj-a"},
                                                     {"u": "/data/share/me/envs", "name": "envs", "b": 2e10, "t": NOW - 3000, "p": None},
                                                     {"u": "/data/share/me/old_stuff", "name": "old_stuff", "b": 1e10, "t": NOW - 3000, "p": None}]},
         "yield": "共享盘慢（此刻 31 ms/次，本机基线 20）",
         "colors": {"ME": "#7F77DD", "OWNER": "#1D9E75", "PERSON3": "#D85A30"},
         "alerts": [{"key": "burst:OWNER", "msg": "共享盘：OWNER 24 小时涨了 40 GiB", "notify": True}, {"key": "over:ME", "msg": "ME 超过提醒线 100 GiB", "notify": False}]}
    tree = DK.storage_tree(d, NOW)
    ref_meta = {
        "weights/llama-8b": {"active_refs": 2, "recent_refs": 5, "last_ref_at": NOW - 300, "ref_projects": ["proj-a"], "ref_users": ["ME"], "coverage_note": DK.COVERAGE_NOTE, "cleanup": None},
        "datasets/imagenet": {"active_refs": 0, "recent_refs": 1, "last_ref_at": NOW - 86400 * 20, "ref_projects": ["proj-b"], "ref_users": ["OWNER"], "coverage_note": DK.COVERAGE_NOTE,
                              "cleanup": {"marked_at": NOW - 86400 * 2, "retain_until": NOW + 86400 * 12, "retain_days": 14, "remaining_days": 12, "marked_by": "admin", "reason": "已有新版本 orbit-v2", "replacement": ""}},
        "envs/pt24": {"active_refs": 0, "recent_refs": 0, "last_ref_at": None, "ref_projects": [], "ref_users": [], "coverage_note": DK.COVERAGE_NOTE, "cleanup": None},
    }
    d["tree"] = tree
    d["public_resources"] = [{**r, **ref_meta.get(r["relative_path"], {"active_refs": 0, "recent_refs": 0, "last_ref_at": None, "ref_projects": [], "ref_users": [], "coverage_note": DK.COVERAGE_NOTE, "cleanup": None})}
                             for r in tree["resources"]]
    return d


# 登记的全局视图（overview._regs）：在用的取状态里的 queues，已归还的（代读的那台这轮没连上：stale）、主机清单里没有的取登记文件
def _regs(a: dict, b: dict) -> list[dict]:
    st = lambda h: [{k: q[k] for k in ("root", "jobs", "project", "stop", "gpus", "empty", "sleeping") if k in q} for q in h["status"]["queues"]]   # noqa: E731
    # 在用主机带资源池与上一台 prev（同池最近归还的自用主机，接上卡排第一，#95）
    # srv-a 上 proj-b 的 jobs/bd.txt 跑空满 2 天已休眠：项目页已收起（项目摘要的 quiet），管理抽屉数进“跑完”、逐条里不列并标含已休眠（#121、#164）
    return [{"host": "srv-a", "label": a["label"], "state": "active", "returned": None, "home": "/data/me/labmon", "stale": False, "t": NOW - 4,
             "queues": st(a) + [{"root": "/data/me/proj-b/qd", "jobs": "jobs/bd.txt", "project": "proj-b", "stop": None, "gpus": None, "empty": True, "sleeping": True}],
             "pool": "pool-mine", "prev": "srv-old3"},
            {"host": "srv-b", "label": b["label"], "state": "active", "returned": None, "home": "/data/me/labmon", "stale": False, "t": NOW - 6, "pool": None, "prev": None,
             # jobs/b4.txt 刚登记、项目快照里还没有这条车道：抽屉里写“下一轮采集后显示”；proj-b 的 jobs/b3.txt 反过来，monitor.toml 写了、没登记：“只显示”
             "queues": st(b) + [{"root": "/data/me/proj-b/q2/", "jobs": "jobs/b4.txt", "project": "proj-b", "stop": "file:STOP", "gpus": None, "empty": False}]},
            # 交给算力池的（#24、#671：登记在池的共享队列里）：在用的之后、已归还的之前
            {"host": "pool", "label": "算力池", "state": "pool", "returned": None, "home": "/data/me/labmon", "stale": False, "t": NOW,
             "queues": [{"root": "/data/me/proj-a/pq", "jobs": "jobs/p.txt", "project": "proj-a", "stop": "term", "gpus": None, "added": "2026-11-17 09:00",
                         "added_t": NOW - H, "key": "pq__jobs_p.txt__abcdef", "shared": "shared"}]},
            {"host": "srv-old2", "label": "srv-old2（借 X）", "state": "returned", "returned": NOW - 30 * H, "home": "/data/me/labmon", "stale": True, "t": NOW - 600,
             "queues": [{"root": "/data/me/proj-b/q9", "jobs": "jobs/b9.txt", "project": "proj-b", "stop": "term", "gpus": [0, 1], "added": "2026-11-08 10:00", "key": "q9__jobs_b9.txt__abcdef"}]},
            {"host": "srv-old3", "label": "srv-old3", "state": "returned", "returned": NOW - 50 * H, "home": "/data/me/labmon", "stale": False, "t": NOW,
             "queues": [{"root": "/data/me/proj-b/q8", "jobs": "jobs/b8.txt", "project": "proj-b", "stop": None, "gpus": None, "added": "2026-11-07 10:00", "key": "q8__jobs_b8.txt__abcdef"}]},
            {"host": "old-id", "label": "old-id", "state": "unlisted", "returned": None, "home": "/data/me/labmon", "stale": False, "t": NOW,
             "queues": [{"root": "/data/me/proj-a/z", "jobs": "jobs/z.txt", "project": "proj-a", "stop": None, "gpus": None, "added": "2026-10-30 10:00", "key": "z__jobs_z.txt__abcdef"}]},
            {"host": "srv-x", "label": "srv-x", "state": "unlisted", "returned": None, "home": "/data/me/labmon", "stale": False, "t": NOW, "queues": []}]


# 项目配置的只读摘要（serve.Overview.cfg_info）；stale 是数据过期的实际门槛（iv 是 monitor.toml 的采集间隔，B 用 --interval 定死了、两者不同）
cfg_stale = lambda iv, st: {"s": stale_limit(iv, st), "runs": STALE_RUNS, "pad": STALE_PAD_S, "iv": iv}  # noqa: E731
CFG_A = {"path": "/Users/me/.local/state/labmon/projects/proj-a/monitor.toml", "out_dir": "/Users/me/.local/state/labmon/projects/proj-a/out", "title": "Alpha 实验", "interval": 120, "interval_fixed": False,
         "refresh": 60, "hide_done_hours": 24,
         "groups": [{"id": "E1", "label": "E1 主实验", "color": "#7F77DD"}, {"id": "abl", "label": "消融", "color": "#1D9E75"}], "auto_groups": True,
         "markers": [{"date": "2026-11-07", "label": "开题", "ts": time.mktime((2026, 11, 7, 23, 59, 59, 0, 0, -1))},
                     {"date": "2026-11-13 12:00", "label": "投稿截止", "ts": time.mktime((2026, 11, 13, 12, 0, 0, 0, 0, -1))}],
         "alerts": {"gpu_idle_util": 5.0, "gpu_idle_min": 15, "stale_min": 5, "log_silent_min": 0}, "spec": cfg_spec(), "stale": cfg_stale(120, 5)}
CFG_B = {"path": "/Users/me/.local/state/labmon/projects/proj-b/monitor.toml", "out_dir": "/Users/me/.local/state/labmon/projects/proj-b/out", "title": "Beta 实验", "interval": 300, "interval_fixed": True,
         "refresh": 60, "hide_done_hours": 12, "groups": [], "auto_groups": False, "markers": [],
         "alerts": {"gpu_idle_util": 5.0, "gpu_idle_min": 15, "stale_min": 5, "log_silent_min": 30}, "spec": cfg_spec(), "stale": cfg_stale(60, 5)}
# 项目快照里的计划项进度（serve.proj_info 的 groups、ungrouped）：写明的两组与一组自动归出来的
GROUPS_A = [{"id": "E1", "label": "E1 主实验", "color": "#7F77DD", "auto": False, "total": 6, "done": 3, "failed": 1, "running": 1, "queued": 1},
            {"id": "abl", "label": "消融", "color": "#1D9E75", "auto": False, "total": 2, "done": 0, "failed": 0, "running": 0, "queued": 2},
            {"id": "ext_", "label": "ext_*", "color": "#BA7517", "auto": True, "total": 3, "done": 3, "failed": 0, "running": 0, "queued": 0}]


def overview() -> dict:
    a, b = _host_a(), _host_b()
    for h in (a, b):                                   # 主机项的吃满程度（#51）：worker 的 gpu_busy 加上曲线汇的 24 小时平均，与看板同一个函数
        h["busy"] = gpu_busy(h["status"], h["series"])
        _with_caps(h)
    occ_a = [{"p": "proj-a", "n": "alpha_train_s0", "lane": "车道 1", "t0": NOW - 5 * H, "t1": NOW - 4.5 * H, "g": [0], "st": "done"},
             {"p": "proj-b", "n": "beta_eval_s0", "lane": None, "t0": NOW - 7 * H, "t1": NOW - 6 * H, "g": [0], "st": "failed"},
             {"p": "proj-b", "n": "beta_x", "lane": None, "t0": NOW - 9 * H, "t1": NOW - 8 * H, "g": [1], "st": "stop"},
             {"p": "proj-a", "n": "alpha_train_s1", "lane": "车道 1", "t0": NOW - 2 * H, "t1": NOW + 8 * H, "g": [0], "st": "run"},
             {"p": "proj-a", "n": "alpha_train_s2", "lane": "车道 1", "t0": NOW + 3 * H, "t1": NOW + 5 * H, "g": [1], "st": "plan"},
             {"p": "proj-a", "n": "alpha_train_s3", "lane": "车道 1", "t0": NOW + 5 * H, "t1": NOW + 7 * H, "g": [1], "st": "plan", "after": [["proj-b", "beta_eval_s7"]]},
             {"p": "proj-a", "n": "cpu_prep_s0", "lane": "车道 1", "t0": NOW - 3 * H, "t1": NOW - 2 * H, "g": [], "st": "done"},
             {"p": "proj-b", "n": "cpu_eval_s1", "lane": None, "t0": NOW - 0.5 * H, "t1": NOW + 0.5 * H, "g": [], "st": "run"},
             {"p": "proj-a", "n": "cpu_pack_s2", "lane": "车道 1", "t0": NOW + 0.5 * H, "t1": NOW + H, "g": [], "st": "plan"}]
    occ_b = [{"p": "proj-b", "n": "beta_eval_s7", "lane": "车道 1", "t0": NOW - H, "t1": NOW + 2 * H, "g": [0], "st": "run"},
             {"p": "proj-b", "n": "beta_eval_s8", "lane": "车道 1", "t0": NOW + 2 * H, "t1": NOW + 4 * H, "g": [0], "st": "plan"}]
    d = {"generated": NOW, "hosts": [a, b], "colors": {"proj-a": "#7F77DD", "proj-b": "#D85A30"}, "notices": [],
            "lan": {"ok": True, "since": None, "checked": NOW}, "wake": [], "event_kinds": EVENT_KINDS, "event_cats": EVENT_CATS,
            "fleet": _fleet(a), "disk": _disk(), "occ": {"srv-a": occ_a, "srv-b": occ_b}, "regs": _regs(a, b),
            "sched": {"cap_min": 30.0, "hl_h": 24.0, "use_sum": 22.1, "cuse_sum": 22.1, "contended": False, "pool_only": False, "projects": [
                {"id": "proj-a", "person": "OWNER", "pk": "5a1c0e7d9b2f", "puse": 22.1, "w": 1, "use": 18.9, "cards": 1.0, "queued": 2, "waiting": 2, "wait_avg": 12.5, "wait_n": 3, "focus": {"until": NOW + 6 * H, "hosts": None}, "paused": None,
                 "totals": {"gpu_h": 142.5, "cpu_h": 680.0, "jobs": 24, "gpu_since": int(NOW - 25 * 86400), "cpu_since": int(NOW - 14 * 86400),
                            "by_gpu": [{"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 100.5}, {"gpu": "NVIDIA RTX A6000", "gpu_h": 42.0}]},
                 "totals_by_host": {"srv-a": {"gpu_h": 142.5, "cpu_h": 680.0, "jobs": 24, "gpu_since": int(NOW - 25 * 86400), "cpu_since": int(NOW - 14 * 86400),
                                              "by_gpu": [{"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 100.5}, {"gpu": "NVIDIA RTX A6000", "gpu_h": 42.0}]}}},
                {"id": "proj-b", "person": "OWNER", "pk": "5a1c0e7d9b2f", "puse": 22.1, "w": 2, "use": 3.2, "cards": 1.0, "queued": 1, "waiting": 1, "wait_avg": None, "wait_n": 0, "focus": None, "paused": {"until": None, "hosts": ["srv-a"], "by": {"srv-a": "amy"}},
                 "totals": {"gpu_h": 68.4, "cpu_h": 312.5, "jobs": 15, "gpu_since": int(NOW - 20 * 86400), "cpu_since": int(NOW - 20 * 86400),
                            "by_gpu": [{"gpu": "NVIDIA RTX A6000", "gpu_h": 45.2}, {"gpu": "NVIDIA RTX 4090", "gpu_h": 23.2}]},
                 "totals_by_host": {"srv-a": {"gpu_h": 45.2, "cpu_h": 200.0, "jobs": 10, "gpu_since": int(NOW - 20 * 86400), "cpu_since": int(NOW - 20 * 86400),
                                              "by_gpu": [{"gpu": "NVIDIA RTX A6000", "gpu_h": 45.2}]},
                                    "srv-b": {"gpu_h": 23.2, "cpu_h": 112.5, "jobs": 5, "gpu_since": int(NOW - 15 * 86400), "cpu_since": int(NOW - 15 * 86400),
                                              "by_gpu": [{"gpu": "NVIDIA RTX 4090", "gpu_h": 23.2}]}}}]},
            "projects": [
                {"id": "proj-a", "title": "Alpha 实验", "owner": "boss", "alerts": 1, "alert_msgs": ["srv-a 数据盘 只剩 12.5 GiB"],
                 "generated": NOW - 120, "no_work_since": None, "wait_gone_since": None,
                 "lanes": [{"host": "srv-a", "root": "/data/me/proj-a/q1", "queue": "jobs/q1.txt", "label": "车道 1", "unfinished": 4, "run": 2, "returned": None}],
                 "markers": [{"label": "开题", "ts": NOW - 3 * 86400}, {"label": "投稿截止", "ts": NOW + 3 * 86400}], "cfg": CFG_A, "groups": GROUPS_A, "ungrouped": 2,
                 "compute": {"restricted": False, "configured": None, "static_hosts": ["srv-a"], "pools": ["shared"], "pool_hosts": ["srv-a"], "borrowed_hosts": [], "hosts": ["srv-a"], "stale": []},
                 "totals": {"gpu_h": 142.5, "cpu_h": 680.0, "jobs": 24, "gpu_since": int(NOW - 25 * 86400), "cpu_since": int(NOW - 14 * 86400),
                            "by_gpu": [{"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 100.5}, {"gpu": "NVIDIA RTX A6000", "gpu_h": 42.0}]},
                 "archive_block": "还有实验：2 个任务在跑，2 个在等，清单里还有 4 个没跑完"},
                {"id": "proj-b", "title": "Beta 实验", "alerts": 0, "alert_msgs": [], "generated": NOW - 60, "no_work_since": None, "wait_gone_since": None,
                 "lanes": [{"host": "srv-a", "root": "/data/me/proj-b/q", "queue": "jobs/b.txt", "label": "车道 2", "unfinished": 1, "run": 1, "returned": None},
                           {"host": "srv-b", "root": "/data/me/proj-b/q2", "queue": "jobs/b2.txt", "label": "车道 1", "unfinished": 2, "run": 1, "returned": None},
                           {"host": "srv-b", "root": "/data/me/proj-b/q2", "queue": "jobs/b3.txt", "label": "车道 3", "unfinished": 2, "run": 0, "returned": None},
                           {"host": "srv-old2", "root": "/data/me/proj-b/q9", "queue": "jobs/b9.txt", "label": "车道 1", "unfinished": 3, "run": 0, "returned": NOW - 30 * H},
                           {"host": "srv-old3", "root": "/data/me/proj-b/q8", "queue": "jobs/b8.txt", "label": "车道 1", "unfinished": 0, "run": 0, "returned": NOW - 50 * H},
                           {"host": "srv-gone", "root": "/data/me/proj-b/q7", "queue": "jobs/b7.txt", "label": "车道 1", "unfinished": 0, "run": 0, "returned": NOW - 90 * H}],
                 "markers": [{"label": "组会", "ts": NOW + 86400}], "quiet": [{"host": "srv-a", "root": "/data/me/proj-b/qd", "queue": "jobs/bd.txt", "last": NOW - 3 * 86400, "sleeping": True}],
                 "compute": {"restricted": True, "configured": ["srv-a", "pool:shared"], "static_hosts": ["srv-a"], "pools": ["shared"], "pool_hosts": ["srv-a"], "borrowed_hosts": ["srv-b"], "hosts": ["srv-a", "srv-b"], "stale": []},
                 "totals": {"gpu_h": 68.4, "cpu_h": 312.5, "jobs": 15, "gpu_since": int(NOW - 20 * 86400), "cpu_since": int(NOW - 20 * 86400),
                            "by_gpu": [{"gpu": "NVIDIA RTX A6000", "gpu_h": 45.2}, {"gpu": "NVIDIA RTX 4090", "gpu_h": 23.2}]},
                 "cfg": CFG_B, "groups": [], "ungrouped": 0, "archive_block": None}],
            # 已归档的项目（projects.json，#97）：侧栏「已归档 N 个」与它的抽屉
            "archived": [{"id": "proj-old", "title": "Gamma 旧实验", "t": NOW - 3 * 86400, "revision": "demo-archive-100",
                          "regs": [{"host": "srv-a", "root": "/data/me/gamma/q/", "jobs": "jobs/g.txt"}, {"host": "srv-old2", "root": "/data/me/gamma/q2", "jobs": "jobs/g2.txt"}],
                          "skipped": ["srv-x（登记没读到）"],
                          "totals": {"gpu_h": 88.5, "cpu_h": 410.0, "jobs": 19, "gpu_since": int(NOW - 45 * 86400), "cpu_since": int(NOW - 30 * 86400),
                                     "by_gpu": [{"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 88.5}]}},
                         {"id": "proj-older", "title": None, "t": NOW - 20 * 86400, "regs": [], "skipped": [],
                          "totals": {"gpu_h": 36.2, "cpu_h": 0.0, "jobs": 7, "gpu_since": int(NOW - 60 * 86400),
                                     "by_gpu": [{"gpu": "NVIDIA RTX A6000", "gpu_h": 36.2}]}}],
            "hostcheck": hostcheck(), "server": {"role": "primary", "id": "dashboard-host-a1b2c3", "since": NOW - 86400, "holder": None, "renew": None,
                                                 "until": None, "bad": None, "home": None, "say": ""},
            "reports_summary": {"pending": 2, "total": 5},
            "pool": {"pools": [{"id": "shared", "host_id": "pool", "label": "共有算力池", "exclusive": False,
                                "members": ["amy", "bob"],
                                "member_weights": {"amy": 2},
                                "shares": [
                                    {"user": "amy", "name": "OWNER", "weight": 2, "pct": 66.7, "admin": False},
                                    {"user": "bob", "name": "PERSON3", "weight": 1, "pct": 33.3, "admin": False},
                                ],
                                "active_w": 3.0, "total_w": 3.0, "contended": True, "crank_n": 2, "hl_h": 24.0,
                                "user_stats": [
                                    {"user": "amy", "name": "OWNER", "gpus": 1.0, "running": 2, "queued": 2, "weight": 2, "deserved": 1.3, "active": True, "admin": False, "puse": 12.0, "crank": 1},
                                    {"user": "bob", "name": "PERSON3", "gpus": 0.0, "running": 0, "queued": 3, "weight": 1, "deserved": 0.7, "active": True, "admin": False, "puse": 9.5, "crank": 2},
                                ],
                                "online": 1, "total": 1, "gpus": 2, "free_gpus": 1, "sched_free_gpus": 1, "max_free_gpus": 1,
                                "gpu_models": [{"name": "NVIDIA RTX A6000", "total_mb": 49140, "count": 2}],
                                "max_card_free_mb": 49140, "shareable_cards": 1, "shareable_max_free_mb": 20480,
                                "next_free_ts": None, "drain_ts": int(NOW + 8 * H), "drain_prep": False,
                                "util_24h": 61.5, "util_24h_cov": 86400,
                                "running": 3, "queued": 5, "queue": {"lists": 1, "claims": {"srv-a": 2}, "backlog": 3, "queued_total": 5},
                                "hosts": [{"id": "srv-a", "label": a["label"], "online": True, "returned": False,
                                           "drain": False, "deadline": False, "gpus": 2, "free_gpus": 1,
                                           "running": 3, "queued": 5, "lease_end": a["lease_end"]}]}]}}
    from labmon.collect import _normalize_overview_waiting
    return _normalize_overview_waiting(d)


def hostcheck() -> dict:
    """看板服务所在机的体检（hostcheck.view，#166）：开机 31 天、安全更新挂了 4 天、暂停更新 2 天后到期三项成立；隧道还没装。
    sparse 没有这个字段（不是 WSL：不出卡）。"""
    return {"t": NOW - 40, "name": "DASHBOARD-HOST", "role": None, "boot": NOW - 31.2 * 86400, "reboot": None, "pause_until": NOW + 2 * 86400 + 5 * H,
            "au": {"manual": True, "text": "自动下载、通知安装"},
            "updates": {"list": [{"id": "u1", "title": "2026-11 Windows 11 累积更新（KB5050505）", "kb": "5050505", "sec": True, "driver": False, "since": NOW - 4 * 86400},
                                 {"id": "u2", "title": "Realtek 网卡驱动", "kb": "", "sec": False, "driver": True, "since": NOW - 9 * 86400}],
                        "src": "search", "at": NOW - 2 * H, "checked": NOW - 2 * H, "err": None},
            "win_mem": {"free": 23900.0, "total": 32694.0, "since": None}, "wsl_mem": {"avail": 3310.5, "total": 3927.9, "since": None},
            "oom": {"n": 0, "last": None}, "rss": 74.2, "tunnel": {"state": "none", "since": None, "unit": HC.TUNNEL_UNIT}, "err": {},
            "warn": {"updates": "DASHBOARD-HOST 有 2 个 Windows 更新没装（安全更新 1 个），最久的已挂 4.0 天：找个空档手动装，装完按提示重启",
                     "uptime": "DASHBOARD-HOST 已连续开机 31.2 天：找个空档装更新、重启一次",
                     "pause": "DASHBOARD-HOST 的“暂停更新” 11-18 01:52 到期（还剩 2.2 天）：到期后 Windows 会自动装更新并在夜里重启，先把更新改成通知后手动装，或再延长暂停"},
            "lim": dict(HC.LIM), "day": list(HC.DAY), "tick": HC.TICK, "upd_every": HC.UPD_EVERY, "maint": None}


def push_preferences(name: str) -> dict:
    return {"escalate_push": False, "include_info": name == "boss", "dnd_enabled": name == "amy", "dnd_active": False,
            "dnd_start": "23:00", "dnd_end": "08:00"}


def records() -> list[dict]:
    """给 /records.json 的记录（页面经 RECS 与 LOG 取）：平台操作一次（开始、登录、连接、完成合成一事）、同类同机几条合并（×N）、带项目的、带细节的。"""
    r = lambda t, kind, msg, **kw: {"t": t, "kind": kind, "msg": msg, **kw}  # noqa: E731
    rows = [r(NOW - 60, "collect", "采集出错：连接超时", host="srv-a"),
            r(NOW - 5 * 60, "done", "完成 alpha_train_s0（28 分钟）", host="srv-a", project="proj-a"),
            r(NOW - 6 * 60, "start", "开始 alpha_train_s1（GPU 0）", host="srv-a", project="proj-a"),
            r(NOW - 7 * 60, "start", "开始 beta_eval_s7", host="srv-b", project="proj-b"),
            r(NOW - 30 * 60, "op_done", "续租（OWNER srv-b）完成：ssh 已连上，保活已开", host="srv-b"),
            r(NOW - 31 * 60, "fleet_up", "OWNER（srv-b）恢复", host="srv-b"),
            r(NOW - 33 * 60, "fleet_down", "OWNER（srv-b）掉线：续租中", host="srv-b"),
            r(NOW - 34 * 60, "login", "登录平台"),
            r(NOW - 35 * 60, "op_start", "开始续租：OWNER srv-b", hosts=["srv-b"]),
            r(NOW - 2 * H, "config", "借用 OWNER（srv-b）：没约定时间，只给 proj-b 用", host="srv-b", detail="srv-b 加了 borrow_for = [\"proj-b\"]"),
            r(NOW - 3 * H, "guard_start", "PERSON3（srv-d）保活守护开了保活", host="srv-d", who="PERSON3"),
            r(NOW - 26 * H, "host_down", "srv-a（A6000）掉线：连不上", host="srv-a"),
            r(NOW - 25 * H, "host_up", "srv-a（A6000）恢复", host="srv-a"),
            r(NOW - 27 * H, "lease", "组内服务器租期将到：PERSON3 约剩 18 小时", host="srv-d"),
            r(NOW - 28 * H, "disk", "共享盘只剩 25 GiB"),
            r(NOW - 29 * H, "io_suspect", "读写拥塞嫌疑：alpha_train_s1 已跑 95 分钟，同类历史约 60 分钟（同类近 3 次实际用时）；共享盘此刻 80 ms/次（本机基线 25），5.0 次/秒；"
              "同一物理机上还在跑：srv-c 的 x1", host="srv-a", project="proj-a"),
            r(NOW - 3 * 60, "report", "R-demo1 · amy：推演预计开始偏晚", report_id="R-demo1", reporter="amy", report_kind="bug",
              host="srv-a", project="proj-a", occurred=NOW - 10 * 60, detail="实测 2 分钟放行，推演显示 15 分钟后",
              triage={"status": "accepted", "issue": 379, "note": "已建单跟进", "by": "boss", "t": NOW - 90}),
            r(NOW - 4 * 60, "report", "R-demo2 · amy：队列新建说明可以更精简", report_id="R-demo2", reporter="amy", report_kind="idea",
              project="proj-a", detail="建议支持一行示例"),
            r(NOW - 4 * 60 - 30, "report", "R-demo5 · bob：长段落多行证据与超长路径在窄屏和宽屏下不应右侧裁断",
              report_id="R-demo5", reporter="bob", report_kind="friction", host="srv-b", project="proj-b",
              occurred=NOW - 15 * 60,
              detail="复现步骤：在记录页切到「问题报告」视图查看包含长段落说明、连续命令参数与超长共享盘路径的证据正文。\n"
                     "命令样例：python3 /data/shared/experiments/project-alpha-long-namespace/run_eval_benchmark.py --checkpoint=/data/shared/checkpoints/run_20261216_very_long_identifier_without_spaces_0123456789/model.pt --batch-size=64\n"
                     "预期效果：宽屏与 375px 窄屏下完整折行展示，不发生右侧裁切，不横向溢出，也不遮挡状态标签与处置按钮。"),
            r(NOW - 5 * 60, "report", "R-demo3 · amy：等待时长偶尔不刷新", report_id="R-demo3", reporter="amy", report_kind="bug",
              project="proj-a", detail="刷新后恢复",
              triage={"status": "deployed", "issue": 380, "note": "修复已随部署上线", "by": "boss", "t": NOW - 60}),
            r(NOW - 6 * 60, "report", "R-demo4 · amy：日志页偶尔空白", report_id="R-demo4", reporter="amy", report_kind="bug",
              project="proj-a", detail="重开浏览器后正常",
              triage={"status": "fixed", "issue": 381, "note": "关联公开单已关闭，修复已合并", "by": "boss", "t": NOW - 70}),
            r(NOW - 90, "notify", "主机掉线与租期推送已发送（boss）：srv-a 掉线",
              category="host_lease", severity="urgent", count=2, channel="bark", result="sent", sent=True, suppressed=False, code="ok",
              to="boss", title="srv-a 掉线", detail="10:12 起连不上，租期还剩 2 天"),
            r(NOW - 95, "notify", "项目异常与告警推送已拦截（amy）：免打扰",
              category="project_alert", severity="warn", channel="ntfy", result="suppressed", sent=False,
              suppressed=True, code="dnd", reason_code="dnd", reason="当前处于免打扰时段", to="amy"),
            r(NOW - 100, "notify", "组内运维与平台操作推送已拦截（admin）：例行回执",
              category="fleet_ops", severity="info", channel="bark", result="suppressed", sent=False,
              suppressed=True, code="info_muted", reason_code="info_muted", reason="未开启例行回执", to="admin"),
            r(NOW - 110, "notify", "主机掉线与租期推送静音跳过（amy）：srv-a 掉线",
              category="host_lease", channel="ntfy", result="suppressed", sent=False, suppressed=True, code="muted",
              reason_code="cat_disabled", reason_cat="host_lease",
              reason="已关闭「主机掉线与租期」推送类别", to="amy", title="srv-a 掉线", detail="10:12 起连不上"),
            r(NOW - 125, "notify", "主机掉线与租期推送已拦截（carol）：未配置个人推送通道",
              category="host_lease", result="suppressed", sent=False, suppressed=True, code="no_push",
              reason_code="no_push", reason="未配置个人推送通道", to="carol", title="srv-a 掉线", detail="10:12 起连不上"),
            r(NOW - 140, "session_notify", "proj-a 会话推送已发送（amy → amy）：阶段评测完成",
              category="session_action", channel="ntfy", result="sent", sent=True, suppressed=False, code="ok",
              project="proj-a", by="amy", by_user="amy", to="amy", title="阶段评测完成", detail="验证集准确率达标，请确认是否继续下一阶段"),
            r(NOW - 170, "session_notify", "proj-a 会话推送限流拦截（amy → amy）：每项目 10 分钟最多 1 条",
              category="session_action", channel="ntfy", result="suppressed", sent=False, suppressed=True, code="cooldown",
              reason="项目 proj-a 刚向 amy 发过推送（每项目 10 分钟最多 1 条）：约 8 分钟后再试",
              project="proj-a", by="amy", to="amy", title="再次提醒", detail="等待确认下一步参数"),
            r(NOW - 200, "notify", "项目异常与告警推送发送失败（bob）：磁盘余量不足",
              category="project_alert", channel="bark", result="failed", sent=False, suppressed=False, code="send_failed",
              error="HTTP 502", to="bob", title="磁盘余量不足", detail="srv-b 工作盘仅剩 8 GiB"),
            r(NOW - 240, "notify", "测试推送已发送（amy）：labmon 试推",
              category="test", channel="ntfy", result="sent", sent=True, suppressed=False, code="ok",
              to="amy", title="labmon 试推", detail="手机推送已连通（12-07 09:30:00）"),
            r(NOW - 260, "notify", "组内运维与平台操作推送已发送（boss）：3 条提醒",
              category="fleet_ops", severity="warn", count=3, channel="bark", result="sent", sent=True, suppressed=False, code="ok",
              to="boss", title="3 条提醒 · srv-b 队列等待",
              detail="• srv-b 队列等待超过 30 分钟，请检查当前占用\n• srv-c 共享盘写入延迟升高至 120 ms/次\n• srv-a 工作盘可用空间回落至 18 GiB，请及时清理临时日志"),
            r(NOW - 50 * H, "unknown_kind", "worker 新加的事件", host="srv-a")]
    return sorted(rows, key=lambda e: -e["t"])


def overview_evil() -> dict:
    d = copy.deepcopy(overview())
    a, b = d["hosts"]
    a["label"] = "主机" + BAD
    st = a["status"]
    st["running"][0].update(name="任务" + BAD, cmd="python " + BAD, tail=["行" + BAD], log="logs/" + BAD)
    st["waiting"][0].update(name="等" + BAD, why="因" + BAD)
    st["waiting"][4]["queue"] = "jobs/" + BAD
    st["plan"]["lanes"][1]["stuck"] = "卡" + BAD
    st["queues"][0]["root"] = "/data/" + BAD
    st["local"]["jobs"][1].update(job="格" + BAD, files=["/tmp/" + BAD])
    st["gpu_procs"][2]["comm"] = BAD
    st["info"]["press"]["nfs"].update(path="/data/" + BAD, addr=BAD)
    st["info"]["press"]["disk"]["dev"] = BAD
    a["lw"]["scan"]["top"][0][0] = "/root/" + BAD
    b["lw"]["scan"]["top"][0][0] = "/root/" + BAD
    st["running"][0].update(io=BAD, cpus=BAD)
    st["throttle"]["over"][0].update(name="任务" + BAD)
    a["log"].append("日志 " + BAD)
    a["done"][0]["name"] = "完" + BAD
    b["borrow"].update(holder="人" + BAD, why="由" + BAD)
    b["borrow"]["late"][0].update(queue="jobs/" + BAD, why="因" + BAD)
    b["borrow"]["late_do"] = "换" + BAD
    b["borrow"]["late_say"] = "说" + BAD
    b["status"]["kafight"]["who"] = "谁" + BAD
    b["status"]["keepalive"]["stuck"]["why"] = "ka.sh stop 退出码 1：" + BAD
    b["status"]["watchdogs"]["frozen"][0]["cmd"] = "bash " + BAD
    b["status"]["watchdogs"]["seen"][0]["why"] = "因" + BAD
    d["projects"].append({"id": "evil", "title": "邪恶" + BAD, "alerts": 1, "alert_msgs": ["告警" + BAD], "generated": NOW, "no_work_since": None,
                          "lanes": [{"host": "主" + BAD, "root": "/d/" + BAD, "queue": "jobs/" + BAD, "label": "道" + BAD, "unfinished": 1, "run": 0, "returned": None}],
                          "markers": [{"label": "碑" + BAD, "ts": NOW + 2 * 86400}],
                          "cfg": {"path": "/x/" + BAD, "out_dir": "/o/" + BAD, "title": "题" + BAD, "interval": BAD, "refresh": 60, "hide_done_hours": BAD,
                                  "groups": [{"id": "g" + BAD, "label": "组" + BAD, "color": BAD}], "auto_groups": True, "markers": [{"date": "日" + BAD, "label": "碑" + BAD}],
                                  "alerts": {"gpu_idle_util": BAD, "gpu_idle_min": 15, "stale_min": 5, "log_silent_min": 1}, "spec": cfg_spec(), "stale": cfg_stale(120, 5)},
                          "groups": [{"id": "g" + BAD, "label": "组" + BAD, "color": BAD, "auto": False, "total": 1, "done": 0, "failed": 0, "running": 1, "queued": 0},
                                     {"id": "auto:" + BAD, "label": "自" + BAD, "color": BAD, "auto": True, "total": 1, "done": 1, "failed": 0, "running": 0, "queued": 0}],
                          "ungrouped": 1, "archive_block": "因" + BAD})
    d["archived"].append({"id": "归" + BAD, "title": "档" + BAD, "t": NOW - H, "regs": [{"host": "主" + BAD, "root": "/r/" + BAD, "jobs": "j/" + BAD}],
                          "skipped": ["没" + BAD]})
    d["regs"].append({"host": "坏" + BAD, "label": "坏" + BAD, "state": "returned", "returned": NOW - H, "home": "/h/" + BAD, "stale": True, "t": NOW - 60,
                      "queues": [{"root": "/r/" + BAD, "jobs": "jobs/" + BAD, "project": "evil", "stop": "file:" + BAD, "gpus": [BAD], "added": "加" + BAD, "key": BAD}]})
    d["regs"][0]["queues"].append({"root": "/data/" + BAD, "jobs": "q/" + BAD, "project": "evil", "stop": BAD, "gpus": None, "empty": False})
    d["colors"]["evil"] = "#123456"
    d["sched"]["use_sum"] += 1.0
    d["sched"]["projects"].append({"id": "evil", "person": "人" + BAD, "pk": "e" + BAD, "puse": 1.0, "pw": 2, "w": 2, "use": 1.0, "cards": 0, "queued": 1, "waiting": 1, "wait_avg": None, "wait_n": 0, "focus": {"until": None, "hosts": None}, "paused": {"until": None, "hosts": None, "by": "人" + BAD}})
    if isinstance(d.get("pool"), dict) and d["pool"].get("pools"):
        d["pool"]["pools"][0]["shares"] = [
            {"user": "u" + BAD, "name": "人" + BAD, "weight": 2, "pct": 66.7, "admin": False},
            {"user": "bob", "name": "PERSON3", "weight": 1, "pct": 33.3, "admin": False},
        ]
    F = d["fleet"]
    F["servers"][1].update(holder="人" + BAD, job="作业" + BAD)
    F["servers"][1]["sample"]["work"][0].update(label="负载" + BAD, names=["名" + BAD], cwd="/d/" + BAD, chain=["链" + BAD])
    F["servers"][2]["down"] = "断" + BAD
    F["servers"][1]["lw"]["scan"]["top"][1][0] = "/root/" + BAD + "/."
    F["mine"][0]["sample"]["work"][0].update(label="任" + BAD, cwd="/d/" + BAD)
    F["mine"][0]["error"] = "错" + BAD
    F["servers"][2]["guard"]["fail"]["msg"] = "败" + BAD
    F["unknown"][0]["label"] = "未知" + BAD
    me, owner = F["holders"][-2:]
    me["borrowed"][0]["from"] = "主" + BAD
    owner["lent"][0]["to"] = "借" + BAD
    F["ops"]["pools"]["pool-public"]["nodes"] = ["root@node" + BAD]
    F["ops"]["pools"]["pool-public"]["specs"][0]["specificationName"] = "规格" + BAD
    F["ops"]["platform"]["issues"] = ["核对" + BAD]
    F["ops"]["platform"]["running"][1].update(
        id="j_bad_" + BAD, name="ME-" + BAD, pool="池" + BAD, created="建" + BAD, left="余" + BAD,
        ssh="root@" + BAD, image="reg/" + BAD, suggested_id="id-" + BAD, suggested_holder="人" + BAD,
    )
    F["ops"]["platform"]["running"][2].update(
        name="他" + BAD, pool="公" + BAD, created="时" + BAD, left="剩" + BAD,
        ssh="root@m" + BAD, suggested_id="m-" + BAD, suggested_holder="员" + BAD,
    )
    F["ops"]["people"]["NEWBIE"]["note"] = "注" + BAD
    F["ops"]["boot"]["srv-b"].update(image="registry/" + BAD, run_cmd="sh " + BAD)
    d["disk"]["owners"][0].update(name="人" + BAD, dirs=["目" + BAD])
    d["disk"]["owners"][0]["units"][0].update(u="单元" + BAD, top=[["顶" + BAD, 1e9]])
    d["disk"]["ours"]["dirs"][1]["name"] = "环境" + BAD
    d["disk"]["alerts"][0]["msg"] = "盘" + BAD
    d["disk"]["tree"] = DK.storage_tree(d["disk"], NOW)
    d["occ"]["srv-a"][0]["n"] = "占" + BAD
    hc = d["hostcheck"]
    hc.update(name="机" + BAD, au={"manual": False, "text": "方式" + BAD}, err={"win": "错" + BAD}, role="standby",
              tunnel={"state": "down", "since": NOW - 40 * 60, "unit": "单元" + BAD})
    hc["updates"].update(err="搜" + BAD, src="task")
    hc["updates"]["list"][0]["title"] = "更新" + BAD
    hc["warn"]["tunnel"] = "隧道" + BAD
    d["server"] = {"role": "standby", "id": "mac-" + BAD, "since": NOW - 600, "holder": "dashboard-host-" + BAD, "renew": NOW - 120, "until": NOW + 480,
                   "bad": None, "home": "/data/" + BAD, "say": "主是 " + BAD}          # 备用（服务租约，#163）：各页顶上的横幅
    d["pool"]["pools"][0].update(label="池" + BAD, members=["员" + BAD])
    d["pool"]["pools"][0]["hosts"][0]["label"] = "机" + BAD
    evil_ann = {
        "id": "ann-" + BAD, "by": "人" + BAD, "created_at": NOW - 60, "starts_at": NOW - 60, "ends_at": NOW + H,
        "level": "warn", "title": "题" + BAD, "body": "文" + BAD, "link": "javascript:alert(1)//" + BAD,
        "scope": "host:srv-a", "dismissible": True,
    }
    d["announcements"] = [
        {**evil_ann, "source": "manual"},
        {"id": "maint:all:" + BAD, "source": "maint", "level": "warn", "title": "维" + BAD, "body": "护" + BAD,
         "starts_at": None, "ends_at": NOW + H, "scope": "all", "link": "", "created_at": 0, "dismissible": False},
    ]
    d["announcements_all"] = [evil_ann]
    return d


def records_evil() -> list[dict]:
    rows = records()
    rows[0]["msg"] = "记" + BAD
    for r in rows:
        if r.get("kind") == "config":
            r["detail"] = "细" + BAD
            break
    rows.append({
        "t": NOW - 50,
        "kind": "notify",
        "category": "host_lease",
        "channel": "bark",
        "result": "failed",
        "sent": False,
        "suppressed": False,
        "code": "send_failed",
        "error": "错" + BAD,
        "to": "u" + BAD,
        "title": "推" + BAD,
        "msg": "推" + BAD,
        "detail": "文" + BAD,
    })
    return sorted(rows, key=lambda e: -e["t"])


def overview_sparse() -> dict:
    """字段大量缺省：worker 没部署、worker 停着、本机不在内网；组内服务器与共享盘读不了（overview.collect 的兜底）；没有调度数据。"""
    return {"generated": NOW, "colors": {}, "notices": [], "lan": {"ok": False, "since": NOW - 3600, "checked": NOW}, "wake": [],
            "event_kinds": EVENT_KINDS, "event_cats": EVENT_CATS, "occ": {}, "sched": None,
            "fleet": {"error": "组内服务器数据读不了：boom", "servers": [], "mine": []}, "disk": {"error": "共享盘数据读不了：boom"},
            "hosts": [_with_caps(h) for h in [
                {"id": "srv-c", "label": "srv-c", "error": "ssh: connect to host timed out", "status_error": None, "status": None, "log": [], "done": [],
                 "lan_off": False, "auto": True, "platform": None, "health": {"state": "down", "fails": 5, "since": NOW - 20 * 60, "why": "租期已到"}},
                {"id": "srv-old", "label": "srv-old", "error": None, "status_error": None, "lan_off": False, "auto": True, "platform": {"job": "ME"},
                 "status": {"t": NOW - 1000, "pid": 1, "host": "srv-old", "info": {"gpus": [], "mem": {"limit": 61.0, "used": 2.2, "anon": 0.8, "src": "cgroup"}, "started": NOW - 7200},
                            "running": [], "external": [], "waiting": [], "gpu_procs": []},
                 "log": ["2026-11-01 00:00:00 worker 启动"], "done": [], "clock": int(NOW), "stopped": "2026-11-06 10:00", "age": 1000.0, "worker_up": False,
                 "health": {"state": "ok", "fails": 0, "since": None, "why": None}, "lease_end": NOW + 3600,
                 "renew": {"state": "ready", "why": "都跑完了", "auto": True, "deadline": NOW + 1800, "mode": "idle"}},
                {"id": "srv-lan", "label": "srv-lan", "error": "本机不在内网", "status_error": None, "status": None, "log": [], "done": [], "lan_off": True,
                 "auto": False, "platform": None, "health": {"state": "lan", "fails": 0, "since": None, "why": None}},
                {"id": "srv-bad", "label": "srv-bad", "error": None, "status_error": "status.json 解析不了", "status": None, "log": [], "done": [], "lan_off": False,
                 "auto": True, "platform": None, "health": {"state": "ok", "fails": 0, "since": None, "why": None}},
                # worker 进程在、这一轮推演慢了 5 分钟还没写状态（#599）：黄色「worker 慢」，不说“容器可能已重启”“看板会自动拉起”
                {"id": "srv-slow", "label": "srv-slow", "error": None, "status_error": None, "lan_off": False, "auto": True, "platform": None,
                 "status": {"t": NOW - 300, "pid": 4321, "host": "srv-slow", "info": {"gpus": [], "mem": {"limit": 61.0, "used": 2.2, "anon": 0.8, "src": "cgroup"}, "started": NOW - 7200},
                            "running": [], "external": [], "waiting": [], "gpu_procs": []},
                 "log": ["2026-11-01 00:00:00 worker 启动"], "done": [], "clock": int(NOW), "stopped": None, "age": 300.0, "worker_up": False,
                 "worker_alive": True, "worker_slow": True, "health": {"state": "ok", "fails": 0, "since": None, "why": None}}]],
            "projects": [{"id": "proj-a", "title": None, "alerts": 0, "alert_msgs": [], "generated": None, "no_work_since": NOW - 86400,
                          "lanes": [], "markers": None}]}


# ---------------- 项目页 ----------------
def project() -> dict:
    """proj-a 的项目快照：两台主机（自用两张卡、借来的一张卡），三条车道（在跑的、暂停的、等待且推演不出的），各种状态的任务。"""
    la, lb, lc = "auto:q1/q1", "auto:q2/q2", "b2/jobs/b2.txt"      # lc 只在 worker 登记里有（#94）：id 是「目录末级名/清单」
    jobs = [
        {"id": "alpha_train_s0", "est_min": 40.0, "status": "done", "end_ts": NOW - 4.5 * H, "start_ts": NOW - 5 * H, "lane": la, "hold": False, "group": "alpha_",
         "dur_min": 28.5, "dur_src": "同类近 1 次 实际/估时 ×0.71", "actual_min": 28.5},
        {"id": "alpha_train_s1", "est_min": 300.0, "status": "running", "start_ts": NOW - 2 * H, "last_line": "step 40/100 loss 0.31", "log_mtime": NOW - 30, "lane": la, "hold": False,
         "group": "alpha_", "dur_min": 270.0, "dur_src": "同 tag alpha-train 近 11 个 实际/估时 ×0.90", "elapsed_min": 120.0,
         "progress": [40, 100], "speed": [[NOW - 50 * 60, 2.1], [NOW - 40 * 60, 2.4], [NOW - 30 * 60, 2.6], [NOW - 20 * 60, 2.5]], "rate_per_min": 2.5,
         "eta_source": "近期速度", "remaining_min": 150.0, "eta_ts": NOW + 2.5 * H},
        {"id": "alpha_train_s2", "est_min": 300.0, "status": "queued", "lane": la, "hold": False, "group": "alpha_", "dur_min": 120.0, "dur_src": "同类近 3 次 实际/估时 ×0.90",
         "plan_start_ts": NOW + 3 * H, "eta_ts": NOW + 5 * H},
        {"id": "alpha_train_s3", "est_min": 300.0, "status": "queued", "lane": la, "hold": False, "group": "alpha_", "dur_min": 120.0, "dur_src": "同类近 3 次 实际/估时 ×0.90",
         "plan_start_ts": NOW + 5 * H, "eta_ts": NOW + 7 * H, "after": [["proj-b", "beta_eval_s7"]],
         "deps": [["proj-a", "alpha_train_s1"], ["proj-b", "beta_eval_s7", "any"]],                     # 依赖：本项目的画连线，别的项目的只写在悬停里
         "wait": [["proj-a", "alpha_train_s1"], ["proj-b", "beta_eval_s7", "any"]]},                    # 其中还没满足的（#587）
        {"id": "alpha_probe_s9", "est_min": 10.0, "status": "failed", "end_ts": NOW - 6 * H, "start_ts": NOW - 6.1 * H, "lane": la, "hold": False, "group": "probe_",
         "dur_min": 10.0, "dur_src": "清单估时", "actual_min": 6.0, "killed": 137},
        {"id": "hold_until_data", "est_min": 900.0, "status": "running", "start_ts": NOW - 30 * 60, "lane": lb, "hold": True, "group": None, "dur_min": 90.0,
         "dur_src": "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完", "deps": [["proj-a", "alpha_train_s1"], ["proj-b", "beta_eval_s7"]],
         "elapsed_min": 30.0, "speed": [], "eta_source": "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完", "remaining_min": 60.0, "eta_ts": NOW + H, "last_line": "waiting for data"},
        {"id": "probe_s1", "est_min": 10.0, "status": "queued", "lane": lb, "hold": False, "group": "probe_", "dur_min": 10.0, "dur_src": "清单估时"},
        {"id": "alpha_eval_s7", "est_min": 180.0, "status": "queued", "lane": lc, "hold": False, "group": "eval_", "dur_min": None, "dur_src": None},
        {"id": "alpha_eval_s6", "est_min": 180.0, "status": "done", "end_ts": NOW - 30 * H, "start_ts": NOW - 32 * H, "lane": lc, "hold": False, "group": "eval_",
         "dur_min": 120.0, "dur_src": "清单估时", "actual_min": 120.0},
        {"id": "alpha_pool_s1", "est_min": 60.0, "status": "queued", "lane": "pq/jobs/p.txt", "hold": False, "group": None, "dur_min": 60.0, "dur_src": "清单估时"},
        # 算力池放到池借来的 srv-h 上的（#78）：车道跟到那台，在跑与跑完的照常进时间线
        {"id": "alpha_pool_s2", "est_min": 30.0, "status": "done", "end_ts": NOW - 40 * 60, "start_ts": NOW - 70 * 60, "lane": "ph/jobs/h.txt", "hold": False, "group": None,
         "dur_min": 30.0, "dur_src": "清单估时", "actual_min": 30.0},
        {"id": "alpha_pool_s3", "est_min": 60.0, "status": "running", "start_ts": NOW - 35 * 60, "lane": "ph/jobs/h.txt", "hold": False, "group": None, "dur_min": 60.0,
         "dur_src": "清单估时", "elapsed_min": 35.0, "speed": [], "eta_source": "清单估时", "remaining_min": 25.0, "eta_ts": NOW + 25 * 60, "last_line": "epoch 3"}]
    lane = lambda id_, label, host, root, queue, **kw: {  # noqa: E731
        "id": id_, "label": label, "host": host, "type": "gpu_queue", "stale": False, "root": root, "queue": queue, "alive": False, "pid": None,
        "state_dir": root + "/results/_queue", "paused": None, "managed": True, "waiting": None, "held": None, "stuck": None, "fs_skew": -184.1, "started": True,
        "holding": False, "has_hold": False, "overrun": False, "total": 0, "done": 0, "failed": 0, "unfinished": 0, "eta_ts": None, **kw}
    lanes = [lane(la, "车道 1", "srv-a", "/data/me/proj-a/q1", "jobs/q1.txt", total=5, done=1, failed=1, unfinished=3, eta_ts=NOW + 7 * H,
                  eta_reasons=[{"k": "unknown_run", "n": 1}, {"k": "host_cut", "n": 1, "at": int(NOW + 4 * H)}, {"k": "static_cap", "sub": "ram", "n": 3}]),
             lane(lb, "车道 2", "srv-a", "/data/me/proj-a/q2", "jobs/q2.txt", paused="临时指令 pause", held="pause", holding=True, has_hold=True, total=2, unfinished=2),
             lane(lc, "车道 1", "srv-b", "/data/me/proj-a/b2", "jobs/b2.txt", waiting="等 beta_eval_s7 跑完", stuck="推演到 7 天后还没轮到", total=2, done=1, unfinished=1),
             lane("ph/jobs/h.txt", "车道 1", "srv-h", "/data/me/proj-a/ph", "jobs/h.txt", alive=True, total=2, done=1, unfinished=1, eta_ts=NOW + 25 * 60)]
    gpu = lambda i, used, util: {"index": i, "name": "NVIDIA RTX A6000", "util": util, "mem_used": used, "mem_total": 46068.0, "temp": 51.0, "power": 87.5, "power_limit": 300.0}  # noqa: E731
    hosts = [{"id": "srv-a", "label": "srv-a（A6000）", "ok": True, "error": None, "borrow": None, "gpus": [gpu(0, 21000.0, 95.0), gpu(1, 900.0, 3.0)],
              "gpu_procs": [{"pid": 2001, "mem": 20500.0, "cmd": "python train.py"}], "cgroup": {"cpu_usage_ns": 1, "cpu_quota": 17.0, "mem_used": 2.8e10, "mem_limit": 1.3e11, "mem_rss": 1.1e9},
              "loadavg": [18.8, 15.8, 14.8], "cpu_pct": 72.9,
              "cpu": {"used": 12.4, "quota": 17.0, "cpus": 144, "pct": 72.9, "thr": 28.5, "throttled": True, "throttle_alert": False, "throttle_for": 240},
              "mounts": [{"path": "/tmp", "label": "容器 /tmp", "total_gb": 805.3, "avail_gb": 787.6, "used_pct": 2.2, "min_gb": 50}],
              "checks": [{"id": "keepalive", "label": "GPU 保活在跑", "state": "fail", "out": "", "detail": ["STOPPED 进程组 55336"]}],
              # 吃满程度（工作台那一轮 overview.gpu_busy 算好的，#51）；srv-b 没有：退回探针此刻的值
              "busy": [{"i": 0, "now": 95.0, "m10": 88.4, "h1": 72.3, "cov": 3600, "d1": 64.0, "d1cov": 86000},
                       {"i": 1, "now": 0, "m10": 0.0, "h1": 4.2, "cov": 3600, "ka": 99.0, "d1": 1.5, "d1cov": 86000}]},
             {"id": "srv-b", "label": "srv-b", "ok": True, "error": None, "gpus": [gpu(0, 6754.0, 90.0)], "gpu_procs": [], "cgroup": {"cpu_quota": 7.0, "mem_used": 2e9, "mem_limit": 6.5e10, "mem_rss": 1e9},
              "loadavg": [1.0, 1.0, 1.0], "cpu_pct": 6.9, "cpu": {"used": 1.1, "quota": None, "cpus": 16, "pct": 6.9}, "mounts": [], "checks": [],
              "borrow": {"holder": "OWNER", "since": NOW - 16 * H, "until": None, "for": ["proj-a"], "light": True, "cutoff": NOW + 6 * 86400, "why": "OWNER 的租期到期，提前 1 小时",
                         "returning": None, "now": False, "back": [], "tight": None, "overdue": False, "keep": {"vram": 2.0, "ram": 14.5, "cpu": 1.0, "bump": 1.0, "hold": False}, "swap": None}},
             {"id": "srv-h", "label": "srv-h", "ok": True, "error": None, "gpus": [gpu(0, 12000.0, 80.0)], "busy": [{"i": 0, "now": 80.0, "m10": 80.0, "h1": 80.0, "cov": 3600, "d1": 40.0, "d1cov": 7200}],
              "gpu_procs": [], "cgroup": {"cpu_quota": 8.0, "mem_used": 3e9, "mem_limit": 6.5e10, "mem_rss": 1e9},
              "loadavg": [1.0, 1.0, 1.0], "cpu_pct": 3.0, "mounts": [], "checks": [], "borrow": None,
              "pool_id": "a6000", "pool_label": "A6000 共有池"},
             {"id": "pool", "label": "算力池", "pool": True, "ok": True, "error": None}]        # 算力池（collect._hosts 的 pool）：一张小卡
    for h in hosts:
        if not h.get("pool"):
            _with_caps(h, pool_label=h.get("pool_label"))
    hist = []
    for k in range(144):
        t = NOW - (144 - k) * 300
        hist.append({"t": t, "host": "srv-a", "ok": True, "util": [90.0 - k % 7, 3.0], **({"busy": [80.0 - k % 9, 0.0]} if k >= 72 else {}), "mem": [20000.0 + k, 900.0], "cpu_pct": 48.0 + (k * 7) % 31, "ram": 1.1e9, "disk": {"/tmp": 787.6 - k * 0.01}})
        hist.append({"t": t, "host": "srv-b", "ok": True, "util": [85.0], "mem": [6700.0], "cpu_pct": 12.0 + k % 8, "ram": 1e9})
    groups = [{"id": "alpha_", "label": "alpha_*", "color": "#7F77DD", "status": "运行中", "auto": True, "done_when": None, "total": 4, "done": 1, "failed": 0, "running": 1, "queued": 2,
               "ratios": [{"cls": "alpha_train", "k": 0.9, "src": "同类近 3 次 实际/估时 ×0.90", "open": True}], "eta_ts": NOW + 7 * H},
              {"id": "probe_", "label": "probe_*", "color": "#D85A30", "status": "有失败", "auto": True, "done_when": None, "total": 2, "done": 0, "failed": 1, "running": 0, "queued": 1, "ratios": [], "eta_ts": None},
              {"id": "eval_", "label": "评估", "color": "#1D9E75", "status": "跑完待汇总", "auto": False, "done_when": {"file": "PLAN.md", "pattern": r"\[x\] 评估"}, "total": 2, "done": 1, "failed": 0, "running": 0, "queued": 1,
               "ratios": [{"cls": "alpha_eval", "k": 0.67, "src": "同类近 1 次 实际/估时 ×0.67", "open": False}], "eta_ts": None},
              {"id": "old_", "label": "old_*", "color": "#0F9D9A", "status": "完成", "auto": True, "done_when": None, "total": 3, "done": 3, "failed": 0, "running": 0, "queued": 0, "ratios": [], "eta_ts": None}]
    return {"schema": 2, "id": "proj-a", "title": "Alpha 实验", "project_color": "#7F77DD", "generated": NOW, "refresh": 60, "interval": 120,
            "hosts": hosts, "lanes": lanes, "jobs": jobs, "groups": groups,
            "escalations": [dict(id="demo-1", project="proj-a", key="eval:scope", status="open", reason="decision_gate",
                                 holding="blocked", severity="warn", summary="评估范围待定", ask="是否加入对照组？",
                                 created_at=NOW - 600, updated_at=NOW - 300, resolved_at=None, resolved_by=None,
                                 pending_push=False, last_pushed_at=None, delivery_result="suppressed", suppressed_reason="escalate_disabled")],
            # 告警给谁看（collect.alert 的 to，#142）：失败、空转、调 par 提示只给实验会话（页面上折叠）；借用约定挡住两边都要（page 给用户）
            "alerts": [{"key": "failed:alpha_probe_s9", "to": "agent", "msg": "任务被终止（退出码 137）：alpha_probe_s9（srv-a 车道 1）；要重跑请执行 labmon queue retry srv-a jobs.txt --project proj-a --job alpha_probe_s9"},
                       {"key": "gpu_idle:srv-b:1793770000", "to": "agent", "msg": "srv-b：还有 1 个任务未完成，GPU 利用率已 15 分钟低于 5%（车道 1 等待中：等 beta_eval_s7 跑完）"},
                       {"key": "host_cut:b3:srv-b:1793700000", "to": "both", "msg": "srv-b（借 OWNER） 车道 2 还有 2 个任务不会在这台放行：约定归还 11-14 09:00 前跑不完（估 330 分钟）；"
                        "换到别的在用主机（labmon worker add）；截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它",
                        "page": "srv-b（借 OWNER） 车道 2 还有 2 个任务不会在这台放行：约定归还 11-14 09:00 前跑不完（估 330 分钟）；"
                        "截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它，由实验会话换到别的在用主机"},
                       # collect._par_hint 出的调 par 提示（#671 PR3）：只给实验会话，页面上收在折叠里
                       {"key": "par:proj-a:q1:2", "to": "agent", "msg": "srv-a 车道 1 并行窗口已占满（par=2，还有 6 行没开跑），此刻还能再放：srv-a 2 行。"
                        "要多跑就执行 labmon queue par srv-a jobs.txt 4 --project proj-a --root /data/a；按推演这 6 行约 11-11 03:00 跑完，调到 4 后约 11-11 00:30。"
                        "只是估计：推演按此刻的空卡与余量，真放行照样过加行门槛（卡吃满、容器限流时不加行）"}],
            "markers": [{"date": "2026-11-13 19:59", "label": "投稿截止", "ts": NOW + 3 * 86400}, {"date": "2026-11-01 10:00", "label": "开题", "ts": NOW - 6 * 86400}],
            "spans": [[NOW - 40 * H, NOW - 30 * H], [NOW - 29 * H, NOW]], "util_hourly": {"srv-a": [[NOW - k * 3600, 80.0 + k % 9] for k in range(30 * 24, 0, -1)], "srv-b": [[NOW - 3600, 85.0]]},
            "cpu_hourly": {"srv-a": [[NOW - k * 3600, 52.0 + k % 17] for k in range(30 * 24, 0, -1)], "srv-b": [[NOW - 3600, 14.0]]},
            "history": hist, "all_done_ts": NOW + 7 * H, "gpu_mine": {"util": 63.2, "card_s": 52200, "n": 4},
            "eta_reasons": [{"k": "unknown_run", "n": 1}, {"k": "host_cut", "n": 1, "at": int(NOW + 4 * H)}, {"k": "static_cap", "sub": "ram", "n": 3}],
            "attempts": [{"name": "alpha_probe_s9", "lane": la, "t0": NOW - 6.1 * H, "t1": NOW - 6 * H}, {"name": "alpha_probe_s9", "lane": la, "t0": NOW - 6.3 * H, "t1": NOW - 6.2 * H}],
            "no_work_since": None, "wait_gone_since": None, "thresholds": {"stale_s": stale_limit(120, 5)},
            "totals": {"gpu_h": 142.5, "cpu_h": 680.0, "jobs": 24, "gpu_since": int(NOW - 25 * 86400), "cpu_since": int(NOW - 14 * 86400),
                       "by_gpu": [{"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 100.5}, {"gpu": "NVIDIA RTX A6000", "gpu_h": 42.0}]},
            # 本项目的存储（disk.project_storage，#53）：项目根下的一级目录（「.」是根下的文件）、删掉的、近来写得多的任务
            "storage": {"roots": ["/data/share/me/proj-a"], "b": 5.7e10, "d24": 3.5e10, "d7": 4.1e10, "pending": 1, "burst": True,
                        "dirs": [{"path": "/data/share/me/proj-a/cache", "name": "cache", "b": 4.2e10, "d24": 3.3e10, "d7": 3.9e10, "n": 120, "m": NOW - 600, "t": NOW - 3000,
                                  "top": [["feats", 4.0e10, NOW - 600]]},
                                 {"path": "/data/share/me/proj-a/out", "name": "out", "b": 1.4e10, "d24": 2.1e9, "d7": 2.1e9, "n": 40, "m": NOW - 900, "t": NOW - 3000, "top": []},
                                 {"path": "/data/share/me/proj-a/.", "name": ".", "b": 1.0e9, "d24": 0, "d7": 0, "n": 3, "m": NOW - 86400, "t": NOW - 3000, "top": []}],
                        "gone": [{"path": "/data/share/me/proj-a/tmp_old", "name": "tmp_old", "d24": 0, "d7": -5e9}],
                        "jobs": [{"name": "alpha_train_s0", "host": "srv-a", "t0": NOW - 5 * H, "t1": NOW - 4.5 * H, "st": "done", "b": 7.4e9,
                                  "top": [["cache", 6.9e9], ["out", 5e8]], "from": NOW - 5.2 * H, "to": NOW - 4.4 * H, "pending": 0, "wait": False, "with": 0, "big": True},
                                 {"name": "alpha_probe_s9", "host": "srv-a", "t0": NOW - 6.1 * H, "t1": NOW - 6 * H, "st": "failed", "b": 2e8,
                                  "top": [["out", 2e8]], "from": None, "to": None, "pending": 1, "wait": True, "with": 0, "big": False}],
                        "at": NOW - 3000, "free": 2.2e11, "total": 1.1e12, "eta": 6.3, "eta7": 9.1, "warn_gb": 30, "burst_gb": 30, "bigwrite_gb": 5,
                        "local": {"srv-a": {"cache": 1.5e10, "scratch": 2e9}, "srv-b": {"cache": 1.2e10, "scratch": 0}}}}


def project_events() -> dict:
    """项目页经 /p/<id>/events.json 取的：主机 30 天事件（含带 started 与不带的 container_new、临时指令事件）、同机别的项目的占用、存储。"""
    e = lambda t, kind, msg, **kw: {"t": t, "kind": kind, "msg": msg, **kw}  # noqa: E731
    ev_a = [e(NOW - 10 * H, "host_down", "srv-a（A6000）掉线：连不上", host="srv-a"),
            e(NOW - 9.5 * H, "host_up", "srv-a（A6000）恢复", host="srv-a"),
            e(NOW - 9.4 * H, "container_new", "srv-a（A6000） 换了新容器（11-07 02:30 启动）", host="srv-a", started=NOW - 9.45 * H),
            e(NOW - 20 * H, "container_new", "srv-a（A6000） 换了新容器（11-06 15:52 启动）", host="srv-a"),            # 旧事件：没有 started，不画
            e(NOW - 8 * H, "renew", "预备续租：不再放行新任务，正在跑的跑完后开保活", host="srv-a"),
            e(NOW - 7.5 * H, "override", "临时指令：暂停 proj-a", host="srv-a", act="add", okind="pause", target="proj-a", until=None, at=NOW - 7.5 * H),
            e(NOW - 7 * H, "override", "撤销临时指令：pause proj-a", host="srv-a", act="rm", okind="pause", target="proj-a"),
            e(NOW - 5 * H, "override", "临时指令：drain 主机", host="srv-a", act="add", okind="drain", target=None, until=NOW - 4 * H, at=NOW - 5 * H),
            e(NOW - 4 * H, "override", "临时指令到期：drain 主机", host="srv-a", act="expire", okind="drain", target=None),
            e(NOW - 5.5 * H, "qend", "队列结束：jobs/q0.txt 清单中已无待办任务", host="srv-a", project="proj-a", queue="jobs/q1.txt", root="/data/me/proj-a/q1"),
            e(NOW - 4.6 * H, "wait", "等待 alpha_train_s1：显存不够", host="srv-a", project="proj-a", queue="jobs/q1.txt", root="/data/me/proj-a/q1", name="alpha_train_s1", why="显存不够"),
            e(NOW - 3 * H, "relaunch", "srv-a：worker 不在，已重新拉起", host="srv-a"),
            e(NOW - 2.5 * H, "void", "作废 beta_x：独占期间同卡出现别的进程", host="srv-a"),
            e(NOW - 1 * H, "interrupt", "中断 alpha_probe_s9", host="srv-a"),
            e(NOW - 1.9 * H, "qend", "队列结束：jobs/s.txt 清单中已无待办任务", host="srv-a", project="proj-a", queue="jobs/s.txt", root="/data/me/proj-a/ps")]
    ev_b = [e(NOW - 86400, "borrow", "借来 OWNER（srv-b）：没约定时间，只给 proj-a 用", host="srv-b", who="OWNER"),
            e(NOW - 86400 + 60, "override", "临时指令：续租截止 borrow", host="srv-b", act="add", okind="deadline", target="borrow", until=NOW + 6 * 86400, at=NOW + 6 * 86400),
            e(NOW - 1.85 * H, "qend", "队列结束：jobs/s.txt 清单中已无待办任务", host="srv-b", project="proj-a", queue="jobs/s.txt", root="/data/me/proj-a/ps")]
    occ = {"srv-a": [{"p": "proj-b", "n": "beta_eval_s0", "lane": "车道 2", "t0": NOW - 7 * H, "t1": NOW - 6 * H, "g": [0], "st": "failed"},
                     {"p": "proj-b", "n": "beta_cpu_prep", "lane": "车道 3", "t0": NOW - 3 * H, "t1": NOW - H, "g": [], "st": "done"},
                     {"p": "proj-b", "n": "hold_until_data", "lane": "车道 2", "t0": NOW - 30 * 60, "t1": NOW + H, "g": [1], "st": "run"}],
           "srv-b": [{"p": "proj-b", "n": "beta_eval_s7", "lane": "车道 1", "t0": NOW - H, "t1": NOW + 2 * H, "g": [0], "st": "run"},
                     {"p": "proj-b", "n": "beta_eval_s8", "lane": "车道 1", "t0": NOW + 2 * H, "t1": NOW + 4 * H, "g": [0], "st": "plan", "after": [["proj-a", "alpha_eval_s7"]]}]}
    return {"colors": {"proj-a": "#7F77DD", "proj-b": "#D85A30"}, "events": {"srv-a": ev_a, "srv-b": ev_b}, "occ": occ}


def project_evil() -> dict:
    d = copy.deepcopy(project())
    d["title"] = "题" + BAD
    d["jobs"][1].update(id="任务" + BAD, last_line="行" + BAD, eta_source="据" + BAD, dur_src="源" + BAD)
    d["jobs"][5].update(last_line="等" + BAD, dur_src="源" + BAD, eta_source="据" + BAD)
    d["groups"][0]["label"] = "组" + BAD
    d["groups"][2]["done_when"]["file"] = "文" + BAD
    d["hosts"][0]["label"] = "主机" + BAD
    d["hosts"][0]["gpu_procs"][0]["cmd"] = "命令" + BAD
    d["hosts"][0]["checks"][0].update(label="检" + BAD, out="出" + BAD)
    d["hosts"][0]["mounts"][0]["label"] = "盘" + BAD
    d["hosts"][1]["borrow"]["holder"] = "人" + BAD
    d["hosts"][2]["pool_label"] = "池" + BAD
    d["lanes"][0]["label"] = "道" + BAD
    d["lanes"][1]["paused"] = "停" + BAD
    d["lanes"][2].update(waiting="等" + BAD, stuck="卡" + BAD)
    d["alerts"][0]["msg"] = "告警" + BAD
    d["markers"][0]["label"] = "碑" + BAD
    d["attempts"][0]["name"] = "试" + BAD
    d["storage"]["dirs"][0]["name"] = "目录" + BAD
    d["storage"]["roots"] = ["/data/share/" + BAD]
    d["storage"]["jobs"][0].update(name="写" + BAD, top=[["顶" + BAD, 6.9e9]])
    d["announcements"] = [{
        "id": "ann-" + BAD, "source": "manual", "created_at": NOW - 60, "starts_at": NOW - 60, "ends_at": NOW + H,
        "level": "urgent", "title": "急" + BAD, "body": "告" + BAD, "link": "javascript:alert(1)//" + BAD,
        "scope": "all", "dismissible": False,
    }]
    return d


def project_longq() -> dict:
    """srv-a 两条车道的清单名都长（gpu_… / cpu_…，区分它们的在末尾），车道 1 近一天跑过四个计划项（#108：左栏放不下时车道名怎么截）。"""
    d = copy.deepcopy(project())
    d["lanes"][0]["queue"], d["lanes"][1]["queue"] = "jobs/gpu_srvx_sweep_part07.txt", "jobs/cpu_srvx_sweep_part08.txt"
    la = d["lanes"][0]["id"]
    d["jobs"] += [{"id": f"{g}x_s{k}", "est_min": 30.0, "status": "done", "start_ts": NOW - (8 + k) * H, "end_ts": NOW - (7.5 + k) * H, "lane": la, "hold": False, "group": g,
                   "dur_min": 30.0, "dur_src": "清单估时", "actual_min": 30.0} for k, g in enumerate(["eval_", "old_"])]
    return d


def overview_shared() -> dict:
    """#581、#671、#859：共有算力池的共享队列：池卡写共享清单几条、认领中几行、借来的卡认领几行、积压几行（pool.queue_text 同一说法），
    并附池级去重排队明细 pool.queue.items（供算力池页与总览页统一 6 列排队表渲染）。
    同盘域 domain（#671 B4、#699）：两个项目各在一块盘上有域登记，登记视图里有两项 host 都是 domain（config.reg_key 按盘分开），proj-a 那项排在前面。"""
    d = copy.deepcopy(overview())
    for p in d["pool"]["pools"]:
        p["queue"]["aid"] = {"n": 1, "rows": 1}
        p["queue"]["items"] = [
            {"kind": "queue", "project": "proj-a", "name": "pool_shared_s1", "root": "/data/me/proj-a/ps", "queue": "jobs/s.txt", "link": "proj-a",
             "host": None, "est_host": "srv-a", "shared": p["id"], "backlog": False, "gpu_n": 2, "excl": "gpu",
             "state": "excl", "why": "独占：等卡 0 腾空", "since": NOW - 45 * 60, "start": NOW + 30 * 60,
             "pos": {"n": 1, "ratio": 0.4, "barrier": True}, "pool_rank": 1},
            {"kind": "queue", "project": "proj-b", "name": "pool_shared_s2", "root": "/data/other/proj-b/ps", "queue": "jobs/s.txt", "link": "proj-b",
             "host": None, "est_host": None, "shared": p["id"], "backlog": True, "gpu_n": 1, "excl": None,
             "state": "backlog", "why": "共享队列待认领，按公平份额与空卡顺序自动认领", "since": None, "start": NOW + 2 * H,
             "pos": None, "pool_rank": 2},
        ]
    dom = lambda home, pid, root, jobs: {"host": "domain", "label": "同盘共享清单", "state": "pool", "pool_id": "domain", "returned": None, "home": home,  # noqa: E731
                                         "standalone": False, "stale": False, "t": NOW, "queues": [{"root": root, "jobs": jobs, "project": pid, "stop": None, "gpus": None,
                                                                                                    "added": "2026-12-01 10:00", "added_t": NOW - H, "shared": "domain"}]}
    i = next(k for k, x in enumerate(d["regs"]) if x["state"] == "returned")
    d["regs"][i:i] = [dom("/data/me/labmon", "proj-a", "/data/me/proj-a/pd", "jobs/d.txt"), dom("/data/other/labmon", "proj-b", "/data/other/proj-b/pd", "jobs/e.txt")]
    # #1151：共有算力池快照中 sched 与 pool.pools[0]（OWNER ×2 / PERSON3 ×1）保持同源竞争顺位，便于双视角核对成员实时用量与调度表人行 #1/#2 一致
    d["colors"]["proj-member"] = "#1D9E75"
    d["proj_meta"] = {
        "proj-a": {"title": "Alpha 实验", "person": "OWNER"},
        "proj-b": {"title": "Beta 实验", "person": "OWNER"},
        "proj-member": {"title": "Gamma 成员实验", "person": "PERSON3"},
    }
    sc = d["sched"]
    sc.update(
        use_sum=31.6, cuse_sum=21.5, contended=True, pool_only=True,
        people_n=2, people_w=3.0, cpeople_n=2, cpeople_w=3.0, crank_n=2,
    )
    for sp in sc["projects"]:
        sp.update(pw=2, puse=12.0, crank=1)
    sc["projects"].append({
        "id": "proj-member", "person": "PERSON3", "pk": "9c4d2a7e1f08",
        "puse": 9.5, "pw": 1, "crank": 2, "w": 1, "use": 9.5,
        "cards": 0.0, "queued": 3, "waiting": 1, "wait_avg": 8.0, "wait_n": 2,
        "focus": None, "paused": None,
        "totals": {"gpu_h": 96.8, "cpu_h": 420.0, "jobs": 16,
                   "gpu_since": int(NOW - 18 * 86400), "cpu_since": int(NOW - 18 * 86400),
                   "by_gpu": [{"gpu": "NVIDIA RTX A6000", "gpu_h": 96.8}]},
    })
    return d


def project_shared() -> dict:
    """#581：proj-a 有一条算力池共享清单（collect._shared_view）：一条逻辑车道画在池那一组下，par 2 是全池合计；
    在跑的行带认领它的主机（srv-b 那台失联，冻结），排队的取积压推演机推的时刻，待核验的不排、不画。另有一条同盘域 domain 的共享清单（#671 B4）。"""
    d = copy.deepcopy(project())
    sl = "ps/jobs/s.txt"
    d["lanes"].append(dict(d["lanes"][0], id=sl, host="pool", pool=True, fs_skew=None, root="/data/me/proj-a/ps", queue="jobs/s.txt", state_dir="/data/me/proj-a/ps/results/_queue", shared="shared", par=2,
                           running_n=2, waiting=None, pool_since=None, consumers=["srv-a", "srv-b"], total=5, done=1, failed=0, unfinished=4, eta_ts=NOW + 100 * 60))
    job = lambda id_, status, **kw: {"id": id_, "est_min": 60.0, "status": status, "lane": sl, "hold": False, "group": None, "dur_min": 60.0, "dur_src": "清单估时", **kw}  # noqa: E731
    d["jobs"] += [job("sh_1", "running", host="srv-a", start_ts=NOW - 20 * 60, elapsed_min=20.0, remaining_min=40.0, eta_ts=NOW + 40 * 60, speed=[], eta_source="清单估时"),
                  job("sh_2", "running", host="srv-b", frozen=True, start_ts=NOW - 50 * 60, elapsed_min=50.0, remaining_min=10.0, eta_ts=NOW + 10 * 60, speed=[], eta_source="清单估时"),
                  job("sh_3", "queued", plan_start_ts=NOW + 40 * 60, eta_ts=NOW + 100 * 60),
                  job("sh_v", "queued", verify=True),
                  job("sh_0", "done", host="srv-b", start_ts=NOW - 3 * H, end_ts=NOW - 2 * H, actual_min=60.0)]
    # #671 B4：同盘域 domain 的共享清单（config.with_queues 补的合成主机，label 是 config.DOMAIN_LABEL）：同一共享盘上项目可用的几台逐行领
    dl = "pd/jobs/d.txt"
    d["hosts"].append({"id": "domain", "label": "同盘共享清单", "pool": True, "pool_id": "domain", "ok": True, "error": None})
    d["lanes"].append(dict(d["lanes"][0], id=dl, host="domain", pool=True, fs_skew=None, root="/data/me/proj-a/pd", queue="jobs/d.txt", state_dir="/data/me/proj-a/pd/results/_queue",
                           shared="domain", par=3, running_n=1, waiting=None, pool_since=None, consumers=["srv-a"], total=2, done=0, failed=0, unfinished=2, eta_ts=NOW + 90 * 60))
    d["jobs"] += [dict(job("dm_1", "running", host="srv-a", start_ts=NOW - 10 * 60, elapsed_min=10.0, remaining_min=50.0, eta_ts=NOW + 50 * 60, speed=[], eta_source="清单估时"), lane=dl),
                  dict(job("dm_2", "queued", plan_start_ts=NOW + 50 * 60, eta_ts=NOW + 90 * 60), lane=dl)]
    return d


def project_moved() -> dict:
    """#100：借 OWNER 车道 1（b2 清单）原先登记在 srv-a，搬到 srv-b 时 srv-a 正在跑 alpha_eval_s5：车道按登记在 srv-b，
    这一格仍在 srv-a 上跑完（任务的 host）；还有一格在已不属于本项目的 srv-z 上跑完（主机表里没有它）。"""
    d = copy.deepcopy(project())
    lc = d["lanes"][2]["id"]
    run = {"est_min": 180.0, "status": "running", "lane": lc, "hold": False, "group": "eval_", "dur_min": 180.0, "dur_src": "清单估时", "speed": [],
           "eta_source": "清单估时", "last_line": "eval 3/9"}
    d["jobs"] += [dict(run, id="alpha_eval_s5", host="srv-a", start_ts=NOW - H, elapsed_min=60.0, remaining_min=120.0, eta_ts=NOW + 2 * H),
                  dict(run, id="alpha_eval_s4", host="srv-z", start_ts=NOW - 2 * H, elapsed_min=120.0, remaining_min=60.0, eta_ts=NOW + H)]
    d["lanes"][2].update(total=4, unfinished=3)
    return d


def project_overdue() -> dict:
    """借来的 srv-b 已过约定时间（半小时前）、在跑的那格还没跑完（还要 15 分钟）：到点时看板自己下了 drain，跑完就还（#103）。"""
    d = copy.deepcopy(project())
    cut = NOW - 30 * 60
    d["hosts"][1]["borrow"].update(until=cut, cutoff=cut, why="约定的时间", returning=round(cut + 90), overdue=True)
    j = next(j for j in d["jobs"] if j["id"] == "alpha_eval_s7")
    j.update(status="running", start_ts=NOW - 2 * H, elapsed_min=120.0, speed=[], eta_source="清单估时", remaining_min=15.0, eta_ts=NOW + 15 * 60, last_line="eval 9/10")
    return d


def project_events_overdue() -> dict:
    """project_overdue 的事件：约定归还的截止指令（worker 记的 until 为空、at 是约定时刻），到点后那一轮 borrow.check 下的 drain（不记要还的事件）。"""
    d = project_events()
    e = lambda t, kind, msg, **kw: {"t": t, "kind": kind, "msg": msg, "host": "srv-b", **kw}  # noqa: E731
    cut = NOW - 30 * 60
    d["events"]["srv-b"] = [e(NOW - 16 * H, "borrow", "借来 OWNER（srv-b）：约定今天还，只给 proj-a 用", who="OWNER"),
                            e(NOW - 16 * H + 60, "override", "临时指令：续租截止 borrow", act="add", okind="deadline", target="borrow", until=None, at=cut),
                            e(cut + 90, "override", "临时指令：drain 主机", act="add", okind="drain", target=None, until=None, at=cut + 90)]
    return d


def project_events_evil() -> dict:
    d = project_events()
    d["events"]["srv-a"][0]["msg"] = "事" + BAD
    d["events"]["srv-a"][10]["why"] = "因" + BAD
    d["occ"]["srv-a"][0]["n"] = "占" + BAD
    return d


def project_sparse() -> dict:
    """探针失败、没有上次数据的主机，已归还的主机，缺清单的车道（raw 为空），没有任务、没有计划项、没有本机、暂时没实验。"""
    return {"schema": 2, "id": "proj-a", "title": "Alpha 实验", "generated": NOW, "refresh": 60, "interval": 120,
            "hosts": [_with_caps({"id": "srv-c", "label": "srv-c", "ok": False, "error": "采集超时", "borrow": None, "stale": False, "last_ok": None}),
                      _with_caps({"id": "srv-r", "label": "srv-r", "ok": False, "returned": NOW - 6 * 86400, "error": "已归还"})],
            "lanes": [{"id": "auto:q9/q9", "label": "车道 1", "host": "srv-c", "type": "gpu_queue", "stale": True, "root": "/data/me/proj-a/q9", "queue": "jobs/q9.txt",
                       "missing": True, "alive": False, "total": 0, "done": 0, "unfinished": 0},
                      {"id": "auto:r1/r1", "label": "车道 1", "host": "srv-r", "type": "gpu_queue", "stale": False, "root": "/data/me/proj-a/r1", "queue": "jobs/r1.txt",
                       "returned": NOW - 6 * 86400, "read_via": None, "frozen_at": NOW - 6.1 * 86400, "alive": False, "pid": None, "state_dir": None, "paused": None, "managed": False,
                       "waiting": None, "held": None, "stuck": None, "started": True, "holding": False, "has_hold": False, "overrun": False, "total": 1, "done": 0, "failed": 0,
                       "unfinished": 1, "eta_ts": None}],
            "jobs": [{"id": "r_job", "est_min": None, "status": "queued", "lane": "auto:r1/r1", "hold": False, "group": None, "dur_min": None, "dur_src": None}],
            "groups": [], "alerts": [{"key": "returned_unfinished:auto:r1/r1:srv-r:1793600000", "to": "both", "msg": "srv-r 已归还，车道 1 还有 1 个任务没跑完：把这条清单 labmon worker add 到别的在用主机（车道跟着登记走，monitor.toml 不用改）",
                                  "page": "srv-r 已归还，车道 1 还有 1 个任务没跑完：可在项目的「管理」里换到别的主机，或由实验会话登记到别的主机"}], "markers": [],
            "spans": [], "util_hourly": {}, "history": [], "all_done_ts": None, "attempts": [], "no_work_since": NOW - 86400, "wait_gone_since": None,
            "thresholds": {"stale_s": stale_limit(120, 5)}}


# 高并行、任务短（Issue #49，构造高并发样例）：两台主机 24 条车道，每条近 1 小时跑完几个 5–15 分钟的任务，在跑一个，
# 每隔两条排一个；最晚的预计结束正好在 NOW + 42 分钟（DENSE_END）。旧的近景固定 −3/+12 小时，这批只占视图左边 1/4
DENSE_END = NOW + 42 * 60


def _dense_jobs() -> list[tuple]:
    """[(车道序号, 主机, 卡, 任务名, 状态 done|running|queued, 开始, 结束)]"""
    out = []
    for i in range(24):
        host, g = ("srv-a", i % 2) if i < 12 else ("srv-b", 0)
        t, k = NOW - 60 * 60 + (i % 4) * 60, 0
        while True:
            d = (5 + (i * 7 + k * 3) % 11) * 60
            if t + d > NOW - 120:
                break
            out.append((i, host, g, f"p1_d{i:02d}_s{k}", "done", t, t + d)); t += d; k += 1
        end = NOW + (5 + i % 15) * 60
        out.append((i, host, g, f"p1_d{i:02d}_s{k}", "running", t, end))
        if i % 2 == 0:
            q1 = min(DENSE_END, end + (6 + i % 9) * 60) if i else DENSE_END
            out.append((i, host, g, f"p1_d{i:02d}_s{k + 1}", "queued", end, q1))
    return out


def project_dense() -> dict:
    d = project()
    lane0 = d["lanes"][0]
    d["lanes"], d["jobs"] = [], []
    for i in range(24):
        host = "srv-a" if i < 12 else "srv-b"
        mine = [x for x in _dense_jobs() if x[0] == i]
        d["lanes"].append({**copy.deepcopy(lane0), "id": f"auto:d{i}/d{i}", "label": f"车道 {i % 12 + 1}", "host": host, "root": f"/data/me/proj-a/d{i}",
                           "queue": f"jobs/d{i}.txt", "total": len(mine), "done": sum(x[4] == "done" for x in mine), "failed": 0,
                           "unfinished": sum(x[4] != "done" for x in mine), "eta_ts": max(x[6] for x in mine)})
        for _, _, _, name, st, t0, t1 in mine:
            j = {"id": name, "est_min": 10.0, "status": st, "lane": f"auto:d{i}/d{i}", "hold": False, "group": "alpha_", "dur_min": round((t1 - t0) / 60, 1), "dur_src": "清单估时"}
            j.update({"done": {"start_ts": t0, "end_ts": t1, "actual_min": round((t1 - t0) / 60, 1)},
                      "running": {"start_ts": t0, "eta_ts": t1, "elapsed_min": round((NOW - t0) / 60, 1), "remaining_min": round((t1 - NOW) / 60, 1),
                                  "eta_source": "估时", "speed": [], "last_line": "step"},
                      "queued": {"plan_start_ts": t0, "eta_ts": t1}}[st])
            d["jobs"].append(j)
    d["attempts"], d["all_done_ts"] = [], DENSE_END
    return d


def project_deps() -> dict:
    """依赖多、跨两台主机（#111）：srv-a、srv-b 各 4 条车道。车道 0（srv-a）上 dp_prep → dp_prep2（同车道相连）；其余 7 条车道各一个 dp_tr<i>
    等 dp_prep2（又多写一个等 dp_prep：传递边），后面同车道的 dp_ev<i> 等 dp_tr<i>（同车道）与 dp_prep2（传递边）；车道 0 上的 dp_merge 等全部 dp_ev 与 dp_prep2，
    srv-b 末条车道的 dp_report 等 dp_merge；另有一条与它们无关的 dp_side_a（srv-b）→ dp_side_b（srv-a）。共 39 条 after=，关键的是 prep2→tr 7 条、ev→merge 7 条、
    merge→report、side_a→side_b。"""
    d = project()
    lane0 = d["lanes"][0]
    lid = lambda i: f"auto:dp{i}/dp{i}"  # noqa: E731
    host = lambda i: "srv-a" if i < 4 else "srv-b"  # noqa: E731
    span: dict[str, tuple] = {}
    jobs: list[dict] = []

    def job(name: str, i: int, t0: float, mins: float, after: list[str], group: str) -> None:
        t1 = t0 + mins * 60
        span[name] = (t0, t1)
        st = "done" if t1 <= NOW else "running" if t0 <= NOW else "queued"
        j = {"id": name, "est_min": mins, "status": st, "lane": lid(i), "hold": False, "group": group, "dur_min": mins, "dur_src": "清单估时",
             "deps": [["proj-a", a] for a in after]}
        j.update({"done": {"start_ts": t0, "end_ts": t1, "actual_min": mins},
                  "running": {"start_ts": t0, "eta_ts": t1, "elapsed_min": round((NOW - t0) / 60, 1), "remaining_min": round((t1 - NOW) / 60, 1),
                              "eta_source": "估时", "speed": [], "last_line": "step"},
                  "queued": {"plan_start_ts": t0, "eta_ts": t1}}[st])
        left = [d for d in j["deps"] if span[d[1]][1] > NOW]       # 还没跑完的前置（#587）
        if st == "queued" and left:
            j["wait"] = left
        jobs.append(j)

    job("dp_side_a", 5, NOW - 9 * H, 60, [], "probe_")
    job("dp_side_b", 2, NOW - 7.5 * H, 60, ["dp_side_a"], "probe_")
    job("dp_prep", 0, NOW - 6 * H, 60, [], "eval_")
    job("dp_prep2", 0, NOW - 5 * H, 30, ["dp_prep"], "eval_")
    for i in range(1, 8):
        job(f"dp_tr{i}", i, span["dp_prep2"][1] + i * 300, 90 + 20 * i, ["dp_prep2", "dp_prep"], "alpha_")
        job(f"dp_ev{i}", i, span[f"dp_tr{i}"][1], 40, [f"dp_tr{i}", "dp_prep2"], "eval_")
    t = max(span[f"dp_ev{i}"][1] for i in range(1, 8))
    job("dp_merge", 0, t, 45, [f"dp_ev{i}" for i in range(1, 8)] + ["dp_prep2"], "alpha_")
    job("dp_report", 7, span["dp_merge"][1], 20, ["dp_merge"], "eval_")
    lanes = []
    for i in range(8):
        mine = [j for j in jobs if j["lane"] == lid(i)]
        lanes.append({**copy.deepcopy(lane0), "id": lid(i), "label": f"车道 {i % 4 + 1}", "host": host(i), "root": f"/data/me/proj-a/dp{i}", "queue": f"jobs/dp{i}.txt",
                      "total": len(mine), "done": sum(j["status"] == "done" for j in mine), "failed": 0, "unfinished": sum(j["status"] != "done" for j in mine),
                      "eta_ts": max(span[j["id"]][1] for j in mine), "fs_skew": None})
    d.update(lanes=lanes, jobs=jobs, attempts=[], all_done_ts=span["dp_report"][1], alerts=d["alerts"][:1])
    return d


MANY_COLORS = ["#7F77DD", "#1D9E75", "#D85A30", "#D4537E", "#BA7517", "#639922", "#378ADD", "#0F9D9A", "#9B5DE5", "#2563EB", "#C89B14", "#E05A6D"]


def project_many() -> dict:
    """大量小规模并行（Issue #69，仿 11-09 14:00 的真项目：30 个计划项、300 多个任务、35 条车道、两台主机同时跑约 10 个）。
    30 个计划项里 26 个今天之内跑完（不到一天，旧规则不收起；跑完的先后与编号、列表顺序都不同，配色 8 色轮着用、有重复），4 个没完：两个在跑、一个排队、一个有失败；
    在跑 10 个（有进度与速度的、超估时的、按估时的）加一个占位任务；两条车道没在跑（一条等待、一条暂停），其余车道都跑完了。"""
    d = project()
    lane0 = d["lanes"][0]
    gid = lambda k: f"p1_v{k:02d}_"  # noqa: E731
    jobs: list[dict] = []
    job = lambda name, k, lane, st, **kw: {"id": name, "est_min": 10.0, "status": st, "lane": f"auto:m{lane}/m{lane}", "hold": False,  # noqa: E731
                                           "group": gid(k) if k is not None else None, "dur_min": 10.0, "dur_src": "清单估时", **kw}
    for k in range(26):                     # 跑完的：每项 11 个，近 8 小时里陆续跑完；跑完的先后与编号错开（第 k 项排第 k*7%26），配色按编号轮、8 色重复（#115）
        for m in range(11):
            t1 = NOW - (26 - k * 7 % 26) * 15 * 60 - m * 60 - 300
            jobs.append(job(f"{gid(k)}s{m}", k, (k * 11 + m) % 35, "done", start_ts=t1 - 600, end_ts=t1, actual_min=10.0))
    for i in range(10):                     # 在跑：v26 六个、v27 四个，车道 0–9
        k, t0, eta = 26 if i < 6 else 27, NOW - (5 + i) * 60, NOW + (4 + 3 * i) * 60
        kw = {"start_ts": t0, "eta_ts": eta, "elapsed_min": (NOW - t0) / 60, "remaining_min": (eta - NOW) / 60, "eta_source": "估时", "speed": [], "last_line": f"epoch {i}"}
        if i % 3 == 0:
            kw.update(progress=[10 + i, 40], eta_source="近期速度", rate_per_min=1.5,
                      speed=[[NOW - 4 * 60, 1.2], [NOW - 3 * 60, 1.4], [NOW - 2 * 60, 1.6], [NOW - 60, 1.5]])
        if i == 7:
            kw.update(eta_ts=NOW + 10 * 60, remaining_min=10.0, overrun_min=6.0, dur_min=8.0)
        jobs.append(job(f"{gid(k)}s{i}", k, i, "running", **kw))
    for i in range(4):                      # 排队：v27 两个、v28 两个，排在在跑的后面
        k = 27 if i < 2 else 28
        jobs.append(job(f"{gid(k)}s{10 + i}", k, i, "queued", plan_start_ts=NOW + (4 + 3 * i) * 60, eta_ts=NOW + (14 + 3 * i) * 60))
    jobs.append(job(f"{gid(29)}s0", 29, 13, "failed", start_ts=NOW - 2 * H, end_ts=NOW - 1.9 * H, actual_min=6.0))
    jobs.append(job(f"{gid(29)}s1", 29, 11, "queued"))
    jobs.append(job("hold_merge", None, 10, "running", hold=True, start_ts=NOW - 20 * 60, elapsed_min=20.0, est_min=60.0, dur_min=60.0, eta_ts=NOW + 40 * 60,
                    remaining_min=40.0, eta_source="暂停（等条件放行，时长按估时猜）", speed=[], last_line="waiting"))
    jobs.append(job(f"{gid(28)}s9", 28, 12, "queued"))
    lanes = []
    for i in range(35):
        mine = [j for j in jobs if j["lane"] == f"auto:m{i}/m{i}"]
        un = sum(j["status"] in ("running", "queued") for j in mine)
        lanes.append({**copy.deepcopy(lane0), "id": f"auto:m{i}/m{i}", "label": f"车道 {i % 20 + 1}", "host": "srv-a" if i < 20 else "srv-b",
                      "root": f"/data/me/proj-a/m{i}", "queue": f"jobs/m{i}.txt", "total": len(mine), "done": sum(j["status"] == "done" for j in mine),
                      "failed": sum(j["status"] == "failed" for j in mine), "unfinished": un, "fs_skew": None,
                      "eta_ts": max([j.get("eta_ts") or 0 for j in mine if j["status"] != "done"], default=0) or None,
                      "holding": i == 10, "has_hold": i == 10,
                      **({"waiting": "显存不够：GPU-aaaa-0 余 3 GiB，要 5 GiB"} if i == 11 else {}), **({"paused": "临时指令 pause", "held": "pause"} if i == 12 else {})})
    groups = []
    for k in range(30):
        mine = [j for j in jobs if j["group"] == gid(k)]
        n = lambda s: sum(j["status"] == s for j in mine)  # noqa: E731
        st = "完成" if k < 26 else "运行中" if k < 28 else "排队中" if k == 28 else "有失败"
        groups.append({"id": gid(k), "label": f"{gid(k)}*", "color": MANY_COLORS[k % len(MANY_COLORS)], "status": st, "auto": True, "done_when": None,
                       "total": len(mine), "done": n("done"), "failed": n("failed"), "running": n("running"), "queued": n("queued"), "ratios": [],
                       "eta_ts": max([j.get("eta_ts") or 0 for j in mine], default=0) or None if k >= 26 else None})
    d.update(lanes=lanes, jobs=jobs, groups=groups, attempts=[], all_done_ts=max(j.get("eta_ts") or 0 for j in jobs), alerts=d["alerts"][:1])
    return d


def project_par10() -> dict:
    """#178 并行车道高重叠快照：一条 par=10 窗口内重叠 7 层，一条 par=6 重叠 8 层触发最后一道聚合条。"""
    d = project()
    base = copy.deepcopy(d["lanes"][0])
    l10 = {**base, "id": "par/jobs/p10.txt", "label": "车道 3", "root": "/data/me/proj-a/par", "queue": "jobs/p10.txt",
           "alive": True, "paused": None, "held": None, "waiting": None, "stuck": None,
           "par": 10, "running_n": 7, "total": 10, "done": 2, "failed": 0, "unfinished": 8, "eta_ts": NOW + 3600}
    l6 = {**base, "id": "par/jobs/p6.txt", "label": "车道 4", "root": "/data/me/proj-a/par", "queue": "jobs/p6.txt",
          "alive": True, "paused": None, "held": None, "waiting": None, "stuck": None,
          "par": 6, "running_n": 6, "total": 8, "done": 0, "failed": 0, "unfinished": 8, "eta_ts": NOW + 3600}
    d["lanes"].extend([l10, l6])
    # 先前的短任务（首尾相接）+ 窗口内 7 层同时重叠
    d["jobs"].append({"id": "p10_d0", "est_min": 20, "status": "done", "lane": l10["id"], "hold": False, "group": "alpha_",
                      "start_ts": NOW - 5400, "end_ts": NOW - 4200, "actual_min": 20})
    d["jobs"].append({"id": "p10_d1", "est_min": 20, "status": "done", "lane": l10["id"], "hold": False, "group": "alpha_",
                      "start_ts": NOW - 4200, "end_ts": NOW - 3000, "actual_min": 20})
    for i in range(7):
        d["jobs"].append({"id": f"p10_r{i}", "est_min": 45, "status": "running", "lane": l10["id"], "hold": False, "group": "alpha_",
                          "start_ts": NOW - 1800 + i * 120, "elapsed_min": 30 - i * 2, "speed": [], "eta_source": "清单估时",
                          "remaining_min": 15 + i * 2, "eta_ts": NOW + 900 + i * 120, "dur_min": 45})
    d["jobs"].append({"id": "p10_q0", "est_min": 30, "status": "queued", "lane": l10["id"], "hold": False, "group": "alpha_",
                      "plan_start_ts": NOW + 900, "eta_ts": NOW + 2700, "dur_min": 30})
    # par=6 但同时重叠 8 层（触发第 6 道「+3 个」聚合条）
    for i in range(8):
        st = "running" if i < 6 else "queued"
        d["jobs"].append({"id": f"p6_j{i}", "est_min": 50, "status": st, "lane": l6["id"], "hold": False, "group": "alpha_",
                          **({"start_ts": NOW - 1500 + i * 60, "elapsed_min": 25 - i, "speed": [], "eta_source": "清单估时",
                              "remaining_min": 25 + i, "eta_ts": NOW + 1500 + i * 60}
                             if st == "running" else {"plan_start_ts": NOW - 600 + i * 60, "eta_ts": NOW + 2400 + i * 60}),
                          "dur_min": 50})
    return d


def timeline_history(now: float = NOW, project: str = "proj-a") -> dict:
    """合成采集输入。旧清单已收起，当前任务估时已过，状态停在一小时前。"""
    base = dict(project=project, root="/tmp/demo", queue="old.txt", gpus=["GPU-demo"])
    usage = [dict(base, name=f"old-{days}", t0=now - days * 86400 - H, t1=now - days * 86400, rc="0")
             for days in (30, 12, 3)]
    run = dict(base, queue="active.txt", name="active", t0=now - 3 * H, est_min=60)
    return dict(worker_alive=True, usage=usage, status=dict(t=now - H, running=[run], external=[],
                info=dict(gpus=[dict(i=0, uuid="GPU-demo")])))


def timeline_history_occ(now: float = NOW, project: str = "proj-a") -> dict:
    """复用 timeline_history() 合成 30 天占用与 stale_at 停滞响应（供前端单测与预览共用）。"""
    raw = timeline_history(now=now, project=project)
    st_t = raw["status"]["t"]
    rows = [
        {"p": r["project"], "root": r["root"], "queue": r["queue"], "lane": None,
         "n": r["name"], "t0": r["t0"], "t1": r["t1"], "g": [0], "st": "done"}
        for r in raw["usage"]
    ]
    run = raw["status"]["running"][0]
    rows.append({"p": run["project"], "root": run["root"], "queue": run["queue"], "lane": "车道 1",
                 "n": run["name"], "t0": run["t0"], "t1": now, "g": [0], "st": "run",
                 "stale_at": st_t, "est_kind": "overrun"})
    return {"generated": now, "days": 30, "project": project, "occ": {"srv-a": rows},
            "owner": "alice", "readonly": False, "can_manage": True, "plan_more": False, "plan_end": None}


def overview_timeline_trust() -> dict:
    """双卡机并行受限、统计释放和另一台机超时后沿用旧计划。"""
    d = overview()
    a, b = d["hosts"][:2]
    st = a["status"]
    lane = st["plan"]["lanes"][0]
    lane["more"] = {"par": 1, "n": 2, "left": 2, "hosts": {a["id"]: 1},
                    "from": NOW + 7 * H, "to": NOW + 5 * H, "extra": [[1, NOW + 2 * H]]}
    run = lane["jobs"][0]
    run.update(t1=None, est_t1=NOW + 3 * H, est_end=True)
    st["running"] = [j for j in st["running"] if not j.get("gpus") or j["name"] == run["name"]]
    job = next(j for j in st["running"] if j["name"] == run["name"])
    job.pop("prog", None)
    job["est_min"] = None
    plan = b["status"]["plan"]
    plan.update(t=NOW - 300, reuse="budget", over=31)
    late = plan["lanes"][0]["jobs"][0]
    late.update(t1=NOW + 360, est_overrun=True)
    b["status"]["running"][0]["est_min"] = 30
    for h, j, kind in ((a, run, "rough"), (b, late, "overrun")):
        row = next(r for r in d["occ"][h["id"]] if r["n"] == j["name"])
        row.update(t1=j.get("est_t1") or j["t1"], est_kind=kind)
    d["occ_meta"] = {h["id"]: occ_meta(h, d["occ"][h["id"]]) for h in (a, b)}
    d["occ"][a["id"]] += [
        {"p": "proj-a", "n": "far_alpha_1", "lane": "车道 1", "t0": NOW + 14 * H, "t1": NOW + 17 * H, "g": [0], "st": "plan"},
        {"p": "proj-b", "n": "far_beta_1", "lane": "车道 2", "t0": NOW + 17 * H, "t1": NOW + 20 * H, "g": [0], "st": "plan"},
        {"p": "proj-a", "n": "far_alpha_2", "lane": "车道 1", "t0": NOW + 20 * H, "t1": NOW + 22 * H, "g": [0], "st": "plan"},
        {"p": "proj-b", "n": "far_beta_2", "lane": "车道 2", "t0": NOW + 15 * H, "t1": NOW + 18 * H, "g": [1], "st": "plan", "est_kind": "rough"},
        {"p": "proj-a", "n": "far_alpha_3", "lane": "车道 1", "t0": NOW + 25 * H, "t1": NOW + 29 * H, "g": [1], "st": "plan", "pool_plan": True},
    ]
    d["occ"][b["id"]] += [
        {"p": "proj-b", "n": "far_b_1", "lane": "车道 1", "t0": NOW + 16 * H, "t1": NOW + 19 * H, "g": [0], "st": "plan"},
        {"p": "proj-b", "n": "far_b_2", "lane": "车道 1", "t0": NOW + 19 * H, "t1": NOW + 23 * H, "g": [0], "st": "plan"},
        {"p": "proj-a", "n": "far_b_3", "lane": "车道 2", "t0": NOW + 27 * H, "t1": NOW + 30 * H, "g": [0], "st": "plan"},
    ]
    return d


def _far_host(hid, pid, cards, *, online=True):
    label = "共享池 " + pid[-1].upper()
    gpus = [dict(i=i, uuid=f"GPU-{hid}-{i}", name="演示卡", total=40960, used=0, util=0) for i in range(cards)]
    st = dict(t=NOW, host=hid, info=dict(gpus=gpus), shared_pools=[pid], running=[], external=[],
              waiting=[], queues=[], todo=[], overrides=[], plan=dict(t=NOW, lanes=[]))
    if online:
        st["plan_meta"] = dict(component_id=pid, planner_host=hid, planner_epoch=1, plan_version="preview-" + pid,
                               computed_at=NOW, complete=False, stale_reason="partial",
                               horizon_covered_s=(6 if pid == "pool-c" else 12) * H)
    return _with_caps(dict(id=hid, label=f"演示节点 {hid[-1].upper()} · {cards} 卡", pool_id=pid, pool_label=label,
                           worker_up=online, pool_exclusive=True, lease_end=None, done=[], log=[], status=st,
                           error=None if online else "离线", series=[], busy=gpu_busy(st, [])), pool_label=label)


def _far_pool(pid, hosts, rows):
    from labmon import pool
    by_id = {h["id"]: h for h in hosts if h["pool_id"] == pid}
    members = [pool._host_view(hid, {}, by_id, NOW) for hid in by_id]
    live = [h for h in members if h["online"]]
    return dict(id=pid, host_id="pool:" + pid, label=next(iter(by_id.values()))["pool_label"],
                hosts=members, members=["amy", "bob"], exclusive=True, online=len(live), total=len(members),
                gpus=sum(h["gpus"] for h in live), free_gpus=sum(h["free_gpus"] for h in live),
                running=0, queued=sum(r["count"] for r in rows), queue=dict(items=[], lists=1),
                drain_ts=max(r["t1"] for r in rows), drain_prep=False, **pool.pool_gpu_stats(members))


def overview_far_agg() -> dict:
    """单机长尾、多机延迟首桶、直投与池桶重叠。按真实查看者生成首屏摘要。"""
    d = overview()
    d["hosts"] = [_far_host("srv-a", "pool-a", 2), _far_host("srv-b", "pool-b", 4),
                  _far_host("srv-c", "pool-b", 1), _far_host("srv-d", "pool-b", 2, online=False),
                  _far_host("srv-e", "pool-c", 2)]
    d["regs"] = []
    d["projects"][0].update(owner="amy", all_done_ts=NOW + 124 * H)
    d["projects"][1].update(owner="boss", all_done_ts=NOW + 42 * H)
    d["sched"]["projects"][1]["person"] = "BOSS"

    def near(hid, card, start, end):
        return dict(st="plan", p="proj-a", n=f"near-{hid}-{card}", lane="演示车道",
                    t0=NOW + start * H, t1=NOW + end * H, g=[card])

    def far(start, end, count, project="proj-a", **extra):
        return dict(st="far", p=project, n="", lane=None, g=[], count=count,
                    t0=NOW + start * H, t1=NOW + end * H, **extra)

    d["occ"] = {
        "srv-a": [near("a", 0, 0, 13), near("a", 1, 0, 15)],
        "srv-b": [near("b", 0, 0, 9), near("b", 1, 13, 20)],
        "srv-c": [near("c", 0, 0, 11)],
        "srv-d": [],
        "srv-e": [near("e", 0, 0, 14), far(6, 12, 3), far(12, 17, 5),
                  far(18, 24, 9, None, scope="component")],
        "pool:pool-b": [far(18, 24, 8, pool_plan=True), far(18, 24, 6, "proj-b", pool_plan=True),
                        far(24, 30, 4, None, pool_plan=True), far(36, 42, 7, "proj-b", pool_plan=True)],
        "pool:pool-c": [far(6, 12, 2, pool_plan=True), far(12, 18, 7, "proj-b", pool_plan=True),
                        far(16, 22, 4, pool_plan=True)],
    }
    # 单机池走发布摘要的真实裁剪，末桶收在项目 ETA，管理员也能看到完整队尾。
    from labmon import overview as OV, plan_view as PV
    buckets = [["proj-a", "pool-a", slot, 12] for slot in range(2, 21)]
    d["hosts"][0]["status"]["plan"]["aggregate"] = dict(
        schema=1, step_s=6 * H, buckets=buckets, overflow=0,
        projects={"proj-a": dict(total=2 + len(buckets) * 12, overflow=0, eta=NOW + 124 * H)})
    OV._far_occupancy(d["occ"], PV.hosts(d["hosts"]), None)
    d["pool"] = dict(pools=[_far_pool(pid, d["hosts"], d["occ"]["pool:" + pid])
                            for pid in ("pool-a", "pool-b", "pool-c")])
    return d


def overview_dense() -> dict:
    """overview() 的占用上再加 _dense_jobs：原有的长任务（srv-a 的 alpha_train_s1 到 +8 小时、排队到 +7 小时，srv-b 的 beta_eval_s7/s8 到 +4 小时）
    留着，与任务表对得上；它们正是近景的长尾规则要判的情形。"""
    d = overview()
    st = {"done": "done", "running": "run", "queued": "plan"}
    for h in ("srv-a", "srv-b"):
        d["occ"][h] += [{"p": "proj-a", "n": name, "lane": f"车道 {i % 12 + 1}", "t0": t0, "t1": t1, "g": [g], "st": st[s]}
                        for i, hh, g, name, s, t0, t1 in _dense_jobs() if hh == h]
    return d


def overview_lite() -> dict:
    """#603：页面经 /overview.json 拿到的 lite 形状：overview() 的各主机 status.plan / todo 经 users._lite_plan_todo 汇总（车道带 end、jobs 只留在跑的；todo 只带 n）。
    checks/home.js 断言它与全量快照渲染出的总览、主机页逐字一致。"""
    from labmon import users as U
    d = overview()
    for h in d["hosts"]:
        if isinstance(h.get("status"), dict):
            U._lite_plan_todo(h["status"])
    return d


ALL = {"overview": overview, "overview_evil": overview_evil, "overview_sparse": overview_sparse,
       "project": project, "project_evil": project_evil, "project_sparse": project_sparse}
def overview_user() -> dict:
    """普通用户只有一台可用主机、一个在用项目和一个已归档项目（无绑定组内服务器、非池成员）。"""
    return view(Ident("amy", "user", frozenset({"read", "project"}), "session", "k"), overview(),
                Access({"proj-a", "proj-old"}, {"srv-a"}, {"srv-a"}))


def overview_user_member() -> dict:
    """#211：绑定组内人员 OWNER 的普通用户快照（经真实 users.view 产出；非共有池成员，本人服务器与共享盘正常）。"""
    from unittest.mock import patch
    from labmon import users as U
    with patch.object(U, "person_of", return_value=("OWNER", None)):
        return view(Ident("amy", "user", frozenset({"read", "project"}), "session", "k"), overview(),
                    Access({"proj-a", "proj-old"}, {"srv-a"}, {"srv-a"}))


def _pool_member_view(amy: Ident, d: dict, acc: Access, pm: dict) -> dict:
    """提供与合成池一致的账号库，让真实视图核对成员资格和人员绑定。"""
    from unittest.mock import patch
    from labmon import pool as PO
    from labmon import users as U

    db = U._blank()
    db["users"] = {r["user"]: {"role": "user", "fleet_person": r["name"]}
                   for pool in d["pool"]["pools"] for r in pool["user_stats"]}
    with patch.object(U, "_read", return_value=db), patch.object(PO.CF, "pools", return_value=pm):
        return view(amy, d, acc)


def overview_user_pool() -> dict:
    """#212/#1130：绑定 OWNER 且属于共有算力池 shared 的普通用户快照（经真实 users.view + pool.summary 产出，含本人行与同池成员汇总，剥离 members）。"""
    d = copy.deepcopy(overview())
    d["pool"]["pools"][0]["members"] = ["amy", "bob", "carol", "dave"]
    d["pool"]["pools"][0]["crank_n"] = 3
    d["pool"]["pools"][0]["hl_h"] = 24.0
    d["pool"]["pools"][0]["user_stats"] = [
        {"user": "amy", "name": "OWNER", "gpus": 1.0, "running": 2, "queued": 2, "weight": 2, "deserved": 1.0, "active": True, "admin": False, "puse": 12.0, "crank": 2},
        {"user": "bob", "name": "PERSON3", "gpus": 0.5, "running": 1, "queued": 3, "weight": 1, "deserved": 0.5, "active": True, "admin": False, "puse": 4.2, "crank": 1},
        {"user": "carol", "name": "PERSON4", "gpus": 0.0, "running": 0, "queued": 1, "weight": 1, "deserved": 0.5, "active": True, "admin": False, "puse": 8.5, "crank": 3},
        {"user": "dave", "name": "PERSON5", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 0.5, "active": False, "admin": False, "puse": 0.0, "crank": None},
    ]
    pm = {"shared": {"id": "shared", "host_id": "pool", "label": "共有算力池", "hosts": ["srv-a"],
                     "active_hosts": ["srv-a"], "members": ["amy", "bob", "carol", "dave"], "exclusive": False, "worker_home": "/data/me/labmon"}}
    amy = Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
    acc = Access({"proj-a", "proj-old"}, set(), {"srv-a"})
    return _pool_member_view(amy, d, acc, pm)


def overview_ephemeral() -> dict:
    """#213 临时主机（Google Colab 等推模式节点）：两台在线（一台云盘正常、一台云盘 < 1 GiB 标红）、一台心跳超时离线。"""
    d = overview()
    art1 = "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1"
    art0 = "/content/drive/MyDrive/labmon/proj-a/runs/colab_s0"
    art_lost = "/content/drive/MyDrive/labmon/proj-a/runs/colab_lost_1"
    root1 = "ephemeral/colab-t4-01"
    st1 = {
        "t": NOW - 12, "pid": 0, "host": "colab-t4-01", "ephemeral": True,
        "info": {
            "gpus": [{"i": 0, "uuid": "ephemeral-colab-t4-01-gpu-0", "name": "Tesla T4", "total": 15360.0, "used": 8192.0, "free": 7168.0, "util": 88.0}],
            "nproc": 2, "mem": {"used": 5.4, "limit": 12.7, "anon": 5.4, "src": "ephemeral"},
            "cpu_quota": 2.0, "cpu_used": 1.3, "started": NOW - 2 * H,
            "press": {"thr": None, "psi": None, "nfs": None, "disk": None},
        },
        "gpu_procs": [], "overrides": [], "waiting": [], "external": [],
        "running": [{
            "kind": "ephemeral", "root": root1, "queue": "ephemeral", "project": "proj-a",
            "name": "colab_s1", "pid": 0, "gpus": ["ephemeral-colab-t4-01-gpu-0"],
            "tag": None, "hold": False, "stop": None, "cmd": None, "est": None, "acct": None, "log": None,
            "tail": ["PROGRESS 30/100 loss=0.42"], "est_min": 90.0, "excl": None, "wait": 0.0,
            "link": "proj-a", "t0": NOW - 1800, "artifact_dir": art1,
            "use": {"t": NOW - 12, "nproc": None, "ram": 5.4, "ram_peak": 6.1, "vram": 8192.0, "vram_peak": 9216.0, "cores": 1.3, "util_mean": 85.0, "with_host": [], "with_gpu": []},
            "prog": {"progress": [30, 100], "eta_ts": NOW + 3600, "eta_source": "近期速度", "rate_per_min": 1.1, "dur_min": 90.0},
        }],
        "queues": [{"root": root1, "jobs": "ephemeral", "project": "proj-a", "empty": False, "ephemeral": True}],
        "plan": {"t": NOW - 12, "lanes": [{"root": root1, "queue": "ephemeral", "project": "proj-a", "kind": "ephemeral", "stuck": None, "stuck_dep": None,
                                           "jobs": [{"name": "colab_s1", "t0": int(NOW - 1800), "t1": int(NOW + 3600), "gpus": [0], "run": True}]}]},
        "gpu_busy": {"ephemeral-colab-t4-01-gpu-0": {"now": 88.0, "m10": 86.0, "h1": 84.0, "cov": 1800}},
        "share": None, "disk": None, "storage": None, "keepalive": None, "kafight": None, "watchdogs": None, "throttle": None,
    }
    h1 = {
        "id": "colab-t4-01", "label": "Colab T4 #1", "ephemeral": True, "project": "proj-a", "instance_id": "inst-t4-01",
        "phase": "running",
        "started_at": NOW - 3.5 * 3600, "ttl_end": NOW + 20.5 * 3600, "accel": "T4", "spec": "T4", "cu_rate": 1.96,
        "handover_until": None,
        "error": None, "status_error": None, "status": st1, "log": [],
        "done": [{"min": 40.0, "kind": "ephemeral", "root": root1, "queue": "ephemeral", "project": "proj-a", "name": "colab_s0",
                  "rc": "0", "gpus": ["ephemeral-colab-t4-01-gpu-0"], "link": "proj-a", "t0": int(NOW - 4800), "t1": int(NOW - 2400),
                  "artifact_dir": art0, "with_host": [], "with_gpu": []}],
        "lan_off": False, "auto": False, "platform": None, "borrow": None, "clock": int(NOW), "stopped": None, "age": 12.0, "worker_up": True,
        "storage": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 12.4},
                    {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.2, "avail_gb": 52.0}],
        "health": {"state": "ok", "fails": 0, "since": None, "why": None},
        "series": _series(12, 12.7, 1),
        "busy": [{"i": 0, "now": 88.0, "m10": 86.0, "h1": 84.0, "cov": 1800, "d1": 84.0, "d1cov": 1800}],
    }
    st2 = copy.deepcopy(st1)
    st2["host"] = "colab-t4-02"
    st2["running"] = []
    st2["queues"] = [{"root": "ephemeral/colab-t4-02", "jobs": "ephemeral", "project": "proj-a", "empty": True, "ephemeral": True}]
    st2["plan"] = {"t": NOW - 15, "lanes": []}
    h2 = {
        "id": "colab-t4-02", "label": "Colab T4 低余量", "ephemeral": True, "project": "proj-a", "instance_id": "inst-t4-02",
        "started_at": NOW - 21 * 3600, "ttl_end": NOW + 3 * 3600, "accel": "TPU v6e-1", "spec": "TPU v6e-1", "cu_rate": 2.4,
        "error": None, "status_error": None, "status": st2, "log": [], "done": [],
        "lan_off": False, "auto": False, "platform": None, "borrow": None, "clock": int(NOW), "stopped": None, "age": 15.0, "worker_up": True,
        "storage": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 0.6}],
        "health": {"state": "ok", "fails": 0, "since": None, "why": None},
        "series": _series(6, 12.7, 1),
        "busy": [{"i": 0, "now": 5.0, "m10": 5.0, "h1": 5.0, "cov": 600, "d1": 5.0, "d1cov": 600}],
    }
    # 已结束的实例不是主机（#677）：只在快照 ephemeral_ended 留一条记录（字段与项目快照的临时主机条目同名，含 caps/tags）
    d["ephemeral_ended"] = [_with_caps(e) for e in [
        {"id": "colab-l4-down", "label": "Colab L4 离线", "project": "proj-a", "ephemeral": True, "spec": "L4 高内存", "accel": "L4",
         "instance_id": "inst-l4-down", "started_at": NOW - 3 * 3600, "down_at": NOW - 780,
         "released": False, "release_reason": None, "error": "失联超时（临时主机可能已失联或被回收）",
         "lost_jobs": [{"id": "colab_lost_1", "artifact_dir": art_lost}], "cu_rate": 4.82,
         "done": [{"min": 22.0, "kind": "ephemeral", "root": "ephemeral/colab-l4-down", "queue": "ephemeral", "project": "proj-a", "name": "colab_lost_1",
                   "rc": "-1", "gpus": ["ephemeral-colab-l4-down-gpu-0"], "link": "proj-a", "t0": int(NOW - 2100), "t1": int(NOW - 780),
                   "artifact_dir": art_lost, "with_host": [], "with_gpu": []}]},
        {"id": "colab-l4-rel", "label": "Colab L4 已释放", "project": "proj-a", "ephemeral": True, "spec": "L4 高内存", "accel": "L4",
         "instance_id": "inst-l4-rel", "started_at": NOW - 5400, "down_at": NOW - 2700,
         "released": True, "release_reason": "任务完成并释放（--unassign）", "error": None, "lost_jobs": [], "cu_rate": 4.82,
         "done": [{"min": 45.0, "kind": "ephemeral", "root": "ephemeral/colab-l4-rel", "queue": "ephemeral", "project": "proj-a", "name": "colab_done_1",
                   "rc": "0", "gpus": ["ephemeral-colab-l4-rel-gpu-0"], "link": "proj-a", "t0": int(NOW - 5400), "t1": int(NOW - 2700),
                   "artifact_dir": art0, "with_host": [], "with_gpu": []}]},
    ]]
    d["hosts"].extend([_with_caps(h1), _with_caps(h2)])
    d["occ"]["colab-t4-01"] = [
        {"p": "proj-a", "n": "colab_s0", "lane": "临时 · Colab T4 #1", "t0": int(NOW - 4800), "t1": int(NOW - 2400), "g": [0], "st": "done"},
        {"p": "proj-a", "n": "colab_s1", "lane": "临时 · Colab T4 #1", "t0": int(NOW - 1800), "t1": int(NOW + 3600), "g": [0], "st": "run"},
    ]
    d["ephemeral_usage"] = {
        "days": 7,
        "since": int(NOW - 6 * 86400),
        "until": int(NOW),
        "total_gpu_hours": 6.5,
        "total_cu": 14.8,
        "unrated_hours": 0.5,
        "jobs_done": 3,
        "jobs_failed": 1,
        "jobs_running": 1,
        "total_hours": 7.0,
        "daily": [
            {"date": "2026-11-25", "label": "11-25", "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0},
            {"date": "2026-11-26", "label": "11-26", "gpu_hours": 1.5, "cu": 2.94, "unrated_hours": 0.0, "jobs": 1},
            {"date": "2026-11-27", "label": "11-27", "gpu_hours": 0.5, "cu": 0.0, "unrated_hours": 0.5, "jobs": 1},
            {"date": "2026-11-28", "label": "11-28", "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0},
            {"date": "2026-11-29", "label": "11-29", "gpu_hours": 2.0, "cu": 3.92, "unrated_hours": 0.0, "jobs": 1},
            {"date": "2026-11-30", "label": "11-30", "gpu_hours": 1.0, "cu": 4.82, "unrated_hours": 0.0, "jobs": 1},
            {"date": "2026-12-01", "label": "12-01", "gpu_hours": 1.5, "cu": 3.12, "unrated_hours": 0.0, "jobs": 1},
        ],
        # 按规格（#677）：每种规格的时长、卡·时、CU 与各项目的用量
        "specs": [
            {"spec": "T4", "accel": "T4", "hours": 5.0, "gpu_hours": 5.0, "cu": 9.98, "unrated_hours": 0.0,
             "jobs_done": 2, "jobs_failed": 0, "jobs_running": 1, "online": 1, "last_active": int(NOW - 12),
             "projects": [{"id": "proj-a", "hours": 3.0, "gpu_hours": 3.0, "cu": 5.98, "unrated_hours": 0.0, "jobs": 2},
                          {"id": "proj-b", "hours": 2.0, "gpu_hours": 2.0, "cu": 4.0, "unrated_hours": 0.0, "jobs": 1}]},
            {"spec": "L4 高内存", "accel": "L4", "hours": 2.0, "gpu_hours": 1.5, "cu": 4.82, "unrated_hours": 0.5,
             "jobs_done": 1, "jobs_failed": 1, "jobs_running": 0, "online": 0, "last_active": int(NOW - 2700),
             "projects": [{"id": "proj-a", "hours": 2.0, "gpu_hours": 1.5, "cu": 4.82, "unrated_hours": 0.5, "jobs": 2}]},
        ],
    }
    return d


def project_ephemeral() -> dict:
    """#213 项目页临时主机与 Drive 共享存储：在线正常、在线云盘 < 1 GiB 标红、心跳超时离线 + 三类告警与 artifact_dir。
    #674：Colab T4 #1（统一 worker 临时 Agent，par=3）同时跑 3 条（colab_s1–s3）、还有 1 条排队（colab_s4，接在最早结束的那条后面）；两台已关闭的 L4（一台离线、一台已释放）在时间线上归成「Colab L4 · 已关闭」一行。"""
    d = project()
    art1 = "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1"
    art0 = "/content/drive/MyDrive/labmon/proj-a/runs/colab_s0"
    art_lost = "/content/drive/MyDrive/labmon/proj-a/runs/colab_lost_1"
    d["hosts"].extend([_with_caps(h) for h in [
        {"id": "colab-t4-01", "label": "Colab T4 #1", "ephemeral": True, "instance_id": "inst-t4-01",
         "phase": "running",
         "started_at": NOW - 3.5 * 3600, "ttl_end": NOW + 20.5 * 3600, "accel": "T4", "cu_rate": 1.96,
         "handover_until": None,
         "ok": True, "error": None, "borrow": None, "stale": False, "last_ok": NOW - 12,
         "gpus": [{"index": 0, "name": "Tesla T4", "util": 88.0, "mem_used": 8192.0, "mem_total": 15360.0, "temp": None, "power": None, "power_limit": None}],
         "busy": [{"i": 0, "now": 88.0, "m10": 86.0, "h1": 84.0, "cov": 1800, "d1": 84.0, "d1cov": 1800}],
         "gpu_procs": [], "cgroup": {"mem_used": int(5.4 * 2 ** 30), "mem_limit": int(12.7 * 2 ** 30), "mem_rss": int(5.4 * 2 ** 30)},
         "cpu": {"used": 1.3, "quota": 2.0, "cpus": 2, "pct": 65.0, "thr": None, "throttled": False, "throttle_alert": False, "throttle_for": 0},
         "cpu_pct": 65.0, "loadavg": None,
         "mounts": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 12.4, "used_pct": 17.3, "min_gb": 1.0},
                    {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.2, "avail_gb": 52.0, "used_pct": 33.5, "min_gb": None}],
         "checks": []},
        {"id": "colab-t4-02", "label": "Colab T4 低余量", "ephemeral": True, "instance_id": "inst-t4-02",
         "ok": True, "error": None, "borrow": None, "stale": False, "last_ok": NOW - 15,
         "gpus": [{"index": 0, "name": "Tesla T4", "util": 5.0, "mem_used": 256.0, "mem_total": 15360.0, "temp": None, "power": None, "power_limit": None}],
         "gpu_procs": [], "cgroup": {"mem_used": int(2.1 * 2 ** 30), "mem_limit": int(12.7 * 2 ** 30), "mem_rss": int(2.1 * 2 ** 30)},
         "cpu": {"used": 0.2, "quota": 2.0, "cpus": 2, "pct": 10.0, "thr": None, "throttled": False, "throttle_alert": False, "throttle_for": 0},
         "cpu_pct": 10.0, "loadavg": None,
         "mounts": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 0.6, "used_pct": 96.0, "min_gb": 1.0}],
         "checks": []},
        {"id": "colab-l4-down", "label": "Colab L4 离线", "ephemeral": True, "instance_id": "inst-l4-down", "accel": "L4",
         "released": False, "release_reason": None,
         "ok": False, "error": "失联超时（临时主机可能已失联或被回收）", "borrow": None, "stale": False, "last_ok": NOW - 780,
         "gpus": [], "gpu_procs": [], "cgroup": {}, "cpu": None, "cpu_pct": None, "loadavg": None,
         "mounts": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 9.8, "used_pct": 34.7, "min_gb": 1.0}],
         "checks": []},
        {"id": "colab-l4-rel", "label": "Colab L4 已释放", "ephemeral": True, "instance_id": "inst-l4-rel",
         "started_at": NOW - 5400, "down_at": NOW - 2700, "accel": "L4",
         "released": True, "release_reason": "任务完成并释放（--unassign）",
         "ok": False, "error": None, "borrow": None, "stale": False, "last_ok": NOW - 2700,
         "gpus": [], "gpu_procs": [], "cgroup": {}, "cpu": None, "cpu_pct": None, "loadavg": None,
         "mounts": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 11.2, "used_pct": 25.3, "min_gb": 1.0}],
         "checks": []},
    ]])
    d["lanes"].extend([
        {"id": "ephemeral:colab-t4-01", "label": "临时 · Colab T4 #1", "host": "colab-t4-01", "type": "ephemeral",
         "ephemeral": True, "alive": True, "pid": None, "missing": False, "stale": False, "started": True,
         "paused": None, "managed": False, "waiting": None, "held": None, "held_t": None, "dep": None, "head": None,
         "stuck": None, "cpu_wait": None, "par": 3, "running_n": 3, "bad": {}, "holding": False, "has_hold": False,
         "state_dir": None, "logs_dir": None, "returned": None, "read_via": None, "pool": False, "frozen_at": None,
         "fs_skew": None, "root": "ephemeral/colab-t4-01", "queue": "ephemeral", "overrun": False,
         "total": 5, "done": 1, "failed": 0, "unfinished": 4, "no_gpu": 0, "eta_ts": NOW + 4200},
        {"id": "ephemeral:colab-l4-down", "label": "临时 · Colab L4 离线", "host": "colab-l4-down", "type": "ephemeral",
         "ephemeral": True, "alive": False, "pid": None, "missing": False, "stale": False, "started": True,
         "paused": None, "managed": False, "waiting": None, "held": None, "held_t": None, "dep": None, "head": None,
         "stuck": None, "cpu_wait": None, "par": 1, "running_n": 0, "bad": {}, "holding": False, "has_hold": False,
         "state_dir": None, "logs_dir": None, "returned": None, "read_via": None, "pool": False, "frozen_at": None,
         "fs_skew": None, "root": "ephemeral/colab-l4-down", "queue": "ephemeral", "overrun": False,
         "total": 1, "done": 0, "failed": 1, "unfinished": 0, "no_gpu": 0, "eta_ts": None},
        {"id": "ephemeral:colab-l4-rel", "label": "临时 · Colab L4 已释放", "host": "colab-l4-rel", "type": "ephemeral",
         "ephemeral": True, "alive": False, "pid": None, "missing": False, "stale": False, "started": True,
         "paused": None, "managed": False, "waiting": None, "held": None, "held_t": None, "dep": None, "head": None,
         "stuck": None, "cpu_wait": None, "par": 1, "running_n": 0, "bad": {}, "holding": False, "has_hold": False,
         "state_dir": None, "logs_dir": None, "returned": None, "read_via": None, "pool": False, "frozen_at": None,
         "fs_skew": None, "root": "ephemeral/colab-l4-rel", "queue": "ephemeral", "overrun": False,
         "total": 1, "done": 1, "failed": 0, "unfinished": 0, "no_gpu": 0, "eta_ts": None},
    ])
    d["jobs"].extend([
        {"id": "colab_s0", "lane": "ephemeral:colab-t4-01", "group": "colab_", "status": "done", "hold": False,
         "est_min": 45.0, "dur_min": 40.0, "dur_src": "清单估时", "start_ts": NOW - 4800, "end_ts": NOW - 2400, "actual_min": 40.0,
         "artifact_dir": art0},
        {"id": "colab_s1", "lane": "ephemeral:colab-t4-01", "group": "colab_", "status": "running", "hold": False,
         "est_min": 90.0, "dur_min": 90.0, "dur_src": "近期速度", "start_ts": NOW - 1800, "elapsed_min": 30.0,
         "remaining_min": 60.0, "eta_ts": NOW + 3600, "eta_source": "近期速度", "progress": [30, 100], "rate_per_min": 1.1,
         "speed": [[NOW - 600, 1.0], [NOW - 60, 1.1]], "last_line": "PROGRESS 30/100 loss=0.42", "artifact_dir": art1},
        {"id": "colab_s2", "lane": "ephemeral:colab-t4-01", "group": "colab_", "status": "running", "hold": False,
         "est_min": 60.0, "dur_min": 60.0, "dur_src": "清单估时", "start_ts": NOW - 1200, "elapsed_min": 20.0,
         "remaining_min": 40.0, "eta_ts": NOW + 2400, "eta_source": "估时（进度刚开始）", "progress": [12, 60], "speed": []},
        {"id": "colab_s3", "lane": "ephemeral:colab-t4-01", "group": "colab_", "status": "running", "hold": False,
         "est_min": 40.0, "dur_min": 40.0, "dur_src": "清单估时", "start_ts": NOW - 600, "elapsed_min": 10.0,
         "remaining_min": 30.0, "eta_ts": NOW + 1800, "eta_source": "估时（进度刚开始）", "speed": []},
        {"id": "colab_s4", "lane": "ephemeral:colab-t4-01", "group": "colab_", "status": "queued", "hold": False,
         "est_min": 40.0, "dur_min": 40.0, "dur_src": "清单估时", "plan_start_ts": NOW + 1800, "eta_ts": NOW + 4200},
        {"id": "colab_done_1", "lane": "ephemeral:colab-l4-rel", "group": "colab_", "status": "done", "hold": False,
         "est_min": 45.0, "dur_min": 45.0, "dur_src": "清单估时", "start_ts": NOW - 5400, "end_ts": NOW - 2700, "actual_min": 45.0},
        {"id": "colab_lost_1", "lane": "ephemeral:colab-l4-down", "group": "colab_", "status": "failed", "hold": False,
         "est_min": 60.0, "dur_min": 60.0, "dur_src": "清单估时", "start_ts": NOW - 2100, "end_ts": NOW - 780, "actual_min": 22.0,
         "artifact_dir": art_lost},
    ])
    d["groups"].append({"id": "colab_", "label": "colab_*", "color": "#378ADD", "auto": True, "done_when": None,
                        "status": "有失败", "total": 7, "done": 2, "failed": 1, "running": 3, "queued": 1,
                        "eta_ts": NOW + 4200, "ratios": []})
    d["alerts"].extend([
        {"key": "host_down:colab-l4-down:inst-l4-down", "to": "both",
         "msg": f"临时主机 Colab L4 离线（colab-l4-down）失联超时离线，中断任务：colab_lost_1；可在新实例挂载云盘后从 {art_lost} 续跑",
         "page": "临时主机 Colab L4 离线（colab-l4-down）失联超时离线，中断任务：colab_lost_1"},
        {"key": "ephemeral_dup:proj-a:colab_s1", "to": "agent",
         "msg": "任务 colab_s1 正在多台临时主机同时运行（Colab T4 #1、Colab T4 低余量），可能互写覆盖共享云盘产物"},
        {"key": "disk_low:colab-t4-02:/content/drive/MyDrive", "to": "agent",
         "msg": "临时主机 Colab T4 低余量（colab-t4-02）云盘 Google Drive（/content/drive/MyDrive）剩余仅 0.6 GiB（低于 1.0 GiB），请清理旧产物避免写盘失败"},
    ])
    return d


SCALE_PROJ = [f"proj-{c}" for c in "abcdefgh"]
SCALE_COLORS = ["#7F77DD", "#D85A30", "#1D9E75", "#378ADD", "#BA7517", "#D4537E", "#639922", "#0F9D9A"]


def _scale_runs(rnd, t_from: float, t_to: float, lo: float = 0.5, hi: float = 4.0) -> list[tuple[float, float, str]]:
    """一串首尾相接的任务（时长 lo–hi 小时、间隔 0–1 小时）：[(开始, 结束, 状态 done/failed/stop/run/plan)]，跑完的按 NOW 分。"""
    out, t = [], t_from + rnd.uniform(0, 2) * H
    while t < t_to:
        t1 = t + rnd.uniform(lo, hi) * H
        r = rnd.random()
        st = "run" if t <= NOW < t1 else "plan" if t > NOW else "failed" if r < .05 else "stop" if r < .08 else "done"
        out.append((t, t1, st))
        t = t1 + rnd.uniform(0, 1) * H
    return out


def overview_scale() -> dict:
    """时间线性能基准用（#650，离线预览 --kind scale）：40 台 × 8 卡、8 个项目，近 7 天到往后 1 天每张卡一串 0.5–4 小时的任务，
    每台另有两张卡叠一串并行的（分两道）：约 2.4 万条占用，24 小时窗口里约 3 千条。前两台沿用 normal 的 srv-a、srv-b（任务表对得上）。"""
    import random
    rnd = random.Random(650)
    d = overview()
    a = d["hosts"][0]
    hosts, occ = [], {}
    for i in range(40):
        h = d["hosts"][i] if i < 2 else {**copy.deepcopy(a), "id": f"srv-{i + 1:02d}", "label": f"srv-{i + 1:02d}（A100）", "lease_end": NOW + (1 + i % 9) * 86400}
        info = h["status"]["info"]
        info["gpus"] = [{"i": g, "uuid": f"GPU-{i:02d}-{g}", "name": "NVIDIA A100", "total": 81920.0, "used": 20000.0, "free": 61920.0, "util": 80.0} for g in range(8)]
        xs = []
        for g in range(8):
            for par in range(2 if g < 2 else 1):
                for t0, t1, st in _scale_runs(rnd, NOW - 7 * 86400, NOW + 86400):
                    p = SCALE_PROJ[rnd.randrange(len(SCALE_PROJ))]
                    xs.append({"p": p, "n": f"{p[-1]}_run_{len(xs)}", "lane": f"车道 {g + 1}", "t0": t0, "t1": t1, "g": [g] if par == 0 else [g, (g + 1) % 8], "st": st})
        hosts.append(h)
        occ[h["id"]] = xs
    d["hosts"], d["occ"] = hosts, occ
    d["colors"] = dict(zip(SCALE_PROJ, SCALE_COLORS))
    return d


def project_scale() -> dict:
    """项目页时间线性能基准用（#650，离线预览 --kind scale）：proj-a 在 srv-a、srv-b、srv-h 上 40 条车道，每条近 7 天到往后 1 天一串任务（约 1.8 千个）。"""
    import random
    rnd = random.Random(651)
    d = project()
    lane0, jobs, lanes = d["lanes"][0], [], []
    for i in range(40):
        lid, host = f"auto:s{i}/s{i}", ("srv-a", "srv-b", "srv-h")[i % 3]
        mine = []
        for t0, t1, st in _scale_runs(rnd, NOW - 7 * 86400, NOW + 86400, 1.0, 6.0):
            j = {"id": f"s{i}_j{len(mine)}", "est_min": round((t1 - t0) / 60), "lane": lid, "hold": False, "group": "alpha_", "dur_min": round((t1 - t0) / 60), "dur_src": "清单估时"}
            if st == "run":
                j.update(status="running", start_ts=t0, eta_ts=t1, elapsed_min=(NOW - t0) / 60, remaining_min=(t1 - NOW) / 60, eta_source="清单估时", speed=[])
            elif st == "plan":
                j.update(status="queued", plan_start_ts=t0, eta_ts=t1)
            else:
                j.update(status="failed" if st == "failed" else "done", start_ts=t0, end_ts=t1, actual_min=(t1 - t0) / 60)
            mine.append(j)
        jobs += mine
        un = sum(j["status"] in ("running", "queued") for j in mine)
        lanes.append({**copy.deepcopy(lane0), "id": lid, "label": f"车道 {i // 3 + 1}", "host": host, "root": f"/data/me/proj-a/s{i}", "queue": f"jobs/s{i}.txt",
                      "total": len(mine), "done": sum(j["status"] == "done" for j in mine), "failed": sum(j["status"] == "failed" for j in mine), "unfinished": un,
                      "eta_ts": max([j.get("eta_ts") or 0 for j in mine if j["status"] != "done"], default=0) or None, "fs_skew": None})
    d["jobs"], d["lanes"], d["attempts"] = jobs, lanes, []
    return d


def project_legacy_done() -> dict:
    """长期老项目性能基准（#1663）：100 个已完成计划项、5,000 个任务、20 条已跑完车道，默认全部收起。"""
    d = project()
    lane0 = d["lanes"][0]
    n_groups, per_group, n_lanes = 100, 50, 20
    gid = lambda k: f"leg_g{k:02d}_"  # noqa: E731
    jobs: list[dict] = []
    groups: list[dict] = []
    lane_counts = [0] * n_lanes
    for k in range(n_groups):
        rank = (k * 37) % n_groups
        # 前 95 组超过 1 天，后 5 组在近 1 天内；因总数 > COMPACT.groups 均收起，同时打乱编号与完成顺序
        g_end = NOW - (n_groups - rank) * 3600 * 6 if rank < 95 else NOW - (n_groups - rank) * 3600
        max_end = 0.0
        for m in range(per_group):
            li = (k * per_group + m) % n_lanes
            lane_counts[li] += 1
            # 组内最晚任务不固定在首尾，覆盖单次遍历求最大值
            off = ((m * 17) % per_group) * 120
            t1 = g_end - off
            if t1 > max_end:
                max_end = t1
            jobs.append({"id": f"{gid(k)}j{m:02d}", "est_min": 20.0, "status": "done", "start_ts": t1 - 1200, "end_ts": t1,
                         "actual_min": 20.0, "lane": f"auto:lg{li}/lg{li}", "hold": False, "group": gid(k), "dur_min": 20.0, "dur_src": "清单估时"})
        groups.append({"id": gid(k), "label": f"{gid(k)}*", "color": MANY_COLORS[k % len(MANY_COLORS)], "status": "完成", "auto": True,
                       "done_when": None, "total": per_group, "done": per_group, "failed": 0, "running": 0, "queued": 0, "ratios": [], "eta_ts": None})
    lanes = [{**copy.deepcopy(lane0), "id": f"auto:lg{i}/lg{i}", "label": f"车道 {i + 1}", "host": "srv-a" if i < 10 else "srv-b",
              "root": f"/data/me/proj-a/lg{i}", "queue": f"jobs/lg{i}.txt", "total": lane_counts[i], "done": lane_counts[i],
              "failed": 0, "unfinished": 0, "done_lane": True, "alive": False, "eta_ts": None, "fs_skew": None} for i in range(n_lanes)]
    d.update(lanes=lanes, jobs=jobs, groups=groups, attempts=[], alerts=[], markers=[], all_done_ts=None)
    return d


def project_dense_gaps() -> dict:
    """密集依赖与多空档合成基准（#1663）：12 条车道分布在 3 台主机，含多段长空档、跨车道依赖与失败尝试。"""
    d = project()
    lane0 = d["lanes"][0]
    hosts = ("srv-a", "srv-b", "srv-h")
    n_lanes, per_lane = 12, 20
    lid = lambda i: f"auto:dg{i}/dg{i}"  # noqa: E731
    jobs: list[dict] = []
    attempts: list[dict] = []
    groups = [
        {"id": f"dg_g{k}_", "label": f"dg_g{k}_*", "color": MANY_COLORS[k], "status": "运行中" if k < 2 else "完成",
         "auto": True, "done_when": None, "total": 0, "done": 0, "failed": 0, "running": 0, "queued": 0, "ratios": [], "eta_ts": None}
        for k in range(4)
    ]
    for i in range(n_lanes):
        hid = hosts[i % len(hosts)]
        cur = NOW - 36 * H
        for m in range(per_lane):
            dur_s = (18 + (i * 5 + m * 7) % 35) * 60
            t0, t1 = cur, cur + dur_s
            gid = groups[(i + m) % len(groups)]["id"]
            st = "done" if t1 <= NOW else "running" if t0 <= NOW else "queued"
            j = {"id": f"dg{i}_j{m:02d}", "est_min": round(dur_s / 60, 1), "status": st, "lane": lid(i), "host": hid,
                 "hold": False, "group": gid, "dur_min": round(dur_s / 60, 1), "dur_src": "清单估时"}
            deps = []
            if m > 0:
                deps.append([d["id"], f"dg{i}_j{m - 1:02d}"])
            if m % 2 == 1:
                deps.append([d["id"], f"dg{(i + 1) % n_lanes}_j{max(0, m - 1):02d}"])
            if deps:
                j["deps"] = deps
            if st == "done":
                j.update(start_ts=t0, end_ts=t1, actual_min=round(dur_s / 60, 1))
            elif st == "running":
                j.update(start_ts=t0, eta_ts=t1, elapsed_min=round((NOW - t0) / 60, 1), remaining_min=round((t1 - NOW) / 60, 1),
                         eta_source="清单估时", speed=[])
            else:
                j.update(plan_start_ts=t0, eta_ts=t1)
                if deps:
                    j["wait"] = deps
            jobs.append(j)
            grp = groups[(i + m) % len(groups)]
            grp["total"] += 1
            grp[st] += 1
            # 交替插入长空档（> GAP_S），覆盖事件解释与未解释空档两种路径
            cur = t1 + ((40 + (i + m) % 4 * 25) * 60 if m % 2 == 0 else 120)
        attempts.append({"lane": lid(i), "host": hid, "name": f"dg{i}_retry", "t0": NOW - 10 * H - i * 300, "t1": NOW - 10 * H - i * 300 + 240})
    lanes = []
    for i in range(n_lanes):
        mine = [j for j in jobs if j["lane"] == lid(i)]
        un = sum(j["status"] in ("running", "queued") for j in mine)
        lanes.append({**copy.deepcopy(lane0), "id": lid(i), "label": f"车道 {i + 1}", "host": hosts[i % len(hosts)],
                      "root": f"/data/me/proj-a/dg{i}", "queue": f"jobs/dg{i}.txt", "total": len(mine),
                      "done": sum(j["status"] == "done" for j in mine), "failed": 0, "unfinished": un,
                      "eta_ts": max([j.get("eta_ts") or 0 for j in mine if j["status"] != "done"], default=0) or None, "fs_skew": None})
    for g in groups:
        g["status"] = "运行中" if g["running"] else "排队中" if g["queued"] else "完成"
    d.update(lanes=lanes, jobs=jobs, groups=groups, attempts=attempts, alerts=[], markers=[], all_done_ts=max(j.get("eta_ts") or 0 for j in jobs))
    return d


def project_events_dense_gaps() -> dict:
    """与 project_dense_gaps 配套的合成事件：覆盖掉线、恢复、临时指令暂停与等待事件。"""
    evs: dict[str, list[dict]] = {}
    for idx, hid in enumerate(("srv-a", "srv-b", "srv-h")):
        base = NOW - (20 - idx * 4) * H
        evs[hid] = [
            {"t": base, "kind": "host_down", "msg": "合成掉线"},
            {"t": base + 3600, "kind": "host_up", "msg": "合成恢复"},
            {"t": NOW - (12 - idx) * H, "kind": "override", "act": "add", "okind": "pause", "target": None, "at": NOW - (12 - idx) * H, "until": NOW - (11 - idx) * H, "msg": "合成暂停"},
            {"t": NOW - (8 - idx) * H, "kind": "wait", "root": f"/data/me/proj-a/dg{idx}", "queue": f"jobs/dg{idx}.txt", "name": f"dg{idx}_j10", "why": "显存不够", "dt": [0, 300, 600]},
        ]
    return {"events": evs, "occ": {}, "colors": {}, "person_colors": {}}


def overview_profiles() -> dict:
    """离线预览所有 CAP_PROFILES 档案，按各自运行状态生成能力与标签。"""
    d = overview()
    hosts: list[dict] = []
    occ: dict[str, list[dict]] = {}
    for pname, prof in CP.CAP_PROFILES.items():
        raw_cfg = dict(prof.cfg, quiet_offline=pname == "personal_agent_mac")
        runtime = prof.runtime_status or {}
        rt_info = copy.deepcopy(runtime.get("info") or {})
        gpus_in = rt_info.get("gpus") or []
        gpus = []
        for idx, g in enumerate(gpus_in):
            is_mps = g.get("backend") == "mps"
            gpus.append({
                "i": g.get("i", idx),
                "uuid": g.get("uuid") or f"GPU-{pname}-{idx}",
                "name": g.get("name") or "GPU",
                "total": float(g.get("total", 24576.0)),
                "used": float(g.get("used", 4096.0)),
                "free": float(g.get("free", 20480.0)),
                "util": None if is_mps or g.get("util") is None else float(g["util"]),
                **({"backend": g["backend"]} if g.get("backend") else {}),
            })
        info = {
            **rt_info,
            "gpus": gpus,
            "nproc": rt_info.get("nproc", 16),
            "mem": {"limit": 64.0, "used": 12.0, "anon": 6.0, "src": "vm_stat" if rt_info.get("os") == "darwin" else "cgroup"},
            "cpu_quota": float(rt_info.get("nproc", 16)),
            "cpu_used": 2.4,
            "started": NOW - 86400,
            "press": {"thr": None, "psi": None, "nfs": None, "disk": None},
        }
        hid = raw_cfg["id"]
        if raw_cfg.get("ephemeral"):
            is_eph_agent = str(raw_cfg.get("transport") or raw_cfg.get("mode") or "").lower() == "agent"
            root = f"ephemeral/{hid}"
            st = {
                "t": NOW - 10, "pid": 5500 + len(hosts) if is_eph_agent else 0, "host": hid, "ephemeral": True,
                **({"standalone": True} if is_eph_agent else {}),
                "info": info, "gpu_procs": [], "overrides": [], "waiting": [], "external": [],
                "running": [], "queues": [{"root": root, "jobs": "jobs.txt" if is_eph_agent else "ephemeral", "project": "proj-a", "empty": True, "ephemeral": not is_eph_agent}],
                "plan": {"t": NOW - 10, "lanes": []},
                "gpu_busy": {g["uuid"]: {"now": 45.0, "m10": 40.0, "h1": 35.0, "cov": 1800} for g in gpus},
                "share": None, "disk": None, "storage": None, "keepalive": None, "kafight": None, "watchdogs": None, "throttle": None,
            }
            entry = {
                "id": hid, "label": raw_cfg.get("label") or hid, "ephemeral": True,
                **({"colab_pool": raw_cfg["colab_pool"]} if raw_cfg.get("colab_pool") else {}),
                **({"transport": "agent", "mode": "agent"} if is_eph_agent else {}),
                "project": raw_cfg.get("project") or "proj-a", "instance_id": f"inst-{hid}",
                "started_at": NOW - 3600, "ttl_end": NOW + 23 * 3600,
                "accel": raw_cfg.get("accel"), "spec": raw_cfg.get("spec") or raw_cfg.get("accel") or "L4",
                "cu_rate": raw_cfg.get("cu_rate"), "phase": "running",
                "released": False, "release_reason": None, "grace_until": None, "handover_until": None,
                "want_stop": False, "stop_by": None, "stop_at": None,
                "error": None, "status_error": None, "status": st, "log": [], "done": [],
                "lan_off": False, "auto": False, "platform": None, "borrow": None,
                "clock": int(NOW), "stopped": None, "age": 10.0, "worker_up": True,
                "storage": [{"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 11.2}],
                "health": {"state": "ok", "fails": 0, "since": None, "why": None},
                "series": _series(12, 64.0, len(gpus)),
                "busy": [{"i": g["i"], "now": 45.0, "m10": 40.0, "h1": 35.0, "cov": 1800, "d1": 35.0, "d1cov": 1800} for g in gpus],
            }
            _with_caps(entry)
        else:
            cfg = host_defaults(raw_cfg)
            pk, standalone = host_platform(cfg), is_standalone(cfg)
            is_ma = bool(cfg.get("member_auto"))
            st = {
                "t": NOW - 8, "pid": 5000 + len(hosts), "host": hid,
                **({"gpu_procs_ok": runtime["gpu_procs_ok"]} if "gpu_procs_ok" in runtime else {}),
                **({"standalone": True} if standalone else {}),
                "info": info, "gpu_procs": [], "overrides": [], "waiting": [], "external": [],
                "running": [], "queues": [], "plan": {"t": NOW - 8, "lanes": []},
                "gpu_busy": {g["uuid"]: {"now": 0.0 if g.get("backend") == "mps" else 45.0, "m10": 40.0, "h1": 35.0, "cov": 1800} for g in gpus},
                "room": {"ram": 48.0, "margin": 8.0, "gpus": {g["uuid"]: g["free"] for g in gpus}, "cpu": 12.0, "cpu_cap": info["nproc"]},
                "share": None, "disk": None, "storage": None, "keepalive": None, "kafight": None, "watchdogs": None, "throttle": None,
            }
            entry = {
                "id": hid, "label": cfg.get("label", hid), "transport": host_transport(cfg),
                "error": None, "status_error": None, "status": st, "log": [], "done": [],
                "lan_off": False, "worker_alive": True, "worker_slow": False, "auto": True,
                "member_auto": is_ma, "member_account": member_owner(cfg), "member_holder": cfg.get("member_holder"),
                "platform_kind": pk, "share": host_share(cfg), "standalone": standalone,
                "host_kind": host_kind(cfg), "quiet_offline": host_quiet_offline(cfg), "shared_count": len(host_shared_users(cfg)),
                "owner": cfg.get("owner"), "data_root": cfg.get("data_root"), "worker_home": cfg.get("worker_home"),
                "borrow": dict(cfg["borrow"]) if isinstance(cfg.get("borrow"), dict) else None,
                "lease_until": cfg.get("lease_until"), "lease_days": cfg.get("lease_days"),
                "lease_end": NOW + 5 * 86400 if (pk in ("scm", "other") or cfg.get("lease_days") or cfg.get("lease_until")) else None,
                "platform": {"job": cfg.get("platform_job")} if pk == "scm" and cfg.get("platform") else None,
                "clock": int(NOW), "stopped": None, "stopped_blocks": False, "age": 8.0, "worker_up": True,
                "health": {"state": "ok", "fails": 0, "since": None, "why": None},
                "series": _series(12, 64.0, len(gpus)),
                "busy": gpu_busy(st, _series(12, 64.0, len(gpus))),
            }
            if prof.pool_map:
                pdef = next(iter(prof.pool_map.values()))
                entry["pool_id"] = pdef["id"]
                entry["pool_label"] = prof.pool_label or pdef["label"]
                entry["pool_exclusive"] = bool(pdef.get("exclusive", True))
            _with_caps(entry, pool_map=prof.pool_map, pool_label=prof.pool_label, holder=prof.holder)
        hosts.append(entry)
        occ[hid] = [{"p": "proj-a", "n": f"{pname}_run_1", "lane": "车道 1", "t0": int(NOW - 1800), "t1": int(NOW + 1800), "g": [0], "st": "run"}]
    d["hosts"] = hosts
    d["occ"] = occ
    d["pool"] = {"pools": [{
        "id": "main", "host_id": "pool:main", "label": "公共池", "exclusive": True,
        "members": ["*"], "member_weights": {}, "shares": [],
        "online": 1, "total": 1, "gpus": 1, "free_gpus": 1, "running": 0, "queued": 0,
        "queue": {"lists": 0, "claims": {}, "backlog": 0},
        "hosts": [{"id": "srv-pool-1", "label": "srv-pool-1（A6000）", "online": True, "returned": False,
                   "drain": False, "deadline": False, "gpus": 1, "free_gpus": 1, "running": 0, "queued": 0, "lease_end": NOW + 5 * 86400}],
    }]}
    return d


def overview_multigpu() -> dict:
    """#889 PR3 多卡主机与模型并行任务离线预览快照（--kind multigpu）：
    完整覆盖 Issue #889 Comment #3 全部场景：
    1) 4 卡单容器主机 gpu4-a（异构 2×A100 + 2×L40）：1 个 gpus=2 显存不均衡模型并行任务（GPU 0 22G / GPU 1 14G）+ GPU 2 保活 + GPU 3 为他人 4 卡独占任务 excl_hold 留卡排空；
    2) 异构混池 pool:mix（1×4卡 gpu4-a + 2×1卡 gpu1-b/gpu1-c）：含 gpus=4 / gpus=2 / gpus=8(no_host) 排队；
       另含维护/离线边界池 pool:maint（4 卡机 drain + 2 卡机离线 + 1 卡机在线），覆盖 drain / offline 区分；
    3) 8 卡单容器主机 gpu8-d（pool:dense8）：含 1 个 gpus=4 模型并行任务 + 2 保活 + 2 空闲，验证 .pslots.c8 与微状态条不压字；
    4) 组内 4 卡混合保活服务器（1 忙 2 保活 1 空）与 2 卡借用受阻机（keep 每卡 vs 合计 + guest.stuck_gpus）。"""
    from labmon.pool import pool_gpu_stats
    from labmon.users import room_hold_summary
    from labmon.worker.queue import qslug

    d = overview()
    base_h = copy.deepcopy(d["hosts"][0])
    bob_slug = qslug("/data/bob/sec_repo", "jobs/bob_4gpu.txt")

    def _mk_mg_host(hid: str, label: str, gpus: list[dict], *, pool_id: str | None = None,
                    pool_label: str | None = None, pool_excl: bool = True, online: bool = True,
                    drain: bool = False, running: list[dict] | None = None, waiting: list[dict] | None = None,
                    gpu_procs: list[dict] | None = None, gpu_busy_map: dict | None = None,
                    room_extra: dict | None = None, pool_holds: list | None = None,
                    done: list[dict] | None = None, borrow: dict | None = None,
                    guest: dict | None = None) -> dict:
        h = copy.deepcopy(base_h)
        h["id"] = hid
        h["label"] = label
        h["error"] = None if online else "SSH 连接超时（主机维护或离线）"
        h["worker_up"] = online
        h["worker_alive"] = online
        h["health"] = {"state": "ok" if online else "down", "fails": 0 if online else 3, "since": None if online else NOW - 900, "why": h["error"]}
        h["lease_end"] = NOW + 6 * 86400
        h["borrow"] = borrow
        h["done"] = done or []
        if pool_id:
            h["pool_id"] = pool_id
            h["pool_label"] = pool_label or pool_id
            h["pool_exclusive"] = pool_excl
        else:
            h.pop("pool_id", None)
            h.pop("pool_label", None)
            h.pop("pool_exclusive", None)
        st = h["status"]
        st["host"] = hid
        st["t"] = NOW - 5
        st["info"]["gpus"] = gpus
        st["info"]["cpu_quota"] = 32.0 if len(gpus) >= 4 else 12.0
        st["info"]["nproc"] = 64 if len(gpus) >= 4 else 16
        st["info"]["cpu_used"] = 14.2 if running else 1.2
        st["info"]["mem"] = {"limit": 256.0 if len(gpus) >= 8 else 128.0 if len(gpus) >= 4 else 48.0,
                             "used": 74.0 if running else 8.5, "anon": 58.0 if running else 4.2, "src": "cgroup"}
        st["running"] = running or []
        st["external"] = []
        st["waiting"] = waiting or []
        st["gpu_procs"] = gpu_procs or []
        st["overrides"] = [{"kind": "drain", "until": NOW + 3600}] if drain else []
        st["queues"] = []
        st["plan"] = {"t": NOW - 5, "lanes": []}
        st["gpu_busy"] = gpu_busy_map or {
            g["uuid"]: {"now": g.get("util") or 0.0, "m10": g.get("util") or 0.0, "h1": g.get("util") or 0.0, "cov": 1800}
            for g in gpus
        }
        st["room"] = {
            "ram": 62.0, "margin": 8.0,
            "gpus": {g["uuid"]: g.get("free", max(0.0, g["total"] - g["used"])) for g in gpus},
            "cpu": 18.0, "cpu_cap": st["info"]["cpu_quota"],
            **(room_extra or {}),
        }
        if pool_holds:
            st["pool_holds"] = pool_holds
        else:
            st.pop("pool_holds", None)
        hs = room_hold_summary(st, {"proj-a", "proj-b"}, show_others=True)
        if hs:
            st["room"]["hold_summary"] = hs
        if guest:
            st["guest"] = guest
        else:
            st.pop("guest", None)
        h["series"] = _series(12, st["info"]["mem"]["limit"], len(gpus))
        h["busy"] = [
            {"i": g["i"], **st["gpu_busy"].get(g["uuid"], {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800})}
            for g in gpus
        ]
        pm_local = {pool_id: {"id": pool_id, "host_id": f"pool:{pool_id}", "label": pool_label or pool_id,
                              "hosts": [hid], "exclusive": pool_excl}} if pool_id else {}
        _with_caps(h, pool_map=pm_local, pool_label=pool_label)
        return h

    # 1. 4 卡异构单容器主机 gpu4-a：gpus=2 显存不均衡（22G/14G）+ GPU 2 保活 + GPU 3 为 4 卡独占任务 excl_hold 留卡排空
    g4a = [
        {"i": 0, "uuid": "GPU-4a-0", "name": "NVIDIA A100-SXM4-40GB", "total": 40960.0, "used": 22528.0, "free": 18432.0, "util": 91.0},
        {"i": 1, "uuid": "GPU-4a-1", "name": "NVIDIA A100-SXM4-40GB", "total": 40960.0, "used": 14336.0, "free": 26624.0, "util": 64.0},
        {"i": 2, "uuid": "GPU-4a-2", "name": "NVIDIA L40", "total": 46068.0, "used": 620.0, "free": 45448.0, "util": 0.0},
        {"i": 3, "uuid": "GPU-4a-3", "name": "NVIDIA L40", "total": 46068.0, "used": 120.0, "free": 45948.0, "util": 0.0},
    ]
    run_mp2 = {
        "kind": "queue", "src": "worker", "project": "proj-a", "link": "proj-a", "name": "mp2_unbal",
        "root": "/data/me/proj-a", "queue": "jobs/mix.txt", "cmd": "torchrun --nproc_per_node=2 train.py # gpus=2",
        "log": "logs/mp2_unbal.log", "pid": 4102, "t0": NOW - 2400, "gpus": ["GPU-4a-0", "GPU-4a-1"], "gpu_n": 2,
        "hold": False, "excl": "gpu", "est_min": 90, "t1": NOW + 3000,
        "est": {"ram": 32.0, "ram_src": "历史同类", "vram": 24.0, "src": "历史同类", "cpus": 8, "cpu_src": "提示值"},
        "acct": {"ram": 32.0, "vram": 49152.0, "cpu": 8.0},
        "prog": {"progress": [420, 1000], "rate_per_min": 11.2, "eta_ts": NOW + 3100, "eta_source": "进度速度"},
        "use": {
            "vram": 36864.0, "vram_peak": 38912.0, "vram_card_peak": 24576.0,
            "vram_by": {"GPU-4a-0": 22528.0, "GPU-4a-1": 14336.0},
            "ram": 28.4, "ram_peak": 31.2, "cores": 7.6, "cores_peak": 10.4, "nproc": 4, "with_gpu": [], "with_host": [],
        },
        "tail": ["step 420/1000 loss=1.42 gpu0=22.0G gpu1=14.0G"],
    }
    wait_4a = [
        {
            "kind": "queue", "project": "proj-b", "link": "proj-b", "name": "bob_mp4_excl",
            "root": "/data/bob/sec_repo", "queue": "jobs/bob_4gpu.txt", "shared": "mix",
            "gpu_n": 4, "excl": "gpu", "code": "xgpu_wait", "state": "excl",
            "why": "需要 4 张独占卡，正在为排空留卡等待 GPU-0/1 跑完",
            "since": NOW - 720, "start": NOW + 1800, "pos": {"n": 1, "barrier": True, "ratio": 0.4, "puse": 0.8, "use": 0.8, "w": 2.0},
        },
        {
            "kind": "queue", "project": "proj-a", "link": "proj-a", "name": "alice_mp2_wait",
            "root": "/data/me/proj-a", "queue": "jobs/mix.txt", "shared": "mix",
            "gpu_n": 2, "excl": "gpu", "code": "vram", "state": "vram",
            "why": "等待 2 张可用卡与显存",
            "since": NOW - 300, "start": NOW + 3200, "pos": {"n": 2, "barrier": False, "ratio": 1.2, "puse": 1.2, "use": 1.2, "w": 1.0},
        },
    ]
    h_gpu4a = _mk_mg_host(
        "gpu4-a", "gpu4-a（4卡异构）", g4a, pool_id="mix", pool_label="异构混池",
        running=[run_mp2], waiting=wait_4a,
        gpu_procs=[
            {"uuid": "GPU-4a-0", "pid": 4102, "hpid": 14102, "owner": "job", "project": "proj-a", "job": "mp2_unbal", "mb": 22528.0},
            {"uuid": "GPU-4a-1", "pid": 4103, "hpid": 14103, "owner": "job", "project": "proj-a", "job": "mp2_unbal", "mb": 14336.0},
            {"uuid": "GPU-4a-2", "pid": 9002, "hpid": 19002, "owner": "keepalive", "ka": True, "mb": 620.0},
        ],
        gpu_busy_map={
            "GPU-4a-0": {"now": 91.0, "m10": 89.0, "h1": 85.0, "cov": 1800},
            "GPU-4a-1": {"now": 64.0, "m10": 62.0, "h1": 60.0, "cov": 1800},
            "GPU-4a-2": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800, "ka": 96.0},
            "GPU-4a-3": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800},
        },
        room_extra={"holds": {f"{bob_slug}|bob_mp4_excl": {"cards": ["GPU-4a-3"], "until": int(NOW + 1800)}}},
        pool_holds=[["/data/bob/sec_repo/jobs/bob_4gpu.txt", "bob_mp4_excl"]],
        done=[{
            "project": "proj-a", "name": "done_mp4", "root": "/data/me/proj-a", "queue": "jobs/mix.txt",
            "t0": NOW - 6120, "t1": NOW - 3600, "min": 42, "rc": "0",
            "gpu": "NVIDIA A100-SXM4-40GB", "gpus": ["GPU-4a-0", "GPU-4a-1", "GPU-4a-2", "GPU-4a-3"],
            "excl": "gpu", "vram_peak": 86016.0, "vram_card_peak": 24576.0, "ram_peak": 52.0, "cores_mean": 12.4,
            "with_gpu": [], "with_host": [],
        }],
    )

    # 2. 异构混池另外 2 台 1 卡机：gpu1-b（忙碌）、gpu1-c（空闲）
    h_gpu1b = _mk_mg_host(
        "gpu1-b", "gpu1-b（单卡 4090）",
        [{"i": 0, "uuid": "GPU-1b-0", "name": "NVIDIA GeForce RTX 4090", "total": 24564.0, "used": 16384.0, "free": 8180.0, "util": 78.0}],
        pool_id="mix", pool_label="异构混池",
        running=[{
            "kind": "queue", "src": "worker", "project": "proj-b", "link": "proj-b", "name": "bob_single_eval",
            "root": "/data/bob/sec_repo", "queue": "jobs/bob_4gpu.txt", "pid": 5201, "t0": NOW - 900,
            "gpus": ["GPU-1b-0"], "gpu_n": 1, "hold": False, "excl": None, "est_min": 40, "t1": NOW + 1500,
            "use": {"vram": 16384.0, "vram_peak": 17408.0, "vram_card_peak": 17408.0, "ram": 14.0, "ram_peak": 16.0, "cores": 4.0, "nproc": 2},
        }],
        gpu_procs=[{"uuid": "GPU-1b-0", "pid": 5201, "hpid": 15201, "owner": "job", "project": "proj-b", "job": "bob_single_eval", "mb": 16384.0}],
    )
    h_gpu1c = _mk_mg_host(
        "gpu1-c", "gpu1-c（单卡 4090）",
        [{"i": 0, "uuid": "GPU-1c-0", "name": "NVIDIA GeForce RTX 4090", "total": 24564.0, "used": 400.0, "free": 24164.0, "util": 0.0}],
        pool_id="mix", pool_label="异构混池",
        gpu_procs=[{"uuid": "GPU-1c-0", "pid": 9100, "hpid": 19100, "owner": "keepalive", "ka": True, "mb": 400.0}],
        gpu_busy_map={"GPU-1c-0": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800, "ka": 92.0}},
    )

    # 3. 8 卡单容器主机 gpu8-d：gpus=4 模型并行任务占 0–3 + 卡 4–5 保活 + 卡 6–7 空闲
    g8d = [
        {"i": i, "uuid": f"GPU-8d-{i}", "name": "NVIDIA A100-SXM4-80GB", "total": 81920.0,
         "used": 18432.0 if i < 4 else 600.0 if i < 6 else 120.0,
         "free": 63488.0 if i < 4 else 81320.0 if i < 6 else 81800.0,
         "util": 86.0 if i < 4 else 0.0}
        for i in range(8)
    ]
    run_mp4 = {
        "kind": "queue", "src": "worker", "project": "proj-a", "link": "proj-a", "name": "mp4_train",
        "root": "/data/me/proj-a", "queue": "jobs/dense8.txt", "cmd": "torchrun --nproc_per_node=4 pretrain.py # gpus=4",
        "log": "logs/mp4_train.log", "pid": 6100, "t0": NOW - 3600,
        "gpus": [f"GPU-8d-{i}" for i in range(4)], "gpu_n": 4, "hold": False, "excl": "gpu", "est_min": 180, "t1": NOW + 7200,
        "est": {"ram": 64.0, "ram_src": "历史同类", "vram": 20.0, "src": "历史同类", "cpus": 16, "cpu_src": "提示值"},
        "acct": {"ram": 64.0, "vram": 81920.0, "cpu": 16.0},
        "prog": {"progress": [300, 900], "rate_per_min": 5.0, "eta_ts": NOW + 7200, "eta_source": "进度速度"},
        "use": {
            "vram": 73728.0, "vram_peak": 77824.0, "vram_card_peak": 19456.0,
            "vram_by": {f"GPU-8d-{i}": 18432.0 for i in range(4)},
            "ram": 58.0, "ram_peak": 62.0, "cores": 15.2, "cores_peak": 16.0, "nproc": 8, "with_gpu": [], "with_host": [],
        },
        "tail": ["step 300/900 loss=0.98 4xA100 balanced"],
    }
    h_gpu8d = _mk_mg_host(
        "gpu8-d", "gpu8-d（8卡 A100）", g8d, pool_id="dense8", pool_label="8卡训练池",
        running=[run_mp4],
        gpu_procs=[
            *[{"uuid": f"GPU-8d-{i}", "pid": 6100 + i, "hpid": 16100 + i, "owner": "job", "project": "proj-a", "job": "mp4_train", "mb": 18432.0} for i in range(4)],
            {"uuid": "GPU-8d-4", "pid": 9404, "hpid": 19404, "owner": "keepalive", "ka": True, "mb": 600.0},
            {"uuid": "GPU-8d-5", "pid": 9405, "hpid": 19405, "owner": "keepalive", "ka": True, "mb": 600.0},
        ],
        gpu_busy_map={
            **{f"GPU-8d-{i}": {"now": 86.0, "m10": 84.0, "h1": 82.0, "cov": 1800} for i in range(4)},
            "GPU-8d-4": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800, "ka": 95.0},
            "GPU-8d-5": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800, "ka": 94.0},
            "GPU-8d-6": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800},
            "GPU-8d-7": {"now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800},
        },
    )

    # 4. 维护/离线边界池（pool:maint）：1 台维护中 4 卡 + 1 台离线 2 卡 + 1 台在线 1 卡
    h_gpu4m = _mk_mg_host(
        "gpu4-m", "gpu4-m（4卡维护中）",
        [{"i": i, "uuid": f"GPU-4m-{i}", "name": "NVIDIA A100-SXM4-40GB", "total": 40960.0, "used": 100.0, "free": 40860.0, "util": 0.0} for i in range(4)],
        pool_id="maint", pool_label="维护边界池", drain=True,
    )
    h_gpu2off = _mk_mg_host(
        "gpu2-off", "gpu2-off（2卡离线）",
        [{"i": i, "uuid": f"GPU-2o-{i}", "name": "NVIDIA L40", "total": 46068.0, "used": 0.0, "free": 46068.0, "util": 0.0} for i in range(2)],
        pool_id="maint", pool_label="维护边界池", online=False,
    )
    h_gpu1m = _mk_mg_host(
        "gpu1-m", "gpu1-m（1卡在线）",
        [{"i": 0, "uuid": "GPU-1m-0", "name": "NVIDIA RTX 4090", "total": 24564.0, "used": 200.0, "free": 24364.0, "util": 0.0}],
        pool_id="maint", pool_label="维护边界池",
    )

    # 5. 2 卡借用主机（验证多卡 keepText 每卡 vs 合计 + guest.stuck_gpus 受阻卡号）
    h_brw2 = _mk_mg_host(
        "brw2-a", "brw2-a（借用 2卡）",
        [
            {"i": 0, "uuid": "GPU-brw-0", "name": "NVIDIA A100-SXM4-40GB", "total": 40960.0, "used": 14000.0, "free": 26960.0, "util": 42.0},
            {"i": 1, "uuid": "GPU-brw-1", "name": "NVIDIA A100-SXM4-40GB", "total": 40960.0, "used": 200.0, "free": 40760.0, "util": 0.0},
        ],
        borrow={"holder": "PERSON2", "by": "boss", "since": NOW - 7200, "until": NOW + 10800,
                "cutoff": NOW + 10800, "why": "约定归还", "for": ["proj-a"],
                "keep": {"vram": 8.0, "ram": 16.0, "cpu": 4, "hold": True},
                "other": {"vram": {"GPU-brw-0": 14000.0}, "ram": 8.0, "cpu": 2.0},
                "back": ["GPU 0 对方正在使用"]},
        guest={"back": ["GPU 0 对方正在使用"], "stuck_gpus": ["GPU-brw-0"], "stuck_since": NOW - 1500},
    )

    def _hv(eh: dict, free_g: int, drain: bool = False) -> dict:
        gs = eh["status"]["info"]["gpus"]
        online = bool(eh["worker_up"])
        return {
            "id": eh["id"], "label": eh["label"], "returned": False, "online": online, "down": not online,
            "drain": drain, "deadline": False, "lease_end": eh["lease_end"],
            "gpus": len(gs), "free_gpus": free_g if online else 0,
            "running": len(eh["status"]["running"]) if online else 0,
            "queued": len(eh["status"]["waiting"]) if online else 0,
            "until": NOW + 3000 if eh["status"]["running"] else None,
            "util": round(sum(g["util"] for g in gs) / len(gs), 1) if (online and gs) else None,
            "vram_used_mb": int(sum(g["used"] for g in gs)) if online else 0,
            "vram_total_mb": int(sum(g["total"] for g in gs)) if online else 0,
            "gpu_names": [g["name"] for g in gs],
        }

    hv_mix = [_hv(h_gpu4a, 1), _hv(h_gpu1b, 0), _hv(h_gpu1c, 1)]
    gs_mix = pool_gpu_stats(hv_mix)
    hv_maint = [_hv(h_gpu4m, 4, drain=True), _hv(h_gpu2off, 0), _hv(h_gpu1m, 1)]
    gs_maint = pool_gpu_stats(hv_maint)
    hv_dense8 = [_hv(h_gpu8d, 4)]
    gs_dense8 = pool_gpu_stats(hv_dense8)

    d["hosts"] = [h_gpu4a, h_gpu1b, h_gpu1c, h_gpu8d, h_gpu4m, h_gpu2off, h_gpu1m, h_brw2]
    # 对齐 proj-a 算力范围与车道到 multigpu 在线公共池主机，避免残留 srv-a 触发非本人项目私有机痕迹门控（#1131）
    d["projects"][0]["lanes"] = [{"host": "gpu4-a", "root": "/data/me/proj-a/q1", "queue": "jobs/mix.txt", "label": "异构混池", "unfinished": 2, "run": 1, "returned": None}]
    d["projects"][0]["compute"] = {"restricted": False, "configured": None, "static_hosts": ["gpu4-a"], "pools": ["mix", "dense8"], "pool_hosts": ["gpu4-a", "gpu8-d"], "borrowed_hosts": [], "hosts": ["gpu4-a", "gpu8-d"], "stale": []}
    # 管理员预览：在 sched.projects 中加入不在 D.projects 内的普通成员项目（带真实 totals 与 proj_meta），验证 #/pool 调度表展示（#1131）
    d["colors"]["proj-member"] = "#1D9E75"
    d["proj_meta"] = {
        "proj-a": {"title": "Alpha 实验", "person": "OWNER"},
        "proj-b": {"title": "Beta 实验", "person": "OWNER"},
        "proj-member": {"title": "Gamma 成员实验", "person": "PERSON3"},
    }
    d["sched"] = {
        **d["sched"],
        "use_sum": 31.6,
        "cuse_sum": 31.6,
        "contended": True,
        "projects": [
            {**d["sched"]["projects"][0], "totals_by_host": {"gpu4-a": d["sched"]["projects"][0]["totals"]}},
            {**d["sched"]["projects"][1], "totals_by_host": {"gpu1-b": d["sched"]["projects"][1]["totals"]}},
            {
                "id": "proj-member", "person": "PERSON3", "pk": "9c4d2a7e1f08", "puse": 9.5, "pw": 1, "w": 1, "use": 9.5,
                "cards": 1.0, "queued": 1, "waiting": 0, "wait_avg": 8.0, "wait_n": 2, "focus": None, "paused": None,
                "totals": {
                    "gpu_h": 96.8, "cpu_h": 420.0, "jobs": 16,
                    "gpu_since": int(NOW - 18 * 86400), "cpu_since": int(NOW - 12 * 86400),
                    "by_gpu": [{"gpu": "NVIDIA A100-SXM4-40GB", "gpu_h": 64.2}, {"gpu": "NVIDIA L40", "gpu_h": 32.6}],
                },
                "totals_by_host": {
                    "gpu4-a": {
                        "gpu_h": 96.8, "cpu_h": 420.0, "jobs": 16,
                        "gpu_since": int(NOW - 18 * 86400), "cpu_since": int(NOW - 12 * 86400),
                        "by_gpu": [{"gpu": "NVIDIA A100-SXM4-40GB", "gpu_h": 64.2}, {"gpu": "NVIDIA L40", "gpu_h": 32.6}],
                    },
                },
            },
        ],
    }
    d["occ"] = {
        "gpu4-a": [
            {"p": "proj-b", "n": "bob_warm_done", "lane": "异构混池", "t0": int(NOW - 5200), "t1": int(NOW - 3000), "g": [2], "st": "done"},
            {"p": "proj-a", "n": "alice_oom_fail", "lane": "异构混池", "t0": int(NOW - 2800), "t1": int(NOW - 1200), "g": [2], "st": "failed"},
            {"p": "proj-b", "n": "bob_preempt_stop", "lane": "异构混池", "t0": int(NOW - 3600), "t1": int(NOW - 1600), "g": [3], "st": "stop"},
            {"p": "proj-a", "n": "mp2_unbal", "lane": "异构混池", "t0": int(NOW - 2400), "t1": int(NOW + 3000), "g": [0, 1], "st": "run"},
            {"p": "proj-b", "n": "bob_mp4_excl", "lane": "异构混池", "t0": int(NOW + 3000), "t1": int(NOW + 6600), "g": [0, 1, 2, 3], "st": "plan"},
        ],
        "gpu1-b": [
            {"p": "proj-b", "n": "bob_base_done", "lane": "异构混池", "t0": int(NOW - 5400), "t1": int(NOW - 3400), "g": [0], "st": "done"},
            {"p": "proj-b", "n": "bob_nan_fail", "lane": "异构混池", "t0": int(NOW - 3000), "t1": int(NOW - 1400), "g": [0], "st": "failed"},
            {"p": "proj-b", "n": "bob_single_eval", "lane": "异构混池", "t0": int(NOW - 900), "t1": int(NOW + 1500), "g": [0], "st": "run"},
        ],
        "gpu1-c": [],
        "gpu8-d": [{"p": "proj-a", "n": "mp4_train", "lane": "8卡训练池", "t0": int(NOW - 3600), "t1": int(NOW + 7200), "g": [0, 1, 2, 3], "st": "run"}],
        "gpu4-m": [], "gpu2-off": [], "gpu1-m": [], "brw2-a": [],
    }
    d["pool"] = {"pools": [
        {
            "id": "mix", "host_id": "pool:mix", "label": "异构混池", "exclusive": True,
            "members": ["amy", "bob", "carol", "dave", "erin"], "member_weights": {"amy": 2},
            "shares": [
                {"user": "amy", "name": "OWNER", "weight": 2, "pct": 33.3, "admin": False},
                {"user": "bob", "name": "PERSON3", "weight": 1, "pct": 16.7, "admin": False},
                {"user": "carol", "name": "PERSON4", "weight": 1, "pct": 16.7, "admin": False},
                {"user": "dave", "name": "PERSON5", "weight": 1, "pct": 16.7, "admin": False},
                {"user": "erin", "name": "PERSON6", "weight": 1, "pct": 16.7, "admin": False},
            ],
            "active_w": 4.0, "total_w": 6.0, "contended": True, "crank_n": 3, "hl_h": 24.0,
            "user_stats": [
                {"user": "amy", "name": "OWNER", "gpus": 2.0, "running": 1, "queued": 2, "weight": 2, "deserved": 2.0, "active": True, "admin": False, "puse": 12.0, "crank": 1},
                {"user": "bob", "name": "PERSON3", "gpus": 1.0, "running": 1, "queued": 1, "weight": 1, "deserved": 1.0, "active": True, "admin": False, "puse": 8.4, "crank": 2},
                {"user": "carol", "name": "PERSON4", "gpus": 1.0, "running": 1, "queued": 0, "weight": 1, "deserved": 1.0, "active": True, "admin": False, "puse": 11.2, "crank": 3},
                {"user": "dave", "name": "PERSON5", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 1.0, "active": False, "admin": False, "puse": 0.0, "crank": None},
                {"user": "erin", "name": "PERSON6", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 1.0, "active": False, "admin": False, "puse": 0.0, "crank": None},
            ],
            "hosts": hv_mix, "online": 3, "total": 3, "gpus": 6, "free_gpus": 2,
            "sched_free_gpus": gs_mix["sched_free_gpus"],
            "max_free_gpus": gs_mix["max_free_gpus"], "gpu_specs": gs_mix["gpu_specs"],
            "gpu_models": [{"name": "NVIDIA RTX A6000", "total_mb": 49140, "count": 4}, {"name": "NVIDIA GeForce RTX 4090", "total_mb": 24564, "count": 2}],
            "max_card_free_mb": 34816, "shareable_cards": 2, "shareable_max_free_mb": 24576,
            "next_free_ts": None, "drain_ts": int(NOW + 8 * H), "drain_prep": False,
            "util_24h": 68.4, "util_24h_cov": 86400,
            "running": 2, "queued": 3,
            "queue": {
                "lists": 2, "claims": {"gpu4-a": 1, "gpu1-b": 1}, "backlog": 3, "queued_total": 3,
                "items": [
                    {
                        "kind": "queue", "project": "proj-b", "link": "proj-b", "name": "bob_mp4_excl",
                        "root": "/data/bob/sec_repo", "queue": "jobs/bob_4gpu.txt",
                        "host": None, "est_host": "gpu4-a", "shared": "mix", "backlog": False,
                        "gpu_n": 4, "excl": "gpu", "state": "excl", "why": "需要 4 张独占卡，正在为排空留卡等待",
                        "since": NOW - 720, "start": NOW + 1800, "pos": {"n": 1, "barrier": True, "ratio": 0.4, "puse": 0.8, "use": 0.8, "w": 2.0}, "pool_rank": 1,
                    },
                    {
                        "kind": "queue", "project": "proj-a", "link": "proj-a", "name": "alice_mp2_wait",
                        "root": "/data/me/proj-a", "queue": "jobs/mix.txt",
                        "host": None, "est_host": "gpu4-a", "shared": "mix", "backlog": False,
                        "gpu_n": 2, "excl": "gpu", "state": "vram", "why": "等待 2 张可用卡与显存",
                        "since": NOW - 300, "start": NOW + 3200, "pos": {"n": 2, "barrier": False, "ratio": 1.2, "puse": 1.2, "use": 1.2, "w": 1.0}, "pool_rank": 2,
                    },
                    {
                        "kind": "queue", "project": "proj-a", "link": "proj-a", "name": "alice_need8",
                        "root": "/data/me/proj-a", "queue": "jobs/mix.txt",
                        "host": None, "est_host": None, "shared": "mix", "backlog": False,
                        "gpu_n": 8, "excl": "gpu", "state": "nofit", "nofit_reason": "no_host",
                        "why": "全池无匹配卡数主机（需 8 卡，池内单机最多 4 卡）",
                        "since": NOW - 120, "start": None, "pos": None, "pool_rank": None,
                    },
                ],
            },
        },
        {
            "id": "maint", "host_id": "pool:maint", "label": "维护边界池", "exclusive": True,
            "members": ["amy"], "member_weights": {}, "shares": [{"user": "amy", "name": "OWNER", "weight": 1, "pct": 100.0, "admin": False}],
            "active_w": 1.0, "total_w": 1.0, "contended": False,
            "user_stats": [{"user": "amy", "name": "OWNER", "gpus": 0.0, "running": 0, "queued": 2, "weight": 1, "deserved": 5.0, "admin": False}],
            "hosts": hv_maint, "online": 2, "total": 3, "gpus": 5, "free_gpus": 5,
            "sched_free_gpus": gs_maint["sched_free_gpus"],
            "max_free_gpus": gs_maint["max_free_gpus"], "gpu_specs": gs_maint["gpu_specs"],
            "running": 0, "queued": 2,
            "queue": {
                "lists": 1, "claims": {}, "backlog": 2, "queued_total": 2,
                "items": [
                    {
                        "kind": "queue", "project": "proj-a", "link": "proj-a", "name": "alice_wait_drain4",
                        "root": "/data/me/proj-a", "queue": "jobs/maint.txt",
                        "host": None, "est_host": None, "shared": "maint", "backlog": False,
                        "gpu_n": 4, "excl": "gpu", "state": "nofit", "nofit_reason": "drain",
                        "why": "匹配规格（需 4 卡）的主机当前处于维护/排空（drain），恢复放行后自动认领",
                        "since": NOW - 600, "start": None, "pos": None, "pool_rank": None,
                    },
                    {
                        "kind": "queue", "project": "proj-a", "link": "proj-a", "name": "alice_wait_off2",
                        "root": "/data/me/proj-a", "queue": "jobs/maint.txt",
                        "host": None, "est_host": None, "shared": "maint", "backlog": False,
                        "gpu_n": 2, "excl": "gpu", "state": "nofit", "nofit_reason": "offline",
                        "why": "匹配规格（需 2 卡）的主机当前离线，恢复上线后自动认领",
                        "since": NOW - 480, "start": None, "pos": None, "pool_rank": None,
                    },
                ],
            },
        },
        {
            "id": "dense8", "host_id": "pool:dense8", "label": "8卡训练池", "exclusive": False,
            "members": ["amy", "bob"], "member_weights": {},
            "shares": [
                {"user": "amy", "name": "OWNER", "weight": 1, "pct": 50.0, "admin": False},
                {"user": "bob", "name": "PERSON3", "weight": 1, "pct": 50.0, "admin": False},
            ],
            "active_w": 1.0, "total_w": 2.0, "contended": False, "crank_n": 0, "hl_h": 24.0,
            "user_stats": [
                {"user": "amy", "name": "OWNER", "gpus": 4.0, "running": 1, "queued": 0, "weight": 1, "deserved": 4.0, "admin": False, "puse": 0.0, "crank": None},
                {"user": "bob", "name": "PERSON3", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 4.0, "admin": False, "puse": 0.0, "crank": None},
            ],
            "hosts": hv_dense8, "online": 1, "total": 1, "gpus": 8, "free_gpus": 4,
            "sched_free_gpus": gs_dense8["sched_free_gpus"],
            "max_free_gpus": gs_dense8["max_free_gpus"], "gpu_specs": gs_dense8["gpu_specs"],
            "gpu_models": [{"name": "NVIDIA A100-SXM4-80GB", "total_mb": 81920, "count": 8}],
            "max_card_free_mb": 81920, "shareable_cards": 0, "shareable_max_free_mb": None,
            "next_free_ts": None, "drain_ts": None, "drain_prep": False,
            "util_24h": 54.0, "util_24h_cov": 86400,
            "running": 1, "queued": 0,
            "queue": {"lists": 1, "claims": {"gpu8-d": 1}, "backlog": 0, "queued_total": 0, "items": []},
        },
    ]}
    # 组内页增加 4 卡混合保活服务器（1 忙 2 保活 1 空）与 2 卡借用受阻机
    if isinstance(d.get("fleet"), dict) and isinstance(d["fleet"].get("servers"), list):
        base_srv = copy.deepcopy(d["fleet"]["servers"][0])
        srv_mix4 = copy.deepcopy(base_srv)
        srv_mix4.update(id="fleet-4mix", label="OWNER-4卡混态", holder="OWNER", state="job", mine=False, borrow=None)
        srv_mix4["sample"] = {
            **srv_mix4["sample"], "state": "job", "util": 40.0, "util_real": 21.0,
            "vram": 19200.0, "vram_real": 18000.0, "vram_ka": 1200.0, "vram_total": 163840.0,
            "gpus": [
                {"i": 0, "uuid": "FG-0", "name": "NVIDIA A100", "used": 18000.0, "total": 40960.0, "util": 84.0},
                {"i": 1, "uuid": "FG-1", "name": "NVIDIA A100", "used": 600.0, "total": 40960.0, "util": 38.0, "ka": True},
                {"i": 2, "uuid": "FG-2", "name": "NVIDIA A100", "used": 600.0, "total": 40960.0, "util": 38.0, "ka": True},
                {"i": 3, "uuid": "FG-3", "name": "NVIDIA A100", "used": 0.0, "total": 40960.0, "util": 0.0},
            ],
        }
        srv_brw2 = copy.deepcopy(base_srv)
        srv_brw2.update(id="brw2-a", label="PERSON2-2卡借用", holder="PERSON2", state="job", mine=False,
                        borrow={"holder": "PERSON2", "by": "boss", "since": NOW - 7200, "until": NOW + 10800, "returned": None})
        srv_brw2["sample"] = {
            **srv_brw2["sample"], "state": "job", "vram_total": 81920.0,
            "gpus": [
                {"i": 0, "uuid": "GPU-brw-0", "name": "NVIDIA A100-SXM4-40GB", "used": 14000.0, "total": 40960.0, "util": 42.0},
                {"i": 1, "uuid": "GPU-brw-1", "name": "NVIDIA A100-SXM4-40GB", "used": 200.0, "total": 40960.0, "util": 0.0},
            ],
        }
        d["fleet"]["servers"] = [srv_mix4, srv_brw2]
    return d


def overview_multigpu_user() -> dict:
    """#889 PR3 普通用户视角的多卡快照（经真实 users.view + pool.summary 产出，用于断言隐私脱敏）。"""

    d = overview_multigpu()
    pm = {
        p["id"]: {
            "id": p["id"], "host_id": p["host_id"], "label": p["label"],
            "hosts": [h["id"] for h in p["hosts"]],
            "active_hosts": [h["id"] for h in p["hosts"] if not h.get("returned")],
            "members": list(p["members"]), "member_weights": dict(p.get("member_weights") or {}),
            "exclusive": bool(p["exclusive"]), "worker_home": "/root/data1/labmon",
        }
        for p in d["pool"]["pools"]
    }
    amy = Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
    all_hids = {h["id"] for h in d["hosts"] if h["id"] != "brw2-a"}
    acc = Access(frozenset({"proj-a", "proj-old"}), all_hids, all_hids)
    return _pool_member_view(amy, d, acc, pm)


def project_multigpu() -> dict:
    """#889 PR3 多卡项目页快照（--kind multigpu）：含 4 卡异构机 + 8 卡 A100 主机、显存不均衡 2 卡运行任务、
    4 卡模型并行运行任务、4 卡已完成峰值任务、非零起始卡号历史映射回归与混池排队。"""
    d = project()
    d["title"] = "多卡并行实验"
    h4 = {
        "id": "gpu4-a", "label": "gpu4-a（4卡异构）", "ok": True, "stale": False, "last_ok": NOW - 5,
        "pool_label": "异构混池", "pool_exclusive": True, "lease_end": NOW + 6 * 86400,
        "gpus": [
            {"index": 0, "name": "NVIDIA A100-SXM4-40GB", "util": 91, "mem_used": 22528, "mem_total": 40960, "temp": 71, "power": 245, "power_limit": 400},
            {"index": 1, "name": "NVIDIA A100-SXM4-40GB", "util": 64, "mem_used": 14336, "mem_total": 40960, "temp": 63, "power": 182, "power_limit": 400},
            {"index": 2, "name": "NVIDIA L40", "util": 0, "mem_used": 620, "mem_total": 46068, "temp": 41, "power": 58, "power_limit": 300},
            {"index": 3, "name": "NVIDIA L40", "util": 0, "mem_used": 120, "mem_total": 46068, "temp": 38, "power": 42, "power_limit": 300},
        ],
        "busy": [
            {"i": 0, "now": 91.0, "m10": 89.0, "h1": 85.0, "cov": 1800},
            {"i": 1, "now": 64.0, "m10": 62.0, "h1": 60.0, "cov": 1800},
            {"i": 2, "now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800, "ka": 96.0},
            {"i": 3, "now": 0.0, "m10": 0.0, "h1": 0.0, "cov": 1800},
        ],
        "gpu_procs": [], "cgroup": {"cpu_quota": 32, "mem_rss": 28 * 1024**3, "mem_used": 40 * 1024**3, "mem_limit": 128 * 1024**3},
        "cpu": {"pct": 44.0, "cores": 14.1, "quota": 32.0}, "mounts": [{"path": "/root/data1", "label": "共享盘", "total_gb": 2000.0, "avail_gb": 820.5, "used_pct": 59.0, "min_gb": 50.0}],
        "checks": [],
    }
    h8 = {
        "id": "gpu8-d", "label": "gpu8-d（8卡 A100）", "ok": True, "stale": False, "last_ok": NOW - 5,
        "pool_label": "8卡训练池", "pool_exclusive": False, "lease_end": NOW + 8 * 86400,
        "gpus": [
            {"index": i, "name": "NVIDIA A100-SXM4-80GB", "util": 86 if i < 4 else 0,
             "mem_used": 18432 if i < 4 else 600 if i < 6 else 120, "mem_total": 81920,
             "temp": 62 + i * 2, "power": 230 + i * 5 if i < 4 else 65, "power_limit": 400}
            for i in range(8)
        ],
        "busy": [
            {"i": i, "now": 86.0 if i < 4 else 0.0, "m10": 84.0 if i < 4 else 0.0, "h1": 82.0 if i < 4 else 0.0, "cov": 1800,
             **({"ka": 95.0} if 4 <= i < 6 else {})}
            for i in range(8)
        ],
        "gpu_procs": [], "cgroup": {"cpu_quota": 64, "mem_rss": 58 * 1024**3, "mem_used": 76 * 1024**3, "mem_limit": 256 * 1024**3},
        "cpu": {"pct": 24.0, "cores": 15.2, "quota": 64.0}, "mounts": [], "checks": [],
    }
    h_pool = {"id": "pool:mix", "label": "异构混池", "pool": True, "ok": True, "stale": False, "gpus": [], "mounts": [], "checks": []}
    d["hosts"] = [h_pool, h4, h8]
    d["history"] = [
        {"t": NOW - 1800 + k * 300, "host": "gpu4-a", "ok": True, "busy": [88.0, 62.0, 0.0, 0.0], "util": [90, 64, 0, 0], "mem": [22000, 14000, 600, 120], "cpu_pct": 44.0, "ram": 28 * 1024**3, "disk": {"/root/data1": 820.5}}
        for k in range(6)
    ] + [
        {"t": NOW - 1800 + k * 300, "host": "gpu8-d", "ok": True, "busy": [84.0, 84.0, 84.0, 84.0, 0.0, 0.0, 0.0, 0.0], "util": [86, 86, 86, 86, 0, 0, 0, 0], "mem": [18432] * 4 + [600, 600, 120, 120], "cpu_pct": 24.0, "ram": 58 * 1024**3}
        for k in range(6)
    ]
    d["lanes"] = [
        {"id": "pool:mix/jobs/mix.txt", "label": "异构混池队列", "host": "pool:mix", "type": "gpu_queue", "pool": True, "shared": "mix",
         "stale": False, "alive": False, "managed": True, "par": 2, "root": "/data/me/proj-a", "queue": "jobs/mix.txt",
         "total": 3, "done": 1, "failed": 0, "unfinished": 2, "eta_ts": NOW + 6800, "consumers": ["gpu4-a"]},
        {"id": "gpu8-d/jobs/dense8.txt", "label": "8卡训练队列", "host": "gpu8-d", "type": "gpu_queue",
         "stale": False, "alive": True, "managed": True, "par": 2, "root": "/data/me/proj-a", "queue": "jobs/dense8.txt",
         "total": 4, "done": 1, "failed": 2, "unfinished": 1, "eta_ts": NOW + 7200},
    ]
    d["jobs"] = [
        {
            "id": "done_mp4", "lane": "pool:mix/jobs/mix.txt", "host": "gpu4-a", "status": "done", "hold": False, "group": "mp_",
            "start_ts": NOW - 6120, "end_ts": NOW - 3600, "est_min": 45, "dur_min": 45, "dur_src": "清单估时", "actual_min": 42.0,
            "gpu_n": 4, "vram_peak": 86016.0, "vram_card_peak": 24576.0,
        },
        {
            "id": "mp2_unbal", "lane": "pool:mix/jobs/mix.txt", "host": "gpu4-a", "status": "running", "hold": False, "group": "mp_",
            "start_ts": NOW - 2400, "eta_ts": NOW + 3100, "est_min": 90, "dur_min": 91.6, "dur_src": "进度速度",
            "elapsed_min": 40.0, "remaining_min": 51.6, "eta_source": "进度速度", "progress": [420, 1000], "rate_per_min": 11.2,
            "speed": [[NOW - 1200, 10.8], [NOW - 600, 11.0], [NOW - 60, 11.2]],
            "gpus": [0, 1], "gpu_n": 2, "vram": 36864.0, "vram_peak": 38912.0, "vram_card_peak": 24576.0,
            "vram_by": {"0": 22528.0, "1": 14336.0},
            "last_line": "step 420/1000 loss=1.42 gpu0=22.0G gpu1=14.0G",
        },
        {
            "id": "alice_mp4_q", "lane": "pool:mix/jobs/mix.txt", "status": "queued", "hold": False, "group": "mp_",
            "plan_start_ts": NOW + 3200, "eta_ts": NOW + 6800, "est_min": 60, "dur_min": 60, "dur_src": "清单估时",
            "gpu_n": 4,
        },
        {
            "id": "mp4_train", "lane": "gpu8-d/jobs/dense8.txt", "host": "gpu8-d", "status": "running", "hold": False, "group": "mp_",
            "start_ts": NOW - 3600, "eta_ts": NOW + 7200, "est_min": 180, "dur_min": 180, "dur_src": "进度速度",
            "elapsed_min": 60.0, "remaining_min": 120.0, "eta_source": "进度速度", "progress": [300, 900], "rate_per_min": 5.0,
            "speed": [[NOW - 1800, 4.9], [NOW - 600, 5.1], [NOW - 60, 5.0]],
            "gpus": [0, 1, 2, 3], "gpu_n": 4, "vram": 73728.0, "vram_peak": 77824.0, "vram_card_peak": 19456.0,
            "vram_by": {"0": 18432.0, "1": 18432.0, "2": 18432.0, "3": 18432.0},
            "last_line": "step 300/900 loss=0.98 4xA100",
        },
        {
            "id": "abl_ok_s0", "lane": "gpu8-d/jobs/dense8.txt", "host": "gpu8-d", "status": "done", "hold": False, "group": "abl_",
            "start_ts": NOW - 7200, "end_ts": NOW - 5200, "est_min": 35, "dur_min": 35, "dur_src": "清单估时", "actual_min": 33.3,
            "gpu_n": 2,
        },
        {
            "id": "abl_oom_s1", "lane": "gpu8-d/jobs/dense8.txt", "host": "gpu8-d", "status": "failed", "hold": False, "group": "abl_",
            "start_ts": NOW - 5000, "end_ts": NOW - 3400, "est_min": 30, "dur_min": 30, "dur_src": "清单估时", "actual_min": 26.7,
            "gpu_n": 2, "last_line": "CUDA out of memory",
        },
        {
            "id": "abl_kill_s2", "lane": "gpu8-d/jobs/dense8.txt", "host": "gpu8-d", "status": "failed", "killed": 137, "hold": False, "group": "abl_",
            "start_ts": NOW - 3200, "end_ts": NOW - 1800, "est_min": 30, "dur_min": 30, "dur_src": "清单估时", "actual_min": 23.3,
            "gpu_n": 2, "last_line": "Terminated by signal 137",
        },
    ]
    d["groups"] = [
        {"id": "mp_", "label": "模型并行", "color": "#2f6fdd", "auto": False, "done_when": None,
         "status": "运行中", "total": 4, "done": 1, "failed": 0, "running": 2, "queued": 1,
         "eta_ts": NOW + 7200, "ratios": []},
        {"id": "abl_", "label": "红系消融", "color": "#D85A30", "auto": False, "done_when": None,
         "status": "有失败", "total": 3, "done": 1, "failed": 2, "running": 0, "queued": 0,
         "eta_ts": None, "ratios": []},
    ]
    d["all_done_ts"] = NOW + 7200
    d["attempts"] = []
    d["alerts"] = []
    d["totals"] = {
        "gpu_h": 218.6, "cpu_h": 940.5, "jobs": 31,
        "gpu_since": int(NOW - 30 * 86400), "cpu_since": int(NOW - 21 * 86400),
        "by_gpu": [
            {"gpu": "NVIDIA A100-SXM4-80GB", "gpu_h": 124.0},
            {"gpu": "NVIDIA A100-SXM4-40GB", "gpu_h": 62.4},
            {"gpu": "NVIDIA L40", "gpu_h": 32.2},
        ],
    }
    return d


def overview_pool_timeline() -> dict:
    """#1081：总览时间线共享清单未来排队块（物理行 pool_plan + 池待领泳道）、多机共享清单去重计数与 stuck 提示（管理员视角）。"""
    d = copy.deepcopy(overview_shared())
    for proj in d["projects"]:
        if proj.get("id") == "proj-a":
            proj["owner"] = "boss"
    d["hosts"][0]["pool_id"] = "shared"
    d["hosts"][0]["pool_label"] = "共有池"
    d["hosts"][0]["status"]["queues"] = []
    d["hosts"][1]["status"]["queues"] = []
    sl = [{"pool": "shared", "project": "proj-a", "root": "/data/me/proj-a/ps", "jobs": "jobs/s.txt", "empty": False},
          {"pool": "shared", "project": "proj-b", "root": "/data/other/proj-b/ps", "jobs": "jobs/s.txt", "empty": False}]
    d["hosts"][0]["status"]["shared_lists"] = copy.deepcopy(sl)
    d["hosts"][1]["status"]["shared_lists"] = copy.deepcopy(sl)
    d["hosts"][0]["status"].setdefault("plan", {})["lanes"] = [
        {"kind": "queue", "project": "proj-a", "root": "/data/me/proj-a/ps", "queue": "jobs/s.txt",
         "shared": "shared", "jobs": [], "stuck": "缺少估时", "stuck_dep": None},
    ]
    for p in d["pool"]["pools"]:
        p["queue"]["lists"] = 2
        p["queue"]["items"].append(
            {"kind": "queue", "project": "proj-b", "name": "pool_stuck_s3", "root": "/data/other/proj-b/ps", "queue": "jobs/s.txt",
             "host": None, "est_host": None, "shared": p["id"], "backlog": True, "gpu_n": 1, "excl": None,
             "state": "dep", "why": "等待前置依赖", "since": None, "start": None, "stuck": "等待依赖任务", "pool_rank": 3},
        )
    d["occ"]["srv-a"] = list(d["occ"].get("srv-a") or []) + [
        {"p": "proj-a", "n": "pool_host_plan", "lane": "共享队列", "t0": NOW + 30 * 60, "t1": NOW + 90 * 60,
         "g": [0], "st": "plan", "pool_plan": True},
    ]
    d["occ"]["pool"] = [
        {"p": "proj-a", "n": "pool_wait_2g", "lane": "共享队列", "t0": NOW + 40 * 60, "t1": NOW + 130 * 60,
         "g": [], "st": "plan", "pool_plan": True, "gpu_n": 2},
        {"p": "proj-b", "n": "pool_wait_cpu", "lane": None, "t0": NOW + 50 * 60, "t1": NOW + 110 * 60,
         "g": [], "st": "plan", "pool_plan": True, "gpu_n": 0},
        {"p": "proj-a", "n": "pool_wait_unk", "lane": None, "t0": NOW + 60 * 60, "t1": NOW + 140 * 60,
         "g": [], "st": "plan", "pool_plan": True},
    ]
    return d


def overview_pool_timeline_user() -> dict:
    """#1081：普通用户视角的总览共享清单时间线（他人池预计匿名斜纹、shared_lists 仅本人但队列数取池级去重、他人 stuck 零泄露）。"""
    d = copy.deepcopy(overview_pool_timeline())
    for proj in d["projects"]:
        if proj.get("id") == "proj-a":
            proj["owner"] = "amy"
    d["hosts"][0]["status"]["shared_lists"] = []
    d["hosts"][1]["status"]["shared_lists"] = []
    d["pool"]["pools"][0]["queue"]["items"] = [
        d["pool"]["pools"][0]["queue"]["items"][0],
        {"kind": "queue", "project": None, "name": None, "other": True, "shared": "shared", "backlog": True,
         "gpu_n": 2, "state": "backlog", "why": "排队中", "start": None, "stuck": "SECRET_OTHER_STUCK", "pool_rank": 2},
    ]
    d["occ"]["srv-a"] = list(d["occ"].get("srv-a") or []) + [
        {"p": None, "n": "他人占用", "lane": None, "t0": NOW + 50 * 60, "t1": NOW + 120 * 60,
         "g": [1], "st": "plan", "pool_plan": True, "other": True},
    ]
    d["occ"]["pool"] = [
        {"p": "proj-a", "n": "pool_wait_2g", "lane": "共享队列", "t0": NOW + 40 * 60, "t1": NOW + 130 * 60,
         "g": [], "st": "plan", "pool_plan": True, "gpu_n": 2},
        {"p": None, "n": "他人占用", "lane": None, "t0": NOW + 50 * 60, "t1": NOW + 120 * 60,
         "g": [], "st": "plan", "pool_plan": True, "gpu_n": 2, "other": True},
    ]
    # 普通用户快照保持严格脱敏：仅留本人项目，不携带他人项目或姓名
    d["sched"]["projects"] = [p for p in d["sched"]["projects"] if p["id"] == "proj-a"]
    d["proj_meta"] = {"proj-a": d.get("proj_meta", {}).get("proj-a", {"title": "Alpha 实验", "person": "OWNER"})}
    return d


def overview_pool_backlog() -> dict:
    """#1253：大积压共有算力池合成场景（260+ 多成员短任务 + 排位靠前的 4 卡独占晚开跑任务，覆盖 0~30h 推演视界，零真实隐私）。"""
    from labmon import overview as OV
    from labmon import pool as PO
    from tests import fixtures

    d = copy.deepcopy(overview_pool_timeline())
    # 确保两台池成员机各具 4 张 GPU，便于展示 4 卡独占与多成员短任务混跑
    for hid in ("srv-a", "srv-b"):
        he = next((h for h in d["hosts"] if h.get("id") == hid), None)
        if not he:
            continue
        he["pool_id"] = "shared"
        he["pool_label"] = "共有池"
        he["worker_up"] = True
        he["error"] = None
        st = he.setdefault("status", {})
        st["t"] = NOW
        st["shared_pools"] = ["shared"]
        st.setdefault("info", {})["gpus"] = [
            {"i": i, "uuid": f"GPU-{hid}-{i}", "name": "A100-80G", "total": 81920, "used": 12288 if i == 0 else 512, "util": 45 if i == 0 else 0}
            for i in range(4)
        ]

    d.setdefault("colors", {}).update({"proj-a": "#2563eb", "proj-b": "#16a34a", "proj-member": "#d97706"})
    d.setdefault("proj_meta", {}).update({
        "proj-a": {"title": "Alpha 4卡模型", "person": "OWNER"},
        "proj-b": {"title": "Beta 批量短评测", "person": "BOSS"},
        "proj-member": {"title": "Member 消融扫描", "person": "PERSON3"},
    })

    # 构造 260 条短任务（横跨 0~28h，0~12h 约 140 条、12~28h 约 120 条）+ 2 条高排位 4 卡独占任务 + 1 条远期池待领任务
    short_b_jobs: list[dict] = []
    short_m_jobs: list[dict] = []
    for i in range(260):
        t0 = NOW + 600 + i * 380  # 0.17h ~ 27.6h
        t1 = t0 + 900             # 15 分钟短任务
        target_h = "srv-a" if (i % 2 == 0) else "srv-b"
        card_i = i % 4
        if i % 3 == 2:
            short_m_jobs.append({"name": f"scan_{i:03d}", "t0": t0, "t1": t1, "host": target_h, "gpus": [card_i], "gpu_n": 1})
        else:
            short_b_jobs.append({"name": f"eval_{i:03d}", "t0": t0, "t1": t1, "host": target_h, "gpus": [card_i], "gpu_n": 1})

    vip_jobs = [
        {"name": "vip_4gpu_excl", "t0": NOW + int(2.5 * H), "t1": NOW + int(5.5 * H),
         "host": "srv-b", "gpus": [0, 1, 2, 3], "gpu_n": 4, "excl": "host"},
        {"name": "vip_late_4gpu", "t0": NOW + 15 * H, "t1": NOW + 18 * H,
         "host": "srv-a", "gpus": [0, 1, 2, 3], "gpu_n": 4, "excl": "host"},
    ]
    fixtures.avoid_pool_host_overlap(short_b_jobs + short_m_jobs, vip_jobs)
    far_pool_jobs = [
        {"name": "pool_far_2gpu", "t0": NOW + 26 * H, "t1": NOW + 29 * H,
         "host": None, "gpus": [], "gpu_n": 2},
    ]

    sl = [
        {"pool": "shared", "fc": True, "project": "proj-a", "root": "/data/me/proj-a/ps", "jobs": "jobs/vip.txt", "empty": False},
        {"pool": "shared", "fc": True, "project": "proj-b", "root": "/data/other/proj-b/ps", "jobs": "jobs/evals.txt", "empty": False},
        {"pool": "shared", "fc": True, "project": "proj-member", "root": "/data/other/proj-member/ps", "jobs": "jobs/scans.txt", "empty": False},
    ]
    h_a = next(h for h in d["hosts"] if h["id"] == "srv-a")
    h_b = next(h for h in d["hosts"] if h["id"] == "srv-b")
    h_a["status"]["shared_lists"] = copy.deepcopy(sl)
    h_b["status"]["shared_lists"] = [{**x, "fc": False} for x in sl]
    h_a["status"]["plan"] = {
        "t": NOW,
        "lanes": [
            {"kind": "queue", "project": "proj-a", "root": "/data/me/proj-a/ps", "queue": "jobs/vip.txt", "shared": "shared", "jobs": vip_jobs},
            {"kind": "queue", "project": "proj-b", "root": "/data/other/proj-b/ps", "queue": "jobs/evals.txt", "shared": "shared", "jobs": short_b_jobs},
            {"kind": "queue", "project": "proj-member", "root": "/data/other/proj-member/ps", "queue": "jobs/scans.txt", "shared": "shared", "jobs": short_m_jobs + far_pool_jobs},
        ],
    }
    h_b["status"]["plan"] = {"t": NOW, "lanes": []}
    h_a["status"]["waiting"] = [
        {
            "kind": "queue", "project": "proj-a", "name": "vip_4gpu_excl", "root": "/data/me/proj-a/ps",
            "queue": "jobs/vip.txt", "shared": "shared", "gpu_n": 4, "excl": "host",
            "state": "excl", "why": "等待 4 张卡腾空以独占整机", "since": NOW - 45 * 60,
            "start": NOW + int(2.5 * H), "pos": {"n": 1, "barrier": True, "until": NOW + int(2.5 * H)},
        },
        {
            "kind": "queue", "project": "proj-a", "name": "vip_late_4gpu", "root": "/data/me/proj-a/ps",
            "queue": "jobs/vip.txt", "shared": "shared", "gpu_n": 4, "excl": "host",
            "state": "fair", "why": "按公平份额等待下一波 4 卡腾空", "since": NOW - 30 * 60,
            "start": NOW + 15 * H, "pos": {"n": 2, "barrier": False},
        },
    ]
    h_b["status"]["waiting"] = []

    by_host = {h["id"]: h for h in d["hosts"] if isinstance(h, dict) and h.get("id")}
    p0 = d["pool"]["pools"][0]
    p0["id"] = "shared"
    p0["host_id"] = "pool:shared"
    p0["label"] = "共有池"
    p0["gpus"] = 8
    p0["members"] = ["amy", "bob"]
    for ph in p0.get("hosts") or []:
        ph["gpus"] = 4
        ph["online"] = True
        ph["returned"] = False
    pcfg = {"id": "shared", "host_id": "pool:shared", "label": "共有池", "hosts": ["srv-a", "srv-b"], "members": ["amy", "bob"], "exclusive": False}
    q_items, q_total = PO._pool_queue_items("shared", pcfg, by_host, d.get("regs") or [], hviews=p0.get("hosts"), now=NOW)
    p0["queue"] = {
        "lists": 3, "claims": {"srv-a": 1, "srv-b": 1}, "backlog": q_total,
        "queued_total": q_total, "items": q_items, "items_total": q_total,
        "items_truncated": q_total > len(q_items),
    }

    # 用真实 overview._pool_occupancy 补齐完整无截断的未来推演 occ（保留原有历史与在跑条目）
    base_occ = {
        hid: [r for r in (rows or []) if not r.get("pool_plan")]
        for hid, rows in (d.get("occ") or {}).items()
        if hid != "pool"
    }
    OV._pool_occupancy(base_occ, d["hosts"], {"shared"}, {}, True)
    d["occ"] = base_occ
    return d


def overview_grab() -> dict:
    """#1098/#1108/#1137：目标池自动抢卡离线合成快照（多档位 waiting P0 跨池迁移、超长目标池名守候胶囊、多规格池标题、cleanup_failed 双机并存、tripped 熔断、needs_reconcile 待核对与历史）。"""
    d = copy.deepcopy(overview())
    long_pool = "pool-a100-80g-sxm4-cluster-highmem-tier1"
    pub_specs = [
        {"specificationId": "s2a", "specificationName": "nodeA-1GPU", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
        {"specificationId": "s2b", "specificationName": "nodeB-1GPU", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
        {"specificationId": "s2c", "specificationName": "nodeC-A100-80G-SXM4-1GPU", "quantityAvailable": 1, "specificationAmount": 8, "isSchedule": 0, "queueNum": 0},
        {"specificationId": "s2d", "specificationName": "nodeD-H800-80G-NVLink-1GPU", "quantityAvailable": 0, "specificationAmount": 8, "isSchedule": 0, "queueNum": 0},
    ]
    d["fleet"]["ops"]["pools"]["pool-public"]["specs"] = pub_specs
    d["fleet"]["ops"]["pools"]["pool-public"]["nodes"] = ["root@192.0.2.9", "root@192.0.2.10", "root@198.51.100.223"]
    d["fleet"]["servers"].append(_server(
        "srv-long", "PERSON9", "keepalive", ssh="root@198.51.100.223", port=15152, job="PERSON9-eval-long",
        pool="pool-public", public=True, lease_end=NOW + 5 * 86400,
        guard={"on": True, "status": "ours", "since": NOW - 2 * H, "t": NOW - H, "until": NOW + 10 * 60, "by": "看板", "at": NOW - H},
    ))
    pools_sum = {
        "pool-private": {
            "id": "p-priv", "private": True, "avail_gpus": 0, "exhausted": True, "has_template": True,
            "specs": [{"specificationId": "s1", "specificationName": "priv-1GPU", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 1}],
        },
        "pool-public": {
            "id": "p-pub", "private": False, "avail_gpus": 3, "exhausted": False, "has_template": True,
            "specs": pub_specs,
        },
        "pool-backup": {
            "id": "p-bak", "private": False, "avail_gpus": 1, "exhausted": False, "has_template": True,
            "specs": [{"specificationId": "s3a", "specificationName": "bak-1GPU", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
        },
        long_pool: {
            "id": "p-long", "private": True, "avail_gpus": 0, "exhausted": True, "has_template": True,
            "specs": [{"specificationId": "s4a", "specificationName": "a100-highmem-80g-1GPU", "quantityAvailable": 0, "specificationAmount": 8, "isSchedule": 0, "queueNum": 2}],
        },
    }
    tasks = [
        {
            "id": "g_wait0", "rev": 2, "mode": "migrate", "priority": 0, "status": "waiting",
            "sid": "srv-d", "source_job_id": "j" * 8, "source_job": "PERSON3", "source_port": 15158, "source_mine": False,
            "holder": "PERSON3", "source_pool": "pool-public",
            "targets": [{"pool": "pool-private", "spec": "s1"}, {"pool": "pool-backup", "spec": ""}],
            "matched_target": None,
            "target_pool": "pool-private", "target_spec": "s1", "gpus": 1,
            "continue_upgrade": True, "parent_task_id": None, "followup_task_id": None,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 3 * H, "created_by": "boss", "updated_at": NOW - 120, "expires_at": NOW + 45 * H,
            "err_count": 0, "next_retry_at": None,
            "last_reason": "第1档 pool-private 满卡；第2档 pool-backup 配额满",
            "last_note": "第1档 pool-private 满卡；第2档 pool-backup 配额满", "last_err": None,
            "attempt": None, "actions": ["edit", "pause", "cancel", "priority"], "resolve_options": [],
        },
        {
            "id": "g_up10", "rev": 1, "mode": "migrate", "priority": 50, "status": "waiting",
            "sid": "srv-e", "source_job_id": "j_done9", "source_job": "PERSON4", "source_port": 15159, "source_mine": False,
            "holder": "PERSON4", "source_pool": "pool-backup",
            "targets": [{"pool": "pool-private", "spec": ""}],
            "matched_target": None,
            "target_pool": "pool-private", "target_spec": None, "gpus": 1,
            "continue_upgrade": True, "parent_task_id": "g_done9", "followup_task_id": None,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 18 * H, "created_by": "boss", "updated_at": NOW - 180, "expires_at": NOW + 28 * H,
            "err_count": 0, "next_retry_at": None,
            "last_reason": "第1档 pool-private 满卡",
            "last_note": "由任务 g_done9（命中 #2 · pool-backup）自动续挂，继续守候更优档位", "last_err": None,
            "attempt": None, "actions": ["edit", "pause", "cancel", "priority"], "resolve_options": [],
        },
        {
            "id": "g_long4", "rev": 1, "mode": "migrate", "priority": 40, "status": "waiting",
            "sid": "srv-long", "source_job_id": "j_long9", "source_job": "PERSON9-eval-long", "source_port": 15152, "source_mine": False,
            "holder": "PERSON9", "source_pool": "pool-public",
            "targets": [{"pool": long_pool, "spec": "s4a"}, {"pool": "pool-backup", "spec": ""}],
            "matched_target": None,
            "target_pool": long_pool, "target_spec": "s4a", "gpus": 1,
            "continue_upgrade": True, "parent_task_id": None, "followup_task_id": None,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 2 * H, "created_by": "boss", "updated_at": NOW - 100, "expires_at": NOW + 46 * H,
            "err_count": 0, "next_retry_at": None,
            "last_reason": f"第1档 {long_pool} 满卡；第2档 pool-backup 配额满",
            "last_note": f"第1档 {long_pool} 满卡；第2档 pool-backup 配额满", "last_err": None,
            "attempt": None, "actions": ["edit", "pause", "cancel", "priority"], "resolve_options": [],
        },
        {
            "id": "g_clean1", "rev": 5, "mode": "migrate", "priority": 10, "status": "cleanup_failed",
            "sid": "srv-h", "source_job_id": "j_old_h", "source_job": "PERSON7", "source_port": 15162, "source_mine": False,
            "holder": "PERSON7", "source_pool": "pool-public",
            "targets": [{"pool": "pool-private", "spec": "s1"}],
            "matched_target": {"pool": "pool-private", "spec": "s1", "tier": 1},
            "target_pool": "pool-private", "target_spec": "s1", "gpus": 1,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 5 * H, "created_by": "boss", "updated_at": NOW - 600, "expires_at": NOW + 40 * H,
            "err_count": 0, "next_retry_at": None, "last_note": "新机已就绪，停旧前复核未通过，请人工善后",
            "last_err": "停止旧作业前复核失败：旧机 srv-h 正在运行新实验且未勾选强停授权",
            "attempt": {"id": "a_c1", "submit_sent": True, "new_job_id": "j_new_c1", "new_sid": "srv-new1",
                        "new_registered": True, "service_ready": True, "old_stopped": False, "old_retired": False, "stage": "cleanup_failed"},
            "actions": ["reconcile", "resolve"],
            "resolve_options": [
                {"action": "retry_stop_old", "label": "复核后重试停止旧机"},
                {"action": "mark_cleaned", "label": "确认已手工善后并关闭"},
            ],
        },
        {
            "id": "g_trip2", "rev": 4, "mode": "open", "priority": 20, "status": "tripped",
            "sid": None, "source_job_id": None, "source_job": None, "source_port": None, "source_mine": False,
            "holder": "PERSON5", "source_pool": None,
            "targets": [{"pool": "pool-private", "spec": ""}],
            "matched_target": None,
            "target_pool": "pool-private", "target_spec": None, "gpus": 2,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 6 * H, "created_by": "boss", "updated_at": NOW - 900, "expires_at": NOW + 36 * H,
            "err_count": 3, "next_retry_at": None, "last_note": "连续 3 次非满卡错误，已自动暂停",
            "last_err": "目标池 pool-private 缺少必需挂载卷 /nfs/lab",
            "attempt": None, "actions": ["edit", "resume", "cancel"], "resolve_options": [],
        },
        {
            "id": "g_rec3", "rev": 3, "mode": "open", "priority": 30, "status": "needs_reconcile",
            "sid": None, "source_job_id": None, "source_job": None, "source_port": None, "source_mine": False,
            "holder": "NEWBIE", "source_pool": None,
            "targets": [{"pool": "pool-public", "spec": "s2a"}],
            "matched_target": {"pool": "pool-public", "spec": "s2a", "tier": 1},
            "target_pool": "pool-public", "target_spec": "s2a", "gpus": 1,
            "force_ack": False, "force_ack_by": None, "force_ack_at": None,
            "created_at": NOW - 4 * H, "created_by": "boss", "updated_at": NOW - 300, "expires_at": NOW + 44 * H,
            "err_count": 1, "next_retry_at": None, "last_note": "只读核对：平台完整核对未发现新作业，可选择重置守候或关闭",
            "last_err": "提交响应超时（结果未知），已自动停用防重提",
            "attempt": {"id": "a_r3", "submit_sent": True, "reconcile_at": NOW - 180, "reconcile_new_state": "absent", "reconcile_no_new_job": True},
            "actions": ["reconcile", "resolve"],
            "resolve_options": [
                {"action": "reset_waiting", "label": "已确认无新作业，重置回守候"},
                {"action": "mark_cleaned", "label": "确认已手工处理并关闭"},
            ],
        },
    ]
    history = [
        {
            "id": "g_done9", "rev": 6, "mode": "migrate", "priority": 50, "status": "done",
            "sid": "srv-old9", "holder": "PERSON6", "source_pool": "pool-public",
            "targets": [{"pool": "pool-private", "spec": ""}, {"pool": "pool-backup", "spec": ""}],
            "matched_target": {"pool": "pool-backup", "spec": "s3a", "tier": 2},
            "target_pool": "pool-backup", "target_spec": "s3a", "gpus": 1,
            "continue_upgrade": True, "parent_task_id": None, "followup_task_id": "g_up10",
            "force_ack": True, "force_ack_by": "boss", "force_ack_at": NOW - 20 * H,
            "created_at": NOW - 20 * H, "created_by": "boss", "updated_at": NOW - 18 * H, "done_at": NOW - 18 * H,
            "expires_at": NOW + 28 * H, "last_note": "抢卡成功（命中 #2 · pool-backup）：新机 srv-g（pool-backup，22→15159）已就绪；已切到 #2 pool-backup，已自动续挂更高档位 pool-private（任务 g_up10）",
            "attempt": {"id": "a_d9", "new_sid": "srv-g", "new_job_id": "j_done9", "old_stopped": True, "old_retired": True},
            "actions": [], "resolve_options": [],
        },
    ]
    grab_view = {
        "schema": 1, "rev": 15, "settings_rev": 2, "server_time": NOW,
        "settings": {"interval_s": 60, "default_wait_h": 48},
        "lease_owner": "lan-primary", "next_check_at": NOW + 185, "countdown_s": 185,
        "last_check": {"t": NOW - 95, "result": "no_capacity", "note": "共享轻巡检：pool-private 暂满"},
        "error_streak": 0,
        "summary": {"waiting": 3, "running": 0, "paused": 0, "attention": 3},
        "tasks": tasks, "history": history, "pools": pools_sum,
    }
    d["fleet"]["ops"]["grab"] = {
        "counts": {"waiting": 3, "running": 0, "paused": 0, "attention": 3},
        "by_sid": {
            "srv-d": {
                "id": "g_wait0", "status": "waiting", "target_pool": "pool-private",
                "targets": [{"pool": "pool-private", "spec": "s1"}, {"pool": "pool-backup", "spec": ""}],
                "matched_target": None, "parent_task_id": None, "continue_upgrade": True, "mode": "migrate",
            },
            "srv-e": {
                "id": "g_up10", "status": "waiting", "target_pool": "pool-private",
                "targets": [{"pool": "pool-private", "spec": ""}],
                "matched_target": None, "parent_task_id": "g_done9", "continue_upgrade": True, "mode": "migrate",
            },
            "srv-long": {
                "id": "g_long4", "status": "waiting", "target_pool": long_pool,
                "targets": [{"pool": long_pool, "spec": "s4a"}, {"pool": "pool-backup", "spec": ""}],
                "matched_target": None, "parent_task_id": None, "continue_upgrade": True, "mode": "migrate",
            },
            "srv-h": {
                "id": "g_clean1", "status": "cleanup_failed", "target_pool": "pool-private",
                "targets": [{"pool": "pool-private", "spec": "s1"}],
                "matched_target": {"pool": "pool-private", "spec": "s1", "tier": 1}, "parent_task_id": None, "continue_upgrade": False, "mode": "migrate",
            },
        },
    }
    d["fleet"]["ops"]["grab_view"] = grab_view
    return d


def overview_recover() -> dict:
    """故障侦测、全满守候和保底回迁。recover_view 供离线接口直接返回。"""
    d = overview_grab()
    fleet = d["fleet"]
    ops = fleet["ops"]
    servers = {s["id"]: s for s in fleet["servers"]}
    servers["srv-e"]["platform_fault"]["t"] = NOW - 60
    new = servers["srv-g"]
    new.update(pool="pool-backup", public=True)
    main = {"pool": "pool-public", "spec": "s2a"}
    priority = {"pool": "pool-private", "spec": "s1"}
    backup = {"pool": "pool-backup", "spec": "s3a"}
    policies = {s["id"]: {"enabled": False, "wait_s": 180, "force_ack": False,
                          "targets": [{"pool": s["pool"], "spec": ""}]} for s in fleet["servers"] + fleet["mine"]}
    policies["srv-e"].update(enabled=True, targets=[main, priority, backup])
    policies["srv-i"].update(enabled=True, wait_s=0, targets=[main, backup])
    policies["srv-g"].update(targets=[backup])
    grab = ops["grab_view"]
    task = next(x for x in grab["tasks"] if x["id"] == "g_up10")
    task.update(sid=new["id"], source_job=new["job"], source_port=new["port"], holder=new["holder"],
                targets=[priority], target_spec="s1", parent_task_id=None, expires_at=None,
                recovery={"sid": "srv-prior", "job_id": task["source_job_id"], "original_pool": priority["pool"],
                          "tier": 2, "live_source": False}, last_note="已在 pool-backup 拉起，守候原池")
    by_sid = ops["grab"]["by_sid"]
    by_sid["srv-g"] = {**by_sid.pop("srv-e"), "targets": [priority], "parent_task_id": None}
    grab["history"] = [x for x in grab["history"] if x["id"] != "g_done9"]
    for sid, spec, jid in (("srv-e", main["spec"], "j_fault"), ("srv-g", backup["spec"], task["source_job_id"])):
        server = servers[sid]
        ops["boot"][sid] = {**ops["boot"]["srv-d"], "holder": server["holder"], "job": server["job"],
                            "pool": server["pool"], "spec": spec, "job_id": jid, "clone_job": jid,
                            "ports": {"22": str(server["port"])}, "gpu_uuids": [f"GPU-{sid}-0"]}
        ops["platform"]["running"].append({"sid": sid, "id": jid, "name": server["job"], "pool": server["pool"]})
    ops["platform"]["issues"] = ops["platform"]["issues"][1:]
    base = {"remaining_s": 0, "tier": None, "new_sid": None, "followup_task_id": None}
    progress = {
        "srv-e": {**base, "phase": "detecting", "remaining_s": 120, "next_check_at": NOW + 15},
        "srv-i": {**base, "phase": "watching", "next_check_at": NOW + 60},
        "srv-g": {**base, "phase": "upgrading", "next_check_at": grab["next_check_at"],
                  "tier": 2, "new_sid": "srv-g", "followup_task_id": task["id"]},
    }
    summary = {"enabled": True, "fault_recheck_s": 15, "server_time": NOW, "progress": progress}
    ops["auto_recover"].update(summary, retry={"srv-i": {"kind": "pool_full", "pool_attempts": 5, "next_at": NOW + 60}},
                               cooldown={k: {"until": progress[k]["next_check_at"]} for k in ("srv-e", "srv-i")})
    ops["recover_view"] = {**summary, "policies": policies}
    return d


def colab_pool_series(pool_id: str, range_key: str = "24h", *, members=("boss", "amy", "bob"), now: float = NOW) -> dict:
    """构造 Colab 池 24h / 7d / 30d 离线合成历史趋势（#1173，用于页面测试与离线预览）。"""
    spec = {"24h": (24, 3600), "7d": (28, 6 * 3600), "30d": (30, 86400)}[range_key]
    n_slots, step_s = spec
    end_ts = float(int(now // step_s + 1) * step_s)
    start_ts = end_ts - n_slots * step_s
    ts_list = [start_ts + i * step_s for i in range(n_slots)]
    mem_rows = []
    cu_tot = [0.0] * n_slots
    for m_idx, uname in enumerate(members):
        cu_arr = []
        gh_arr = []
        for i in range(n_slots):
            if (i + m_idx) % 7 == 0:
                cu_arr.append(0.0)
                gh_arr.append(0.0)
            else:
                v = round(0.6 + ((i * 3 + m_idx * 5) % 9) * 0.35, 2)
                cu_arr.append(v)
                gh_arr.append(round(v / 2.2, 2))
                cu_tot[i] += v
        mem_rows.append({
            "key": uname,
            "label": uname, "in_pool": True,
            "cu": cu_arr,
            "gpu_h": gh_arr,
            "total_cu": round(sum(cu_arr), 2),
            "total_gpu_h": round(sum(gh_arr), 2),
        })
    gpu_vals = [round(45.0 + ((i * 11) % 45), 1) if i % 6 != 0 else None for i in range(n_slots)]
    vram_vals = [round(52.0 + ((i * 7) % 38), 1) if i % 6 != 0 else None for i in range(n_slots)]
    cu_vals = [round(v, 2) if v > 0 else None for v in cu_tot]
    from labmon.pool import _aggregate_pool_metrics
    samples = [dict(t=t, cpu=(i % 8) + 1, cpu_cap=12, anon=10 + i % 15, lim=64)
               for i, t in enumerate(ts_list) if gpu_vals[i] is not None]
    metrics, summary, _, _ = _aggregate_pool_metrics(
        ["demo"], {}, int(start_ts), now, step_s, n_slots, list(map(int, ts_list)), scoped_rows={"demo": samples})
    from labmon.colab_pool.views import _series_view
    return _series_view(pool_id, range_key, step_s, ts_list, now, mem_rows, cu_vals, sum(cu_tot),
                        gpu_vals, vram_vals, metrics, summary)


def _shared_colab_preview(d):
    from labmon.colab_pool import views
    pool = d["colab_pools"][0]
    base, idle = pool["warm_cards"][:2]
    hot = dict(base, host_id="colab-demo-pack", instance_id="demo-pack", session_name="demo-pack",
               reuse_count=1, attempt_id="demo-main", job_name="demo_train", started_at=NOW - 1200)
    pool["warm_cards"].append(hot)
    pool["warm_cards_count"] = len(pool["warm_cards"])
    host = copy.deepcopy(next(h for h in d["hosts"] if h["id"] == base["host_id"]))
    host.update(id=hot["host_id"], label="拼卡示例", instance_id=hot["instance_id"], reuse_count=1)
    host["caps"]["home"][1] = host["id"]
    d["hosts"].append(host)
    running = host["status"]["running"]
    running[0].update(name=hot["job_name"], attempt_id=hot["attempt_id"])
    running[0].pop("artifact_dir")
    running.append(dict(name="demo_fit", project="proj-b", attempt_id="att-demo", queue="colab.txt",
                        t0=NOW - 600, gpus=running[0]["gpus"]))
    hot["slots"] = [dict(attempt_id=j["attempt_id"], project=j["project"], job_name=j["name"], owner=u,
                         started_at=j["t0"], state="running", vram_gb=12, cpus=3, ram_gb=8)
                    for u, j in zip(("amy", "boss"), running)]
    hot["card_deadline"], idle["card_deadline"] = NOW + 12000, NOW + 8400
    pool["cu_summary"]["by_kind"] = dict(pool_job=88.7, pool_idle=5.0, personal=0.0, external=0.0)
    base["card_deadline"] = NOW + 12000
    counts = {u: sum(w["user"] == u for w in pool["waiting"]) for u in pool["members"]}
    pool["member_stats"] = views._pool_member_stats(pool, counts, pool["warm_cards"])
    rows = [(base["host_id"], "done", NOW - 3600, NOW - 1800, "amy", "proj-a", "exp_hot_3", "att-3", "{}"),
            (base["host_id"], "running", NOW - 1200, None, "amy", "proj-a", base["job_name"], "att-4", "{}")]
    rows.extend((hot["host_id"], "running", j["started_at"], None, j["owner"], j["project"], j["job_name"],
                 j["attempt_id"], "{}") for j in hot["slots"])
    # 保留现有拼卡块编号，补入拖动可见的早期历史。
    rows.extend([(base["host_id"], "done", NOW - 18 * H, NOW - 15 * H, "amy", "proj-a", "demo_train_old", "att-1", "{}"),
                 (idle["host_id"], "failed", NOW - 12 * H, NOW - 10 * H, "boss", "proj-b", "demo_fit_old", "att-2", "{}")])
    queued = [dict(w, submitted_by=w["user"], job_name=w["name"], _slot_end=w["est_end_ts"],
                   _slot_deadline=hot["card_deadline"]) for w in pool["waiting"] if w["est_start_ts"]]
    pool["timeline"] = views._timeline_view(pool["pool_id"], Ident(pool["owner"], "user", frozenset({"read"}), "session", "demo"),
                                           NOW, pool["warm_cards"], rows,
                                           dict(ends={"att-4": NOW + 1800, "demo-main": NOW + 1500, "att-demo": NOW + 900}, queued=queued))
    pool["timeline"]["items"].sort(key=lambda item: item["start_ts"])


def _action(reason=None, *, confirm=False, visible=True):
    return dict(allowed=reason is None, reason=reason, confirm=confirm, visible=visible)


def _owner_actions():
    actions = {key: _action() for key in ("edit_config", "save_policy", "manage_members", "manage_sharing", "grab_settings", "sync")}
    actions.update(unfreeze=_action(confirm=True, visible=False), provider_token=_action(confirm=True))
    return actions


def overview_colab():
    """#1173 统一 Colab 池综合快照（严格对齐真实后端契约）：含 3 人多人共享池（热卡连跑 4 单、手工可收编会话、抢卡异常提示条、真实字节 Drive 含离池残留、90 天批次、按人拆账）+ 单人池 + 合成尾日志。"""
    GIB_B = 1073741824
    d = overview_ephemeral()
    d["ephemeral_ended"].extend([_with_caps(e) for e in [
        {
            "id": "colab-boss-ended-ok", "label": "Colab A100 已释放", "project": "proj-a", "ephemeral": True,
            "colab_pool": "colab:boss", "spec": "A100 高内存", "accel": "A100", "instance_id": "inst-boss-ok",
            "started_at": NOW - 3 * 3600, "down_at": NOW - 2400,
            "released": True, "releasing": False, "release_reason": "空闲排空自动释卡", "error": None,
            "lost_jobs": [], "cu_rate": 11.77,
            "done": [
                {"min": 42.0, "kind": "ephemeral", "root": "ephemeral/colab-boss-ended-ok", "queue": "colab.txt",
                 "project": "proj-a", "name": "eval_sft_v3", "rc": "0", "gpus": ["GPU-A100-OK"], "link": "proj-a",
                 "t0": int(NOW - 3 * 3600), "t1": int(NOW - 8280), "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/eval_sft_v3"},
                {"min": 55.0, "kind": "ephemeral", "root": "ephemeral/colab-boss-ended-ok", "queue": "colab.txt",
                 "project": "proj-a", "name": "eval_sft_v4", "rc": "0", "gpus": ["GPU-A100-OK"], "link": "proj-a",
                 "t0": int(NOW - 8200), "t1": int(NOW - 4900), "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/eval_sft_v4"},
            ],
        },
        {
            "id": "colab-boss-ended-lost", "label": "Colab L4 抢占断开", "project": "proj-a", "ephemeral": True,
            "colab_pool": "colab:boss", "spec": "L4 高内存", "accel": "L4", "instance_id": "inst-boss-lost",
            "started_at": NOW - 5 * 3600, "down_at": NOW - 3600,
            "released": False, "releasing": False, "release_reason": None, "error": "实例被平台抢占断开",
            "lost_jobs": [{"id": "train_seed7", "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/train_seed7"}],
            "cu_rate": 4.82,
            "done": [
                {"min": 60.0, "kind": "ephemeral", "root": "ephemeral/colab-boss-ended-lost", "queue": "colab.txt",
                 "project": "proj-a", "name": "train_seed7", "rc": "-1", "gpus": ["GPU-L4-LOST"], "link": "proj-a",
                 "t0": int(NOW - 7200), "t1": int(NOW - 3600), "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/train_seed7"},
            ],
        },
        {
            "id": "colab-carol-ended-ok", "label": "Colab T4 已释放", "project": "proj-a", "ephemeral": True,
            "colab_pool": "colab:carol", "spec": "T4", "accel": "T4", "instance_id": "inst-carol-ok",
            "started_at": NOW - 4 * 3600, "down_at": NOW - 1800,
            "released": True, "releasing": False, "release_reason": "任务完成并释放", "error": None,
            "lost_jobs": [], "cu_rate": 1.96,
            "done": [
                {"min": 35.0, "kind": "ephemeral", "root": "ephemeral/colab-carol-ended-ok", "queue": "colab.txt",
                 "project": "proj-a", "name": "smoke_eval_1", "rc": "0", "gpus": ["GPU-T4-OK"], "link": "proj-a",
                 "t0": int(NOW - 3900), "t1": int(NOW - 1800), "artifact_dir": "labmon/colab-pools/carol/users/boss/proj-a/runs/smoke_eval_1"},
            ],
        },
    ]])
    d["hosts"].append({
        "id": "colab-a100-hot",
        "label": "Colab A100 热卡 #1",
        "ephemeral": True,
        "kind": "colab",
        "colab_pool": "colab:boss",
        "accel": "A100",
        "high_mem": True,
        "spec": "A100 高内存",
        "cu_rate": 11.77,
        "reuse_count": 4,
        "instance_id": "inst-a100-hot",
        "project": "proj-a",
        "started_at": NOW - 5400,
        "worker_up": True,
        "error": None,
        "caps": {
            "source": "ephemeral", "link": "push", "ops": ["stop"], "runner": "external",
            "home": ["ephemeral", "colab-a100-hot"], "disk_scan": "none", "claim": False,
            "lifetime": "ttl", "deadline": True, "billing": "hourly", "platform_ops": "none",
            "tenancy": "ephemeral", "keepalive": "none", "pool": None,
        },
        "tags": [{"k": "tenancy", "text": "临时实例"}, {"k": "lifetime", "text": "限时计费"}],
        "status": {
            "t": NOW - 15,
            "info": {
                "gpus": [{"i": 0, "uuid": "GPU-A100-HOT", "name": "NVIDIA A100-SXM4-40GB", "used": 28672, "total": 40960, "util": 88}],
                "nproc": 12,
                "cpu_quota": 12.0,
                "cpu_used": 5.4,
                "mem": {"used": 34.2, "limit": 83.5, "anon": 28.0},
            },
            "running": [{
                "name": "exp_hot_4", "project": "proj-a", "queue": "colab.txt", "attempt_id": "att-4",
                "t0": NOW - 1200, "gpus": ["GPU-A100-HOT"], "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/exp_hot_4",
            }],
            "external": [],
            "waiting": [],
        },
    })
    d["colab_pools"] = [
        {
            "pool_id": "colab:boss",
            "owner": "boss",
            "label": "课题组 A100 共享 Colab 池",
            "members": ["boss", "amy", "bob"],
            "members_ver": 4,
            "shared": True,
            "is_owner": True,
            "member_weights": {"boss": 2.0, "amy": 1.0, "bob": 0.5},
            "member_cu_7d": {"boss": 12.4, "amy": 6.8, "bob": 1.5},
            "concurrency_mode": "auto",
            "max_concurrent": 3,
            "effective_cap": 2,
            "detected_cap": 2,
            "detected_cap_at": NOW - 600,
            "next_probe_at": NOW + 1200,
            "gpu_order": ["A100", "L4", "T4"],
            "high_mem": True,
            "default_timeout_min": 360,
            "default_max_cu": 30.0,
            "idle_release_s": 300,
            "public_policy": "submit",
            "public_submissions": [
                {"user": "amy", "resource": "datasets/orbit-v2", "state": "pending", "updated_at": NOW - 1800, "error": None},
                {"user": "amy", "resource": "datasets/ready-v1", "state": "approved", "updated_at": NOW - 900, "error": None},
                {"user": "bob", "resource": "weights/halo-7b", "state": "failed", "updated_at": NOW - 3600, "error": "校验失败"},
            ],
            "require_drive_sync": None,
            "effective_require_drive_sync": True,
            "queues_count": 2,
            "job_counts": {"queued": 2, "running": 1, "stopping": 0, "done": 18, "failed": 1, "verify": 0},
            "active_leases": 1,
            "balance": 168.5,
            "rate": 11.77,
            "active": 1,
            "updated": NOW - 90,
            "sync_stale": None,
            "expire_at": None,
            "effective_expire_at": "2027-01-03",
            "pre_open": False,
            "subscription": {"grant_day": 15, "monthly_cu": 500.0, "start_date": "2026-09-15", "expiry_mode": "90d"},
            "lots": [
                {"cu": 68.5, "exp": NOW + 18 * 86400, "exp_date": "2027-01-03", "pre": False, "sub": True, "grant_date": "2026-10-05"},
                {"cu": 100.0, "exp": NOW + 48 * 86400, "exp_date": "2027-02-02", "pre": False, "sub": True, "grant_date": "2026-11-04"},
            ],
            "next_lot": {"cu": 68.5, "exp": NOW + 18 * 86400, "exp_date": "2027-01-03", "pre": False, "sub": True, "grant_date": "2026-10-05"},
            "provider_online": True,
            "provider_status": "online",
            "provider_frozen": False,
            "lease_frozen": False,
            "managed_unconfirmed": 2,
            "guarded_count": 2,
            "rescue_count": 0,
            "rescue_until": None,
            "rescue_hard_until": None,
            "supply_alert": None,
            "provider_info": {
                "online": True, "reconciled": True, "last_seen": NOW - 12, "configured": True, "guard_version": 1, "sessions_complete": True,
                "drive_scope_level": "full", "drive_share_ready": True, "drive_setup_code": "ready",
                "drive_checked_at": NOW - 12, "drive_share_protocol": 1,
                "drive_public_protocol": 1, "drive_public_ready": True, "drive_public_code": "ready",
            },
            "drive_scope_level": "full",
            "drive_share_ready": True,
            "drive_setup_code": "ready",
            "drive_checked_at": NOW - 12,
            "drive_share_protocol": 1,
            "drive_public_protocol": 1,
            "drive_public_ready": True,
            "drive_public_code": "ready",
            "warm_cards_count": 1,
            "warm_cards": [
                {
                    "host_id": "colab-a100-hot", "instance_id": "inst-a100-hot", "session_name": "labmon-pool-boss-01",
                    "accel": "A100", "high_mem": True, "state": "busy", "reuse_count": 4,
                    "project": "proj-a", "jobs_name": "colab.txt", "job_name": "exp_hot_4", "submitted_by": "amy",
                    "attempt_id": "att-4", "kill_stage": None, "started_at": NOW - 5400,
                    "cu_rate": 11.77, "timeout_min": 360.0, "max_cu": 30.0, "est_cu": 17.65, "elapsed_s": 5400,
                    "guard_version": 1, "guard_state": "active", "result_state": "pending",
                },
                {
                    "host_id": "colab-l4-idle", "instance_id": "inst-l4-idle", "session_name": "labmon-pool-boss-02",
                    "accel": "L4", "high_mem": False, "state": "warm_idle", "reuse_count": 2,
                    "project": None, "jobs_name": None, "job_name": None, "submitted_by": None,
                    "attempt_id": None, "kill_stage": None, "started_at": NOW - 2400,
                    "idle_since": NOW - 120, "idle_release_s": 300, "cu_rate": 4.82,
                    "guard_version": 1, "guard_state": "idle", "result_state": "confirmed",
                },
            ],
            "manual_sessions": [
                {"source": "cli", "name": "manual-l4-dev", "session_name": "manual-l4-dev", "endpoint": "demo-cli",
                 "stoppable": False, "queue_match": True, "queue_targets_text": "",
                 "adoptable": True, "accel": "L4", "high_mem": False, "status": "ACTIVE", "host_id": None, "instance_id": "inst-man-l4"},
                {"source": "web", "name": "?", "session_name": "", "endpoint": "demo-web",
                 "stoppable": True, "queue_match": False, "queue_targets_text": "A100 / L4",
                 "adoptable": True, "accel": "T4", "high_mem": False, "status": "ACTIVE", "host_id": None, "instance_id": None},
                {"source": "web", "name": "?", "session_name": "", "endpoint": "demo-stopping",
                 "stoppable": False, "stop_pending": True, "queue_match": False, "queue_targets_text": "A100 / L4",
                 "adoptable": False, "accel": "T4", "high_mem": False, "status": "ACTIVE", "host_id": None, "instance_id": None},
            ],
            "adoptable_sessions_count": 1,
            "adoptable_sessions": [{
                "name": "manual-l4-dev", "accel": "L4", "high_mem": False, "status": "ACTIVE",
                "host_id": None, "instance_id": "inst-man-l4",
            }],
            "grab_summary": {"waiting": 1, "submitting": 0, "paused": 0, "attention": 1},
            "grab_attention": {
                "tripped": True, "needs_reconcile": False, "count": 1,
                "title": "自动抢卡已暂停", "msg": "连续 3 次申请 A100 配额不足，请确认后恢复或放宽 GPU 顺位",
            },
            "grab_progress": {
                "web_guide": {
                    "active": True,
                    "waited_s": 1380,
                    "since": NOW - 1380,
                    "targets": ["A100", "L4"],
                    "targets_text": "A100 / L4",
                },
                "active": True,
                "lease_frozen": False,
                "settings": {"interval_s": 30, "default_wait_h": 48},
                "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}],
                "next_check_at": NOW + 185,
                "rate_limit_until": None,
                "rate_limit_streak": 0,
                "tier_cool": {"A100:hm": NOW + 240},
                "last_check": {"t": NOW - 95, "accel": "A100", "tier": 1},
                "tasks": [
                    {
                        "id": "cg-wait-1", "status": "waiting", "job_name": "ablation_seed4", "project": "proj-a",
                        "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}],
                        "matched_target": None, "try_count": 2, "err_count": 0,
                        "next_retry_at": NOW + 185, "last_reason": "capacity_412",
                        "last_err": None, "last_note": "档位 A100:hm 满卡/无余量（412），冷却后顺延/重试",
                        "updated_at": NOW - 95, "submit_sent": False,
                    },
                    {
                        "id": "cg-trip-1", "status": "tripped", "job_name": "ablation_seed3", "project": "proj-a",
                        "targets": [{"accel": "A100", "high_mem": True}],
                        "matched_target": None, "try_count": 3, "err_count": 3,
                        "next_retry_at": None, "last_reason": "capacity_412",
                        "last_err": "连续 3 次申请 A100 配额不足，已自动暂停等待确认",
                        "last_note": None, "updated_at": NOW - 210, "submit_sent": False,
                    },
                ],
                "history_count": 2,
            },
            "waiting": [
                {
                    "job_id": 101, "project": "proj-b", "queue": "colab.txt", "name": "eval_grid_01",
                    "user": "bob", "status": "launching", "state": "launching", "locked": True,
                    "lock_reason": "任务正在启动预留中，暂不可调整或取消",
                    "pool_id": "colab:boss", "pool_label": "课题组 A100 共享 Colab 池", "pool_rank": 1,
                    "fair_rank": None, "rank_reason": None,
                    "member_cu_7d": 1.5, "member_weight": 0.5, "wait_s": 420,
                    "eta_state": "blocked", "est_start_ts": None, "est_end_ts": None,
                    "est_slot_host_id": None, "est_accel": None, "eta_rough": False,
                    "host": None, "attempt_id": "att-101", "gpu_n": 1, "accel": "L4", "high_mem": False,
                    "since": NOW - 420, "why": "任务正在启动预留中，即将上卡",
                },
                {
                    "job_id": 102, "project": "proj-a", "queue": "colab.txt", "name": "ablation_seed3",
                    "user": "amy", "status": "queued", "state": "wait", "locked": False, "lock_reason": None,
                    "pool_id": "colab:boss", "pool_label": "课题组 A100 共享 Colab 池", "pool_rank": 2,
                    "fair_rank": 1, "rank_reason": "starvation_guard",
                    "member_cu_7d": 6.8, "member_weight": 1.0, "wait_s": 2100,
                    "eta_state": "estimated", "est_start_ts": NOW + 1800, "est_end_ts": NOW + 5400,
                    "est_slot_host_id": "colab-a100-hot", "est_accel": "A100", "eta_rough": True,
                    "host": None, "attempt_id": None, "gpu_n": 1, "accel": "A100", "high_mem": True,
                    "since": NOW - 2100, "why": "等待可用 Colab 槽位",
                },
                {
                    "job_id": 103, "project": "proj-a", "queue": "colab.txt", "name": "ablation_seed4",
                    "user": "boss", "status": "queued", "state": "wait", "locked": False, "lock_reason": None,
                    "pool_id": "colab:boss", "pool_label": "课题组 A100 共享 Colab 池", "pool_rank": 3,
                    "fair_rank": 2, "rank_reason": "fair",
                    "member_cu_7d": 12.4, "member_weight": 2.0, "wait_s": 90,
                    "eta_state": "estimated", "est_start_ts": NOW + 5400, "est_end_ts": NOW + 9000,
                    "est_slot_host_id": "colab-a100-hot", "est_accel": "A100", "eta_rough": False,
                    "host": None, "attempt_id": None, "gpu_n": 1, "accel": "A100", "high_mem": True,
                    "since": NOW - 90, "why": "等待可用 Colab 槽位",
                },
                {
                    "job_id": 104, "project": "proj-b", "queue": "colab.txt", "name": "h100_probe",
                    "user": "bob", "status": "queued", "state": "wait", "locked": False, "lock_reason": None,
                    "pool_id": "colab:boss", "pool_label": "课题组 A100 共享 Colab 池", "pool_rank": 4,
                    "fair_rank": 3, "rank_reason": "fair",
                    "member_cu_7d": 1.5, "member_weight": 0.5, "wait_s": 45,
                    "eta_state": "waiting_grab", "est_start_ts": None, "est_end_ts": None,
                    "est_slot_host_id": None, "est_accel": None, "eta_rough": False,
                    "host": None, "attempt_id": None, "gpu_n": 1, "accel": "H100", "high_mem": False,
                    "since": NOW - 45, "why": "正在自动巡检可用 Colab 实例",
                },
            ],
            "waiting_total": 4,
            "member_stats": [
                {"user": "boss", "role": "owner", "cu_total": 42.5, "running": 0, "queued": 1},
                {"user": "amy", "role": "member", "cu_total": 31.8, "running": 1, "queued": 1},
                {"user": "bob", "role": "member", "cu_total": 19.4, "running": 0, "queued": 1},
            ],
            "drive": {"total_gb": 200.0, "used_gb": 134.5, "free_gb": 65.5, "trash_gb": 4.5, "updated_at": NOW - 300},
            "drive_summary": {
                "shared": int(28.0 * GIB_B),
                "trash": int(4.5 * GIB_B),
                "at": NOW - 300,
                "by_user": {
                    "boss": {"bytes": int(38.2 * GIB_B), "in_pool": True, "projects": {"proj-b": int(38.2 * GIB_B)}},
                    "amy": {"bytes": int(34.6 * GIB_B), "in_pool": True, "projects": {"proj-a": int(34.6 * GIB_B)}},
                    "bob": {"bytes": int(16.8 * GIB_B), "in_pool": True, "projects": {"proj-member": int(16.8 * GIB_B)}},
                    "dave": {"bytes": int(12.4 * GIB_B), "in_pool": False, "projects": {"old-exp": int(12.4 * GIB_B)}},
                },
            },
            "drive_storage": {
                "total_bytes": int(200.0 * GIB_B),
                "used_bytes": int(134.5 * GIB_B),
                "projects_bytes": int(38.2 * GIB_B),
                "members_bytes": int(63.8 * GIB_B),
                "shared_bytes": int(28.0 * GIB_B),
                "trash_bytes": int(4.5 * GIB_B),
                "other_bytes": 0,
                "space_low": False,
                "history": [
                    {"t": NOW - 14 * 86400, "used_gb": 112.0, "total_gb": 200.0, "free_gb": 88.0, "trash_gb": 2.0},
                    {"t": NOW - 7 * 86400, "used_gb": 124.2, "total_gb": 200.0, "free_gb": 75.8, "trash_gb": 3.1},
                    {"t": NOW - 300, "used_gb": 134.5, "total_gb": 200.0, "free_gb": 65.5, "trash_gb": 4.5},
                ],
                "projects": [
                    {
                        "name": "proj-b",
                        "bytes": int(26.4 * GIB_B),
                        "files": 142,
                        "subdirs": [
                            {"name": "checkpoints", "bytes": int(19.2 * GIB_B), "files": 24},
                            {"name": "runs", "bytes": int(5.6 * GIB_B), "files": 96},
                            {"name": "其他", "bytes": int(1.6 * GIB_B), "files": 22},
                        ],
                    },
                    {
                        "name": "proj-a",
                        "bytes": int(11.8 * GIB_B),
                        "files": 58,
                        "subdirs": [
                            {"name": "outputs", "bytes": int(9.4 * GIB_B), "files": 32},
                            {"name": "logs", "bytes": int(2.4 * GIB_B), "files": 26},
                        ],
                    },
                ],
                "members": [
                    {"user": "amy", "bytes": int(34.6 * GIB_B), "in_pool": True},
                    {"user": "bob", "bytes": int(16.8 * GIB_B), "in_pool": True},
                    {"user": "dave", "bytes": int(12.4 * GIB_B), "in_pool": False},
                ],
                "shared_dirs": [
                    {
                        "name": "datasets",
                        "bytes": int(21.5 * GIB_B),
                        "files": 420,
                        "subdirs": [
                            {"name": "imagenet_subset", "bytes": int(16.0 * GIB_B), "files": 310},
                            {"name": "cifar_cache", "bytes": int(5.5 * GIB_B), "files": 110},
                        ],
                    },
                    {
                        "name": "cache",
                        "bytes": int(6.5 * GIB_B),
                        "files": 85,
                        "subdirs": [
                            {"name": "hf_hub", "bytes": int(6.5 * GIB_B), "files": 85},
                        ],
                    },
                ],
            },
            "cu_summary": {
                "pool_id": "colab:boss", "estimated": True, "total_cu": 93.7,
                "by_user": {
                    "boss": {"total": 42.5, "pool_job": 40.0, "pool_idle": 2.5},
                    "amy": {"total": 31.8, "pool_job": 30.2, "pool_idle": 1.6},
                    "bob": {"total": 19.4, "pool_job": 18.5, "pool_idle": 0.9},
                },
                "rows": [
                    {"id": 1, "t0": NOW - 3600, "t1": NOW - 1800, "kind": "pool_job", "user": "amy", "project": "proj-a", "job_name": "exp_hot_3", "attempt_id": "att-3", "cu": 5.88},
                    {"id": 2, "t0": NOW - 7200, "t1": NOW - 4800, "kind": "pool_job", "user": "bob", "project": "proj-b", "job_name": "eval_base", "attempt_id": "att-2", "cu": 3.42},
                    {"id": 3, "t0": NOW - 10800, "t1": NOW - 7600, "kind": "pool_job", "user": "boss", "project": "proj-b", "job_name": "pretrain_v2", "attempt_id": "att-1", "cu": 9.15},
                ],
            },
        },
        {
            "pool_id": "colab:amy",
            "owner": "amy",
            "label": "Amy 的个人 Colab 池",
            "members": ["amy"],
            "members_ver": 1,
            "shared": False,
            "is_owner": False,
            "member_weights": {"amy": 1.0},
            "member_cu_7d": {"amy": 0.0},
            "concurrency_mode": "auto",
            "max_concurrent": 1,
            "effective_cap": 1,
            "detected_cap": None,
            "detected_cap_at": None,
            "next_probe_at": None,
            "gpu_order": ["T4", "L4"],
            "high_mem": False,
            "default_timeout_min": 240,
            "default_max_cu": 12.0,
            "idle_release_s": 180,
            "require_drive_sync": False,
            "effective_require_drive_sync": False,
            "queues_count": 0,
            "job_counts": {"queued": 0, "running": 0, "stopping": 0, "done": 6, "failed": 0, "verify": 0},
            "active_leases": 0,
            "balance": 42.0,
            "rate": 0.0,
            "active": 0,
            "updated": NOW - 600,
            "sync_stale": None,
            "expire_at": "2027-01-25",
            "effective_expire_at": "2027-01-25",
            "pre_open": True,
            "lots": [{"cu": 42.0, "exp": NOW + 40 * 86400, "exp_date": "2027-01-25", "pre": False}],
            "next_lot": {"cu": 42.0, "exp": NOW + 40 * 86400, "exp_date": "2027-01-25", "pre": False},
            "provider_online": False,
            "provider_info": {
                "online": False, "reconciled": False, "last_seen": None, "configured": False,
                "drive_scope_level": "none", "drive_share_ready": False, "drive_setup_code": "provider_offline",
                "drive_checked_at": None, "drive_share_protocol": 1,
            },
            "drive_scope_level": "none",
            "drive_share_ready": False,
            "drive_setup_code": "provider_offline",
            "drive_checked_at": None,
            "drive_share_protocol": 1,
            "warm_cards_count": 0,
            "warm_cards": [],
            "adoptable_sessions_count": 0,
            "adoptable_sessions": [],
            "grab_summary": {"waiting": 0, "submitting": 0, "paused": 0, "attention": 0},
            "grab_attention": None,
            "grab_progress": {
                "active": False, "lease_frozen": False, "settings": {"interval_s": 30, "default_wait_h": None},
                "targets": [{"accel": "T4", "high_mem": False}, {"accel": "L4", "high_mem": False}],
                "next_check_at": None, "rate_limit_until": None, "rate_limit_streak": 0,
                "tier_cool": {}, "last_check": None, "tasks": [], "history_count": 0,
            },
            "waiting": [],
            "waiting_total": 0,
            "member_stats": [{"user": "amy", "role": "owner", "cu_total": 14.2, "running": 0, "queued": 0}],
            "drive": {"total_gb": 100.0, "used_gb": 36.0, "free_gb": 64.0, "trash_gb": 0.4, "updated_at": NOW - 600},
            "drive_summary": {
                "shared": 0,
                "trash": int(0.4 * GIB_B),
                "at": NOW - 600,
                "by_user": {"amy": {"bytes": int(35.6 * GIB_B), "in_pool": True, "projects": {"proj-a": int(35.6 * GIB_B)}}},
            },
            "cu_summary": {"pool_id": "colab:amy", "estimated": True, "total_cu": 14.2, "by_user": {"amy": {"total": 14.2}}, "rows": []},
        },
        {
            "pool_id": "colab:carol",
            "owner": "carol",
            "label": "Carol 协作 Colab 池",
            "members": ["carol", "boss"],
            "members_ver": 2,
            "shared": True,
            "is_owner": False,
            "concurrency_mode": "auto",
            "max_concurrent": 5,
            "effective_cap": 5,
            "detected_cap": 0,
            "detected_cap_at": NOW - 20,
            "next_probe_at": NOW + 40,
            "gpu_order": ["L4", "T4"],
            "high_mem": False,
            "default_timeout_min": 240,
            "default_max_cu": None,
            "idle_release_s": 300,
            "require_drive_sync": None,
            "effective_require_drive_sync": True,
            "queues_count": 0,
            "job_counts": {"queued": 0, "running": 0, "stopping": 0, "done": 3, "failed": 0, "verify": 0},
            "active_leases": 0,
            "balance": 58.0,
            "rate": 0.0,
            "active": 0,
            "updated": NOW - 900,
            "sync_stale": None,
            "expire_at": None,
            "effective_expire_at": "2027-02-10",
            "provider_online": True,
            "provider_info": {
                "online": True, "reconciled": True, "last_seen": NOW - 30,
                "drive_scope_level": "app_only", "drive_share_ready": True, "drive_setup_code": "ready",
                "drive_checked_at": NOW - 30, "drive_share_protocol": 1,
            },
            "drive_scope_level": "app_only",
            "drive_share_ready": True,
            "drive_setup_code": "ready",
            "drive_checked_at": NOW - 30,
            "drive_share_protocol": 1,
            "my_drive": {
                "state": "shared", "can_fetch": None, "error_code": None, "updated_at": NOW - 300,
                "folder_id": None, "webViewLink": None,
            },
            "warm_cards_count": 0,
            "warm_cards": [],
            "adoptable_sessions_count": 0,
            "adoptable_sessions": [],
            "grab_summary": {"waiting": 1, "submitting": 0, "paused": 0, "attention": 0},
            "grab_attention": None,
            "grab_progress": {
                "active": True, "lease_frozen": False, "settings": {"interval_s": 30, "default_wait_h": None},
                "targets": [{"accel": "L4", "high_mem": False}, {"accel": "T4", "high_mem": False}],
                "next_check_at": None, "rate_limit_until": None, "rate_limit_streak": 0,
                "tier_cool": {}, "last_check": {"t": NOW - 20, "accel": "L4", "tier": 1},
                "tasks": [
                    {
                        "id": "cg-cap-1", "status": "waiting", "job_name": "eval_cap_01", "project": "proj-b",
                        "targets": [{"accel": "L4", "high_mem": False}, {"accel": "T4", "high_mem": False}],
                        "matched_target": None, "try_count": 1, "err_count": 0,
                        "next_retry_at": None, "last_reason": "session_cap",
                        "last_err": None, "last_note": "账号并发会话已满，池外会话可能占用了名额，稍后重试",
                        "updated_at": NOW - 20, "submit_sent": False,
                    },
                ],
                "history_count": 0,
            },
            "waiting": [],
            "waiting_total": 0,
            "member_stats": [
                {"user": "carol", "role": "owner", "cu_total": 18.0, "running": 0, "queued": 0},
                {"user": "boss", "role": "member", "cu_total": 7.5, "running": 0, "queued": 0},
            ],
            "drive_summary": {"at": NOW - 300},
            "drive_storage": {
                "space_low": True,
                "projects": [
                    {
                        "name": "proj-b",
                        "bytes": int(8.4 * GIB_B),
                        "files": 46,
                        "subdirs": [
                            {"name": "runs", "bytes": int(6.2 * GIB_B), "files": 30},
                            {"name": "eval", "bytes": int(2.2 * GIB_B), "files": 16},
                        ],
                    },
                ],
                "shared_dirs": [
                    {
                        "name": "datasets",
                        "bytes": int(12.0 * GIB_B),
                        "files": 180,
                        "subdirs": [
                            {"name": "bench_v2", "bytes": int(12.0 * GIB_B), "files": 180},
                        ],
                    },
                ],
            },
            "cu_summary": {"pool_id": "colab:carol", "estimated": True, "total_cu": 25.5, "by_user": {"carol": {"total": 18.0}, "boss": {"total": 7.5}}, "rows": []},
        },
    ]
    d["colab_invitation_count"] = 0
    d["_colab_series"] = {
        "colab:boss": {rk: colab_pool_series("colab:boss", rk, members=("boss", "amy", "bob"), now=NOW) for rk in ("24h", "7d", "30d")},
        "colab:amy": {rk: colab_pool_series("colab:amy", rk, members=("amy",), now=NOW) for rk in ("24h", "7d", "30d")},
        "colab:carol": {rk: colab_pool_series("colab:carol", rk, members=("carol", "boss"), now=NOW) for rk in ("24h", "7d", "30d")},
    }
    d["_colab_host"] = {
        "colab:boss": {
            "ok": True, "pool_id": "colab:boss", "is_owner": True,
            "accel_specs": copy.deepcopy(COLAB_ACCEL_SPECS),
            "provider": {"online": True, "reconciled": True, "configured": True, "last_seen": NOW - 12},
            "targets": [{"accel": "A100", "high_mem": True}, {"accel": "L4", "high_mem": False}],
            "grab": {
                "settings": {"interval_s": 30, "default_wait_h": 48},
                "next_check_at": NOW + 185,
                "tasks": [
                    {
                        "id": "cg-wait-1", "status": "waiting", "job_name": "ablation_seed4", "accel": "A100",
                        "try_count": 2, "next_retry_at": NOW + 185,
                        "last_note": "档位 A100:hm 满卡/无余量（412），冷却后顺延/重试",
                    },
                    {
                        "id": "cg-trip-1", "status": "tripped", "job_name": "ablation_seed3", "accel": "A100",
                        "try_count": 3, "err_count": 3,
                        "last_err": "连续 3 次申请 A100 配额不足，已自动暂停等待确认",
                    },
                ],
                "history": [
                    {
                        "id": "cg-done-0", "status": "done", "job_name": "exp_hot_4",
                        "done_at": NOW - 5400, "last_note": "已成功申请 A100 高内存实例并接单",
                    },
                ],
            },
        },
    }
    d["_queue_logs"] = {
        "proj-a|colab:boss|colab.txt|exp_hot_4|att-4|": {
            "text": "[14:02:11] step=120/500 loss=0.412 lr=3.0e-4\n[14:03:05] step=140/500 loss=0.388 lr=3.0e-4\n[14:04:01] step=160/500 loss=0.361 lr=3.0e-4",
            "lines": 3, "online": True, "source": "live", "truncated": False,
            "artifact_dir": "labmon/colab-pools/boss/users/amy/proj-a/runs/exp_hot_4",
        },
    }
    boss, amy, carol = d["colab_pools"]
    boss.update(actions=_owner_actions(), viewer_role="owner")
    for row in boss["waiting"]:
        row["actions"] = dict(move=_action(row.get("lock_reason")), remove=_action(row.get("lock_reason"), confirm=True))
    for row in boss["public_submissions"]:
        row["actions"] = dict(reject=_action(confirm=True))
    for row in (boss["public_submissions"][0], boss["public_submissions"][2]):
        row["actions"]["approve"] = _action()
    amy.update(actions={}, viewer_role="observer")
    carol.update(actions={"leave": _action(confirm=True)}, viewer_role="member")
    host = d["_colab_host"]["colab:boss"]
    host.update(actions=_owner_actions(), viewer_role="owner")
    for group in (boss["grab_progress"], host["grab"]):
        waiting, tripped = group["tasks"]
        waiting.update(actions=dict(try_now=_action(), pause=_action(confirm=True), cancel=_action(confirm=True)),
                       attention=dict(required=False, reason=None))
        tripped.update(actions=dict(resume=_action(), pause=_action(confirm=True), cancel=_action(confirm=True)),
                       attention=dict(required=True, reason="tripped"))
    busy, idle = boss["warm_cards"]
    busy["actions"] = dict(stop=_action(confirm=True), stop_release=_action(confirm=True))
    idle["actions"] = dict(release=_action(confirm=True))
    cli, web, pending = boss["manual_sessions"]
    for item in (cli, web):
        item["actions"] = dict(adopt=_action(), stop=_action(confirm=True))
    pending.update(stop_pending=True, actions=dict(adopt=_action("手工实例正在停止"), stop=_action("手工实例正在停止", confirm=True)))
    return d


def overview_colab_guard():
    """#1214 Colab 供给健康、离线冻结、结果抢救、恢复核对与成员视图边界合成预览快照。"""
    d = overview_colab()
    base_boss = copy.deepcopy(d["colab_pools"][0])
    base_carol = copy.deepcopy(d["colab_pools"][2])

    p_rescue = copy.deepcopy(base_boss)
    p_rescue.update({
        "pool_id": "colab:rescue",
        "owner": "boss",
        "label": "结果抢救演示池",
        "provider_online": False,
        "provider_status": "offline",
        "provider_frozen": True,
        "lease_frozen": False,
        "managed_unconfirmed": 2,
        "guarded_count": 1,
        "rescue_count": 1,
        "rescue_until": NOW + 1080,
        "rescue_hard_until": NOW + 1380,
        "supply_alert": "rescuing",
        "provider_info": {"online": False, "reconciled": False, "last_seen": NOW - 240, "configured": True, "guard_version": 1, "sessions_complete": True},
        "grab_attention": None,
        "warm_cards_count": 0,
        "warm_cards": [
            {
                "host_id": "colab-rescue-01", "instance_id": "inst-rescue-01", "session_name": "labmon-pool-boss-r1",
                "accel": "A100", "high_mem": True, "state": "draining_release", "reuse_count": 2,
                "project": "proj-a", "jobs_name": "colab.txt", "job_name": "exp_sync_fail", "submitted_by": "boss",
                "attempt_id": "att-r1", "kill_stage": None, "started_at": NOW - 3600, "cu_rate": 11.77,
                "guard_version": 1, "guard_state": "rescuing", "result_state": "failed",
                "guard_reason": "drive_auth_expired", "rescue_started_at": NOW - 420,
                "rescue_until": NOW + 1080, "rescue_hard_until": NOW + 1380,
            },
            {
                "host_id": "colab-legacy-02", "instance_id": "inst-legacy-02", "session_name": "labmon-pool-boss-r2",
                "accel": "T4", "high_mem": False, "state": "busy", "reuse_count": 1,
                "project": "proj-a", "jobs_name": "colab.txt", "job_name": "exp_old_vm", "submitted_by": "amy",
                "attempt_id": "att-r2", "kill_stage": None, "started_at": NOW - 1800, "cu_rate": 1.96,
                "guard_version": None, "guard_state": None, "result_state": "unknown",
            },
        ],
    })

    p_offline = copy.deepcopy(base_boss)
    p_offline.update({
        "pool_id": "colab:offrisk",
        "owner": "boss",
        "label": "供给离线有卡告警池",
        "provider_online": False,
        "provider_status": "offline",
        "provider_frozen": True,
        "lease_frozen": False,
        "managed_unconfirmed": 2,
        "guarded_count": 2,
        "rescue_count": 0,
        "rescue_until": None,
        "rescue_hard_until": None,
        "supply_alert": "offline",
        "provider_info": {"online": False, "reconciled": False, "last_seen": NOW - 320, "configured": True, "guard_version": 1, "sessions_complete": True},
        "grab_attention": None,
    })

    p_reconcile = copy.deepcopy(base_boss)
    p_reconcile.update({
        "pool_id": "colab:reconcile",
        "owner": "boss",
        "label": "恢复核对中演示池",
        "provider_online": False,
        "provider_status": "reconciling",
        "provider_frozen": False,
        "lease_frozen": False,
        "managed_unconfirmed": 0,
        "guarded_count": 0,
        "rescue_count": 0,
        "rescue_until": None,
        "rescue_hard_until": None,
        "supply_alert": "reconciling",
        "provider_info": {"online": True, "reconciled": False, "last_seen": NOW - 5, "configured": True, "guard_version": 1, "sessions_complete": False},
        "warm_cards": [],
        "warm_cards_count": 0,
        "grab_attention": None,
        "grab_progress": {"active": False, "lease_frozen": False, "settings": {"interval_s": 30, "default_wait_h": None}, "targets": [], "next_check_at": None, "rate_limit_until": None, "rate_limit_streak": 0, "tier_cool": {}, "last_check": None, "tasks": [], "history_count": 0},
    })

    p_member_off = copy.deepcopy(base_carol)
    p_member_off.update({
        "pool_id": "colab:memberoff",
        "owner": "carol",
        "label": "成员视角离线共享池",
        "is_owner": False,
        "provider_online": False,
        "provider_status": "offline",
        "provider_frozen": True,
        "lease_frozen": False,
        "provider_info": {"online": False, "reconciled": False, "last_seen": NOW - 300, "guard_version": 1, "sessions_complete": True},
    })
    for owner_key in ("managed_unconfirmed", "guarded_count", "rescue_count", "rescue_until", "rescue_hard_until", "supply_alert"):
        p_member_off.pop(owner_key, None)

    d["colab_pools"] = [p_rescue, p_offline, p_reconcile, p_member_off]
    d["colab_invitation_count"] = 0
    d["_colab_series"] = {
        p["pool_id"]: {rk: colab_pool_series(p["pool_id"], rk, members=tuple(p["members"]), now=NOW) for rk in ("24h", "7d", "30d")}
        for p in d["colab_pools"]
    }
    d["_colab_host"] = {
        "colab:rescue": {
            "ok": True, "pool_id": "colab:rescue", "is_owner": True,
            "provider_online": False, "provider_status": "offline", "provider_frozen": True, "lease_frozen": False,
            "managed_unconfirmed": 2, "guarded_count": 1, "rescue_count": 1,
            "rescue_until": NOW + 1080, "rescue_hard_until": NOW + 1380, "supply_alert": "rescuing",
            "provider": {"online": False, "reconciled": False, "configured": True, "last_seen": NOW - 240, "guard_version": 1, "sessions_complete": True},
            "targets": [{"accel": "A100", "high_mem": True}],
            "grab": {
                "lease_frozen": False,
                "settings": {"interval_s": 30, "default_wait_h": None},
                "next_check_at": None,
                "tasks": [{"id": "cg-r-1", "status": "waiting", "job_name": "next_job", "accel": "A100", "try_count": 1}],
                "history": [],
            },
        },
        "colab:memberoff": {
            "ok": True, "pool_id": "colab:memberoff", "is_owner": False,
            "provider_online": False, "provider_status": "offline", "provider_frozen": True, "lease_frozen": False,
            "provider": {"online": False, "reconciled": False, "last_seen": NOW - 300, "guard_version": 1, "sessions_complete": True},
            "targets": [{"accel": "L4", "high_mem": False}],
            "grab": {"lease_frozen": False, "settings": {"interval_s": 30, "default_wait_h": None}, "next_check_at": None, "tasks": [], "history": []},
        },
    }
    for pool in (p_rescue, p_offline):
        pool["actions"]["sync"] = _action("供给端离线")
        pool["grab_progress"]["tasks"][0]["actions"]["try_now"] = _action("供给端离线，已自动冻结")
        for item in pool["manual_sessions"]:
            item["actions"] = dict(adopt=_action("供给端离线"), stop=_action("供给端离线", confirm=True))
    d["_colab_host"]["colab:rescue"]["actions"] = p_rescue["actions"]
    d["_colab_host"]["colab:rescue"]["grab"]["tasks"][0]["actions"] = dict(try_now=_action("供给端离线，已自动冻结"))
    return d


def overview_colab_supply():
    """五个空池共用真实供给判定。_colab_supply 仅供测试核对巡检结果，不放进池接口。"""
    from labmon.colab_pool import guard, provider, quota
    d = overview_ephemeral()
    d.update(colab_pools=[], _colab_host={}, _colab_supply={}, _colab_series={}, colab_invitation_count=0)
    for pid, label, age, latched, since, rate, kind in (
        ("colab:latched", "重连仍冻结", 5, True, NOW - 40, 0, None),
        ("colab:unchecked", "会话核对失败", 5, False, NOW - 180, 0, None),
        ("colab:history", "历史统计过期", 300, False, None, 13.1, None),
        ("colab:stats_auth", "OAuth 需重登", 5, False, None, 0, "auth"),
        ("colab:stats_proxy", "代理故障统计连续失败", 5, False, None, 0, "proxy"),
    ):
        status = dict(configured=True, last_seen=NOW-age, last_valid_heartbeat_at=NOW-age,
                      offline_latched=latched, unreconciled_since=since, reconciled=since is None,
                      guard_version=1, sessions_complete=since is None)
        health = guard.provider_health(status, now=NOW)
        info = dict(status, online=health.online, reconciled=health.reconciled)
        info.pop("last_valid_heartbeat_at")
        grab = dict(warm_cards={}, supply={})
        provider._advance_supply_alert(pid, grab, status, NOW)
        d["_colab_supply"][pid] = grab["supply"]
        usage = dict(rate=rate, active=int(rate > 0), updated=NOW - (2100 if rate else 15))
        if kind:
            usage["updated"] = NOW - 1000
            sample = guard.stats_sample(None, usage["updated"], ok=True)
            for offset in ((10,) if kind == "auth" else (190, 130, 10)):
                sample = guard.stats_sample(sample, NOW - offset, ok=False, kind=kind)
            drive = guard.stats_sample(None, NOW - 10, ok=True)
            info["stats_health"] = guard.stats_health_view(dict(usage=sample, drive=drive), now=NOW)
            usage["stats_health"] = info["stats_health"]
        actions = _owner_actions()
        if not health.online:
            actions["sync"] = _action("供给端离线")
        targets = [dict(accel="L4", high_mem=False)]
        progress = dict(active=False, lease_frozen=False, settings=dict(interval_s=30, default_wait_h=None),
                        tasks=[], targets=targets, history_count=0, next_check_at=None)
        common = dict(pool_id=pid, is_owner=True, viewer_role="owner", actions=actions,
                      **guard.guard_view(pid, grab, health, now=NOW, is_owner=True),
                      **usage, sync_stale=quota.colab_sync_stale(usage, 0, NOW), grab_progress=progress,
                      manual_sessions=[], adoptable_sessions=[], warm_cards=[], accel_specs=COLAB_ACCEL_SPECS)
        d["colab_pools"].append(dict(common, owner="boss", label=label, role="owner", members=["boss"], shared=False,
                                     provider_info=info, balance=60, max_concurrent=1, effective_cap=1, effective_targets=targets,
                                     warm_cards_count=0, active_leases=0, manual_online=[], adoptable_sessions_count=0,
                                     grab_attention=None, queues_count=0, job_counts=dict(queued=0, running=0),
                                     waiting=[], waiting_total=0, member_stats=[]))
        d["_colab_host"][pid] = dict(common, ok=True, targets=targets, grab=dict(progress, history=[]),
                                     provider=dict(info, last_valid_heartbeat_at=NOW-age, age_s=age, sessions=[]))
        d["_colab_series"][pid] = {k: colab_pool_series(pid, k, members=("boss",)) for k in ("24h", "7d", "30d")}
    _launch_cancel_preview(d)
    return d


def _launch_cancel_preview(d):
    """沿用 colab_supply 的预览入口，独立展示预约核对和撤单进度。"""
    from labmon.colab_pool.queue import reservation_fields, waiting_actions
    pid = "colab:cancel"
    pool = copy.deepcopy(d["colab_pools"][-1])
    info = pool["provider_info"]
    info.pop("stats_health", None)
    pool.pop("stats_health", None)
    pool.update(pool_id=pid, label="冷启动撤单演示池", active=3, active_leases=3, queues_count=1,
                warm_cards_count=3, job_counts=dict(queued=2, running=1), max_concurrent=3, effective_cap=3, waiting_total=2)
    for rank, name in enumerate(("hold_demo", "cancel_demo", "running_demo"), 1):
        running = rank == 3
        fields = reservation_fields(dict(state="reconcile_hold", launch_cancel=rank == 2), running=running)
        actions = dict(release=_action("实例正在使用", confirm=True), stop=_action(None if running else "尚未确认运行", confirm=True))
        jid = 8200 + rank
        if not running:
            waiting = waiting_actions(None, None, "boss", fields["reservation_state"])
            actions["cancel_reservation"] = waiting["cancel_reservation"]
            pool["waiting"].append(dict(job_id=jid, name=name, user="boss", project="proj-a", queue="colab.txt",
                                        pool_id=pid, pool_label=pool["label"], pool_rank=rank, status="launching", state="launching",
                                        locked=True, lock_reason=waiting["move"]["reason"], why=fields["reservation_reason"],
                                        accel="L4", gpu_n=1, since=NOW-360, actions=waiting, **fields))
        pool["warm_cards"].append(dict(job_id=jid, host_id=f"colab-cancel-{rank}", session_name=f"labmon-pool-boss-demo{rank}",
                                       instance_id=f"inst-demo-{rank}", attempt_id=f"att-demo-{rank}", accel="L4",
                                       project="proj-a", jobs_name="colab.txt", job_name=name, submitted_by="boss",
                                       state="busy" if running else "reconcile_hold", started_at=NOW-180, actions=actions,
                                       **({} if running else dict(hold_from="launch_timeout")), **fields))
    d["colab_pools"].append(pool)
    d["_colab_host"][pid] = dict(pool, ok=True, provider=info, targets=pool["effective_targets"], grab=pool["grab_progress"])


def overview_colab_invite(*, shared=True):
    """#1216：Colab 池邀请确认、接受填邮箱、三分区成员管理、双后端分级授权与共享状态合成预览快照。"""
    import copy
    d = overview_colab()
    base_boss = copy.deepcopy(d["colab_pools"][0])
    base_carol = copy.deepcopy(d["colab_pools"][2])

    p_boss = copy.deepcopy(base_boss)
    p_boss["members"] = ["boss", "amy", "bob", "claire"]
    p_boss["member_weights"] = {"boss": 2.0, "amy": 1.0, "bob": 0.5, "claire": 1.0}

    p_app = copy.deepcopy(base_boss)
    p_app.update({
        "pool_id": "colab:alice",
        "owner": "boss",
        "label": "Boss 精简授权池",
        "members": ["boss", "amy"],
        "member_weights": {"boss": 1.0, "amy": 1.0},
        "drive_scope_level": "app_only",
        "drive_share_ready": True,
        "drive_setup_code": "ready",
        "drive_checked_at": NOW - 45,
        "drive_share_protocol": 1,
        "provider_info": {
            "online": True, "reconciled": True, "last_seen": NOW - 45, "configured": True,
            "guard_version": 1, "sessions_complete": True,
            "drive_scope_level": "app_only", "drive_share_ready": True, "drive_setup_code": "ready",
            "drive_checked_at": NOW - 45, "drive_share_protocol": 1,
        },
        "warm_cards_count": 0,
        "warm_cards": [],
        "waiting": [],
        "waiting_total": 0,
        "grab_summary": {"waiting": 0, "submitting": 0, "paused": 0, "attention": 0},
        "grab_attention": None,
    })

    p_legacy = copy.deepcopy(p_app)
    p_legacy.update({
        "pool_id": "colab:legacy",
        "label": "Boss 旧版供给端池",
        "drive_scope_level": "none",
        "drive_share_ready": False,
        "drive_setup_code": "upgrade_required",
        "drive_checked_at": NOW - 120,
        "drive_share_protocol": 0,
        "provider_info": {
            "online": True, "reconciled": True, "last_seen": NOW - 120, "configured": True,
            "guard_version": 1, "sessions_complete": True,
            "drive_scope_level": "none", "drive_share_ready": False, "drive_setup_code": "upgrade_required",
            "drive_checked_at": NOW - 120, "drive_share_protocol": 0,
        },
    })

    p_shared = copy.deepcopy(base_carol)
    p_shared.update({
        "pool_id": "colab:carol",
        "owner": "carol",
        "label": "Carol 协作共享池",
        "is_owner": False,
        "drive_scope_level": "full",
        "drive_share_ready": True,
        "drive_setup_code": "ready",
        "drive_checked_at": NOW - 20,
        "drive_share_protocol": 1,
        "my_drive": {
            "state": "shared", "can_fetch": None, "error_code": None, "updated_at": NOW - 600,
            "folder_id": "fld-carol-boss-1",
            "webViewLink": "https://drive.google.com/drive/folders/fld-carol-boss-1",
        },
    })

    p_need_email = copy.deepcopy(p_shared)
    p_need_email.update({
        "pool_id": "colab:frank",
        "owner": "frank",
        "label": "Frank 缺邮箱池",
        "members": ["frank", "boss"],
        "my_drive": {
            "state": "needs_email", "can_fetch": False, "error_code": "needs_email", "updated_at": NOW - 300,
            "folder_id": None, "webViewLink": None,
        },
    })

    p_grant_fail = copy.deepcopy(p_shared)
    p_grant_fail.update({
        "pool_id": "colab:grace",
        "owner": "grace",
        "label": "Grace 共享异常池",
        "members": ["grace", "boss"],
        "drive_scope_level": "app_only",
        "my_drive": {
            "state": "grant_failed", "can_fetch": False, "error_code": "recipient_invalid", "updated_at": NOW - 120,
            "folder_id": None, "webViewLink": None,
        },
    })

    d["colab_pools"] = [p_boss, p_app, p_legacy, p_shared, p_need_email, p_grant_fail]
    d["colab_invitation_count"] = 2
    d["_google_email"] = "boss@example.test"
    d["_colab_invitations"] = [
        {"invite_id": "inv-501", "pool_id": "colab:dave", "label": "Dave 共享 A100 池", "invited_at": NOW - 900, "status": "pending"},
        {"invite_id": "inv-502", "pool_id": "colab:erin", "label": "Erin 视觉训练池", "invited_at": NOW - 3600, "status": "pending"},
    ]
    d["_colab_members"] = {
        "colab:boss": {
            "ok": True,
            "pool_id": "colab:boss",
            "owner": "boss",
            "is_owner": True,
            "read_only": False,
            "drive_share_ready": True,
            "drive_scope_level": "full",
            "drive_setup_code": "ready",
            "drive_checked_at": NOW - 15,
            "drive_share_protocol": 1,
            "active": [
                {"user": "boss", "role": "owner", "weight": 2.0, "joined_at": NOW - 86400 * 30, "google_email": "boss@example.test", "drive_share": None},
                {"user": "amy", "role": "member", "weight": 1.0, "joined_at": NOW - 86400 * 10, "google_email": "amy@example.test",
                 "drive_share": {"state": "shared", "can_fetch": None, "error_code": None, "updated_at": NOW - 3600, "can_retry": False}},
                {"user": "bob", "role": "member", "weight": 0.5, "joined_at": NOW - 86400 * 5, "google_email": "bob@example.test",
                 "drive_share": {"state": "grant_failed", "can_fetch": False, "error_code": "recipient_invalid", "updated_at": NOW - 180, "can_retry": True}},
                {"user": "claire", "role": "member", "weight": 1.0, "joined_at": NOW - 86400 * 2, "google_email": None,
                 "drive_share": {"state": "needs_email", "can_fetch": False, "error_code": "needs_email", "updated_at": NOW - 120, "can_retry": False}},
            ],
            "pending": [
                {"invite_id": "inv-601", "user": "helen", "invited_at": NOW - 720, "status": "pending"},
            ],
            "revocations": [
                {"user": "ivan", "drive_share": {"state": "revoke_failed", "error_code": "rate_limited", "updated_at": NOW - 300, "can_retry": True}},
                {"user": "judy", "drive_share": {"state": "revoked", "error_code": "external_access", "updated_at": NOW - 900, "can_retry": False}},
            ],
        },
    }
    d["_colab_series"] = {
        p["pool_id"]: {rk: colab_pool_series(p["pool_id"], rk, members=tuple(p["members"]), now=NOW) for rk in ("24h", "7d", "30d")}
        for p in d["colab_pools"]
    }
    if shared:
        p_boss["member_cu_7d"]["claire"] = 0.0
        p_boss["member_cu_limit"] = 50
        _shared_colab_preview(d)
    return d


def overview_colab_drive_probe(code="network"):
    """独立预览网络波动或授权过期时的池卡、供给端和成员公共目录。"""
    from labmon.colab_pool import sharing
    d = overview_colab_invite(shared=False)
    pid = "colab:boss"
    pool = d["colab_pools"][0]
    d["colab_pools"] = [pool]
    members = d["_colab_members"][pid]
    report = sharing.capabilities(dict(sharing.HOST_PROTOCOLS, drive_setup_code=code, drive_checked_at=NOW - 12))
    for row in (pool, pool["provider_info"], d["_colab_host"][pid]["provider"], members):
        row.update(report)
    for member in members["active"]:
        if member["user"] in ("amy", "bob"):
            member["public_share"] = dict(state="waiting_setup", error_code=report["drive_public_code"], can_retry=False)
    return d


def overview_colab_drive_probe_expired():
    return overview_colab_drive_probe("token_expired")


def overview_colab_auto_sync():
    """#1219：Colab 池供给端全自动三段 Drive 同步、同步就绪/未就绪、排队阻塞原因、热卡多阶段（正常上传不误报抢救）与成员 AI 推拉预览。"""
    d = overview_colab_invite(shared=False)
    pools = d["colab_pools"]
    p_boss = copy.deepcopy(pools[0])
    p_boss.update({
        "label": "Boss 全自动同步池",
        "sync_protocol": 1,
        "drive_sync_ready": True,
        "drive_share_ready": True,
        "drive_scope_level": "full",
        "drive_setup_code": "ready",
        "drive_share_protocol": 1,
        "effective_require_drive_sync": True,
        "rescue_count": 1,
        "supply_alert": "rescuing",
        "rescue_until": NOW + 900,
        "rescue_hard_until": NOW + 1200,
        "provider_info": {
            **(p_boss.get("provider_info") or {}),
            "sync_protocol": 1, "drive_sync_ready": True, "drive_share_ready": True,
            "drive_scope_level": "full", "drive_setup_code": "ready", "drive_share_protocol": 1,
            "guard_version": 1, "sessions_complete": True, "online": True, "reconciled": True,
        },
        "warm_cards_count": 4,
        "warm_cards": [
            {
                "host_id": "colab-l4-prep", "instance_id": "inst-sync-prep", "session_name": "pool-boss-prep",
                "accel": "L4", "high_mem": False, "state": "start_pending", "reuse_count": 2,
                "project": "proj-b", "jobs_name": "colab.txt", "job_name": "train_prep", "submitted_by": "boss",
                "attempt_id": "att-sync-prep", "started_at": NOW - 40, "cu_rate": 4.82,
                "guard_version": 1, "guard_state": "active", "result_state": "unknown", "drive_stage": "preparing",
            },
            {
                "host_id": "colab-a100-ckpt", "instance_id": "inst-sync-ckpt", "session_name": "pool-boss-ckpt",
                "accel": "A100", "high_mem": True, "state": "busy", "reuse_count": 3,
                "project": "proj-b", "jobs_name": "colab.txt", "job_name": "train_ckpt", "submitted_by": "boss",
                "attempt_id": "att-sync-ckpt", "started_at": NOW - 2400, "cu_rate": 11.77,
                "timeout_min": 240, "max_cu": 25.0, "est_cu": 7.8,
                "guard_version": 1, "guard_state": "active", "result_state": "pending", "drive_stage": "pushing_ckpt",
            },
            {
                "host_id": "colab-l4-out", "instance_id": "inst-sync-out", "session_name": "pool-boss-out",
                "accel": "L4", "high_mem": False, "state": "busy", "reuse_count": 1,
                "project": "proj-a", "jobs_name": "colab.txt", "job_name": "train_pushing", "submitted_by": "amy",
                "attempt_id": "att-sync-out", "started_at": NOW - 1500, "cu_rate": 4.82,
                "guard_version": 1, "guard_state": "active", "result_state": "pending", "drive_stage": "pushing_out",
            },
            {
                "host_id": "colab-t4-res", "instance_id": "inst-sync-res", "session_name": "pool-boss-res",
                "accel": "T4", "high_mem": False, "state": "busy", "reuse_count": 1,
                "project": "proj-b", "jobs_name": "colab.txt", "job_name": "train_rescue", "submitted_by": "boss",
                "attempt_id": "att-sync-res", "started_at": NOW - 3200, "cu_rate": 1.96,
                "guard_version": 1, "guard_state": "rescuing", "result_state": "failed", "drive_stage": "rescuing",
                "guard_reason": "drive_auth_expired", "rescue_started_at": NOW - 600,
                "rescue_until": NOW + 900, "rescue_hard_until": NOW + 1200,
            },
        ],
        "waiting_total": 6,
        "waiting": [
            {
                "job_id": 201, "project": "proj-b", "queue": "colab.txt", "name": "train_prep_q", "user": "boss",
                "status": "queued", "state": "queued", "locked": True, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 1, "accel": "L4", "gpu_n": 1, "since": NOW - 90,
                "drive_stage": "preparing", "why": "正在准备本次输入与断点",
            },
            {
                "job_id": 202, "project": "proj-a", "queue": "colab.txt", "name": "eval_bind_wait", "user": "amy",
                "status": "queued", "state": "queued", "locked": False, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 2, "eta_state": "blocked", "accel": "T4", "gpu_n": 1, "since": NOW - 300,
                "drive_block_reason": "drive_binding_pending", "why": "请检查供给端完整 Drive 授权与本人目录绑定",
            },
            {
                "job_id": 203, "project": "proj-b", "queue": "colab.txt", "name": "bad_hint_job", "user": "boss",
                "status": "queued", "state": "queued", "locked": False, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 3, "eta_state": "blocked", "accel": "CPU", "gpu_n": 0, "since": NOW - 240,
                "drive_block_reason": "invalid_drive",
            },
            {
                "job_id": 204, "project": "proj-b", "queue": "colab.txt", "name": "need_full_auth", "user": "boss",
                "status": "queued", "state": "queued", "locked": False, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 4, "eta_state": "blocked", "accel": "L4", "gpu_n": 1, "since": NOW - 180,
                "drive_block_reason": "drive_auth_upgrade_required",
            },
            {
                "job_id": 205, "project": "proj-b", "queue": "colab.txt", "name": "wait_sync_recover", "user": "boss",
                "status": "queued", "state": "queued", "locked": False, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 5, "eta_state": "blocked", "accel": "L4", "gpu_n": 1, "since": NOW - 120,
                "drive_block_reason": "drive_not_ready",
            },
            {
                "job_id": 206, "project": None, "queue": None, "name": None, "user": "bob",
                "status": "queued", "state": "queued", "locked": False, "pool_id": "colab:boss", "pool_label": "Boss 全自动同步池",
                "pool_rank": 6, "eta_state": "blocked", "accel": "T4", "gpu_n": 1, "since": NOW - 60,
                "why": "暂未满足调度条件",
            },
        ],
    })

    p_owner_partial = copy.deepcopy(pools[1])
    p_owner_partial.update({
        "pool_id": "colab:boss-app",
        "owner": "boss",
        "label": "Boss 仅共享未开自动同步池",
        "is_owner": True,
        "members": ["boss", "amy"],
        "sync_protocol": 1,
        "drive_sync_ready": False,
        "drive_share_ready": True,
        "drive_scope_level": "app_only",
        "drive_setup_code": "ready",
        "drive_share_protocol": 1,
        "provider_online": True,
        "provider_status": "online",
        "provider_info": {
            "online": True, "reconciled": True, "last_seen": NOW - 20, "configured": True,
            "guard_version": 1, "sessions_complete": True,
            "sync_protocol": 1, "drive_sync_ready": False, "drive_share_ready": True,
            "drive_scope_level": "app_only", "drive_setup_code": "ready", "drive_share_protocol": 1,
        },
    })

    p_member_ready = copy.deepcopy(pools[3])
    p_member_ready.update({
        "pool_id": "colab:carol",
        "owner": "carol",
        "label": "Carol 自动同步共享池",
        "is_owner": False,
        "members": ["carol", "boss", "amy"],
        "sync_protocol": 1,
        "drive_sync_ready": True,
        "drive_share_ready": True,
        "drive_scope_level": "full",
        "drive_setup_code": "ready",
        "drive_share_protocol": 1,
        "effective_require_drive_sync": True,
        "provider_info": {
            "online": True, "reconciled": True, "last_seen": NOW - 15,
            "guard_version": 1, "sessions_complete": True,
            "sync_protocol": 1, "drive_sync_ready": True, "drive_share_ready": True,
            "drive_scope_level": "full", "drive_setup_code": "ready", "drive_share_protocol": 1,
        },
        "my_drive": {
            "state": "shared", "can_fetch": None, "error_code": None, "updated_at": NOW - 300,
            "folder_id": "fld-carol-sync-1",
            "webViewLink": "https://drive.google.com/drive/folders/fld-carol-sync-1",
        },
    })

    d["colab_pools"] = [p_boss, p_owner_partial, p_member_ready]
    d["colab_invitation_count"] = 0
    d["_colab_invitations"] = []
    d["_colab_series"] = {
        p["pool_id"]: {rk: colab_pool_series(p["pool_id"], rk, members=tuple(p["members"]), now=NOW) for rk in ("24h", "7d", "30d")}
        for p in d["colab_pools"]
    }
    return d


def project_colab_auto_sync():
    """#1219：项目页 Colab 池任务 drive_result 全状态、AI 优先复制取回命令、失败可交付与非本人/撤权脱敏快照。"""
    d = project_ephemeral()
    pool_id = "colab:boss"
    lane_id = f"{pool_id}:colab.txt"
    d["hosts"] = [
        {
            "id": pool_id, "label": "Boss 全自动同步池", "pool": True, "ephemeral": True,
            "colab_pool": pool_id, "type": "colab_pool", "ok": True, "error": None,
            "stale": False, "last_ok": NOW - 10, "returned": None, "gpus": [], "mounts": [], "checks": [],
        },
        *d["hosts"],
    ]
    d["lanes"] = [
        {
            "id": lane_id, "label": "colab.txt", "host": pool_id, "type": "colab_pool",
            "root": "/tmp/labmon/colab", "queue": "colab.txt", "pool": True, "shared": pool_id,
            "managed": True, "alive": True, "missing": False, "stale": False, "started": True,
            "paused": None, "waiting": None, "dep": None, "par": 4, "running_n": 3,
            "bad": {}, "cycles": [], "holding": False, "has_hold": False, "prep": False, "overrun": False,
            "consumers": [], "total": 11, "done": 5, "failed": 3, "unfinished": 3, "no_gpu": 1, "eta_ts": None,
        },
        *d["lanes"],
    ]
    d["groups"] = [
        {"id": "train_", "label": "train_", "color": "#2563eb", "total": 11, "done": 5, "running": 3, "queued": 0, "failed": 3, "eta_ts": NOW + 2400, "ratios": []},
        *d["groups"],
    ]
    d["jobs"] = [
        {
            "id": "train_ok", "job_id": 101, "attempt_id": "att-101", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "done", "hold": False,
            "start_ts": NOW - 3600, "end_ts": NOW - 1800, "actual_min": 30.0, "est_min": 30.0, "dur_min": 30.0,
            "rc": 0, "last_line": "epoch 20/20 acc=0.942",
            "drive_result": {
                "state": "confirmed", "confirmed_at": NOW - 1780, "relative_dir": "projects/proj-b/runs/101",
                "folder_id": "fld-run-101", "webViewLink": "https://drive.google.com/drive/folders/fld-run-101",
                "generation": "g1", "run_id": "inst-101",
                "fetch_command": "labmon colab drive fetch colab:boss --project proj-b --job 101 --attempt-id att-101 --dst ./results",
            },
        },
        {
            "id": "train_fail_logged", "job_id": 102, "attempt_id": "att-102", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "failed", "hold": False,
            "start_ts": NOW - 3000, "end_ts": NOW - 2100, "actual_min": 15.0, "est_min": 30.0, "dur_min": 30.0,
            "rc": 1, "last_line": "RuntimeError: CUDA out of memory",
            "drive_result": {
                "state": "confirmed", "confirmed_at": NOW - 2080, "relative_dir": "projects/proj-b/runs/102",
                "folder_id": "fld-run-102", "webViewLink": "https://drive.google.com/drive/folders/fld-run-102",
                "generation": "g1", "run_id": "inst-102",
                "fetch_command": "labmon colab drive fetch colab:boss --project proj-b --job 102 --attempt-id att-102 --dst ./results",
            },
        },
        {
            "id": "train_pushing", "job_id": 103, "attempt_id": "att-103", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "running", "hold": False,
            "start_ts": NOW - 1500, "elapsed_min": 25.0, "est_min": 30.0, "dur_min": 30.0,
            "eta_ts": NOW + 300, "remaining_min": 5.0, "eta_source": "估时", "last_line": "saving final outputs",
            "drive_result": {"state": "pushing_out"},
        },
        {
            "id": "train_ckpt", "job_id": 104, "attempt_id": "att-104", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "running", "hold": False,
            "start_ts": NOW - 1200, "elapsed_min": 20.0, "est_min": 60.0, "dur_min": 60.0,
            "eta_ts": NOW + 2400, "remaining_min": 40.0, "eta_source": "进度", "progress": [20, 60],
            "drive_result": {"state": "pushing_ckpt"},
        },
        {
            "id": "train_prep", "job_id": 105, "attempt_id": "att-105", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "running", "hold": False,
            "start_ts": NOW - 60, "elapsed_min": 1.0, "est_min": 40.0, "dur_min": 40.0,
            "eta_ts": NOW + 2340, "remaining_min": 39.0, "eta_source": "估时",
            "drive_result": {"state": "preparing"},
        },
        {
            "id": "train_rescue", "job_id": 106, "attempt_id": "att-106", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "failed", "hold": False,
            "start_ts": NOW - 2400, "end_ts": NOW - 900, "actual_min": 25.0, "rc": 0,
            "drive_result": {"state": "rescuing", "error_code": "drive_auth_expired"},
        },
        {
            "id": "train_expired", "job_id": 107, "attempt_id": "att-107", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "done", "hold": False,
            "start_ts": NOW - 7200, "end_ts": NOW - 4800, "actual_min": 40.0, "rc": 0,
            "drive_result": {"state": "expired", "error_code": "result_unconfirmed"},
        },
        {
            "id": "train_not_started", "job_id": 108, "attempt_id": "att-108", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "failed", "hold": False,
            "start_ts": NOW - 500, "end_ts": NOW - 480, "actual_min": 0.3, "rc": 125,
            "drive_result": {"state": "not_started", "error_code": "prepare_failed"},
        },
        {
            "id": "train_off", "job_id": 109, "attempt_id": "att-109", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "done", "hold": False,
            "start_ts": NOW - 1100, "end_ts": NOW - 1050, "actual_min": 0.8, "rc": 0, "gpu_n": 0,
            "last_line": "42",
            "drive_result": {"state": "off"},
        },
        {
            "id": "train_redacted", "job_id": 110, "attempt_id": "att-110", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "done", "hold": False,
            "start_ts": NOW - 5000, "end_ts": NOW - 4000, "actual_min": 16.7, "rc": 0,
            "drive_result": {"state": "confirmed", "confirmed_at": NOW - 3990},
        },
        {
            "id": "train_legacy", "job_id": 111, "attempt_id": "att-111", "pool_id": pool_id,
            "lane": lane_id, "host": pool_id, "group": "train_", "status": "done", "hold": False,
            "start_ts": NOW - 9000, "end_ts": NOW - 8200, "actual_min": 13.3, "rc": 0,
            "last_line": "legacy run done",
        },
        *d["jobs"],
    ]
    return d


def _member_colors_palette():
    """#1251/#1266：经后端唯一算法 resolve_person_colors / resolve_project_colors 协同生成 member_colors 预览色表（零旧色硬编码）。"""
    from labmon import config as CF

    base_people = ["BOSS", "Carol", "ME", "OWNER", "PERSON3"]
    active = ("Carol", "ME", "OWNER", "PERSON3")
    pcols = CF.resolve_person_colors(base_people, base_people, priority_people=active)
    proj_rows = [{"id": "proj-a"}, {"id": "proj-b"}, {"id": "proj-member"}, {"id": "proj-carol"}]
    proj_people = {"proj-a": "OWNER", "proj-b": "BOSS", "proj-member": "PERSON3", "proj-carol": "Carol"}
    proj_cols = CF.resolve_project_colors(proj_rows, pcols, project_people=proj_people)
    return pcols, proj_cols


def overview_member_colors():
    """#1235/#1251：普通用户与管理员双视角全站成员唯一高对比配色 + 项目锚定所属人主色 + 在跑明文进度 done/total + 无名灰斜纹对照合成预览快照。"""
    import copy
    d = copy.deepcopy(overview())
    h0 = d["hosts"][0]
    h0["pool_id"] = "shared"
    h0["pool_label"] = "共有算力池"
    st = h0["status"]
    gpus = st["info"]["gpus"]
    g0, g1 = gpus[0], gpus[1]
    g0["used"] = 29716.0
    g1["used"] = 20480.0
    g1["util"] = 78

    bob_run = {
        "kind": "queue", "queue": "jobs/member.txt", "root": "/data/bob/proj-member", "project": "proj-member",
        "name": "member_train_s1", "pid": 2091, "gpus": [g1["uuid"]], "tag": None, "hold": False, "excl": None,
        "cmd": "python train.py --member", "est_min": 360, "cpus": 6, "io": "light",
        "est": {"vram": 18.0, "ram": 16.0, "cpus": 6, "src": "同类近 5 次", "ram_src": "同类近 5 次", "cpu_src": "同类近 5 次"},
        "use": {"vram": 18432.0, "vram_peak": 19200.0, "vram_by": {g1["uuid"]: 18432.0}, "ram": 14.5, "ram_peak": 16.0, "cores": 6.0, "cores_peak": 6.4, "nproc": 8},
        "acct": {"vram": 20480.0, "ram": 18.0, "cpu": 6},
        "prog": {"progress": [150, 300], "eta_ts": NOW + 3 * H, "eta_source": "近期速度", "rate_per_min": 1.2, "dur_min": 360.0},
        "link": "proj-member", "t0": NOW - 2 * H,
    }
    carol_run = {
        "kind": "queue", "queue": "jobs/carol.txt", "root": "/data/carol/proj-carol", "project": "proj-carol",
        "name": "carol_eval_s2", "pid": 2092, "gpus": [g0["uuid"]], "tag": None, "hold": False, "excl": None,
        "cmd": "python eval.py --carol", "est_min": 180, "cpus": 3, "io": "light",
        "est": {"vram": 9.0, "ram": 8.0, "cpus": 3, "src": "同类近 5 次", "ram_src": "同类近 5 次", "cpu_src": "同类近 5 次"},
        "use": {"vram": 9216.0, "vram_peak": 9600.0, "vram_by": {g0["uuid"]: 9216.0}, "ram": 6.5, "ram_peak": 7.2, "cores": 3.0, "cores_peak": 3.4, "nproc": 4},
        "acct": {"vram": 10240.0, "ram": 8.0, "cpu": 3},
        "prog": {"progress": [84, 200], "eta_ts": NOW + 90 * 60, "eta_source": "近期速度", "rate_per_min": 1.5, "dur_min": 180.0},
        "link": "proj-carol", "t0": NOW - 70 * 60,
    }
    anon_run = {
        "kind": "queue", "queue": "jobs/unowned.txt", "root": "/data/tmp/proj-unowned", "project": "proj-unowned",
        "name": "unowned_cpu_1", "pid": 2093, "gpus": [], "tag": None, "hold": False, "excl": None,
        "cmd": "python prep.py", "est_min": 120, "cpus": 2, "io": None,
        "use": {"vram": 0.0, "ram": 2.5, "ram_peak": 3.0, "cores": 1.5, "cores_peak": 2.0, "nproc": 2},
        "acct": {"vram": 0.0, "ram": 3.0, "cpu": 2},
        "link": "proj-unowned", "t0": NOW - 35 * 60,
    }
    own_runs = [j for j in st["running"] if j.get("project") == "proj-a"]
    st["running"] = own_runs + [bob_run, carol_run, anon_run]
    st["gpu_procs"] = [
        {"hpid": 1001, "pid": 2001, "mb": 20500.0, "uuid": g0["uuid"], "comm": "python", "owner": "job", "project": "proj-a", "job": "alpha_train_s1"},
        {"hpid": 1092, "pid": 2092, "mb": 9216.0, "uuid": g0["uuid"], "comm": "python", "owner": "job", "project": "proj-carol", "job": "carol_eval_s2"},
        {"hpid": 1091, "pid": 2091, "mb": 18432.0, "uuid": g1["uuid"], "comm": "python", "owner": "job", "project": "proj-member", "job": "member_train_s1"},
        {"hpid": 1099, "pid": 2099, "mb": 1800.0, "uuid": g1["uuid"], "comm": "manual_py", "owner": "other"},
    ]
    st["waiting"] = [
        st["waiting"][0],
        {"kind": "queue", "queue": "jobs/member.txt", "root": "/data/bob/proj-member", "project": "proj-member",
         "name": "member_train_s2", "gpu_n": 1, "state": "vram", "why": "显存不够", "since": NOW - 25 * 60, "start": NOW + 3 * H,
         "pos": {"n": 1, "barrier": True, "until": NOW + 3 * H}},
        {"kind": "queue", "queue": "jobs/carol.txt", "root": "/data/carol/proj-carol", "project": "proj-carol",
         "name": "carol_eval_s3", "gpu_n": 1, "state": "fair", "why": "等待公平份额轮次", "since": NOW - 15 * 60, "start": NOW + 4 * H,
         "pos": {"n": 2, "barrier": False}},
        {"kind": "queue", "queue": "jobs/unowned.txt", "root": "/data/tmp/proj-unowned", "project": "proj-unowned",
         "name": "unowned_wait_1", "gpu_n": 1, "state": "vram", "why": "显存不够", "since": NOW - 10 * 60, "start": None,
         "pos": {"n": 3, "barrier": False}},
    ]
    d["occ"]["srv-a"] = [
        {"p": "proj-a", "n": "alpha_train_s0", "lane": "A · 训练", "t0": NOW - 8 * H, "t1": NOW - 4 * H, "g": [0], "st": "done"},
        {"p": "proj-a", "n": "alpha_train_s1", "lane": "A · 训练", "t0": NOW - 2 * H, "t1": NOW + 9 * H, "g": [0], "st": "run"},
        {"p": "proj-member", "n": "member_train_s0", "lane": "成员训练", "t0": NOW - 7 * H, "t1": NOW - 3 * H, "g": [1], "st": "done"},
        {"p": "proj-member", "n": "member_train_s1", "lane": "成员训练", "t0": NOW - 2 * H, "t1": NOW + 3 * H, "g": [1], "st": "run"},
        {"p": "proj-carol", "n": "carol_eval_s1", "lane": "评估", "t0": NOW - 5 * H, "t1": NOW - 3 * H, "g": [0], "st": "done"},
        {"p": "proj-carol", "n": "carol_eval_s2", "lane": "评估", "t0": NOW - 70 * 60, "t1": NOW + 90 * 60, "g": [0], "st": "run"},
        {"p": "proj-carol", "n": "carol_eval_s3", "lane": "评估", "t0": NOW + 3 * H, "t1": NOW + 5 * H, "g": [1], "st": "plan"},
        {"p": None, "n": "外部进程", "lane": None, "t0": NOW - 10 * H, "t1": NOW - 8 * H, "g": [1], "st": "done"},
        {"p": "proj-unowned", "n": "unowned_cpu_1", "lane": None, "t0": NOW - 35 * 60, "t1": NOW + 85 * 60, "g": [], "st": "run"},
    ]
    pcols, proj_cols = _member_colors_palette()
    d["disk"]["colors"] = {k: pcols[k] for k in ("ME", "OWNER", "PERSON3")}
    d["colors"] = dict(proj_cols)
    d["projects"].extend([
        {"id": "proj-member", "title": "Gamma 成员实验", "owner": "bob", "generated": NOW, "alerts": 0, "lanes": []},
        {"id": "proj-carol", "title": "Delta 评测实验", "owner": "carol", "generated": NOW, "alerts": 0, "lanes": []},
    ])
    d["sched"]["projects"].extend([
        {"id": "proj-member", "person": "PERSON3", "pk": "pk-bob", "puse": 14.2, "pw": 1, "w": 1, "use": 14.2, "cards": 1.0, "queued": 1, "waiting": 1, "wait_avg": 8.0, "wait_n": 2, "focus": None, "paused": None, "crank": 2},
        {"id": "proj-carol", "person": "Carol", "pk": "pk-carol", "puse": 6.8, "pw": 1, "w": 1, "use": 6.8, "cards": 0.5, "queued": 1, "waiting": 1, "wait_avg": 5.0, "wait_n": 1, "focus": None, "paused": None, "crank": 1},
    ])
    p0 = d["pool"]["pools"][0]
    p0["members"] = ["amy", "bob", "carol"]
    p0["member_weights"] = {"amy": 1, "bob": 1, "carol": 1}
    p0["user_stats"] = [
        {"user": "amy", "name": "OWNER", "pk": "pk-amy", "gpus": 0.5, "running": 2, "queued": 1, "weight": 1, "deserved": 0.7, "active": True, "puse": 18.9, "crank": 3},
        {"user": "bob", "name": "PERSON3", "pk": "pk-bob", "gpus": 1.0, "running": 1, "queued": 1, "weight": 1, "deserved": 0.7, "active": True, "puse": 14.2, "crank": 2},
        {"user": "carol", "name": "Carol", "pk": "pk-carol", "gpus": 0.5, "running": 1, "queued": 1, "weight": 1, "deserved": 0.7, "active": True, "puse": 6.8, "crank": 1},
    ]
    return d


def project_member_colors():
    """#1251/#1266：项目页使用唯一 24 色高对比色板，主组锚定项目主色、其余计划项自动避开同屏成员色。"""
    import copy
    from labmon import config as CF

    ps = copy.deepcopy(project())
    pcols, proj_cols = _member_colors_palette()
    main_col = proj_cols["proj-a"]
    ps["project_color"] = main_col
    used = set(pcols.values()) | {main_col}
    extra_cols = [c for c in CF.PALETTE if c not in used]
    for idx, g in enumerate(ps.get("groups") or []):
        if idx == 0:
            g["color"] = main_col
        else:
            g["color"] = extra_cols[(idx - 1) % len(extra_cols)]
    return ps


def project_events_member_colors():
    """#1235/#1251：项目页同机队友成员配色 + 无名灰斜纹对照事件与占用快照（复用后端唯一色表）。"""
    import copy
    ev = copy.deepcopy(project_events())
    ev["occ"]["srv-a"] = [
        {"p": "proj-member", "n": "member_train_s0", "lane": "成员训练", "t0": NOW - 7 * H, "t1": NOW - 3 * H, "g": [1], "st": "done"},
        {"p": "proj-member", "n": "member_train_s1", "lane": "成员训练", "t0": NOW - 2 * H, "t1": NOW + 3 * H, "g": [1], "st": "run"},
        {"p": "proj-carol", "n": "carol_eval_s3", "lane": "评估", "t0": NOW + 2 * H, "t1": NOW + 4 * H, "g": [1], "st": "plan"},
        {"p": None, "n": "外部进程", "lane": None, "t0": NOW - 10 * H, "t1": NOW - 8 * H, "g": [1], "st": "done"},
    ]
    _, proj_cols = _member_colors_palette()
    ev["colors"] = dict(proj_cols)
    return ev


def overview_announcements() -> dict:
    """#1291：全站公告多级别横幅、系统暂停联动与三态管理抽屉离线合成快照。"""
    d = copy.deepcopy(overview())
    d["target_pause"] = {"pool": {"scope": "pool", "target": "pool", "until": None, "reason": "池维护排空", "by": "boss", "allow_projects": ["proj-a"]}}
    d["announcements"] = [
        {"id": "ann-u1", "source": "manual", "by": "boss", "created_at": NOW - 120, "starts_at": NOW - 120, "ends_at": NOW + 4 * H,
         "level": "urgent", "title": "机房电力检修", "body": "今晚 22:00 起机房短时切换供电，请提前保存断点。", "link": "#/hosts", "scope": "all", "dismissible": False},
        {"id": "target_pause:pool:pool:None", "source": "target_pause", "created_at": 0, "starts_at": None, "ends_at": None,
         "level": "warn", "title": "算力池暂停", "body": "pool 已暂停放行新任务，获准项目除外。", "link": "", "scope": "pool:pool", "dismissible": False},
        {"id": "ann-w1", "source": "manual", "by": "boss", "created_at": NOW - 300, "starts_at": NOW - 300, "ends_at": NOW + 24 * H,
         "level": "warn", "title": "共享盘清理", "body": "请移走不再使用的临时数据目录。", "link": "#/disk", "scope": "pool:pool", "dismissible": True},
        {"id": "ann-i1", "source": "manual", "by": "boss", "created_at": NOW - 600, "starts_at": NOW - 600, "ends_at": None,
         "level": "info", "title": "新功能通知", "body": "全站公告与四档浅深外观已上线，使用方法见帮助。", "link": "#/help", "scope": "all", "dismissible": True},
    ]
    d["announcements_all"] = [
        {k: v for k, v in d["announcements"][0].items() if k != "source"},
        {"id": "ann-s1", "by": "boss", "created_at": NOW - 180, "starts_at": NOW + 2 * H, "ends_at": NOW + 6 * H,
         "level": "warn", "title": "计划维护预告", "body": "看板将短暂重启升级，不影响在跑实验。", "link": "", "scope": "all", "dismissible": True},
        {k: v for k, v in d["announcements"][2].items() if k != "source"},
        {k: v for k, v in d["announcements"][3].items() if k != "source"},
        {"id": "ann-e1", "by": "boss", "created_at": NOW - 12 * H, "starts_at": NOW - 8 * H, "ends_at": NOW - 2 * H,
         "level": "info", "title": "昨日维护已完成", "body": "服务已恢复正常采集。", "link": "", "scope": "all", "dismissible": True},
    ]
    return d


def project_announcements() -> dict:
    """#1291：独立项目页同步展示顶栏公告横幅合成快照。"""
    d = copy.deepcopy(project())
    ov = overview_announcements()
    d["announcements"] = [{k: v for k, v in r.items() if k != "by"} for r in ov["announcements"]]
    return d


def overview_host_maint() -> dict:
    """#1369：主机优雅维护全状态（待重启风险、已预约、排空中、熔断态、共享主机与看板服务体检）离线合成快照。"""
    from labmon import caps as CP

    d = copy.deepcopy(overview())
    base = copy.deepcopy(d["hosts"][0])
    # 1. srv-a：维护已熔断（连续失败停止自动维护）
    d["hosts"][0]["maintenance"] = {
        "state": "blocked", "reason": "连续失败，已停止自动维护",
        "running": 1, "reboot_risk": False, "blocked": True,
    }
    # 2. win-shared：共享主机（独立共享 + Windows 绑定宿主）处于维护排空中且带待重启风险
    win_shared = copy.deepcopy(base)
    win_shared.update(id="win-shared", label="win-shared（公共 Windows）", all_users=True, can_share=True, worker_home=None)
    win_shared["win_maint_ready"] = True
    CP.attach_caps(win_shared, {"id": "win-shared", "ssh": "10.0.0.21", "standalone": True, "users": ["*"],
                                "data_root": "/data/work", "maint_dashboard": True, "maint_win_task": True})
    win_shared["maintenance"] = {
        "state": "draining", "reason": "等待排空",
        "window_start": NOW - 1800, "window_end": NOW + 4 * H, "deadline": NOW - 1800,
        "running": 2, "reboot_risk": True, "blocked": False,
    }
    win_shared["shared_board"] = {
        "id": "win-shared", "label": "win-shared（公共 Windows）", "online": True, "gpus": 2, "free_gpus": 0,
        "sched_free_gpus": 0, "running": 2, "queued": 1, "all_users": True, "member_count": 3,
        "gpu_names": ["RTX 4090", "RTX 4090"], "drain": True, "deadline": True, "users": [],
    }
    # 3. node-sched：已预约维护窗口
    node_sched = copy.deepcopy(base)
    node_sched.update(id="node-sched", label="node-sched（公共集群）")
    node_sched["maintenance"] = {
        "state": "scheduled", "reason": "已预约维护",
        "window_start": NOW + 6 * H, "window_end": NOW + 11 * H, "deadline": NOW + 6 * H,
        "running": 1, "reboot_risk": False, "blocked": False,
    }
    # 4. win-risk：空闲但存在待重启风险，且开启 Windows 执行器
    win_risk = copy.deepcopy(win_shared)
    win_risk.update(id="win-risk", label="win-risk（待重启宿主）")
    win_risk.pop("shared_board", None)
    win_risk["maintenance"] = {
        "state": "idle", "reason": "没有维护",
        "running": 0, "reboot_risk": True, "blocked": False,
    }
    d["hosts"].extend([win_shared, node_sched, win_risk])
    hc = d.get("hostcheck") or {}
    if hc:
        hc["reboot_risk"] = True
        hc.setdefault("warn", {})["reboot_risk"] = "待重启且更新可能自动重启，请尽早安排维护"
    return d


def overview_vram_unacct() -> dict:
    """逐卡显存归属同框对照快照（#1443 PR 3b）：unknown（WSL2 自管任务进程不可见，use.vram/vram_peak 为 null）、external（暂停放行）、unavailable（查询失败与维持暂停）。"""
    d = overview()
    base = copy.deepcopy(d["hosts"][0])
    def _mk(hid: str, label: str, gpus: list[dict], room_unacct: list[str], running: list[dict], done: list[dict], waiting: list[dict], wsl: bool = True) -> dict:
        h = copy.deepcopy(base)
        h.update(id=hid, label=label, platform=None, platform_kind="none", share="public", all_users=True, can_share=True, standalone=True,
                 owner=None, lw=None, work_disk=None, lease_end=None, renew=None, auto_res=None, lend=None, borrow=None)
        h["status"] = {
            **h["status"],
            "running": running, "external": [], "gpu_procs": [], "waiting": waiting,
            "kafight": None, "throttle": None, "keepalive": {}, "disk_gate": None, "gate": None,
            "info": {**h["status"]["info"], "wsl": wsl, "gpus": gpus},
            "room": {"gpus": {g["uuid"]: max(0, g["total"] - g["used"]) for g in gpus}, "unacct": room_unacct, "ram": 48.0, "cpu": 12.0, "cpu_cap": 16},
        }
        h["done"] = done
        return _with_caps(h)
    unk_job = {
        "name": "wsl_train_s1", "project": "proj-a", "root": "/home/u/work/projects/proj-a", "queue": "jobs.txt",
        "cmd": "python3 train.py --seed 1", "log": "runs/wsl_train_s1.log", "pid": 4100, "t0": NOW - 1800,
        "gpus": ["GPU-wsl-unk-0"], "est": {"ram": 4.0, "ram_src": "默认", "vram": 12.0, "src": "默认", "cpus": 2, "cpu_src": "默认"},
        "acct": {"ram": 4.0, "vram": 12288, "cpu": 2},
        "use": {"vram": None, "vram_peak": None, "vram_card_peak": None, "ram": 3.2, "ram_peak": 3.8, "cores": 1.8, "nproc": 2},
        "prog": {"progress": [120, 1000], "rate_per_min": 4.0, "eta_source": "近期速度"},
    }
    unk_done = _done("wsl_eval_s0", "proj-a", "0", NOW - 7200, NOW - 5400, "/home/u/work/projects/proj-a", "jobs.txt", vram_peak=None, vram_card_peak=None)
    h_unk = _mk("wsl-unknown", "WSL2-进程不可见",
                [{"i": 0, "uuid": "GPU-wsl-unk-0", "name": "RTX 4090", "used": 12800, "total": 24576, "util": 72,
                  "unacct_kind": "unknown", "unacct_mb": 12800, "unacct_busy": False, "unacct_why": "有运行任务，当前环境无法获取完整的逐进程显存"}],
                [], [unk_job], [unk_done], [])
    h_ext = _mk("wsl-external", "WSL2-外部占卡",
                [{"i": 0, "uuid": "GPU-wsl-ext-0", "name": "RTX 4090", "used": 6400, "total": 24576, "util": 35,
                  "unacct_kind": "external", "unacct_mb": 6400, "unacct_busy": True, "unacct_why": "外部未归因显存 6.2 GiB（≥ 1.5 GiB）"}],
                ["GPU-wsl-ext-0"], [], [],
                [{"project": "proj-a", "name": "wsl_wait_s1", "root": "/home/u/work/projects/proj-a", "queue": "jobs.txt",
                  "since": NOW - 120, "why": "外部（如宿主机）占卡暂停放行（GPU 0 约 6.2 GiB，本环境不可见其进程，释放后自动恢复）",
                  "pos": {"n": 1, "puse": 1.0, "focus": False, "ratio": 1.0}}])
    h_una = _mk("wsl-unavail", "WSL2-查询失败",
                [{"i": 0, "uuid": "GPU-wsl-una-0", "name": "RTX 4090", "used": 8192, "total": 24576, "util": 10,
                  "unacct_kind": "unavailable", "unacct_mb": 0, "unacct_busy": False, "unacct_why": "GPU 进程查询失败"},
                 {"i": 1, "uuid": "GPU-wsl-una-1", "name": "RTX 4090", "used": 4096, "total": 24576, "util": 5,
                  "unacct_kind": "unavailable", "unacct_mb": 4096, "unacct_busy": False, "unacct_why": "GPU 进程查询失败"}],
                ["GPU-wsl-una-1"], [], [], [])
    d["hosts"].extend([h_unk, h_ext, h_una])
    return d


def project_vram_unacct() -> dict:
    """项目页逐卡显存归属同框对照快照（#1443 PR 3b）：含 unknown / external / unavailable 与未核实进程（pid=null）。"""
    d = project()
    base = copy.deepcopy(d["hosts"][0])
    h_unk = copy.deepcopy(base)
    h_unk.update(id="wsl-unknown", label="WSL2-进程不可见", ok=True, stale=False, mounts=[], busy=[], cgroup={}, cpu=None,
                 gpu_procs=[{"pid": None, "cmd": "", "mem": 6400, "gpu_uuid": "GPU-wsl-unk-0"}],
                 gpus=[{"index": 0, "uuid": "GPU-wsl-unk-0", "name": "RTX 4090", "util": 72, "mem_used": 12800, "mem_total": 24576,
                        "temp": 60, "power": 210, "power_limit": 450, "unacct_kind": "unknown", "unacct_mb": 12800,
                        "unacct_busy": False, "unacct_why": "有运行任务，当前环境无法获取完整的逐进程显存"}])
    h_ext = copy.deepcopy(base)
    h_ext.update(id="wsl-external", label="WSL2-外部占卡", ok=True, stale=False, mounts=[], busy=[], cgroup={}, cpu=None, gpu_procs=[],
                 gpus=[{"index": 0, "uuid": "GPU-wsl-ext-0", "name": "RTX 4090", "util": 35, "mem_used": 6400, "mem_total": 24576,
                        "temp": 48, "power": 90, "power_limit": 450, "unacct_kind": "external", "unacct_mb": 6400,
                        "unacct_busy": True, "unacct_paused": True, "unacct_why": "外部未归因显存 6.2 GiB（≥ 1.5 GiB）"}])
    h_una = copy.deepcopy(base)
    h_una.update(id="wsl-unavail", label="WSL2-查询失败", ok=True, stale=False, mounts=[], busy=[], cgroup={}, cpu=None, gpu_procs=[],
                 gpus=[{"index": 0, "uuid": "GPU-wsl-una-0", "name": "RTX 4090", "util": 10, "mem_used": 8192, "mem_total": 24576,
                        "temp": 40, "power": 50, "power_limit": 450, "unacct_kind": "unavailable", "unacct_mb": 0,
                        "unacct_busy": False, "unacct_why": "GPU 进程查询失败"}])
    for _hx in (h_unk, h_ext, h_una):
        _hx.pop("cpu", None)
        _hx.pop("throttle", None)
    d["hosts"].extend([h_unk, h_ext, h_una])
    return d


def overview_merge() -> dict:
    """同物理节点多卡合并离线预览快照（#1508）：含 pool-public 下 s2a 节点 3 台可合并在跑机器。"""
    d = overview()
    fl = d["fleet"]
    pub_pool = fl["ops"]["pools"]["pool-public"]
    pub_pool["specs"] = [
        {"specificationId": "s2a", "specificationName": "Node-A", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
        {"specificationId": "s2b", "specificationName": "Node-B", "quantityAvailable": 0, "specificationAmount": 2, "isSchedule": 0, "queueNum": 0},
    ]
    base_boot = copy.deepcopy(fl["ops"]["boot"]["srv-d"])
    extra_srvs = [
        _server("srv-m1", "PERSON3", "keepalive", pool="pool-public", public=True, port=15171, ssh="root@192.0.2.9",
                lease_end=NOW + 4 * 86400, guard={"on": False, "status": "off", "since": None}, reserve=None),
        _server("srv-m2", "PERSON5", "job", pool="pool-public", public=True, port=15172, ssh="root@192.0.2.9",
                lease_end=NOW + 5 * 86400, guard={"on": False, "status": "off", "since": None}, reserve=None),
    ]
    fl["servers"].extend(extra_srvs)
    for srv in extra_srvs:
        sid = srv["id"]
        fl["ops"]["boot"][sid] = {**copy.deepcopy(base_boot), "holder": srv["holder"], "job": srv["holder"], "spec": "s2a",
                                  "ports": {"22": str(srv["port"])}, "gpu_uuids": [f"GPU-{sid}-0"], "has_clone": True}
    if "PERSON3" in fl["ops"]["people"]:
        fl["ops"]["people"]["PERSON3"]["slots"].append("srv-m1")
    if "PERSON5" in fl["ops"]["people"]:
        fl["ops"]["people"]["PERSON5"]["slots"].append("srv-m2")
    return d


def overview_auth_scope() -> dict:
    """管理员两层只读排障离线预览快照（#1750 PR-2）：默认视角仅含本人/无主项目与公共资源，
    ?scope=all 时附带他人个人机 pc-amy-01、他人私有池 pool-amy、他人私人 Colab 池 colab:amy 与他人项目 proj-amy/proj-bob。"""
    d = overview()
    d["scope"] = "default"
    for p in d.get("projects") or []:
        p.setdefault("owner", "boss")
        p["can_manage"] = True
        p["readonly"] = False
    for a in d.get("archived") or []:
        a.setdefault("owner", "boss")
        a["can_manage"] = True
        a["readonly"] = False
        a["archived"] = True
        a.setdefault("revision", str(a.get("t") or 1))
    d.setdefault("colab_pools", []).append({
        "pool_id": "colab:boss", "owner": "boss", "label": "Boss Colab",
        "members": ["boss"], "is_owner": True, "can_manage": True, "readonly": False,
        "role": "owner", "max_parallel": 2, "balance": 120.5, "rate": 2.4,
        "active": 0, "waiting_total": 0, "waiting": [], "warm_cards": [],
        "provider_online": True, "provider_info": {"online": True, "configured": True},
        "grab_summary": {"submitting": 0, "waiting": 0}, "grab_progress": {"active": False, "tasks": []},
        "updated": NOW - 30,
    })
    amy_host = copy.deepcopy(local_disk_host("pc-amy-01"))
    amy_host.update(
        label="Amy 个人工作站", owner="amy", host_kind="personal", standalone=True,
        can_manage=False, readonly=True, worker_up=True, worker_alive=True, age=12,
        error=None, status_error=None, log=[], done=[],
        caps={**amy_host.get("caps", {}), "source": "hosts", "link": "agent", "tenancy": "personal"},
    )
    amy_host["status"].update({
        "t": NOW - 12,
        "info": {
            "gpus": [{"i": 0, "uuid": "GPU-amy-0", "name": "NVIDIA GeForce RTX 4090", "total": 24564.0, "used": 12288.0, "free": 12276.0, "util": 78.0}],
            "nproc": 32,
            "cpu_quota": 16.0,
            "cpu_used": 4.2,
            "mem": {"limit": 64.0, "used": 21.5, "anon": 6.4, "src": "cgroup"},
            "started": NOW - 86400 * 3,
        },
        "gate": {"on": False, "at": 0.9},
        "disk_gate": None,
        "overrides": [],
        "queues": [],
        "external": [],
        "running": [{
            "name": "train_amy", "project": "proj-amy", "root": "/work/proj-amy", "queue": "jobs.txt",
            "gpus": ["GPU-amy-0"], "t0": NOW - 1800,
            "use": {"vram": 12288.0, "cores": 4.0, "ram": 16.0},
            "prog": {"progress": [42, 100]},
        }],
        "waiting": [],
    })
    amy_host["series"] = _series(24, 52.0, 1)
    amy_pool = {
        "id": "pool-amy", "host_id": "pool:pool-amy", "label": "Amy 私有池",
        "owner": "amy", "can_manage": False, "readonly": True, "exclusive": True,
        "members": ["amy"], "hosts": [], "online": 1, "total": 1, "gpus": 2,
        "free_gpus": 1, "running": 1, "queued": 0, "queue": {"lists": 0, "items": [], "items_total": 0},
        "user_stats": [{"user": "amy", "name": "Amy", "weight": 1, "gpus": 1, "running": 1, "queued": 0, "puse": 12.0}],
    }
    amy_colab = {
        "pool_id": "colab:amy", "owner": "amy", "label": "Amy 私人 Colab",
        "members": ["amy"], "is_owner": False, "can_manage": False, "readonly": True,
        "role": "observer", "max_parallel": 2, "balance": 80.0, "rate": 1.9,
        "active": 0, "waiting_total": 1, "waiting": [], "warm_cards": [],
        "provider_online": True, "provider_info": {"online": True},
        "grab_summary": {"submitting": 0, "waiting": 1},
        "grab_progress": {"active": True, "tasks": [{"id": "g1", "status": "waiting", "targets": ["L4:std"], "attempts": 2}]},
        "updated": NOW - 20,
    }
    other_projects = [
        {"id": "proj-amy", "title": "Amy 视觉微调", "owner": "amy", "state": "在跑", "alerts": 1, "running": 1,
         "can_manage": False, "readonly": True, "archived": False, "generated": NOW - 60, "lanes": [], "markers": []},
        {"id": "proj-bob", "title": "Bob 语音基线", "owner": "bob", "state": "等待", "alerts": 0, "running": 0,
         "can_manage": False, "readonly": True, "archived": False, "generated": NOW - 120, "lanes": [], "markers": []},
        {"id": "proj-other-arch", "title": "Amy 归档实验", "owner": "amy", "state": "已归档", "alerts": 0,
         "can_manage": False, "readonly": True, "archived": True, "revision": "rev-arch-1", "t": NOW - 86400 * 5},
    ]
    d["_auth_scope_all"] = {
        "hosts": [amy_host],
        "pools": [amy_pool],
        "colab_pools": [amy_colab],
        "projects": other_projects,
        "records": [
            {"t": NOW - 120, "kind": "job_start", "host": "pc-amy-01", "project": "proj-amy", "msg": "Amy 的合成任务开始运行"},
            {"t": NOW - 360, "kind": "alert", "host": "pc-amy-01", "project": "proj-amy", "msg": "Amy 个人机合成磁盘提醒"},
        ],
    }
    return d


def project_auth_scope_ro() -> dict:
    """管理员只读排障打开的他人项目快照（#1750 PR-2）。"""
    p = project()
    p.update(id="proj-amy", title="Amy 视觉微调", owner="amy", can_manage=False, readonly=True)
    return p


def project_maintenance_ro() -> dict:
    """运维代操作合成快照（#1843 PR-2）：含他人活跃项目与单条可代重跑失败任务（含联合缩减清单）。"""
    p = project_auth_scope_ro()
    la = p["lanes"][0]
    la.update(host="srv-a", root="/data/amy/proj-amy", queue="jobs/q1.txt", label="车道 1 · q1.txt",
              joint="jreg-amy", pools=["pool-east"], joint_state="reduced",
              joint_hint="当前仅在剩余有效池运行")
    p["jobs"].insert(0, {
        "id": "amy_failed_s1", "lane": la["id"], "host": "srv-a", "group": p["groups"][0]["id"] if p.get("groups") else None,
        "hold": False, "status": "failed", "rc": 1, "start_ts": NOW - 2 * H, "end_ts": NOW - 1.5 * H,
        "fail_reason": "合成训练退出码 1", "last_line": "synthetic error line",
    })
    return p


def events_maintenance() -> dict:
    """运维代操作项目时间线合成事件：含 2 条不同操作的 global_events project_maintenance。"""
    ev = project_events()
    ev["global_events"] = [
        {"t": NOW - 3 * H, "kind": "project_maintenance",
         "msg": "管理员 boss 已代为重跑 proj-amy 的 amy_failed_s1。原因为节点重启后已复核输出。任务已重新排队，请核对状态，勿重复提交。",
         "actor": "boss", "owner": "amy", "project": "proj-amy", "operation_id": "op-maint-demo-0001",
         "action": "retry", "queue": "jobs/q1.txt", "job": "amy_failed_s1",
         "reason": "节点重启后已复核输出", "result": "succeeded", "before": "failed", "after": "queued"},
        {"t": NOW - 1 * H, "kind": "project_maintenance",
         "msg": "管理员 boss 尝试重跑 proj-amy 的 alpha_probe_s9。原因为核对显存异常。结果不明，请先核对任务和输出，勿重复提交。",
         "actor": "boss", "owner": "amy", "project": "proj-amy", "operation_id": "op-maint-demo-0002",
         "action": "retry", "queue": "jobs/q1.txt", "job": "alpha_probe_s9",
         "reason": "核对显存异常", "result": "unknown", "before": "failed", "after": "unknown"},
    ]
    return ev


def records_maintenance() -> list[dict]:
    """运维代操作记录页合成数据：两条不同 operation_id 不应合并。"""
    return list(events_maintenance()["global_events"]) + list(records())


def overview_joint() -> dict:
    """同共享盘多算力池联合认领合成快照（#1819 PR-4 离线预览与回归测试）。"""
    d = overview()
    d["hosts"] = [
        _with_caps({
            "id": "srv-east-1", "label": "东区节点 1", "pool_id": "pool-east", "pool_label": "东区 A 池",
            "worker_up": True, "pool_exclusive": False, "lease_end": None, "done": [], "log": [],
            "status": {"t": NOW, "info": {"gpus": [{"i": 0, "name": "RTX 4090", "used": 8000, "total": 24564, "util": 40}]},
                       "running": [], "waiting": [], "overrides": [], "todo": []},
        }, pool_label="东区 A 池"),
        _with_caps({
            "id": "srv-west-1", "label": "西区节点 1", "pool_id": "pool-west", "pool_label": "西区 B 池",
            "worker_up": True, "pool_exclusive": False, "lease_end": None, "done": [], "log": [],
            "status": {"t": NOW, "info": {"gpus": [{"i": 0, "name": "RTX 4090", "used": 2000, "total": 24564, "util": 10}]},
                       "running": [], "waiting": [], "overrides": [], "todo": []},
        }, pool_label="西区 B 池"),
    ]
    def _mk_wait(name, proj, rank, **extra):
        return {"name": name, "project": proj, "root": "/shared/proj-a", "queue": "jobs/batch.txt",
                "pool_rank": rank, "state": "wait", "gpu_n": 1, "since": NOW - 300, **extra}
    east_items = [
        _mk_wait("e1", "proj-a", 1, shared="pool-east"),
        _mk_wait("e2", "proj-a", 2, shared="pool-east"),
        _mk_wait("e3", "proj-a", 3, shared="pool-east"),
        _mk_wait("j-exp", "proj-a", 4, shared="domain", joint="jreg-a", joint_status="expected", wait_pool="pool-east", generation=7),
        _mk_wait("j-sh", "proj-a", 5, shared="domain", joint="jreg-a", joint_status="shared", generation=7),
    ]
    west_items = [
        _mk_wait("w1", "proj-b", 1, shared="pool-west"),
        _mk_wait("w2", "proj-b", 2, shared="pool-west"),
        _mk_wait("w3", "proj-b", 3, shared="pool-west"),
        _mk_wait("w4", "proj-b", 4, shared="pool-west"),
        _mk_wait("j-exp", "proj-a", 5, shared="domain", joint="jreg-a", joint_status="eligible", generation=7),
        _mk_wait("j-sh", "proj-a", 6, shared="domain", joint="jreg-a", joint_status="nofit", wait_pool="pool-west", generation=7),
    ]
    d["pool"] = {
        "unique_queued": 9,
        "pools": [
            {
                "id": "pool-east", "host_id": "pool:pool-east", "label": "东区 A 池", "exclusive": True, "admin_priority": False,
                "online": 1, "total": 1, "gpus": 1, "free_gpus": 0, "sched_free_gpus": 0, "max_free_gpus": 0, "running": 1, "queued": 3,
                "hosts": [{"id": "srv-east-1", "label": "东区节点 1", "online": True, "gpus": 1, "free_gpus": 0, "running": 1, "queued": 3}],
                "queue": {"lists": 2, "claims": {"srv-east-1": 1}, "backlog": 5, "queued_total": 3, "joint_eligible": 2, "joint_waiting": 1,
                          "items": east_items, "items_total": 5},
                "my_stat": {"gpus": 1, "running": 1, "queued": 5, "weight": 1, "deserved_all": 0.5, "deserved_active": 0.5},
            },
            {
                "id": "pool-west", "host_id": "pool:pool-west", "label": "西区 B 池", "exclusive": True, "admin_priority": False,
                "online": 1, "total": 1, "gpus": 1, "free_gpus": 1, "sched_free_gpus": 1, "max_free_gpus": 1, "running": 0, "queued": 4,
                "hosts": [{"id": "srv-west-1", "label": "西区节点 1", "online": True, "gpus": 1, "free_gpus": 1, "running": 0, "queued": 4}],
                "queue": {"lists": 2, "claims": {}, "backlog": 6, "queued_total": 4, "joint_eligible": 2, "joint_waiting": 1,
                          "items": west_items, "items_total": 6},
                "my_stat": {"gpus": 0, "running": 0, "queued": 2, "weight": 1, "deserved_all": 0.5, "deserved_active": 0.5},
            },
        ],
    }
    d["sched"] = {
        "unique_queued": 9, "cap_min": 30, "hl_h": 24, "use_sum": 1.0, "cuse_sum": 1.0, "contended": False, "crank_n": 1,
        "projects": [
            {"id": "proj-a", "person": "OWNER", "pk": "OWNER", "puse": 0.5, "w": 1, "use": 0.5, "cards": 1, "queued": 5, "waiting": 5, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
            {"id": "proj-b", "person": "ME", "pk": "ME", "puse": 0.5, "w": 1, "use": 0.5, "cards": 0, "queued": 4, "waiting": 4, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
        ],
    }
    d["colors"] = {**d.get("colors", {}), "proj-s": "#0ea5e9", "proj-u": "#8b5cf6"}
    d["projects"] = [
        {
            **d["projects"][0], "id": "proj-a", "title": "项目 A", "owner": "amy",
            "compute": {"pools": ["pool-east", "pool-west"],
                        "pool_groups": [["pool-east", "pool-west"]],
                        "joint_groups": [["pool-east", "pool-west"]],
                        "pool_auto": "joint"},
            "lanes": [{"id": "lane-j", "host": "domain", "label": "联合批", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
                       "shared": "domain", "joint": "jreg-a", "pools": ["pool-east", "pool-west"], "joint_state": "reduced",
                       "joint_hint": "西区 B 池权限已收回，当前仅由东区 A 池承接", "run": 1, "unfinished": 3, "total": 4, "done": 1}],
        },
        {
            **d["projects"][1], "id": "proj-b", "title": "项目 B", "owner": "amy",
            "compute": {"pools": ["pool-east", "pool-west", "pool-gpu2", "pool-gpu3"],
                        "pool_groups": [["pool-east", "pool-west"], ["pool-gpu2", "pool-gpu3"]],
                        "joint_groups": [["pool-east", "pool-west"], ["pool-gpu2", "pool-gpu3"]],
                        "pool_auto": "choose"},
            "lanes": [],
        },
        {
            **d["projects"][0], "id": "proj-s", "title": "项目 S", "owner": "amy", "alerts": 0,
            "compute": {"pools": ["pool-east"], "pool_groups": [["pool-east"]],
                        "joint_groups": [], "pool_auto": "single"},
            "lanes": [],
        },
        {
            **d["projects"][1], "id": "proj-u", "title": "项目 U", "owner": "amy", "alerts": 0,
            "compute": {"pools": ["pool-east", "pool-west"], "pool_groups": [["pool-east", "pool-west"]],
                        "joint_groups": [], "pool_auto": "upgrade"},
            "lanes": [],
        },
    ]
    d["regs"] = [
        {"host": "domain", "label": "同盘联合", "state": "pool", "home": "/shared", "queues": [
            {"project": "proj-a", "root": "/shared/proj-a", "jobs": "jobs/batch.txt", "joint": "jreg-a",
             "pools": ["pool-east", "pool-west"], "joint_state": "reduced",
             "joint_hint": "西区 B 池权限已收回，当前仅由东区 A 池承接"},
        ]},
    ]
    return d


def project_joint() -> dict:
    """同共享盘多算力池联合认领项目页合成快照（单车道、实际 exec_pool 与阻塞原因）。"""
    p = project()
    p["hosts"] = [
        {"id": "domain", "label": "同共享盘", "ok": True, "pool": True},
        {"id": "srv-east-1", "label": "东区节点 1", "pool_id": "pool-east", "pool_label": "东区 A 池", "ok": True, "gpus": [{"i": 0, "name": "RTX 4090"}]},
        {"id": "srv-west-1", "label": "西区节点 1", "pool_id": "pool-west", "pool_label": "西区 B 池", "ok": True, "gpus": [{"i": 0, "name": "RTX 4090"}]},
    ]
    p["lanes"] = [
        {"id": "lane-j", "host": "domain", "label": "联合批", "type": "gpu_queue", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
         "shared": "domain", "joint": "jreg-a", "pools": ["pool-east", "pool-west"], "joint_state": "reduced",
         "joint_hint": "西区 B 池权限已收回，当前仅由东区 A 池承接", "consumers": ["srv-east-1", "srv-west-1"],
         "stale": False, "alive": True, "total": 3, "done": 0, "unfinished": 3, "running_n": 1, "par": 2},
    ]
    p["jobs"] = [
        {"id": "j_run", "lane": "lane-j", "host": "srv-west-1", "exec_pool": "pool-west", "group": None, "hold": False,
         "status": "running", "gpu_n": 1, "start_ts": NOW - 600, "elapsed_min": 10, "remaining_min": 20, "dur_min": 30, "eta_ts": NOW + 1200, "eta_source": "估时"},
        {"id": "j_no_exec", "lane": "lane-j", "group": None, "hold": False, "status": "queued", "gpu_n": 1, "dur_min": 15, "est_min": 15, "dur_src": "清单估时"},
        {"id": "j_blocked", "lane": "lane-j", "group": None, "hold": False, "status": "queued", "gpu_n": 2, "nofit_reason": "unknown",
         "blocked_why": "当前未采集到目标池规格信息，稍后自动重试", "dur_min": 20, "est_min": 20, "dur_src": "清单估时"},
    ]
    p["groups"] = []
    p["alerts"] = []
    return p


def pool_expand_preview(p0: str = "pool-east", p1: str = "pool-west") -> dict:
    """存量单池扩池预览合成数据（#1836 PR-2 离线预览与回归测试复用）。"""
    target = [p0, p1]
    return {
        "limit": 20,
        "items": [
            {"project": "proj-a", "pool": p0, "root": "/example/proj-a", "jobs": "exp_ready.txt",
             "target_pools": target, "auto_expand": False, "revision": "rev-ready-01",
             "status": "ready", "reason": "可立即扩池"},
            {"project": "proj-a", "pool": p1, "root": "/example/proj-a", "jobs": "exp_auto.txt",
             "target_pools": target, "auto_expand": True, "revision": "rev-ready-02",
             "status": "ready", "reason": "可立即扩池"},
            {"project": "proj-b", "pool": p0, "root": "/example/proj-b", "jobs": "exp_running.txt",
             "target_pools": target, "auto_expand": False, "revision": "rev-run-01",
             "status": "running", "reason": "在跑任务结束后可扩池"},
            {"project": "proj-b", "pool": p1, "root": "/example/proj-b", "jobs": "exp_draining.txt",
             "target_pools": target, "auto_expand": False, "revision": "rev-drain-01",
             "status": "draining", "reason": "停止补位，等待在跑任务结束"},
            {"project": "proj-a", "pool": p0, "root": "/example/proj-a", "jobs": "exp_blocked.txt",
             "target_pools": target, "auto_expand": False, "revision": None,
             "status": "blocked", "reason": "请先升级池内所有 worker，再扩池"},
            {"project": "proj-b", "pool": p0, "root": "/example/proj-b", "jobs": "exp_stale.txt",
             "target_pools": [], "auto_expand": False, "revision": None,
             "status": "skipped", "reason": "原登记缺失、陈旧或不唯一"},
        ],
    }


def overview_share_group() -> dict:
    """共有池公平份额互通与管理员显式权重合成快照（#1848 PR-2）。"""
    d = overview()
    d["lan"] = {"ok": True}
    d["server"] = {"role": "primary"}
    d["accounts"] = [
        {"name": "admin_a", "person": "AdminA", "role": "admin"},
        {"name": "admin_b", "person": "AdminB", "role": "admin"},
        {"name": "member_a", "person": "MemberA", "role": "user"},
        {"name": "member_b", "person": "MemberB", "role": "user"},
    ]
    d["proj_meta"] = {
        "proj-adm": {"title": "AdminProj", "person": "AdminA"},
        "proj-a": {"title": "ProjA", "person": "MemberA"},
    }
    base_host = lambda hid, lbl, gpus=4, free=2: {
        "id": hid, "label": lbl, "online": True, "gpus": gpus, "free_gpus": free, "running": gpus - free, "queued": 0,
    }
    d["pool"] = {"pools": [
        {
            "id": "pool-alpha", "host_id": "pool:pool-alpha", "label": "Alpha Pool", "exclusive": True,
            "admin_priority": False, "share_group": "grp-main", "share_state": "active",
            "share_pools": ["pool-alpha", "pool-beta"], "share_pool_count": 2,
            "online": 1, "total": 1, "gpus": 4, "free_gpus": 1, "sched_free_gpus": 1, "running": 3, "queued": 1,
            "hl_h": 24, "contended": True, "crank_n": 3, "total_w": 4, "active_w": 4,
            "members": ["member_a", "member_b"], "member_weights": {"admin_a": 1, "member_a": 2},
            "hosts": [base_host("srv-a", "SRV-A", 4, 1)],
            "shares": [
                {"user": "member_a", "name": "MemberA", "weight": 2, "pct": 50.0},
                {"user": "member_b", "name": "MemberB", "weight": 1, "pct": 25.0},
                {"user": "admin_a", "name": "AdminA", "weight": 1, "pct": 25.0, "admin": True},
            ],
            "user_stats": [
                {"user": "admin_a", "name": "AdminA", "pk": "k-adma", "admin": True, "weight": 1, "gpus": 1, "running": 1, "queued": 0,
                 "deserved": 0.75, "active": True, "puse": 5.0, "local_puse": 2.0, "cuse_sum": 20.0, "used_pct": 25.0, "deserved_pct": 25.0, "crank": 3, "gpu_h": 6, "cpu_h": 12, "avg_wait_s": 60,
                 "projects": {"proj-adm": {"running": 1, "queued": 0}}},
                {"user": "admin_b", "name": "AdminB", "pk": "k-admb", "admin": True, "fair_exempt": True, "weight": 0, "gpus": 1, "running": 1, "queued": 0,
                 "deserved": 0.0, "active": True, "puse": None, "local_puse": None, "crank": None, "gpu_h": 4, "cpu_h": 8, "avg_wait_s": 30},
                {"user": "member_a", "name": "MemberA", "pk": "k-mema", "admin": False, "weight": 2, "gpus": 1, "running": 1, "queued": 1,
                 "deserved": 1.5, "active": True, "puse": 6.5, "local_puse": 1.5, "cuse_sum": 20.0, "used_pct": 32.5, "deserved_pct": 50.0, "crank": 1, "gpu_h": 9, "cpu_h": 18, "avg_wait_s": 120,
                 "projects": {"proj-a": {"running": 1, "queued": 1}}},
                {"user": "member_b", "name": "MemberB", "pk": "k-memb", "admin": False, "weight": 1, "gpus": 0, "running": 0, "queued": 0,
                 "deserved": 0.75, "active": False, "puse": 4.0, "local_puse": 3.0, "cuse_sum": 20.0, "used_pct": 20.0, "deserved_pct": 25.0, "crank": 2, "gpu_h": 3, "cpu_h": 6, "avg_wait_s": 90},
            ],
            "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
        {
            "id": "pool-beta", "host_id": "pool:pool-beta", "label": "Beta Pool", "exclusive": True,
            "admin_priority": False, "share_group": "grp-main", "share_state": "pending",
            "share_pools": ["pool-alpha", "pool-beta"], "share_pool_count": 2,
            "online": 1, "total": 1, "gpus": 2, "free_gpus": 1, "sched_free_gpus": 1, "running": 1, "queued": 0,
            "hl_h": 24, "contended": False, "crank_n": 0, "total_w": 3, "active_w": 2,
            "members": ["member_a", "member_b"], "member_weights": {},
            "hosts": [base_host("srv-b", "SRV-B", 2, 1)],
            "user_stats": [
                {"user": "member_a", "name": "MemberA", "pk": "k-mema", "admin": False, "weight": 2, "gpus": 1, "running": 1, "queued": 0,
                 "deserved": 1.3, "active": True, "puse": None, "local_puse": None, "crank": None, "gpu_h": 5, "cpu_h": 10},
            ],
            "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
        {
            "id": "pool-unsup", "host_id": "pool:pool-unsup", "label": "Unsup Pool", "exclusive": True,
            "admin_priority": False, "share_group": "grp-old", "share_state": "unsupported",
            "share_pools": ["pool-unsup", "pool-beta"], "share_pool_count": 2,
            "online": 1, "total": 1, "gpus": 2, "free_gpus": 2, "sched_free_gpus": 2, "running": 0, "queued": 0,
            "hl_h": 24, "contended": False, "crank_n": 0, "members": ["member_a"], "member_weights": {},
            "hosts": [base_host("srv-c", "SRV-C", 2, 2)],
            "user_stats": [{"user": "member_a", "name": "MemberA", "pk": "k-mema", "weight": 1, "gpus": 0, "running": 0, "queued": 0, "deserved": 2, "active": False}],
            "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
        {
            "id": "pool-unavail", "host_id": "pool:pool-unavail", "label": "Unavail Pool", "exclusive": True,
            "admin_priority": False, "share_group": "grp-down", "share_state": "unavailable",
            "share_pools": ["pool-unavail"], "share_pool_count": 2,
            "online": 0, "total": 1, "gpus": 0, "free_gpus": 0, "sched_free_gpus": 0, "running": 0, "queued": 0,
            "hl_h": 24, "contended": False, "crank_n": 0, "members": ["member_a"], "member_weights": {},
            "hosts": [{"id": "srv-d", "label": "SRV-D", "online": False, "gpus": 2, "free_gpus": 0, "running": 0, "queued": 0}],
            "user_stats": [{"user": "member_a", "name": "MemberA", "pk": "k-mema", "weight": 1, "gpus": 0, "running": 0, "queued": 0, "deserved": 0, "active": False}],
            "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
        {
            "id": "pool-single", "host_id": "pool:pool-single", "label": "Single Pool", "exclusive": True,
            "admin_priority": False, "share_group": "grp-solo", "share_state": "single",
            "share_pools": ["pool-single"], "share_pool_count": 1,
            "online": 1, "total": 1, "gpus": 2, "free_gpus": 1, "sched_free_gpus": 1, "running": 1, "queued": 0,
            "hl_h": 24, "contended": False, "crank_n": 0, "members": ["member_a"], "member_weights": {},
            "hosts": [base_host("srv-e", "SRV-E", 2, 1)],
            "user_stats": [{"user": "member_a", "name": "MemberA", "pk": "k-mema", "weight": 1, "gpus": 1, "running": 1, "queued": 0, "deserved": 2, "active": True, "puse": 1.2, "local_puse": 1.2}],
            "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
        {
            "id": "pool-priv", "host_id": "pool:pool-priv", "label": "Private Pool", "owner": "admin_a", "can_manage": True,
            "exclusive": True, "admin_priority": False, "share_state": "independent",
            "online": 1, "total": 1, "gpus": 2, "free_gpus": 1, "sched_free_gpus": 1, "running": 1, "queued": 0,
            "members": ["admin_a"], "member_weights": {}, "hosts": [base_host("srv-p", "SRV-P", 2, 1)],
            "user_stats": [], "queue": {"lists": 0, "claims": {}, "backlog": 0, "items": []},
        },
    ]}
    return d


def overview_pool_limit() -> dict:
    """共有池单格时长上限合成快照（覆盖 4h/自定义 90m/同步异常/需升级/不限长与个人池，全脱敏占位名）。"""
    d = overview()
    def _mk_host(hid, lbl, pid, plbl, *, up=True, caps=("joblimit1",)):
        return _with_caps({
            "id": hid, "label": lbl, "pool_id": pid, "pool_label": plbl,
            "worker_up": up, "pool_exclusive": True, "lease_end": None, "done": [], "log": [],
            "status": {"t": NOW, "caps": list(caps),
                       "info": {"gpus": [{"i": 0, "name": "RTX 4090", "used": 4000, "total": 24564, "util": 20}]},
                       "running": [], "waiting": [], "overrides": [], "todo": []},
        }, pool_label=plbl)
    d["hosts"] = [
        _mk_host("srv-l1", "限长节点 1", "pool-limit-4h", "限长 4h 池"),
        _mk_host("srv-l2", "限长节点 2", "pool-limit-custom", "限长自定义池"),
        _mk_host("srv-l3", "限长节点 3", "pool-limit-upg", "待升级池", caps=()),
        _mk_host("srv-l4", "限长节点 4", "pool-limit-err", "异常池"),
        _mk_host("srv-l5", "常规节点 1", "pool-open", "常规不限池"),
        _mk_host("srv-pv", "私人节点", "pool-priv-nolimit", "本人私有池"),
    ]
    skip_item = {
        "name": "j_skip", "project": "proj-a", "root": "/shared/proj-a", "queue": "jobs/lim.txt",
        "pool_rank": 1, "state": "job_too_long", "joint": "jreg-lim", "joint_status": "skipped",
        "shared": "domain", "why": wait_state_info("job_too_long")["why"], "gpu_n": 1, "since": NOW - 120,
    }
    open_item = {
        "name": "j_skip", "project": "proj-a", "root": "/shared/proj-a", "queue": "jobs/lim.txt",
        "pool_rank": 1, "state": "backlog", "joint": "jreg-lim", "joint_status": "expected",
        "shared": "domain", "est_host": "srv-l5", "gpu_n": 1, "since": NOW - 120,
    }
    unk_item = {
        "name": "j_unk", "project": "proj-a", "root": "/shared/proj-a", "queue": "jobs/lim.txt",
        "pool_rank": 2, "state": "job_time_unknown", "nofit_reason": "job_time_unknown",
        "why": wait_state_info("job_time_unknown")["why"], "gpu_n": 1, "since": NOW - 180,
    }
    def _mk_pool(pid, lbl, hid, hlbl, *, limit=None, st=None, owner=None, items=()):
        row = {
            "id": pid, "host_id": f"pool:{pid}", "label": lbl, "exclusive": True, "admin_priority": False,
            "online": 1, "total": 1, "gpus": 1, "free_gpus": 1, "sched_free_gpus": 1, "max_free_gpus": 1,
            "running": 0, "queued": len(items), "members": ["boss"] if owner else ["alice", "bob"],
            "member_weights": {}, "hosts": [{"id": hid, "label": hlbl, "online": True, "gpus": 1, "free_gpus": 1, "running": 0, "queued": len(items)}],
            "queue": {"lists": 1 if items else 0, "claims": {}, "backlog": len(items), "queued_total": len(items), "items": list(items), "items_total": len(items)},
        }
        if owner:
            row.update(owner=owner, can_manage=True)
        if limit:
            row["max_job_min"] = limit
        if st:
            row["job_limit_status"] = st
        return row
    d["pool"] = {
        "unique_queued": 2,
        "pools": [
            _mk_pool("pool-limit-4h", "限长 4h 池", "srv-l1", "限长节点 1", limit=240, st="active"),
            _mk_pool("pool-limit-custom", "限长自定义池", "srv-l2", "限长节点 2", limit=90, st="pending", items=[skip_item, unk_item]),
            _mk_pool("pool-limit-upg", "待升级池", "srv-l3", "限长节点 3", limit=120, st="upgrade"),
            _mk_pool("pool-limit-err", "异常池", "srv-l4", "限长节点 4", limit=60, st="error"),
            _mk_pool("pool-open", "常规不限池", "srv-l5", "常规节点 1", items=[open_item]),
            _mk_pool("pool-priv-nolimit", "本人私有池", "srv-pv", "私人节点", owner="boss"),
        ],
    }
    d["projects"] = [
        {
            **d["projects"][0], "id": "proj-a", "title": "项目 A", "owner": "alice",
            "compute": {
                "pools": ["pool-limit-4h", "pool-limit-custom", "pool-open"],
                "pool_job_limits": {"pool-limit-4h": 240, "pool-limit-custom": 90},
                "pool_groups": [["pool-limit-4h", "pool-open"]],
                "joint_groups": [["pool-limit-4h", "pool-open"]],
                "pool_auto": "joint",
            },
        },
    ]
    return d


def project_pool_limit() -> dict:
    """共有池单格时长上限项目页合成快照（含超限与缺依据阻塞任务）。"""
    p = project()
    base_host = next(h for h in p["hosts"] if h.get("id") == "srv-h")
    p["hosts"] = [
        {"id": "domain", "label": "同共享盘", "ok": True, "pool": True},
        {**base_host, "id": "srv-l1", "label": "限长节点 1", "pool_id": "pool-limit-4h", "pool_label": "限长 4h 池"},
    ]
    p["lanes"] = [
        {"id": "lane-lim", "host": "domain", "label": "限长队列", "type": "gpu_queue", "root": "/shared/proj-a", "queue": "jobs/lim.txt",
         "shared": "domain", "joint": "jreg-lim", "pools": ["pool-limit-4h"], "stale": False, "alive": True, "total": 2, "done": 0, "unfinished": 2, "running_n": 0, "par": 1},
    ]
    p["jobs"] = [
        {"id": "j_too_long", "lane": "lane-lim", "group": None, "hold": False, "status": "queued", "gpu_n": 1,
         "nofit_reason": "job_too_long", "blocked_why": "预计运行 180 分钟，超过本池单格上限 60 分钟",
         "dur_min": 180, "est_min": 180, "dur_src": "清单估时"},
        {"id": "j_time_unknown", "lane": "lane-lim", "group": None, "hold": False, "status": "queued", "gpu_n": 1,
         "nofit_reason": "job_time_unknown", "dur_min": None, "est_min": None, "dur_src": None},
    ]
    p["groups"] = []
    p["alerts"] = []
    return p


def pool_limit_expand_preview() -> dict:
    """含受限池的存量扩池预览合成数据。"""
    return {
        "limit": 20,
        "items": [
            {"project": "proj-a", "pool": "pool-open", "root": "/example/proj-a", "jobs": "exp_lim.txt",
             "target_pools": ["pool-open", "pool-limit-4h"], "limits": {"pool-limit-4h": 240},
             "auto_expand": False, "revision": "rev-lim-1", "status": "ready", "reason": "所有待跑任务均存在合规池"},
            {"project": "proj-a", "pool": "pool-limit-4h", "root": "/example/proj-a", "jobs": "exp_skip.txt",
             "target_pools": ["pool-limit-4h"], "limits": {"pool-limit-4h": 240},
             "auto_expand": False, "revision": None, "status": "skipped", "reason": wait_state_info("job_time_unknown")["why"]},
        ],
    }


def overview_per_host() -> dict:
    """清单单机并发上限 per_host 合成快照（含 per_host1 能力对照、per_host 等待态与已设/未设对照）。"""
    d = overview_joint()
    d["hosts"] = [
        {
            **d["hosts"][0],
            "status": {
                **d["hosts"][0]["status"],
                "caps": ["shared_list1", "per_host1"],
                "shared_lists": [
                    {"root": "/shared/proj-a", "jobs": "jobs/batch.txt", "project": "proj-a", "pool": "pool-east", "par": 4, "per_host": 2, "empty": False},
                ],
                "queues": [
                    {"root": "/shared/proj-a", "jobs": "jobs/solo.txt", "project": "proj-a", "par": 3, "per_host": 1, "empty": False},
                    {"root": "/shared/proj-a", "jobs": "jobs/plain.txt", "project": "proj-a", "par": 1, "empty": False},
                ],
                "waiting": [
                    {"name": "j-ph-wait", "project": "proj-a", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
                     "state": "per_host", "why": "本机已跑满这条清单的并发上限 2/2", "gpu_n": 1, "since": NOW - 120},
                ],
            },
        },
        {
            **d["hosts"][1],
            "status": {
                **d["hosts"][1]["status"],
                "caps": ["shared_list1"],
                "shared_lists": [
                    {"root": "/shared/proj-a", "jobs": "jobs/batch.txt", "project": "proj-a", "pool": "pool-west", "par": 4, "per_host": 2, "empty": False},
                ],
                "queues": [
                    {"root": "/shared/proj-a", "jobs": "jobs/legacy.txt", "project": "proj-a", "par": 2, "empty": False},
                ],
            },
        },
    ]
    d["pool"]["pools"][0]["members"] = ["amy"]
    d["pool"]["pools"][1]["members"] = ["amy"]
    d["pool"]["pools"][0]["queue"]["items"].append(
        {"name": "j-ph-pool", "project": "proj-a", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
         "pool_rank": 6, "state": "per_host", "why": "本机已跑满这条清单的并发上限 2/2",
         "shared": "domain", "joint": "jreg-a", "joint_status": "eligible", "gpu_n": 1, "since": NOW - 180}
    )
    d["pool"]["pools"][0]["queue"]["items_total"] = len(d["pool"]["pools"][0]["queue"]["items"])
    d["projects"][0]["lanes"] = [
        {"id": "lane-j", "host": "domain", "label": "联合批", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
         "shared": "domain", "joint": "jreg-a", "pools": ["pool-east", "pool-west"], "joint_state": "active",
         "par": 4, "per_host": 2, "run": 2, "unfinished": 4, "total": 6, "done": 2},
        {"id": "lane-solo", "host": "srv-east-1", "label": "单机限额", "root": "/shared/proj-a", "queue": "jobs/solo.txt",
         "par": 3, "per_host": 1, "run": 1, "unfinished": 2, "total": 3, "done": 1},
        {"id": "lane-plain", "host": "srv-east-1", "label": "默认清单", "root": "/shared/proj-a", "queue": "jobs/plain.txt",
         "par": 1, "run": 0, "unfinished": 1, "total": 1, "done": 0},
    ]
    d["regs"] = [
        {"host": "domain", "label": "同盘联合", "state": "pool", "home": "/shared", "queues": [
            {"project": "proj-a", "root": "/shared/proj-a", "jobs": "jobs/batch.txt", "joint": "jreg-a",
             "pools": ["pool-east", "pool-west"], "joint_state": "active", "per_host": 2},
        ]},
        {"host": "srv-east-1", "label": "东区节点 1", "state": "active", "home": "/shared", "queues": [
            {"project": "proj-a", "root": "/shared/proj-a", "jobs": "jobs/solo.txt", "per_host": 1},
            {"project": "proj-a", "root": "/shared/proj-a", "jobs": "jobs/plain.txt"},
        ]},
        {"host": "srv-west-1", "label": "西区节点 1", "state": "active", "home": "/shared", "queues": [
            {"project": "proj-a", "root": "/shared/proj-a", "jobs": "jobs/legacy.txt"},
        ]},
    ]
    return d


def project_per_host() -> dict:
    """清单单机并发上限项目页合成快照（par/per_host 对照与 info 级等待原因）。"""
    p = project_joint()
    base_host = next(h for h in project()["hosts"] if h.get("id") == "srv-h")
    p["hosts"] = [
        {"id": "domain", "label": "同共享盘", "ok": True, "pool": True},
        {**base_host, "id": "srv-east-1", "label": "东区节点 1", "pool_id": "pool-east", "pool_label": "东区 A 池"},
        {**base_host, "id": "srv-west-1", "label": "西区节点 1", "pool_id": "pool-west", "pool_label": "西区 B 池"},
    ]
    p["lanes"] = [
        {"id": "lane-j", "host": "domain", "label": "联合批", "type": "gpu_queue", "root": "/shared/proj-a", "queue": "jobs/batch.txt",
         "shared": "domain", "joint": "jreg-a", "pools": ["pool-east", "pool-west"], "joint_state": "active",
         "consumers": ["srv-east-1", "srv-west-1"], "stale": False, "alive": True,
         "total": 4, "done": 0, "unfinished": 4, "running_n": 2, "par": 4, "per_host": 2},
        {"id": "lane-solo", "host": "srv-east-1", "label": "单机一槽", "type": "gpu_queue", "root": "/shared/proj-a", "queue": "jobs/solo.txt",
         "stale": False, "alive": True, "total": 2, "done": 0, "unfinished": 2, "running_n": 1, "par": 1, "per_host": 1},
        {"id": "lane-plain", "host": "srv-west-1", "label": "普通并发", "type": "gpu_queue", "root": "/shared/proj-a", "queue": "jobs/plain.txt",
         "stale": False, "alive": True, "total": 2, "done": 0, "unfinished": 2, "running_n": 1, "par": 2},
    ]
    p["jobs"] = [
        {"id": "j_run_1", "lane": "lane-j", "host": "srv-east-1", "exec_pool": "pool-east", "group": None, "hold": False,
         "status": "running", "gpu_n": 1, "start_ts": NOW - 600, "elapsed_min": 10, "remaining_min": 20, "dur_min": 30, "eta_ts": NOW + 1200, "eta_source": "估时"},
        {"id": "j_run_2", "lane": "lane-j", "host": "srv-west-1", "exec_pool": "pool-west", "group": None, "hold": False,
         "status": "running", "gpu_n": 1, "start_ts": NOW - 500, "elapsed_min": 8, "remaining_min": 22, "dur_min": 30, "eta_ts": NOW + 1320, "eta_source": "估时"},
        {"id": "j_wait_ph", "lane": "lane-j", "group": None, "hold": False, "status": "queued", "gpu_n": 1,
         "nofit_reason": "per_host", "blocked_why": "本机已跑满这条清单的并发上限 2/2", "dur_min": 15, "est_min": 15, "dur_src": "清单估时"},
        {"id": "j_solo_run", "lane": "lane-solo", "host": "srv-east-1", "group": None, "hold": False,
         "status": "running", "gpu_n": 1, "start_ts": NOW - 200, "elapsed_min": 3, "remaining_min": 12, "dur_min": 15, "eta_ts": NOW + 720, "eta_source": "估时"},
        {"id": "j_plain_run", "lane": "lane-plain", "host": "srv-west-1", "group": None, "hold": False,
         "status": "running", "gpu_n": 1, "start_ts": NOW - 150, "elapsed_min": 2, "remaining_min": 13, "dur_min": 15, "eta_ts": NOW + 780, "eta_source": "估时"},
    ]
    return p


EXTRA = {"overview_user": overview_user, "overview_user_member": overview_user_member, "overview_user_pool": overview_user_pool, "records": records, "records_evil": records_evil,
         "events": project_events, "events_evil": project_events_evil,
         "project_overdue": project_overdue, "project_longq": project_longq, "project_moved": project_moved, "events_overdue": project_events_overdue,
         "project_dense": project_dense, "overview_dense": overview_dense, "overview_lite": overview_lite, "project_many": project_many,
         "project_deps": project_deps, "project_par10": project_par10, "overview_shared": overview_shared, "project_shared": project_shared,
         "project_scale": project_scale, "project_legacy_done": project_legacy_done, "project_dense_gaps": project_dense_gaps, "events_dense_gaps": project_events_dense_gaps,
         "overview_ephemeral": overview_ephemeral, "project_ephemeral": project_ephemeral,
         "overview_colab": overview_colab, "overview_colab_guard": overview_colab_guard, "overview_colab_invite": overview_colab_invite,
         "overview_colab_supply": overview_colab_supply,
         "overview_colab_drive_probe": overview_colab_drive_probe,
         "overview_colab_drive_probe_expired": overview_colab_drive_probe_expired,
         "overview_colab_auto_sync": overview_colab_auto_sync, "project_colab_auto_sync": project_colab_auto_sync,
         "overview_profiles": overview_profiles,
         "overview_multigpu": overview_multigpu, "overview_multigpu_user": overview_multigpu_user, "project_multigpu": project_multigpu,
         "overview_pool_timeline": overview_pool_timeline, "overview_pool_timeline_user": overview_pool_timeline_user,
         "overview_recover": overview_recover,
         "overview_grab": overview_grab, "overview_member_colors": overview_member_colors, "project_member_colors": project_member_colors, "events_member_colors": project_events_member_colors,
         "overview_announcements": overview_announcements, "project_announcements": project_announcements,
         "overview_host_maint": overview_host_maint, "overview_timeline_trust": overview_timeline_trust,
         "overview_far_agg": overview_far_agg,
         "timeline_history_occ": timeline_history_occ,
         "overview_merge": overview_merge,
         "overview_auth_scope": overview_auth_scope, "project_auth_scope_ro": project_auth_scope_ro,
         "project_maintenance_ro": project_maintenance_ro, "events_maintenance": events_maintenance,
         "records_maintenance": records_maintenance,
         "overview_joint": overview_joint, "project_joint": project_joint,
         "overview_share_group": overview_share_group,
         "overview_pool_limit": overview_pool_limit, "project_pool_limit": project_pool_limit,
         "pool_limit_expand_preview": pool_limit_expand_preview,
         "overview_per_host": overview_per_host, "project_per_host": project_per_host,
         "overview_vram_unacct": overview_vram_unacct, "project_vram_unacct": project_vram_unacct}
