"""worker 主机与进程测量：/proc、cgroup、nvidia-smi、AMD SMI、macOS POSIX 回退与 Apple Silicon MPS、压力与限流、用量采样。"""
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile

from . import amd
from . import runtime as _RT
from . import common as _C
from . import osutil as _OS
from . import queue as _Q
from .pure import TMP_STOP_GB, ACCEL_ENV_KEYS, UNVERIFIED_VRAM, allocated_cards, file_sig, mem_unevictable, proc_tree

_PROC_RSS = {}   # 无 /proc 时 scan_procs 顺带缓存的 {pid: rss_bytes}，供 mem_of 回退读取（不二次起 ps）
_RANK_OOM_RE = re.compile(
    r"(?i:\bSIGKILL\b|\bsignal\s*9\b|\b(?:exit|return)\s*code(?:\s*[:=]\s*|\s+)(?:-9|137)\b|\boom[- ]?killer\b)"
    r"|(?:^Killed\s*$|:\s+\d+\s+Killed(?:\s|$))",
    re.M,
)


def failure_tail(j):
    return "\n".join(_C.log_tail(os.path.join(j["q"]["logs"], j["name"] + ".log"), 300, fold=False, nbytes=131072))


def enospc_tail(tail):
    # 只认本次退出附近的错误，避免早先已处理的写入异常导致误删。
    tail = "\n".join(tail.splitlines()[-12:])
    return bool(re.search(r"\b(?:ENOSPC|No space left on device|errno\s*[:=]?\s*28)\b", tail, re.I))


def oom_of(j, rc, tail=None):
    """一次失败的清单任务是不是 OOM（#62/#889）：finish 记进用量行的 oom（estimate 据此抬高同类的估计），squeezed_by 据此判借来的主机上是不是被对方挤掉。
    - "ram"：运行期间容器撞内存上限、内核杀过进程（oom_kill 计数涨了；3.10 内核的 cgroup v1 没有这个计数，退回到 memory.failcnt 涨了），
      且任务被 SIGKILL（退出码 137 / 无退出码），或主进程非零退出（如 torchrun rc="1"）且本轮日志含明确的 rank 被强杀证据（SIGKILL/Signal 9/exitcode -9 或 137/oom-killer/shell Killed；不凭裸 ChildFailedError 误判）；
    - "vram"：这一次（START_RE 之后）末尾 300 行 / 128 KiB 原文日志命中显存 OOM（不被多 rank 并发 stderr 挤出末尾 40 行）；
    - 都不是为 None。单元申请没有日志、不知道退出码，不认。"""
    if j.get("kind") == "slot":
        return None
    n, fc = oom_kills(), num(cg("memory/memory.failcnt"))
    killed = (n > j["oom0"] if n is not None and j.get("oom0") is not None else
              fc is not None and j.get("fc0") is not None and fc > j["fc0"])
    if killed and rc in ("137", None):
        return "ram"
    if tail is None:
        tail = failure_tail(j)
    if _C.VRAM_OOM.search(tail):
        return "vram"
    if killed and rc not in ("0", 0) and _RANK_OOM_RE.search(tail):
        return "ram"
    return None


def smi(query, fields, *, strict=False, with_ok=False, timeout=None):
    try:
        cmd = [_OS.find_nvidia_smi(), "--query-%s=%s" % (query, fields), "--format=csv,noheader,nounits"]
        r = _OS.run_bounded(cmd, timeout or (8 if strict else 30), smi=True, proc_dir=_C.PROC,
                            stderr=subprocess.PIPE, **_OS.no_window_kwargs())
        if strict:
            r.check_returncode()
    except (OSError, subprocess.TimeoutExpired):
        if strict:
            raise
        return ([], False) if with_ok else []
    if r.returncode != 0:
        # 旧驱动可能不认识 MIG 字段，仅在明确拒绝该字段时退回原查询。
        if fields.endswith(",mig.mode.current") and "mig.mode.current" in (r.stdout + r.stderr):
            return smi(query, fields.rsplit(",", 1)[0], strict=strict, with_ok=with_ok)
        return ([], False) if with_ok else []
    out = r.stdout
    n = fields.count(",") + 1
    lines = out.strip().splitlines()
    bad = any(l.count(",") != n - 1 for l in lines)
    if strict and bad:
        raise ValueError("GPU 查询返回了无法识别的行")
    rows = [[c.strip() for c in l.split(",")] for l in lines if l.count(",") == n - 1]
    return (rows, not bad) if with_ok else rows


def num(s, default=None):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def is_darwin():
    """当前环境是否是 macOS（Darwin）；单测可用 LABMON_OS=darwin|linux 覆盖。"""
    ov = os.environ.get("LABMON_OS")
    return ov.lower() == "darwin" if ov else sys.platform == "darwin"


def is_apple_silicon():
    """当前环境是否是 Apple Silicon（macOS + arm64）；单测可用 LABMON_OS / LABMON_ARCH 覆盖。"""
    if not is_darwin():
        return False
    arch = os.environ.get("LABMON_ARCH")
    if not arch:
        try:
            arch = os.uname().machine
        except AttributeError:
            arch = ""
    return (arch or "").lower() in ("arm64", "aarch64")


def sysctl_val(key):
    """读 macOS/BSD `sysctl -n <key>` 单值；失败返回 None。"""
    try:
        r = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def parse_ps_time(s):
    """解析 POSIX/BSD `ps -o time=`（MM:SS.cc、HH:MM:SS、D-HH:MM:SS、MM:SS）为累计 CPU 秒；失败返回 0.0。"""
    s = (s or "").strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        try:
            days = int(d)
        except ValueError:
            return 0.0
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return days * 86400.0 + int(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return days * 86400.0 + int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    except ValueError:
        return 0.0
    return 0.0


def parse_ps_procs(text, clk_tck=None):
    """解析 `ps -ax -o pid=,ppid=,pgid=,stat=,rss=,time=,comm=` 输出为与 scan_procs 同形的进程字典（#114）：
    macOS `ps -o sess=` 恒为 0，这里显式置 sid=None，由 job_procs 仅按 ppid + pgid 归集；
    rss（KiB）转字节存入 rss 字段供 mem_of 回退；time 转成与 /proc/<pid>/stat 同口径的 ticks。"""
    if clk_tck is None:
        clk_tck = _OS.clk_tck()
    out = {}
    for ln in (text or "").splitlines():
        parts = ln.strip().split(None, 6)
        if len(parts) < 7:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
            rss_kb = int(parts[4])
        except ValueError:
            continue
        st = parts[3][:1] if parts[3] else ""
        ticks = int(round(parse_ps_time(parts[5]) * clk_tck))
        comm = os.path.basename(parts[6].strip()) or parts[6].strip()
        out[pid] = {"comm": comm, "state": st, "ppid": ppid, "pgid": pgid, "sid": None,
                    "ticks": ticks, "hpid": None, "rss": max(0, rss_kb) * 1024}
    return out


def parse_vm_stat(text, total_bytes):
    """解析 macOS `vm_stat` 输出 + 总内存字节（sysctl hw.memsize）→ host_info.mem 口径（#114）：
    - anon（收不回的内存）= (Anonymous pages + Pages wired down + Pages occupied by compressor) × page_size；
    - used（工作集）= max(anon, (Pages active + Pages wired down + Pages occupied by compressor) × page_size)，均封顶到 total_bytes；
    - src 标记为 "vm_stat"。解析失败返回 None。"""
    if not text or not total_bytes or total_bytes <= 0:
        return None
    m = re.search(r"page size of (\d+) bytes", text)
    if m:
        ps = int(m.group(1))
    else:
        try:
            ps = os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, ValueError, OSError):
            ps = 16384
    vals = {}
    for ln in text.splitlines():
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        v = v.strip().rstrip(".")
        if v.isdigit():
            vals[k.strip().lower()] = int(v)
    if not vals:
        return None
    wired = vals.get("pages wired down", 0)
    comp = vals.get("pages occupied by compressor", 0)
    anon_pg = vals.get("anonymous pages", 0)
    active_pg = vals.get("pages active", 0)
    anon_b = min(total_bytes, (anon_pg + wired + comp) * ps)
    used_b = min(total_bytes, max(anon_b, (active_pg + wired + comp) * ps))
    return {"limit": total_bytes / _C.GIB, "used": used_b / _C.GIB, "anon": anon_b / _C.GIB, "src": "vm_stat"}


def darwin_mem_info():
    """读取本机 macOS 统一内存（sysctl hw.memsize + vm_stat）；读不到返回 None。"""
    tot_s = sysctl_val("hw.memsize")
    if not (tot_s and tot_s.isdigit()):
        return None
    try:
        r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        return parse_vm_stat(r.stdout, int(tot_s))
    except (OSError, subprocess.TimeoutExpired):
        return None


def darwin_cpu_quota(nproc):
    """macOS 默认 CPU 配额：留出 MACOS_RESERVE_CPUS（2）核给桌面，至少保留 1 核（#114）。"""
    if not nproc or nproc <= 0:
        return None
    return float(max(1, int(nproc) - _C.MACOS_RESERVE_CPUS))


def mps_gpu(mem=None, limit_gb=None, chip=None):
    """构造 Apple Silicon 单逻辑 MPS 卡（唯一实现，#114）：
    - 保守总容量：配置了 mps_vram_gb > 0 时取 min(mps_vram_gb, 总内存)，否则 min(0.65 × 总内存, max(1, 总内存 − 4 GiB))；
    - 可用显存余量：按统一内存系统余量 avail = max(0, total − anon) 与 cap 取小，不与系统/桌面抢内存；
    - backend="mps", uuid="mps-0", util=None（不采集 Metal 实时利用率）。"""
    m = mem if isinstance(mem, dict) and mem.get("limit") else darwin_mem_info()
    if not m or not m.get("limit"):
        return None
    total_gib = float(m["limit"])
    anon_gib = float(m.get("anon") or 0.0)
    if limit_gb is not None and limit_gb > 0:
        cap_gib = min(float(limit_gb), total_gib)
    else:
        cap_gib = min(_C.MPS_MEM_FRAC * total_gib, max(1.0, total_gib - _C.MPS_MEM_RESERVE_GIB))
    avail_gib = max(0.0, total_gib - anon_gib)
    free_gib = min(cap_gib, avail_gib)
    total_mb = round(cap_gib * 1024.0, 1)
    free_mb = round(free_gib * 1024.0, 1)
    used_mb = round(max(0.0, total_mb - free_mb), 1)
    brand = (chip or sysctl_val("machdep.cpu.brand_string") or "Apple Silicon").strip()
    name = brand if "(MPS)" in brand else "%s (MPS)" % brand
    return {"i": 0, "uuid": "mps-0", "name": name, "backend": "mps",
            "total": total_mb, "used": used_mb, "free": free_mb, "util": None}


def accel_kind(gpus):
    """物理卡与 MIG 共用 CUDA。裸 UUID 仅用于兼容旧单元。"""
    kinds = set()
    for g in gpus:
        uid = str(g.get("uuid") if isinstance(g, dict) else g)
        tag = g.get("backend") if isinstance(g, dict) else None
        kinds.add("rocm" if tag == "rocm" or uid.startswith("rocm-") else
                  "mps" if tag == "mps" or uid.startswith("mps-") else "cuda")
    if len(kinds) > 1:
        raise ValueError("不支持同机混合 GPU 后端")
    return next(iter(kinds), "cpu")


def accel_env(env, gpus, accel=None):
    """清单与单元共用。Linux 先由 ROCr 筛选，HIP 只看重映射后的序号。"""
    if _OS.is_windows():
        for key in list(env):
            if key.upper() in ACCEL_ENV_KEYS and key != key.upper():
                env.pop(key)
    detected = accel_kind(gpus)
    kind = accel or detected
    env["LABMON_GPU_INDICES"] = ""
    env["ROCR_VISIBLE_DEVICES"] = ""
    env["HIP_VISIBLE_DEVICES"] = "-1"
    if kind == "rocm" or detected == "rocm":
        if kind != detected or not gpus or not all(isinstance(g, dict) and g.get("backend") == "rocm"
                                                   and type(g.get("i")) is int and g["i"] >= 0 for g in gpus):
            raise ValueError("缺少 AMD 物理卡映射")
        indices = sorted({g["i"] for g in gpus})
        if len(indices) != len(gpus):
            raise ValueError("AMD 卡号重复")
        physical = ",".join(map(str, indices))
        env.update(LABMON_ACCEL=kind, LABMON_GPU_INDICES=physical, CUDA_VISIBLE_DEVICES="")
        if _OS.is_windows():
            env.pop("ROCR_VISIBLE_DEVICES", None)
            env["HIP_VISIBLE_DEVICES"] = physical
        else:
            env["ROCR_VISIBLE_DEVICES"] = physical
            env["HIP_VISIBLE_DEVICES"] = ",".join(map(str, range(len(indices))))
        return env
    if kind == "cuda" and gpus:
        uuids = [g["uuid"] if isinstance(g, dict) else str(g) for g in gpus]
        env["CUDA_VISIBLE_DEVICES"] = ",".join(uuids)
        # 只认整组物理卡的采样序号。MIG、旧单元的裸 UUID 或缺号时不能压缩列表造成错位。
        if all(isinstance(g, dict) and g.get("backend") in (None, "cuda") and g["uuid"].startswith("GPU-")
               and type(g.get("i")) is int and g["i"] >= 0 for g in gpus):
            env["LABMON_GPU_INDICES"] = ",".join(str(g["i"]) for g in gpus)
        env["LABMON_ACCEL"] = "cuda"
    elif kind == "mps":
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["LABMON_ACCEL"] = "mps"
    else:
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["LABMON_ACCEL"] = "cpu"
    return env


def darwin_no_nvidia():
    return _C.posix_fallback_ok() and is_darwin() and not shutil.which("nvidia-smi")


_amd_sampler = None
_gpu_error = None


def _amd_run(cmd, timeout):
    return _OS.run_bounded(cmd, timeout, smi=True, proc_dir=_C.PROC, stderr=subprocess.PIPE, **_OS.no_window_kwargs())


