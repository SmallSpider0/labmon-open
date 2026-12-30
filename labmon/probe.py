"""labmon 探针：在被监控的主机上运行（经 ssh 送入标准输入，或本机直接运行），向标准输出打印一行 JSON。

只读队列，不碰任何进程，终态缓存只写本机临时目录。只用标准库，兼容 Python 3.8（服务器镜像常只有系统自带的 python3）。
--stdin 读取 UTF-8 JSON 规格，旧入口仍接受 Base64 位置参数（由 collect.py 按配置生成）：

    {"mounts": ["/data", "/tmp"],
     "checks": [{"id": "keepalive", "if": "test -x ka.sh", "cmd": "ka.sh running", "detail": ["tail -n1 ka.log"]}],
     "queues": [{"id": "q1", "type": "gpu_queue", "root": "/data/proj/code", "jobs": "jobs/q1.txt", ...}]}

新增队列类型：写一个 `queue_<type>(spec, proc) -> dict` 函数并登记到 QUEUE_ADAPTERS，
返回的原始数据由本机 collect.py 里同名类型的解析函数转成统一的任务结构。
"""
import base64
import datetime
import functools
import glob
import hashlib
import json
import math
import os
import re
import shutil
import socket
import stat
import struct
import tempfile
import subprocess
import sys
import threading
import time


_amd = None  # 单文件注入点
if _amd is None and os.path.isfile(os.path.join(os.path.dirname(__file__), "worker", "amd.py")):
    import importlib.util
    _spec = importlib.util.spec_from_file_location("amd", os.path.join(os.path.dirname(__file__), "worker", "amd.py"))
    if _spec and _spec.loader:
        _amd = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_amd)


def _hostname():
    if hasattr(os, "uname"):
        return os.uname().nodename
    return socket.gethostname()


_TS_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d)(?::(\d\d))?(?:\.(\d+))?(?:([Zz])|([+-])(\d\d):?(\d\d))?$")
_QLOG_TS_RE = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[Zz]|[+-]\d\d:?\d\d)?) ")
_NAIVE_QLOG_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)([ T])(\d\d):(\d\d):(\d\d)( )")
_EPOCH_TOK_RE = re.compile(r"^t(\d{9,12})$")


def _local_tz_offset(t=None):
    """本机当前 UTC 偏移秒数（带符号，如 UTC-5 为 -18000、UTC+8 为 28800；探针不 import 本包，与 worker.pure.local_tz_offset 同口径）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    return int(round(off.total_seconds())) if off is not None else 0


def _fmt_offset(sec):
    sign = "+" if sec >= 0 else "-"
    hh, rem = divmod(abs(sec), 3600)
    return "%s%02d:%02d" % (sign, hh, rem // 60)


def _attach_local_tz(line):
    """给旧版无时区偏移的 queue.log 行补上该历史时刻对应的本机时区偏移（按发生日期套用本地夏令时规则，#843）；
    已带明确偏移（Z/±HH:MM/±HHMM）或非时间戳行原样返回。"""
    m = _NAIVE_QLOG_RE.match(line)
    if not m:
        return line
    y, mo, d, sep, hh, mm, ss, sp = m.groups()
    try:
        dt = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss)).astimezone()
        off = dt.utcoffset()
        if off is None:
            return line
        sec = int(round(off.total_seconds()))
    except (ValueError, OverflowError, OSError):
        return line
    return "%s-%s-%s%s%s:%s:%s%s%s%s" % (y, mo, d, sep, hh, mm, ss, _fmt_offset(sec), sp, line[m.end():])


def _parse_epoch_tok(tok):
    """解析 current 行尾部的 `t<整型秒>` → float epoch 秒；不匹配返回 None。"""
    m = _EPOCH_TOK_RE.match(tok or "")
    return float(int(m.group(1))) if m else None


def _parse_ts(s):
    """解析 queue.log / current 中的时间戳（兼容带时区偏移 ISO 8601 与旧版 naive 本机时间）为 epoch 秒；认不出返回 None。"""
    m = _TS_RE.match((s or "").strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, z, sign, oh, om = m.groups()
    us = int(frac[:6].ljust(6, "0")) if frac else 0
    tz = None
    if z:
        tz = datetime.timezone.utc
    elif sign:
        off_h, off_m = int(oh), int(om)
        if off_h > 23 or off_m > 59:
            return None
        off_s = off_h * 3600 + off_m * 60
        tz = datetime.timezone(datetime.timedelta(seconds=-off_s if sign == "-" else off_s))
    try:
        return datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0), us, tzinfo=tz).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


OUT = {"t": time.time(), "tz_offset": _local_tz_offset(), "host": _hostname(), "errors": []}
START_RE = re.compile(r"===== .* 开始（")   # 任务日志里每次开跑的分隔行（worker 的 START_RE，同一条；本文件不 import worker）


def _no_window_kwargs():
    """Windows 下静默拉起子进程，避免桌面会话弹出控制台黑框（独立单文件薄辅助）。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def sh(cmd, timeout=20):
    """检查命令保留 shell 语义，内置 GPU 查询直接执行。"""
    shell = isinstance(cmd, str)
    args = cmd.split() if shell else cmd
    smi = bool(args and args[0] == "nvidia-smi")
    try:
        r = run_bounded(cmd, timeout, shell=shell, smi=smi, stderr=subprocess.DEVNULL, **_no_window_kwargs())
        return r.returncode, r.stdout
    except Exception as e:  # noqa: BLE001
        if smi and isinstance(e, FileNotFoundError):
            return 127, ""
        OUT["errors"].append("%s: %s" % (args[0] if args else "", e))
        return None, ""


def read(path, default=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return default


def num(x):
    return float(x) if re.match(r"^[0-9.]+$", x or "") else None


# ---------------- 硬件 ----------------
def _amd_run(cmd, timeout):
    return run_bounded(cmd, timeout, smi=True, stderr=subprocess.PIPE, **_no_window_kwargs())


def _amd_gpus(proc, status):
    """新鲜 worker 已核实身份时复用卡表和进程，避免每个项目重复启动 CLI。"""
    info = status.get("info") or {}
    cards = info.get("gpus") or []
    apps = []
    if cards and all(c.get("backend") == "rocm" for c in cards):
        if status.get("gpu_procs_ok") is True:
            apps = [(g["hpid"], g.get("mb"), g["uuid"]) for g in status.get("gpu_procs") or ()]
        else:
            OUT["gpu_error"] = info.get("gpu_error") or "process_unavailable"
    else:
        cards = []
        sampler = _amd.Sampler(_amd.cli(), _amd_run)
        try:
            cards = sampler.cards()
            apps = sampler.processes()
        except _amd.SampleError as exc:
            OUT["gpu_error"] = str(exc)
            OUT["errors"].append("AMD GPU 采样失败：" + str(exc))
    OUT["gpu_backend"] = "rocm"
    OUT["gpu_procs_ok"] = "gpu_error" not in OUT
    gpu = [dict(index=c["i"], uuid=c["uuid"], name=c["name"], backend="rocm", util=c.get("util"),
                mem_used=c.get("used"), mem_total=c.get("total"), temp=None, power=None, power_limit=None) for c in cards]
    procs = [dict(pid=pid, mem=mb, gpu_uuid=uid, cmd=(proc.cmdline(pid) or "").replace("\0", " ")[:200])
             for pid, mb, uid in apps]
    return gpu, procs


def gpus(proc=None, status=None):
    proc = proc or _ProcSnapshot()
    info = (status or {}).get("info") or {}
    if _amd and _amd.detected(info):
        return _amd_gpus(proc, status or {})
    fields = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,uuid"
    _, txt = sh(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"])
    out = []
    for line in txt.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) in (8, 9) and p[0].isdigit():
            row = {"index": int(p[0]), "name": p[1], "util": num(p[2]), "mem_used": num(p[3]),
                   "mem_total": num(p[4]), "temp": num(p[5]), "power": num(p[6]), "power_limit": num(p[7])}
            if len(p) == 9 and p[8]:
                row["uuid"] = p[8]
            out.append(row)
    return out, _gpu_procs(proc) if out else []


def _gpu_procs(proc):
    procs = []
    _, txt = sh(["nvidia-smi", "--query-compute-apps=pid,used_memory,gpu_uuid", "--format=csv,noheader,nounits"])
    for line in txt.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) in (2, 3) and p[0].isdigit():
            args = proc.cmdline(int(p[0])) or ""
            pr = {"pid": int(p[0]), "mem": num(p[1]), "cmd": args.replace("\0", " ")[:200]}
            if len(p) == 3 and p[2]:
                pr["gpu_uuid"] = p[2]
            procs.append(pr)
    return procs


