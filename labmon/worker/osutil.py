"""worker 跨平台 OS 适配层（唯一实现，只用 Python 3.8+ 标准库 + ctypes，零第三方依赖）。

收口 Linux / macOS / Windows 之间的 OS 原语差异，让同一套 labmon/worker/ 调度、推演与队列逻辑
无需复制即可原生运行在 Windows：
1. 平台判定与单测隔离门控（is_windows / win_probe_ok / clk_tck / default_local_dir / find_nvidia_smi）；
2. 跨平台文件锁（POSIX fcntl.flock；Windows Win32 LockFileEx，缺失句柄时回退 msvcrt.locking）与原子写盘重试；
3. 进程树与 Win32 Job Object（CREATE_NEW_PROCESS_GROUP + JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE + detach 防重启误杀）；
4. 纯 Python .env 解析（parse_dotenv）、Windows 环境变量大小写规范合并（merge_env）、PY 所属环境 Path 自动前置注入（inject_py_path）与 Windows PowerShell / cmd 队列命令包装（build_job_command）；
5. Win32 资源与进程树采集（GlobalMemoryStatusEx / GetSystemTimes / GetTickCount64 / CreateToolhelp32Snapshot / GetProcessMemoryInfo）；
6. Windows 安全停止请求文件写入（write_queue_stop_win，校验路径围栏并防符号链接/重解析点）。
"""
import contextlib
import ctypes
import errno
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import pure as _P

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None


def read_kills(path):
    """运维追加只能从完整请求列表开始，只有文件不存在才允许新建。"""
    import json

    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError
        return obj

    def invalid(_):
        raise ValueError

    if os.path.islink(path):
        raise ValueError
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f, object_pairs_hook=unique, parse_constant=invalid)
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or any(
            not isinstance(r, dict) or type(r.get("pid")) is not int or r["pid"] <= 1
            or any(not isinstance(r.get(k), str) or not r[k] for k in ("project", "name", "by"))
            or not _P._fin(r.get("t0")) or r["t0"] <= 0 or type(r.get("requeue")) is not bool for r in rows):
        raise ValueError
    return rows


def check_kill_claim(state, cfg):
    """共享认领时间可能早于启动，实际启动时间以宿主状态为准。"""
    req, host = cfg["req"], cfg["host"]
    name, att = req["name"], req["attempt"]
    current = os.path.join(state, "current")
    if os.path.islink(current):
        raise ValueError
    with open(current, encoding="utf-8") as f:
        row, = [p for p in map(str.split, f) if p and p[0] == name]
    suffix = "." + _P.attempt_tok(att) if att else ""
    if (row[1] != str(req["pid"]) or row[4] != host or _P.pending_start(row)
            or (att and (row[5] != _P.attempt_tok(att) or _P.parse_epoch_tok(row[6]) is None))
            or (not att and row[5] != _P.epoch_tok(req["t0"]))
            or os.path.lexists(os.path.join(state, name + suffix + ".rc"))):
        raise ValueError
    if req["joint"] and (len(row) != 9 or row[7] != cfg["maintenance"]["entry"]["hosts"][host]
                         or row[8] != str(req["generation"])):
        raise ValueError
    return row


# ---------- Win32 常量 ----------
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_SUSPENDED = 0x00000004
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
ERROR_LOCK_VIOLATION = 33

JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

PROCESS_TERMINATE = 0x0001
PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5
THREAD_SUSPEND_RESUME = 0x0002

TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPTHREAD = 0x00000004
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_FILETIME_EPOCH_DIFF = 116444736000000000   # 1601-01-01 到 1970-01-01 的 100ns 数
_WIN_TICKS_HZ = 100                         # Windows 进程/全机 CPU ticks 统一按 100Hz（10ms）口径


# ---------- 平台判定与隔离门控 ----------
def is_windows():
    """当前环境是否是原生 Windows；单测可用 LABMON_OS=windows|linux|darwin 覆盖。"""
    ov = os.environ.get("LABMON_OS")
    if ov:
        return ov.lower() in ("windows", "win32", "nt")
    return os.name == "nt" or sys.platform == "win32"


def win_probe_ok(proc_dir=None):
    """是否启用 Win32 ctypes 系统/进程采集（与 posix_fallback_ok 对称，单测安全隔离）：
    - LABMON_NO_WIN=1 强制关闭；
    - LABMON_WIN_PROBE=1 强制开启（在 macOS/Linux 上配合 ctypes 桩做单测用）；
    - 缺省仅在真实 Windows 且 PROC 仍指向默认 '/proc'（未重定向假 /proc 目录）且 '/proc' 不存在时开启。"""
    if os.environ.get("LABMON_NO_WIN") == "1":
        return False
    if os.environ.get("LABMON_WIN_PROBE") == "1":
        return True
    p = "/proc" if proc_dir is None else proc_dir
    return is_windows() and p == "/proc" and not os.path.isdir(p)


def clk_tck():
    """系统时钟滴答频率（Hz）：POSIX 取 SC_CLK_TCK，Windows 统一按 100Hz。"""
    if is_windows():
        return _WIN_TICKS_HZ
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def default_local_dir():
    """worker 缺省本地临时目录：Windows 用 %TEMP%\\labmon，POSIX 保持 /tmp/labmon。"""
    if is_windows():
        return os.path.join(tempfile.gettempdir(), "labmon")
    return "/tmp/labmon"


def default_rootfs():
    """缺省根盘路径：Windows 取系统盘符（如 C:\\），POSIX 保持 '/'。"""
    if is_windows():
        drv = os.environ.get("SystemDrive") or "C:"
        return drv.rstrip("\\/") + "\\"
    return "/"


def find_nvidia_smi():
    """定位 nvidia-smi 可执行文件：优先 PATH，Windows 额外兜底 System32 与 NVSMI 目录。"""
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if is_windows():
        cands = (
            os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "nvidia-smi.exe"),
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        )
        for p in cands:
            if os.path.isfile(p):
                return p
    return "nvidia-smi"


# ---------- Win32 ctypes 结构体与库句柄（延迟获取，便于测试打桩） ----------
class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Reserved1", ctypes.c_void_p),
        ("PebBaseAddress", ctypes.c_void_p),
        ("Reserved2", ctypes.c_void_p * 2),
        ("UniqueProcessId", ctypes.c_size_t),
        ("Reserved3", ctypes.c_void_p),
    ]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint16),
        ("MaximumLength", ctypes.c_uint16),
        ("Buffer", ctypes.c_void_p),
    ]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


_WIN_DLL_CACHE = {}


def _configure_kernel32(k32):
    """为 kernel32 进程句柄相关 API 显式声明 argtypes/restype（含 c_void_p 防 64 位句柄截断）。"""
    try:
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        for step in (k32.Process32FirstW, k32.Process32NextW):
            step.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
            step.restype = ctypes.c_int
        k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(FILETIME)] * 4
        k32.GetProcessTimes.restype = ctypes.c_int
    except AttributeError:
        pass
    try:
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
    except AttributeError:
        pass
    try:
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
    except AttributeError:
        pass
    try:
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
    except AttributeError:
        pass
    try:
        k32.LockFileEx.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(OVERLAPPED),
        ]
        k32.LockFileEx.restype = ctypes.c_int
    except AttributeError:
        pass
    try:
        k32.UnlockFileEx.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(OVERLAPPED),
        ]
        k32.UnlockFileEx.restype = ctypes.c_int
    except AttributeError:
        pass