def _amd_table(path, *, recheck=False):
    global _amd_sampler, _gpu_error
    if _amd_sampler is None or _amd_sampler.path != path:
        if recheck:
            _gpu_error = "identity_unverified" if path else "cli_missing"
            _amd_sampler = None
            return None
        _amd_sampler = amd.Sampler(path, _amd_run)
        if path and shutil.which("nvidia-smi") and smi("gpu", "uuid", timeout=2):
            _gpu_error = "mixed_backend"
            _amd_sampler = None
            return None
    try:
        cards = _amd_sampler.cards(recheck=recheck)
        _gpu_error = None
        return cards
    except amd.SampleError as exc:
        _gpu_error = str(exc)
        return None


def gpu_cli_missing():
    """没有工具的 Windows 与 WSL 无法据此确认纯 CPU。"""
    return (_OS.is_windows() or os.path.exists("/dev/dxg")) and not shutil.which("nvidia-smi") and not amd.cli()


def gpu_error():
    return _gpu_error


def recover_binding(pid, cards, ngpu):
    """仅按已核实的当前卡表恢复绑定，不能用部分映射代替整组。"""
    if not ngpu:
        return []
    if accel_kind(cards) == "rocm":
        if _C.proc_env(pid, "LABMON_ACCEL") != "rocm":
            return []
        ids = (_C.proc_env(pid, "LABMON_GPU_INDICES") or "").split(",")
        known = {str(c["i"]): c["uuid"] for c in cards}
        if len(ids) == len(set(ids)) == ngpu and all(i in known for i in ids):
            return [known[i] for i in ids]
        return []
    if len(cards) == 1 and cards[0].get("backend") == "mps":
        return [cards[0]["uuid"]]
    known = {g["uuid"] for g in cards}
    return [u for u in (_C.proc_env(pid, "CUDA_VISIBLE_DEVICES") or "").split(",") if u in known]


def gpu_table(mps_vram_gb=None, mem=None, *, distinguish_error=False):
    """各卡：序号、UUID、型号、总/已用/空闲显存（MB）、利用率（%）、可选 backend（如 "mps"）。
    测试时用 LABMON_GPUS="uuid:free_mb[:total_mb[:util[:backend]]],…" 代替 nvidia-smi。
    distinguish_error 开启时查询失败返回 None，成功无卡返回空表。
    无 nvidia-smi 且处于 Apple Silicon macOS POSIX 回退模式时，暴露单逻辑 MPS 卡（#114）。"""
    global _gpu_error, _amd_sampler
    _gpu_error = None
    fake = os.environ.get("LABMON_GPUS")
    if fake is not None:
        _amd_sampler = None
        out = []
        for i, x in enumerate(x for x in fake.split(",") if x):
            p = x.split(":") + [None, None, None]
            free, total = float(p[1]), num(p[2], float(p[1]))
            backend = p[4] or ("mps" if p[0].startswith("mps-") else None)
            u_raw = p[3]
            util = num(u_raw) if backend in ("mps", "rocm") else num(u_raw, 0.0)
            row = {"i": i, "uuid": p[0], "name": "Apple Silicon (MPS)" if backend == "mps" else "fake",
                   "total": total, "used": max(0.0, total - free), "free": free, "util": util}
            if backend:
                row["backend"] = backend
            out.append(row)
        return out
    path = amd.cli()
    if path or os.path.exists("/dev/kfd"):
        cards = _amd_table(path)
        return cards if distinguish_error else cards or []
    _amd_sampler = None
    raw, ok = smi("gpu", "index,uuid,name,memory.total,memory.used,memory.free,utilization.gpu,mig.mode.current", with_ok=True)
    rows = [{"i": int(r[0]), "uuid": r[1], "name": r[2], "total": num(r[3], 0.0), "used": num(r[4], 0.0),
             "free": num(r[5], 0.0), "util": num(r[6]),
             **({"backend": "mig"} if len(r) > 7 and r[7] == "Enabled" else {})}
            for r in raw if r[0].isdigit()]
    if rows:
        return rows if not distinguish_error or (ok and len(rows) == len(raw)) else None
    if os.environ.get("LABMON_NO_MPS") != "1" and _C.posix_fallback_ok() and is_apple_silicon():
        g = mps_gpu(mem=mem, limit_gb=mps_vram_gb)
        return [g] if g else []
    if not raw and not ok and darwin_no_nvidia():
        return []
    return None if distinguish_error and (not ok or raw) else []


def linux_no_gpu():
    """仅当 Linux 缺少查询工具且能确认没有 GPU 设备时，卡表和进程表才可同时视为空。"""
    if (os.environ.get("LABMON_OS") or sys.platform).lower() != "linux":
        return False
    if "LABMON_GPUS" in os.environ or "LABMON_GPU_APPS" in os.environ or shutil.which("nvidia-smi") or amd.cli():
        return False
    try:
        return not any(name.startswith("nvidia") or name in ("dxg", "kfd") for name in os.listdir("/dev"))
    except OSError:
        return False


def sample_gpu_table(mps_vram_gb, *, known_rocm=False):
    """采样失败返回 None。旧版采样函数只返回列表，空表也视为成功。"""
    if known_rocm and "LABMON_GPUS" not in os.environ:
        return _amd_table(amd.cli())
    try:
        return gpu_table(distinguish_error=True, mps_vram_gb=mps_vram_gb)
    except TypeError as exc:
        if "unexpected keyword argument 'distinguish_error'" not in str(exc):
            raise
        return gpu_table() if mps_vram_gb is None else gpu_table(mps_vram_gb=mps_vram_gb)


def query_gpus(mps_vram_gb=None, *, known_rocm=False):
    """[(序号, UUID, 空闲 MB)]。"""
    if known_rocm and "LABMON_GPUS" not in os.environ:
        cards = _amd_table(amd.cli(), recheck=True)
    else:
        cards = sample_gpu_table(mps_vram_gb)
    return [(g["i"], g["uuid"], g["free"]) for g in cards or ()]


def gpu_procs(*, strict=False, with_ok=False):
    """GPU 上的计算进程（任何人的）：[(宿主机 PID, 显存 MB, UUID)]。
    with_ok=True 时返回 (列表, 查询是否成功)，供 unacct_vram 区分“确实无进程”与“GPU 查询超时或失败”。
    测试时用 LABMON_GPU_APPS="pid[:mb[:uuid]],…" 代替 nvidia-smi。"""
    global _gpu_error
    fake = None if strict else os.environ.get("LABMON_GPU_APPS")
    if fake is not None:
        rows = [(int(p[0]), num(p[1], 0.0), p[2]) for p in (x.split(":") + [None, None] for x in fake.split(",") if x)]
        return (rows, True) if with_ok else rows
    if not strict and os.environ.get("LABMON_GPUS") is not None:
        return ([], True) if with_ok else []
    if _amd_sampler is not None or _gpu_error or amd.detected({}):
        try:
            if strict or (_amd_sampler is None and not _gpu_error):
                _amd_table(amd.cli())
            if _amd_sampler is None or not _amd_sampler.static:
                raise amd.SampleError(_gpu_error or "invalid")
            apps = _amd_sampler.processes()
            if strict and any(mb is None for _, mb, _ in apps):
                raise amd.SampleError("process_unavailable")
            return (apps, True) if with_ok else apps
        except amd.SampleError as exc:
            _gpu_error = str(exc)
            if strict:
                raise
            return ([], False) if with_ok else []
    if not strict and darwin_no_nvidia():
        return ([], True) if with_ok else []
    if with_ok:
        rows, ok = smi("compute-apps", "pid,used_memory,gpu_uuid", strict=strict, with_ok=True)
    else:
        rows, ok = smi("compute-apps", "pid,used_memory,gpu_uuid", strict=strict), True
    if strict and any(not pid.isdigit() or num(mem, -1) < 0 or not math.isfinite(num(mem, -1)) or not gpu for pid, mem, gpu in rows):
        raise ValueError("GPU 进程列表无法识别")
    out = [(int(r[0]), num(r[1], 0.0), r[2]) for r in rows if r[0].isdigit()]
    return (out, ok and len(out) == len(rows)) if with_ok else out


def gpu_apps():
    """GPU 上在跑的计算进程 PID（任何人的）。"""
    return [str(p) for p, _, _ in gpu_procs()]


def hw_env_info(gpus, info=None, *, mem_quota_gb=None):
    """提取任务硬件自省环境变量（唯一实现，#1171）：
    - gpu_type：实际分配 GPU 型号（纯 CPU 为 ""）；
    - vram_gib：实际分配卡中最小单卡显存 GiB（未知或纯 CPU 为 None，绝不伪造 0）；
    - ram_gib：任务环境可用内存 GiB（取 info.mem.limit 与 mem_quota_gb 较小正值，未知为 None）。"""
    glist = [g for g in (gpus or ()) if isinstance(g, dict)]
    info_by_u = {}
    if isinstance(info, dict):
        for ig in (info.get("gpus") or ()):
            if isinstance(ig, dict) and ig.get("uuid"):
                info_by_u[str(ig["uuid"])] = ig
    names = []
    vrams = []
    for g in glist:
        ig = info_by_u.get(str(g.get("uuid") or "")) or {}
        nm = str(g.get("name") or ig.get("name") or "").strip()
        if nm and nm not in names:
            names.append(nm)
        tot = g.get("total")
        if not (_mfin(tot) and float(tot) > 0.0):
            tot = ig.get("total")
        if _mfin(tot) and float(tot) > 0.0:
            vrams.append(float(tot) / 1024.0)
    gpu_type = ",".join(names) if glist else ""
    vram_gib = min(vrams) if (glist and len(vrams) == len(glist)) else None
    mem = (info or {}).get("mem") if isinstance(info, dict) else None
    lim = mem.get("limit") if isinstance(mem, dict) else None
    ram_gib = float(lim) if (_mfin(lim) and float(lim) > 0.0) else None
    if _mfin(mem_quota_gb) and float(mem_quota_gb) > 0.0:
        mq = float(mem_quota_gb)
        ram_gib = min(ram_gib, mq) if ram_gib is not None else mq
    return {"gpu_type": gpu_type, "vram_gib": vram_gib, "ram_gib": ram_gib}


_ORIG_GPU_APPS = gpu_apps


def is_wsl():
    """当前环境是否是 WSL（读 PROC/sys/kernel/osrelease 或 PROC/version；测试可经 LABMON_PROC 注入，#114）。"""
    for rel in ("sys/kernel/osrelease", "version"):
        txt = (_C.read(os.path.join(_C.PROC, rel), "") or "").lower()
        if "microsoft" in txt or "wsl" in txt:
            return True
    return False


def _unacct_why(mb, util):
    parts = []
    if mb >= _C.UNACCT_VRAM_MB:
        parts.append("约 %.1f GiB 显存" % (mb / 1024.0))
    if util is not None and (mb < _C.UNACCT_BUSY_MB or util >= _C.UNACCT_UTIL_HOT):
        parts.append("利用率 %.0f%%" % util)
    detail = "、".join(parts) or "显存/算力活跃"
    return "外部（如宿主机）占卡（%s，本环境不可见其进程）" % detail


def _gpu_mb(g):
    """无效读数（包括 [N/A] 解析出的 0）不能作为进程显存证据。"""
    mb = g.get("mb")
    return mb if _mfin(mb) and mb > 0 else None


def reserved_vram(other):
    """沿用容量与借用保护的扣减口径，含可见外部显存与未归因差额。"""
    return other.get("reserved_vram", other.get("vram") or {})


def gpu_bindings(jobs, mine, procs, gp):
    """逐卡返回绑定任务是否可见、用卡进程是否已退出。只在任务存活期间记住见过的用卡进程。"""
    seen = {}
    for g in gp:
        if g.get("_j") and g.get("pid"):
            seen.setdefault(id(g["_j"]), set()).add((g["uuid"], g["pid"]))
    for j in jobs:
        if j.get("hold") or _C.is_hold(j["name"]) or j.get("vrel") or j.get("_vwait") or j.get("ngpu") == 0:
            continue
        alive = {p for p in mine[id(j)] if procs[p].get("state") not in ("Z", "X")}
        if not alive:
            continue
        now = {(u, p) for u, p in seen.get(id(j), ()) if p in alive}
        old = j.get("_gpu_pids") or set()
        # 同一任务可能有多个用卡进程。进程树仍在但显存行消失，连续多轮也不能当成退出。
        lost = {(u, p) for u, p in old - now if p in alive}
        j["_gpu_pids"] = now | lost
        exited = not lost and not now and (bool(old) or (j.get("use") or {}).get("v_off") is not None)
        for uu in j.get("gpus") or ():
            pids = {p for u, p in now if u == uu}
            visible = bool(pids) and not any(u == uu for u, _ in lost)
            yield uu, visible, exited, (id(j), set() if j.get("ext") else pids)


_UNVERIFIED_WHY = {"card_only": "仅整卡显存，同卡多任务无法拆分，按整卡剩余显存调度",
                   "unknown": "有运行任务，当前环境无法获取完整的逐进程显存", "unavailable": "GPU 进程查询失败"}