def cgroup():
    """容器的 CPU 累计时间、配额与内存（cgroup v1 / v2）；不在 Linux 时返回空。"""
    cg = {}
    u = read("/sys/fs/cgroup/cpuacct/cpuacct.usage")
    if u is not None:
        cg["cpu_usage_ns"] = int(u)
        q, per = read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if q and per and int(q) > 0:
            cg["cpu_quota"] = int(q) / int(per)
        cg["mem_used"] = int(read("/sys/fs/cgroup/memory/memory.usage_in_bytes", "0"))
        lim = int(read("/sys/fs/cgroup/memory/memory.limit_in_bytes", "0"))
        cg["mem_limit"] = lim if lim < 1 << 60 else None
        st = dict(l.split() for l in (read("/sys/fs/cgroup/memory/memory.stat", "") or "").splitlines()
                  if len(l.split()) == 2)
        cg["mem_rss"] = int(st.get("total_rss", st.get("rss", 0)))
    elif os.path.exists("/sys/fs/cgroup/cpu.stat"):
        st = dict(l.split() for l in (read("/sys/fs/cgroup/cpu.stat", "") or "").splitlines() if len(l.split()) == 2)
        if "usage_usec" in st:
            cg["cpu_usage_ns"] = int(st["usage_usec"]) * 1000
        m = (read("/sys/fs/cgroup/cpu.max", "") or "").split()
        if len(m) == 2 and m[0] != "max":
            cg["cpu_quota"] = int(m[0]) / int(m[1])
        cg["mem_used"] = int(read("/sys/fs/cgroup/memory.current", "0") or 0)
        mx = read("/sys/fs/cgroup/memory.max", "max")
        cg["mem_limit"] = int(mx) if mx and mx.isdigit() else None
        st = dict(l.split() for l in (read("/sys/fs/cgroup/memory.stat", "") or "").splitlines() if len(l.split()) == 2)
        cg["mem_rss"] = int(st.get("anon", 0)) or None
    if cg and not cg.get("cpu_quota"):
        cg["cpu_quota"] = float(os.cpu_count() or 1)
    return cg


def mounts(paths):
    out = {}
    for m in paths:
        try:
            if hasattr(os, "statvfs"):
                s = os.statvfs(m)
                out[m] = {"total": s.f_blocks * s.f_frsize, "avail": s.f_bavail * s.f_frsize,
                          "used": (s.f_blocks - s.f_bfree) * s.f_frsize}
            else:
                du = shutil.disk_usage(m)
                out[m] = {"total": du.total, "avail": du.free, "used": du.used}
        except OSError as e:
            OUT["errors"].append("statvfs %s: %s" % (m, e))
    return out


def checks(entries):
    """自定义检查：`if` 不成立记 na；`cmd` 退出码 0 记 ok，否则 fail；`detail` 各取输出最后一行。"""
    out = []
    for c in entries:
        r = {"id": c["id"]}
        if c.get("if") and sh(c["if"])[0] != 0:
            r["state"] = "na"
        else:
            rc, txt = sh(c["cmd"], c.get("timeout", 20))
            r["state"] = "ok" if rc == 0 else "fail"
            r["out"] = (txt.strip().splitlines() or [""])[-1][:300]
            r["detail"] = [((sh(d)[1].strip().splitlines() or [""])[-1])[:300] for d in c.get("detail", [])]
        out.append(r)
    return out


# ---------------- 队列适配器 ----------------
TAIL_BYTES = 32768
PROG_TAIL_MAX_BYTES = 262144   # 进度行被高频 \r 进度条刷出 32 KiB 窗口时的单次封顶回溯字节数（256 KiB）
QLOG_TAIL_MAX_BYTES = 1 << 20
QLOG_LINES = 400


def _tail_size(f):
    """始终从已打开的文件取长度，路径被替换时仍以原文件为准。"""
    try:
        return os.fstat(f.fileno()).st_size
    except (AttributeError, OSError):
        return f.seek(0, os.SEEK_END)


def _tail_text(chunks, truncated, lines):
    data = b"".join(reversed(chunks))
    if truncated:
        end = re.search(br"\r\n?|\n", data)
        if not end:
            return ""
        data = data[end.end():]
    text = data.decode("utf-8", "replace")
    if lines is None:
        return text
    return text.rstrip() if truncated else text.strip()


def _tail(path, nbytes=TAIL_BYTES, lines=None):
    """最多取末尾 nbytes 字节，额外看前一字节以保留恰好对齐的首行。
    指定 lines 时按队列日志的口径去掉文件首尾空白，已读够行数就停止回溯。
    """
    try:
        with open(path, "rb") as f:
            size = pos = _tail_size(f)
            start = max(0, pos - nbytes - 1)
            chunks = []
            candidates = 0
            text = ""
            while pos > start:
                count = min(pos - start, TAIL_BYTES) if lines else pos - start
                pos -= count
                f.seek(pos)
                block = f.read(count)
                if len(block) != count:   # 读取期间缩容，不能把不连续的块拼成一行
                    return ""
                chunks.append(block)
                if lines and pos > start:
                    # 字节计数只用于初筛，解码后全角空格等也会被清掉。
                    candidates += block.strip().count(b"\n")
                    if candidates < lines:
                        continue
                text = _tail_text(chunks, pos > 0 or size > nbytes, lines)
                if pos == start or sum(bool(line.strip()) for line in text.splitlines()) >= lines:
                    break
            # 截断重写后，较早的块仍可能读满。只检查缩容，不追读追加的内容。
            if len(chunks) > 1 and _tail_size(f) < size:
                return ""
            return text
    except OSError:
        return ""


def _attempt_lines(raw_text):
    """把日志尾部文本按 \\r/\\n 拆行，只看最新一次开跑分隔行（START_RE）之后的非空行并逐字去重（只留第一次，与 worker 的 log_tail 同一口径）。
    常规 32 KiB 窗口与 256 KiB 回溯窗口共用此唯一实现；返回 (去重后的行列表, 是否命中 START_RE)。"""
    lines = [line.rstrip() for line in raw_text.replace("\r", "\n").splitlines() if line.strip()]
    k = max((i for i, line in enumerate(lines) if START_RE.match(line)), default=-1)
    seen = set()
    return [line for line in lines[k + 1:] if not (line in seen or seen.add(line))], k >= 0


def _pick_progress(lines, prog_re):
    """从本次运行去重后的日志行里取最后一条命中 prog_re 的进度行（最多 300 字），未命中返回 None。"""
    prog = [line for line in lines if prog_re.search(line)]
    return prog[-1][-300:] if prog else None


class _ProcSnapshot:
    """一轮探针内按需读取，GPU 与队列锁共用命令行，只有本机存活任务需要进程树。"""

    def __init__(self):
        self._cmdlines = {}
        self._win_args = {}

    def cmdline(self, pid):
        if pid not in self._cmdlines:
            self._cmdlines[pid] = read("/proc/%d/cmdline" % pid)
        return self._cmdlines[pid]

    def win_args(self, pid):
        """独立 Windows 探针按锁 PID 只读核对命令行，同轮多个清单共用。"""
        if pid not in self._win_args:
            cmd = "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % pid
            self._win_args[pid] = sh(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd], 5)[1]
        return self._win_args[pid]

    @functools.cached_property
    def stopped(self):
        """挂起进程及其全部祖先。沿父链遇到已标记的进程即停，每条边至多走一次。"""
        try:
            names = os.listdir("/proc")
        except OSError:
            return None
        parents, stopped = {}, set()
        for d in names:
            if not d.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % d, encoding="utf-8") as f:
                    rest = f.read().rsplit(")", 1)[1].split()
                pid = int(d)
                parents[pid] = int(rest[1])
                if rest[0] == "T":
                    stopped.add(pid)
            except (OSError, IndexError, ValueError):
                continue
        for pid in list(stopped):
            parent = parents[pid]
            while parent and parent not in stopped:
                stopped.add(parent)
                parent = parents.get(parent)
        return stopped

    def tree_stopped(self, pid):
        return pid in self.stopped if pid and self.stopped is not None else None


_WIN_K32_CACHE = None


def _win_osutil():
    """仅复用宿主已加载的模块，独立探针不导入仓库代码。"""
    return sys.modules.get("labmon.worker.osutil") or sys.modules.get("worker.osutil")