def _win_dll(name):
    """按需加载 Win32 DLL（kernel32 / psapi / ntdll）；非 Windows 环境返回 None，单测可 patch 本函数注入桩。"""
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is not None:
        use_cache = getattr(win_dll_cls, "__module__", None) == "ctypes"
        if use_cache and name in _WIN_DLL_CACHE:
            return _WIN_DLL_CACHE[name]
        try:
            dll = win_dll_cls(name, use_last_error=True)
            if name == "kernel32":
                _configure_kernel32(dll)
            if use_cache:
                _WIN_DLL_CACHE[name] = dll
            return dll
        except (AttributeError, OSError):
            return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        return getattr(windll, name)
    except (AttributeError, OSError):
        return None


def _win_last_error(k32):
    """读取刚失败的 Win32 API 错误码：真实 WinDLL(use_last_error=True) 走 ctypes.get_last_error() 防覆写，单测桩回退 GetLastError()。"""
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    get_err = getattr(ctypes, "get_last_error", None)
    is_real_windll = (
        getattr(win_dll_cls, "__module__", None) == "ctypes"
        and isinstance(win_dll_cls, type)
        and isinstance(k32, win_dll_cls)
    )
    if is_real_windll and callable(get_err):
        try:
            return int(get_err())
        except (OSError, TypeError, ValueError):
            return 0
    fn = getattr(k32, "GetLastError", None)
    if callable(fn):
        try:
            return int(fn())
        except (OSError, TypeError, ValueError):
            return 0
    if callable(get_err):
        try:
            return int(get_err())
        except (OSError, TypeError, ValueError):
            return 0
    return 0


def _ft_u64(ft):
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


# ---------- 跨平台文件锁与原子替换 ----------
def lock_file(f, *, shared=False, nonblocking=False, timeout: "float | None" = None):
    """对打开的文件对象加跨平台文件锁（唯一实现，供 worker 与看板各模块共用）：
    - POSIX：fcntl.flock(LOCK_SH/LOCK_EX | optional LOCK_NB)；
    - Windows：优先 Win32 LockFileEx（支持共享/独占与 LOCKFILE_FAIL_IMMEDIATELY 非阻塞），缺失句柄时回退 msvcrt.locking。
    返回解锁所需的上下文对象（unlock_file 消费）；非阻塞冲突抛 BlockingIOError，限时等待超时关闭文件并抛 TimeoutError。"""
    if timeout is not None and not nonblocking:
        deadline = time.monotonic() + timeout
        while True:
            try:
                return lock_file(f, shared=shared, nonblocking=True)
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    f.close()
                    raise TimeoutError("等待文件锁 %s 超时（%g 秒）" % (f.name, timeout)) from None
                time.sleep(min(0.05, left))
    if not is_windows():
        if _fcntl is None:
            raise OSError("当前环境不支持 fcntl.flock")
        op = (_fcntl.LOCK_SH if shared else _fcntl.LOCK_EX) | (_fcntl.LOCK_NB if nonblocking else 0)
        _fcntl.flock(f, op)
        return ("posix", f)
    k32 = _win_dll("kernel32")
    if k32 is not None and _msvcrt is not None and hasattr(_msvcrt, "get_osfhandle") and hasattr(k32, "LockFileEx"):
        handle = _msvcrt.get_osfhandle(f.fileno())
        ov = OVERLAPPED()
        flags = (0 if shared else LOCKFILE_EXCLUSIVE_LOCK) | (LOCKFILE_FAIL_IMMEDIATELY if nonblocking else 0)
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        set_err = getattr(ctypes, "set_last_error", None)
        if (
            getattr(win_dll_cls, "__module__", None) == "ctypes"
            and isinstance(win_dll_cls, type)
            and isinstance(k32, win_dll_cls)
            and callable(set_err)
        ):
            set_err(0)
        ok = k32.LockFileEx(ctypes.c_void_p(handle), flags, 0, 1, 0, ctypes.byref(ov))
        if not ok:
            err = _win_last_error(k32)
            if nonblocking and err == ERROR_LOCK_VIOLATION:
                raise BlockingIOError("LockFileEx 非阻塞加锁冲突")
            raise OSError("LockFileEx 加锁失败 (err=%d)" % err)
        return ("win32", k32, handle)
    if _msvcrt is not None and hasattr(_msvcrt, "locking"):
        f.seek(0)
        mode = getattr(_msvcrt, "LK_NBLCK", 2) if nonblocking else getattr(_msvcrt, "LK_LOCK", 1)
        try:
            _msvcrt.locking(f.fileno(), mode, 1)
        except OSError as e:
            if nonblocking and e.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                raise BlockingIOError("msvcrt.locking 非阻塞加锁冲突") from e
            raise
        return ("msvcrt", f)
    raise OSError("当前 Windows 环境缺少 LockFileEx / msvcrt 文件锁实现")


def unlock_file(token):
    """释放 lock_file 返回的文件锁；容忍句柄已关闭等 OSError。"""
    if not token:
        return
    kind = token[0]
    try:
        if kind == "posix":
            if _fcntl is not None:
                _fcntl.flock(token[1], _fcntl.LOCK_UN)
        elif kind == "win32":
            _, k32, handle = token
            ov = OVERLAPPED()
            k32.UnlockFileEx(ctypes.c_void_p(handle), 0, 1, 0, ctypes.byref(ov))
        elif kind == "msvcrt" and _msvcrt is not None:
            f = token[1]
            f.seek(0)
            _msvcrt.locking(f.fileno(), getattr(_msvcrt, "LK_UNLCK", 0), 1)
    except (OSError, ValueError):
        pass