def unacct_vram(gpus, gp, running_cards=(), prev_busy=(), *, bindings=(), apps_ok=True, previous=None, idle=None):
    """逐卡分开计算物理差额（deduct）和归属（kind）。只有确认外部活跃才能新增暂停或独占干扰。
    running_cards 供仅有卡号的调用方使用。采样传入逐任务绑定，防止漏掉同卡未显示的任务。"""
    running = set(running_cards or ())
    missing, active = set(), set()
    bound = {}
    for uu, visible, exited, (job_id, pids) in bindings:
        bound.setdefault(uu, {})[job_id] = pids
        running.add(uu)
        if not visible:
            missing.add(uu)
        if not exited:
            active.add(uu)
    prev = set(prev_busy or ())
    by_uuid = {}
    for g in gp or ():
        by_uuid.setdefault(g.get("uuid"), []).append(g)
    out = {}
    matched = set(by_uuid) <= {c.get("uuid") for c in gpus or () if c.get("uuid")}
    for c in gpus or ():
        uu = c.get("uuid")
        if not uu or c.get("backend") == "mps":
            continue
        util = c.get("util")
        if not apps_ok:
            # 只沿用上轮的容量保护与暂停，不把旧证据当成本轮的观测。
            old = (previous or {}).get(uu) or {}
            out[uu] = {"kind": "unavailable", "mb": old.get("mb"), "deduct": old.get("deduct", 0.0),
                       "util": util, "busy": uu in prev, "why": _UNVERIFIED_WHY["unavailable"]}
            continue
        rows = by_uuid.get(uu) or ()
        valid = [g for g in rows if _gpu_mb(g)]
        has_vis_ours = any(g.get("owner") == "job" for g in valid)
        has_ours = uu in running or any(g.get("owner") == "job" for g in rows)
        # [N/A] 行不能用来证明外占。仍从整卡已用量扣除有效读数，保留未核实的物理占用。
        incomplete = len(valid) != len(rows)
        raw_mb = max(0.0, float(c.get("used") or 0.0) - sum(g["mb"] for g in valid))
        deduct = round(raw_mb, 1) if raw_mb >= _C.UNACCT_VRAM_MB else 0.0
        # 进程归属与显存可读性分开核对。绑定、存活 PID 和计算行须逐卡吻合。
        used = c.get("used")
        if idle is not None and matched and _mfin(used):
            if not rows and not has_ours and 0 <= used < _C.UNACCT_CLEAR_MB and util is not None and util < _C.UNACCT_UTIL_COOL:
                idle[uu] = used
            owners = bound.get(uu)
            if (owners and uu not in missing and used > 0 and rows and not valid
                    and all(g.get("owner") == "job" and g.get("pid") in owners.get(id(g.get("_j")), ())
                            and g.get("mb") in (None, 0, "[N/A]", "N/A") for g in rows)):
                if len(owners) == 1:
                    out[uu] = {"estimate": max(0.0, used - idle.get(uu, 0.0)), "mb": 0.0, "deduct": 0.0, "util": util, "busy": False}
                else:
                    out[uu] = {"kind": "card_only", "mb": used, "deduct": used, "util": util, "busy": False, "why": _UNVERIFIED_WHY["card_only"]}
                continue
        was = uu in prev
        threshold = _C.UNACCT_CLEAR_MB if was else _C.UNACCT_BUSY_MB
        hot = util is not None and util >= (_C.UNACCT_UTIL_COOL if was else _C.UNACCT_UTIL_HOT)
        unknown = has_ours and (incomplete or not has_vis_ours or uu in missing)
        busy = not (unknown or incomplete) and (raw_mb >= threshold or (not rows and not has_ours and hot))
        # 空表须同时核实进程退出和物理占用回落，才能认定离卡。
        if uu in missing and uu not in active and not rows and not deduct and util is not None and util < _C.UNACCT_UTIL_COOL:
            continue
        if unknown:
            kind, why = "unknown", _UNVERIFIED_WHY["unknown"]
        elif busy:
            kind, why = "external", _unacct_why(raw_mb, util)
        elif deduct and not incomplete:
            kind, why = None, "未归因显存约 %.1f GiB" % (raw_mb / 1024.0)
        else:
            continue
        out[uu] = {"mb": round(raw_mb, 1), "deduct": deduct, "util": util, "busy": busy, "why": why}
        if kind:
            out[uu]["kind"] = kind
    return out


UNACCT_FIELDS = ("unacct_kind", "unacct_mb", "unacct_busy", "unacct_why")


def unacct_note(g, paused):
    """按采样归属说明一张卡。暂停只认 worker 给出的结果，不能从差额反推。"""
    why = g.get("unacct_why")
    if g.get("unacct_kind") in UNVERIFIED_VRAM:
        return _UNVERIFIED_WHY[g["unacct_kind"]] + ("，维持原暂停" if paused else "")
    mb = g.get("unacct_mb") or 0.0
    if paused or g.get("unacct_busy"):
        why = why or "外部（如宿主机）占卡"
        return why + ("，默认整卡暂停放新任务（释放后自动恢复）" if paused else "（已开启共享放行，按剩余显存调度）")
    if mb >= _C.UNACCT_VRAM_MB:
        return (why or "未归因显存约 %.1f GiB" % (mb / 1024.0)) + "（已从可用显存与推演中扣除）"
    return ""


def unacct_lines(st):
    """worker 状态或项目快照里的逐卡说明。"""
    st = st or {}
    if (st.get("info") or {}).get("gpus_stale"):
        return ["GPU 卡表查询失败，显示上次采样"]
    paused = set((st.get("room") or {}).get("unacct") or ())
    out = []
    for g in (st.get("info") or {}).get("gpus") or st.get("gpus") or ():
        note = unacct_note(g, g.get("uuid") in paused or g.get("unacct_paused"))
        if note:
            out.append("GPU %s：%s" % (g.get("i", g.get("index", 0)), note))
    return out


# ---- 用量统计（只读 /proc 与 cgroup；macOS 无 /proc 时经 ps/vm_stat/sysctl 回退；读不到就留空，不影响调度）----
def scan_procs():
    """主机/容器里的进程：{pid: {comm, state, ppid, pgid, sid, ticks（含已回收子进程的 CPU 时间）, hpid（宿主机 PID）}}。
    没有 /proc 时：Windows 经 Win32 CreateToolhelp32Snapshot + GetProcessTimes + GetProcessMemoryInfo 采集并缓存 RSS；
    POSIX 回退（macOS/BSD）经 ps 采集并缓存 RSS；否则为空。"""
    out = {}
    try:
        names = os.listdir(_C.PROC)
    except OSError:
        if _OS.win_probe_ok(_C.PROC):
            out = _OS.win_scan_procs()
            _PROC_RSS.clear()
            _PROC_RSS.update({pid: p["rss"] for pid, p in out.items() if "rss" in p})
        elif _C.posix_fallback_ok():
            try:
                r = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,pgid=,stat=,rss=,time=,comm="],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    out = parse_ps_procs(r.stdout)
                    _PROC_RSS.clear()
                    _PROC_RSS.update({pid: p["rss"] for pid, p in out.items() if "rss" in p})
            except (OSError, subprocess.TimeoutExpired):
                pass
        return out
    for n in names:
        if not n.isdigit():
            continue
        st = _C.read(os.path.join(_C.PROC, n, "stat"), "")
        try:
            f = st.rsplit(")", 1)[1].split()
            p = {"comm": st[st.find("(") + 1:st.rfind(")")], "state": f[0], "ppid": int(f[1]), "pgid": int(f[2]), "sid": int(f[3]), "ticks": sum(int(x) for x in f[11:15])}
        except (IndexError, ValueError):
            continue
        try:
            with open(os.path.join(_C.PROC, n, "sched"), "rb") as fh:   # 只取首行宿主 PID，进程名可能含非 UTF-8 字节
                m = re.search(rb"\((\d+), #threads", fh.readline())
            p["hpid"] = int(m.group(1)) if m else None
        except OSError:
            p["hpid"] = None
        out[int(n)] = p
    return out