def _win_pid_alive_fallback(pid):
    """单文件脱离 worker/osutil.py 运行且 os.name == 'nt' 时的薄 Win32 探活兜底（绝不调用 os.kill）。"""
    global _WIN_K32_CACHE
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > 0xFFFFFFFF:
        return False
    try:
        import ctypes
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        use_last_err = False
        k32 = None
        if win_dll_cls is not None:
            use_cache = getattr(win_dll_cls, "__module__", None) == "ctypes"
            if use_cache and _WIN_K32_CACHE is not None:
                k32 = _WIN_K32_CACHE
            else:
                k32 = win_dll_cls("kernel32", use_last_error=True)
                try:
                    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                    k32.OpenProcess.restype = ctypes.c_void_p
                    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
                    k32.GetExitCodeProcess.restype = ctypes.c_int
                    k32.CloseHandle.argtypes = [ctypes.c_void_p]
                    k32.CloseHandle.restype = ctypes.c_int
                except AttributeError:
                    pass
                if use_cache:
                    _WIN_K32_CACHE = k32
            use_last_err = use_cache and isinstance(win_dll_cls, type) and isinstance(k32, win_dll_cls)
        else:
            windll = getattr(ctypes, "windll", None)
            k32 = getattr(windll, "kernel32", None) if windll is not None else None
        if k32 is None:
            return False
        if use_last_err:
            set_err = getattr(ctypes, "set_last_error", None)
            if callable(set_err):
                set_err(0)
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            err = 0
            get_err = getattr(ctypes, "get_last_error", None)
            if use_last_err and callable(get_err):
                err = int(get_err())
            else:
                gle = getattr(k32, "GetLastError", None)
                if callable(gle):
                    err = int(gle())
                elif callable(get_err):
                    err = int(get_err())
            return err == 5  # ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_uint32(0)
            if k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return int(code.value) == 259  # STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return False


def _pid_alive(pid, match=None, proc=None):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        wos = _win_osutil()
        alive = None
        if wos is not None and hasattr(wos, "is_pid_alive"):
            try:
                alive = bool(wos.is_pid_alive(pid))
            except Exception:  # noqa: BLE001
                alive = None
        if alive is None:
            alive = _win_pid_alive_fallback(pid)
        if not alive:
            return False
        if match:
            if wos is not None and hasattr(wos, "win_cmdline"):
                args = wos.win_cmdline(pid)
            else:
                args = (proc or _ProcSnapshot()).win_args(pid)
            return match in (args or "")
        return True
    if not os.path.exists("/proc/%d" % pid) and not _ps_alive(pid):
        return False
    if match:
        args = (proc or _ProcSnapshot()).cmdline(pid)
        if args is None:
            args = sh("ps -p %d -o args=" % pid)[1]
        return match in (args or "")
    return True


def _ps_alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        wos = _win_osutil()
        if wos is not None and hasattr(wos, "is_pid_alive"):
            try:
                return bool(wos.is_pid_alive(pid))
            except Exception:  # noqa: BLE001
                pass
        return _win_pid_alive_fallback(pid)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:         # 进程在，但属于别的用户
        return True
    except (OSError, SystemError):
        return False


def _fs_skew(qlog):
    """队列状态所在盘与本机的时钟差（秒，正数表示盘的时间偏快）。queue.log 每行开头是 worker 写的时间
    （新版带明确时区偏移，旧版为本机时间），文件修改时间却是盘（NFS 服务器）的时间，两者都对应最后一次追加，相减即偏差。差不到 5 秒当作没有。"""
    try:
        mt = os.path.getmtime(qlog)
    except OSError:
        return 0.0
    tail = [l for l in _tail(qlog, 4000).splitlines() if l.strip()]
    m = _QLOG_TS_RE.match(tail[-1]) if tail else None
    if not m:
        return 0.0
    t_log = _parse_ts(m.group(1))
    if t_log is None:
        return 0.0
    sk = mt - t_log
    return sk if 5 < abs(sk) < 86400 else 0.0


# 以下由 tools/sync_probe.py 从 worker/osutil.py 生成，请勿手改
def is_windows():
    """当前环境是否是原生 Windows；单测可用 LABMON_OS=windows|linux|darwin 覆盖。"""
    ov = os.environ.get("LABMON_OS")
    if ov:
        return ov.lower() in ("windows", "win32", "nt")
    return os.name == "nt" or sys.platform == "win32"


_smi_lock = threading.Lock()
_smi_pending = None


def _amd_launcher(name, proc_dir, pid):
    """仅对 D 态 Python 进程检查启动脚本，避免每轮读取所有命令行。"""
    if name in (b"amd-smi", b"rocm-smi"):
        return True
    if not name.startswith(b"python"):
        return False
    with open(os.path.join(proc_dir, pid, "cmdline"), "rb") as f:
        args = f.read(4096).split(b"\0")
    return any(os.path.basename(a) in (b"amd-smi", b"rocm-smi") for a in args[:3])


def smi_in_d_state(proc_dir="/proc"):
    """只看可见 PID 的进程名与状态。进程随时会消失，非 Linux 通常没有 /proc。"""
    try:
        names = os.listdir(proc_dir)
    except OSError:
        return False
    for pid in names:
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc_dir, pid, "stat"), "rb") as f:
                stat = f.read()
            end = stat.rfind(b")")
            if stat[end + 1:end + 3] != b" D":
                continue
            name = stat[stat.find(b"(") + 1:end]
            if name == b"nvidia-smi" or _amd_launcher(name, proc_dir, pid):
                return True
        except OSError:
            continue
    return False


def run_bounded(cmd, timeout, *, smi=False, proc_dir="/proc", **kwargs):
    """限时读取并回收。不能用 Popen 上下文管理器，退出时它还会无限等。"""
    global _smi_pending
    if smi and not _smi_lock.acquire(False):
        raise OSError("已有 GPU 查询在执行")
    try:
        if smi:
            if _smi_pending is not None:
                if _smi_pending.poll() is None:
                    raise OSError("上次 GPU 查询超时后仍未退出，跳过 GPU 采样")
                _smi_pending = None
            if smi_in_d_state(proc_dir):
                raise OSError("已有 GPU 查询处于 D 态，跳过 GPU 采样")
        # Windows 的 communicate 用读线程，避免关闭管道时等缓冲读锁。
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0, **kwargs)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                if smi:
                    _smi_pending = proc
            raise
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        return subprocess.CompletedProcess(cmd, proc.returncode, out.decode("utf-8", "replace"),
                                           (err or b"").decode("utf-8", "replace"))
    finally:
        if smi:
            _smi_lock.release()


# ---------- 纯 Python .env 解析与 Windows 命令包装 ----------
_DOTENV_KEY_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_VAR_EXP_RE = re.compile(r"(?<!\\)(?:\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*))")


def _env_get(env, key, *, case_insensitive=False, key_map=None):
    if not case_insensitive:
        return env.get(key)
    if key_map is not None:
        real = key_map.get(key.lower())
        return env.get(real) if real is not None else None
    lk = key.lower()
    for k, v in env.items():
        if k.lower() == lk:
            return v
    return None


def _env_set(env, key, val, *, case_insensitive=False, key_map=None):
    if not case_insensitive:
        env[key] = val
        return key
    lk = key.lower()
    if key_map is not None:
        real = key_map.get(lk)
        if real is None:
            real = key
            key_map[lk] = real
        env[real] = val
        return real
    for k in list(env):
        if k.lower() == lk:
            env[k] = val
            return k
    env[key] = val
    return key


def merge_env(base_env, overrides=None, *, case_insensitive=None):
    """跨平台环境变量规范合并（唯一实现）：
    - Windows（或 case_insensitive=True）：按大小写不敏感匹配已有键名（如保留既有 Path 避免同时出现 Path 与 PATH）；
    - POSIX（或 case_insensitive=False）：严格大小写敏感合并。"""
    ci = is_windows() if case_insensitive is None else bool(case_insensitive)
    if not ci:
        out = dict(base_env or {})
        if overrides:
            out.update(overrides)
        return out
    out, km = {}, {}
    for src in (base_env, overrides):
        if not src:
            continue
        for k, v in src.items():
            _env_set(out, k, v, case_insensitive=True, key_map=km)
    return out


def _expand_dotenv_vars(val, env, *, case_insensitive=False, key_map=None):
    def repl(m):
        k = m.group(1) or m.group(3)
        default = m.group(2)
        v = _env_get(env, k, case_insensitive=case_insensitive, key_map=key_map)
        if v is None or (default is not None and v == ""):
            return default if default is not None else ""
        return v
    return _VAR_EXP_RE.sub(repl, val)