@contextlib.contextmanager
def file_lock(path, *, shared=False, nonblocking=False, mode="ab"):
    """按路径打开锁文件并加/解跨平台文件锁的唯一上下文管理器（复用 lock_file / unlock_file）：
    自动创建父目录，缺省以二进制 'ab' 打开避免 Windows 截断并发写冲突与文本编码依赖，离开时先 unlock_file 再关闭句柄。"""
    parent = os.path.dirname(os.fspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fh = open(path, "rb") if mode == "rb" else open(path, "ab")
    with fh:
        tok = lock_file(fh, shared=shared, nonblocking=nonblocking)
        try:
            yield fh
        finally:
            unlock_file(tok)


def atomic_replace(src, dst):
    """整文件原子替换：Windows 下若目标文件被并发读取短暂占用（PermissionError），做极短退避重试。"""
    if not is_windows():
        os.replace(src, dst)
        return
    last_err = None
    for i in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(0.01 * (i + 1))
    raise last_err


# ---------- Win32 Job Object 与跨平台进程树控制 ----------
class WinJob:
    """Win32 Job Object 封装：按任务绑定整棵训练子进程树（#403）。

    - 启动时设 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE，防止 worker 异常崩毁或任务终止后子进程孤儿化；
    - 强杀任务（load_kills / poll_kills）调 terminate() → TerminateJobObject 原子清理整棵子进程树；
    - worker 正常退出（stop / --replace）前调 detach() 清除 KILL_ON_JOB_CLOSE 再关闭句柄，
      确保运行中的训练任务继续执行、供新 worker 无缝接管。
    """

    def __init__(self, k32=None):
        self._k32 = _win_dll("kernel32") if k32 is None else k32
        self.handle = None
        if self._k32 is None:
            return
        h = self._k32.CreateJobObjectW(None, None)
        if not h:
            raise OSError("CreateJobObjectW 创建 Job Object 失败")
        self.handle = h
        try:
            self._set_limit_flags(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        except OSError:
            self.close()
            raise

    def _set_limit_flags(self, flags):
        if not self.handle or self._k32 is None:
            return
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = flags
        ok = self._k32.SetInformationJobObject(
            ctypes.c_void_p(self.handle),
            JOB_OBJECT_EXTENDED_LIMIT_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            raise OSError("SetInformationJobObject 设置 Job 标志失败")

    def assign(self, proc_handle=None, pid=None):
        """将子进程加入当前 Job Object（优先复用 Popen._handle，其次按 pid OpenProcess）。"""
        if not self.handle or self._k32 is None:
            return False
        owned = None
        h_proc = proc_handle
        if not h_proc and pid:
            owned = self._k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
            h_proc = owned
        if not h_proc:
            return False
        try:
            return bool(self._k32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(h_proc)))
        finally:
            if owned:
                self._k32.CloseHandle(ctypes.c_void_p(owned))

    def pids(self):
        """查询当前 Job Object 内仍存活的 PID 列表；查不到返回 None。"""
        if not self.handle or self._k32 is None:
            return None
        cap = 64
        for _ in range(4):
            class _PidList(ctypes.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", ctypes.c_uint32),
                    ("NumberOfProcessIdsInList", ctypes.c_uint32),
                    ("ProcessIdList", ctypes.c_size_t * cap),
                ]
            buf = _PidList()
            ret = ctypes.c_uint32(0)
            ok = self._k32.QueryInformationJobObject(
                ctypes.c_void_p(self.handle),
                JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                ctypes.byref(buf),
                ctypes.sizeof(buf),
                ctypes.byref(ret),
            )
            if ok:
                n = min(int(buf.NumberOfProcessIdsInList), cap)
                return [int(buf.ProcessIdList[i]) for i in range(n) if int(buf.ProcessIdList[i]) > 0]
            if int(buf.NumberOfAssignedProcesses) > cap:
                cap = int(buf.NumberOfAssignedProcesses) + 16
                continue
            return None
        return None

    def has_alive(self):
        """Job Object 内是否仍有存活进程。"""
        ps = self.pids()
        return bool(ps) if ps is not None else False

    def terminate(self, exit_code=1):
        """强杀 Job Object 内的整棵进程树并释放句柄。"""
        if not self.handle or self._k32 is None:
            return False
        try:
            ok = bool(self._k32.TerminateJobObject(ctypes.c_void_p(self.handle), int(exit_code)))
        finally:
            self.close()
        return ok

    def detach(self):
        """解绑释放：先清除 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE 再关闭句柄，不杀死已绑定的运行中任务。"""
        if not self.handle or self._k32 is None:
            return
        try:
            self._set_limit_flags(0)
        except OSError:
            pass
        self.close()

    def close(self):
        if self.handle and self._k32 is not None:
            h = self.handle
            self.handle = None
            try:
                self._k32.CloseHandle(ctypes.c_void_p(h))
            except OSError:
                pass


def is_dead_proc_stat(stat):
    """判断 POSIX 进程状态字符串是否已进入僵尸/终结态（Z/X，唯一实现，供 is_pid_zombie 与 common.cmdline 共用）。"""
    s = (stat or "").strip()
    return bool(s) and s[0].upper() in ("Z", "X")


def is_pid_zombie(pid):
    """POSIX 下检测 PID 是否已进入僵尸/终结态（Z/X）或 /proc/<pid> 已消失（唯一实现）；Windows 直接返回 False。"""
    if is_windows() or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.path.isdir("/proc"):
        stat_path = "/proc/%d/stat" % pid
        try:
            with open(stat_path, encoding="utf-8", errors="replace") as f:
                raw = f.read()
            rp = raw.rfind(")")
            if rp != -1:
                return is_dead_proc_stat(raw[rp + 1:].lstrip())
            return False
        except FileNotFoundError:
            # /proc 挂载但该 PID 目录已消失，进程已彻底结束
            return True
        except OSError:
            return False
    try:
        r = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if r.returncode == 0:
            st = (r.stdout or "").strip()
            return (not st) or is_dead_proc_stat(st)
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def is_pid_alive(pid, *, treat_zombie_dead=False):
    """检查单个 PID 是否存活（跨平台唯一实现）。treat_zombie_dead=True 时将 POSIX 僵尸/终结态进程视为已退出。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not is_windows():
        try:
            os.kill(pid, 0)
            if treat_zombie_dead and is_pid_zombie(pid):
                return False
            return True
        except PermissionError:
            if treat_zombie_dead and is_pid_zombie(pid):
                return False
            return True
        except OSError:
            return False
    if pid > 0xFFFFFFFF:
        return False
    k32 = _win_dll("kernel32")
    if k32 is None:
        return False
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    set_err = getattr(ctypes, "set_last_error", None)
    if (
        getattr(win_dll_cls, "__module__", None) == "ctypes"
        and isinstance(win_dll_cls, type)
        and isinstance(k32, win_dll_cls)
        and callable(set_err)
    ):
        set_err(0)
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return _win_last_error(k32) == ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_uint32(0)
        if k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
            return int(code.value) == STILL_ACTIVE
        return False
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def _posix_scan_lite(proc_root=None, *, allow_none=False):
    """轻量读取 POSIX /proc/<pid>/stat 返回 {pid: {"ppid", "pgid", "sid"}}（复用 is_dead_proc_stat 跳过僵尸 Z/X，零外部命令，#889）。
    allow_none=True 时若目录读取失败返回 None，便于调用方区分“/proc 不可读”与“正常扫描后无匹配活进程”。"""
    proc_root = proc_root or os.environ.get("LABMON_PROC", "/proc")
    out = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return None if allow_none else out
    for name in names:
        if not name.isdigit():
            continue
        p = int(name)
        try:
            with open(os.path.join(proc_root, name, "stat"), encoding="utf-8", errors="replace") as f:
                s = f.read()
        except OSError:
            continue
        r = s.rfind(")")
        if r < 0:
            continue
        flds = s[r + 2:].split()
        if len(flds) < 4 or is_dead_proc_stat(flds[0]):
            continue
        try:
            out[p] = {"ppid": int(flds[1]), "pgid": int(flds[2]), "sid": int(flds[3])}
        except ValueError:
            continue
    return out


def _posix_job_members(pid, *, is_slot=False, procs=None, skip_pgids=()):
    """收集 POSIX 任务仍存活的全部进程树/同 pgid/同 sid 成员（严格排除 worker 自身子树与保活进程组，兼容 PID 1/subreaper 托管孤儿与已退 slot 组长，#889）。"""
    pmap = procs if procs else _posix_scan_lite()
    if not pmap:
        return []
    wpid = os.getpid()
    wp = pmap.get(wpid) or {}
    w_pgid = wp.get("pgid") if wp.get("pgid") is not None else (os.getpgrp() if hasattr(os, "getpgrp") else None)
    w_sid = wp.get("sid") if wp.get("sid") is not None else (os.getsid(0) if hasattr(os, "getsid") else None)
    skip_pg = {int(g) for g in (skip_pgids or ()) if isinstance(g, int) and g > 1}
    skip_pids = {wpid} | {p for p, info in pmap.items() if info.get("pgid") in skip_pg}
    # 一次遍历收集目标独立 pgid/sid 成员（含被内核 reparent 到 wpid/subreaper 的残留孤儿），绝不被 worker_excl 吞掉
    pg_members, sid_members = [], []
    want_pg = pid != w_pgid and pid not in skip_pg
    want_sid = not is_slot and pid != w_sid
    if want_pg or want_sid:
        for p, info in pmap.items():
            if p == wpid or info.get("pgid") in skip_pg:
                continue
            if want_pg and info.get("pgid") == pid:
                pg_members.append(p)
            if want_sid and info.get("sid") == pid:
                sid_members.append(p)
    target_own = {pid} | set(pg_members) | set(sid_members)
    worker_excl = set(_P.proc_tree(pmap, [wpid], exclude=target_own)) if wpid in pmap else {wpid}
    skip_pids |= (worker_excl - target_own)
    roots = [pid] if pid in pmap else []
    pgids = []
    if is_slot:
        info = pmap.get(pid)
        if want_pg and ((info and info.get("pgid") == pid) or (info is None and pg_members)):
            pgids.append(pid)
    else:
        if want_pg:
            pgids.append(pid)
        roots.extend(p for p in sid_members if p not in skip_pids)
    if not roots and not pgids:
        return []
    members = _P.proc_tree(pmap, roots, pgids=pgids, exclude=skip_pids)
    return [p for p in members if p > 1 and p != wpid and p not in skip_pids and (pmap.get(p) or {}).get("pgid") not in skip_pg]


def _posix_pgid_has_live(pgid, skip_pg=()):
    """核验真实操作系统进程组 pgid 中是否仍存在非僵尸存活成员（复用 _posix_scan_lite 扫描真实 /proc，无 /proc 回退 ps -g，#889）。"""
    wpid = os.getpid()
    if os.path.isdir("/proc"):
        pmap = _posix_scan_lite("/proc", allow_none=True)
        if pmap is None:
            return not is_pid_zombie(pgid)
        return any(
            p > 1 and p != wpid and info.get("pgid") == pgid and info.get("pgid") not in skip_pg
            for p, info in pmap.items()
        )
    try:
        r = subprocess.run(
            ["ps", "-o", "pid=,stat=", "-g", str(pgid)],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].isdigit():
                    p = int(parts[0])
                    if p > 1 and p != wpid and not is_dead_proc_stat(parts[1]):
                        return True
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    return not is_pid_zombie(pgid)


def is_pgrp_alive(pid, job=None, procs=None, *, is_slot=False, skip_pgids=()):
    """检查任务进程组/同 sid/PPID 进程树/Job 进程树是否仍有存活（非僵尸）成员（跨平台唯一实现，#889）。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    if not is_windows():
        skip_pg = {int(g) for g in (skip_pgids or ()) if isinstance(g, int) and g > 1}
        w_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
        live_map = _posix_scan_lite()
        pmap = live_map or procs
        if pmap:
            members = _posix_job_members(pid, is_slot=is_slot, procs=pmap, skip_pgids=skip_pg)
            if any(is_pid_alive(p, treat_zombie_dead=True) for p in members):
                return True
            if live_map:
                return False
        if is_pid_alive(pid, treat_zombie_dead=True):
            return True
        if not is_slot and pid != w_pgid and pid not in skip_pg:
            try:
                os.killpg(pid, 0)
            except PermissionError:
                return _posix_pgid_has_live(pid, skip_pg)
            except OSError:
                return False
            return _posix_pgid_has_live(pid, skip_pg)
        return False
    if job is not None and getattr(job, "handle", None):
        ps = job.pids()
        if ps is not None:
            return bool(ps)
    if is_pid_alive(pid):
        return True
    if procs:
        tree = _P.proc_tree(procs, [pid])
        return any(p != pid and is_pid_alive(p) for p in tree)
    return False


def _win_terminate_pid(pid, exit_code=1, k32=None):
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return False
    h = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not h:
        return False
    try:
        return bool(k32.TerminateProcess(ctypes.c_void_p(h), int(exit_code)))
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def _win_send_ctrl_break(pid, k32=None):
    """向拥有独立进程组的 Windows 任务发送 CTRL_BREAK_EVENT：
    1. 优先通过 Win32 AttachConsole(pid) + GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, pid) 支持脱离后台 worker（DETACHED_PROCESS）
       向 CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW 子进程发送优雅中断；
    2. 未成功时回退 os.kill(pid, CTRL_BREAK_EVENT)（覆盖共享控制台场景）；
    成功返回 True，无控制台/不可达返回 False（不抛异常，由上层降级强杀整树）。"""
    if not isinstance(pid, int) or pid <= 1:
        return False
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is not None and all(hasattr(k32, fn) for fn in ("AttachConsole", "GenerateConsoleCtrlEvent", "FreeConsole")):
        attached = False
        try:
            if k32.AttachConsole(int(pid)):
                attached = True
                if hasattr(k32, "SetConsoleCtrlHandler"):
                    k32.SetConsoleCtrlHandler(None, True)
                try:
                    if k32.GenerateConsoleCtrlEvent(1, int(pid)):
                        return True
                finally:
                    k32.FreeConsole()
                    attached = False
                    if hasattr(k32, "SetConsoleCtrlHandler"):
                        k32.SetConsoleCtrlHandler(None, False)
        except OSError:
            if attached:
                try:
                    k32.FreeConsole()
                except OSError:
                    pass
    sig = getattr(signal, "CTRL_BREAK_EVENT", None)
    if sig is not None:
        try:
            os.kill(pid, sig)
            return True
        except (OSError, SystemError):
            return False
    return False


def resume_process_threads(pid, k32=None):
    """恢复以 CREATE_SUSPENDED 创建的 Windows 进程全部线程（完成 WinJob 绑定后再放行执行，消除先运行后绑定竞态）。
    返回成功调用 ResumeThread 的线程数；非 Windows 或无 kernel32 时返回 0。"""
    if not isinstance(pid, int) or pid <= 0:
        return 0
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return 0
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return 0
    resumed = 0
    try:
        te = THREADENTRY32()
        te.dwSize = ctypes.sizeof(te)
        ok = k32.Thread32First(ctypes.c_void_p(snap), ctypes.byref(te))
        while ok:
            if int(te.th32OwnerProcessID) == pid:
                ht = k32.OpenThread(THREAD_SUSPEND_RESUME, False, int(te.th32ThreadID))
                if ht:
                    try:
                        k32.ResumeThread(ctypes.c_void_p(ht))
                        resumed += 1
                    finally:
                        k32.CloseHandle(ctypes.c_void_p(ht))
            te.dwSize = ctypes.sizeof(te)
            ok = k32.Thread32Next(ctypes.c_void_p(snap), ctypes.byref(te))
    except (AttributeError, OSError):
        pass
    finally:
        k32.CloseHandle(ctypes.c_void_p(snap))
    return resumed


def _win_force_kill_tree(pid, *, job=None, procs=None):
    """强杀 Windows 进程树：优先 Win32 Job Object TerminateJobObject，并补查 procs 树中残留后代逐一 TerminateProcess。"""
    killed = False
    if job is not None and getattr(job, "handle", None):
        if job.terminate(1):
            killed = True
    targets = _P.proc_tree(procs, [pid]) if procs else []
    if not killed and pid not in targets:
        targets.append(pid)
    for p in reversed(targets):
        if p > 1 and p != os.getpid():
            if _win_terminate_pid(p, 1):
                killed = True
    if not killed and is_pid_alive(pid):
        raise OSError("TerminateProcess 终止 PID %d 失败" % pid)


def stop_process_tree(pid, *, is_slot=False, force=False, job=None, procs=None, skip_pgids=()):
    """向任务进程（或进程树）发优雅停或强杀信号（跨平台唯一实现，#889）：
    - POSIX：清单任务发 os.killpg(SIGTERM/SIGKILL) 并按同 sid / PPID 树补杀脱离 pgid 的孤儿后代；
      单元任务同时清理主 PID 与其 PPID/独立进程组后代；严格排除 worker 自身子树与 skip_pgids（保活进程组）；
    - Windows：
      * force=False：先尝试经 AttachConsole/GenerateConsoleCtrlEvent 或 os.kill 发 CTRL_BREAK_EVENT；
        若目标无控制台或后台 worker 无法附加控制台导致发送失败，自动兜底经 WinJob.terminate(1) / 进程树 TerminateProcess
        立即终止，确保 pause --now 与 load_kills() 绝不因无控制台静默失效或丢弃 killing 状态；
      * force=True：优先 job.terminate(1) 原子清理整棵 Job 进程树，无 Job 句柄时枚举 procs 进程树逐一 TerminateProcess。"""
    if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        raise ValueError("非法的目标 PID：%r" % (pid,))
    if not is_windows():
        sig = signal.SIGKILL if force else signal.SIGTERM
        skip_pg = {int(g) for g in (skip_pgids or ()) if isinstance(g, int) and g > 1}
        if pid in skip_pg:
            raise ValueError("拒绝向受保护进程组（PGID %d）发信号" % pid)
        pmap = _posix_scan_lite() or procs
        members = _posix_job_members(pid, is_slot=is_slot, procs=pmap, skip_pgids=skip_pg)
        sent = False
        last_err = None
        if not is_slot:
            if hasattr(os, "getpgrp") and pid == os.getpgrp():
                raise ValueError("拒绝向 worker 自身进程组（PGID %d）发信号" % pid)
            try:
                os.killpg(pid, sig)
                sent = True
            except OSError as e:
                last_err = e
            targets = list(reversed(members))
        else:
            w_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
            targets = list(dict.fromkeys([pid] + list(reversed(members))))
            if pid != w_pgid and pid not in skip_pg:
                try:
                    p_info = (pmap or {}).get(pid)
                    if (p_info and p_info.get("pgid") == pid) or (p_info is None and members):
                        os.killpg(pid, sig)
                        sent = True
                except OSError:
                    pass
        for p in targets:
            try:
                os.kill(p, sig)
                sent = True
            except OSError as e:
                if not isinstance(e, ProcessLookupError) or (last_err is None and (not is_slot or p == pid)):
                    last_err = e
        if not sent:
            raise (last_err or ProcessLookupError("目标%s %d 已不存在" % ("进程" if is_slot else "进程组", pid)))
        return
    if not force:
        if _win_send_ctrl_break(pid):
            return
        _win_force_kill_tree(pid, job=job, procs=procs)
        return
    _win_force_kill_tree(pid, job=job, procs=procs)


def stop_worker_process(paths, pid, *, replace=False):
    """通知已运行的 worker 优雅退出（跨平台唯一实现）：
    - POSIX：发 SIGTERM；
    - Windows：后台 DETACHED_PROCESS 无控制台收不到 SIGTERM 处理器，写 stop.req（目标 PID）触发主循环优雅退出并 detach 任务 Job。"""
    if not isinstance(pid, int) or pid <= 0:
        return
    if not is_windows():
        os.kill(pid, signal.SIGTERM)
        return
    os.makedirs(paths.dir, exist_ok=True)
    req = getattr(paths, "stop_req", os.path.join(paths.dir, "stop.req"))
    tmp = req + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("%d %s\n" % (pid, "replace" if replace else "stop"))
    atomic_replace(tmp, req)


def stop_requested(paths, my_pid=None):
    """Windows worker 主循环检查是否收到退出请求（stop.req 匹配自身 PID 或手动 stopped 标记）。"""
    if not is_windows():
        return False
    my_pid = os.getpid() if my_pid is None else my_pid
    if os.path.exists(paths.stopped):
        return True
    req = getattr(paths, "stop_req", os.path.join(paths.dir, "stop.req"))
    try:
        with open(req, encoding="utf-8") as f:
            head = (f.read().strip().split() or [""])[0]
        return head.isdigit() and int(head) == int(my_pid)
    except OSError:
        return False


def clear_stop_request(paths, my_pid=None):
    """清理指向自身 PID 的 stop.req 文件。"""
    req = getattr(paths, "stop_req", os.path.join(paths.dir, "stop.req"))
    if not os.path.exists(req):
        return
    my_pid = os.getpid() if my_pid is None else my_pid
    try:
        with open(req, encoding="utf-8") as f:
            head = (f.read().strip().split() or [""])[0]
        if not head or (head.isdigit() and int(head) == int(my_pid)):
            os.remove(req)
    except OSError:
        pass


def parent_guard_from_env(env=None, now=None):
    """解析测试显式注入的父进程存活与最长存活守卫（LABMON_PARENT_PID / LABMON_MAX_LIFE_S，唯一实现）。
    生产环境均不设置时返回 None（热路径零系统调用、行为 100% 零变化）。"""
    src = os.environ if env is None else env
    parent_pid = None
    raw_pid = (src.get("LABMON_PARENT_PID") or "").strip()
    if raw_pid:
        try:
            v = int(raw_pid)
            if v > 1 and v != os.getpid():
                parent_pid = v
        except ValueError:
            pass
    max_life_s = None
    raw_life = (src.get("LABMON_MAX_LIFE_S") or "").strip()
    if raw_life:
        try:
            v = float(raw_life)
            if v > 0 and v == v and v != float("inf"):
                max_life_s = v
        except ValueError:
            pass
    if parent_pid is None and max_life_s is None:
        return None
    t0 = time.monotonic() if now is None else float(now)
    deadline = (t0 + max_life_s) if max_life_s is not None else None
    return {"parent_pid": parent_pid, "max_life_s": max_life_s, "deadline": deadline}


def parent_guard_reason(guard, now=None, alive_fn=None):
    """检测测试守卫是否触发退出；未触发返回 None，触发返回中文原因字符串。
    最长存活上限使用单调时钟，避免测试推进 wall clock 或系统校时误触发。"""
    if not guard:
        return None
    ppid = guard.get("parent_pid")
    if ppid is not None:
        if alive_fn is None:
            alive = is_pid_alive(ppid, treat_zombie_dead=True)
        else:
            alive = alive_fn(ppid)
        if not alive:
            return "父进程已退出（LABMON_PARENT_PID=%d）" % ppid
    deadline = guard.get("deadline")
    if deadline is not None:
        cur = time.monotonic() if now is None else float(now)
        if cur >= deadline:
            return "超过测试最长存活上限（LABMON_MAX_LIFE_S=%gs）" % guard["max_life_s"]
    return None


def no_window_kwargs():
    """Windows 后台静默子进程参数（唯一实现）：避免桌面会话弹出控制台黑框，非 Windows 返回空字典。"""
    if is_windows():
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)}
    return {}


def daemon_popen_kwargs():
    """worker --daemon 后台脱离启动的 subprocess.Popen 参数（跨平台唯一实现）。"""
    if is_windows():
        return {
            "creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
            "close_fds": True,
        }
    return {"start_new_session": True, "close_fds": True}


def job_nofile(preexec=None):
    """父进程准备参数，只有作业进程提高软上限，避免 fork 后导入模块。"""
    try:
        import resource as r
        limit = r.RLIMIT_NOFILE
        soft, hard = r.getrlimit(limit)
    except (ImportError, OSError, ValueError):
        return preexec
    target = 65536
    if hard != r.RLIM_INFINITY:
        target = min(hard, target)
    if soft == r.RLIM_INFINITY or soft >= target:
        return preexec
    limits = (target, hard)

    def apply():
        if preexec:
            preexec()
        try:
            r.setrlimit(limit, limits)
        except (OSError, ValueError):
            pass
    return apply


def job_popen_kwargs(*, preexec=None, nice_inc=0, suspended=False):
    """启动清单任务时的 subprocess.Popen 平台参数（跨平台唯一实现）。
    Windows 上将 cpu_only_nice / LABMON_LOW_PRIORITY=1 统一映射为 BELOW_NORMAL_PRIORITY_CLASS，
    避免训练/预处理抢占桌面交互响应（#403）；suspended=True 时附加 CREATE_SUSPENDED 供绑定 WinJob 后再恢复执行。"""
    if is_windows():
        flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        if (nice_inc and nice_inc > 0) or os.environ.get("LABMON_LOW_PRIORITY") == "1":
            flags |= BELOW_NORMAL_PRIORITY_CLASS
        if suspended:
            flags |= CREATE_SUSPENDED
        return {"creationflags": flags}
    return {"start_new_session": True, "preexec_fn": job_nofile(preexec)}


def set_low_priority():
    """当前进程降优先级（slot_main 纯 CPU 单元用）：POSIX 走 os.nice，Windows 走 SetPriorityClass(BELOW_NORMAL)。"""
    if is_windows():
        k32 = _win_dll("kernel32")
        if k32 is not None:
            try:
                h = k32.GetCurrentProcess()
                k32.SetPriorityClass(ctypes.c_void_p(h), BELOW_NORMAL_PRIORITY_CLASS)
            except OSError:
                pass
        return
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass


def reap_children(procs_map=None):
    """回收已退出的子进程避免僵尸或句柄泄漏（跨平台唯一实现）。"""
    if not is_windows():
        if hasattr(os, "waitpid") and hasattr(os, "WNOHANG"):
            try:
                while True:
                    pid, status = os.waitpid(-1, os.WNOHANG)
                    if not pid:
                        break
                    proc = procs_map.pop(pid, None) if procs_map else None
                    if proc is not None:
                        proc.returncode = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
            except ChildProcessError:
                pass
        return
    if isinstance(procs_map, dict):
        for pid in list(procs_map):
            pr = procs_map.get(pid)
            if pr is None or pr.poll() is not None:
                procs_map.pop(pid, None)


# 探针共享段开始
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


def released_marks(versions, entries):
    """仅回收本目录旧批次的凭据，复用清单操作已有的目录枚举。"""
    prefix = RELEASE_PREFIX + versions["state_id"] + "-"
    old = []
    for name in entries:
        if name.startswith(prefix):
            m = re.fullmatch(r"([1-9][0-9]*)-[0-9a-f]{64}", name[len(prefix):])
            if m and int(m.group(1)) <= versions["seq"]:
                old.append(name)
    return old


def inject_py_path(env, *, cwd=None):
    """Windows 下若 env 指定了指向存在 `python.exe` 的 `PY`，自动将其所在目录及同级存在的
    `Scripts`、`Library\\bin` 去重前置注入任务进程 `Path`（兼容 conda / venv / uv，零额外配置）。
    非 Windows 环境原样返回，不影响 POSIX 路径。"""
    if not is_windows() or not isinstance(env, dict):
        return env
    py_val = (_env_get(env, "PY", case_insensitive=True) or "").strip()
    if not py_val:
        return env
    py_path = py_val
    if not _P.is_abs_path(py_path):
        base = cwd or _env_get(env, "QUEUE_ROOT", case_insensitive=True)
        if base:
            py_path = os.path.join(base, py_path)
    tail = re.split(r"[\\/]", py_path)[-1].lower()
    if tail != "python.exe" or not os.path.isfile(py_path):
        return env
    py_dir = os.path.dirname(py_path)
    if not py_dir:
        return env
    cands = [
        py_dir,
        os.path.join(py_dir, "Scripts"),
        os.path.join(py_dir, "Library", "bin"),
    ]
    prepend = [d for d in cands if os.path.isdir(d)]
    if not prepend:
        return env
    out = merge_env(env, case_insensitive=True)
    km = {k.lower(): k for k in out}
    old_key = km.get("path")
    old_val = out.get(old_key, "") if old_key is not None else ""
    parts, seen = [], set()
    for d in prepend:
        dk = _P.path_key(d, casefold=True)
        if dk and dk not in seen:
            seen.add(dk)
            parts.append(d)
    for item in old_val.split(";"):
        raw_item = item.strip()
        if not raw_item:
            continue
        ik = _P.path_key(raw_item.strip('"'), casefold=True)
        if ik and ik in seen:
            continue
        if ik:
            seen.add(ik)
        parts.append(raw_item)
    target_key = old_key if old_key is not None else "Path"
    out[target_key] = ";".join(parts)
    return out


def win_shell_kind(shell=None):
    """Windows 队列命令执行器选择（"powershell" | "cmd"）：
    优先参数 shell，其次 LABMON_WIN_SHELL；缺省优先 PowerShell（pwsh / powershell.exe），不可用回退 cmd。"""
    pref = (shell or os.environ.get("LABMON_WIN_SHELL") or "").strip().lower()
    if pref in ("cmd", "cmd.exe"):
        return "cmd"
    if pref in ("powershell", "pwsh", "ps"):
        return "powershell"
    if shutil.which("pwsh") or shutil.which("powershell") or shutil.which("powershell.exe"):
        return "powershell"
    return "powershell" if os.environ.get("LABMON_OS", "").lower() == "windows" else "cmd"


def _ps_single_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def cleanup_job_files(paths):
    """安全删除任务启动前生成的临时脚本文件；容忍文件已被脚本自删或不存在。"""
    for p in paths or ():
        if not p:
            continue
        try:
            os.unlink(p)
        except OSError:
            pass


def build_job_command(name, cmd, env_file, rcf, *, env=None, guest_adj=None, nice_inc=0, shell=None, cleanup=None, managed_env=None):
    """构造启动清单任务的 (argv, env, use_nice_cmd)（跨平台唯一实现）：
    - POSIX：保持既有 `bash -c` + `labmon-job:<name>` 作 $0 + source `.env` + 恢复受管只读变量 + 写 `.rc`；
    - Windows：纯 Python 加载 `.env` 合并入 env（覆写默认线程变量后重确立受管只读变量），默认用 PowerShell 临时 `.ps1` 文件
      （UTF-8 with BOM，避免 CreateProcess 32KB 命令行上限与 PS 5.1 中文乱码；finally 自动清理；
      也可经 `cleanup` 列表带出临时脚本路径供 Popen 失败时清理）或 cmd 执行命令并写 `.rc`，
      且进程命令行显式携带 `labmon-job:<name>` 标识，供 `alive_job` / 重启接管识别。"""
    job_env = dict(env) if env is not None else dict(os.environ)
    safe_name = re.sub(r"[\r\n]+", " ", str(name or ""))
    # 受管只读任务/硬件变量：加载 .env 前供其展开引用，加载 .env 后立即重确立防被用户 .env 覆盖（#1171）
    mkeys = tuple(k for k in (managed_env or _P.TASK_ENV_KEYS) if k in job_env)
    if not is_windows():
        use_nice_cmd = bool(nice_inc and shutil.which("nice"))
        save_s = "".join("_lm_m_%d=\"$%s\"; " % (i, k) for i, k in enumerate(mkeys))
        rest_s = ("; export " + " ".join("%s=\"$_lm_m_%d\"" % (k, i) for i, k in enumerate(mkeys))) if mkeys else ""
        src_s = save_s + 'set -a; [ -n "$1" ] && . "$1"; set +a' + rest_s
        body = ('( nice -n %d bash -c \'%s; eval "$2"\' "$0" "$1" "$2" )' % (nice_inc, src_s)) \
            if use_nice_cmd else (src_s + '; ( eval "$2" )')
        script = ("echo %d > /proc/self/oom_score_adj 2>/dev/null; " % guest_adj if guest_adj is not None else "") \
            + body + '; echo $? > "$3"'
        args = ["bash", "-c", script, "labmon-job:" + safe_name, env_file or "", cmd, rcf]
        return args, job_env, use_nice_cmd
    managed_vals = {k: job_env[k] for k in mkeys}
    job_env = merge_env(job_env, case_insensitive=True)
    if env_file:
        try:
            with open(env_file, encoding="utf-8", errors="replace") as f:
                job_env = parse_dotenv(f.read(), job_env, case_insensitive=True)
        except OSError:
            pass
    # 加载 .env 后仍须保留 accel_env 显式清掉的变量状态。
    if "LABMON_ACCEL" in managed_vals:
        removed = set(_P.ACCEL_ENV_KEYS).difference(managed_vals)
        job_env = {k: v for k, v in job_env.items() if k.upper() not in removed}
    for mk, mv in managed_vals.items():
        _env_set(job_env, mk, mv, case_insensitive=True)
    job_env = inject_py_path(job_env)
    kind = win_shell_kind(shell)
    if kind == "cmd":
        exe = shutil.which("cmd.exe") or os.environ.get("COMSPEC") or "cmd.exe"
        exe_q = str(exe).replace('"', '""')
        rc_q = str(rcf).replace('"', '""')
        # cmd.exe 不认 `#` 注释且 `rem` 会吞掉整行后续 `&`，先剥离行尾 `#` 资源提示；
        # 通过环境变量 LABMON_CMD + 独立子 cmd.exe（/d /s /c "!LABMON_CMD!"）隔离用户命令，
        # 确保命令内 `exit` / `exit /b` 仅退出子进程，外层稳定捕获 !ERRORLEVEL! 并写入 .rc。
        cmd_body = _P.job_body(str(cmd or "")).strip()
        _env_set(job_env, "LABMON_CMD", cmd_body, case_insensitive=True)
        job_tag = safe_name.replace('"', "")
        line = '(set "LABMON_JOB=labmon-job:%s") & ("%s" /d /s /c "!LABMON_CMD!") & (>"%s" echo !ERRORLEVEL!) & exit /b !ERRORLEVEL!' % (
            job_tag, exe_q, rc_q
        )
        return [exe, "/v:on", "/d", "/c", line], job_env, False
    exe = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    rc_ps = _ps_single_quote(rcf)
    exe_ps = _ps_single_quote(exe)
    # 独立子 PowerShell 执行落盘临时 .ps1 脚本（UTF-8 with BOM）：
    # 1) 彻底绕开 CreateProcessW 32,767 字符命令行上限，避免长命令触发 WinError 206；
    # 2) UTF-8 with BOM（utf-8-sig）确保 Windows PowerShell 5.1 正确解码中文而不按 GBK 误读；
    # 3) 用户命令内执行 `exit 0` / `exit N` 仅退出内层子进程，绝不跳过外层写 `.rc`；
    # 4) 命令与闭合花括号分置独立行，行尾 `# gpus=0 cpus=2` 资源提示不会注释掉 `}`；
    # 5) 外层命令行显式带 `labmon-job:<name>` 供 alive_job / 重启接管识别，finally 中自删临时脚本；
    # 6) 外层与内层统一关闭进度流并设无 BOM UTF-8 输出编码，避免日志开头被 `#< CLIXML` 刷屏及中文 GBK 乱码。
    ps_utf8_head = (
        "$ProgressPreference = 'SilentlyContinue'\n"
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"
        "$OutputEncoding = [Console]::OutputEncoding\n"
    )
    inner_ps = (
        ps_utf8_head
        + "$ErrorActionPreference = 'Continue'\n"
        "$global:LASTEXITCODE = 0\n"
        "try {\n"
        "  & {\n"
        "%s\n"
        "  }\n"
        "  $__ok = $?\n"
        "  $__lec = $LASTEXITCODE\n"
        "  if ($null -ne $__lec -and $__lec -ne 0) { exit [int]$__lec }\n"
        "  if ($__ok) { exit 0 } else { exit 1 }\n"
        "} catch {\n"
        "  Write-Error $_\n"
        "  $__lec = $LASTEXITCODE\n"
        "  if ($null -ne $__lec -and $__lec -ne 0) { exit [int]$__lec }\n"
        "  exit 1\n"
        "}\n"
    ) % cmd
    rc_dir = os.path.dirname(str(rcf or ""))
    script_dir = rc_dir if rc_dir and os.path.isdir(rc_dir) else tempfile.gettempdir()
    tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", safe_name)[:48] or "job"
    tok = os.urandom(8).hex()
    inner_ps1 = os.path.join(script_dir, ".labmon-ps-%s-%s.inner.ps1" % (tag, tok))
    outer_ps1 = os.path.join(script_dir, ".labmon-ps-%s-%s.outer.ps1" % (tag, tok))
    outer_ps = (
        "# labmon-job:%s\n"
        "%s"
        "$__exe = %s\n"
        "$__inner = %s\n"
        "$__outer = %s\n"
        "$__rc = 1\n"
        "try {\n"
        "  & $__exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -File $__inner\n"
        "  $__ok = $?\n"
        "  $__lec = $LASTEXITCODE\n"
        "  $__rc = if ($null -ne $__lec) { [int]$__lec } elseif ($__ok) { 0 } else { 1 }\n"
        "  [System.IO.File]::WriteAllText(%s, \"$__rc`n\")\n"
        "} finally {\n"
        "  Remove-Item -LiteralPath $__inner, $__outer -Force -ErrorAction SilentlyContinue\n"
        "}\n"
        "exit $__rc\n"
    ) % (safe_name, ps_utf8_head, exe_ps, _ps_single_quote(inner_ps1), _ps_single_quote(outer_ps1), rc_ps)
    written = []
    try:
        with open(inner_ps1, "wb") as f:
            f.write(inner_ps.encode("utf-8-sig"))
        written.append(inner_ps1)
        with open(outer_ps1, "wb") as f:
            f.write(outer_ps.encode("utf-8-sig"))
        written.append(outer_ps1)
    except BaseException:
        cleanup_job_files(written)
        raise
    if cleanup is not None:
        cleanup.extend(written)
    args = [
        exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-OutputFormat", "Text", "-File", outer_ps1, "labmon-job:" + safe_name,
    ]
    return args, job_env, False


# ---------- Windows 重解析点判定与安全写停止请求文件 ----------
def is_reparse_point(path=None, st=None, k32=None):
    """判定路径是否为符号链接或 Windows 重解析点（NTFS junction / 挂载点，唯一实现）：
    - 优先读取已取得的 stat_result（零额外 syscall）：检查 S_ISLNK、st_file_attributes(0x0400) 与 st_reparse_tag；
    - 未传 st 时通过 os.lstat 检查；
    - 在 Windows 上若 stat_result 未携带 st_file_attributes（或测试注入 k32），回退 Win32 GetFileAttributesW。"""
    if st is None and path:
        try:
            st = os.lstat(path)
        except OSError:
            return False
    if st is not None:
        if stat.S_ISLNK(getattr(st, "st_mode", 0)):
            return True
        attrs = getattr(st, "st_file_attributes", None)
        if attrs is not None and (int(attrs) & FILE_ATTRIBUTE_REPARSE_POINT):
            return True
        if getattr(st, "st_reparse_tag", 0):
            return True
        if attrs is not None or not is_windows() or not path:
            return False
    elif not path:
        return False
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return False
    try:
        attrs = int(k32.GetFileAttributesW(str(path)))
        if attrs != -1 and attrs != 0xFFFFFFFF and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    except OSError:
        pass
    return False


def write_queue_stop_win(root, target, text):
    """Windows 安全写入清单停止请求文件（替代 POSIX O_DIRECTORY / O_NOFOLLOW / dir_fd）：
    逐级核验从 root 到 target 父目录之间无符号链接/重解析点，再写同目录临时文件后原子替换。"""
    base = os.path.realpath(root)
    parent, name = os.path.split(target)
    if not name or name in (".", ".."):
        raise ValueError("非法的停止请求文件名：%r" % (name,))
    if not _P.path_under(parent, base):
        raise ValueError("停止请求路径越出清单根目录")
    # 逐级校验目录链不包含符号链接或 NTFS junction/reparse point
    cur = base
    rel_parent = os.path.relpath(parent, base)
    if rel_parent not in ("", "."):
        for seg in _P.path_parts(rel_parent):
            if seg == "..":
                raise ValueError("停止请求路径不允许包含 ..")
            cur = os.path.join(cur, seg)
            if is_reparse_point(cur):
                raise OSError("拒绝沿符号链接/重解析点写入停止请求：%s" % cur)
    if os.path.lexists(target) and is_reparse_point(target):
        raise OSError("拒绝覆盖符号链接/重解析点：%s" % target)
    tmp = os.path.join(parent, ".labmon-stop-" + os.urandom(12).hex())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        atomic_replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------- Win32 资源与进程采集 ----------
def win_mem_info(k32=None):
    """Win32 GlobalMemoryStatusEx 读取主机物理内存 → host_info.mem 同口径字典；失败返回 None。"""
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return None
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(st)
    try:
        ok = k32.GlobalMemoryStatusEx(ctypes.byref(st))
    except OSError:
        return None
    if not ok or not st.ullTotalPhys:
        return None
    total = int(st.ullTotalPhys)
    avail = min(total, int(st.ullAvailPhys))
    used = max(0, total - avail)
    return {
        "limit": total / _P.GIB,
        "used": used / _P.GIB,
        "anon": used / _P.GIB,
        "src": "win32",
    }


def win_host_cpu_ticks(k32=None):
    """Win32 GetSystemTimes 全机非空闲累计 ticks（100Hz）：kernel 时间含 idle，故 busy = (kernel - idle) + user。"""
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return None
    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    try:
        ok = k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    except OSError:
        return None
    if not ok:
        return None
    busy_100ns = max(0, _ft_u64(kernel) - _ft_u64(idle)) + _ft_u64(user)
    return busy_100ns // 100000


def win_boot_time(now=None, k32=None):
    """Win32 GetTickCount64 计算主机开机时刻（epoch 秒）；失败返回 None。"""
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return None
    try:
        fn = k32.GetTickCount64
        try:
            fn.restype = ctypes.c_uint64
        except AttributeError:
            pass
        ms = int(fn())
    except (AttributeError, OSError, ValueError):
        return None
    if ms < 0:
        return None
    t = time.time() if now is None else float(now)
    return t - ms / 1000.0


def _win_proc_times(k32, h):
    """同一次查询返回创建时刻与累计 CPU 时间，单位均为 100 纳秒。"""
    ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if not k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
        return None, 0
    return _ft_u64(ct) or None, _ft_u64(kt) + _ft_u64(ut)


def win_proc_start_ft(pid, k32=None):
    """返回进程创建时刻的原始 FILETIME，读不到返回 None。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return None
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        return _win_proc_times(k32, h)[0]
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def win_proc_start(pid, k32=None):
    """返回整型 epoch 秒，读不到返回 None。"""
    v = win_proc_start_ft(pid, k32)
    if v is None or v <= _FILETIME_EPOCH_DIFF:
        return None
    return (v - _FILETIME_EPOCH_DIFF) // 10000000


def _win_proc_metrics(pid, k32, psapi):
    """查询单个 Windows 进程的 (ticks_100hz, rss_bytes, start_ft_u64)。权限不足或已退出返回 (0, 0, None)。"""
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return 0, 0, None
    ticks, rss, start_u64 = 0, 0, None
    try:
        start_u64, cpu = _win_proc_times(k32, h)
        ticks = cpu // 100000
        mem_fn = getattr(k32, "K32GetProcessMemoryInfo", None) or (getattr(psapi, "GetProcessMemoryInfo", None) if psapi is not None else None)
        if mem_fn is not None:
            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            if mem_fn(ctypes.c_void_p(h), ctypes.byref(pmc), pmc.cb):
                rss = max(0, int(pmc.WorkingSetSize))
    except OSError:
        pass
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))
    return ticks, rss, start_u64


def win_proc_tree(k32=None):
    """轻量快照，按 PID 返回 (父 PID, 原始可执行文件名)，不打开各进程。"""
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return {}
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return {}
    out = {}
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
        while ok:
            pid = int(pe.th32ProcessID)
            if pid > 0:
                ppid = int(pe.th32ParentProcessID)
                comm = str(pe.szExeFile or "")
                out[pid] = (ppid, comm)
            ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
    finally:
        k32.CloseHandle(ctypes.c_void_p(snap))
    return out


def win_scan_procs(k32=None, psapi=None):
    """Win32 CreateToolhelp32Snapshot + GetProcessTimes + GetProcessMemoryInfo 采集全机进程表，
    返回与 measure.scan_procs 同形字典：{pid: {comm, state, ppid, pgid, sid, ticks, hpid, rss, start}}。"""
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return {}
    if psapi is None:
        psapi = _win_dll("psapi")
    out = {}
    for pid, (ppid, comm) in win_proc_tree(k32).items():
        ticks, rss, start_u64 = _win_proc_metrics(pid, k32, psapi)
        out[pid] = {
            "comm": comm, "state": "R", "ppid": ppid, "pgid": pid, "sid": None,
            "ticks": ticks, "hpid": pid, "rss": rss, "start": start_u64,
        }
    return out


def win_cmdline(pid, k32=None, ntdll=None):
    """读取 Windows 进程完整命令行（零子进程）：
    - 优先 NtQueryInformationProcess + ReadProcessMemory 读目标 PEB ProcessParameters->CommandLine；
    - 权限不足或跨位宽时回退 QueryFullProcessImageNameW（返回可执行路径）；
    - 进程不存在或已退出返回 None。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    k32 = _win_dll("kernel32") if k32 is None else k32
    if k32 is None:
        return None
    if ntdll is None:
        ntdll = _win_dll("ntdll")
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if h:
        try:
            code = ctypes.c_uint32(0)
            if k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)) and int(code.value) != STILL_ACTIVE:
                return None
            if ntdll is not None and hasattr(ntdll, "NtQueryInformationProcess"):
                pbi = PROCESS_BASIC_INFORMATION()
                ret_len = ctypes.c_uint32(0)
                status = ntdll.NtQueryInformationProcess(
                    ctypes.c_void_p(h), 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)
                )
                if status == 0 and pbi.PebBaseAddress:
                    ptr_sz = ctypes.sizeof(ctypes.c_void_p)
                    off_params = 0x20 if ptr_sz == 8 else 0x10
                    off_cmd = 0x70 if ptr_sz == 8 else 0x40
                    params_ptr = ctypes.c_void_p(0)
                    nread = ctypes.c_size_t(0)
                    if k32.ReadProcessMemory(
                        ctypes.c_void_p(h), ctypes.c_void_p(pbi.PebBaseAddress + off_params),
                        ctypes.byref(params_ptr), ptr_sz, ctypes.byref(nread)
                    ) and params_ptr.value:
                        us = UNICODE_STRING()
                        if k32.ReadProcessMemory(
                            ctypes.c_void_p(h), ctypes.c_void_p(params_ptr.value + off_cmd),
                            ctypes.byref(us), ctypes.sizeof(us), ctypes.byref(nread)
                        ) and us.Length > 0 and us.Buffer:
                            nchars = min(int(us.Length) // 2, 32768)
                            buf = (ctypes.c_wchar * nchars)()
                            if k32.ReadProcessMemory(
                                ctypes.c_void_p(h), ctypes.c_void_p(us.Buffer),
                                buf, nchars * 2, ctypes.byref(nread)
                            ):
                                return "".join(buf).rstrip("\x00")
        except OSError:
            pass
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    # 权限不足时退回 PROCESS_QUERY_LIMITED_INFORMATION + QueryFullProcessImageNameW
    h2 = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h2:
        return None
    try:
        code = ctypes.c_uint32(0)
        if k32.GetExitCodeProcess(ctypes.c_void_p(h2), ctypes.byref(code)) and int(code.value) != STILL_ACTIVE:
            return None
        buf_len = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h2), 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return None
    except OSError:
        return None
    finally:
        k32.CloseHandle(ctypes.c_void_p(h2))