def mem_of(pid, procs=None):
    """进程占的内存（字节）：优先 /proc PSS（共享页按份摊），次选 /proc statm RSS，无 /proc 时回退 ps 采集的 RSS。"""
    for name in ("smaps_rollup", "smaps"):
        try:
            with open(os.path.join(_C.PROC, str(pid), name), encoding="utf-8") as f:
                return sum(int(l.split()[1]) for l in f if l.startswith("Pss:")) * 1024
        except (OSError, ValueError, IndexError):
            continue
    try:
        return int(_C.read(os.path.join(_C.PROC, str(pid), "statm"), "").split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    if procs and pid in procs and "rss" in procs[pid]:
        return int(procs[pid]["rss"])
    return int(_PROC_RSS.get(pid, 0))


def cg(*names):
    for n in names:
        v = _C.read(os.path.join(_C.CG, n))
        if v is not None:
            return v
    return None


def kv(text):
    return {p[0]: p[1] for p in (l.split() for l in (text or "").splitlines()) if len(p) >= 2}


def oom_kills():
    """容器里内核因撞内存上限杀进程的累计次数（cgroup v2 memory.events，v1 memory.oom_control）；读不到为 None。"""
    return num(kv(cg("memory.events", "memory/memory.oom_control")).get("oom_kill"))


def proc_io(pid):
    """进程累计读写的字节 (rchar, wchar)：/proc/<pid>/io，含已回收的子进程（内核在回收时并进父进程）；读不到（刚退出、没权限）为 (0, 0)。
    rchar、wchar 是经 read/write 系统调用的量，共享盘（NFS）与命中页缓存的都算，不只是落到本地盘的。"""
    try:
        d = kv(_C.read(os.path.join(_C.PROC, str(pid), "io"), "").replace(":", " "))
        return int(d.get("rchar", 0)), int(d.get("wchar", 0))
    except (TypeError, ValueError, AttributeError):
        return 0, 0


def ints(xs):
    try:
        return [int(x) for x in xs]
    except ValueError:
        return None


def nfs_counts(path):
    """/proc/self/mountstats 里 path 所在的 NFS 挂载（挂载点是 path 或它最近的上级）：{addr: clientaddr（同一物理机的几个容器相同）,
    ops: READ+WRITE 累计次数, ms: 两项累计执行时间（ms，含客户端排队）, bytes: 读写的字节}；不是 NFS 或读不到为 None。
    计数是宿主机挂载的，同一物理机的几个容器共用一份，只能看差值。"""
    best, cur = None, None
    for line in (_C.read(os.path.join(_C.PROC, "self", "mountstats"), "") or "").splitlines():
        if line.startswith("device "):
            m, cur = re.match(r"device \S+ mounted on (\S+) with fstype nfs", line), None
            mp = m.group(1).rstrip("/") or "/" if m else None
            if mp and (path == mp or path.startswith(mp.rstrip("/") + "/")) and (best is None or len(mp) > len(best[0])):
                cur = {"addr": None, "ops": 0, "ms": 0, "bytes": 0}
                best = (mp, cur)
            continue
        p = line.split()
        if cur is None or not p:
            continue
        if p[0] == "opts:":
            a = re.search(r"clientaddr=([^,\s]+)", line)
            cur["addr"] = a.group(1) if a else None
        elif p[0] in ("READ:", "WRITE:") and len(p) >= 9 and ints(p[1:9]):
            n = ints(p[1:9])                  # 次数 传输 超时 发出字节 收到字节 排队 往返 执行（后三项累计 ms）
            cur["ops"] += n[0]
            cur["ms"] += n[7]
            cur["bytes"] += n[4] if p[0] == "READ:" else n[3]
    return best[1] if best else None


def local_dev(path="/tmp"):
    """本地盘（容器的 /tmp）背后的块设备号「主:次」：cgroup 里本容器读写过最多的那块（v1 blkio、v2 io.stat）；
    读不到时用 mountinfo 里 path 所在挂载的设备号（overlay 的是假设备 0:xx，不算）。没有为 None。"""
    tot = {}
    for line in (cg("blkio/blkio.throttle.io_service_bytes", "blkio/blkio.io_service_bytes") or "").splitlines():
        p = line.split()
        if len(p) == 3 and p[1] in ("Read", "Write") and p[2].isdigit():
            tot[p[0]] = tot.get(p[0], 0) + int(p[2])
    for line in (cg("io.stat") or "").splitlines():
        p = line.split()
        d = dict(x.split("=", 1) for x in p[1:] if "=" in x)
        if p and ints([d.get("rbytes", 0), d.get("wbytes", 0)]):
            tot[p[0]] = tot.get(p[0], 0) + sum(ints([d.get("rbytes", 0), d.get("wbytes", 0)]))
    if tot and max(tot.values()) > 0:
        return max(tot, key=tot.get)
    best = None
    for line in (_C.read(os.path.join(_C.PROC, "self", "mountinfo"), "") or "").splitlines():
        p = line.split()
        if len(p) > 4 and (path == p[4] or path.startswith(p[4].rstrip("/") + "/")) and (best is None or len(p[4]) >= len(best[1])):
            best = (p[2], p[4])
    return best[0] if best and not best[0].startswith("0:") else None


def disk_counts(dev):
    """/proc/diskstats 里设备号 dev 那块盘：{name, ios: 读写完成次数, wait: 读写累计用时 ms, busy: 有读写在做的累计 ms}；没有为 None。
    容器里没有 lxcfs 时这是宿主机的计数，同一物理机的几个容器共用这块盘。"""
    for line in (_C.read(os.path.join(_C.PROC, "diskstats"), "") or "").splitlines():
        p = line.split()
        if len(p) >= 14 and "%s:%s" % (p[0], p[1]) == dev and ints(p[3:14]):
            n = ints(p[3:14])                 # 读次数 合并 扇区 读 ms 写次数 合并 扇区 写 ms 在做 忙 ms 加权 ms
            return {"name": p[2], "ios": n[0] + n[4], "wait": n[3] + n[7], "busy": n[9]}
    return None


def psi():
    """/proc/pressure 的 some avg60（%：近 60 秒里至少有一个任务在等这项资源的时间比例）{cpu, io, memory}；内核没有（4.20 之前，如 3.10）为 None。"""
    out = {}
    for k in ("cpu", "io", "memory"):
        m = re.search(r"^some .*avg60=([\d.]+)", _C.read(os.path.join(_C.PROC, "pressure", k), "") or "", re.M)
        if m:
            out[k] = float(m.group(1))
    return out or None


def press_raw(dev, t):
    """主机压力的累计计数（每轮读一次，两份求差见 press_rates）：CPU 被限流的周期（cgroup cpu.stat）、共享盘读写（nfs_counts）、
    本地盘（disk_counts）；PSI 本身就是均值，直接带上。读不到的项为 None。"""
    st = kv(cg("cpu/cpu.stat", "cpu,cpuacct/cpu.stat", "cpu.stat"))
    thr = ints([st.get("nr_periods", "x"), st.get("nr_throttled", "x")])
    return {"t": t, "thr": thr, "nfs": nfs_counts(_C.DATA_ROOT), "disk": disk_counts(dev) if dev else None, "psi": psi()}


def press_rates(a, b):
    """两份计数（press_raw）之间的平均：thr 被限流的周期 %，共享盘 ms（READ+WRITE 每次平均执行时间，这段没有读写为 None）、
    ops 每秒次数、mib 每秒 MiB，本地盘 busy 忙碌 %、await 每次平均用时 ms。计数变小（容器重启、计数归零、换了设备）的项为 None。"""
    out, dt = dict.fromkeys(("thr", "ms", "ops", "mib", "busy", "await")), b["t"] - a["t"]
    if dt <= 0:
        return out
    if a["thr"] and b["thr"]:
        dp, dn = b["thr"][0] - a["thr"][0], b["thr"][1] - a["thr"][1]
        if dp > 0 and dn >= 0:
            out["thr"] = round(100 * dn / dp, 1)
    x, y = a["nfs"], b["nfs"]
    if x and y and all(y[k] >= x[k] for k in ("ops", "ms", "bytes")):
        do = y["ops"] - x["ops"]
        out.update(ops=round(do / dt, 1), mib=round((y["bytes"] - x["bytes"]) / dt / _C.MIB, 2), ms=round((y["ms"] - x["ms"]) / do, 2) if do else None)
    x, y = a["disk"], b["disk"]
    if x and y and x["name"] == y["name"] and all(y[k] >= x[k] for k in ("ios", "wait", "busy")):
        di = y["ios"] - x["ios"]
        out.update(busy=round(min(100.0, (y["busy"] - x["busy"]) / dt / 10), 1), **{"await": round((y["wait"] - x["wait"]) / di, 2) if di else None})
    return out


def io_base(rows, now):
    """共享盘慢的基线（ms，每次读写的执行时间）：近 PRESS_KEEP_S（14 天）press.jsonl 里有读写（每秒至少 IO_MIN_OPS 次）的 5 分钟样本的 95 分位，
    且不低于 IO_SLOW_MS；样本不到 IO_BASE_N 个时取 IO_SLOW_MS。返回 (基线, 样本数)。判“共享盘慢”（nfs_slow）用它（#4 维护者定）。"""
    xs = sorted(r["ms"] for r in rows if r.get("ms") is not None and (r.get("ops") or 0) >= _C.IO_MIN_OPS and (r.get("t") or 0) >= now - _C.PRESS_KEEP_S)
    if len(xs) < _C.IO_BASE_N:
        return float(_C.IO_SLOW_MS), len(xs)
    return max(float(_C.IO_SLOW_MS), xs[math.ceil(0.95 * len(xs)) - 1]), len(xs)


def nfs_slow(nfs):
    """共享盘此刻慢不慢（状态的 info.press.nfs）：近 1 分钟每次读写的执行时间超过本机基线（io_base），且每秒至少 IO_MIN_OPS 次读写
    （几次小写的延迟不算）。扫描与拷本地依赖让路（Worker.io_yield）、读写拥塞嫌疑（Worker.io_suspect）共用。"""
    return bool(nfs and nfs.get("ms") is not None and (nfs.get("ops") or 0) >= _C.IO_MIN_OPS and nfs["ms"] > nfs["base"])


_PRESS_UNSET = object()


def _mfin(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def ext_profile(rows, now):
    """press.jsonl 外部占用回归画像（#920）。"""
    cut, stp = now - _C.PRESS_KEEP_S, _C.PRESS_EVERY
    xs = sorted((r for r in rows or () if isinstance(r, dict) and isinstance(r.get("ext"), dict) and _mfin(r.get("t")) and r["t"] >= cut), key=lambda r: r["t"])
    n = len(xs)
    if n < _C.EXT_REG_MIN_N:
        return None
    vs, bc, rc, wc, eps, e0, e1 = {}, {}, [0.0, 0.0], 0, [], None, None
    for r in xs:
        t, ex, act = float(r["t"]), r["ext"], False
        for ci, mb in (ex.get("v") if isinstance(ex.get("v"), dict) else {}).items():
            if _mfin(mb) and mb > 0:
                vs[str(ci)], act = vs.get(str(ci), 0.0) + float(mb), act or mb >= 1024.0
        for ci in (ex.get("b") if isinstance(ex.get("b"), (list, tuple)) else ()):
            if type(ci) is int:
                bc[ci], act = bc.get(ci, 0) + 1, True
        for i, k in ((0, "r"), (1, "c")):
            if _mfin(ex.get(k)) and ex[k] > 0:
                rc[i], act = rc[i] + float(ex[k]), act or ex[k] >= 2.0
        if ex.get("w"):
            wc, act = wc + 1, True
        if act:
            if e0 is not None and t - e1 > 3 * stp:
                eps.append(e1 - e0 + stp)
                e0 = None
            e0, e1 = (t if e0 is None else e0), t
        elif e0 is not None:
            eps.append(e1 - e0 + stp)
            e0 = None
    if eps:
        eps.sort()
        m = len(eps) // 2
        rd = eps[m] if len(eps) % 2 else 0.5 * (eps[m - 1] + eps[m])
    else:
        cd = (e1 - e0 + stp) if e0 is not None else 0.0
        rd = _C.EXT_DWELL_MAX_S if (e0 is not None and cd >= n * stp * _C.EXT_BUSY_KEEP_FRAC) else max(_C.EXT_DWELL_DEFAULT_S, cd)
    vv = {k: int(round(v / n)) for k, v in vs.items() if v / n >= 64.0}
    bb = sorted(ci for ci, c in bc.items() if c / n >= _C.EXT_BUSY_KEEP_FRAC)
    return {"dwell": int(round(max(_C.EXT_DWELL_MIN_S, min(_C.EXT_DWELL_MAX_S, rd)))),
            **({"v": vv} if vv else {}), **({"b": bb} if bb else {}),
            **{k: round(s / n, 2) for k, s in (("r", rc[0]), ("c", rc[1])) if s / n >= 0.2},
            **({"w": 1} if wc / n >= _C.EXT_BUSY_KEEP_FRAC else {})}


def alloc_master_port(used=()):
    """为多卡分布式任务预分配一个本地空闲 TCP 端口（避开已分配端口与常见默认 29500，#889）；失败返回 None。"""
    busy = {int(p) for p in (used or ()) if isinstance(p, (int, float)) or (isinstance(p, str) and p.isdigit())} | {29500}
    for _ in range(16):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        except OSError:
            return None
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if port not in busy:
            return port
    return None


def cpu_env(env, n, ngpu=None, master_port=None):
    """开跑时给任务的核数、卡数与分布式端口进环境（清单任务 Worker.start 与单元 slot_main 共用，#38/#889）：
    - 导出 LABMON_CPUS=n（整任务核数）；传 ngpu 时导出 LABMON_NGPUS；
    - THREAD_VARS 没设（或为空）的：单卡/无卡缺省设成 n，多卡（ngpu >= 2）按 max(1, n // ngpu) 分摊防每 rank 线程爆炸触发 CFS throttle；
    - 多卡预分配 master_port 导出为 LABMON_MASTER_PORT（不覆盖用户显式设置的 LABMON_MASTER_PORT / MASTER_PORT）。"""
    env["LABMON_CPUS"] = str(n)
    ng = int(ngpu) if ngpu is not None else None
    if ng is not None:
        env["LABMON_NGPUS"] = str(max(0, ng))
    per = max(1, int(n) // ng) if (ng is not None and ng >= 2) else int(n)
    for k in _C.THREAD_VARS:
        if not env.get(k):
            env[k] = str(per)
    if master_port is not None and not env.get("LABMON_MASTER_PORT"):
        env["LABMON_MASTER_PORT"] = str(env["MASTER_PORT"]) if env.get("MASTER_PORT") else str(int(master_port))
    return env


def thr_step(since, thr, t):
    """这一段 CPU 限流从何时起（Worker.press 每轮调，状态的 throttle 与 fit 都按它）：没在限流时 thr（近 1 分钟被限流的周期 %）≥ THR_HOT 从 t 起算；
    限流中降到 THR_COOL 以下才结束（None）。thr 为 None（刚起、计数归零）时沿用原状态。"""
    if thr is None:
        return since
    if since is None:
        return t if thr >= _C.THR_HOT else None
    return None if thr < _C.THR_COOL else since


def util_full(was, util):
    """一张卡吃满没有（Worker.local_cards 每次调，并行清单加行、推演的 card_cap 与调 par 提示都按它，#579）：util 是近 UTIL_WIN_S 的利用率（util10），
    was 是上一次的结论。不低于 UTIL_FULL 算满，吃满后降到 UTIL_FULL_CLEAR 以下才算不满，中间沿用 was（滞回，同 thr_step）；没有样本（None）不算满。"""
    if util is None:
        return False
    return util >= _C.UTIL_FULL or (was and util >= _C.UTIL_FULL_CLEAR)


def cpu_over(u, give, t):
    """运行中任务超核没有：此刻的核数（use 里最近一个 1 分钟窗口 pks，没有或过了两个窗口取每轮的 cores）≥ 给的核数 give × CPU_OVER_RATIO
    且多出至少 CPU_OVER_MIN 核时返回这个核数，否则 None。限流时指出是谁（Worker.throttle）用它。"""
    pk = (u.get("pks") or [None])[-1]
    c = pk[1] if pk and t - pk[0] <= 2 * _C.PEAK_WIN else u.get("cores")
    return c if c is not None and c >= give * _C.CPU_OVER_RATIO and c - give >= _C.CPU_OVER_MIN else None


def job_cpus(v):
    """核数取整（CPU 记账与开跑时导出的 LABMON_CPUS 同一个口径）：四舍五入、至少 1；写明 0 的是 0（不记账，导出时仍给 1）。配额另按向下取整（cpu_cap）。"""
    return 0 if v == 0 else max(1, int(v + 0.5))


def cpu_cap(quota, src=None):
    """记账用的 CPU 上限：没设上限或 <=0 为 None（不记 CPU）；
    来自真实 Linux cgroup CFS 配额（src == "cfs"）时，从向下取整的配额中扣除安全留白
    max(CFS_HEADROOM_MIN, int(quota * CFS_HEADROOM_FRAC + 0.5))（17 核留 1 核→16 核，低配 <=2 核保底至少 1 核），
    吸收多任务 100ms 周期抖动与系统开销（#301）；非 CFS（macOS 默认、配置软配额或未标明来源）保持配额向下取整（7.5 核按 7），至少 1。"""
    if not quota or quota <= 0:
        return None
    base = int(quota)
    if src == "cfs":
        reserve = max(_C.CFS_HEADROOM_MIN, int(quota * _C.CFS_HEADROOM_FRAC + 0.5))
        return max(1, base - reserve)
    return max(1, base)


def host_cpu_ticks():
    """全机非空闲累计 ticks：Linux 读 `/proc/stat` 首行 `cpu`（user+nice+system+irq+softirq+steal），
    Windows 无 /proc 时走 Win32 `GetSystemTimes`（100Hz 口径）；读不到为 None。
    无 cgroup CPU 计数时用于求全机 `cpu_used`，不受子进程退出被父进程回收导致的重复累计影响。"""
    for ln in (_C.read(os.path.join(_C.PROC, "stat"), "") or "").splitlines():
        if ln.startswith("cpu "):
            cols = ints(ln.split()[1:])
            if cols and len(cols) >= 4:
                # 顺序：user nice system idle iowait irq softirq steal [guest guest_nice]
                busy = cols[0] + cols[1] + cols[2]
                for idx in (5, 6, 7):
                    if idx < len(cols):
                        busy += cols[idx]
                return busy
            break
    if _OS.win_probe_ok(_C.PROC):
        return _OS.win_host_cpu_ticks()
    return None


def cpu_quota():
    """容器的 CPU 配额（核数，cgroup v1 / v2；没设上限或读不到为 None）。"""
    q, per = cg("cpu/cpu.cfs_quota_us"), cg("cpu/cpu.cfs_period_us")
    if q is None and cg("cpu.max"):
        q, per = (cg("cpu.max").split() + ["100000"])[:2]
    return int(q) / int(per) if q and q.lstrip("-").isdigit() and int(q) > 0 and per and per.isdigit() else None


def host_info(gpus, data_root):
    """主机现状：容器内存（cgroup v1 / v2，读不到用 /proc/meminfo，Windows 走 GlobalMemoryStatusEx，macOS 走 vm_stat）、CPU 配额与累计用时、磁盘、容器/主机启动时间、各卡。
    内存的 used 是工作集（用量 − 不活跃页缓存，只显示）；anon 是收不回的（用量 − 文件页，mem_unevictable），放行（mem_room）、内存闸门、
    借来的主机上算对方用量与快撞上限都用它：我们的任务读数据留下的活跃页缓存也在工作集里，内存紧时内核先回收它，不能算成别人的内存。"""
    h = {"gpus": gpus, "nproc": os.cpu_count()}
    lim, use = cg("memory/memory.limit_in_bytes", "memory.max"), cg("memory/memory.usage_in_bytes", "memory.current")
    if lim and lim.isdigit() and int(lim) < 2 ** 60 and use and use.isdigit():
        st = kv(cg("memory/memory.stat", "memory.stat"))
        stat = lambda k: int(st.get("total_" + k, st.get(k, 0)))      # noqa: E731 — v1 取含子组的 total_ 项，v2 只有不带前缀的
        h["mem"] = {"limit": int(lim) / _C.GIB, "used": (int(use) - stat("inactive_file")) / _C.GIB,
                    "anon": mem_unevictable(int(use), stat("active_file"), stat("inactive_file")) / _C.GIB, "src": "cgroup",
                    "peak": num(cg("memory/memory.max_usage_in_bytes", "memory.peak"), 0) / _C.GIB or None,
                    "failcnt": num(cg("memory/memory.failcnt")), "oom_kill": oom_kills()}
    else:
        mi = {k.rstrip(":"): int(v) * 1024 for k, v in kv(_C.read(os.path.join(_C.PROC, "meminfo"))).items() if v.isdigit()}
        if mi.get("MemTotal"):
            h["mem"] = {"limit": mi["MemTotal"] / _C.GIB, "used": (mi["MemTotal"] - mi.get("MemAvailable", 0)) / _C.GIB,
                        "anon": (mi.get("AnonPages", 0) + mi.get("Shmem", 0)) / _C.GIB, "src": "meminfo"}
        elif _OS.win_probe_ok(_C.PROC):
            wm = _OS.win_mem_info()
            if wm:
                h["mem"] = wm
        elif _C.posix_fallback_ok() and is_darwin():
            dm = darwin_mem_info()
            if dm:
                h["mem"] = dm
    h["cpu_quota"] = cpu_quota()
    if h["cpu_quota"] is not None:
        h["cpu_quota_src"] = "cfs"
    if _OS.is_windows():
        h["os"] = "windows"
    elif _C.posix_fallback_ok() and is_darwin():
        h["os"] = "darwin"
        if not h.get("nproc"):
            nc = sysctl_val("hw.ncpu")
            if nc and nc.isdigit():
                h["nproc"] = int(nc)
        if h["cpu_quota"] is None and h.get("nproc"):
            h["cpu_quota"] = darwin_cpu_quota(h["nproc"])
            h["cpu_quota_src"] = "macos_default"
    usage = cg("cpuacct/cpuacct.usage", "cpu,cpuacct/cpuacct.usage")
    if usage is None and cg("cpu.stat"):
        usage = str(int(kv(cg("cpu.stat")).get("usage_usec", 0)) * 1000)
    h["cpu_ns"] = int(usage) if usage and usage.isdigit() else None
    h["disk"] = []
    disk_kind = "local" if os.environ.get("LABMON_STANDALONE") == "1" else "shared"
    fake_free = os.environ.get("LABMON_FAKE_DISK_FREE_GB")
    used_fake = False
    if fake_free:
        try:
            fg = float(fake_free)
            raw_tot = os.environ.get("LABMON_FAKE_DISK_TOTAL_GB")
            tg = float(raw_tot) if raw_tot else max(fg * 2.0, 500.0)
            if math.isfinite(fg) and math.isfinite(tg) and fg >= 0 and tg > 0:
                tg = max(tg, fg)
                h["disk"].append({"path": data_root, "free": fg, "total": tg, "kind": disk_kind})
                used_fake = True
        except ValueError:
            pass
    if not used_fake:
        try:
            du = shutil.disk_usage(data_root)
            h["disk"].append({"path": data_root, "free": du.free / _C.GIB, "total": du.total / _C.GIB,
                              "kind": disk_kind})
        except OSError:
            pass
    h["started"] = _C.started_at(1)          # 容器/主机启动时间（Linux 为 PID 1，Windows 为 GetTickCount64，macOS 为 kern.boottime）
    h["rootfs"] = rootfs_info()
    if is_wsl():
        h["wsl"] = True
    return h


def tmp_limits(root, pol):
    """临时盘闸门和任务预算共用停止线。显式零值关闭字节限制。"""
    stop, hyst = pol.get("tmp_stop_gb"), _C.DISK_HYST_GB
    if stop is None:
        stop = TMP_STOP_GB
        total = root.get("tmp_total_gb")
        if total:
            stop = min(stop, total / 4)
            hyst = min(hyst, total / 16)
    return stop, hyst


def tmp_space_why(space):
    """完整状态和去掉 why 的受限状态共用，仅显示整盘余量和阈值。"""
    free, stop = space["free"], space["stop"]
    detail = "剩 %.1f GiB" % free
    if "quota" in space:
        detail = "容器配额余 %.1f GiB / 宿主机实余 %.1f GiB" % (space["quota"], free)
    return "本地临时盘%s，停止线 %g GiB，暂停接新至余量回升到 %g GiB" % (detail, stop, space.get("recover", stop + _C.DISK_HYST_GB))


def _root_mounts():
    """只取根盘、临时盘和容器绑定文件，挂载点按容器内路径判断。"""
    mounts = {}
    for line in (_C.read(os.path.join(_C.PROC, "self", "mountinfo"), "") or "").splitlines():
        left, _, right = line.partition(" - ")
        fields, fs = left.split(), right.split()
        if len(fields) >= 5 and len(fs) >= 3 and fields[4] in ("/", "/tmp", "/etc/hosts", "/etc/resolv.conf"):
            mounts[fields[4]] = (fs[0], fields[3], fs[2])
    return mounts


def _overlay_binds(mounts):
    """只采信与写入层共用存储目录的本地盘绑定文件。路径仅在本机比较。"""
    opts = mounts.get("/", ("", "", ""))[2]
    upper = next((o[9:] for o in opts.split(",") if o.startswith("upperdir=")), "")
    if not upper.startswith("/"):
        return  # 隔离容器可能隐藏写入层，无法确认同卷时只用容器读数。
    for path in ("/etc/hosts", "/etc/resolv.conf"):
        fs, root, _ = mounts.get(path, ("", "", ""))
        if fs not in ("xfs", "ext4", "ext3", "btrfs", "zfs", "f2fs") or not root.startswith("/"):
            continue
        # 按完整目录比较，排除不同存储根仅共享的上级目录。
        common = os.path.commonpath((upper, os.path.dirname(root)))
        # Docker 数据目录独立挂载时，root 从分区根算起，upperdir 仍是宿主机全路径。
        docker_partition = "/overlay2/" in upper and root.startswith("/containers/")
        if docker_partition or common not in ("/", "/var", "/var/lib", "/mnt", "/media", "/run", "/srv"):
            yield path


def rootfs_info():
    """容器根盘（ROOTFS）开机以来的新写入，续租、关机、换人会清空（#149）。单位 GiB：used 已用、total 总量（容器的配额）、fs 文件系统类型。
    ok：根盘是 overlay、总量比同存储目录的宿主绑定卷小一成以上，即有项目配额：这时已用只算这个容器
    上层写的东西，就是续租会清掉的量；否则（不是 overlay、看不出宿主盘、没配额）测不准，LocalDisk 也不扫整个根盘。
    shm：/dev/shm 是容器私有的（挂载来源是 shm）时它的已用（续租同样清掉）；与宿主共用的 tmpfs不算这台的。Windows 非容器直接为 None。"""
    if _OS.is_windows():
        return None
    mounts = {}
    for ln in (_C.read(os.path.join(_C.PROC, "mounts"), "") or "").splitlines():
        f = ln.split()
        if len(f) >= 3:
            mounts[f[1]] = (f[0], f[2])
    try:
        s = shutil.disk_usage(_C.ROOTFS)
    except OSError:
        return None
    total, used = s.total, s.used
    records = _root_mounts()
    fs = records["/"][0] if "/" in records else mounts.get("/", (None, None))[1]
    out = {"used": round(used / _C.GIB, 3), "total": round(total / _C.GIB, 3), "fs": fs, "ok": False}
    if fs == "overlay":
        for path in _overlay_binds(records):
            try:
                e = shutil.disk_usage(os.path.join(_C.ROOTFS, path[1:]))
            except OSError:
                continue
            out["ok"] = total < 0.9 * e.total
            out.update(host_total=e.total / _C.GIB, host_free=e.free / _C.GIB)
            break
    try:
        tmp = shutil.disk_usage(os.path.join(_C.ROOTFS, "tmp"))
        # 准入比较保留原始精度，避免小卷余量舍入为零。
        free = tmp.free / _C.GIB
        capacity = tmp.total / _C.GIB
        effective = free
        if "host_free" in out and "/tmp" not in records:
            capacity = min(capacity, out["host_total"])
            effective = min(free, out["host_free"])
        out.update(tmp_total_gb=capacity, tmp_free_gb=free, tmp_effective_free_gb=effective)
    except OSError:
        pass
    shm_path = os.path.join(_C.ROOTFS, "dev/shm")
    try:
        d = shutil.disk_usage(shm_path)
        out["shm_total"] = round(d.total / _C.GIB, 3)
        if mounts.get("/dev/shm", ("",))[0] == "shm":
            out["shm"] = round(d.used / _C.GIB, 3)
    except OSError:
        pass
    return out


def cpu_since(ticks, prev):
    """一棵进程树这一段用掉的 CPU 秒：本轮各进程累计（ticks，含已回收子进程的）之和比上一轮之和的增量，负数按 0。
    子进程被回收时它一生的 CPU 并进父进程，按整棵树求和不重不漏；回收者不在树里、整棵树没了时差值为负，按 0。
    任务的用量（measure）与保活进程树的核数（Worker.ka_cores）共用。prev 为 None（上一轮没量过）时是 0。"""
    return max(0.0, (ticks - prev) / _OS.clk_tck()) if prev is not None else 0.0


def job_procs(procs, jobs, self_pid=None, extra_pids=None):
    """各任务此刻的进程 {id(任务): [pid]}：统一经 proc_tree 归集，排除 worker 自身子树及其他运行中任务的根树。
    - 单元（slot）先归集：按根进程 PPID 树认；当根拥有独立进程组（pgid == root_pid 且不同于 worker 自身 pgid）时，
      并入同 pgid 进程及其子孙（脱壳/孤儿子进程不漏计；与其他进程共享 pgid 时不按 pgid 合并，避免误拉）。
    - 清单任务（及旧 gpu_queue.sh 的 ext）后归集：按根进程 PPID 树认；根拥有独立会话（sid == root_pid 且不同于 worker 自身 sid）时
      并入同 sid 进程，拥有独立进程组（pgid == root_pid 且不同于 worker 自身 pgid）时并入同 pgid 进程，再统一展开其子孙；
      已归属单元（如登记成清单任务的监督进程所起的单元）或其他任务的进程不重复记。
    - extra_pids（可选，{根 PID: [扩展成员 PID]}，如 Windows WinJob.pids()）：在同一排他规则（跳过 worker_pids、已归属
      claimed 与其他任务根）内并入根集合再经 proc_tree 展开，确保外层清单的 Job Object 不会把内层 slot 的进程抢回。"""
    wpid = os.getpid() if self_pid is None else self_pid
    wp = procs.get(wpid) or {}
    w_pgid, w_sid = wp.get("pgid"), wp.get("sid")
    all_roots = {j["pid"] for j in jobs}
    worker_pids = set(proc_tree(procs, [wpid], exclude=all_roots - {wpid})) | ({wpid} if wpid is not None else set())
    extra_map = extra_pids or {}

    def collect(j, claimed, use_sid):
        rpid = j["pid"]
        excl = worker_pids | claimed | (all_roots - {rpid})
        p = procs.get(rpid)
        roots, pgids = [rpid], ()
        if p is not None:
            if p.get("pgid") == rpid and rpid != w_pgid:
                pgids = (rpid,)
            if use_sid and p.get("sid") == rpid and rpid != w_sid:
                roots += [pid for pid, x in procs.items() if x.get("sid") == rpid]
        else:
            if rpid != w_pgid:
                pgids = (rpid,)
            if use_sid and rpid != w_sid:
                roots += [pid for pid, x in procs.items() if x.get("sid") == rpid]
        for ep in (extra_map.get(rpid) or ()):
            if ep in procs and ep not in excl:
                roots.append(ep)
        return proc_tree(procs, roots, pgids=pgids, exclude=excl)

    mine, claimed = {}, set()
    for is_slot in (True, False):
        for j in jobs:
            if (j.get("kind") == "slot") != is_slot:
                continue
            pids = collect(j, claimed, use_sid=not is_slot)
            mine[id(j)] = pids
            claimed.update(pids)
    return mine


def win_mean(w, t, span, n=3, column=1):
    """利用率窗口 w [(时刻, 值)] 里近 span 秒的样本平均（一位小数）；不到 n 个样本为 None。
    「在用时多高」（util10）与「吃满程度」（gpu_busy）两种口径共用（Worker.util_window 记样本，#51）。"""
    v = [x[column] for x in w if t - x[0] <= span and x[column] is not None]
    return round(sum(v) / len(v), 1) if len(v) >= n else None


def job_sus(j, now):
    """运行中或刚结束的任务累计被 SIGSTOP 挂起的秒数（measure 记在 use.sus_s，夹在 [0, now - t0] 内）。
    Worker.usage_rec、Worker.finish、Worker.run_end 与 run_tot 共用（#149）。"""
    wall = max(0.0, now - j["t0"])
    return min(wall, max(0.0, float((j.get("use") or {}).get("sus_s") or 0.0)))


def reset_vram_clock(u):
    for key in ("vram_pk0", "vram_peak_t", "vram_peak_ref"):
        u.pop(key, None)


def _vram_clock(u, t, peak_mb):
    """只计连续可测区间，参考峰值用 GiB。失测不清记账峰值。"""
    if not peak_mb:
        reset_vram_clock(u)
        return
    peak = peak_mb / 1024
    ref = u.get("vram_peak_ref")
    if ref is None or t - u["t"] > _C.STATUS_STALE_S:
        u.update(vram_pk0=t, vram_peak_t=t, vram_peak_ref=peak)
    elif peak > ref + max(_C.VRAM_PEAK_STEP_GB, ref * _C.VRAM_PEAK_STEP_FRAC):
        u.update(vram_peak_t=t, vram_peak_ref=peak)


def resume_use(old, t0, status_t):
    """接管保留积分和已确认的挂起秒数，重新观测挂起。旧状态缺卡秒时仅衔接一次。"""
    u = dict(old.get("use") or {})
    reset_vram_clock(u)
    u.pop("sus_on", None)
    if old.get("hold") or _C.is_hold(old.get("name")):
        u["gpu_s"] = 0.0
    elif "gpu_s" not in u and old.get("gpu_s") is not None and status_t is not None:
        u.update(gpu_s=old["gpu_s"], gpu_t=status_t)
    elif "gpu_s" not in u and old.get("cards") is not None:
        t = u.get("t", status_t or t0)
        u.update(gpu_s=old["cards"] * max(0, t - t0 - u.get("sus_s", 0)), gpu_t=t)
        if u.get("c_spans"):
            u["c_gpu_s"] = min(u["gpu_s"], old["cards"] * sum(b - a for a, b in u["c_spans"]))
    elif "gpu_s" not in u:
        u["gpu_t"] = t0 + u.get("sus_s", 0)
    return u


def gpu_seconds(j, t, cards):
    """采样与最后不足一轮的尾段共用，时间回拨不重复累加。"""
    u = j.get("use") or {}
    start = u.get("gpu_t")
    if start is None:
        start = u.get("t", t) if "gpu_s" in u else j.get("t0", t) + u.get("sus_s", 0)
    return u.get("gpu_s", 0.0) + cards * max(0, t - start)


def card_conc(j, on, jobs):
    """此刻任务 j 所用的卡 on（非空）上平均几条 labmon 任务（含自己；jobs 里的占位任务不算，按对象去重，多卡取各卡平均）。
    measure 按它累计按时间加权的 conc（用量行同名字段，duration 挑记录比的就是它），Worker.k_of 在还没量到 conc 时按它回退（#67、#86）。"""
    return sum(len({id(o) for o in jobs if not _C.is_hold(o["name"]) and g in (o.get("gpus") or [])} | {id(j)}) for g in on) / len(on)


def _mem_ratio(mem):
    if isinstance(mem, dict):
        lim, anon = mem.get("limit"), mem.get("anon")
        if _mfin(lim) and lim > 0 and _mfin(anon):
            return anon / lim
    return None


def mem_gate_step(prev, m):
    """收不回的内存达到上限的 90% 暂停放行，降至 85% 恢复。"""
    ratio = _mem_ratio(m)
    if ratio is None or ratio <= _C.GATE_OFF:
        return False
    return ratio >= _C.GATE or bool(prev)


def ram_shrink_gate_step(was, mem):
    """整机物理内存水位滞回熔断唯一实现（#873，measure.mem_events 与 sched.ram_shrink_off_reason 共用）：
    anon/limit >= RAM_SHRINK_STOP 停缩，< RAM_SHRINK_RESUME 恢复；中间带或单轮 mem 瞬态缺失保留原状态 was（对齐 thr_step）。"""
    ratio = _mem_ratio(mem)
    if ratio is None:
        return bool(was)
    if ratio >= _C.RAM_SHRINK_STOP - 1e-9:
        return True
    if ratio < _C.RAM_SHRINK_RESUME - 1e-9:
        return False
    return bool(was)


class MeasureMixin:

    def _ext_sample(self):
        oth = getattr(self, "other", None) or {}
        if not oth:
            return {}
        u2i = {g["uuid"]: g["i"] for g in (getattr(self, "info", None) or {}).get("gpus") or () if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None}
        ka, bl, un = set(oth.get("ka") or ()), getattr(self, "back_last", None) or {}, oth.get("unacct") or {}
        vv = {str(u2i[u]): int(round(mb)) for u, mb in (oth.get("vram") or {}).items() if u not in ka and u in u2i and _mfin(mb) and mb >= 64.0}
        # 借用退让可因未核实的物理占用保守拦停，不能据此给回归新增外部占卡样本。
        busy = {u for u, v in un.items() if _C.external_busy(v)}
        busy.update(u for u in bl if u in (oth.get("gid") or {}) and un.get(u, {}).get("kind") != "unavailable")
        bs = sorted(u2i[u] for u in busy if u in u2i and u not in ka)
        return {**({"v": vv} if vv else {}), **({"b": bs} if bs else {}),
                **{d: round(float(oth[s]), 1) for s, d in (("ram", "r"), ("cpu", "c")) if _mfin(oth.get(s)) and oth[s] >= 0.2},
                **({"w": 1} if callable(getattr(self, "guest", None)) and self.guest() and any(k in bl for k in ("ram", "cpu")) else {})}

    def ext_reg_profile(self, now):
        psig = file_sig(self.p.press)
        if psig != getattr(self, "_press_sig", _PRESS_UNSET):
            self._press_sig, self._ext_prof_cache = psig, None
            if psig is not None:
                self.prows = [r for r in _C.load_jsonl(self.p.press) if (r.get("t") or 0) >= now - _C.PRESS_KEEP_S]
        c = getattr(self, "_ext_prof_cache", None)
        if c is not None and c[0] == len(self.prows) and now - c[1] < _C.PRESS_EVERY:
            return c[2]
        p = ext_profile(self.prows, now)
        self._ext_prof_cache = (len(self.prows), now, p)
        return p

    def press(self, t):
        """主机 CPU/IO 压力与每 PRESS_EVERY 写 press.jsonl（含外部占用 ext 供推演统计回归，真放行不看它）。"""
        if self.pdev is None and t - self.pdev_t >= _C.PRESS_EVERY:
            self.pdev, self.pdev_t = local_dev(), t
        raw = press_raw(self.pdev, t)
        self.pwin.append(raw)
        while len(self.pwin) > 2 and t - self.pwin[1]["t"] >= _C.PRESS_WIN:   # 起点留最近一份满 PRESS_WIN 秒的
            self.pwin.pop(0)
        if self.plast is None:
            self.plast = raw
        elif t - self.plast["t"] >= _C.PRESS_EVERY:
            row = dict(press_rates(self.plast, raw), t=round(t), ext=self._ext_sample())
            self.prows = [r for r in self.prows if r["t"] >= t - _C.PRESS_KEEP_S] + [row]
            self._ext_prof_cache = None
            self.plast = raw
            try:              # 写不进只少一行历史（基线照用内存里的），不拖垮这一轮采样；下个 PRESS_EVERY 再试，连续失败只记一次日志
                _C.append_jsonl(self.p.press, row, _C.PRESS_KEEP_S)
                self._press_sig = file_sig(self.p.press)
                self.pfail = False
            except OSError as e:
                if not self.pfail:
                    self.wlog("press.jsonl 写不进（%s）：压力历史先只留在内存，每 %d 秒再试" % (e, _C.PRESS_EVERY))
                self.pfail = True
        r = press_rates(self.pwin[0], raw) if len(self.pwin) > 1 else dict.fromkeys(("thr", "ms", "ops", "mib", "busy", "await"))
        self.thr_since = thr_step(self.thr_since, r["thr"], t)
        base, n = io_base(self.prows, t)
        nf = {"path": _C.DATA_ROOT, "addr": raw["nfs"]["addr"], "ms": r["ms"], "ops": r["ops"], "mib": r["mib"], "base": base, "n": n,
              "need": _C.IO_BASE_N, "floor": _C.IO_SLOW_MS, "min_ops": _C.IO_MIN_OPS} if raw["nfs"] else None
        if nf:
            nf["slow"] = nfs_slow(nf)
        return {"thr": r["thr"], "psi": raw["psi"], "nfs": nf,
                "disk": {"dev": raw["disk"]["name"], "busy": r["busy"], "await": r["await"]} if raw["disk"] else None}

    def throttle(self, now):
        """状态的 throttle（#39）：这一段 CPU 限流（thr_step）的起点 since、已持续 for 秒、此刻的 thr、持续满 THR_HOLD_S 的 alert，
        超核的任务 over [{project, name, cores, give}]（cpu_over；give 是开跑时导出的 LABMON_CPUS，按核数从多到少；占位任务不算），
        labmon 之外此刻占的核 other（不含保活，含旧 gpu_queue.sh 的任务，同 cpu_room；算不出为 None）。没在限流为 None。看板的告警与 fit 都只读它，门槛只在这里。"""
        if self.thr_since is None:
            return None
        over = []
        for j in self.running.values():
            if _C.is_hold(j["name"]) or not j.get("est"):
                continue
            give = self.cpus_for(j)
            c = cpu_over(j.get("use") or {}, give, now)
            if c is not None:
                over.append({"project": j.get("project"), "name": j["name"], "cores": round(c, 1), "give": give})
        oc = self.other["cpu"]
        if oc is not None:                    # 旧 gpu_queue.sh 的任务不记账，此刻用的核算 labmon 之外（同 cpu_room）
            oc += sum((j.get("use") or {}).get("cores") or 0.0 for j in self.ext.values())
        return {"since": round(self.thr_since), "for": round(now - self.thr_since), "thr": (self.info.get("press") or {}).get("thr"),
                "alert": now - self.thr_since >= _C.THR_HOLD_S, "over": sorted(over, key=lambda o: -o["cores"]),
                "other": None if oc is None else round(oc, 1)}

    def io_yield(self, key, now):
        """共享盘慢（nfs_slow）时推迟一件读写共享盘的事（扫描 "scan"、本地盘扫描 "lscan"、拷本地依赖 (请求 key, 任务)）：返回推迟的说明；不慢、或这件事已连着推迟满
        IO_YIELD_MAX_S 时返回 None（满了就照做这一次、计时清零：一直慢时每 IO_YIELD_MAX_S 做一件，不会永远不扫、不拷）。开始推迟时记一次 worker.log。"""
        nf = self.slow
        if not nf:
            self.defer.pop(key, None)
            return None
        t0 = self.defer.setdefault(key, now)
        if now - t0 >= _C.IO_YIELD_MAX_S:
            self.defer.pop(key)
            self.wlog("共享盘仍慢，已推迟满 %d 分钟，照做一次%s" % (_C.IO_YIELD_MAX_S / 60, _C.IO_WHAT.get(key) or "拷 %s 的本地依赖" % key[1]))
            return None
        why = "共享盘慢（此刻 %.0f ms/次，本机基线 %.0f）" % (nf["ms"], nf["base"])
        if t0 == now:
            self.wlog("%s：推迟%s" % (why, _C.IO_WHAT.get(key) or "拷 %s 的本地依赖" % key[1]))
        return why

    def ext_jobs(self, queues):
        """旧 gpu_queue.sh 正在跑的任务（状态目录的 current 指着、lock 是 gpu_queue 的）：只统计用量，不管；沿用上一轮的记录（用量累计在里面）。"""
        ext = {}
        for q in queues:
            if q.get("sleeping"):
                continue
            cur = None if self.lane(q["key"]) else (_Q.read_current(q["state"]) or [None])[0]   # 旧 gpu_queue.sh 一次只跑一个
            if not cur or not cur[1] or not _C.alive(_C.read_pid(os.path.join(q["state"], "lock")), ("gpu_queue",)):
                continue
            k = q["key"] + ":" + cur[0]
            ext[k] = self.ext.get(k) or {"name": cur[0], "pid": cur[1], "t0": cur[2], "q": q, "gpus": [], "use": {}, "ext": True,
                                         "project": q["project"], "excl": None, "cmd": _Q.job_cmd(q, cur[0]) or ""}
        return ext

    def util10(self, t):
        """各卡近 UTIL_WIN_S 的「在用时多高」{UUID: %}（不算保活在的那几轮；样本少于 3 个的不列，win_mean）：状态的 util10（fit 读它）、并行清单加行门槛（local_cards）共用。"""
        return {k: round(v) for k, w in self.uwin.items() for v in [win_mean(w, t, _C.UTIL_WIN_S)] if v is not None}

    def util_window(self, gpus, gp, t, jobs, apps_ok, unacct_busy=()):
        """各卡利用率的两个窗口（#51），都按 win_mean 取平均：
        uwin「在用时多高」近 UTIL_WIN_S 秒，卡上有保活的那几轮不记（它只是占着卡；util10，fit 列出来看）；
        bwin「吃满程度」近 BUSY_WIN_S 秒，卡上只有保活（ka.sh 管的与停不了的）的那几轮记 0（gpu_busy，页面上的利用率）。"""
        ka_on = {g["uuid"] for g in gp if g["owner"] == "keepalive"}
        work = {g["uuid"] for g in gp if g["owner"] != "keepalive" and not g.get("ka")}
        only_ka = {g["uuid"] for g in gp if g["owner"] == "keepalive" or g.get("ka")} - work
        # 按物理卡去重，任务预处理时即使还没有 GPU 进程也已占卡。
        cards = {g["uuid"] for g in gpus}
        allocated = work.union(card for j in jobs for card in allocated_cards(j, cards))
        allocated.update(unacct_busy)
        self.bka = {}
        for g in gpus:
            w = self.uwin.setdefault(g["uuid"], [])
            b = self.bwin.setdefault(g["uuid"], [])
            if g.get("util") is not None:
                if g["uuid"] not in ka_on:
                    w.append((t, g["util"]))
            if g.get("util") is not None or g.get("backend") == "rocm":
                alloc = 100 if g["uuid"] in allocated else (0 if apps_ok else None)
                b.append((t, 0 if g["uuid"] in only_ka else g["util"], alloc))
                if g["uuid"] in only_ka:
                    self.bka[g["uuid"]] = g["util"]
            w[:] = [x for x in w if t - x[0] <= _C.UTIL_WIN_S]
            b[:] = [x for x in b if t - x[0] <= _C.BUSY_WIN_S]

    def busy_view(self, t):
        """状态的 gpu_busy：各卡「吃满程度」{now 此刻, m10 近 10 分钟, h1 近 1 小时, cov 1 小时窗口实际覆盖的秒数（worker 刚起时不满）,
        ka 此刻只有保活时保活顶出来的原值}。样本不够 3 个的平均为 None。"""
        out = {}
        for k, b in self.bwin.items():
            if not b:
                continue
            out[k] = {"now": b[-1][1], "m10": win_mean(b, t, _C.UTIL_WIN_S), "h1": win_mean(b, t, _C.BUSY_WIN_S), "cov": round(t - b[0][0]),
                      "alloc10": win_mean(b, t, _C.UTIL_WIN_S, column=2),
                      **({"ka": self.bka[k]} if k in self.bka else {})}
        return out

    def refresh_rates(self, jobs=None, rates=None, mono_now=None):
        jobs = self.running.values() if jobs is None else jobs
        if rates is None:
            rates = self.live_accounting(jobs)[1]
        mn = _C.time.monotonic() if mono_now is None else mono_now
        for j in jobs:
            if not j.get("ext"):
                _RT.advance(j, mn, rates[id(j)])

    def gpu_sample(self, t, jobs=None, only=None, mono_now=None):
        """同一轮先量完全部任务，再按显存、算力与挂起状态统一分摊。"""
        jobs = self.running.values() if jobs is None else jobs
        shares, rates = self.live_accounting(jobs)
        self.refresh_rates(jobs, rates, mono_now)
        for j in jobs if only is None else only:
            u = j.setdefault("use", {})
            u.update(gpu_s=gpu_seconds(j, t, shares[id(j)]), gpu_t=max(t, u.get("gpu_t", t)))
        return shares

    def measure(self, j, pids, procs, gp, util, ovram, jobs, t, unacct=None, mps_cards=(), gp_ok=True, batch=False):
        """量一个任务这一轮的用量（写进 j["use"]）：内存（PSS 之和）与峰值、核数与累计 CPU、读写（进程树 /proc/<pid>/io 之和：此刻 MiB/s、
        累计字节 rd_b / wr_b）、核数与读写的 1 分钟峰值（PEAK_WIN 秒一个窗口）、近 CPU_WARM_S 内各 1 分钟窗口的核数 pks [[窗口结束时刻, 核数]]
        与从何时起量它的 pk0（CPU 记账的回收按它们，cpu_warm、Worker.acct）、同卡并行数 conc、显存（按卡）与峰值、所用卡的平均利用率，
        以及运行期间同卡、同机还有谁（with_gpu、with_host）、所用的卡上有没有过 labmon 之外的进程（owner_gpu）。返回此刻所用的卡。
        CPU（cpu_since）与读写都是累计计数求差：子进程被回收时并进父进程，求和不重不漏；回收者不在树里时那一轮差值为负，按 0 算。
        逐进程显存不可测时沿用已有峰值，不计独跑利用率，不把空表当成离卡。
        GPU 段（#582，显存让出 Worker.vram_release 与用量行的 v_back、v_tail 用）：v_last 最近一次本任务有显存的时刻；用过卡之后没了显存，v_off 记第一次量到 0 的时刻；
        离卡满 VRAM_REL_S 后又有显存算回了一次卡（v_back 加一）。只认 GPU 进程查询成功（gp_ok）的轮：nvidia-smi 超时那一轮什么都看不到，不算离卡。"""
        u = j.setdefault("use", {})
        ram = sum(mem_of(p, procs) for p in pids) / _C.GIB
        ticks = sum(procs[p]["ticks"] for p in pids)
        cur_pticks = {p: (procs[p].get("start"), procs[p]["ticks"]) for p in pids} if _OS.is_windows() else None
        io = [proc_io(p) for p in pids]
        rd, wr = sum(x[0] for x in io), sum(x[1] for x in io)
        vr = [g for g in gp if g["_j"] is j]
        obs = unacct or {}
        vb = {}
        for g in vr:
            if _gpu_mb(g):
                vb[g["uuid"]] = vb.get(g["uuid"], 0.0) + g["mb"]
            elif gp_ok and "estimate" in obs.get(g["uuid"], {}):
                vb[g["uuid"]] = obs[g["uuid"]]["estimate"]
                u["vram_estimated"] = True  # 本次运行不再据空表推断离卡
        vram = sum(vb.values())
        if j.get("ext") and vr:
            j["gpus"] = sorted({g["uuid"] for g in vr})
        on = set(j["gpus"]) | set(vb)
        # 可见部分仍按卡保守记账，整条任务要所有绑定卡都可测才更新峰值。
        missing = on.difference(vb)
        unverified = any(obs.get(x, {}).get("kind") in UNVERIFIED_VRAM for x in on)
        vram_unmeasured = bool(on) and (
            not gp_ok or unverified or any(x in mps_cards or str(x).startswith("mps-") for x in on)
            or any(not _gpu_mb(g) and "estimate" not in obs.get(g["uuid"], {}) for g in vr)
            or bool(missing and (vr or u.get("v_last") is None or missing.intersection(obs))))
        if any(ovram.get(x) for x in on):
            j["owner_gpu"] = True             # 运行期间所用的卡上有过 labmon 之外的进程（借来的主机上据此判断显存 OOM 是不是被挤的）
        if vram_unmeasured:
            # 已经让出的旧时间仅在尚无本轮卡表时留给回卡检测，不能启动新的离卡计时。
            if gp_ok or unverified or not j.get("vrel"):
                u.pop("v_off", None)
        elif vram > 0:
            off = u.get("v_off") or j.get("_vrel0")
            if off is not None and t - off >= _C.VRAM_REL_S:
                u["v_back"] = u.get("v_back", 0) + 1
            u["v_last"] = round(t)
            u.pop("v_off", None)
        elif u.get("vram_estimated"):
            u.pop("v_off", None)
        elif u.get("v_off") is None and u.get("v_last") is not None:
            u["v_off"] = round(t)
        stopped = any(procs[p].get("state") == "T" for p in pids)
        if u.get("t") and t > u["t"]:
            if stopped and u.get("sus_on") and t - u["t"] <= _C.STATUS_STALE_S:
                dt_sus = t - u["t"]
                u["sus_s"] = round(u.get("sus_s", 0.0) + dt_sus, 1)
                if u.get("ram_peak_t") is not None:
                    u["ram_peak_t"] = round(u["ram_peak_t"] + dt_sus, 1)
            prev_pticks = j.get("_pticks")
            if cur_pticks is not None and prev_pticks is not None:
                # Windows GetProcessTimes 不向父进程累加已退出子进程 CPU：按 (pid, start) 逐成员差分再汇总，
                # 避免 DataLoader 等子进程退出时把父进程或其他成员的真实 CPU 增量扣掉（#403）
                dticks = 0
                for p, (pst, ptk) in cur_pticks.items():
                    prev = prev_pticks.get(p)
                    if prev is not None and prev[0] == pst:
                        dticks += max(0, ptk - prev[1])
                    else:
                        dticks += max(0, ptk)
                dc = dticks / _OS.clk_tck()
            else:
                dc = cpu_since(ticks, u.get("ticks"))
            u["cores"] = round(dc / (t - u["t"]), 2)
            u["cpu_s"], u["wall_s"] = u.get("cpu_s", 0) + dc, u.get("wall_s", 0) + t - u["t"]
            drd, dwr = max(0, rd - u.get("rchar", rd)), max(0, wr - u.get("wchar", wr))
            u["rd"], u["wr"] = round(drd / (t - u["t"]) / _C.MIB, 2), round(dwr / (t - u["t"]) / _C.MIB, 2)
            u["rd_b"], u["wr_b"] = u.get("rd_b", 0) + drd, u.get("wr_b", 0) + dwr
            pw = u.get("pw")                  # 峰值窗口的起点 [时刻, 累计 CPU 秒, 累计读, 累计写]
            if pw and t - pw[0] >= _C.PEAK_WIN:
                w = t - pw[0]
                for k, v in (("cores_peak", (u["cpu_s"] - pw[1]) / w), ("rd_peak", (u["rd_b"] - pw[2]) / w / _C.MIB), ("wr_peak", (u["wr_b"] - pw[3]) / w / _C.MIB)):
                    u[k] = round(max(v, u.get(k) or 0), 2)
                # 近 max(CPU_WARM_S, CPU_FIT_WARM_S) 内各 1 分钟窗口的核数 [[窗口结束时刻, 核数]]：acct 回收取近 CPU_WARM_S 子窗最大值，cpu_fit 取整段平均（#65、#292）
                keep_w = max(_C.CPU_WARM_S, _C.CPU_FIT_WARM_S)
                u["pks"] = [x for x in u.get("pks") or [] if t - x[0] < keep_w] + [[round(t), round((u["cpu_s"] - pw[1]) / w, 2)]]
            if not pw or t - pw[0] >= _C.PEAK_WIN:
                u["pw"] = [t, u["cpu_s"], u["rd_b"], u["wr_b"]]
            if on:                            # 同卡平均几条 labmon 任务（含自己，按时间加权；多卡取各卡平均）：duration 按它挑同类记录（#67）
                k = card_conc(j, on, jobs)
                u["conc_s"], u["conc_w"] = u.get("conc_s", 0) + k * (t - u["t"]), u.get("conc_w", 0) + t - u["t"]
                u["conc"] = round(u["conc_s"] / u["conc_w"], 2)
            ut = [util[g] for g in on if util.get(g) is not None]
            if ut and not vram_unmeasured:    # 所用卡的平均利用率（同卡有别人时是合计，记账时据 with_gpu 区分）
                u["util_s"], u["util_wall"] = u.get("util_s", 0) + sum(ut) / len(ut) * (t - u["t"]), u.get("util_wall", 0) + t - u["t"]
                u["util_mean"] = round(u["util_s"] / u["util_wall"])
        u.setdefault("pk0", round(t))         # 从何时起量窗口核数（pks）：开跑的就是开跑时，接管旧 worker 的从接管起，满 CPU_WARM_S 才回收
        ram_r = round(ram, 2)
        new_pk = round(max(ram, u.get("ram_peak") or 0.0), 2)
        u.setdefault("ram_pk0", round(t))     # 从何时起量内存峰值（#873）：接管旧 worker 无此字段时从接管起算（宁晚不早）
        if u.get("ram_peak_t") is None or u.get("ram_peak_ref") is None:
            u["ram_peak_t"] = round(t)
            u["ram_peak_ref"] = new_pk
        else:
            ref = float(u["ram_peak_ref"])
            if new_pk >= ref + max(_C.RAM_PEAK_STEP_GB, ref * _C.RAM_PEAK_STEP_FRAC) - 1e-9:
                u["ram_peak_t"] = round(t)
                u["ram_peak_ref"] = new_pk
        if stopped:
            u["sus_on"] = True
        else:
            u.pop("sus_on", None)
        if cur_pticks is not None:
            j["_pticks"] = cur_pticks
        card_now = max(vb.values()) if vb else 0.0
        # 数学不变量 max_i v_i >= sum(v_i) / n_g 恒成立（#889）：worker 升级接管旧任务且旧状态无 vram_card_peak 时，
        # 先按旧 vram_peak / 卡数 与旧 vram_by 最大值建下界，绝不用仅覆盖后半段的采样把历史单卡峰值压低至 0
        ng_pk = max(1, len(j.get("gpus") or ()), len(on), int(j.get("ngpu") or 0))
        prev_vp = u.get("vram_peak") or 0
        prev_cp = u.get("vram_card_peak")
        if prev_cp is None and (prev_vp or u.get("vram_by")):
            prev_cp = max(float(prev_vp) / ng_pk, max((float(v) for v in (u.get("vram_by") or {}).values()), default=0.0))
        new_vp = (prev_vp or None) if vram_unmeasured else max(vram, prev_vp)
        new_cp = (prev_cp or None) if vram_unmeasured else max(card_now, prev_cp or 0.0, (float(new_vp) / ng_pk) if new_vp else 0.0)
        measured = (not stopped and not vram_unmeasured and not u.get("vram_estimated")
                    and vram > 0 and len(on) == 1 and not on.intersection(obs))
        _vram_clock(u, t, new_cp if measured else None)
        u.update(t=t, ticks=ticks, rchar=rd, wchar=wr, nproc=len(pids), ram=ram_r, ram_peak=new_pk,
                 vram=None if vram_unmeasured else vram,
                 vram_peak=new_vp,
                 vram_card_peak=new_cp,
                 vram_by=vb)
        card, host = (sum(_C.intruders(s, on, jobs, gp, None, j, unacct=unacct), []) for s in ("gpu", "host"))
        u["with_host"] = sorted(set(u.get("with_host", [])) | set(host))[:8]
        u["with_gpu"] = sorted(set(u.get("with_gpu", [])) | set(card))[:8]
        if not batch:
            self.gpu_sample(t, jobs, only=(j,))
        return on

    def _update_mem_gate(self, prev_gate, m, now):
        """每轮更新准入状态。只记关闭，重复关闭沿用撞限日志的窗口长度，独立计时。"""
        was = self.gate
        self.gate = mem_gate_step(prev_gate, m)
        if was or not self.gate:
            return
        last = getattr(self, "_gate_log_t", None)
        if last is None or now - last >= _C.FAILCNT_WIN_S:
            self.event("gate", "内存闸门关闭，停止放行：收不回的内存 %.1f / %.1f GiB" % (m["anon"], m["limit"]))
            self._gate_log_t = now

    def mem_events(self, m, t=None, started=None):
        """内存闸门（收不回的内存到上限的 GATE；页缓存内核会先回收，不算）与撞上限事件（#262）：
        - 良性文件页缓存回收（大文件读写/mmap 触发）：无 oom_kill 且 anon / limit < GATE 时抑制 failcnt 刷屏；
        - 真实内存高压（anon / limit >= GATE）：首次（或距上次记事件已满 FAILCNT_WIN_S 且无积压）立即记，
          时间窗内继续递增则折叠累计，窗满记一条带累计增量与高压峰值的摘要；
        - 发生 oom_kill：立即记录（合并窗口内尚未输出的增量），不受时间窗延迟；跨重启恢复基线，容器重建计数归零平滑衔接（#873）。
        不改 oom_of 判定，也不改 status.json 里的原始 failcnt / oom_kill 字段。"""
        prev_gate = self.gate
        cur_st = started if started is not None else (self.info.get("started") if isinstance(getattr(self, "info", None), dict) else None)
        if _mfin(cur_st) and cur_st > 0:
            prev_st = getattr(self, "_prev_started", None)
            if isinstance(prev_st, (int, float)) and cur_st - prev_st > 60.0:
                # 容器重建/续租导致开机时刻明显变新：先清空旧容器遗留的 OOM 冷却、水位滞回与计数基线，再按新容器当下快照评估（#873）
                self.failcnt_oom = 0
                self.failcnt = None
                self.ram_oom_until = 0.0
                self.ram_shrink_hi = False
                prev_gate = False
            self._prev_started = float(cur_st)
        self.ram_shrink_hi = ram_shrink_gate_step(getattr(self, "ram_shrink_hi", False), m)
        if _mem_ratio(m) is None:
            self.gate = False
            return
        now = _C.time.time() if t is None else t
        raw_fc, raw_oom = m.get("failcnt"), m.get("oom_kill")
        fc = float(raw_fc) if _mfin(raw_fc) and raw_fc >= 0 else None
        oom = int(raw_oom) if _mfin(raw_oom) and raw_oom >= 0 else None
        fc_delta = int(fc - self.failcnt) if (fc is not None and self.failcnt is not None and fc > self.failcnt) else 0
        oom_delta = int(oom - self.failcnt_oom) if (oom is not None and self.failcnt_oom is not None and oom > self.failcnt_oom) else 0
        if fc is not None:
            self.failcnt = fc
        if oom is not None:
            if self.failcnt_oom is not None and oom == 0 and self.failcnt_oom > 0:
                # 无 started 信息但 cgroup oom_kill 计数明确归零重置（容器重建）：同步清零旧容器遗留冷却、计数与滞回水位
                self.ram_oom_until = 0.0
                self.failcnt = None
                self.ram_shrink_hi = ram_shrink_gate_step(False, m)
                prev_gate = False
            # 仅有效数值更新基线（容器重建无 started 时 oom < prev 平滑归新值）；单轮缺失或脏值保留原基线不抹零
            self.failcnt_oom = oom
        self._update_mem_gate(prev_gate, m, now)
        if oom_delta > 0:
            self.ram_oom_until = max(getattr(self, "ram_oom_until", 0.0) or 0.0, now + _C.RAM_OOM_COOL_S)
            tot = self.failcnt_pend + fc_delta
            last_fc = fc if fc is not None else self.failcnt_last_fc
            peak = max(self.failcnt_peak, m["anon"]) if self.failcnt_peak is not None else m["anon"]
            if tot > 0 and last_fc is not None:
                self.event("failcnt", "容器内存撞上限 %d 次并触发 OOM 杀进程 %d 次（累计撞上限 %d、OOM %d；收不回的内存 %.1f / %.1f GiB）" % (
                    tot, oom_delta, last_fc, oom, peak, m["limit"]))
            else:
                self.event("failcnt", "容器内存触发 OOM 杀进程 %d 次（累计 OOM %d；收不回的内存 %.1f / %.1f GiB）" % (
                    oom_delta, oom, peak, m["limit"]))
            self.failcnt_t, self.failcnt_pend, self.failcnt_peak, self.failcnt_last_fc = now, 0, None, None
            return
        had_pend = self.failcnt_pend > 0
        if fc_delta > 0 and mem_gate_step(False, m):  # 只按当轮高压计数，忽略滞回
            self.failcnt_pend += fc_delta
            self.failcnt_peak = max(self.failcnt_peak, m["anon"]) if self.failcnt_peak is not None else m["anon"]
            self.failcnt_last_fc = fc
        if self.failcnt_pend > 0 and (self.failcnt_t is None or now - self.failcnt_t >= _C.FAILCNT_WIN_S):
            peak = self.failcnt_peak if self.failcnt_peak is not None else m["anon"]
            last_fc = self.failcnt_last_fc if self.failcnt_last_fc is not None else fc
            if not had_pend:
                self.event("failcnt", "容器内存撞上限 %d 次（累计 %d；收不回的内存 %.1f / %.1f GiB）" % (
                    self.failcnt_pend, last_fc, peak, m["limit"]))
            else:
                mins = max(1, round((now - self.failcnt_t) / 60.0))
                self.event("failcnt", "近 %d 分钟容器内存撞上限 %d 次（累计 %d；高压峰值 %.1f / %.1f GiB）" % (
                    mins, self.failcnt_pend, last_fc, peak, m["limit"]))
            self.failcnt_t, self.failcnt_pend, self.failcnt_peak, self.failcnt_last_fc = now, 0, None, None

    def apply_cpu_quota(self, info, pol):
        """将主机配置的 cpu_quota 软配额接入有效 CPU 容量（#114）：
        - 无 cgroup 限额的独立机按配置值启用 CPU 记账；
        - macOS 桌面默认留核（cpu_quota_src == "macos_default"）允许配置值覆盖（可调大到 nproc 或调小）；
        - 已有 Linux cgroup 硬配额时收紧到配置值（且不超过逻辑核数 nproc）。"""
        cfg = (pol or {}).get("cpu_quota")
        if not (isinstance(info, dict) and cfg is not None and cfg > 0):
            return
        orig = float(info["cpu_quota"]) if info.get("cpu_quota") else None
        orig_src = info.get("cpu_quota_src")
        cands = [float(cfg)]
        if orig and orig_src != "macos_default":
            cands.append(orig)
        if info.get("nproc"):
            cands.append(float(info["nproc"]))
        new_q = min(cands)
        if orig and orig_src == "cfs":
            cfs_cap = cpu_cap(orig, "cfs")
            if max(1, int(new_q)) <= cfs_cap:
                info["cpu_quota"] = new_q
                info["cpu_quota_src"] = "config"
            return
        info["cpu_quota"] = new_q
        if orig_src == "macos_default" or not orig or new_q < orig - 1e-9:
            info["cpu_quota_src"] = "config"

    def disk_wait(self):
        """等待行可见，临时盘原因不带路径。"""
        dg = self.disk_gate
        if dg.get("tmp") and not dg.get("tmp_space"):
            return self._TMP_WHY % ""
        return dg.get("why") or "磁盘闸门：本地盘空间不足，暂停放新任务"

    _TMP_WHY = "本地临时盘%s inode 不足或不可写，暂停放新任务"

    def _tmp_pressure(self, gated, launch=False, force=False):
        """每轮只读余量。命名文件能检出 overlay 有余量却建不了目录项的情况。"""
        if _OS.is_windows():
            return False
        now = _C.time.monotonic()
        try:
            v = os.statvfs("/tmp")
            if v.f_files > 0:
                stop = max(1, min(v.f_files // 10, max(128, v.f_files // 100), 65536))
                if v.f_favail < stop * (2 if gated else 1):
                    return True
            age = now - getattr(self, "_tmp_checked", -100)
            if not force and age < (30 if gated else 5 if launch else 60):
                return gated
            self._tmp_checked = now
            with tempfile.NamedTemporaryFile(dir="/tmp") as f:
                f.write(b".")
            return False
        except OSError:
            return True

    def _tmp_failed(self):
        self._tmp_checked = _C.time.monotonic()
        if not self.disk_gate.get("tmp"):
            self._set_disk_gate(self.disk_gate, True)
        return self.disk_wait()

    def _set_disk_gate(self, gate, tmp, space=None):
        prev = self.disk_gate or {}
        if tmp or space:
            gate = dict(gate, tmp=True, work=gate["on"], on=True,
                        why=self._TMP_WHY % "（/tmp）")
        if space:
            gate["tmp_io"] = tmp  # 字节恢复时，仍要等 inode 和写入探针各自恢复
            gate.update(tmp_space=space, why=tmp_space_why(space))
        self.disk_gate = gate
        if bool(prev.get("on")) != gate["on"] or bool(prev.get("tmp")) != bool(gate.get("tmp")):
            self.event("disk_gate", gate["why"] or "磁盘闸门解除，恢复放行")

    def disk_events(self, info, pol, force=False):
        """本地盘低水位/软配额准入闸门（#114，复用内存闸门模式）：
        - 临时盘：有效余量低于 tmp_stop_gb 时拦截，默认停止线与恢复带按卷容量封顶。
        - 触发：data_root 所在卷 free < disk_stop_gb，或配置了 disk_quota_gb 且已扫描 <data_root> 总占用 > disk_quota_gb；
        - 滞回恢复：剩余空间回升至 disk_stop_gb + DISK_HYST_GB 且占用降至 disk_quota_gb - DISK_HYST_GB 以下自动解除；
        - 不杀在跑任务，仅在 Worker.place() 的 pre() 拦截新任务放行并记 disk_gate 事件。"""
        stop_gb = pol.get("disk_stop_gb")
        quota_gb = pol.get("disk_quota_gb")
        d0 = next(iter((info or {}).get("disk") or []), None)
        free_gb = d0.get("free") if isinstance(d0, dict) else None
        wb = ((self.storage or {}).get("work") or {}).get("b")
        work_gb = (wb / _C.GIB) if wb is not None else None
        prev = self.disk_gate or {}
        was = prev.get("work") if prev.get("tmp") else prev.get("on")
        root = (info or {}).get("rootfs") or {}
        free = root.get("tmp_effective_free_gb")
        stop, hyst = tmp_limits(root, pol)
        self.scratch_margin = stop
        # 采样缺失不视为余量恢复，显式关闭停止线则立即撤销字节限制。
        space = prev.get("tmp_space") if stop and free is None else None
        if stop and free is not None and free < stop + (hyst if prev.get("tmp_space") else 0):
            space = {"free": free, "stop": stop}
            if hyst != _C.DISK_HYST_GB:
                space["recover"] = stop + hyst
            if root.get("tmp_free_gb", free) > free:
                space["quota"] = root["tmp_free_gb"]
        io_gated = prev.get("tmp_io") if prev.get("tmp_space") else prev.get("tmp")
        tmp = self._tmp_pressure(bool(io_gated), force=force)
        has_stop = stop_gb is not None and stop_gb > 0
        has_quota = quota_gb is not None and quota_gb > 0
        # 软配额滞回：默认 2 GiB，小配额时按配额的 20% 封顶，保证恢复水位始终 > 0 且可达（避免 <= 2 GiB 时归零无法恢复）
        quota_recover = round(quota_gb - min(_C.DISK_HYST_GB, quota_gb * 0.2), 2) if has_quota else None
        if not (has_stop or has_quota):
            on = False
        elif not was:
            on = (has_stop and free_gb is not None and free_gb < stop_gb) or (has_quota and work_gb is not None and work_gb > quota_gb)
        else:
            free_ok = (not has_stop) or free_gb is None or free_gb >= stop_gb + _C.DISK_HYST_GB
            quota_ok = (not has_quota) or work_gb is None or work_gb <= quota_recover
            on = not (free_ok and quota_ok)
        why = None
        if on:
            bits = []
            if has_stop and free_gb is not None and free_gb < stop_gb + _C.DISK_HYST_GB:
                if free_gb < stop_gb:
                    bits.append("本地盘仅剩 %.1f GiB（低于停止线 %g GiB）" % (free_gb, stop_gb))
                else:
                    bits.append("本地盘剩 %.1f GiB（需回升至 %g GiB 以上解除）" % (free_gb, stop_gb + _C.DISK_HYST_GB))
            if has_quota and work_gb is not None and work_gb > quota_recover:
                if work_gb > quota_gb:
                    bits.append("%s 已占 %.1f GiB 超过配额 %g GiB" % (_C.DATA_ROOT, work_gb, quota_gb))
                else:
                    bits.append("%s 已占 %.1f GiB（需降至 %g GiB 以下解除）" % (_C.DATA_ROOT, work_gb, quota_recover))
            why = "磁盘闸门：" + ("；".join(bits) or "本地盘空间不足") + "，暂停放新任务；请运行 labmon disk 查看并清理缓存或旧运行目录"
        self._set_disk_gate({
            "on": on,
            "why": why,
            "free_gb": round(free_gb, 2) if free_gb is not None else None,
            "stop_gb": stop_gb,
            "recover_gb": (stop_gb + _C.DISK_HYST_GB) if has_stop else None,
            "quota_gb": quota_gb,
            "quota_recover_gb": quota_recover,
            "work_gb": round(work_gb, 2) if work_gb is not None else None,
        }, tmp, space)

    def gpu_now(self):
        """独占准入前复查。归属跟进程走，卡号与显存逐行取实测值；有新进程才重扫一次。"""
        apps, ok = gpu_procs(with_ok=True)
        if not ok:
            # 只在本轮已确认空表且仍无设备时保留纯 CPU 主机的采样结果。
            if not apps and self.gpu_sample_ok() and not self.info.get("gpus") and not self.gp and linux_no_gpu():
                return []
            self.gp_ok = False
            self.info["gpu_error"] = gpu_error() or "process_unavailable"
            return []
        if not apps:
            return []
        known = {g["hpid"]: g for g in self.gp}
        if any(hp not in known for hp, _, _ in apps):
            self.gp = self._classify_gp(apps)[0]
        else:
            self.gp = [dict(known[hp], mb=mb, uuid=uu) for hp, mb, uu in apps]
        return self.gp

    def ka_cores(self, procs, pids, t, tree="all"):
        """保活进程树这一段占的核数：整棵树的累计 CPU 之和求差（cpu_since，同 measure）÷ 间隔，第一轮为 0。
        tree 分开记上一轮的累计："all" 所有保活合起来（从 labmon 之外的里扣，没有保活的轮次按 0 记）；(pid, 启动时刻) 是一棵保活树（sample 按它求停不了的那几棵）。
        保活上一轮没认出来、这一轮才进树时，它启动以来的 CPU 一起扣掉（多扣、偏宽），正好抵掉上一轮算到对方头上的那份，不会连着两轮判超出；
        刚停的保活这一段用掉的核没法扣（进程已不在），算到 labmon 之外，借来的主机上由 guest_scan 连着两轮才判 CPU 超出挡住这一轮尖峰。"""
        ticks = sum(procs[p]["ticks"] for p in pids)
        prev, self.ka_ticks[tree] = self.ka_ticks.get(tree), (t, ticks)
        return cpu_since(ticks, prev[1]) / (t - prev[0]) if prev and t > prev[0] else 0.0

    def other_cpu(self, jobs, h, t):
        """labmon 之外的进程此刻占的核数：容器 CPU 用量 − 各任务 − worker 自己；算不出为 None。"""
        c = os.times()
        own = None
        if self.own_cpu and t > self.own_cpu[0]:
            own = (c.user + c.system - self.own_cpu[1]) / (t - self.own_cpu[0])
        self.own_cpu = (t, c.user + c.system)
        cores = [(o.get("use") or {}).get("cores") for o in jobs]
        return h["cpu_used"] - sum(cores) - own if h.get("cpu_used") is not None and own is not None and None not in cores else None