def parse_dotenv(text, base_env=None, *, case_insensitive=None):
    """纯 Python 解析 .env 文件正文（唯一实现，不依赖 bash，兼容 Python 3.8+）：
    - 兼容 UTF-8 BOM、CRLF (\\r\\n)、空行、# 注释行、可选 `export ` 前缀；
    - 支持单引号字面量 `'...'`、双引号 `\"...\"`（含 \\n/\\r/\\t/\\\"/\\\\/\\$ 转义与 $VAR/${VAR}/${VAR:-def} 展开）、
      无引号值（剥离空白后行尾 ` # 注释` 并展开变量）；
    - Windows（或 case_insensitive=True）下变量展开与合并按大小写不敏感匹配已有键（避免 Path 与 PATH 双键冲突）；
    - 返回合并后的变量字典（若 base_env 为 None 则只返回本文件解析出的键值）。"""
    ci = is_windows() if case_insensitive is None else bool(case_insensitive)
    env = merge_env(base_env, case_insensitive=ci) if base_env is not None else {}
    env_keys = {k.lower(): k for k in env} if ci else None
    parsed = {}
    parsed_keys = {} if ci else None
    if not text:
        return env if base_env is not None else parsed
    raw = text.lstrip("\ufeff")
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _DOTENV_KEY_RE.match(s)
        if not m:
            continue
        key, rhs = m.group(1), m.group(2).strip()
        if not rhs:
            val = ""
        elif rhs[0] == "'":
            end = rhs.find("'", 1)
            val = rhs[1:end] if end != -1 else rhs[1:]
        elif rhs[0] == '"':
            buf, i, n = [], 1, len(rhs)
            while i < n:
                ch = rhs[i]
                if ch == "\\" and i + 1 < n:
                    nxt = rhs[i + 1]
                    esc = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "$": "\\$"}.get(nxt)
                    if esc is not None:
                        buf.append(esc)
                    else:
                        buf.append("\\" + nxt)
                    i += 2
                    continue
                if ch == '"':
                    break
                buf.append(ch)
                i += 1
            val = _expand_dotenv_vars("".join(buf), env, case_insensitive=ci, key_map=env_keys).replace("\\$", "$")
        else:
            # 去掉未转义的行尾空白后 # 注释
            cm = re.search(r"\s+#", rhs)
            if cm:
                rhs = rhs[:cm.start()].rstrip()
            val = _expand_dotenv_vars(rhs, env, case_insensitive=ci, key_map=env_keys)
        _env_set(parsed, key, val, case_insensitive=ci, key_map=parsed_keys)
        _env_set(env, key, val, case_insensitive=ci, key_map=env_keys)
    return env if base_env is not None else parsed


def queue_dirs(root, text, state="results/_queue", logs="results/_logs"):
    """清单操作、调度器与只读探针共用目录解析，包含变量展开及相对路径。"""
    env = parse_dotenv(text, case_insensitive=os.name == "nt")

    def path(key, default):
        return os.path.join(os.path.expanduser(root), os.path.expanduser(env.get(key, "").strip() or default))

    return path("QUEUE_STATE", state), path("QUEUE_LOGS", logs)


RETRY_FILE = ".labmon-retries.json"
RELEASE_PREFIX = ".labmon-released-"


def valid_state_id(value, *, directory=None):
    return (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{24}(-[0-9a-f]{32})?", value) is not None
            and (directory is None or (valid_state_id(directory) and value[:24] == directory[:24])))


def released_name(versions, job):
    """原子改名同时解除 .failed 阻挡并留下本代放行凭据，避免依赖可复用的文件号与时间。"""
    import hashlib
    token = hashlib.sha256(job.encode()).hexdigest()
    return "%s%s-%d-%s" % (RELEASE_PREFIX, versions["state_id"], versions["jobs"][job], token)


def retry_versions(state):
    """版本文件按目录独立计数。文件创建前用目录身份，首次写入另配独立序号空间。"""
    import hashlib
    import json
    try:
        with open(os.path.join(state, RETRY_FILE), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        data = {"seq": 0, "jobs": {}}
    if (not isinstance(data, dict) or type(data.get("seq")) is not int or data["seq"] < 0
            or not isinstance(data.get("jobs"), dict)
            or any(type(n) is not int or not 0 < n <= data["seq"] for n in data["jobs"].values())):
        raise ValueError("重跑代次损坏")
    pending = data.get("pending", {})
    if not isinstance(pending, dict) or any(
        job not in data["jobs"] or not isinstance(old, list) or len(old) != 2
        or not isinstance(old[0], list) or len(old[0]) != 3 or any(type(n) is not int for n in old[0])
        or type(old[1]) is not int or not 0 <= old[1] < data["jobs"][job] for job, old in pending.items()
    ):
        raise ValueError("重跑中间记录损坏")
    if "state_id" not in data:
        try:
            st = os.stat(state)
        except FileNotFoundError:
            return data
        identity = (os.path.normcase(os.path.realpath(state)), st.st_ino, getattr(st, "st_birthtime", None))
        data["state_id"] = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
        if identity[-1] is None:
            data["marker_identity"] = True
    if not valid_state_id(data["state_id"]):
        raise ValueError("重跑目录标识损坏")
    initial = data.get("initial_ids", {})
    if not isinstance(initial, dict) or any(job not in data["jobs"] or not valid_state_id(value, directory=data["state_id"])
                                            for job, value in initial.items()):
        raise ValueError("重跑初始标记身份损坏")
    # 批量重跑可只放行部分行。探针前后两次读取均复核凭据，未改名的行继续按原标记识别。
    for job in list(pending):
        try:
            os.lstat(os.path.join(state, released_name(data, job)))
        except FileNotFoundError:
            continue
        del pending[job]
    return data


def failure_signature(st):
    """未完成清理时，只给原文件保留旧代次，重建的同秒标记属于新代。"""
    # chmod、chown 会改 ctime。只用文件号、可用的出生时刻和标记写入时刻。
    birth = getattr(st, "st_birthtime_ns", None)
    if birth is None:
        birth = int(getattr(st, "st_birthtime", 0) * 1000000000)
    return [st.st_ino, birth, st.st_mtime_ns]


def initial_failure_id(versions, marker):
    """目录无创建时刻时，零代按原标记辨认。目录本身的 ctime 会被旁行写入改变。"""
    import hashlib
    base = versions["state_id"].partition("-")[0]
    if not versions.get("marker_identity"):
        return base
    identity = (base, failure_signature(marker))
    return base + "-" + hashlib.sha256(repr(identity).encode()).hexdigest()[:32]


def failure_seq(versions, job, st):
    pending = versions.get("pending", {}).get(job)
    if pending and pending[0] == failure_signature(st):
        return pending[1]
    return versions["jobs"].get(job, 0)
# 探针共享段结束

_MARK_SUFFIXES = (".done", ".failed", ".verify")


def _cache_path(state):
    """只使用当前用户独占的本机临时目录。共享队列内不写缓存。"""
    try:
        uid = os.geteuid()
        root = tempfile.gettempdir()
        parent = os.stat(root)
        if parent.st_uid not in (0, uid) or (parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
            return None
        directory = os.path.join(root, "labmon-probe-%d" % uid)
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077:
            return None
        key = hashlib.sha256(os.fsencode(os.path.realpath(state))).hexdigest()
        return os.path.join(directory, key)
    except (AttributeError, OSError):
        return None


def _load_marks(path):
    if path:
        try:
            with open(path, "rb") as fh:
                checksum, body = fh.read().split(b"\n", 1)
            if hashlib.sha256(body).hexdigest().encode() == checksum:
                header, marks = body.split(b"\n", 1)
                data = json.loads(header)
                if (isinstance(data, dict) and data.get("format") == 1
                        and isinstance(data.get("versions"), dict) and isinstance(data.get("rows"), dict)
                        and {"failures", "retry_seq", "activity", "state_id"} <= data["rows"].keys()
                        and isinstance(data.get("directory"), list) and len(data["directory"]) == 6
                        and isinstance(data.get("digest"), str) and "retry" in data):
                    data["rows"]["marks"] = marks  # 收起的清单不必展开整张标记表。
                    return data
        except (OSError, ValueError, RecursionError):
            pass
    return {}


def _save_marks(path, data):
    tmp = None
    try:
        rows = data["rows"].copy()
        marks = rows.pop("marks")
        header = json.dumps(dict(data, rows=rows), separators=(",", ":"))
        body = (header + "\n" + json.dumps(marks, separators=(",", ":"))).encode()
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as fh:
            tmp = fh.name
            fh.write(hashlib.sha256(body).hexdigest().encode() + b"\n" + body)
        os.replace(tmp, path)
        tmp = None
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _signature(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, getattr(st, "st_birthtime", None)]


def _retry_versions(state, cache):
    sig = _signature(os.path.join(state, RETRY_FILE))
    # 粗粒度时间无法区分等长覆写。预留期间还要现场检查逐行放行凭据。
    if (cache.get("retry") == sig and "versions" in cache and "pending" not in cache["versions"]
            and (sig is None or (sig[4] and sig[4] % 1000000))):
        return cache["versions"]
    versions = retry_versions(state)
    cache.update(retry=sig, versions=versions)
    return versions


def _mark_key(name, ino, mtime, ctime, size):
    raw = os.fsencode(name)
    return struct.pack("=QqqQI", ino, mtime, ctime, size, len(raw)) + raw


def _marker_key(name, marker):
    return _mark_key(name, marker.st_ino, marker.st_mtime_ns, marker.st_ctime_ns, marker.st_size)


def _mark_digest(keys):
    return hashlib.sha256(b"\0".join(sorted(keys))).hexdigest()


def _bulk_digest(state):
    """Darwin 通过 getattrlistbulk 一次取一批元数据。原地覆写不会改变父目录时间。"""
    if sys.platform != "darwin":
        return None
    # sys/attr.h：返回字段、文件名、类型、修改时间、状态变更时间、文件号、数据长度。
    common = 0x80000000 | 0x01 | 0x08 | 0x400 | 0x800 | 0x02000000
    attrs = struct.pack("=HH5I", 5, 0, common, 0, 0, 0x200, 0)
    record = struct.Struct("=6IiII4qQq")
    keys = []
    try:
        import ctypes
        buf = ctypes.create_string_buffer(65536)
        bulk = ctypes.CDLL(None).getattrlistbulk
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            while True:
                count = bulk(fd, attrs, buf, len(buf), ctypes.c_uint64(0))
                if count <= 0:
                    return _mark_digest(keys) if count == 0 else None
                pos = 0
                for _ in range(count):
                    length, mask, _, _, files, _, offset, n, kind, ms, mn, cs, cn, ino, size = record.unpack_from(buf, pos)
                    start = pos + 24 + offset
                    if not mask & 1 or not n or start + n > pos + length:
                        return None
                    name = os.fsdecode(buf[start:start + n - 1])
                    if name.endswith(_MARK_SUFFIXES):
                        if mask != common or files != 0x200 or kind != 1:
                            return None
                        keys.append(_mark_key(name, ino, ms * 10**9 + mn, cs * 10**9 + cn, size))
                    pos += length
        finally:
            os.close(fd)
    except (ImportError, AttributeError, OSError, struct.error):
        return None


def _scan_marks(state):
    entries = []
    keys = []
    try:
        scan = os.scandir(state)
    except FileNotFoundError:
        return entries, None
    with scan:
        for entry in scan:
            name = entry.name
            if not name.endswith(_MARK_SUFFIXES):
                continue
            marker = os.stat(entry.path) if name.endswith(".failed") else entry.stat()
            entries.append((name, marker))
            if keys is not None:
                try:
                    keys.append(_marker_key(name, marker))
                except (AttributeError, struct.error):
                    keys = None
    return entries, _mark_digest(keys) if keys is not None else None


def _terminal_rows(entries, versions):
    out = {"marks": {}, "failures": {}, "retry_seq": versions["seq"], "state_id": versions.get("state_id")}
    if versions.get("marker_identity"):
        out["marker_identity"] = True
    for name, marker in entries:
        raw = marker.st_mtime
        out["marks"][name] = raw
        if name.endswith(".failed"):
            job = name[:-len(".failed")]
            seq = failure_seq(versions, job, marker)
            out["failures"][job] = {"mtime": raw, "seq": seq}
            if versions.get("marker_identity"):
                initial = versions.get("initial_ids", {}).get(job) if seq else initial_failure_id(versions, marker)
                if initial:
                    out.setdefault("initial_ids", {})[job] = initial
    out["activity"] = max(out["marks"].values(), default=None)
    return out


def _terminal_state(state, proof=None):
    """缓存盘上原始时间。前后核对重跑代次，避免拼接两轮标记。"""
    directory = _signature(state)
    path = _cache_path(state) if directory else None
    cache = _load_marks(path)
    old = cache.get("directory")
    if not old or not directory or old[:2] != directory[:2] or old[-1] != directory[-1]:
        cache = {}
    previous = cache.get("versions")
    old_retry = cache.get("retry")
    versions = _retry_versions(state, cache)
    retry = cache.get("retry")
    hit = old == directory and old_retry == retry and previous == versions and "rows" in cache
    digest = _bulk_digest(state) if hit else None
    if digest is None or digest != cache.get("digest"):
        entries, digest = _scan_marks(state)
        hit = hit and digest is not None and digest == cache.get("digest")
        if not hit:
            cache["rows"] = _terminal_rows(entries, versions)
    if versions != _retry_versions(state, cache) or retry != cache.get("retry") or directory != _signature(state):
        raise OSError("读取失败标记时清单发生重跑或目录变动")
    if not hit and path and digest is not None:
        cache.update(format=1, directory=directory, digest=digest)
        _save_marks(path, cache)
    if proof is not None and path and digest and not versions.get("pending"):
        proof.update(digest=digest, versions=versions)
    return cache["rows"]


def _done_meta(jpath, envf, state):
    # 目录时间只覆盖增删。联合队列跑空时 current 仍有一行空行，首次按正文确认。
    try:
        directory = _signature(state)
        if not directory or _signature(os.path.join(state, "lock")):
            return None
        meta = {name: _signature(os.path.join(state, name)) for name in (RETRY_FILE, "attempts.json", "queue.log", "paused", "current")}
        meta.update(directory=directory, jobs=_signature(jpath), env=_signature(envf))
        return meta
    except OSError:
        return None


def _done_sig(state, meta, proof):
    data = json.dumps([meta, proof], sort_keys=True, separators=(",", ":"))
    return {"state": state, "digest": hashlib.sha256(data.encode()).hexdigest()}


def _still_done(sig, jpath, envf):
    """沿用终态缓存的标记名，逐项核验原地覆写。目录变化或缓存缺失时回到完整采集。"""
    if not isinstance(sig, dict) or not isinstance(sig.get("state"), str):
        return False
    state = sig["state"]
    meta = _done_meta(jpath, envf, state)
    if not meta:
        return False
    cache = _load_marks(_cache_path(state))
    if cache.get("directory") != meta["directory"] or cache.get("retry") != meta[RETRY_FILE]:
        return False
    try:
        versions = _retry_versions(state, cache)
        proof = {"versions": versions, "digest": cache["digest"]}
        if versions.get("pending") or _done_sig(state, meta, proof)["digest"] != sig.get("digest"):
            return False
        digest = _bulk_digest(state)
        # 粗粒度目录时间不能可靠反映同一刻新增的失败、待核验标记。
        if digest is None and not meta["directory"][4] % 1000000:
            _, digest = _scan_marks(state)
            if digest is None:
                return False
        if digest is None:
            keys = []
            for name in json.loads(cache["rows"]["marks"]):
                marker = os.stat(os.path.join(state, name))
                keys.append(_marker_key(name, marker))
            digest = _mark_digest(keys)
        return digest == proof["digest"] and meta == _done_meta(jpath, envf, state)
    except (OSError, ValueError, struct.error):
        return False


def queue_gpu_queue(q, proc=None):
    """文件标记式队列（labmon worker，或 A1 原来的 scripts/gpu_queue.sh）：

    - 清单 `<root>/<jobs>`：每行 `名称|命令`，# 开头为注释；行内 `est_min=N` 为估时（分钟）；
    - 清单旁同名 .env 里的 QUEUE_STATE / QUEUE_LOGS 给出状态目录与日志目录（相对 root）；
    - 状态目录：lock（队列进程 PID）、current（一行一个在跑的任务，`名称 子进程PID 开始日期 开始时刻 [放行的主机 [a<attempt>]]`：放行的主机不是这台（q 的 me）时不查 PID、按在跑算；并行清单有几行，#147；attempt 只有共享队列写，#581）、<名称>.done / .failed / .verify、queue.log；
      paused（可选，内容为原因）：有意停掉队列时由人建，labmon 据此显示“已暂停”、不报队列进程不在；
      lock 只在 worker 跑这条队列的任务时才有：空着等资源的队列由 worker_view 认出（q 里带 worker），也不报；
    - 日志目录：<名称>.log，进度行形如 `PROGRESS i/N`。
    """
    root = q["root"]
    jpath = os.path.join(root, q["jobs"])
    wk = q.get("worker") or {}
    try:
        st = os.stat(jpath)
        jsig = [st.st_ino, st.st_mtime_ns, st.st_size]
    except OSError:
        jsig = None
    # 后台核对不能让旧休眠状态盖过刚追加的清单。
    changed = q.get("check_idle") and (not jsig or jsig[1] / 1e9 > (wk.get("empty_since") or 0))
    if not q.get("readonly") and q.get("sleep_skip") and wk.get("sleeping") and not changed:   # 仅只在登记里有的车道在 worker 休眠后短路（monitor.toml 显式配置的车道始终保留任务与统计，#164）
        return {"jobs": [], "marks": {}, "state_dir": None, "logs_dir": None, "worker": q.get("worker"),
                "lock_pid": None, "lock_alive": False, "paused": None, "activity": wk.get("empty_since"),
                "current": [], "log_tail": [], "sleeping": True, "jobs_sig": jsig}
    ro = q.get("readonly")                       # 队列在已归还的机器上：PID 属于那台机器，在这里查进程没有意义
    envf = os.path.join(root, re.sub(r"\.txt$", ".env", q["jobs"]))
    if ro and jsig and not wk and _still_done(q.get("done_sig"), jpath, envf):
        return {"jobs": [], "marks": {}, "state_dir": None, "logs_dir": None, "worker": None,
                "lock_pid": None, "lock_alive": False, "paused": None, "activity": q.get("done_act"),
                "current": [], "log_tail": [], "readonly_done": True, "done_sig": q["done_sig"]}
    before = (_signature(jpath), _signature(envf)) if ro and jsig else None
    try:
        with open(envf, encoding="utf-8", errors="replace") as fh:
            env_raw = fh.read()
    except FileNotFoundError:
        env_raw = ""
    state, logs = queue_dirs(root, env_raw, q.get("state", "results/_queue"), q.get("logs", "results/_logs"))
    out = {"jobs": [], "marks": {}, "state_dir": state, "logs_dir": logs, "worker": q.get("worker")}   # worker 在管这条队列时为 {"wait": 等待原因或 None}
    qlog = os.path.join(state, "queue.log")
    skew = _fs_skew(qlog)
    if not ro:
        out["jobs_sig"] = jsig
    try:
        out["logs_mtime_ns"] = os.stat(logs).st_mtime_ns
    except OSError:
        pass
    out["fs_skew"] = round(skew, 1) if skew else None

    def mtime(f):                                # 文件修改时间换算成本机时钟
        return os.path.getmtime(f) - skew

    proc = proc or _ProcSnapshot()
    lock = read(os.path.join(state, "lock"))
    out["lock_pid"] = int(lock) if lock and lock.isdigit() else None
    out["lock_alive"] = False if ro else any(_pid_alive(out["lock_pid"], m, proc) for m in (
        [q["lock_match"]] if q.get("lock_match") else ["gpu_queue", "labmon_worker"]))
    pf = os.path.join(state, "paused")
    out["paused"] = (read(pf, "") or "有意暂停")[:200] if os.path.exists(pf) else None
    horizon = q.get("hide_done_hours", 24) * 3600
    recent_list = q.get("check_idle") and jsig and time.time() - jsig[1] / 1e9 <= horizon
    can_skip = "discovered" in q and not recent_list and not out["lock_alive"] and not out["worker"]
    meta = _done_meta(jpath, envf, state) if before else None
    proof = {}
    terminal = _terminal_state(state, proof if meta else None)
    marks = terminal.pop("marks")
    out.update(terminal)
    # 日志、锁和当前任务可原地更新，始终在本轮校时。
    ts = [out["activity"]] if out["activity"] is not None else []
    for name in ("queue.log", "lock", "current"):
        try:
            ts.append(os.path.getmtime(os.path.join(state, name)))
        except FileNotFoundError:
            pass
    out["activity"] = max(ts) - skew if ts else None
    if can_skip and (out["activity"] is None or time.time() - out["activity"] > horizon):
        out["skipped"] = True
        return out
    if isinstance(marks, bytes):
        marks = json.loads(marks)
    out["marks"] = {name: t - skew for name, t in marks.items()} if skew else marks
    out["current"] = []
    current = read(os.path.join(state, "current"), None)
    for cl in (current or "").splitlines():   # 一行一个在跑的任务（并行清单有几行，#147）
        p = cl.split()
        if not p:
            continue
        t0 = None
        for tok in p[5:]:
            ep = _parse_epoch_tok(tok)
            if ep is not None:
                t0 = ep
                break
        if t0 is None and len(p) >= 4:
            t0 = _parse_ts(" ".join(p[2:4]))
        c = {"name": p[0], "pid": int(p[1]) if len(p) > 1 and p[1].isdigit() else None,
             "t0": t0}   # 优先尾部 t<epoch>，兼容带时区偏移 ISO 与旧版 naive 本机时刻 → epoch
        who = p[4] if len(p) > 4 else None       # 放行的主机（worker 11-10 起写，#88）
        # 别的主机放行的（清单刚搬到这台、那台还在跑，#95）：PID 属于那台容器，这里查不了；照 worker 的 run_elsewhere 按在跑算，进度照样从共享盘的日志读
        away = bool(who and q.get("me") and who != q["me"])
        if q.get("pool"):                        # 算力池里的（#78）：刚从借来的主机搬回池里，那台手上的那一格还在跑；是这台自己放行的才查 PID
            c["alive"] = away or (who == q.get("me") and _pid_alive(c["pid"]))
        else:                                    # 已归还主机的（readonly）都不算在跑
            c["alive"] = False if ro else True if away else _pid_alive(c["pid"])
        c["stopped"] = proc.tree_stopped(c["pid"]) if c["alive"] and not away else None
        if who:
            c["host"] = who                      # 在哪台跑：清单搬走后原主机接着跑完手上那一格，项目页画到那台（#100）
        am = re.match(r"^a(\d{1,9})$", p[5]) if len(p) > 5 else None
        # 公平资格尾列只供 worker 接管，探针不转发人员键。
        if am and len(p) >= 9 and p[8].isdigit():
            c.update(pool=p[7], generation=int(p[8]))
        if am:
            c["attempt"] = int(am.group(1))      # 共享队列认领的第几次（#581，worker.pure.parse_attempt 同一写法）
        lf = os.path.join(logs, p[0] + ".log")
        raw_tail = _tail(lf)
        lines, has_start = _attempt_lines(raw_tail)
        prog_re = re.compile(q.get("progress_re", r"PROGRESS (\d+)/(\d+)"))
        prog_line = _pick_progress(lines, prog_re)
        if prog_line is None and not has_start and "\r" in raw_tail.replace("\r\n", "\n"):
            try:
                fsize = os.path.getsize(lf)
            except OSError:
                fsize = 0
            if fsize > TAIL_BYTES:
                wlines, _ = _attempt_lines(_tail(lf, PROG_TAIL_MAX_BYTES))
                prog_line = _pick_progress(wlines, prog_re)
        c["progress_line"] = prog_line
        body = [l for l in lines if not l[:1].isspace() and "Warning" not in l and not l.startswith("warnings.warn")]
        last = (body or lines or [None])[-1]
        c["last_line"] = last[-300:] if last else None
        c["log_mtime"] = mtime(lf) if os.path.exists(lf) else None
        out["current"].append(c)
    est_re = re.compile(q.get("est_re", r"(?<![\w-])est_min=(\d+(?:\.\d+)?)(?=$|[\s,;])"))
    jtxt = read(jpath, None)
    if jtxt is None:
        out["jobs_err"] = True                   # 清单正文读失败：不缓存 done_sig，看板不按空清单收起（#164）
    else:
        for line in jtxt.splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "|" not in line:
                continue
            name, cmd = line.split("|", 1)
            m = est_re.search(cmd)
            try:
                val = float(m.group(1)) if m else None
            except (IndexError, TypeError, ValueError, OverflowError):
                val = None
            est_min = val if val is not None and math.isfinite(val) and val > 0 else None
            out["jobs"].append({"name": name.strip(), "est_min": est_min, "cmd": cmd.strip()})
        if ro and jsig is not None:
            try:
                st2 = os.stat(jpath)
                if [st2.st_ino, st2.st_mtime_ns, st2.st_size] == jsig:
                    out["jobs_sig"] = jsig       # 仅在正文与 .env 均成功读取且读前后签名一致时输出 jobs_sig
            except OSError:
                pass
    raw_lines = _tail(qlog, QLOG_TAIL_MAX_BYTES, QLOG_LINES).splitlines()[-QLOG_LINES:]
    out["log_tail"] = [_attach_local_tz(l) for l in raw_lines]
    if (proof and out.get("jobs_sig") and (not meta["current"] or current == "")
            and before == (meta["jobs"], meta["env"])
            and meta == _done_meta(jpath, envf, state)):
        out["done_sig"] = _done_sig(state, meta, proof)
    return out


QUEUE_ADAPTERS = {"gpu_queue": queue_gpu_queue}


def _is_glob(q):
    return q.get("discover") or any(c in q["root"] + q.get("jobs", "") for c in "*?[")


def expand_queues(qs, explicit_jobs=()):
    """root 或 jobs 含通配符的队列在这里展开：每个匹配到的清单一条，id 为 `<队列 id>:<清单名>`。
    与显式登记的清单重复的跳过；root 匹配到多个目录时，清单名前加目录名。"""
    if not any(_is_glob(q) for q in qs):
        return qs
    explicit = set(os.path.realpath(os.path.join(q["root"], q.get("jobs", ""))) for q in qs if not _is_glob(q))
    explicit |= set(os.path.realpath(p) for p in explicit_jobs)
    out = []
    for q in qs:
        if not _is_glob(q):
            out.append(q)
            continue
        roots = sorted(r for r in glob.glob(q["root"]) if os.path.isdir(r))
        for r in roots:
            for jf in sorted(glob.glob(os.path.join(r, q.get("jobs", "")))):
                if os.path.realpath(jf) in explicit or not os.path.isfile(jf):
                    continue
                name = os.path.splitext(os.path.basename(jf))[0]
                if len(roots) > 1:
                    name = os.path.basename(r.rstrip("/\\")) + "/" + name
                sub = dict(q, root=r, jobs=os.path.relpath(jf, r), id="%s:%s" % (q["id"], name))
                sub["discovered"] = {"from": q["id"], "name": name, "mtime": os.path.getmtime(jf)}
                out.append(sub)
    return out


DEAD_DEPS = ("cycle", "failed", "missing")   # 探针不 import 本包，与 worker.pure.DEAD_DEPS 同值（严重度由高到低：cycle > failed > missing，#869）
_DEAD_DEP_RANK = {d: i for i, d in enumerate(DEAD_DEPS)}


def aggregate_lane_waiting(items, ovt=None, shared=False):
    """把同一条车道的一组 waiting 条目规约为统一车道等待视图（probe.worker_view 与 collect._shared_view 唯一实现，#869、#870）：
    返回 {"wait", "held", "held_t", "dep", "head", "cpu", "bad", "cycles", "bad_deps", "win_deadlock", "active_wait"}。
    - 不可自愈依赖（dep in DEAD_DEPS）全部记入 bad 且优先于普通等待（None / "wait"）成为主项，严重度 cycle > failed > missing，
      其中 #334 窗口死锁（win_deadlock）优先于局部固有环；
    - cycles 独立保留排序后的真实 dep == "cycle" 任务名列表，供 waits._lane_cycle_alerts 与 overview._cycle_wakes 生成完全一致的 cycle_wake_key；
    - bad_deps 按内存态记录每个 bad 成员最严重的 dep 种类（{name: "cycle"|"failed"|"missing"}，不写入落盘快照 schema），供停摆恢复指引区分 failed 与 missing；
    - active_wait 标记本车道是否仍有非死依赖活跃等待项（含跳过死依赖滑入窗口等待资源/正常 after= 或仅被单机 deadline/drain/guest/pause 临时暂缓的健康具名行，#870），
      既保持单机 held 文案隔离，又供 par_dead_dep_stall 避免把健康行误判为 0/par 停摆与 blocked；
    - cpu 取各条里最大的 cpu_wait；
    - shared=True（算力池共享车道）：① 若存在非 held 条目则仅聚合非 held 条目，避免单机 drain/pause/deadline/guest 污染全池，
      即使全员被 held 也不透传单机 held/held_t；② 按严重度与任务名确定性选取主项，保证多成员机上报顺序无关；
      无 bad 时优先保留正常排队等待项（dep is None）再回退 dep == "wait"。"""
    out = {"wait": None, "held": None, "held_t": None, "dep": None, "head": None, "cpu": None,
           "bad": {}, "cycles": [], "bad_deps": {}, "win_deadlock": False, "active_wait": False}
    if not items:
        return out
    ovt = ovt or {}
    if shared:
        non_held = [w for w in items if not w.get("held")]
        pool = non_held if non_held else list(items)
    else:
        pool = list(items)
    # 汇总全部条目中的具名非死依赖行（含 shared=True 时因隔离单机文案从 pool 排除的 deadline/drain/guest/pause 暂缓健康行，#870）：
    # 防止单机临时暂缓导致 active_wait 丢失而把可自愈健康行误判为 0/par 整车道停摆与 blocked
    all_norm_names = {
        w.get("name") for w in items
        if w.get("dep") not in _DEAD_DEP_RANK and w.get("name") is not None
    }
    cpu = None
    bad = {}
    bad_rank = {}
    cycles = set()
    win_dl = False
    best_bad = None
    best_bad_key = None
    best_norm = None
    best_norm_key = None
    has_anon_norm = False
    for idx, w in enumerate(pool):
        cw = w.get("cpu_wait")
        if cw:
            cpu = max(cpu or 0, cw)
        dep = w.get("dep")
        name = w.get("name")
        why = w.get("why")
        is_win_dl = bool(w.get("win_deadlock"))
        if is_win_dl:
            win_dl = True
        if dep in _DEAD_DEP_RANK:
            rk = _DEAD_DEP_RANK[dep]
            if name is not None:
                if dep == "cycle":
                    cycles.add(name)
                prev_rk = bad_rank.get(name)
                if prev_rk is None or rk < prev_rk or (rk == prev_rk and str(why or "") < str(bad.get(name) or "")):
                    bad[name] = why
                    bad_rank[name] = rk
            dl_rk = 0 if is_win_dl else 1
            bkey = (rk, dl_rk, str(name or ""), str(why or "")) if shared else (rk, dl_rk, idx)
            if best_bad_key is None or bkey < best_bad_key:
                best_bad = w
                best_bad_key = bkey
        else:
            if name is None:
                has_anon_norm = True
            if shared:
                # 与 worker.pure.shared_wait_tier / wait_state 同口径（独立脚本镜像 _NOFIT_CODES 与四档优先级，#889）：
                # 0=有 pos 正常等待，1=无 pos 正常等待，2=dep=="wait"，3=held/miss/nofit（含 xgpu_nofit/no_gpu 等）
                _code = str(w.get("code") or "")
                _why = str(why or "")
                _is_nofit = (
                    _code in ("nofit_ram", "nofit_gpu_count", "nofit_vram_count", "nofit_vram", "nofit_cpu", "xgpu_nofit", "no_gpu", "no_gpu_darwin")
                    or _why.startswith("放不下")
                    or "没有放得下的卡" in _why
                    or "看不到 GPU" in _why
                    or "本机无可用 GPU" in _why
                )
                if w.get("held") or w.get("miss") or _why.startswith("缺本地文件") or _is_nofit:
                    tier = 3
                elif dep == "wait":
                    tier = 2
                elif isinstance(w.get("pos"), dict):
                    tier = 0
                else:
                    tier = 1
                nkey = (tier, str(name or ""), _why)
                if best_norm_key is None or nkey < best_norm_key:
                    best_norm = w
                    best_norm_key = nkey
            elif best_norm is None:
                best_norm = w
    pick = best_bad if best_bad is not None else best_norm
    if pick is not None:
        held = None if shared else pick.get("held")
        out.update(
            wait=pick.get("why"),
            held=held,
            held_t=None if shared else ovt.get(held),
            dep=pick.get("dep"),
            head=pick.get("name"),
        )
    out["cpu"] = cpu
    out["bad"] = bad
    out["cycles"] = sorted(cycles)
    out["bad_deps"] = {k: DEAD_DEPS[rk] for k, rk in bad_rank.items()}
    out["win_deadlock"] = win_dl
    # 仅当存在不属于 bad 集合的非死依赖等待项（含被单机 deadline/drain/guest/pause 临时暂缓的健康行）时才视为活跃等待：
    # 既避免共享车道多成员机对同一死依赖任务的视角差误判，又避免单机临时暂缓导致健康行被误判为 0/par 停摆与 blocked（#869、#870）
    out["active_wait"] = has_anon_norm or any(n not in bad for n in all_norm_names)
    return out


def par_dead_dep_stall(ln):
    """并行车道没有在跑或认领，且所有剩余有效行都等不来时才判停摆。
    旧 worker 明报窗口死锁时保留窗外受阻数。缺 unfinished 的旧快照按具名等待项判断。"""
    if not isinstance(ln, dict):
        return None
    par = int(ln.get("par") or 1)
    dep = ln.get("dep")
    bad = ln.get("bad") or {}
    bad_n = len(bad)
    running_n = int(ln.get("running_n") or 0)
    if par <= 1 or dep not in _DEAD_DEP_RANK or not bad_n or running_n or ln.get("claimed"):
        return None
    raw_unfin = ln.get("dep_pending", ln.get("unfinished"))
    unfinished = int(raw_unfin) if raw_unfin is not None else bad_n
    if not (dep == "cycle" and ln.get("win_deadlock")) and (ln.get("active_wait") or unfinished != bad_n):
        return None
    return {
        "dep": dep,
        "par": par,
        "bad_n": bad_n,
        "behind": max(0, unfinished - running_n - bad_n),
        "running_n": running_n,
    }


def _fresh_status(path, stale):
    try:
        st = json.loads(read(path, "") or "{}") if path else {}
    except ValueError:
        return {}
    return st if st.get("t") and time.time() - st["t"] < stale else {}


def worker_view(path, stale, *, status=None):
    """worker 的 status.json：worker 在跑（状态 stale 秒内更新过，与工作台判 worker 在不在同一口径）时返回
    {清单路径: {"wait": 等待原因或 None, "held": 挡住它的临时指令种类或 None, "held_t": 那种指令最晚下的时刻（overrides 的 t）或 None,
    "dep": 依赖没满足（wait、failed、missing、cycle）或 None, "head": 队首等待项的任务名或 None,
    "cpu": 一直因 CPU 被挡满 10 分钟后已挡的秒数（worker 的 cpu_wait）或 None,
    "dur": {任务: 预计时长}, "plan": {任务: {t0, t1, gpus, after, deps}}, "stuck": 推演里排不上的原因或 None,
    "par": 清单声明的并行数（#147，没写为 1）, "bad": {任务: 原因}（依赖等不来的行，没有不带）}}，即它在管的队列；不在跑返回 {}。
    等待原因等复用 aggregate_lane_waiting（并行清单窗口里有几条，免得重复报）：优先报不可自愈依赖（cycle > failed > missing）；cpu 取各条里最久的。
    队列的锁只在 worker 跑这条队列的任务时才有，空着等资源的队列靠这个认。预计时长是 worker 的 duration 算的；
    plan 是 worker 推演（forecast）出的预计开始与结束（同机各项目一起排），看板按它排预计时间。"""
    st = _fresh_status(path, stale) if status is None else status
    if not st:
        return {}

    def key(root, jobs):
        return os.path.normcase(os.path.normpath(os.path.join(root or "", jobs or "")))
    out = {key(q.get("root"), q.get("jobs")): {"wait": None, "held": None, "held_t": None, "dep": None, "head": None, "cpu": None,
                                               "dur": q.get("dur") or {}, "plan": {}, "stuck": None, "par": q.get("par") or 1, "per_host": q.get("per_host"),
                                               "win_deadlock": False,
                                               "sleeping": bool(q.get("sleeping")), "empty_since": q.get("empty_since")}
           for q in st.get("queues", [])}
    ovt = {}                                    # 各种临时指令最晚下的时刻：告警 key 带它（drain:，#129），同种同目标再下一次就是新的
    for o in st.get("overrides") or []:
        if o.get("t"):
            ovt[o.get("kind")] = max(ovt.get(o.get("kind")) or 0, int(o["t"]))
    for ln in (st.get("plan") or {}).get("lanes", []):
        k = key(ln.get("root"), ln.get("queue"))
        if ln.get("root") and k in out:
            upd = {"plan": {j["name"]: j for j in ln["jobs"]}, "stuck": ln.get("stuck")}
            if ln.get("eta_reasons"):
                upd["eta_reasons"] = ln["eta_reasons"]
            eh = ln.get("eta_hi")
            if isinstance(eh, (int, float)) and not isinstance(eh, bool) and eh > 0 and eh < 1e13:
                upd["eta_hi"] = int(round(eh))
            out[k].update(upd)
    by_q = {}
    for w in st.get("waiting", []):
        k = key(w.get("root"), w.get("queue"))
        if w.get("root") and k in out:
            by_q.setdefault(k, []).append(w)
    for k, items in by_q.items():
        agg = aggregate_lane_waiting(items, ovt, shared=False)
        bad = agg.pop("bad", None)
        cycles = agg.pop("cycles", None)
        bad_deps = agg.pop("bad_deps", None)
        active_wait = agg.pop("active_wait", False)
        out[k].update(agg)
        if bad:                                 # 依赖等不来的行：并行清单窗口里别的行照跑，按行记（看板 wait --job 只把这一行判成不会再跑，#147）
            out[k]["bad"] = bad
        if cycles:
            out[k]["cycles"] = cycles
        if bad_deps:
            out[k]["bad_deps"] = bad_deps
        if active_wait:
            out[k]["active_wait"] = True
    return out


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    if sys.argv[1:] == ["--stdin"]:
        spec = json.load(sys.stdin.buffer)
    else:
        spec = json.loads(base64.b64decode(sys.argv[1])) if len(sys.argv) > 1 else {}
    OUT["t"] = time.time()
    OUT["tz_offset"] = _local_tz_offset(OUT["t"])
    proc = _ProcSnapshot()
    path, stale = spec.get("worker_status"), spec.get("worker_stale", 180)
    status = _fresh_status(path, stale)
    info = status.get("info") or {}
    degraded = info.get("gpus_stale") or status.get("gpu_procs_ok") is False
    if degraded:
        OUT["errors"].append("worker 报告 GPU 采样不可用，跳过 GPU 查询")
        OUT.update({k: status["info"][k] for k in ("gpu_backend", "gpu_error", "gpus_stale") if k in info})
        OUT["gpu_procs_ok"] = False
    if not degraded and spec.get("reuse_host") and spec["reuse_host"] == OUT["host"]:
        # 仅复用公共仪表读数。进程、清单与检查仍取本次现场结果。
        if _amd and _amd.detected(info):
            OUT["gpu_procs"] = _amd_gpus(proc, status)[1]
        else:
            OUT["gpu_procs"] = _gpu_procs(proc)
    else:
        # 进程查询失败时仍可复用本轮整卡读数，不重试 CLI 或把旧卡当作现场数据。
        reuse_cards = (_amd and not info.get("gpus_stale") and info.get("gpus")
                       and all(c.get("backend") == "rocm" for c in info["gpus"]))
        OUT["gpu"], OUT["gpu_procs"] = ([], []) if degraded and not reuse_cards else gpus(proc, status)
        OUT["cgroup"] = cgroup()
        la = read("/proc/loadavg", "")
        if la:
            OUT["loadavg"] = [float(x) for x in la.split()[:3]]
        elif hasattr(os, "getloadavg"):
            try:
                OUT["loadavg"] = list(os.getloadavg())
            except OSError:
                OUT["loadavg"] = []
        else:
            OUT["loadavg"] = []
        OUT["mounts"] = mounts(spec.get("mounts", []))
    OUT["checks"] = checks(spec.get("checks", []))
    OUT["queues"] = {}
    wv = worker_view(path, stale, status=status)
    for q in expand_queues(spec.get("queues", []), spec.get("explicit_jobs", [])):
        fn = QUEUE_ADAPTERS.get(q.get("type"))
        if fn is None:
            OUT["errors"].append("未知队列类型 %s" % q.get("type"))
            continue
        k = os.path.normcase(os.path.normpath(os.path.join(q["root"], q.get("jobs", ""))))
        if not q.get("readonly") and k in wv:
            q = dict(q, worker=wv[k])
        elif q.get("readonly") and k in wv and not wv[k].get("sleeping"):
            # 代读机已接管这份登记。不能拿旧归属的历史结果遮住新工作。
            q = dict(q, done_sig=None)
        q = dict(q, me=spec.get("host"))         # 这台主机的 id：current 里放行的主机不是它时不查 PID
        try:
            OUT["queues"][q["id"]] = fn(q, proc)
            if "discovered" in q:                # 带上实际的目录与清单：页面按它认 worker 事件属于哪条车道
                OUT["queues"][q["id"]]["discovered"] = dict(q["discovered"], root=q["root"], jobs=q["jobs"])
        except Exception as e:  # noqa: BLE001
            OUT["errors"].append("队列 %s: %s" % (q["id"], e))
    print(json.dumps(OUT, ensure_ascii=False))


if __name__ == "__main__":
    main()
