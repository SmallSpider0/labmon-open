"""看板与 worker 共用的纯常量与纯函数（只用 Python 3.8 标准库，不 import 本包其余模块）。

随 labmon/worker/ 一起单连接打包发到服务器，看板侧直接 `from .worker.pure import ...` 复用，
消除“worker 不 import 本包，各一份、口径相同”的重复实现。
"""
import datetime
from functools import lru_cache
import hashlib
import heapq
import json
import math
import ntpath
import os
import posixpath
import re
import shlex
import time

COLD_BUCKET = 3  # 分龄中超过 90 天的首档
PUBLIC_RES_DIRS = ("envs", "datasets", "weights")


def public_refs(job, root=""):
    """仅保留显式公共路径的前两段。命令与依赖原文不写入用量历史。"""
    prefixes = [r"\$LABMON_(?:PUBLIC|SHARED)", r"\$\{LABMON_(?:PUBLIC|SHARED)\}"]
    if root and root.rstrip("/"):
        prefixes.append(re.escape(root.rstrip("/")))
    pat = re.compile(r"(?:^|[\s=,:\"'(<])(?:(?:" + "|".join(prefixes) + r")/)?("
                     + "|".join(PUBLIC_RES_DIRS) + r")/([^/\s,;\"'|&<>)]{1,255})(?=$|[/\s,;\"'|&<>)])")
    refs = set()
    for key in ("cmd", "line", "needs", "public", "public_refs"):
        value = job.get(key)
        for item in value if isinstance(value, (list, tuple)) else [value]:
            if isinstance(item, str):
                for cat, name in pat.findall(item):
                    if name not in (".", "..") and "\\" not in name:
                        refs.add(cat + "/" + name)
    return sorted(refs)[:64]


# ---------- 共用常量 ----------
TMP_STOP_GB = 20.0             # 临时盘接新停止线（GiB，0 关闭字节检查）
GIB = 2 ** 30                  # 容量单位（字节 → GiB）
DUR_MARGIN = 1.2         # 回填与截止前（续租、约定归还）的准入：预计时长再乘这么多（估时偏一点是常事，跑不完这一格就白跑）；截止另与同类最长的一次取大（with_cut）
CONC_MAX = 12           # 按同卡并行数挑同类记录（duration 的 k）时封顶到这么多（推演里查表、缓存用）
STALE_S = 180                  # status.json 这么久没更新（按里面的 t）就算那台 worker 不在
DEP_STALE_S = 86400            # 别的主机 worker 不在（状态没更新、也没 worker stop）这么久以内，它清单里没跑完的照样算还会跑：续租、重启时等它的不误报找不到
DEPS_BOARD_STALE_S = 900       # 看板中转依赖状态 deps_board.json 超过 15 分钟未刷新即判陈旧（fail-closed 不放行跨主机依赖，#731）
DEPS_BOARD_REFRESH_S = 300     # 看板对非空 deps_board.json 的保活刷新周期（5 分钟，随既有轮询顺带刷新、零额外连接，#731）
DEPS_BOARD_MAX = 2000          # 单台主机 deps_board.json 最大任务条目数（优先保留全部 pending 与本机显式依赖，#731）
DEPS_BOARD_ST_ENCODE = {"done": "d", "failed": "f", "pending": "p"}
DEPS_BOARD_ST_DECODE = {k: st for st, s in DEPS_BOARD_ST_ENCODE.items() for k in (s, st)}
DEAD_DEPS = ("cycle", "failed", "missing")  # 不可自愈依赖种类（唯一权威定义，严重度由高到低：cycle > failed > missing，#869）
IDLE_REG_S = 2 * 86400         # 跑空的登记满这么久自动休眠（只看清单 file_sig，不再读状态目录与 .env；#164）
POOL = "pool"                  # 算力池的保留主机 id：默认池的共享清单登记在 hosts/pool/shared/
POOL_PREFIX = "pool:"          # 命名共有池的伪主机 id 前缀：pool:<id> 对应 hosts/pool:<id>/queues/
POOL_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
DOMAIN = "domain"              # 域的伪主机 id，也是认领来源 id（#671 B4）：不在算力池里、同一共享盘（worker_home）上多台一起跑的项目把清单登记在
                               # hosts/domain/shared/（每个 worker_home 一份），这个项目能用的主机（可用算力里的自用主机、借给它的主机）逐行认领；
                               # 与池的共享清单同一套协议（认领、收尾、积压推演），只是认领者按项目定（pool.claim_sources）。池 id 与主机 id 不许叫这个名字
SHARED_SUB = "shared"          # 共享队列（#581）：池开了共享模式后清单登记在 hosts/<池伪主机 id>/shared/，池内各台逐行认领；
                               # 旧代码只扫 hosts/*/queues/，看不到这个目录（协议边界：旧 worker 与旧 pool.tick 不会把它当普通队列放行或整条搬）
VERIFY_EXT = ".verify"         # 共享行待核验标记（#581）：接管时进程已不在、没有本次退出码，不自动重跑，等项目方 labmon queue retry
_ATTEMPT_RE = re.compile(r"^a(\d{1,9})$")


def pool_host_id(pid):
    """共有池 id → 伪主机 id（唯一实现）：默认池 "pool" → "pool"，命名池 "a100" → "pool:a100"。"""
    pid = str(pid or "").strip()
    if not POOL_ID_RE.fullmatch(pid):
        raise ValueError("算力池 id 不合法：%r（需字母开头，含字母/数字/_/-，最多 32 位）" % (pid,))
    return POOL if pid == POOL else POOL_PREFIX + pid


def is_pool_id(hid):
    """主机 id 是否为共有池伪主机 id（"pool" 或合法的 "pool:<id>"，唯一实现）。"""
    if not isinstance(hid, str):
        return False
    if hid == POOL:
        return True
    return hid.startswith(POOL_PREFIX) and bool(POOL_ID_RE.fullmatch(hid[len(POOL_PREFIX):]))


def pool_id_of(hid):
    """伪主机 id → 共有池 id（唯一实现）："pool" → "pool"，"pool:a100" → "a100"，非池返回 None。"""
    if not is_pool_id(hid):
        return None
    return POOL if hid == POOL else hid[len(POOL_PREFIX):]


def is_shared_host(hid):
    """主机 id 是不是共享清单的登记入口（唯一实现，#671 B4）：算力池伪主机（is_pool_id）或域 DOMAIN。登记在它下面的清单只进 hosts/<入口>/shared，
    由几台逐行认领；worker add/rm、看板的登记视图、共享车道、queue 各命令都按它分“共享清单”与“登记在某一台”。"""
    return hid == DOMAIN or is_pool_id(hid)


def is_source(sid):
    """认领来源 id 合不合法（sched.json 的 claim[].pool、状态 shared_pools、行的 shared）：池 id（POOL_ID_RE）或域 DOMAIN（#671 B4）。"""
    return isinstance(sid, str) and (sid == DOMAIN or bool(POOL_ID_RE.fullmatch(sid)))


def source_host(sid):
    """认领来源 id → 登记入口（伪主机 id）：域是 DOMAIN 本身，池走 pool_host_id（唯一实现，#671 B4）。"""
    return DOMAIN if sid == DOMAIN else pool_host_id(sid)


def source_of(hid):
    """登记入口（伪主机 id）→ 认领来源 id：域是 DOMAIN，池走 pool_id_of；都不是为 None（唯一实现，#671 B4）。"""
    return DOMAIN if hid == DOMAIN else pool_id_of(hid)


def shared_key(phid):
    """共享清单入口（池伪主机 id 或域 DOMAIN）→ 它的共享登记目录（hosts/<phid>/shared）在各主机登记目录表（worker reg_dirs、看板 regs）里的键：
    "pool:a100/shared"、"domain/shared"（唯一实现，#581、#671 B4）。"""
    if not is_shared_host(phid):
        raise ValueError("不是共享清单入口：%r" % (phid,))
    return "%s/%s" % (phid, SHARED_SUB)


PER_HOST_CAP = "per_host1"
PER_HOST_UPGRADE = "请先升级全部候选执行端的 worker，确认均支持 per_host1"
SCRATCH_CAP = "scratch1"
SCRATCH_INVALID = "scratch= 只能写一次，值须为非负整数或小数（GiB）"
SCRATCH_UPGRADE = "请先将所有执行主机的 worker 升级到支持 scratch= 的版本并等待状态同步"
JOB_LIMIT_CAP = "joblimit1"
JOB_GUARD_CAP = "jobguard1"
MIGRATE_CAP = "jobmigrate1"
FROZEN_LIMITS = ("timeout_min", "pool_max_job_min")
RUNTIME_FIELDS = ("fail_reason", "timeout_kind", "equiv_run_min", "equiv_run_s", "mono_elapsed",
                  "overrun_triggered", "overrun_at", "migration", "cmd_sig", *FROZEN_LIMITS)
CANARY_WAIT = "job_canary_wait"
MIN_RECOVER_MIN = 2.0
TRIAL_HOURS = (6, 12, 24, 48)
TRIAL_WINDOW_S = TRIAL_HOURS[-1] * 3600
TRIAL_GUIDE = ("超时任务全部结束后，试跑资格自动恢复。首次等 %d 小时，多次违规最长 %d 小时。"
               "在无上限长时池跑通一次，等效不超限即可验证同类。长短池每跑通一条等效 ≥%g 分钟且不超限的任务，抵一笔。"
               "不必改名、换项目或压低 est_min。请输出 PROGRESS k/N。" %
               (TRIAL_HOURS[0], TRIAL_HOURS[-1], MIN_RECOVER_MIN))
MAINTENANCE_WHY = "维护重排，试跑收紧。联合清单暂不回原限时池，无需重提。" + TRIAL_GUIDE
TRIAL_WHY = "本项目账号因超时或维护重排，短时池暂缓新任务试跑。" + TRIAL_GUIDE
OVERRUN_WHY = "同类实跑或外推超限，短时池已跳过，其他合规池可接手。" + TRIAL_GUIDE


HIST_N = 5
JOB_LIMIT_CODES = ("job_time_unknown", "job_too_long")
_JOB_HISTORY = "同项目同基础名、同 tag 或同用户同脚本的近期成功实测时长或超限记录"
_JOB_LIMIT_HINT = ("单格准入取声明的 est_min 与%s的最大值。运行中达到上限时继续运行，本池拦截后续同类。"
                   "禁止调低 est_min、改名、换 tag 或假拆段绕限。"
                   "超限请拆短任务或改投其他授权池。确属不可拆分的长单步，请联系管理员。" % _JOB_HISTORY)
JOB_LIMIT_REJECTION = ("任务没有同时满足硬件与单格时长上限的主机，整批未提交。"
                       "缺少时长依据请填写 est_min。" + _JOB_LIMIT_HINT)
JOINT_CAP = "joint1"
FAIR_SCOPE_CAP = "fair_scope1"
JOINT_STATE = ".joint-id"
LEASE_FILE = "labmon_server.json"
JOINT_KEY = shared_key(DOMAIN) + "/joint-v1"


def joint_capable(caps):
    return isinstance(caps, (list, tuple, set, frozenset)) and JOINT_CAP in caps


def joint_dir(home):
    return os.path.join(home, "hosts", JOINT_KEY)


def read_reg(path):
    with open(path, encoding="utf-8") as fh:
        reg = json.load(fh)
    if not isinstance(reg, dict):
        raise TypeError("登记文件不是 JSON 对象")
    return reg


def lease_snapshot(home):
    path = os.path.join(home, LEASE_FILE)
    lease = read_reg(path)
    os.utime(path + ".lock", None)
    now = int(os.stat(path + ".lock").st_mtime)
    if not (isinstance(lease["holder"], str) and all(_fin(v) for v in (lease["renew"], lease["ttl"]))
            and 0 <= now - lease["renew"] < lease["ttl"]):
        raise ValueError("主租约无效")
    return lease["holder"], now


def joint_snapshot(home):
    """认领和重跑均按共享盘锁文件时钟核租约。"""
    auth = read_reg(os.path.join(joint_dir(home), "authority"))
    holder, now = lease_snapshot(home)
    if not (_fin(auth["until"]) and auth["revision"]):
        raise ValueError("联合授权无效")
    return auth, holder, now


def joint_pools(pools):
    """只接收已展开的池名。空集和单池只允许作为撤权后的计算结果。"""
    if not isinstance(pools, list) or any(not isinstance(p, str) or not POOL_ID_RE.fullmatch(p)
                                          or p == DOMAIN for p in pools):
        raise ValueError("联合范围必须是合法的算力池列表")
    ids = sorted(set(pools))
    if len(ids) < 2:
        raise ValueError("联合登记至少需要两个不同的算力池")
    return ids


def joint_meta(raw):
    """联合登记的不可变上界与登记代次。未知版本绝不按普通域解释。"""
    if (not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1
            or not isinstance(raw.get("id"), str) or not re.fullmatch("[0-9a-f]{32}", raw["id"])):
        raise ValueError("联合登记版本或代次无效")
    return {"version": 1, "id": raw["id"], "pools": joint_pools(raw.get("pools"))}


def shared_host_of(key):
    """登记目录表的键是共享登记目录（shared_key 的写法）时返回入口（池伪主机 id 或 DOMAIN），否则 None（#581、#671 B4）。"""
    if key == JOINT_KEY:
        return DOMAIN
    if not isinstance(key, str) or not key.endswith("/" + SHARED_SUB):
        return None
    base = key[:-len(SHARED_SUB) - 1]
    return base if is_shared_host(base) else None


def fair_token(job):
    """普通清单启动握手复用 current 尾列，联合清单沿用原九列。"""
    if "fair_charge" not in job:
        return ""
    return " f:%s:%d:%s:%s:%s" % (job.get("pool") or "", job["fair_charge"], job.get("fair_owner") or "",
                                  job.get("fair_epoch") or "", job.get("fair_id") or "")


def current_fair(fields):
    for tok in fields[6:]:
        if tok.startswith("f:"):
            parts = tok.split(":")
            if len(parts) == 6 and parts[2] in ("0", "1"):
                return dict(pool=parts[1] or None, fair_charge=parts[2] == "1", fair_owner=parts[3] or None,
                            fair_epoch=parts[4] or None, **({"fair_id": parts[5]} if parts[5] else {}))
    return {}


def pending_start(fields):
    """只有接管方标过的联合 PID 0 行才可人工收回。"""
    return len(fields) == 10 and fields[1] == "0" and fields[-1] == "pending"


def valid_exit(rc):
    """空文件或写到一半的退出码不能证明本次进程已结束。"""
    return bool(rc and re.fullmatch(r"-?[0-9]+", rc))


def attempt_tok(n):
    """current 一行第 6 段：共享认领是这一行的第几次（attempt），写成 a<N>（#581）；普通清单不写这一段。"""
    return "a%d" % int(n)


def parse_attempt(tok):
    """状态目录 current 一行的第 6 段 a<N> → 共享认领是这一行的第几次（attempt）；没写（普通清单、旧版写的）或写坏了为 None（#581）。"""
    m = _ATTEMPT_RE.match(tok or "")
    return int(m.group(1)) if m else None


# 占位任务（清单里插的“等条件再放行”的 hold / pause）：按词认，不占卡、不独占、不进估时比值与等待统计
HOLD_RE = re.compile(r"(?i)(?:^|[_.\-\d])(?:hold|pause)(?:$|[_.\-\d])")

# 名字前缀（第一个 _ 或 - 及之前）：看板自动归组（config.AUTO_GROUP_RE）与 worker 借同前缀估时比值同一条正则
GROUP_RE = re.compile(r"([^_-]+)[_-]")

# 剩余时长说不准时（超了预计；看板还有进度刚开始、没估时或已超估时）按已跑的这么多比例估、至少这么多秒
OVER_FRAC, OVER_MIN_S = 0.2, 600

# 只看 shell 与 python 跑的脚本（script_arg 与看门狗、组内保活归类共用）
INTERP = re.compile(r"^(?:ba|da|z|k)?sh$|^python[\d.]*$")

# WSL2 Windows 9p 挂载盘路径（/mnt/c、/mnt/d 等单字母盘符，不含 /mnt/data 等正常 Linux 数据盘；#114）
WSL_MNT_RE = re.compile(r"^/mnt/[a-zA-Z](?:/|$)")


def is_wsl_mnt(path):
    """路径是否落在 WSL2 的 Windows 9p 挂载盘（/mnt/[a-z]/）下（唯一实现，worker 与看板共用，#114）。"""
    s = str(path or "").strip()
    if not s or not s.startswith("/"):
        return False
    return bool(WSL_MNT_RE.match(posixpath.normpath(s)))


def wsl_mnt_warn(path, host=None):
    """WSL2 工作目录落在 Windows 9p 挂载盘时的性能风险提示（不硬阻断；不命中返回 None）。"""
    if not is_wsl_mnt(path):
        return None
    who = ("主机 %s 的 " % host) if host else ""
    return ("%sdata_root（%s）位于 Windows 9p 挂载盘（/mnt/[a-z]/），I/O 极慢且文件锁语义不完整；"
            "强烈建议改配到 WSL2 Linux ext4 目录（如 ~/.local/share/labmon/work）" % (who, path))


USER_PREFIX_PLACEHOLDERS = ("{user}", "{user_lower}", "{person}", "{disk_dir}")


def _match_user_prefix_tmpl(rt, tmpl):
    """判定已规整路径 rt 是否落在用户目录围栏模板 tmpl 下（支持 {user}/{user_lower}/{person}/{disk_dir} 占位符或无占位符父目录）。"""
    nt = norm_path(tmpl)
    has_ph = any(ph in nt for ph in USER_PREFIX_PLACEHOLDERS)
    if not has_ph:
        return path_key(rt) != path_key(nt) and path_under(rt, nt)
    t_segs = path_parts(nt)
    r_segs = path_parts(rt)
    if not t_segs or len(r_segs) < len(t_segs):
        return False
    win = bool(WIN_DRIVE_RE.match(rt) or WIN_DRIVE_RE.match(nt))
    for i, ts in enumerate(t_segs):
        rs = r_segs[i]
        if any(ph in ts for ph in USER_PREFIX_PLACEHOLDERS):
            pat = re.escape(ts)
            for ph in USER_PREFIX_PLACEHOLDERS:
                pat = pat.replace(re.escape(ph), ".+")
            flags = re.I if win else 0
            if not rs or not re.fullmatch(pat, rs, flags):
                return False
        else:
            if (rs.lower() != ts.lower()) if win else (rs != ts):
                return False
    return True


def realpath_user_prefix(tmpl):
    """将 user_root_prefix 的静态父目录部分做 realpath（防符号链接越界），保留占位符段原样（唯一实现）。"""
    if not isinstance(tmpl, str) or not tmpl.strip():
        return None
    raw = os.path.expanduser(tmpl.strip())
    nt = norm_path(raw)
    segs = path_parts(nt)
    if not segs:
        return None
    cut = len(segs)
    for i, s in enumerate(segs):
        if any(ph in s for ph in USER_PREFIX_PLACEHOLDERS):
            cut = i
            break
    if cut == 0:
        return None
    if WIN_DRIVE_RE.match(nt):
        static_base = segs[0] + "/" + "/".join(segs[1:cut])
    else:
        static_base = "/" + "/".join(segs[:cut])
    real_base = os.path.realpath(static_base)
    rest = segs[cut:]
    return list_path(real_base, "/".join(rest)) if rest else norm_path(real_base)


def project_fence_paths(prefix):
    """个人目录与 projects 本身不能通过符号链接改指他人，挂载点以上仍允许系统链接。"""
    base = norm_path(prefix)
    yield base
    if base.endswith("/projects"):
        parent = posixpath.dirname(base)
        yield parent
        if posixpath.dirname(parent).endswith("/users"):
            yield posixpath.dirname(parent)


def user_fence_inside(root, user_fence, require_child=False):
    """远端真实路径校验：目标目录经 realpath 解析符号链接后是否位于当前用户的受控前缀 user_fence 内（唯一实现）。"""
    if not isinstance(user_fence, str) or not user_fence.strip():
        return True
    prefix = os.path.expanduser(user_fence.strip())
    if any(os.path.islink(p) for p in project_fence_paths(prefix)):
        return False
    rf = os.path.realpath(prefix)
    target = os.path.realpath(os.path.expanduser(root))
    try:
        return os.path.commonpath((rf, target)) == rf and (not require_child or target != rf)
    except ValueError:
        return False


def standalone_root_hint(data_root):
    """看板和远端共用的独立机项目目录提示。"""
    return ("独立主机请在 %s/users/<账号>/projects/<项目>/ 或已配置的个人目录下运行。"
            "仅个人机主可开启 allow_outside_root 原地运行。" % norm_path(data_root).rstrip("/"))


def standalone_root_inside(root, data_root, user_root_prefix=None, *, resolve=False):
    """判定目录 root 是否位于独立主机合法项目边界内（个人项目目录、已登记的旧 projects 目录或显式 user_root_prefix）。
    resolve=True 时对目标与基目录均做 os.path.realpath(expanduser) 解析以防符号链接越界。"""
    if resolve:
        dr_exp = os.path.expanduser(data_root)
        rt = norm_path(os.path.realpath(os.path.expanduser(root)))
        proj_base = norm_path(os.path.realpath(os.path.join(dr_exp, "projects")))
        users_base = norm_path(os.path.realpath(os.path.join(dr_exp, "users")))
        urp_eff = realpath_user_prefix(user_root_prefix) if (isinstance(user_root_prefix, str) and user_root_prefix.strip()) else None
    else:
        dr = norm_path(data_root)
        rt = norm_path(root)
        proj_base = list_path(dr, "projects")
        users_base = list_path(dr, "users")
        urp_raw = user_root_prefix.strip() if isinstance(user_root_prefix, str) and user_root_prefix.strip() else None
        urp_eff = urp_raw if (urp_raw and not urp_raw.startswith("~")) else None
    if path_key(rt) != path_key(proj_base) and path_under(rt, proj_base):
        return True
    if path_key(rt) != path_key(users_base) and path_under(rt, users_base):
        ub_pref = users_base if users_base.endswith("/") else users_base + "/"
        rel = rt[len(ub_pref):] if len(rt) > len(ub_pref) else ""
        segs = path_parts(rel)
        if len(segs) >= 3 and segs[1] == "projects":
            return True
    if urp_eff and _match_user_prefix_tmpl(rt, urp_eff):
        return True
    return False


def project_root(root, base, prefixes=(), *, shared=True):
    """从队列目录或清单路径提取项目根。只看路径段，不访问远端文件系统。"""
    if not path_under(root, base):
        return None
    path, top = norm_path(root), norm_path(base).rstrip("/")
    parts = path_parts(path[len(top) + 1:])
    if not parts:
        return None
    for tmpl in prefixes:
        tmpl = norm_path(tmpl)
        if not path_under(tmpl, base) or not _match_user_prefix_tmpl(path, tmpl):
            continue
        segs = path_parts(tmpl[len(top) + 1:])
        has_user = any(ph in tmpl for ph in USER_PREFIX_PLACEHOLDERS)
        n = len(segs) + (0 if has_user else 1)
        if len(parts) <= n:
            return None
        if parts[n] == "projects" and not (has_user and segs[-1] == "projects"):
            n += 1
        end = n + 1
        break
    else:
        # 先认标准项目结构。没有 projects 段的旧清单只按明确标记收口。
        if "projects" in parts:
            i = parts.index("projects")
            if parts[0] == "users" and i < 2:
                return None
            end = i + 2
        else:
            end = next((i for i, s in enumerate(parts) if s in ("jobs", "monitor.toml")), len(parts) if shared else 1)
            if not end or (shared and end < (3 if parts[0] == "users" else 2)):
                return None
    if end > len(parts):
        return None
    sep = "\\" if "\\" in base and "/" not in base else "/"
    return base.rstrip("/\\") + sep + sep.join(parts[:end])


def standalone_project_root(root, data_root, user_root_prefix=None):
    """独立机的显式用户前缀在本机展开，旧式平铺目录仍按工作根下一级统计。"""
    prefix = norm_path(os.path.expanduser(user_root_prefix.strip())) if user_root_prefix else ""
    return project_root(root, data_root, (prefix,) if prefix else (), shared=False)


def external_run_dirs(data_root, project, root, jobs):
    """独立主机与临时 Agent 主机原地直跑外置运行目录（唯一实现，#422/#739）：
    返回 (<data_root>/runs/<project>/<slug>/state, <data_root>/runs/<project>/<slug>/logs, <slug>)，
    其中 slug = <stem>_<hash6>（按规整后的清单全路径取 6 位 sha1 摘要，避免同名清单撞目录且与 queue log 访问围栏 100% 一致）。"""
    j_str = str(jobs or "")
    stem_src = j_str[:-4] if j_str.lower().endswith(".txt") else j_str
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem_src).strip("_") or "queue"
    digest = hashlib.sha1(list_key(root, j_str).encode("utf-8")).hexdigest()[:6]
    slug = "%s_%s" % (stem, digest)
    base = list_path(data_root, "runs/%s/%s" % (project, slug))
    return list_path(base, "state"), list_path(base, "logs"), slug


def detect_started_at(now=None):
    """估算容器/临时实例真实启动时刻（唯一实现，供 labmon_ephemeral 与 labmon_agent 共用，#739）：
    优先读 Linux 容器 /proc/1 ctime，其次 /proc/uptime，失败回退当前时刻。"""
    cur = time.time() if now is None else float(now)
    try:
        st = os.stat("/proc/1")
        ct = float(st.st_ctime)
        if 0 < cur - ct < 30 * 86400:
            return round(ct, 3)
    except OSError:
        pass
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            up = float(fh.readline().split()[0])
        if 0 <= up < 30 * 86400:
            return round(cur - up, 3)
    except (OSError, ValueError, IndexError):
        pass
    return round(cur, 3)


# ---------- 文件签名与 JSONL ----------
def file_sig(path, *, strict=False):
    """文件变没变的签名 (inode, 修改时刻纳秒, 大小)。按文件缓存读出内容的都拿它比：
    只比 st_mtime 时同一时间戳粒度里连写两次会漏读第二次（#31）。
    同一粒度里原地改写且大小不变时三项都不变，所以程序（含测试）改写缓存读的文件一律用 state.write_atomic：
    临时文件在旧文件还在时分配，inode 必与缓存里的不同（#628）。
    strict=False 时读不到返回 None（看板侧）；strict=True 时抛 OSError（worker 侧 fsig）。"""
    try:
        st = os.stat(path)
    except OSError:
        if strict:
            raise
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def parse_jsonl(text):
    """JSONL 文本逐行解析，写坏的行（如写到一半被打断）跳过。"""
    out = []
    for line in (text or "").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def read_jsonl_from(path, offset=0, expect_ino=None):
    """以二进制模式从 offset 起读取 JSONL 字节块（唯一实现；看板 state.cached_rows_state 与 scan_jsonl 共用），返回 (sig, chunk, stable)：
    - 读不到返回 (None, None, False)；
    - expect_ino 指定且打开后 inode 变化或文件小于 offset 时，返回 (sig, None, False) 指示回退全量重读；
    - stable 为真表示读前读后 fstat 一致，可安全写入缓存。"""
    try:
        with open(path, "rb") as f:
            st1 = os.fstat(f.fileno())
            sig1 = (st1.st_ino, st1.st_mtime_ns, st1.st_size)
            if expect_ino is not None and (st1.st_ino != expect_ino or st1.st_size < offset):
                return sig1, None, False
            if offset > 0:
                f.seek(offset)
            chunk = f.read()
            st2 = os.fstat(f.fileno())
            sig2 = (st2.st_ino, st2.st_mtime_ns, st2.st_size)
            return sig2, chunk, (sig1 == sig2)
    except OSError:
        return None, None, False


def scan_jsonl(path, offset=0, expect_ino=None):
    """只追加的 JSONL 按字节偏移增量读（唯一实现，#609；worker 的用量历史增量读用，#612）：从 offset 起读到最后一个完整行，
    返回 (sig, 读完的完整行末尾偏移, [(行首偏移, 行)], stable)，前三项与 stable 的含义同 read_jsonl_from。
    读不到或 expect_ino 指定而 inode 变了、文件比 offset 短（被整理重写过）时行为 None，调用方从头重读。
    末尾没写完的半行不读、偏移不越过它；坏行与非字典行跳过。文件只追加时已读到的偏移一直有效，下次从它接着读。"""
    sig, chunk, stable = read_jsonl_from(path, offset, expect_ino)
    if sig is None or chunk is None:
        return sig, offset, None, False
    last = chunk.rfind(b"\n")
    out = []
    if last < 0:
        return sig, offset, out, stable
    pos = offset
    for line in chunk[:last].split(b"\n"):
        at = pos
        pos += len(line) + 1
        if not line.strip():
            continue
        try:
            r = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append((at, r))
    return sig, offset + last + 1, out, stable


# ---------- 清单与任务名 ----------
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
WIN_DRIVE_RE = re.compile(_DRIVE_PREFIX.pattern + r"[\\/]")


def is_abs_path(path):
    """跨平台绝对路径判定（唯一实现）：POSIX `/...`、Windows 盘符 `C:/...`/`C:\\...` 或 UNC `//...`/`\\\\...`。"""
    s = str(path or "").strip()
    if not s:
        return False
    return s.startswith(("/", "\\\\")) or bool(WIN_DRIVE_RE.match(s))


def has_path_anchor(path):
    """带根分隔符或盘符的路径不能作为目录内的相对文件名。"""
    s = str(path or "").strip()
    return s.startswith(("/", "\\")) or bool(_DRIVE_PREFIX.match(s))


def is_win_relative(path):
    """盘符相对或根相对路径依赖 Windows 当前目录或当前盘符。"""
    return has_path_anchor(path) and not is_abs_path(path)


def norm_path(path):
    """跨平台路径规整（唯一实现）：
    - 盘符相对与根相对路径用 ntpath 保留相对语义；
    - 纯 POSIX 路径（不含反斜杠、无 Windows 盘符）：按 posixpath.normpath 原样规整，保持既有语义 100% 不变；
    - Windows 盘符路径（如 C:\\work\\proj、c:/work/proj/）与 UNC 路径（\\\\srv\\share\\a）：
      统一分隔符为 `/`、盘符字母大写、保留盘符根（C:/）与 UNC 前导（//），再经 posixpath.normpath 规整。"""
    s = str(path or "")
    if not s:
        return ""
    if is_win_relative(s):
        # 保留 Windows 相对语义，不能把 D: 或 \work 补成盘根或 POSIX 绝对路径。
        return ntpath.normpath(s)
    if "\\" not in s and not WIN_DRIVE_RE.match(s):
        return posixpath.normpath(s)
    unc = s.startswith("\\\\") or s.startswith("//")
    p = s.replace("\\", "/")
    if unc:
        rest = p.lstrip("/")
        norm = posixpath.normpath("/" + rest) if rest else "/"
        return "/" + norm if norm.startswith("/") else "//" + norm
    if WIN_DRIVE_RE.match(p):
        drv = p[0].upper() + ":"
        tail = p[2:]
        if tail == "/":
            return drv + "/"
        norm = posixpath.normpath("/" + tail.lstrip("/"))
        return drv + (norm if norm.startswith("/") else "/" + norm)
    return posixpath.normpath(p)


def path_parts(path):
    """将相对或绝对路径按 `/` 或 `\\` 拆为非空路径段（忽略 `.`）。"""
    return [x for x in re.split(r"[\\/]+", str(path or "")) if x and x != "."]


def path_key(path, *, casefold=None):
    """跨平台路径比较键（唯一实现）：
    - 先经 norm_path 统一分隔符与盘符大写；
    - 当 casefold=True，或 casefold=None 且处于 Windows 运行时（os.name == "nt"）或路径本身是 Windows 盘符/UNC 路径时，
      按大小写不敏感转小写，使 Windows 上不同大小写的同一路径正确判等。"""
    p = norm_path(path)
    if not p:
        return ""
    fold = (os.name == "nt" or bool(WIN_DRIVE_RE.match(p)) or p.startswith("//")) if casefold is None else bool(casefold)
    return p.lower() if fold else p


def path_under(path, base):
    """判断 path 是否等于 base 或位于 base 目录之下（兼容 POSIX 与 Windows 盘符/反斜杠及大小写语义）。"""
    p = path_key(path)
    b = path_key(base)
    if not p or not b or is_win_relative(b):
        return False
    if p == b:
        return True
    prefix = b if b.endswith("/") else b + "/"
    return p.startswith(prefix)


def matching_mount(path, roots):
    """返回覆盖路径的最长挂载点，兼容只指定一个根的调用。"""
    if not roots:
        return None
    if isinstance(roots, str):
        roots = (roots,)
    return max((r for r in roots if path_under(path, r)), key=len, default=None)


def on_shared_disk(path, shared, shared_roots):
    """池和域的清单有显式来源，普通清单按规整后的文件路径判断是否同盘。"""
    return bool(shared or matching_mount(path, shared_roots))


def list_path(root, jobs):
    """认清单：目录 + 清单路径按跨平台规则规整后拼起来（兼容 POSIX 与 Windows 盘符/反斜杠路径）。"""
    r = norm_path(root)
    if is_win_relative(jobs):
        return norm_path(jobs)
    if is_win_relative(r):
        return norm_path(ntpath.join(r, str(jobs or "")))
    j = str(jobs or "").replace("\\", "/")
    if not r:
        return norm_path(j)
    if not j:
        return r
    if WIN_DRIVE_RE.match(j) or j.startswith("//"):
        return norm_path(j)
    return norm_path(posixpath.join(r, j))


def pool_backlog(ln, run=False):
    """一条车道（worker 状态 todo 或 plan.lanes 的一项）里的这些行是不是算力池共享清单还没认领的积压（#581）：
    共享清单的积压只在池里那台积压推演机的推演里排一次、各成员 todo 里都列着，由哪台认领还不定，不算任何一台主机的负载与占用；
    按主机算的（主机页占用、主机负载 other_load、池放行的忙闲估计、租期前跑不完）只算本机在跑的（run 为真）。"""
    return bool(ln.get("shared")) and not run


def kill_instance(host, job):
    """运维终止只认完整的单任务运行实例。看板和代办机共用。"""
    if (job.get("kind") != "queue" or not job.get("root") or not job.get("queue")
            or type(job.get("pid")) is not int or job["pid"] <= 1
            or not _fin(job.get("t0")) or job["t0"] <= 0 or is_hold(job["name"])
            or any(job.get(k) for k in ("group", "gang", "gn", "gang_with", "gang_stop", "hold",
                                        "killing", "stopping", "timeout_hit", "fenced", "pending_start", "stop_reason"))):
        raise ValueError
    for key, required in (("attempt", job.get("shared")), ("generation", job.get("joint"))):
        value = job.get(key)
        if (required and (type(value) is not int or value < 1)) or (not required and value is not None):
            raise ValueError
    return dict(actual_host=host, **{k: job.get(k) for k in
                ("pid", "t0", "root", "queue", "attempt", "joint", "generation")})


def joint_authorized(auth, grant, reg, host, pool, holder, now):
    """认领方在强制登记锁内用盘上登记和授权复核下发项。holder 必须来自仍有效的主租约。"""
    try:
        rid = joint_meta(reg["joint"])["id"]
        entry = auth["grants"][rid]
        return bool(holder and auth["holder"] == holder == grant["holder"] and now < auth["until"]
                    and type(auth["generation"]) is int and auth["generation"] > 0 and type(grant["generation"]) is int
                    and auth["generation"] == grant["generation"] and grant["joint"] == rid
                    and entry["reg"] == {k: v for k, v in reg.items() if k != "_slug"}
                    and entry["hosts"][host] == pool == grant["pool"]
                    and pool in reg["joint"]["pools"] and grant["project"] == reg["project"]
                    and grant["path"] == list_key(reg["root"], reg["jobs"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def consumes(st, pid, project=None, whole=False, *, joint=None):
    """一台 worker 的状态 st 里报的是不是在按共享协议领、收尾算力池 pid 的共享清单（#581、#671，唯一判定）：状态 shared_pools 列着它。
    池内成员与借来认领这个池的主机都算；worker 的积压推演机候选、add 到共享清单入口的核对、看板池卡与共享车道都按它认。
    给了 project 时另问这台会不会读这个项目在这个池里的共享登记（Worker.shared_regs 的口径）：状态 shared_scope {池: 项目名单或 None 不限}
    是认领来源（shared_sources）与这台允许的项目（allowed_projects）的交集；来源已撤、只剩手上的认领行在收尾的池不在里面。
    借来的主机只领借用项目的，领着同一个池的别的项目不算（迁共享、add 到池、共享车道有没有人管、孤儿认领代收都按清单的项目问）。
    whole=True 时问这台是不是读这个池全部项目的共享登记（shared_scope 里这个池不限项目）：积压推演机要推池里每一条清单，按它选候选（forecast.pool_cands）。"""
    if joint is not None:
        return bool(not whole and pid == DOMAIN and project and joint_capable(st.get("caps"))
                    and (st.get("joint_scope") or {}).get(joint["id"]) == project)
    if pid not in (st.get("shared_pools") or ()):
        return st.get("shared_pool") == pid      # 兼容：2026-12-04 以前的 worker 只报一个 shared_pool（池内成员领整池）；全部 worker 按新代码重拉起后不再产生，2026-12-18 可删
    sc = st.get("shared_scope")
    if (project is None and not whole) or sc is None:   # 没有 shared_scope 的只有同一版之前的 worker：池内成员领整池（同上，2026-12-18 可删）
        return True
    if pid not in sc:
        return False
    return sc[pid] is None or (not whole and project in sc[pid])


def event_clock(now, tick, ev=(), end=None):
    """离散事件时钟推进的唯一纯核心（Python 3.8）：按最小堆只停在事件时刻（同一时刻只停一次）。
    - now：起始时刻；ev：初始已知未来事件时刻（忽略 None 与 <= now）；end：截止时刻（None 不限）；
    - tick(t, push)：在时刻 t 执行一轮调度，可通过 push(e) 登记后续事件时刻（仅接受 > t）；
      返回 False 表示全部待排工作已完成、提前结束；返回 True 表示推进到下一事件；
      返回数值 t_jump（> t，且非 bool）表示远景批聚合/流体步进已直接推进至 t_jump，时钟将清理 <= t_jump 的旧事件并在 t_jump 处切回精确离散事件推演（#920）。
    返回值：True 表示因下一事件超过 end 或时间无法推进而截断（horizon 截断），False 表示已排完或无后续事件。"""
    heap = [e for e in set(ev) if e is not None and e > now]
    heapq.heapify(heap)
    t = now

    def push(e):
        if e is not None and e > t:
            heapq.heappush(heap, e)

    while True:
        res = tick(t, push)
        if res is False or not res:
            return False
        if not isinstance(res, bool) and res > t:
            nxt = float(res)
            while heap and heap[0] <= nxt:
                heapq.heappop(heap)
        else:
            while heap and heap[0] <= t:
                heapq.heappop(heap)
            if not heap:
                return False
            nxt = heapq.heappop(heap)
        # 大整数跳点转浮点后可能又落回原时刻，按视界截断处理。
        if nxt <= t or (end is not None and nxt > end):
            return True
        t = nxt


def _fluid_round_ints(raw_map, cap_total):
    """按最大余数法将浮点份额 {k: val} 规整为非负整数映射，总和不超过 cap_total（#920）。"""
    if cap_total <= 0 or not raw_map:
        return {}
    tot_f = sum(v for v in raw_map.values() if v > 0.0)
    if tot_f <= 0.0:
        return {}
    scale = min(1.0, float(cap_total) / tot_f)
    out, frac = {}, []
    for k, v in raw_map.items():
        if v <= 0.0:
            continue
        sv = v * scale
        iv = int(math.floor(sv))
        out[k] = iv
        frac.append((sv - iv, str(k), k))
    target = min(int(cap_total), int(round(tot_f * scale)))
    rem = target - sum(out.values())
    if rem > 0:
        frac.sort(key=lambda x: (-x[0], x[1]))
        for _, _sk, k in frac[:rem]:
            out[k] = out.get(k, 0) + 1
    return {k: v for k, v in out.items() if v > 0}


def _fluid_buckets(meta, eq_band):
    """按 fair_key 口径将流体车道按 (owner_prio, 人员) 与同人项目分桶。"""
    by_ow = {}
    for m in meta:
        by_ow.setdefault((m["op"], m["ow"]), []).append(m)
    proj_bkt = {}
    for key, ms in by_ow.items():
        qps = sorted(set((m["fc"], m["qp"], m["p"]) for m in ms))
        for fc_v in (0, 1):
            ps = [x for x in qps if x[0] == fc_v]
            if not ps:
                continue
            b_idx, b_base = 0, ps[0][1]
            for _, qv, pv in ps:
                if qv > b_base + eq_band:
                    b_idx += 1
                    b_base = qv
                proj_bkt[(key[0], key[1], fc_v, pv)] = b_idx
    ow_order = sorted({(m["op"], m["ow"]): m["qo"] for m in meta}.items(),
                      key=lambda kv: (kv[0][0], kv[1], str(kv[0][1])))
    ow_buckets = []
    for (op_v, ow_v), qv in ow_order:
        if not ow_buckets or ow_buckets[-1][0] != op_v or qv > ow_buckets[-1][1] + eq_band:
            ow_buckets.append([op_v, qv, [(op_v, ow_v)]])
        else:
            ow_buckets[-1][2].append((op_v, ow_v))
    return by_ow, proj_bkt, ow_buckets


def _fluid_waterfill(meta, by_ow, proj_bkt, ow_buckets, rem_h, host_deg, steps):
    """按资源域（gpu / cpu 互不干扰）与人员桶顺序执行加权注水，返回 {lid: {vh: share}}（#920）。"""
    alloc = {m["id"]: {} for m in meta}
    used_slots = {m["id"]: 0.0 for m in meta}
    dq_base = 1.0 / float(max(8, int(steps)))
    doms = sorted({m["dom"] for m in meta}, key=lambda d: (0 if d == "gpu" else 1, d))
    for dom in doms:
        d_hosts = {h for m in meta if m["dom"] == dom for h in m["L"]["hosts"]}
        if not d_hosts:
            continue
        ow_metric, proj_metric = {}, {}
        max_iters = max(32, int(steps) * len(d_hosts) * 2)
        for _, _, bk_ows in ow_buckets:
            if not any(rem_h.get(h, 0.0) > 1e-6 for h in d_hosts):
                break
            by_k = {k: [m for m in by_ow[k] if m["dom"] == dom] for k in bk_ows}
            for _ in range(max_iters):
                cand_ows = []
                for k in bk_ows:
                    ms = [m for m in by_k[k] if used_slots[m["id"]] < m["par"] - 1e-6
                          and any(rem_h[h] > 1e-6 for h in m["L"]["hosts"])]
                    if ms:
                        cand_ows.append((ow_metric.get(k, 0.0) / ms[0]["pw"], str(k[1]), k, ms))
                if not cand_ows:
                    break
                _, _, best_k, ms = min(cand_ows, key=lambda x: (x[0], x[1]))
                best_m = min(ms, key=lambda m: (
                    m["fc"],
                    proj_bkt.get((m["op"], m["ow"], m["fc"], m["p"]), 0),
                    proj_metric.get((best_k, m["p"]), 0.0) / m["w"],
                    used_slots[m["id"]],
                    m["i"],
                ))
                lid, hmap = best_m["id"], best_m["L"]["hosts"]
                hs_ok = [h for h in hmap if rem_h[h] > 1e-6]
                if not hs_ok:
                    break
                best_h = max(hs_ok, key=lambda h: (round(rem_h[h], 6), -host_deg.get(h, 0), -hmap[h][1], str(h)))
                sl_n, _dur, c_job = hmap[best_h]
                dq = min(rem_h[best_h], dq_base, (best_m["par"] - used_slots[lid]) / float(sl_n))
                if dq <= 1e-9:
                    used_slots[lid] = float(best_m["par"])
                    continue
                alloc[lid][best_h] = alloc[lid].get(best_h, 0.0) + dq
                rem_h[best_h] -= dq
                d_slots = dq * float(sl_n)
                used_slots[lid] += d_slots
                dm = d_slots * (c_job if c_job > 0.0 else 1.0)
                ow_metric[best_k] = ow_metric.get(best_k, 0.0) + dm
                proj_metric[(best_k, best_m["p"])] = proj_metric.get((best_k, best_m["p"]), 0.0) + dm
    return alloc


def _fluid_catchup_t(t, t_jump, pol, eq_band, ow_buckets, by_ow, ow_cr, proj_cr):
    """计算人员层与同人项目层的公平份额追平拐点 t_catch（24h 指数衰减，#920）。"""
    k_hl = math.log(2.0) / float(pol.get("hl") or 86400.0)
    if len(ow_buckets) >= 2 and ow_buckets[0][0] == ow_buckets[1][0]:
        lead_rates = [ow_cr.get(k, 0.0) / by_ow[k][0]["pw"] for k in ow_buckets[0][2] if ow_cr.get(k, 0.0) > 1e-9]
        if lead_rates:
            r_lead = sum(lead_rates) / len(lead_rates)
            for k2 in ow_buckets[1][2]:
                r2 = ow_cr.get(k2, 0.0) / by_ow[k2][0]["pw"]
                delta = by_ow[k2][0]["qo"] - ow_buckets[0][1]
                if delta > 1e-9 and r_lead > r2 + 1e-9:
                    tc = t + math.log(1.0 + 3600.0 * k_hl * delta / (r_lead - r2)) / k_hl
                    if t < tc < t_jump:
                        t_jump = tc
    for k_ow, ms in by_ow.items():
        for fc_v in (0, 1):
            p_map = {}
            for m in ms:
                if m["fc"] == fc_v:
                    p_map[m["p"]] = (m["qp"], m["w"], proj_cr.get((k_ow, m["p"]), 0.0))
            if len(p_map) < 2:
                continue
            ps = sorted(p_map.items(), key=lambda kv: (kv[1][0], str(kv[0])))
            q0 = ps[0][1][0]
            l_rs = [v[2] / v[1] for _, v in ps if v[0] <= q0 + eq_band and v[2] > 1e-9]
            if not l_rs:
                continue
            r_pl = sum(l_rs) / len(l_rs)
            for _, (qv, wv, crv) in ps:
                if qv > q0 + eq_band and r_pl > (crv / wv) + 1e-9:
                    tc = t + math.log(1.0 + 3600.0 * k_hl * (qv - q0) / (r_pl - crv / wv)) / k_hl
                    if t < tc < t_jump:
                        t_jump = tc
                    break
    return t_jump


def fluid_plan(lanes, host_t0, t, t_mile, pol, use, cuse=None, *, min_jobs=16, steps=32):
    """远景批聚合/流体混合推演速率与步长规划的唯一纯核心（Python 3.8，simulate 与 backlog_sched 共用）。

    按 fair_key 同口径（机主优先 › 人员竞争期 cuse/pw 领先组 › 同人 focus 与项目 use/w）按资源域独立加权注水，
    在外部里程碑 t_mile、最短车道排空与公平份额追平拐点 t_catch 中取最小步长 t_jump，
    输出各车道在各虚拟资源域上的目标推进任务数与跨机 par 并发许可（sum(permit) <= par）。不满足最小推进收益时返回 None。"""
    if not lanes or t_mile is None or t_mile <= t + 60.0:
        return None
    own_map, pw_map, w_map = (pol.get("own") or {}), (pol.get("pw") or {}), (pol.get("w") or {})
    u_per = person_use(pol, cuse if cuse is not None else use)
    chs = [c * d / 3600.0 for L in lanes for _sl, d, c in L["hosts"].values() if c > 0.0 and d > 0.0]
    eq_band = max(0.25, 2.0 * (sum(chs) / len(chs))) if chs else 0.25

    meta, rem_h, host_deg = [], {}, {}
    for idx, L in enumerate(lanes):
        p = L.get("project")
        ow = own_map.get(p) if p else None
        pw = float(pw_map.get(ow, 1.0)) if ow is not None else 1.0
        w = float(w_map.get(p, 1.0)) if p else 1.0
        dom = L.get("domain") or ("gpu" if any(c > 0.0 for _sl, _d, c in L["hosts"].values()) else "cpu")
        for h in L["hosts"]:
            rem_h[h] = 1.0
            host_deg[h] = host_deg.get(h, 0) + 1
        meta.append({"i": idx, "L": L, "id": L["id"], "p": p, "ow": ow, "pw": pw if pw > 0.0 else 1.0,
                     "w": w if w > 0.0 else 1.0, "qo": float(u_per.get(ow, 0.0)) / (pw if pw > 0.0 else 1.0),
                     "qp": (float(use.get(p, 0.0)) / (w if w > 0.0 else 1.0)) if p else 0.0, "dom": dom,
                     "op": 0 if L.get("owner_prio") else 1, "fc": 0 if L.get("focus") else 1,
                     "par": max(1, int(L.get("par") or 1)), "avail": int(L.get("avail") or 0)})
    if not rem_h:
        return None

    by_ow, proj_bkt, ow_buckets = _fluid_buckets(meta, eq_band)
    alloc = _fluid_waterfill(meta, by_ow, proj_bkt, ow_buckets, rem_h, host_deg, steps)

    rates, card_rates, ow_cr, proj_cr = {}, {}, {}, {}
    t_jump = float(t_mile)
    for m in meta:
        lid, hmap, al_h = m["id"], m["L"]["hosts"], alloc[m["id"]]
        r_tot, c_tot, wt_t0 = 0.0, 0.0, 0.0
        for h, a in al_h.items():
            if a <= 1e-9:
                continue
            sl_n, dur_s, c_job = hmap[h]
            rh = a * float(sl_n) / float(dur_s)
            r_tot += rh
            c_tot += a * float(sl_n) * float(c_job)
            wt_t0 += rh * float(host_t0.get(h, t))
        rates[lid], card_rates[lid] = r_tot, c_tot
        k_ow = (m["op"], m["ow"])
        ow_cr[k_ow] = ow_cr.get(k_ow, 0.0) + c_tot
        proj_cr[(k_ow, m["p"])] = proj_cr.get((k_ow, m["p"]), 0.0) + c_tot
        if r_tot > 1e-9:
            t_drain = (wt_t0 / r_tot) + float(m["avail"]) / r_tot
            if t_drain < t_jump:
                t_jump = t_drain

    t_jump = _fluid_catchup_t(t, t_jump, pol, eq_band, ow_buckets, by_ow, ow_cr, proj_cr)
    if t_jump <= t + 60.0:
        return None

    counts, permits, tot_jobs = {}, {}, 0
    for m in meta:
        lid, hmap, al_h = m["id"], m["L"]["hosts"], alloc[m["id"]]
        if not al_h:
            continue
        raw_h, slot_w = {}, {}
        for h, a in al_h.items():
            if a <= 1e-9:
                continue
            sl_n, dur_s, _ = hmap[h]
            dt_h = max(0.0, t_jump - float(host_t0.get(h, t)))
            rn = a * (float(sl_n) / float(dur_s)) * dt_h
            if rn > 0.0:
                raw_h[h], slot_w[h] = rn, a * float(sl_n)
        if not raw_h:
            continue
        par_l = m["par"]
        if sum(hmap[h][0] for h in raw_h) > par_l:
            pm = _fluid_round_ints(slot_w, par_l) or {max(raw_h, key=lambda h: (raw_h[h], str(h))): 1}
            tot_raw = sum(raw_h.values())
            cap_h = {h: float(pm[h]) * max(0.0, t_jump - float(host_t0.get(h, t))) / float(hmap[h][1]) for h in pm}
            cap_h = {h: v for h, v in cap_h.items() if v > 0.0}
            if cap_h:
                cap_tot = sum(cap_h.values())
                want = min(tot_raw, cap_tot)
                raw_h = {h: v * (want / cap_tot) for h, v in cap_h.items()}
            else:
                raw_h = {}
            permits[lid] = pm
        else:
            permits[lid] = {h: int(hmap[h][0]) for h in raw_h}
        cnt_h = _fluid_round_ints(raw_h, m["avail"])
        if cnt_h:
            counts[lid] = cnt_h
            tot_jobs += sum(cnt_h.values())

    if tot_jobs < int(min_jobs):
        return None
    return {"t_jump": t_jump, "alloc": alloc, "counts": counts, "permits": permits, "rates": rates, "card_rates": card_rates}


def fluid_assign_init_pq(permits_l, fl_par, ret_pairs):
    """把车道在 t 时刻尚未结束的退休任务 [(vh, rt1), ...] 分配到许可虚拟域 init_pq（唯一实现，#920）。

    数学不变量：设 sum(permits_l) <= fl_par，则任意时刻全集群活跃并发（旧在跑 + 新发射）严格 <= fl_par。"""
    out = {}
    if not permits_l or not ret_pairs or fl_par <= 0:
        return out
    p_sum = sum(v for v in permits_l.values() if v > 0)
    if p_sum <= 0:
        return out
    free_now = max(0, int(fl_par) - len(ret_pairs))
    need = max(0, p_sum - free_now)
    if need <= 0:
        return out
    ordered = sorted(ret_pairs, key=lambda x: (float(x[1]), "" if x[0] is None else str(x[0])))
    start_idx = max(0, len(ordered) - int(fl_par))
    wait_pairs = ordered[start_idx:start_idx + need]
    rem_cap = {h: int(v) for h, v in permits_l.items() if v > 0}
    leftover = []
    for h_r, rt1 in wait_pairs:
        if h_r in rem_cap and rem_cap[h_r] > 0:
            out.setdefault(h_r, []).append(float(rt1))
            rem_cap[h_r] -= 1
        else:
            leftover.append(float(rt1))
    if leftover:
        h_order = sorted(rem_cap, key=str)
        for rt1 in leftover:
            for h_p in h_order:
                if rem_cap[h_p] > 0:
                    out.setdefault(h_p, []).append(rt1)
                    rem_cap[h_p] -= 1
                    break
    return out


def _fluid_skip_add(skip_stats, lid, n_add, tot_ds, ta, tb):
    ss = skip_stats.get(lid)
    if ss is None:
        skip_stats[lid] = [n_add, tot_ds, ta, tb]
    else:
        ss[0] += n_add
        ss[1] += tot_ds
        if ta < ss[2]:
            ss[2] = ta
        if tb > ss[3]:
            ss[3] = tb


def _fluid_emit_skip(lid, slots, dur_s, left, pm, pq0, c_dur, t_jump, cut_h, no_cross_t, skip_stats, bound_items, emitted):
    """单一 skip_done 车道的 O(M) 解析聚合落盘（按就绪时刻排序槽位并遵守 init_pq，#920）。"""
    use_slots = sorted(slots, key=lambda x: x[0])[:min(len(slots), pm)]
    for idx_s, (r_t, _d, cs) in enumerate(use_slots):
        if left <= 0:
            break
        st0 = float(r_t)
        j_pq = idx_s - (pm - len(pq0))
        if 0 <= j_pq < len(pq0) and pq0[j_pq] > st0:
            st0 = pq0[j_pq]
        if st0 >= t_jump - 1e-6:
            continue
        upper = t_jump
        if no_cross_t is not None and no_cross_t < upper:
            upper = no_cross_t
        if cut_h is not None:
            c_lim = cut_h - c_dur + dur_s
            if c_lim < upper:
                upper = c_lim
        n_full = int(math.floor((upper - st0 + 1e-6) / dur_s)) if upper > st0 else 0
        n_take = min(left, max(0, n_full))
        if n_take > 0:
            t_end = st0 + n_take * dur_s
            _fluid_skip_add(skip_stats, lid, n_take, n_take * dur_s, st0, t_end)
            left -= n_take
            emitted[lid] = emitted.get(lid, 0) + n_take
            st0 = t_end
        if left > 0 and st0 < t_jump - 1e-6:
            t1_b = st0 + dur_s
            ok_cut = (cut_h is None) or (st0 + c_dur <= cut_h + 1e-6)
            ok_nc = (no_cross_t is None) or (t1_b <= no_cross_t + 1e-6)
            if ok_cut and ok_nc:
                if t1_b <= t_jump + 1e-6:
                    _fluid_skip_add(skip_stats, lid, 1, dur_s, st0, t1_b)
                else:
                    bound_items.append((lid, st0, t1_b, cs))
                left -= 1
                emitted[lid] = emitted.get(lid, 0) + 1


def fluid_emit_host(t_jump, slots_by_spec, lane_meta, counts_h, permits_h, *, cut_h=None, cut_s_map=None, no_cross_t=None, skip_done_lanes=(), init_pq=None, check_budget=None):
    """单台主机（或主机内独立正交资源域）远景流体波次离散落盘的唯一纯实现（Python 3.8，simulate 与 backlog_sched 共用，#920）。

    严格守住物理槽位零重叠、单车道并发（含 init_pq 继承旧在跑占位）<= permits_h[lid]、cut_h 截止与 no_cross_t 不越界；
    多规格仅允许在调用方已验证严格正交零资源竞争（如 GPU 域与纯 CPU 域）时按各自独立时间线并行发射，绝不串行拖慢另一资源域。
    返回 (done_items, bound_items, skip_stats, emitted_by_lane)。"""
    skip_set = set(skip_done_lanes or ())
    by_sp = {}
    for lid, cnt in counts_h.items():
        if cnt <= 0 or lid not in lane_meta:
            continue
        sp = lane_meta[lid][0]
        if slots_by_spec.get(sp):
            by_sp.setdefault(sp, []).append(lid)
    if not by_sp:
        return [], [], {}, {}

    done_items, bound_items, skip_stats, emitted = [], [], {}, {}
    lane_pq = {lid: sorted(float(x) for x in ((init_pq or {}).get(lid) or ())) for lids in by_sp.values() for lid in lids}
    for pq in lane_pq.values():
        heapq.heapify(pq)

    for sp in sorted(by_sp, key=str):
        lids = sorted(by_sp[sp])
        slots = slots_by_spec[sp]
        if len(lids) == 1 and lids[0] in skip_set:
            lid = lids[0]
            dur_s = float(lane_meta[lid][1])
            pm = max(1, int(permits_h.get(lid, len(slots))))
            c_dur = float((cut_s_map or {}).get(lid, dur_s * 1.2))
            _fluid_emit_skip(lid, slots, dur_s, int(counts_h[lid]), pm, sorted(lane_pq.get(lid) or ()),
                             c_dur, t_jump, cut_h, no_cross_t, skip_stats, bound_items, emitted)
            continue

        sq = [(float(r_t), si, float(sd), cs) for si, (r_t, sd, cs) in enumerate(slots)]
        heapq.heapify(sq)
        st = {lid: [int(counts_h[lid]), max(1, int(counts_h[lid])), 0, lane_pq[lid],
                    max(1, int(permits_h.get(lid, len(slots))))] for lid in lids if int(counts_h[lid]) > 0}
        while st and sq:
            if check_budget is not None:
                check_budget()
            s_t, si, sd, cs = heapq.heappop(sq)
            if s_t >= t_jump - 1e-6:
                break
            best_lid, best_t0, best_key = None, None, None
            for lid, info in st.items():
                pq = info[3]
                while pq and pq[0] <= s_t + 1e-9:
                    heapq.heappop(pq)
                t0_c = s_t if len(pq) < info[4] else max(s_t, sorted(pq)[len(pq) - info[4]])
                if t0_c >= t_jump - 1e-6:
                    continue
                ck = (0 if len(pq) < info[4] else 1, t0_c if len(pq) >= info[4] else 0.0, float(info[2]) / float(info[1]), lid)
                if best_key is None or ck < best_key:
                    best_key, best_lid, best_t0 = ck, lid, t0_c
            if best_lid is None:
                break
            dur_s = sd if sd > 0.0 else float(lane_meta[best_lid][1])
            t1 = best_t0 + dur_s
            if cut_h is not None:
                c_dur = float((cut_s_map or {}).get(best_lid, dur_s * 1.2))
                if best_t0 + c_dur > cut_h + 1e-6:
                    del st[best_lid]
                    heapq.heappush(sq, (s_t, si, sd, cs))
                    continue
            if no_cross_t is not None and t1 > no_cross_t + 1e-6:
                del st[best_lid]
                heapq.heappush(sq, (s_t, si, sd, cs))
                continue
            if t1 <= t_jump + 1e-6:
                if best_lid in skip_set:
                    _fluid_skip_add(skip_stats, best_lid, 1, dur_s, best_t0, t1)
                else:
                    done_items.append((best_lid, best_t0, t1, cs))
            else:
                bound_items.append((best_lid, best_t0, t1, cs))
            info = st[best_lid]
            info[0] -= 1
            info[2] += 1
            emitted[best_lid] = emitted.get(best_lid, 0) + 1
            while len(info[3]) >= info[4]:
                heapq.heappop(info[3])
            heapq.heappush(info[3], t1)
            if info[0] <= 0:
                del st[best_lid]
            heapq.heappush(sq, (t1, si, sd, cs))
    return done_items, bound_items, skip_stats, emitted


def event_sched(now, lists, step, ev=(), end=None):
    """“按固定清单顺序轮流领一行”离散事件推进（Graham 列表调度）的唯一实现（复用 event_clock）：
    供调 par 提示的单时刻轮流放行（forecast.par_more，end=now）等场景使用；worker 本机推演（forecast.simulate）与算力池积压推演（forecast.backlog_sched，#799）均直接复用 event_clock。
    时钟从 now 起只停在事件时刻（堆里，同一时刻只停一次）：每个时刻按 lists 的顺序轮流让各条领一行（step(L, t, push) 领到返回 True），
    直到这一时刻谁都领不到，再跳到下一个事件；push(时刻) 登记以后要再看的时刻（领到的那行跑完、依赖满足、资源空出）。
    ev：开始时已知的事件时刻（在跑的跑完、各台空出）。lists 各项的 left 为还没排的（空了不再让它领）；都排完、没有事件或下一个超过 end 为止。"""
    def tick(t, push):
        moved = True
        while moved:
            moved = False
            for L in lists:
                if L["left"] and step(L, t, push):
                    moved = True
        return any(L["left"] for L in lists)
    return event_clock(now, tick, ev, end)


def backlog_host(cands, sources=()):
    """同一分量按有效核数、内存上限（GiB）、主机名定序。冷却期间仍可应急接管。"""
    def rank(h):
        info = cands[h].get("info") or {}
        return (-(info.get("cpu_quota") or info.get("nproc") or 0),
                -((info.get("mem") or {}).get("limit") or 0), h)

    # 同一分量新增一条登记不打断原有健康期。全在冷却时先保住较早在线的接管机。
    since = {h: min((t for k, t in st.get("fc_since", {}).items() if k in sources), default=-1)
             for h, st in cands.items()}
    stable = [h for h, t in since.items() if t >= 0 and cands[h]["t"] - t >= 300]
    if not stable and since and -1 not in since.values():
        first = min(since.values())
        stable = [h for h, t in since.items() if t == first]
    return min(stable or cands, key=rank, default=None)


def shared_components(edges):
    """按实际消费边划分连通分量。plan_view.topology 为每份联合登记单独建组。"""
    g2h = {g: sorted(set(hs)) for g, hs in (edges or {}).items() if g}
    h2g = {}
    for g, hs in g2h.items():
        for h in hs:
            h2g.setdefault(h, []).append(g)
    seen, out = set(), []
    for g0 in sorted(g2h):
        if g0 in seen:
            continue
        cg, ch, qg = [], set(), [g0]
        seen.add(g0)
        while qg:
            g = qg.pop()
            cg.append(g)
            for h in g2h.get(g) or ():
                if h not in ch:
                    ch.add(h)
                    for g2 in h2g.get(h) or ():
                        if g2 not in seen:
                            seen.add(g2)
                            qg.append(g2)
        out.append((sorted(cg), sorted(ch)))
    return sorted(out, key=lambda x: (x[0][0], x[1][0] if x[1] else ""))


def pool_hold_key(q, name):
    """共享清单单条任务的跨主机规范预约键 [list_pk, name]（#798）：按清单规整路径键 + 任务名认，不受各机 qslug 差异影响。"""
    if not isinstance(q, dict) or not q.get("root") or not q.get("jobs") or not name:
        return None
    return [list_key(q["root"], q["jobs"]), str(name)]


def pool_hold_pick(cands, cur_holders=(), hyst=120, bucket=60):
    """共有算力池/域共享清单单点预约排空（#798，参考 Slurm 单节点排空预约 + 回填）的唯一确定性选举纯函数（Python 3.8）。

    - cands：{host_id: (kind, val)}，只含健康且硬件/外部条件/截止均可承接该任务的候选主机：
      - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0 表示此刻立即可满足）；
      - (1, unk_n)：硬件与外部条件满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住。
    - 排序规则：已知等待档 (0) 严格优于未知时长档 (1)；已知档按 bucket 秒向上分桶（0 保持 0），同桶按 host_id 字典序确定性 tie-break；
      未知档按 (unk_n, host_id) 确定性 tie-break。
    - 现任防抖：从仍在 cands 中的 cur_holders 取最优现任 keep（并发初态双现任时 1 轮收敛到单台）：
      - 若 best 已立即可放行（(0, 0)）而 keep 仍在等待（val > 0 或未知档），不滞回、立即切给 best；
      - 否则若同为已知档且 keep 真实等待 <= best 真实等待 + hyst，或同为未知档，保持 keep 不换；
      - 原机掉线/满盘/闸门/被挡退出 cands 后自动落到剩余最快候选。
    无候选返回 None。"""
    if not cands:
        return None
    b_s = max(1, int(bucket or 60))

    def _score(h):
        kind, val = cands[h]
        if kind == 0:
            w = float(val)
            b = 0 if w <= 0.0 else int(math.ceil(w / b_s)) * b_s
            return (0, b, h)
        return (1, int(val), h)

    best = min(cands, key=_score)
    active_cur = [h for h in (cur_holders or ()) if h in cands]
    if active_cur:
        keep = min(active_cur, key=_score)
        k_kind, k_val = cands[keep]
        b_kind, b_val = cands[best]
        if b_kind == 0 and float(b_val) <= 0.0 and (k_kind != 0 or float(k_val) > 0.0):
            return best
        if k_kind == 0 and b_kind == 0 and float(k_val) <= float(b_val) + float(hyst or 0):
            return keep
        if k_kind == 1 and b_kind == 1:
            return keep
    return best


def list_key(root, jobs):
    """清单比较键，登记、在跑任务与采集共用。"""
    return path_key(list_path(root, jobs))


def same_list(q, root, jobs):
    """登记 q（dict，含 root/jobs）是不是这条清单（ROOT、JOBS）：拼起来规整后是同一个清单文件就算
    （./q.txt、a/../q.txt 与 q.txt 是同一条，#18；ROOT/JOBS 从哪里断开都一样，#77；Windows 路径不区分大小写，#403）。"""
    return bool(q.get("root") and q.get("jobs")) and list_key(q["root"], q["jobs"]) == list_key(root, jobs)


_SENSITIVE_POSIX_ROOTS = (
    "/etc", "/private/etc", "/proc", "/sys", "/dev", "/boot",
    "/bin", "/sbin", "/usr", "/lib", "/lib64",
    "/run", "/var/run", "/private/var/run",
    "/system", "/library", "/applications", "/private/var/db",
)
_SENSITIVE_WIN_TAILS = (
    "/windows", "/program files", "/program files (x86)",
    "/programdata", "/system volume information", "/$recycle.bin",
)
_SENSITIVE_SEGMENTS = frozenset({".ssh", ".gnupg"})


def sensitive_root_reason(path):
    """独立主机与受控队列的清单目录安全底线校验（唯一实现，#422）：
    即使开启 allow_outside_root，仍禁止控制字符、.. 路径穿越、根目录、系统敏感目录与 .ssh/.gnupg 凭据目录。
    安全返回 None，拒绝返回中文原因。"""
    if not isinstance(path, str) or not path.strip():
        return "清单目录路径无效"
    raw = path.strip()
    if any(ord(c) < 32 or c == "\x7f" for c in raw):
        return "清单目录不能包含换行或控制字符"
    if ".." in path_parts(raw):
        return "清单目录不允许包含 .. 路径穿越：%s" % raw
    if is_win_relative(raw):
        return "清单目录不能依赖当前盘符或盘内当前目录"
    norm = norm_path(raw)
    if not norm or norm in (".", "/"):
        return "禁止直接使用系统根目录作为清单目录：%s" % raw
    if norm.startswith("//") and not path_parts(norm):
        return "禁止直接使用网络根目录作为清单目录：%s" % raw
    if WIN_DRIVE_RE.match(norm):
        tail = norm[2:].lower()
        if tail == "/":
            return "禁止直接使用盘符根目录作为清单目录：%s" % raw
        for bad in _SENSITIVE_WIN_TAILS:
            if tail == bad or tail.startswith(bad + "/"):
                return "禁止在敏感系统目录（%s）下运行清单" % norm
    else:
        low = norm.lower()
        for bad in _SENSITIVE_POSIX_ROOTS:
            if low == bad or low.startswith(bad + "/"):
                return "禁止在敏感系统目录（%s）下运行清单" % norm
    for seg in path_parts(norm):
        if seg.lower() in _SENSITIVE_SEGMENTS:
            return "禁止在敏感凭据目录（%s）下运行清单" % seg
    return None


def rewrite_queue_env(base_env, state_dir, logs_dir):
    """重写清单配套 .env 中的 QUEUE_STATE 与 QUEUE_LOGS（看板、SSH 远端脚本与 Agent 共用唯一实现，#422）：
    - 路径先经 norm_path 统一转为正斜杠，彻底避免 Windows 反斜杠在双引号中被 parse_dotenv 解码为 \\r/\\t 等控制字符；
    - 路径含空白字符时用双引号包裹并转义双引号；
    - 保留 base_env 其余变量行，原位替换首次出现的 QUEUE_STATE/QUEUE_LOGS、去除重复项并在缺失时补齐。
    返回 (env_text, norm_state, norm_logs)。"""
    st = norm_path(state_dir)
    lg = norm_path(logs_dir)

    def _fmt(val):
        if any(c.isspace() for c in val) or '"' in val:
            return '"%s"' % val.replace("\\", "\\\\").replace('"', '\\"')
        return val

    if not base_env:
        return "QUEUE_STATE=%s\nQUEUE_LOGS=%s\n" % (_fmt(st), _fmt(lg)), st, lg

    lines, seen_st, seen_lg = [], False, False
    for ln in str(base_env).splitlines():
        if re.match(r"^(?:export\s+)?QUEUE_STATE=", ln):
            if not seen_st:
                lines.append("QUEUE_STATE=" + _fmt(st))
                seen_st = True
            continue
        if re.match(r"^(?:export\s+)?QUEUE_LOGS=", ln):
            if not seen_lg:
                lines.append("QUEUE_LOGS=" + _fmt(lg))
                seen_lg = True
            continue
        lines.append(ln)
    if not seen_st:
        lines.append("QUEUE_STATE=" + _fmt(st))
    if not seen_lg:
        lines.append("QUEUE_LOGS=" + _fmt(lg))
    return "\n".join(lines) + "\n", st, lg


@lru_cache(maxsize=4096)
def is_hold(name):
    """占位任务认定：名字里按词认 hold / pause——开头、结尾，或被 _ . - 或数字隔开。"""
    return bool(HOLD_RE.search(name or ""))


def normalize_hold(name, h):
    """占位只等条件。接管时旧状态和单元回执里的卡与独占也不能带回来。"""
    if not is_hold(name):
        return h
    return dict(h, ngpu=0, scratch=0.0, excl=None, share_gpu=False, gang=None, gn=None, **({"gpus": []} if "gpus" in h else {}))


EVIDENCE_KINDS = ("overrun", "maintenance")


def usage_result(row):
    """转记、重排和作废行只计用量，不能给当前尝试结转结果。"""
    return isinstance(row, dict) and row.get("kind") not in EVIDENCE_KINDS and not any(row.get(k) for k in ("proxy", "requeued", "void", "fenced"))


def usage_unknown(row):
    """明确未知的运行结果不能作为 afterany 的结束证据。"""
    return any(row.get(k) == "unknown" for k in ("st", "status", "rc"))


def job_key(name, project):
    """任务名（可带 项目/ 前缀）→ (项目, 任务)；不带前缀的是 project。
    清单 after= / afterany=（dep_keys）与看板 labmon wait --job 共用。"""
    if "/" in name:
        p, n = name.split("/", 1)
        return p, n
    return project, name


def dep_keys(src, project=None):
    """提取任务依赖键 [(项目, 任务, 是否 afterany)]（唯一实现，去重保序）：支持含 deps/deps_any 的 dict 或原始清单命令 str。"""
    if isinstance(src, str):
        h = job_hints(src)
        deps, deps_any = h["deps"], h["deps_any"]
        proj = project
    elif isinstance(src, dict):
        deps = src.get("deps") or ()
        deps_any = src.get("deps_any") or ()
        proj = src.get("project") if project is None else project
    else:
        return []
    out, seen = [], set()
    for items, any_ok in ((deps, False), (deps_any, True)):
        for a in items:
            p, n = job_key(a, proj)
            k = (p, n, any_ok)
            if k not in seen:
                seen.add(k)
                out.append(k)
    return out


def clean_dep_pairs(ds, *, strict=False):
    """清洗单个任务的依赖对列表为 [[str(p), str(n)], ...]（唯一实现，忽略非法或空项）。"""
    if not isinstance(ds, (list, tuple)):
        return []
    return [[str(x[0]), str(x[1])] for x in ds if isinstance(x, (list, tuple)) and len(x) >= 2 and x[0] and x[1]
            and (not strict or (isinstance(x[0], str) and isinstance(x[1], str)))]


def _clean_dep_map(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for dn, ds in raw.items():
        if isinstance(dn, str) and dn and isinstance(ds, (list, tuple)):
            cds = clean_dep_pairs(ds)
            if cds:
                out[dn] = cds
    return out


def _ne_str(v, default=None):
    return str(v) if isinstance(v, str) and v else default


def clean_dep_lane(ln, *, project=None, host=None, home=None, deps_typed=None):
    """清洗单条依赖车道（todo / deps_board.lanes）为规整 dict（唯一实现）；非法或空 jobs 返回 None。"""
    if not isinstance(ln, dict):
        return None
    proj = _ne_str(ln.get("p") or ln.get("project") if project is None else project)
    jlist = ln.get("jobs")
    if not proj or not isinstance(jlist, (list, tuple)):
        return None
    jobs = [str(x) for x in jlist if isinstance(x, str) and x]
    if not jobs:
        return None
    par = ln.get("par")
    # 可删（#870 滚动升级兼容）：缺 da 与 deps_any 的旧元数据边类型未知，2026-12-22 后可删（docs/concepts.md）
    row = {
        "project": proj,
        "host": _ne_str(ln.get("h") or ln.get("host"), "") if host is None else str(host),
        "jobs": jobs,
        "deps": _clean_dep_map(ln.get("deps")),
        "par": int(par) if isinstance(par, int) and not isinstance(par, bool) and par > 1 else 1,
        "held": _ne_str(ln.get("held")),
        "deps_typed": (bool(ln.get("da")) or bool(ln.get("deps_typed")) if deps_typed is None else bool(deps_typed)) or ("deps_any" in ln),
    }
    if home is not None:
        row["home"] = home
    deps_any = _clean_dep_map(ln.get("deps_any"))
    if deps_any:
        row["deps_any"] = deps_any
    return row


def filter_todo_lanes(todo):
    """过滤 worker status / dep_last 中同时带非空 project 与 jobs 的有效 todo 车道（唯一实现）。"""
    if not isinstance(todo, (list, tuple)):
        return []
    return [ln for ln in todo if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]


# 清单声明的并行数 `# labmon: par=N`（list_par，#147）与 worker 单条清单并行上限
_LIST_PREFIX = r"^[ \t]*#[ \t]*labmon:"
LIST_HEADER = re.compile(_LIST_PREFIX + r".*", re.M)
PAR_RE = re.compile(_LIST_PREFIX + r".*?(?<![\w-])par=(\d+)", re.M)
PER_HOST_RE = re.compile(r"(?<![\w-])per_host\b(?:=([^\s]*))?")
PAR_MAX = 32
NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def list_par(text, max_par=PAR_MAX):
    """清单声明的并行数（唯一实现，#147、#706）：清单里一行 `# labmon: par=N`（位置不限，取第一处），
    限制在 1..max_par；没写或写错返回 1。worker 与队列工具共用唯一实现。"""
    m = PAR_RE.search(text or "")
    return min(int(max_par), max(1, int(m.group(1)))) if m else 1


def check_per_host(value):
    """写入值允许 0 清除，清单中只保存正整数。"""
    if type(value) is not int or not 0 <= value <= PAR_MAX:
        raise ValueError("per_host 必须是 0..%d 的整数" % PAR_MAX)
    return value


def list_per_host(text):
    """只识别清单注释。错误声明不能按无限制放行。"""
    if not text or "per_host" not in text:
        return None
    found = [m.group(1) for h in LIST_HEADER.finditer(text) for m in PER_HOST_RE.finditer(h.group())]
    if not found:
        return None
    if len(found) != 1 or not re.fullmatch(r"[0-9]+", found[0] or "") or not 1 <= int(found[0]) <= PAR_MAX:
        raise ValueError("清单 per_host 只能声明一次，值为 1..%d 的整数" % PAR_MAX)
    return int(found[0])


def per_host_full(limit, running_n):
    return limit is not None and running_n >= limit


def per_host_wait(limit, running_n):
    return "本机这条清单已跑满 %d/%d 行，等本机任务收尾。其他主机仍可接单。" % (running_n, limit)


def gang_quota_conflict(limit, count):
    return "同机同清单要齐启 %d 行，超过 per_host=%d" % (count, limit) if per_host_full(limit, count - 1) else None


def parse_job_lines(text):
    """解析清单正文中所有有效任务行（唯一实现，#725）：跳过空行、# 注释行与没有 | 的行。
    返回 [(行下标, 任务名, 原始命令含行尾提示, 原始整行), ...]，供 parse_jobs 与 worker.ops 共用。"""
    out = []
    for idx, line in enumerate((text or "").splitlines()):
        if line.strip() and not line.lstrip().startswith("#") and "|" in line:
            name, cmd = line.split("|", 1)
            out.append((idx, name.strip(), cmd, line))
    return out


def parse_jobs(text):
    """解析清单正文为 [(名称, 原始命令含行尾提示)]（唯一实现，#706）：直接委托 parse_job_lines。
    worker 与队列工具共用唯一实现。"""
    return [(nm, cmd) for _, nm, cmd, _ in parse_job_lines(text)]


def job_body(cmd):
    """清单行的命令正文（去掉行尾 # 提示，唯一实现，#706 / #1171）：识别单双引号与反斜杠转义（含转义空白 `\\ #`），绝不误切命令正文。"""
    return _job_parts(cmd or "")[0]


def _job_parts(s):
    """沿用尾注边界，无尾注时兼容引号外独立的旧卡数提示。"""
    inline = quote = None
    escaped = False
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch.isspace():
            if s.startswith("#", i + 1):
                return s[:i], None
            if inline is None and s.startswith("gpus=", i + 1):
                inline = re.compile(r"gpus=([0-9]+)(?=$|[\s,;])").match(s, i + 1)
    return s, inline


def _resource_hints(s):
    body, inline = _job_parts(s)
    tail = s[len(body):]
    return tail, gpu_count([inline.group(1)] if inline else gpu_count_hint(tail))


def inject_tail_hint(line, key, val):
    """安全向清单行（`name|cmd` 或裸 `cmd`）的行尾注释追加提示（唯一实现，#1171）：
    仅通过 job_body()/job_hints() 识别真实行尾注释；已有合法同名提示则原样返回，已有非法/零值同名提示则就地替换。"""
    s = (line or "").strip()
    if not s or not key or val is None:
        return s
    head, sep, cmd = s.partition("|")
    target = cmd if sep else head
    h = job_hints(target)
    if h.get(key) is not None:
        return s
    body = job_body(target)
    tail = target[len(body):]
    pat = r"(?<![\w-])%s=[^\s,;]+" % re.escape(str(key))
    if tail and re.search(pat, tail):
        new_cmd = body + re.sub(pat, "%s=%s" % (key, val), tail)
    elif tail:
        new_cmd = "%s %s=%s" % (target.rstrip(), key, val)
    else:
        new_cmd = "%s # %s=%s" % (target.rstrip(), key, val)
    return "%s|%s" % (head, new_cmd) if sep else new_cmd


RUN_FIELDS = ("natural_t1", "timeout_at", "timeout_risk", "truncated", "timeout_kind", "pool_max_job_min", "overrun_at", "overrun_risk")


def run_identity(job):
    return {k: job[k] for k in ("attempt", "attempt_id", "generation") if job.get(k) is not None}


def run_fields(y, skew: float = 0):
    """只换算绝对时刻，分钟数、布尔标志和超时类型保持原值。"""
    out = {k: y[k] for k in RUN_FIELDS if k in y}
    if skew:
        for k in ("natural_t1", "timeout_at", "overrun_at"):
            if _fin(out.get(k)):
                out[k] -= skew
    return out


def effective_excl(ngpu, excl=None, share_gpu=False):
    """统一判定任务有效独占模式（唯一实现，#889）：
    - 显式 exclusive=none 或 share_gpu=True：放开拼卡，返回 None；
    - 显式 gpu / host：保持原值；
    - 未显式放开且 ngpu >= 2：默认整卡独占 "gpu"（防多卡模型并行被打碎与拼卡干扰，自动走 excl_hold 预约排空）；
    - 其余（ngpu <= 1）：返回 None。"""
    if share_gpu or excl == "none" or (ngpu == 0 and excl == "gpu"):
        return None
    if excl in ("gpu", "host"):
        return excl
    return "gpu" if (ngpu is not None and int(ngpu) >= 2) else None


def solo_gpu(use):
    """同卡只见过保活时，整卡利用率仍可作为单跑样本。"""
    return all(x == "GPU 保活" for x in use.get("with_gpu") or ())


def _positive_util(value):
    return min(100.0, float(value)) if value is not None and _fin(value) and value > 0 else None


def job_util(j):
    """单跑算力百分比。推演值、历史估计优先，实测须排除同卡干扰。"""
    known = _positive_util(j.get("util")) or _positive_util((j.get("est") or {}).get("util"))
    if known is not None:
        return known
    u = j.get("use") or {}
    measured = _positive_util(u.get("util_mean"))
    if measured is not None and (u.get("conc") or 1.0) <= 1.05 and solo_gpu(u):
        return measured
    return None


def card_share(ngpu, vram, excl, card, ncards, util=None):
    """待放行和旧状态按显存与算力的较大占比预记。缺显存估值仍记整卡（#889）。"""
    if excl == "host":  # 即使未绑定 GPU，整机独占仍挡住全部卡。
        return float(ncards)
    if not ngpu:
        return 0.0
    if excl == "gpu" or not card or not vram or vram <= 0:
        return float(ngpu)
    return ngpu * max(min(1.0, vram / card), (_positive_util(util) or 0.0) / 100.0)


def allocated_cards(j, all_cards):
    """任务当前占用的卡，份额分摊与占卡采样共用。"""
    if j.get("hold") or is_hold(j.get("name")) or j.get("ext") or (j.get("use") or {}).get("sus_on") or j.get("vrel"):
        return ()
    cards = j.get("gpus") or ()
    return (all_cards or cards) if j.get("excl") == "host" else cards


def _split_card(rows, full, live, rates_only=False):
    """逐卡先给未知任务分剩余算力，再按主资源权重分摊。"""
    active = sum(eligible for *_, eligible in rows) if full else 0
    if rates_only:
        for key, _, _, _, eligible in rows:
            yield key, 0.0, _card_rate(active, eligible)
        return
    shared = sum(not exclusive for _, _, _, exclusive, _ in rows)
    residual = 0.0
    if full:
        unknown = sum(u is None and not exclusive for _, _, u, exclusive, _ in rows)
        if unknown:
            cap = min(100.0, max(0.0, float(live))) if _fin(live) else 100.0
            known = sum(u or 0.0 for _, _, u, _, _ in rows)
            residual = max(0.0, cap - known) / unknown
    weights, total = [], 0.0
    for key, vram, util, exclusive, eligible in rows:
        w = 1.0 if exclusive else max(vram, (util or residual) / 100.0)
        if not w:
            w = 1.0 / shared
        weights.append((key, w, _card_rate(active, eligible)))
        total += w
    scale = total if full or shared < len(rows) else max(1.0, total)
    for key, w, rate in weights:
        yield key, w / scale, rate


def _card_rate(active, eligible):
    return 1.0 / active if eligible and active >= 2 else 1.0


def _vram_estimate(j, u, vb):
    est = ((j.get("est") or {}).get("vram") or 0) * 1024
    cards = j.get("gpus")
    if not vb and cards and est <= 0:
        return (u.get("vram") or 0) / len(cards)
    return est


def _vram_share(totals, card, est, vb):
    total = totals.get(card, 0)
    mb = est if est > 0 else vb.get(card, 0)
    return mb / total if mb > 0 and total > 0 else 0.0


def _can_compensate(j, u, vb, card, totals, exclusive):
    return card in totals and not exclusive and j.get("ngpu") != 0 and u.get("vram") != 0 and (not vb or vb.get(card, 0) > 0)


def gpu_accounting(jobs, gpus, *, full=None, live_util=None, compensate=True, rates_only=False):
    """以任务对象 id 为键，逐卡分摊后合计。估值用 GiB，实测与卡容量用 MiB。"""
    totals, saturated = {}, set(full or ())
    for g in gpus:
        totals[g["uuid"]] = g.get("total") or 0
        if g.get("unacct_busy") or g.get("unacct_kind") == "external":
            saturated.discard(g["uuid"])
    by_card, out, rates = {}, {}, {}
    for j in jobs:
        key, u = id(j), j.get("use") or {}
        rates[key] = []
        if not rates_only:
            out[key] = 0.0
        allocated = allocated_cards(j, totals)
        if not allocated:
            continue
        vb = u.get("vram_by") or {}
        est = 0 if rates_only else _vram_estimate(j, u, vb)
        exclusive = j.get("excl") in ("gpu", "host")
        util = None if exclusive or rates_only else job_util(j)
        for card in allocated:
            share = 0.0 if rates_only else _vram_share(totals, card, est, vb)
            # 有实测空跑证据时不参与补偿，公平份额仍沿用原权重。
            eligible = _can_compensate(j, u, vb, card, totals, exclusive)
            by_card.setdefault(card, []).append((key, share, util, exclusive, eligible))
    for card, rows in by_card.items():
        for key, share, rate in _split_card(rows, card in saturated, (live_util or {}).get(card), rates_only):
            if not rates_only:
                out[key] += share
            rates[key].append(rate if compensate else 1.0)
    return out, {k: max(0.5, sum(v) / len(v)) if v else 1.0 for k, v in rates.items()}


def gpu_shares(jobs, gpus, *, full=None, live_util=None):
    return gpu_accounting(jobs, gpus, full=full, live_util=live_util)[0]


UNSPLIT_VRAM = ("unknown", "card_only")
UNVERIFIED_VRAM = UNSPLIT_VRAM + ("unavailable",)


def unacct_busy_cards(st, *, maintenance=True):
    """开启共享放行仍保留外部占卡。维护排空还须拦下无法核实归属的卡。"""
    busy = set((st.get("room") or {}).get("unacct") or ())
    busy.update(g.get("uuid") for g in (st.get("info") or {}).get("gpus") or ()
                if g.get("unacct_busy") or (maintenance and g.get("unacct_kind") in UNVERIFIED_VRAM))
    return busy


def admission_info(info: dict, gpu_procs_ok=None) -> dict:
    """旧卡和进程不可核实的卡只供展示。保留阻断标记，零卡整机独占也要核实。"""
    if info.get("gpus_stale") or info.get("gpu_error") or gpu_procs_ok is False:
        return dict(info, gpus=[], gpu_blocked=True)
    return info


def gpu_model(info):
    return (info.get("gpus") or [{}])[0].get("name")


def k_now(cards, jobs):
    """准入前按最空的卡估同卡并行数，fit 还计入本次假设开的车道。"""
    return min((1 + sum(c["uuid"] in (j.get("gpus") or ()) for j in jobs if not is_hold(j["name"])) for c in cards), default=1)


def host_cards(info, ngpu, vram_gib, excl, util=None):
    gs = info.get("gpus") or []
    return card_share(ngpu, vram_gib, excl, min((g.get("total") or 0) for g in gs) / 1024 if gs else None, len(gs), util)


def _fin(v):
    """严格判断有限非布尔数值。"""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _norm_cr_spec(raw):
    """规范化参考并发度规格（唯一实现，支持标量或按并发档映射，#962）：
    全档为 1.0 返回 None；全档恒定 >1.05 返回标量 float；各档存在差异返回紧凑 {int_k: float}（缺失档按键 1 或 1.0）。"""
    if isinstance(raw, dict):
        v1 = raw.get(1) if 1 in raw else raw.get("1", 1.0)
        cr1 = round(min(float(CONC_MAX), float(v1)), 2) if (_fin(v1) and float(v1) > 1.05) else 1.0
        out = {}
        for rk, rv in raw.items():
            if not (isinstance(rk, int) and not isinstance(rk, bool) or (isinstance(rk, str) and rk.isdigit())):
                continue
            ki = int(rk)
            if not (2 <= ki <= CONC_MAX) or not _fin(rv):
                continue
            vf = round(min(float(CONC_MAX), float(rv)), 2) if float(rv) > 1.05 else 1.0
            if abs(vf - cr1) > 1e-6:
                out[ki] = vf
        if not out:
            return cr1 if cr1 > 1.05 else None
        if cr1 > 1.05:
            out[1] = cr1
        return out
    return round(min(float(CONC_MAX), float(raw)), 2) if (_fin(raw) and float(raw) > 1.05) else None


JOINT_ERRORS = {
    "model": "联合清单不支持 gpu 型号限制，请按池限定",
    "profile": "缺少显存画像，请填写每卡 vram",
}


STOP_LEASE, STOP_KILL, STOP_TIMEOUT, STOP_OOM = "lease_stop", "kill", "timeout", "oom"
STOP_REASONS = (STOP_LEASE, STOP_KILL, STOP_TIMEOUT, STOP_OOM)


def stop_reason(j, oom, requeue):
    """只记本次实际发出的停止或已确认的 OOM。失效认领和作废行只留用量。"""
    if j.get("fenced") or j.get("void") or j.get("squeeze") or j.get("state_gone"):
        return None
    if oom in ("ram", "vram"):
        return STOP_OOM
    if j.get("timeout_hit"):
        return STOP_TIMEOUT
    # 未重排单元没有退出码，原有估时一直采信这类行，不能借记证据改变样本集。
    if not j.get("stopping") or (j.get("kind") == "slot" and not requeue):
        return None
    reason = j.get("stop_reason")
    if reason == STOP_LEASE:
        return reason if requeue and not j.get("gang_stop") else None
    return reason if reason in (STOP_KILL, STOP_TIMEOUT) else None


def exit_ok(h):
    """资源峰值沿用原退出码口径，包括响应停止后正常退出的进程。"""
    return h.get("kind") not in EVIDENCE_KINDS and h.get("fail_reason") != "timeout" and (h.get("rc") == "0" or (h.get("rc") is None and h.get("kind") == "slot"))


def ran_ok(h):
    """成功耗时不含中断，即使进程响应停止后返回了 0。"""
    return exit_ok(h) and not h.get("requeued") and h.get("stop_reason") not in STOP_REASONS


def hist_keys(h, kinds, proj):
    bn = base_name(h.get("name") or "") if "name" in kinds or "tag_name" in kinds else None
    out = []
    for kind in kinds:
        if kind == "tag_name":
            out.append(("tag_name", proj, h.get("tag"), bn))
        elif kind == "tag":
            out.append(("tag", proj, h.get("tag")))
        elif kind == "name":
            out.append(("name", proj, bn))
        else:
            out.append(("queue", h.get("root"), h.get("queue")))
    return out

def _entry_args(body, nested=False):
    try:
        args = shlex.split(body)
    except ValueError:
        return [body]
    for i, arg in enumerate(args):
        if not INTERP.match(posixpath.basename(arg)):
            continue
        script = script_arg(args[i:], "")
        if not script:
            continue
        entry, start = script
        rest = args[i+start:]
        if entry == "-c" and rest:
            if not nested and posixpath.basename(arg).endswith("sh"):
                return _entry_args(rest[0], True) + rest[1:]
            return rest
        return [entry] + rest
    for i, arg in enumerate(args):
        if arg.endswith((".py", ".sh")):
            return [posixpath.normpath(arg)] + args[i+1:]
    while args and ("=" in args[0] or args[0] in ("env", "exec")):
        args.pop(0)
    return [""] + args if args else []


def command_sig(r):
    """只存摘要。脚本或模块作拒入依据，放行还要核对实际参数。"""
    if r.get("cmd_sig") or not r.get("cmd"):
        return r.get("cmd_sig")
    args = _entry_args(job_body(r["cmd"]))
    if not args:
        return
    # 保留参数边界，只忽略种子编号。不同规模的成功样本不能给新参数背书。
    key = re.sub(r"\0--seed(?:=|\0)\d+(?=\0|$)", "", "\0".join(args))
    entry = posixpath.basename(args[0]) or key
    return sync_content_hash(entry)[:20] + "." + sync_content_hash(key)[:20]


def trial_owners(pol):
    """直接认领读看板原始 owner，常驻调度读其规范化后的 own。"""
    own = pol.get("own", pol.get("owner"))
    return own if isinstance(own, dict) else {}


def trial_owner(r):
    return "@" + r["fair_owner"] if r.get("fair_owner") else r.get("project")


def admit_keys(r, sig=None):
    if r.get("project"):
        for k in hist_keys(r, ("name", "tag"), r["project"]):
            if k[2]:
                yield k
        sig = sig or command_sig(r)
        if sig:
            script = sig.split(".")[0]
            yield "script", r["project"], script
            if r.get("fair_owner"):
                yield "script", trial_owner(r), script


def sample_end(h):
    """可归属、有效的实跑样本结束时间。成功与中断分别判定。"""
    m = h.get("min")
    if not (_fin(m) and m > 0 and h.get("name") and h.get("project")) or any(
            h.get(k) for k in ("fenced", "void", "oom")) or is_hold(h["name"]):
        return None
    t = h.get("t1") or h.get("e") or 0
    return t if _fin(t) else None


def keep_recent(rows, t, value):
    """按结束时刻保留最近 HIST_N 次，允许乱序追加。"""
    i = len(rows)
    while i and rows[i-1][0] > t:
        i -= 1
    rows.insert(i, (t, value))
    if len(rows) > HIST_N:
        rows.pop(0)


def limit_pool(job):
    """单池代领归来源池，联合清单和直投归开跑时的执行池。"""
    source = (job.get("q") or job).get("shared")
    return source if source and source != DOMAIN else job.get("pool")


def trial_family(h):
    return base_name(h.get("name") or ""), (command_sig(h) or "").split(".")[0]


def trial_event(h, t, kind):
    return t, h.get("host"), h.get("project"), h.get("name"), kind


def _record_trial(trials, h, t):
    """按开跑归属计数。维护只记窗口，不捏造超限分钟。"""
    pool = limit_pool(h)
    if not pool or h.get("migration"):
        return
    events = trials.setdefault(pool, {}).setdefault(trial_owner(h), {})
    events[trial_event(h, t, h["kind"])] = trial_family(h)


def _admit_sample_minutes(h, overrun):
    if not overrun:
        if not ran_ok(h):
            return None
        # 准入用等效独跑分钟；min 四舍五入到 0.1 分钟，物理下界留 0.05 分钟舍入容差。
        equiv, wall = h.get("equiv_run_min"), h.get("min")
        if _fin(equiv) and equiv > 0 and (not _fin(wall) or wall <= 0 or equiv >= max(0.0, wall - 0.05) * 0.5):
            return equiv
        return wall
    limit, m = h.get("pool_max_job_min"), h.get("equiv_run_min")
    if not (active_limit(limit) and _fin(m)):
        return None
    if h.get("migration"):
        # 预测不冒充实跑。接手池上限等于预测值时仍可准入。
        move = h["migration"]
        projected = move.get("projected_min") if isinstance(move, dict) else None
        return projected if _fin(projected) and projected > limit else None
    if m >= limit:
        return max(m, limit) + max(1e-9, limit * 2**-52)


def add_admit_sample(groups, h, trials=None):
    """超限只记准入下界，不作为成功时刻，也不清除租约中断下界。"""
    if h.get("kind") == "maintenance" and trials is not None:
        if active_limit(h.get("pool_max_job_min")) and _fin(h.get("t1")):
            _record_trial(trials, h, h["t1"])
        return
    overrun = h.get("kind") == "overrun"
    minutes = _admit_sample_minutes(h, overrun)
    if minutes is None:
        return None
    t = sample_end(dict(h, min=minutes) if overrun else h)
    if t is not None:
        if overrun and trials is not None:
            _record_trial(trials, h, h.get("overrun_at") if _fin(h.get("overrun_at")) else t)
        sig = command_sig(h)
        for k in admit_keys(h, sig):
            keep_recent(groups.setdefault(k, []), t, (minutes, overrun, sig))
    return None if overrun else t


def admit_minutes(groups, r, deps=None, evidence=None):
    """准入取最大值。标签和不同参数的成功只约束上限，旧记录按基础名认实测。"""
    m = r.get("est_min")
    value = m if _fin(m) and m > 0 else 0
    known, lower = False, 0
    sig = command_sig(r)
    for k in admit_keys(r, sig):
        if deps is not None:
            deps.add(k)
        for _, (minutes, overrun, prior) in groups.get(k, ()):
            value = max(value, minutes)
            if overrun:
                lower = max(lower, minutes)
            elif k[0] != "tag" and (not prior or prior == sig):
                known = True
    if evidence is not None:
        evidence.update(known_short=known, admit_overrun_min=lower)
    return value or None


def policy_wait(row):
    return row.get("code") in (*JOB_LIMIT_CODES, CANARY_WAIT, "job_policy")


def active_limit(value):
    """配置、代领、运行与推演共用有效限长。0 是联合授权里的不限时哨兵。"""
    return value if type(value) is int and 0 < value < 2**53 else None


def job_limit_hit(limit, exempt, hold, admit_min):
    if not active_limit(limit) or exempt or hold:
        return None
    if not _fin(admit_min) or admit_min <= 0:
        return "job_time_unknown"
    if admit_min > limit:
        return "job_too_long"
    return None


def limit_revision(d):
    """主机和代领来源的有效规则摘要，不含续期时间。"""
    def rule(c):
        return (c.get("pool"), c.get("max_job_min"), c.get("job_limit_exempt_projects"))
    return sync_content_hash([rule(d), [rule(c) for c in d.get("claim") or () if active_limit(c.get("max_job_min"))]])[:24]


def valid_limit(d, now):
    if not isinstance(d, dict) or not isinstance(d.get("claim", []), list) or not all(
            isinstance(c, dict) for c in d.get("claim", [])):
        return False
    exp = d.get("job_limit_until")
    if not _fin(exp) or exp <= now or d.get("job_limit_revision") != limit_revision(d):
        return False
    for c in [d] + list(d.get("claim") or ()):
        if c.get("max_job_min") is None or type(c.get("max_job_min")) is int and c["max_job_min"] == 0:
            continue
        m, ps = c["max_job_min"], c.get("job_limit_exempt_projects")
        if not (active_limit(m) and isinstance(ps, list) and all(isinstance(p, str) for p in ps)):
            return False
    return True


def limit_view(pol, status=False):
    """只转发推演所需的规则。"""
    fields = ("max_job_min", "job_limit_exempt_projects", "trial_paused", "trial_serial", "trial_bans", "limit_pool_id")
    view = {k: pol[k] for k in ("job_limit_revision", "job_limit_error") if k in pol}
    if active_limit(pol.get("max_job_min")):
        view.update({k: pol[k] for k in fields if k in pol})
        if pol.get("pool"):
            view["limit_pool_id"] = pol["pool"]
    sources = [{k: c[k] for k in ("pool", *fields) if k in c}
               for c in pol.get("claim") or pol.get("job_limit_sources") or () if active_limit(c.get("max_job_min"))]
    if sources:
        view["job_limit_sources" if status else "claim"] = sources
    return view


def job_policy(pol, q):
    """借用代领指定单池时继承来源，域任务按执行机。"""
    source = (q or {}).get("shared")
    if source and source != DOMAIN and source != pol.get("pool"):
        for c in pol.get("claim") or pol.get("job_limit_sources") or ():
            if c.get("pool") == source:
                return c
    return pol


def limit_exempt(rule, project):
    return project in rule.get("job_limit_exempt_projects", ())


def run_limits(pol, r, q=None):
    """只在放行时冻结执行池或代领来源池的准入上限。"""
    rule = job_policy(pol, q or r.get("q") or r)
    exempt = r.get("hold") or is_hold(r.get("name")) or limit_exempt(rule, r.get("project"))
    return {"pool_max_job_min": None if exempt else active_limit(rule.get("max_job_min"))}


def excluded_pools(move):
    return (move["from_pool"], *move.get("previous_pools", ()))


def excluded_here(rule, pools):
    return (rule.get("pool") or rule.get("limit_pool_id")) in pools


def trial_banned(rule, r, project):
    bans = rule.get("trial_bans", {}).get(project)
    return bans and not r.get("known_short") and any(k and k in bans for k in trial_family(r))


def job_block(pol, r, project=None, q=None):
    rule = job_policy(pol, q or r.get("q") or r)
    if pol.get("job_limit_error"):
        return "job_policy"
    project = project or r.get("project")
    limit = active_limit(rule.get("max_job_min"))
    if not limit or limit_exempt(rule, project) or r.get("hold") or is_hold(r.get("name")):
        return
    if excluded_here(rule, r.get("excluded_pools", ())):
        return "job_too_long"
    if trial_banned(rule, r, project):
        return "job_too_long"
    code = job_limit_hit(limit, False, False, r.get("admit_min", r.get("est_min")))
    if not code and r.get("known_short") is False and project in rule.get("trial_paused", ()):
        return CANARY_WAIT
    return code


def joint_spec(h, est=None):
    """联合规格。前两项保留卡数和声明下限，只有限制型号或需要画像时附加判定。"""
    count, floor = h["ngpu"], h.get("vram") or 0
    gpu = h.get("gpu")
    if h.get("gpu_conflict") or (isinstance(gpu, str) and gpu.lower() not in ("", "cpu", "none")):
        return [count, floor, "model"]
    if count and not floor:
        state = "unknown" if est is None else "history" if est.get("vram") else "profile"
        return [count, floor, state, h.get("tag")]
    return [count, floor]


def hint_error(h, joint=False):
    if joint and joint_spec(h)[2:3] == ["model"]:
        return JOINT_ERRORS["model"]
    return h.get("gpu_error") or h.get("scratch_error")


def _limit_spec(n, h):
    extra = {}
    if "known_short" in h:
        extra["known_short"] = h["known_short"]
    if h.get("timeout_min"):
        extra["timeout_min"] = h["timeout_min"]
    q_meta = h.get("q")
    if h.get("cmd_sig"):
        extra["cmd_sig"] = h["cmd_sig"]
    if q_meta and n in q_meta.get("_moves", {}):
        move = q_meta["_moves"][n]["row"]["migration"]
        extra["excluded_pools"] = excluded_pools(move)
    return extra


def job_spec(info, n, h, est, dur, durk=None, cut=None, v_tail=None, c_ref=1.0):
    """构造准入核心 place 认的任务规格 dict（as_job 与推演队列共用，含 dur/durk/cut/util/c_ref/v_tail/deps/gang）。"""
    hold = is_hold(n)
    if hold:
        h = normalize_hold(n, h)
    share_gpu = bool(h.get("share_gpu") or h.get("excl") == "none")
    excl = effective_excl(h["ngpu"], h.get("excl"), share_gpu)
    extra = _limit_spec(n, h)
    q_meta = h.get("q")
    ngpu = h["ngpu"]
    if isinstance(q_meta, dict) and q_meta.get("joint") and not hold:
        spec = joint_spec(h, est)
        if ngpu:
            extra["vram_floor"] = spec[1]
        if len(spec) > 2 and spec[2] in JOINT_ERRORS:
            extra["joint_error"] = JOINT_ERRORS[spec[2]]
    u_val = _positive_util(est.get("util")) if isinstance(ngpu, int) and ngpu > 0 else None
    cr_val = _norm_cr_spec(c_ref) if isinstance(ngpu, int) and ngpu > 0 else None
    if h.get("gpu_error"):
        extra["joint_error"] = h["gpu_error"]
    if h.get("scratch_error"):
        extra["scratch_error"] = h["scratch_error"]
    return {**extra, "scratch": h.get("scratch", 0.0), "admit_min": h.get("admit_min", h.get("est_min")), "name": n, "ngpu": h["ngpu"], "vram": est["vram"], "src": est["src"], "ram": est["ram"], "ram_src": est["ram_src"], "excl": excl,
            "share_gpu": share_gpu, "cpus": 0 if hold else est["cpus"], "cpu_src": est["cpu_src"],
            "tag": h["tag"], "dur": dur, "durk": durk, "cut": dur and dur * DUR_MARGIN if cut is None else cut, "hold": hold, "deps": h["deps"], "deps_any": h["deps_any"], "gang": h.get("gang"),
            **({"util": u_val} if u_val is not None else {}),
            **({"c_ref": cr_val} if cr_val is not None else {}),
            **({"v_tail": v_tail} if (not excl and h["ngpu"] == 1 and _fin(v_tail)) else {}),
            "cards": 0.0 if hold else host_cards(info, h["ngpu"], est["vram"], excl, u_val)}


def fits_before(t, dur_min, until, m=DUR_MARGIN):
    """回填与截止：从 t 起跑、预计 dur_min 分钟（再乘 m）能在 until 前跑完。不知道时长或 until 的不算。
    回填按预计时长 × DUR_MARGIN；截止前的准入传已含余量的 cut（duration 的 cut，cut_min）、m=1（#139）。"""
    return until is not None and dur_min is not None and t + dur_min * m * 60 <= until


def allowed_projects(pol, restricted):
    """受限主机未收到名单时拒绝全部项目，显式下发空值表示管理员不限。"""
    ap = pol.get("allowed_projects", [] if restricted else None)
    return set(ap) if isinstance(ap, list) else None


def project_hit(allowed, project):
    if allowed is not None and project not in allowed:
        return "owner", "项目 %s 不在当前持有人允许范围内，拒绝放行" % (project or "?")


def _deadline(o):
    return o["at"], o.get("target") in ("borrow", "lease")


def cutoff(overrides):
    """最早截止时刻；只有所有截止都允许无估时任务时才放。"""
    ds = [_deadline(o) for o in overrides if o.get("kind") == "deadline" and o.get("at")]
    return (min(ds)[0], all(allow for _, allow in ds)) if ds else None


def renew_resume(overrides, window):
    """仅匹配本期自动续租的无目标截止。并存硬截止时保留原限制。"""
    if not window:
        return None
    ds = [o for o in overrides if o.get("kind") == "deadline"]
    if len(ds) == 1 and not ds[0].get("target") and ds[0].get("at") == window[0] and ds[0].get("until"):
        return window[1]


def cut_block(t, cut, minutes, *, known=True):
    """恰好跑完允许。只有实跑下界时，仍须满足截止对已知估时的要求。"""
    at, allow = cut
    return t >= at or (not allow and (not known or minutes is None)) or (minutes is not None and not fits_before(t, minutes, at, 1))


def target_pause_view(rule, own):
    """仅向本人展示授权项目。原因里提及未授权白名单项目时隐藏整段原因。"""
    allowed = [p for p in rule["allow_projects"] if p in own]
    reason = rule.get("reason") or ""
    if any(p in reason for p in rule["allow_projects"] if p not in own):
        reason = "原因已隐藏"
    visible = {k: rule[k] for k in ("kind", "scope", "target", "until", "claim_only") if k in rule}
    return dict(visible, allow_projects=allowed, allowed_for_me=bool(allowed), reason=reason, by=None)


def pause_scope(q):
    """联合行受实际消费池的暂停约束，逻辑来源仍为域。"""
    return (q.get("_grant") or {}).get("pool") or q.get("shared")


def target_pause_hit(overrides, project, now, shared=None):
    """同一台可能同时受池与主机暂停约束。无限期优先，否则返回最晚解除的限制。"""
    return max((o for o in overrides if o.get("kind") == "target_pause"
                and (not o.get("claim_only") or o["claim_only"] == shared)
                and (not o.get("until") or now is None or o["until"] > now)
                and project not in o["allow_projects"]),
               key=lambda o: o.get("until") or float("inf"), default=None)


def override_code(hit):
    """指令命中后在 waiting 与 todo 中使用同一阻塞码。"""
    if hit:
        return "pool_pause" if hit["kind"] == "target_pause" else hit["kind"]


def override_hit(overrides, project, now, minutes=None, *, known=True, kinds=None, guest_block=None, shared=None,
                 skip_deadline=False, forecast=False):
    """返回首条阻挡指令。保留不同指令间的位置，截止之间按时刻、严格者优先；now=None 跳过截止（占位）。"""
    overrides = tuple(overrides)
    if not kinds or "target_pause" in kinds:
        hit = target_pause_hit(overrides, project, now, shared)
        if hit and not (forecast and hit.get("until")):
            return hit
    if skip_deadline:
        now = None
    deadlines = None
    for o in overrides:
        k = o.get("kind")
        if kinds and k not in kinds:
            continue
        if k == "drain" or (k == "pause" and o.get("target") == project):
            return o
        if k == "guest":
            ps = guest_projects(o)
            if guest_block or (ps and project not in ps):
                return o
        if k == "deadline" and now is not None and o.get("at"):
            if deadlines is None:
                deadlines = iter(sorted((x for x in overrides if x.get("kind") == k and x.get("at")), key=_deadline))
            dl = next(deadlines)
            if cut_block(now, _deadline(dl), minutes, known=known):
                return dl


def guest_projects(o):
    return [x for x in (o.get("target") or "").split(",") if x]


SHM_MIN_GIB = 2.0
ANTI_FRAG_WAIT_S = 30.0


def card_fit_rank(host_ngpus, need_ngpu):
    """异构卡数混池单卡/多卡反碎片装箱排序键（core.py、forecast.py、fit.py 唯一实现，#889）：
    - 纯 CPU 任务（need_ngpu <= 0）：不区分卡数，返回 (0, 0)；
    - 要卡任务：能装下 need_ngpu 的主机按总卡数升序优先（1 卡机 < 2 卡机 < 4 卡机），装不下的排后。"""
    need = int(need_ngpu or 0)
    if need <= 0:
        return (0, 0)
    n = int(host_ngpus or 0)
    return (0, n) if n >= need else (1, n)


def host_pref_ready(pol, caps):
    """联合推演保留原落点时需能识别执行池。"""
    return bool(pol and pol.get("pool"))


def host_fit_rank(host_ngpus, need_ngpu, *, pol=None, project=None, joint=False):
    """推演按两段键比较原落点，所有池同档。"""
    return 0, card_fit_rank(host_ngpus, need_ngpu)


def shm_small_warn(rootfs, ngpu=None, running=None):
    """容器 /dev/shm 容量过小（< SHM_MIN_GIB）且存在多卡任务时的唯一中文预警（#889，防范 NCCL SHM SIGBUS）。
    - rootfs：info.rootfs 字典（读取 shm_total，单位 GiB）；
    - ngpu：当前待启动/评估任务的用卡数；
    - running：当前运行中任务列表（任一非占位任务占 >=2 张卡即触发）。
    不满足预警条件返回 None。"""
    if not isinstance(rootfs, dict):
        return None
    tot = rootfs.get("shm_total")
    if not isinstance(tot, (int, float)) or isinstance(tot, bool) or tot <= 0 or tot >= SHM_MIN_GIB:
        return None
    has_multi = bool(ngpu is not None and int(ngpu) >= 2)
    if not has_multi and running:
        for j in running:
            if not isinstance(j, dict) or is_hold(j.get("name")):
                continue
            gn = len(j.get("gpus") or ()) or int(j.get("gpu_n") or j.get("ngpu") or 0)
            if gn >= 2:
                has_multi = True
                break
    if not has_multi:
        return None
    return "容器 /dev/shm 仅 %.2f GiB（低于 %.0f GiB），多卡 NCCL/DataLoader 易触发 SIGBUS 崩溃；建议调大 --shm-size 或设 NCCL_SHM_DISABLE=1" % (float(tot), SHM_MIN_GIB)


def cfs_exempt_lane(th, project, running_names):
    """判定容器 CFS 限流是否可对本清单的纯空 GPU 卡豁免放行（core.py 与 forecast.py 唯一实现，#889）：
    仅当限流明确归因到其他任务超核（over 非空、无显著外部 other 抢核、且本清单在跑任务未超核）时返回 True；
    未归因（over 为空）、外部进程抢核（other 为 True 或 >= 1.0 核）或本清单自身超核一律保守返回 False。"""
    if not isinstance(th, dict):
        return False
    over = th.get("over") or ()
    if not over:
        return False
    oth = th.get("other")
    if oth is True or (isinstance(oth, (int, float)) and not isinstance(oth, bool) and oth >= 1.0):
        return False
    return not any(
        isinstance(o, dict) and o.get("project") == project and o.get("name") in running_names
        for o in over
    )


def ext_other_vram_mb(other_mb, unacct_mb=0.0, unacct_busy=False):
    """扣除未归因非活跃底噪（busy=False 的 unacct_mb）后的有效外部显存占用（MB；pure.ext_busy_cards、core._ext_busy_uuids 与 keepalive 唯一实现，#889）。"""
    non_busy = 0.0 if unacct_busy else float(unacct_mb or 0.0)
    return max(0.0, float(other_mb or 0.0) - non_busy)


def ext_busy_cards(S):
    """快照 S 中此刻被外部进程/外部显存/外部不可停保活/旧队列占用的 GPU UUID 集合（pure.idle_gpu_cards、core._ext_busy_uuids 与 forecast.sim_snapshot 唯一实现，#889）。"""
    busy = set(S.get("ext_busy") or ())
    for c in S.get("cards") or ():
        if not isinstance(c, dict) or not c.get("uuid"):
            continue
        if ext_other_vram_mb(c.get("other"), c.get("unacct_mb"), c.get("unacct_busy")) > 1e-6 or c.get("ka"):
            busy.add(c["uuid"])
    for ex in S.get("ext") or ():
        if isinstance(ex, dict) and not (ex["hold"] if "hold" in ex else is_hold(ex.get("name"))):
            busy.update(ex.get("gpus") or ())
    for gp in S.get("gp") or ():
        if isinstance(gp, dict) and gp.get("uuid") and (gp.get("owner") == "other" or gp.get("ka")):
            busy.add(gp["uuid"])
    return busy


def idle_gpu_cards(S, allowed=None, *, min_cards=1):
    """快照 S 下当前真正纯空且可放任务的非 MPS GPU 物理卡号列表（core.py 与 forecast.py 唯一实现，#889）：
    排除任意非占位在跑/已排任务的卡（遇整机独占返回空）、holds（遇 "*" 返回空）、gholds、
    owner、unacct、unacct_info 及唯一外部占卡集合 ext_busy_cards(S)。
    min_cards：要求主机至少具备这么多张非 MPS 卡（CFS 限流空卡豁免传 2）。"""
    gs = [c for c in (S.get("cards") or ()) if isinstance(c, dict) and c.get("backend") != "mps" and c.get("i") is not None]
    if len(gs) < min_cards:
        return []
    busy_u: "set[str | None]" = set(S.get("owner") or ()) | set(S.get("unacct") or ()) | set(S.get("unacct_info") or ()) | ext_busy_cards(S)
    for y in S.get("jobs") or ():
        if not isinstance(y, dict) or (y["hold"] if "hold" in y else is_hold(y.get("name"))):
            continue
        if y.get("excl") == "host":
            return []
        busy_u.update(y.get("gpus") or ())
    for h in (*(S.get("holds") or {}).values(), *(S.get("gholds") or {}).values()):
        job = h.get("job") or {}
        if h.get("excl") == "host" or job.get("excl") == "host":
            return []
        busy_u.update(job.get("gpus") or (), (c.get("uuid") if isinstance(c, dict) else c for c in h.get("cards") or ()))
    if "*" in busy_u:
        return []
    return sorted(int(c["i"]) for c in gs if c.get("uuid") not in busy_u and (allowed is None or int(c["i"]) in allowed))


def shared_wait_tier(cw):
    """算力池共享清单多主机等待项合并优先级分档（pool.py 与 collect._shared_view 唯一实现，#889）：
    直接复用唯一实现 wait_state(cw) == "nofit"（完整覆盖 _NOFIT_CODES 与全部规格不符关键词）：
    - 0：可参与认领、非 nofit 且有排位（pos）的正常排队节点；
    - 1：可参与认领、非 nofit 但暂无 pos 的正常等待节点；
    - 2：正常等依赖（dep == "wait"）；
    - 3：单机 held / miss、规格不符（nofit）或不可自愈死依赖（DEAD_DEPS）。
    使异构混池中可认领主机（如 4 卡机）严格优先于少卡机 nofit / 单机 miss / held，防等待原因污染。"""
    if not isinstance(cw, dict):
        return 3
    if policy_wait(cw) or cw.get("held") or cw.get("miss") or str(cw.get("why") or "").startswith("缺本地文件"):
        return 3
    dep = cw.get("dep")
    if dep in DEAD_DEPS:
        return 3
    if dep == "wait":
        return 2
    if wait_state(cw) in ("nofit", "nofit_scratch"):
        return 3
    pos = cw.get("pos") if isinstance(cw.get("pos"), dict) else None
    return 0 if pos is not None else 1


GPU_COUNT_ERROR = "gpus 只能声明一次，须为非负整数，零卡不能整卡独占"


def gpu_count_error(count, excl):
    if type(count) is not int or count < 0 or (count == 0 and excl == "gpu"):
        return GPU_COUNT_ERROR


def gpu_count_hint(tail):
    """仅校验尾注中的显式卡数声明。"""
    return re.findall(r"(?<![\w-])(?:gpus|ngpu)=([^\s,;]*)", tail)


def gpu_count(values):
    if values:
        if len(values) == 1 and re.fullmatch("[0-9]+", values[0]):
            try:
                return int(values[0])
            except ValueError:
                pass
        return -1


def _scratch_hint(tail):
    """只认尾注。保留错误供提交端拒绝、手改清单逐行报错，避免拖停其他车道。"""
    values = re.findall(r"(?<![\w-])scratch=([^\s,;]*)", tail)
    if not values:
        return {"scratch": 0.0}
    if len(values) == 1 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", values[0]):
        n = float(values[0])
        if _fin(n):
            return {"scratch": n}
    return {"scratch": 0.0, "scratch_error": SCRATCH_INVALID}


def job_hints(cmd):
    """清单资源提示（#706/#889，尾注释优先，无注释兼容旧行内写法）：gpus=（缺省 1；未写 gpus= 且显式写 vram=0 时按 0 不用卡处理）
    vram=（每张卡 GiB）ram=（GiB）scratch=（仅尾注，GiB）tag= exclusive=gpu|host|none（可简写 excl=）（ngpu>=2 默认 gpu，exclusive=none 显式放开拼卡）est_min=，
    以及 needs=、after=/afterany=（记在 deps/deps_any）、cpus=、io=heavy|light、gang=组名:人数（记在 gang/gn）。
    提示键前面不能是 - 或单词字符：命令自己的参数 --gpus=0、--ram=64 不算；needs=、after=、gang= 只认 # 之后。
    worker 与队列工具共用唯一实现。"""
    s = cmd or ""
    tail, g = _resource_hints(s)
    resources = tail or s
    f = lambda k: re.search(r"(?<![\w-])%s=(\d+(?:\.\d+)?)" % k, resources)
    v, r, c = f("vram"), f("ram"), f("cpus")
    e = re.search(r"(?<![\w-])est_min=(\d+(?:\.\d+)?)(?=$|[\s,;])", resources)
    minutes = float(e.group(1)) if e else None
    t, x = re.search(r"(?<![\w-])tag=([\w.-]+)", resources), re.search(r"(?<![\w-])excl(?:usive)?=(gpu|host|none)\b", resources)
    io = re.search(r"(?<![\w-])io=(heavy|light)\b", resources)
    gg = re.search(r"(?<![\w-])gang=([\w.-]+)(?::(\d+))?", tail)
    # 逗号可分隔候选机型，也可衔接下一项提示（gpu=L4,A100,high_mem=1）。
    gpu_values = re.findall(r"(?<![\w-])gpu=((?:[^\s,;]|,(?!\s*[\w-]+=)\s*)*)", tail)
    hm_m = re.search(r"(?<![\w-])high_mem=(1|0|true|false|yes|no)(?=$|[\s,;])", tail, re.I)
    tm_val = next((float(m.group(1)) for m in re.finditer(r"(?<![\w-])timeout_min=(\d+(?:\.\d+)?)(?=$|[\s,;])", tail) if float(m.group(1)) > 0), None)
    cu_val = next((float(m.group(1)) for m in re.finditer(r"(?<![\w-])max_cu=(\d+(?:\.\d+)?)(?=$|[\s,;])", tail) if float(m.group(1)) > 0), None)
    vram = float(v.group(1)) if v else 0.0
    gpu_v = gpu_values[0] if gpu_values else None
    gpu_is_cpu = bool(gpu_v and gpu_v.lower() in ("cpu", "none"))
    if g is not None:
        ngpu = g
        gpu_bad = (ngpu >= 1 and gpu_is_cpu) or (ngpu == 0 and bool(gpu_v) and not gpu_is_cpu)
    else:
        ngpu = 0 if (gpu_is_cpu or (v and vram == 0.0)) else 1
        gpu_bad = False
    raw_excl = x.group(1) if x else None
    error = gpu_count_error(ngpu, raw_excl)
    if error:
        ngpu, raw_excl = 0, None
    share_gpu = raw_excl == "none"
    hm_val = (hm_m.group(1).lower() in ("1", "true", "yes")) if hm_m else None
    return {**_scratch_hint(tail), **({"gpu_error": error} if error else {}), "ngpu": ngpu, "vram": vram, "ram": float(r.group(1)) if r else 0.0,
            "tag": t.group(1) if t else None, "excl": effective_excl(ngpu, raw_excl, share_gpu),
            "share_gpu": share_gpu, "est_min": minutes if minutes is not None and _fin(minutes) and minutes > 0 else None,
            "cpus": float(c.group(1)) if c else None, "io": io.group(1) if io else None,
            "gpu": gpu_v, "high_mem": hm_val,
            **({"gpu_conflict": True} if gpu_bad or len(gpu_values) > 1 else {}),
            "timeout_min": tm_val, "max_cu": cu_val,
            "needs": [p for v in re.findall(r"\bneeds=(\S+)", tail) for p in v.split(",") if p],
            "deps": [a for v in re.findall(r"(?<![\w-])after=(\S+)", tail) for a in v.split(",") if a],
            "deps_any": [a for v in re.findall(r"(?<![\w-])afterany=(\S+)", tail) for a in v.split(",") if a],
            "gang": gg.group(1) if gg else None, "gn": int(gg.group(2)) if gg and gg.group(2) else None}


PAR_WIN_DEADLOCK_MARK = "成组成员无法同时进入并行窗口"   # 并行窗口死锁的提示语，判定用 win_deadlock


def par_window_blocks(lanes, active, gangs=None, skip_dead=None):
    """检查成组成员能否共同进入窗口，返回 {车道下标: (占格行, 窗外行)}。
    按轮移走所有可完成的行，成组须同时就绪。串行只看队首，并行跳过显式依赖未解的行。
    没有成组约束时，显式依赖与串行顺序环已由依赖图检出，无需再模拟窗口。"""
    if not gangs:
        return {}
    act = set(active or ())
    gang_map = gangs or {}
    dead_set = set(skip_dead or ())
    rems = [[n for n in jobs if not (par and par > 1 and (proj, n) in dead_set)]
            for proj, jobs, _, par in lanes]
    node_deps = {}
    node_lanes = {}
    for i, (proj, jobs, deps, _par) in enumerate(lanes):
        dmap = deps or {}
        for n in jobs:
            k = (proj, n)
            node_lanes.setdefault(k, []).append(i)
            ds = node_deps.setdefault(k, set())
            for dep in dmap.get(n) or ():
                dk = (dep[0], dep[1])
                if dk in act:
                    ds.add(dk)
    nodes = set(node_lanes)
    ok = set()
    while True:
        windows = []
        for i, (proj, _, _, par) in enumerate(lanes):
            rows = rems[i]
            if (par or 1) > 1:
                rows = [n for n in rows if node_deps[proj, n] <= ok]
            windows.append(rows)
        in_win = [{(proj, n) for n in windows[i][:par or 1]} for i, (proj, _, _, par) in enumerate(lanes)]
        ready = set()
        for k in nodes - ok:
            if k in dead_set:
                continue
            if not node_deps.get(k, set()).issubset(ok):
                continue
            if all(k in in_win[i] for i in node_lanes[k]):
                ready.add(k)
        if not ready:
            break
        add = set()
        for k in ready:
            mates = gang_map.get(k)
            if mates:
                grp = (set(mates) | {k}) & nodes
                if grp.issubset(ready | ok):
                    add.add(k)
            else:
                add.add(k)
        if not add:
            break
        ok |= add
        for i, (proj, _jobs, _deps, _par) in enumerate(lanes):
            rems[i] = [n for n in rems[i] if (proj, n) not in ok]
    out = {}
    for i, (_proj, _jobs, _deps, par) in enumerate(lanes):
        p_eff = par if par and par > 1 else 1
        if p_eff > 1 and len(windows[i]) > p_eff:
            out[i] = (windows[i][:p_eff], windows[i][p_eff:])
    return out


def cycle_wake_key(host, root, queue, names):
    """项目级依赖死锁（cycle）告警的唯一去重键（overview._cycle_wakes 与 waits.wait_check 共用）。"""
    uniq = sorted({str(n) for n in (names or ()) if n})
    loc = list_path(root, queue) if root and queue else (uniq[0] if uniq else "")
    return "cycle:%s:%s:%s" % (host or "", loc, ",".join(uniq))


def list_dep_marks(names, done, failed, running=()):
    """按清单正文中仍存在的任务名筛选实盘标记（与 worker.deps.Worker.list_state 同口径，排除孤立残留标记）。
    返回 (done_names, failed_names, pending_names)。"""
    present = set(names or ())
    d_set = set(done or ())
    f_set = set(failed or ())
    r_set = set(running or ())
    m_done = {n for n in present if n in d_set}
    m_failed = {n for n in present if n not in d_set and n in f_set}
    m_pending = {n for n in present if n not in d_set and n not in f_set} | r_set
    return m_done, m_failed, m_pending


def after_closure(parsed, project, roots, done=()):
    """计算同清单未完成行中经 after= 依赖传递指向 roots 的全部下游任务名（Python 3.8 纯标准库，唯一实现，#871）。

    严格规则：
    - 仅追踪强依赖 after=（job_hints(cmd)["deps"]），严格排除 afterany=（deps_any）；
    - 仅匹配同项目（dp == project）的依赖目标；
    - 跳过已完成行（nm in done）；
    - 按清单原有行顺序返回新增的下游任务名列表（不含 roots 自身，去重）。
    """
    proj = project or ""
    root_set = set(roots or ())
    done_set = set(done or ())
    order = []
    seen = set()
    deps_of = {}
    for _, nm, cmd, _ in (parsed or ()):
        if nm in done_set:
            continue
        if nm not in seen:
            seen.add(nm)
            order.append(nm)
        ds = deps_of.setdefault(nm, set())
        for dp, dn, anyok in dep_keys(cmd, proj):
            if not anyok and dp == proj:
                ds.add(dn)
    closure = set(root_set)
    changed = True
    while changed:
        changed = False
        for nm in order:
            if nm in closure:
                continue
            if deps_of.get(nm) & closure:
                closure.add(nm)
                changed = True
    return [nm for nm in order if nm in closure and nm not in root_set]


def _num(v):
    return float(v) if _fin(v) else None


# 混版期冻结 shared_room.jobs 的列顺序和线上的值类型，旧 worker 按位置解包。
ROOM_JOB = ("t0", "t1", "name", "gpus", "vram", "ram", "cpu", "ngpu", "excl", "tag", "hold", "idle", "wait")


def encode_room_job(job):
    return [job[k] for k in ROOM_JOB]


def _room_num(v):
    try:
        return _num(float(v) if isinstance(v, str) else v)
    except (ValueError, OverflowError):
        return None


def _room_index(v):
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return v
    if isinstance(v, str) and v.isdecimal():
        try:
            return int(v)
        except ValueError:  # 超过解释器的整数字符串长度上限
            return None
    # 从 2**53 起，相邻整数可能已经舍入成同一个浮点数。
    if isinstance(v, float) and 0 <= v < 2**53 and v.is_integer():
        return int(v)
    return None


def decode_room_job(row):
    """只取已知字段。没有任务名的行不可关联，其余字段按旧摘要缺省值还原。"""
    if isinstance(row, (list, tuple)):
        # 最后受支持的旧生产者和旧备份恢复窗口均退出后可删。
        row = dict(zip(ROOM_JOB, row))
    if not isinstance(row, dict) or not _ne_str(row.get("name")):
        return None
    by_gpu = {}
    values = row.get("vram")
    if isinstance(row.get("gpus"), (list, tuple)):
        for i, raw in enumerate(row["gpus"]):
            gpu = _room_index(raw)
            if gpu is not None:
                mb = values[i] if isinstance(values, (list, tuple)) and i < len(values) else None
                by_gpu[gpu] = max(by_gpu.get(gpu, 0.0), _room_num(mb) or 0.0)
    ngpu = _room_index(row.get("ngpu"))
    hold = row.get("hold") in (1, "1", "true")
    excl = row.get("excl")
    return dict(t0=_room_num(row.get("t0")), t1=_room_num(row.get("t1")), name=row["name"],
                gpus=list(by_gpu), vram=list(by_gpu.values()), ram=max(0.0, _room_num(row.get("ram")) or 0.0),
                cpu=max(0.0, _room_num(row.get("cpu")) or 0.0),
                ngpu=0 if hold else len(by_gpu) if ngpu is None else ngpu,
                excl=excl if excl in ("gpu", "host") else None, tag=_ne_str(row.get("tag")),
                hold=int(hold), idle=int(row.get("idle") in (1, "1", "true")),
                wait=clean_dep_pairs(row.get("wait"), strict=True))


def decode_room_jobs(rows, limit=None, decoded=None):
    """按原行号截取并返回有效行，保留 proj、est_t1、priv.ri 等引用的下标。"""
    if isinstance(rows, (list, tuple)):
        for i, row in enumerate(rows):
            if limit is not None and i >= limit:
                break
            job: dict | None
            if decoded is not None and i in decoded:
                job = decoded[i]
            else:
                job = decode_room_job(row)
                if decoded is not None:
                    decoded[i] = job
            if job is not None:
                yield i, job


def encode_deps_board(jobs, lanes, t, *, skew_s=0, ref_keys=(), refresh_bucket=None, max_jobs=DEPS_BOARD_MAX):
    """将已裁剪的跨主机依赖任务与车道编码为 deps_board.json v:1 载荷（唯一实现，与 parse_deps_board 成对，#731）。"""
    refs = set(ref_keys or ())
    pend, ref_done, other_done = [], [], []
    for k, item in (jobs or {}).items():
        if not (isinstance(k, (tuple, list)) and len(k) == 2 and isinstance(item, dict)):
            continue
        pid, nm, st = _ne_str(k[0]), _ne_str(k[1]), item.get("st")
        if not pid or not nm or st not in DEPS_BOARD_ST_ENCODE:
            continue
        pair = (pid, nm)
        (pend if st == "pending" else ref_done if pair in refs else other_done).append((pair, item))

    other_done.sort(key=lambda kv: (not kv[1].get("from_snap"), -(_num(kv[1].get("t1")) or 0.0), kv[0][0], kv[0][1]))
    chosen = pend + ref_done + other_done[:max(0, int(max_jobs) - len(pend) - len(ref_done))]

    jobs_out, sel_pend = {}, set()
    for (pid, nm), item in sorted(chosen, key=lambda kv: kv[0]):
        st = item["st"]
        entry = {"s": DEPS_BOARD_ST_ENCODE[st], "h": _ne_str(item.get("host"), "")}
        if _ne_str(item.get("attempt_id")):
            entry["attempt_id"] = item["attempt_id"]
        if st == "pending":
            sel_pend.add((pid, nm))
            eta, held, st_t = _num(item.get("eta")), _ne_str(item.get("held")), _num(item.get("st_t"))
            if eta is not None:
                entry["e"] = round((eta + skew_s) / 60) * 60
            if held:
                entry["held"] = held
            if st_t is not None:
                entry["st"] = round(st_t + skew_s)
        else:
            t1 = _num(item.get("t1"))
            if t1 is not None:
                entry["t1"] = round(t1 + skew_s)
        jobs_out.setdefault(pid, {})[nm] = entry

    lanes_out = []
    for ln in lanes or ():
        cl = clean_dep_lane(ln)
        if cl is None or not any((cl["project"], n) in sel_pend for n in cl["jobs"]):
            continue
        row = {"p": cl["project"], "h": cl["host"], "jobs": cl["jobs"]}
        for k in ("deps", "deps_any", "held"):
            if cl.get(k):
                row[k] = cl[k]
        if cl["deps_typed"]:
            row["da"] = 1
        if cl["par"] > 1:
            row["par"] = cl["par"]
        lanes_out.append(row)
    lanes_out.sort(key=lambda x: (x["p"], x["h"], tuple(x["jobs"])))

    out = {"v": 1, "t": round(float(t) + skew_s), "jobs": jobs_out, "lanes": lanes_out}
    if (jobs_out or lanes_out) and refresh_bucket is not None:
        out["r"] = int(refresh_bucket)
    return out


def parse_deps_board(raw, now, *, stale_s=DEPS_BOARD_STALE_S, max_stale_s=DEP_STALE_S):
    """解析 deps_board.json v:1 跨主机依赖快照（唯一实现，与 encode_deps_board 成对，#731）。"""
    empty = {"valid": False, "t": 0.0, "age": 0.0, "stale": False, "expired": False, "jobs": {}, "lanes": []}
    if not isinstance(raw, dict) or raw.get("v") not in (None, 1):
        return empty
    bt = _num(raw.get("t"))
    if bt is None:
        return empty
    age = max(0.0, float(now) - bt)
    stale, expired = age > float(stale_s), age > float(max_stale_s)
    jobs_out = {}
    if isinstance(raw.get("jobs"), dict):
        for proj, pmap in raw["jobs"].items():
            if not _ne_str(proj) or not isinstance(pmap, dict):
                continue
            for nm, item in pmap.items():
                if not _ne_str(nm) or not isinstance(item, dict):
                    continue
                st = DEPS_BOARD_ST_DECODE.get(item.get("s"))
                if not st or (st == "pending" and expired):
                    continue
                jobs_out[(proj, nm)] = {
                    "st": st,
                    "host": _ne_str(item.get("h"), ""),
                    **({"attempt_id": item["attempt_id"]} if _ne_str(item.get("attempt_id")) else {}),
                    "t1": _num(item.get("t1")),
                    "eta": _num(item.get("e")),
                    "held": _ne_str(item.get("held")),
                    "st_t": _num(item.get("st")),
                }
    lanes_out = [r for ln in raw["lanes"] for r in (clean_dep_lane(ln),) if r is not None] if (not expired and isinstance(raw.get("lanes"), list)) else []
    return {"valid": True, "t": bt, "age": age, "stale": stale, "expired": expired, "jobs": jobs_out, "lanes": lanes_out}


def _rel_t1(y):
    """推演资源释放时刻：优先真实 t1，无真实 t1 时取有限的推演统计兜底 est_t1（#920）。"""
    t1 = y.get("t1")
    if t1 is not None:
        return t1
    et = y.get("est_t1")
    return float(et) if _fin(et) else None


def plan_skew(job, host_skew):
    """联合私有预测在投影时已按推演机校时，其他行仍用原机时钟。"""
    return 0 if job.get("clock_source") == "planner" else host_skew


def plan_dep_end(job):
    return None if job.get("partial_end") else job.get("t1")  # 近景未覆盖的估计仅供展示。


def forecast_ends(st, skew=0.0):
    """从选定的计划提取依赖结束时刻，按发布机时钟校正一次。"""
    plan_ends = {}
    if isinstance(st.get("plan"), dict):
        for ln in st["plan"].get("lanes") or ():
            pp = _ne_str(ln.get("project")) if isinstance(ln, dict) else None
            for pj in (ln.get("jobs") or ()) if pp else ():
                if isinstance(pj, dict) and (nm := _ne_str(pj.get("name"))):
                    t1_v = None if pj.get("timeout_risk") else _num(plan_dep_end(pj))
                    plan_ends[(pp, nm)] = t1_v - plan_skew(pj, skew) if t1_v is not None else None
    return plan_ends


def peer_dep_view(status, now, *, dep_last=None, stopped=False, skew_s=0.0, age=None, stale_s=STALE_S, dep_stale_s=DEP_STALE_S):
    """提取单机跨主机依赖视图（todo 宽限与 plan 新鲜度唯一实现）。"""
    now_v = None if stopped else _num(now)
    if now_v is None:
        return None
    skew = _num(skew_s) or 0.0
    st = status if isinstance(status, dict) else None
    raw_t = _num(st.get("t")) if st else None
    from_st = bool(raw_t and raw_t > 0.0)
    src = st if from_st else (dep_last if isinstance(dep_last, dict) else None)
    if src is None:
        return None
    if from_st and age is not None:
        age_v = _num(age)
        if age_v is None:
            return None
        age_v = max(0.0, age_v)
        st_t = now_v - age_v
    else:
        st_t = (raw_t - skew) if from_st else _num(src.get("st_t"))
        if st_t is None:
            return None
        age_v = max(0.0, now_v - st_t)
    todo = filter_todo_lanes(src.get("todo"))
    if age_v > float(dep_stale_s) or (not from_st and not todo):
        return None
    fresh = age_v <= float(stale_s)
    plan_ends = forecast_ends(st, skew) if from_st and fresh else {}
    return {
        "age": age_v, "st_t": st_t, "fresh": fresh, "stale": not fresh, "todo": todo,
        "caps": {x for x in (src.get("caps") or ()) if isinstance(x, str)},
        "plan_ends": plan_ends, "from_status": from_st,
    }


def terminal_supersedes(t1, pend_t, slack=0.0, *, inclusive=False):
    """判定终态时刻 t1 是否胜过 pending 观测时刻 pend_t（显式保留容差 slack 秒）。"""
    t1_v, pt_v = _num(t1), _num(pend_t)
    if t1_v is None or t1_v <= 0.0 or pt_v is None:
        return False
    lim = pt_v + float(slack)
    return t1_v >= lim if inclusive else t1_v > lim


def pick_newer_pending(cur, cand):
    """多处 pending 取状态最新（本机 host is None 优先，同侧取 age 更小，同龄留 cur）。"""
    if cur is None or cand is None:
        return cand if cur is None else cur
    if (cur[0] is None) != (cand[0] is None):
        return cur if cur[0] is None else cand
    ca, na = _num(cur[1]), _num(cand[1])
    return cur if (na is None or (ca is not None and na >= ca)) else cand


def lane_file_key(ln, shared_roots=(), *, home=None, project=None, root=None, queue=None, shared=None):
    """同一共享域内以项目和物理清单路径去重。看板另带域键，旧快照缺根时从域目录反推。"""
    d = ln if isinstance(ln, dict) else {}
    proj = d.get("project") if project is None else project
    r = d.get("root") if root is None else root
    q = d.get("queue") if queue is None else queue
    sh = d.get("shared") if shared is None else shared
    if not (proj and r and q) or isinstance(proj, bool) or isinstance(r, bool) or isinstance(q, bool):
        return None
    if home is not None:
        if not (isinstance(home, (list, tuple)) and len(home) >= 2 and home[0] == "shared"):
            return None
        if not shared_roots:
            shared_roots = norm_path(home[1]).rpartition("/")[0]
    path = list_path(r, q)
    if not on_shared_disk(path, sh, shared_roots):
        return None
    key = (str(proj), path_key(path))
    return (tuple(home),) + key if home is not None else key


def lane_authority_rank(host, age, deps_typed=True, *, prefer_local=True):
    """同盘多主机 todo 副本选权威的确定性排序键（唯一实现）：
    prefer_local=True 为 (本机优先, age, deps_typed, host)；False 省略本机维度。"""
    a = _num(age)
    av = float("inf") if a is None else a
    dt = 0 if deps_typed else 1
    hs = "" if host is None else str(host)
    return (0 if host is None else 1, av, dt, hs) if prefer_local else (av, dt, hs)


def _strip_lane_deps(ln, drop_jobs=None):
    if drop_jobs is None:
        out = dict(ln, deps={})
        out.pop("deps_any", None)
        return out
    out = dict(ln, deps={n: ds for n, ds in (ln.get("deps") or {}).items() if n not in drop_jobs})
    if "deps_any" in out:
        da = {n: ds for n, ds in (out.get("deps_any") or {}).items() if n not in drop_jobs}
        if da:
            out["deps_any"] = da
        else:
            out.pop("deps_any")
    return out


def dedup_lane_replicas(
    replicas,
    *,
    prefer_local=True,
    require_topology=False,
    local_qkeys=(),
    merge_gang=False,
):
    """同盘同一物理清单多主机 todo 副本选权威的唯一纯函数（worker 与看板共用）。
    replicas 项：(fk, host, age, deps_typed, ln, has_topo, extra)；返回 [(host, age, extra, out_ln), ...]。
    - worker 侧：prefer_local=True, require_topology=False, local_qkeys=..., merge_gang=True；
    - 看板侧：prefer_local=False, require_topology=True（跳过无拓扑单行副本并剥离更“新鲜”副本已覆盖行的旧依赖）。"""
    loc_set = set(local_qkeys or ())
    slots, grouped = [], {}
    for fk, host, age, deps_typed, ln, has_topo, extra in (replicas or ()):
        if fk is None:
            if not require_topology or has_topo:
                slots.append((False, (host, age, extra, ln)))
            continue
        rk = lane_authority_rank(host, age, deps_typed, prefer_local=prefer_local)
        if fk not in grouped:
            grouped[fk] = []
            slots.append((True, fk))
        grouped[fk].append((rk, host, age, ln, bool(has_topo), extra))
    out = []
    for is_grp, item in slots:
        if not is_grp:
            out.append(item)
            continue
        items = grouped[item]
        items.sort(key=lambda x: x[0])
        if require_topology:
            pick = next((i for i, x in enumerate(items) if x[4]), None)
            if pick is None:
                continue
            _, bh, ba, bln, _, bex = items[pick]
            fresher = {n for x in items[:pick] for n in (x[3].get("jobs") or ())}
            if fresher:
                bln = _strip_lane_deps(bln, fresher)
        else:
            _, bh, ba, bln, _, bex = items[0]
            if bh is not None and item in loc_set:
                bln = _strip_lane_deps(bln, None)
            elif merge_gang and len(items) > 1:
                base_g, extra_g = bln.get("gang") or {}, {}
                for x in items[1:]:
                    pln = x[3]
                    pdeps = pln.get("deps") or {}
                    for gn, gv in (pln.get("gang") or {}).items():
                        if gn not in base_g and gn not in pdeps and gn not in extra_g:
                            extra_g[gn] = gv
                if extra_g:
                    mg = dict(base_g)
                    mg.update(extra_g)
                    bln = dict(bln, gang=mg)
        out.append((bh, ba, bex, bln))
    return out


def merge_dep_state(
    board_done,
    board_failed,
    board_pending,
    disk_done,
    disk_failed,
    disk_pending,
    *,
    disk_unknown=None,
    board_jobs=None,
    board_t=0.0,
    board_stale=False,
    local_ts=None,
    local_marks=None,
    self_host=None,
    peer_hosts=None,
    board_used=None,
):
    """合并看板快照（含 deps_board 中转状态）与本地/同盘实盘的依赖状态表 {(project, name): 'done'|'failed'|'pending'|'stale'}（Python 3.8 纯函数）。

    - 兼容既有 6 位置参数（queuectl / worker.ops）：实盘标记覆盖旧快照，实盘 pending 盖过历史结果，board_priority 中的带身份外部 pending 覆盖无身份旧本盘终态；
    - 传入 board_jobs（来自 parse_deps_board，Worker.dep_state 消费）时：
      1. 跳过来源为本机（self_host）或同盘在用同伴（peer_hosts）的条目；
      2. 本机/同盘真实活跃 pending（disk_pending）始终优先；本盘历史 unknown（disk_unknown）可被新鲜且更晚的远端终态覆盖；
      3. 外部 pending 盖过本机旧终态，除非本机用量记录结束时刻 local_ts[k] 严格晚于 board_t；
      4. 双侧均为终态时按时间戳 t1 较新者胜出（非陈旧且存在明确更新 t1 时允许外部覆盖本机）；
      5. 陈旧边界（board_stale=True，fail-closed）：看板中转的 done 降级为 'stale'（不放行），
         failed 仍保留 'failed' 阻断 after=（afterany= 由调用方结合 board_stale 拒绝放行）；
      6. 若传入集合 board_used，凡最终状态由 board_jobs 决定或覆盖的键均写入 board_used。"""
    if board_jobs is None:
        idx = {}
        for x in (board_done or ()):
            idx[(x[0], x[1])] = "done"
        for x in (board_failed or ()):
            idx[(x[0], x[1])] = "failed"
        for x in (board_pending or ()):
            idx[(x[0], x[1])] = "pending"
        for x in (disk_done or ()):
            idx[(x[0], x[1])] = "done"
        for x in (disk_failed or ()):
            idx[(x[0], x[1])] = "failed"
        for x in (disk_pending or ()):
            idx[(x[0], x[1])] = "pending"
        return idx

    idx = {}
    for x in (disk_done or ()):
        idx[(x[0], x[1])] = "done"
    for x in (disk_failed or ()):
        idx[(x[0], x[1])] = "failed"
    for x in (disk_unknown or ()):
        idx[(x[0], x[1])] = "unknown"
    d_pend = {(x[0], x[1]) for x in (disk_pending or ())}
    for k in d_pend:
        idx[k] = "pending"

    skip_hosts = set(peer_hosts or ())
    if self_host:
        skip_hosts.add(self_host)
    lts = local_ts or {}
    lmarks = set(local_marks or ())
    bt = float(board_t or 0.0)

    def _set_from_board(key, val):
        idx[key] = val
        if board_used is not None:
            board_used.add(key)

    for k, bj in (board_jobs or {}).items():
        if not isinstance(bj, dict):
            continue
        bh = bj.get("host") or ""
        if bh and bh in skip_hosts:
            continue
        bst = bj.get("st")
        if bst not in ("done", "failed", "pending"):
            continue
        if k in d_pend:
            continue
        cur = idx.get(k)
        if bst == "pending":
            # 看板已按目标机时钟换算 board_t，容差 0s：本机终态严格晚于 board_t 时不被旧外部 pending 覆盖
            if not bj.get("attempt_id") and cur in ("done", "failed") and bt > 0.0 and terminal_supersedes(lts.get(k), bt, 0.0):
                continue
            _set_from_board(k, "pending")
            continue
        if cur is None:
            if board_stale:
                _set_from_board(k, "failed" if bst == "failed" else "stale")
            else:
                _set_from_board(k, bst)
            continue
        bt1 = bj.get("t1")
        lt1 = lts.get(k)
        if board_stale:
            if bst == "failed" and bt1 is not None and (lt1 is None or bt1 > lt1) and (cur == "unknown" or k not in lmarks):
                _set_from_board(k, "failed")
            continue
        if bt1 is not None and lt1 is not None and bt1 > lt1:
            _set_from_board(k, bst)
        elif bt1 is not None and lt1 is None and (cur == "unknown" or k not in lmarks):
            _set_from_board(k, bst)
    for k, v in list(idx.items()):
        if v == "unknown":
            idx[k] = "pending"
    return idx


# ---------- 调度与资源计算 ----------
def overrun_left(el):
    """剩余时长说不准时的估计（秒）：已跑 el 秒的 OVER_FRAC、至少 OVER_MIN_S，不当“马上结束”。"""
    return max(OVER_MIN_S, OVER_FRAC * el)


def merge_spans(spans, a, b):
    """合并一个竞争期时间切片 [a, b]（epoch 秒，整数取整）进有序不重叠区间表 [[s, e], ...]（#797）。
    只保留 b > a 的有效区间；与相邻或重叠区间（间隔 <= 1 秒，容忍四舍五入抖动）自动合并，返回新列表。"""
    s, e = round(a), round(b)
    if b > a and s == e:  # 亚秒竞争段保留一秒微片，空列表专指无债。
        s = e - 1
    out = [list(x) for x in (spans or ()) if isinstance(x, (list, tuple)) and len(x) == 2 and x[1] > x[0]]
    if e <= s:
        return out
    if out and out[-1][0] <= s <= out[-1][1] + 1:
        if e > out[-1][1]:
            out[-1][1] = e
        return out
    if not out or s > out[-1][1] + 1:
        out.append([s, e])
        return out
    out.append([s, e])
    out.sort(key=lambda x: (x[0], x[1]))
    merged = [out[0]]
    for x in out[1:]:
        if x[0] <= merged[-1][1] + 1:
            if x[1] > merged[-1][1]:
                merged[-1][1] = x[1]
        else:
            merged.append(x)
    return merged


FAIR_FIELDS = ("fair_charge", "fair_owner", "fair_epoch", "fair_id")


def fair_fields(job):
    return {k: job[k] for k in FAIR_FIELDS if k in job}


def fair_chargeable(pol, project, record=None, *, legacy=False):
    """开跑看源池策略，已开跑只认当时资格。旧管理员和未知项目不补账。"""
    if record is not None and "fair_charge" in record:
        return record["fair_charge"] is True
    if legacy and "fair_legacy_projects" in pol:
        return project in pol["fair_legacy_projects"]
    if "fair_exempt_projects" in pol:
        return project in pol.get("own", {}) and project not in pol["fair_exempt_projects"]
    return not pol.get("admin_priority") or project not in (pol.get("owner_projects") or ())


def fair_project(pol, project, owner):
    """项目转让后，原用量仅归开跑人员，不能抬高新主人的项目用量。"""
    return "@" + owner if owner and owner != (pol.get("own") or {}).get(project) else project


def fair_person(own, project):
    return project[1:] if isinstance(project, str) and project.startswith("@") else own.get(project)


def person_use(pol, use, people=None):
    """各人员键（pol["own"]）名下几个项目的用量之和 {人员键: 卡·时}；没写人员键的项目合在键 None 下。
    worker 放行顺序（fair_key）、算力池（pool.py）与看板调度卡（overview.sched_view）共用。"""
    own, out = pol.get("own") or {}, {}
    for q, v in use.items():
        if people is None:
            pk = fair_person(own, q)
        else:
            if q not in people:
                people[q] = fair_person(own, q)
            pk = people[q]
        out[pk] = out.get(pk, 0.0) + v
    return out


def fair_ranks(entries):
    """按竞争期衰减卡·时 ÷ 人员权重由小到大计算唯一竞争顺位 {键: 1-based 顺位}（同分并列，#1151）：
    entries 为 {key: (puse, pw)}（仅传参与竞争排序的成员）；不足 2 人时返回 {}（无多人竞争不标顺位）。
    overview.sched_view、pool._pool_user_stats 与 users._clean_sched 共用，与 worker fair_key 同口径。"""
    if not entries or len(entries) < 2:
        return {}
    scored = []
    for k, pair in entries.items():
        u, w = pair
        uv = max(0.0, float(u)) if isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) else 0.0
        wv = float(w) if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w) and w > 0 else 1.0
        scored.append((uv / wv, "" if k is None else str(k), k))
    scored.sort(key=lambda x: (x[0], x[1]))
    ranks = {}
    prev = None
    rank = 0
    for i, (val, _, k) in enumerate(scored, 1):
        if prev is None or abs(val - prev) > 1e-6:
            rank = i
            prev = val
        ranks[k] = rank
    return ranks


def pick_share(sts, scope=None, *, strict_scope=False):
    """看板从几台 worker 状态里取一份公平份额 share（#683）：池成员按开跑池记账，
    池外主机只算同盘池外用量（pool 为空），几处各取“最新一份”会在两种口径之间来回跳，所以按口径取。
    scope：池 id 取这个池的；None 取池外口径的；"*" 有池口径的取报的主机最多的那个池（相同按池 id），没有再取池外口径。
    同口径里取 t 最新的一份；strict_scope=True 时只认严格匹配 scope 的条目、找不到返回 {}（禁止回退到异池或池外 share，#1151）；
    strict_scope=False 时没有同口径的（旧 worker 还没写 pool）退回全部里最新的一份；都没带 share 时为 {}。"""
    sts = [s for s in sts if isinstance(s, dict) and isinstance(s.get("share"), dict)]
    if not sts:
        return {}
    if scope == "*":
        n = {}
        for s in sts:
            k = s["share"].get("pool")
            if k:
                n[k] = n.get(k, 0) + 1
        scope = min(n, key=lambda k: (-n[k], k)) if n else None
    hit = [s for s in sts if s["share"].get("pool") == scope]
    if not hit:
        if strict_scope:
            return {}
        hit = sts
    return max(hit, key=lambda s: s.get("t") or 0)["share"]


def merge_pool_shares(sts):
    """合并多算力池的公平份额 share（#800，复用 pick_share）：
    - 若 sts 中存在带非空 share.pool 的主机，按池 id 去重取每个池最新一份 share，
      每池只取本池来源分量，旧独立池回退 share.use，
      wait_cap_min / half_life_h / weight 取这些池最新一份 share，返回 (merged_share, sorted_pool_ids, by_pool)；
    - 若没有任何带 share.pool 的主机，退回 pick_share(sts, None)，返回 (share, [], {})。"""
    sts = [s for s in sts if isinstance(s, dict) and isinstance(s.get("share"), dict)]
    if not sts:
        return {}, [], {}
    pids = sorted({str(s["share"]["pool"]) for s in sts if s["share"].get("pool")})
    if not pids:
        return pick_share(sts, None), [], {}
    by_pool = {pid: pick_share(sts, pid) for pid in pids}
    for st in sts:
        ps = st["share"]
        pid = ps.get("pool")
        if not pid:
            continue
        scope = ps.get("fair_scope") or {}
        if (ps.get("fair_ready") and ps["fair_ready"] != scope.get("revision")) or scope != (by_pool[str(pid)].get("fair_scope") or {}):
            return {}, pids, by_pool
        sources = scope.get("pools") or ()
        if len(sources) > 1 and (not isinstance(ps.get("local_use"), dict) or not isinstance(ps.get("local_cuse"), dict) or any(
                q in by_pool and by_pool[q].get("fair_scope") != scope for q in sources)):
            return {}, pids, by_pool
    if len(pids) == 1:
        ps = dict(by_pool[pids[0]])
        if "local_use" in ps:
            ps.update(use=ps["local_use"], cuse=ps["local_cuse"])
        return ps, pids, by_pool
    pool_sts = [s for s in sts if str(s["share"].get("pool") or "") in by_pool]
    latest = max(pool_sts, key=lambda s: s.get("t") or 0)["share"]
    use, cuse = {}, {}
    any_cuse = False
    for pid in pids:
        ps = by_pool[pid]
        for proj, v in (ps.get("local_use", ps.get("use")) or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                use[proj] = use.get(proj, 0.0) + float(v)
        has_c = isinstance(ps.get("cuse"), dict)
        if has_c:
            any_cuse = True
        src_c = ps.get("local_cuse", ps["cuse"] if has_c else (ps.get("use") or {}))
        for proj, v in src_c.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                cuse[proj] = cuse.get(proj, 0.0) + float(v)
    use = {k: round(v, 6) for k, v in use.items()}
    out = {**latest, "use": use, "pool": True, "contended": any(bool(by_pool[pid].get("contended")) for pid in pids)}
    if any_cuse:
        out["cuse"] = {k: round(v, 6) for k, v in cuse.items()}
    return out, pids, by_pool


def mem_unevictable(use, active_file, inactive_file):
    """容器里收不回的内存（字节）：cgroup 用量 − 文件页（活跃 + 不活跃页缓存）。
    v1 是 memory.usage_in_bytes − total_active_file − total_inactive_file，
    v2 是 memory.current − active_file − inactive_file。含匿名页、shmem 与记到 cgroup 的内核内存。
    worker 的 host_info 与看板组内服务器解析（fleet.parse）共用。"""
    return max(0, use - active_file - inactive_file)


def proc_tree(procs, roots, *, pgids=(), exclude=()):
    """roots 里的进程与它们的子孙（procs 进程表里有的；不在表里的根不算）。
    pgids 给了时，procs 里 pgid 在 pgids 里的进程也并作起点一起展开其子孙；
    exclude 里的进程及其子孙（遇到 roots 中不在 exclude 里的进程时停住，不误伤嵌套子任务）不纳入。
    worker 任务与保活进程树、看板组内服务器保活进程树（fleet.analyze）共用。"""
    kids = {}
    for pid, p in procs.items():
        kids.setdefault(p["ppid"], []).append(pid)
    excl = set()
    if exclude:
        excl_in = set(exclude)
        keep = set(roots) - excl_in
        etodo = list(excl_in)
        while etodo:
            x = etodo.pop()
            if x not in excl and x not in keep:
                excl.add(x)
                etodo += kids.get(x, [])
    pg = set(pgids) if pgids else set()
    todo = [pid for pid in roots if pid in procs and pid not in excl]
    if pg:
        todo += [pid for pid, p in procs.items() if p.get("pgid") in pg and pid not in excl]
    out, seen = [], set()
    while todo:
        x = todo.pop()
        if x not in seen and x not in excl:
            seen.add(x)
            out.append(x)
            todo += kids.get(x, [])
    return out


def script_arg(args, cwd):
    """shell 或 python 进程跑的脚本：(脚本路径（相对路径按工作目录 cwd 还原、normpath）、"-c"、"-s" 或 "-m 模块", 下一个参数的位置)；
    不是这两种解释器、交互 shell 与 REPL 为 None。
    worker 的看门狗（script_of）与 ka.sh 认保活（ka_owned）、看板组内服务器（fleet._abs_script）共用。"""
    if not args or not INTERP.match(os.path.basename(args[0])):
        return None
    py = os.path.basename(args[0]).startswith("python")
    takes = ("-W", "-X") if py else ("-o", "-O")       # 带一个参数的选项
    i = 1
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("--") and a.endswith("c"):     # -c、bash -lc、python -uc：代码在下一个参数
            return "-c", i + 1
        if py and a == "-m":
            return "-m " + (args[i + 1] if i + 1 < len(args) else ""), i + 2
        if not py and a == "-s":                           # bash -s：脚本从标准输入来，只看得到命令行
            return "-s", i + 1
        i += 2 if a in takes else 1
    if i >= len(args):
        return None
    return posixpath.normpath(posixpath.join(cwd, args[i])), i + 1


# ---------- 他项聚合负载（#197：fit --list 与 labmon status 共用，绝不暴露他人项目名/任务名） ----------
def _match_proj(p, project):
    if p is None or project is None:
        return False
    if isinstance(project, (set, frozenset, tuple, list)):
        return p in project
    return p == project


def other_load(st, project):
    """统计一台主机 status.json 上除 project（单个项目 id、项目集合或 None）外其他项目的聚合负载：
    返回 {"running": 在跑数（不含占位）, "queued": 排队数（不含占位、不含暂停清单）, "until": 预计最晚忙到时刻（epoch 秒或 None）}。
    project 可为单个项目 id、None（统计全部）或项目 id 集合（供 users._clean_host / worker.cli.format_status 计算普通用户脱敏汇总）。
    支持读取已脱敏状态中的匿名聚合字段 status.other_load（仅含 queued/until 纯数字），绝不暴露他人项目名或任务名。"""
    if not isinstance(st, dict):
        return {"running": 0, "queued": 0, "until": None}
    run_n = 0
    run_lane, run_pn = {}, {}
    for j in st.get("running") or []:
        if not isinstance(j, dict):
            continue
        p, n = j.get("project"), j.get("name")
        if _match_proj(p, project) or j.get("hold") or is_hold(n):
            continue
        run_n += 1
        lk = (p, j.get("root"), j.get("queue"), n)
        run_lane[lk] = run_lane.get(lk, 0) + 1
        pk = (p, n)
        run_pn[pk] = run_pn.get(pk, 0) + 1
    q_todo = 0
    rem_lane, rem_pn = dict(run_lane), dict(run_pn)
    paused_lanes = set()
    for item in st.get("todo") or []:
        if not isinstance(item, dict):
            continue
        p = item.get("project")
        if _match_proj(p, project):
            continue
        if item.get("held") in ("paused", "pause", "pool_pause"):
            paused_lanes.add((p, item.get("root"), item.get("queue")))
            continue
        if pool_backlog(item):                    # 共享清单的积压不算哪一台的（在跑的已按 running 计）
            continue
        root, queue = item.get("root"), item.get("queue")
        for n in item.get("jobs") or []:
            if is_hold(n):
                continue
            lk = (p, root, queue, n)
            pk = (p, n)
            if rem_lane.get(lk, 0) > 0:
                rem_lane[lk] -= 1
                if rem_pn.get(pk, 0) > 0:
                    rem_pn[pk] -= 1
                continue
            if root is not None and rem_lane.get((p, None, None, n), 0) > 0:
                rem_lane[(p, None, None, n)] -= 1
                if rem_pn.get(pk, 0) > 0:
                    rem_pn[pk] -= 1
                continue
            if root is None and rem_pn.get(pk, 0) > 0:
                rem_pn[pk] -= 1
                continue
            q_todo += 1
    q_plan, until = 0, None
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if not isinstance(ln, dict):
            continue
        lp = ln.get("project")
        if _match_proj(lp, project):
            continue
        is_paused = (lp, ln.get("root"), ln.get("queue")) in paused_lanes
        for j in ln.get("jobs") or []:
            if not isinstance(j, dict) or is_hold(j.get("name")):
                continue
            if (is_paused and not j.get("run")) or pool_backlog(ln, j.get("run")):
                continue
            if not j.get("run"):
                q_plan += 1
            t1 = j.get("t1")
            if isinstance(t1, (int, float)) and not isinstance(t1, bool) and t1 > 0:
                until = float(t1) if until is None or float(t1) > until else until
    q_wait = 0
    for w in st.get("waiting") or []:
        if not isinstance(w, dict):
            continue
        p, n = w.get("project"), w.get("name")
        if not n or _match_proj(p, project) or w.get("held") in ("paused", "pause", "pool_pause") or is_hold(n):
            continue
        if (p, w.get("root"), w.get("queue")) in paused_lanes:
            continue
        q_wait += 1
    queued = max(q_todo, q_plan, q_wait)
    agg = st.get("other_load")
    if isinstance(agg, dict):
        q_extra = int(agg.get("queued") or 0)
        if q_extra > 0:
            queued += q_extra
        au = agg.get("until")
        if isinstance(au, (int, float)) and not isinstance(au, bool) and au > 0:
            until = float(au) if until is None or float(au) > until else until
    return {"running": run_n, "queued": queued, "until": until}


CRASH_PREFIX = "crash:"  # 单次修复预约的留卡键，也是告警去重键


def crash_views(rows, now) -> list:
    """统一按绝对时刻刷新倒计时，旧快照过期后不再提示。"""
    return [dict(h, remaining_s=math.ceil(h["until"] - max(h["start"], now)), can_extend=not h["extensions"])
            for h in rows or () if h["until"] > now]


def barrier_of(st, now=None):
    """一台主机的状态 st（status.json）里此刻的屏障：上一轮 admit 里卡在资源上又等满 wait_cap 的那一格（waiting 里 pos.barrier），
    没有为 None。它在等的资源是为它腾的：新来的（算力池搬来的、挪来的）只有预计在它放行前（pos.until）跑完的才放，
    所以看板侧数“这台有空卡可接”时不把有屏障的主机算进去，能不能回填由 fit（FitHost.queue_block，同真放行的 admit）判（#592）。"""
    for w in (st or {}).get("waiting") or []:
        if isinstance(w, dict) and isinstance(w.get("pos"), dict) and w["pos"].get("barrier"):
            return w
    for h in crash_views((st or {}).get("crash_hold"), time.time() if now is None else now):
        return dict(h, pos={"barrier": True, "until": h["until"]})
    return None


def other_load_text(load, now=None, show_until=False):
    """把 other_load 的结果格式化成极短聚合提示（无他项负载时返回空串）。
    例：'他项 2 跑/8 排'；show_until=True 且有未来预计结束时：'他项 2 跑/8 排，忙至 23:40'（跨天附月-日）。"""
    if not isinstance(load, dict):
        return ""
    r, q = int(load.get("running") or 0), int(load.get("queued") or 0)
    if r <= 0 and q <= 0:
        return ""
    parts = []
    if r > 0:
        parts.append("%d 跑" % r)
    if q > 0:
        parts.append("%d 排" % q)
    s = "他项 " + "/".join(parts)
    until = load.get("until")
    if show_until and isinstance(until, (int, float)) and not isinstance(until, bool) and until > 0:
        if now is None or until > now:
            lt = time.localtime(until)
            same_day = now is not None and lt[:3] == time.localtime(now)[:3]
            s += "，忙至 " + time.strftime("%H:%M" if same_day else "%m-%d %H:%M", lt)
    return s


# ---------- Agent 同步两级内容哈希与清单级增量合并（#572，唯一实现，Python 3.8 纯函数） ----------
def sync_content_hash(obj, *, ignore_keys=()):
    """计算 JSON 对象的确定性内容 SHA-256 哈希（唯一实现，#572）。
    ignore_keys 非空且 obj 为 dict 时，剔除指定顶层易变键后再规范化序列化。"""
    if ignore_keys and isinstance(obj, dict):
        skip = set(ignore_keys)
        data = {k: v for k, v in obj.items() if k not in skip}
    else:
        data = obj
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def control_stamp(ctl):
    """摘要只存长度、控制头和末段。末段已累计此前全部行。"""
    return [len(ctl), ctl[:24], ctl[-24:]] if len(ctl) > 24 else ctl


def control_matches(old, new):
    """按原长度核对前缀，反向删尾必须换代。旧版短标记只认全等。"""
    if isinstance(old, list):
        return bool(new and control_stamp(new[:old[0]]) == old)
    return old == new or bool(old and new and len(old) > 24 and new.startswith(old))


def probe_queue_hashes(probe):
    """probe['queues'] 各清单条目的确定性 SHA-256 映射 {queue_key: sha256}（唯一实现，#572）。"""
    qs = probe.get("queues") if isinstance(probe, dict) else None
    if not isinstance(qs, dict):
        return {}
    return {k: sync_content_hash(v) for k, v in qs.items() if isinstance(k, str)}


def probe_hashes(probe, queue_shas=None):
    """整份 probe 的哈希与各清单哈希 (probe_sha, {queue_key: sha256})（唯一实现，#572）；非 dict 返回 (None, {})。
    整份哈希 = 顶层除采集时刻 t 外的字段、queues 换成各清单哈希后的哈希：每条清单正文只序列化一次；
    增量合并时未变清单直接沿用已核对过的哈希（queue_shas），不再整份重算。"""
    if not isinstance(probe, dict):
        return None, {}
    if queue_shas is None:
        queue_shas = probe_queue_hashes(probe)
    top = {k: v for k, v in probe.items() if k != "t"}
    if isinstance(top.get("queues"), dict):
        top["queues"] = queue_shas
    return sync_content_hash(top), queue_shas


def build_probe_delta(probe, acked_queue_shas, queue_shas=None):
    """按清单键级摘要构造 probe 增量载荷（唯一实现，#572）。queue_shas 是本轮已算好的 probe_queue_hashes(probe)，不给就现算。
    返回 (payload_probe, unchanged_queues, is_delta)：
    - 至少有 1 条清单与 acked_queue_shas 一致时启用增量（is_delta=True）：payload_probe['queues'] 只留新增/变动清单正文，
      unchanged_queues 记 {queue_key: sha256}；已删除清单不在两者并集中，服务端合并时自动剔除；
    - 无可跳过清单或入参非 dict 时回退全量（is_delta=False）。"""
    if not isinstance(probe, dict) or not isinstance(acked_queue_shas, dict) or not acked_queue_shas:
        return probe, {}, False
    qs = probe.get("queues")
    if not isinstance(qs, dict) or not qs:
        return probe, {}, False
    if queue_shas is None:
        queue_shas = probe_queue_hashes(probe)
    changed = {}
    unchanged = {}
    for qk, qv in qs.items():
        qsha = queue_shas.get(qk) if isinstance(qk, str) else None
        if qsha is not None and acked_queue_shas.get(qk) == qsha:
            unchanged[qk] = qsha
        else:
            changed[qk] = qv
    if not unchanged:
        return probe, {}, False
    delta_probe = dict(probe)
    delta_probe["queues"] = changed
    return delta_probe, unchanged, True


def merge_probe_delta(prev_probe, delta_probe, unchanged_queues, *, expected_probe_sha=None, prev_queue_shas=None):
    """把客户端上报的清单级增量 probe 并到服务端上次落盘的 prev_probe 上并校验零漂移（唯一实现，#572）。
    返回 (merged_probe, probe_sha, queue_shas, error_reason)，出错时前三项为 None：
    - 合并后的 queues 键集严格等于 delta_probe['queues'] ∪ unchanged_queues，已删除清单自动剔除；
    - 每条 unchanged_queues 须在 prev_probe['queues'] 里且哈希一致（prev_queue_shas 是落盘时算好的，一致就不重算）；
    - 只对变动清单算哈希，整份哈希由各清单哈希合成（probe_hashes）；给了 expected_probe_sha 时须一致。"""
    if not isinstance(delta_probe, dict) or not isinstance(unchanged_queues, dict):
        return None, None, None, "probe_delta 格式非法"
    delta_qs = delta_probe.get("queues")
    if delta_qs is not None and not isinstance(delta_qs, dict):
        return None, None, None, "probe.queues 格式非法"
    merged_qs = dict(delta_qs) if isinstance(delta_qs, dict) else {}
    merged_shas = {k: sync_content_hash(v) for k, v in merged_qs.items() if isinstance(k, str)}
    if unchanged_queues:
        if not isinstance(prev_probe, dict) or not isinstance(prev_probe.get("queues"), dict):
            return None, None, None, "缺少上次落盘 probe 基线"
        prev_qs = prev_probe["queues"]
        cached_shas = prev_queue_shas if isinstance(prev_queue_shas, dict) else {}
        for qk, want_sha in unchanged_queues.items():
            if not isinstance(qk, str) or not isinstance(want_sha, str) or not want_sha:
                return None, None, None, "probe_unchanged_queues 项格式非法"
            if qk in merged_qs:
                return None, None, None, "清单键同时出现在变动集与未变集：%s" % qk
            if qk not in prev_qs:
                return None, None, None, "服务端缺失清单基线：%s" % qk
            if cached_shas.get(qk) != want_sha and sync_content_hash(prev_qs[qk]) != want_sha:
                return None, None, None, "清单哈希失配：%s" % qk
            merged_qs[qk] = prev_qs[qk]
            merged_shas[qk] = want_sha
    merged = dict(delta_probe)
    merged["queues"] = merged_qs
    probe_sha, _ = probe_hashes(merged, merged_shas)
    if expected_probe_sha is not None and probe_sha != expected_probe_sha:
        return None, None, None, "合并后 probe 整份哈希失配"
    return merged, probe_sha, merged_shas, None


# ---------- 统一任务只读环境变量（#690 E1 / #721，唯一实现，Python 3.8 纯函数） ----------
ACCEL_ENV_KEYS = ("LABMON_ACCEL", "CUDA_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES")
TASK_ENV_KEYS = ACCEL_ENV_KEYS + ("LABMON_PROJ", "LABMON_SHARED", "LABMON_PUBLIC", "LABMON_GPU_TYPE", "LABMON_VRAM_GIB", "LABMON_RAM_GIB", "LABMON_GPU_INDICES")
COLAB_TASK_ENV_KEYS = ("LABMON_COLAB_POOL", "LABMON_HIGH_MEM", "LABMON_WORK_DIR", "LABMON_OUT_DIR", "LABMON_CKPT_DIR")


def _fmt_gib(val):
    if val is None or isinstance(val, bool):
        return ""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(v) or v <= 0.0:
        return ""
    r = round(v, 2)
    return str(int(r)) if r == int(r) else ("%g" % r)


def _abs_task_path(path):
    """将任务环境变量路径规整为绝对路径（兼容 POSIX / macOS / Windows 盘符与 UNC 路径）：
    - None 或全空白返回 ""；
    - Windows 盘符（C:/...、C:\\...）或 UNC（\\\\srv\\share）在非 Windows 宿主上直接按跨平台规则规整，
      避免在 POSIX 宿主离线测试或仿真路径时被 os.path.abspath 错拼 cwd；
    - 其余走 os.path.abspath(os.path.expanduser(...))。"""
    if path is None:
        return ""
    s = str(path).strip()
    if not s:
        return ""
    if os.name != "nt" and (WIN_DRIVE_RE.match(s) or s.startswith("\\\\")):
        return norm_path(s)
    return os.path.abspath(os.path.expanduser(s))


def check_drive_mount(drive_root, *, allow_unmounted=False):
    """启动前只读防呆校验：确认 --drive-root 确为已挂载的云盘目录，防未挂载时产物写入容器本地盘被回收清空。"""
    if not drive_root or allow_unmounted:
        return
    path = os.path.realpath(os.path.expanduser(drive_root))
    if not os.path.isdir(path):
        raise RuntimeError(
            "云盘路径不存在：{}。请先执行 drive.mount('/content/drive') 并确认目录已就绪".format(path)
        )
    # 沿路径向上检查是否经过非根挂载点（或设备号与 / 不同）
    mounted = False
    cur = path
    while cur and cur != "/":
        if os.path.ismount(cur):
            mounted = True
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    if not mounted:
        try:
            mounted = os.stat(path).st_dev != os.stat("/").st_dev
        except OSError:
            mounted = False
    if not mounted:
        raise RuntimeError(
            "云盘路径 {} 似乎位于容器本地根盘而非已挂载的 Google Drive（未检测到挂载点）："
            "请先执行 drive.mount('/content/drive')，避免实例回收后产物全部丢失".format(path)
        )
    try:
        if hasattr(os, "statvfs"):
            os.statvfs(path)
    except OSError as exc:
        raise RuntimeError("云盘挂载已失效，请重新挂载后再启动") from exc


def task_env(proj_root, shared_root=None, *, public_root=None, gpu_type=None, vram_gib=None, ram_gib=None, colab=None):
    """构造任务子进程只读环境变量（#690 E1 / #721 / #1171，唯一实现）：
    - LABMON_PROJ / LABMON_SHARED / LABMON_PUBLIC：项目目录、共享盘根与公共资源根；
    - LABMON_GPU_TYPE / LABMON_VRAM_GIB / LABMON_RAM_GIB：实际分配 GPU 型号（纯 CPU 留空）、最小单卡显存 GiB（未知留空不伪造 0）、任务可用内存 GiB；
    - colab 字典非空时额外注入 LABMON_COLAB_POOL / LABMON_HIGH_MEM / LABMON_WORK_DIR / LABMON_OUT_DIR / LABMON_CKPT_DIR。"""
    out = {
        "LABMON_PROJ": _abs_task_path(proj_root),
        "LABMON_SHARED": _abs_task_path(shared_root),
        "LABMON_PUBLIC": _abs_task_path(shared_root if public_root is None else public_root),
        "LABMON_GPU_TYPE": str(gpu_type).strip() if isinstance(gpu_type, str) and gpu_type.strip() else "",
        "LABMON_VRAM_GIB": _fmt_gib(vram_gib),
        "LABMON_RAM_GIB": _fmt_gib(ram_gib),
    }
    if isinstance(colab, dict) and colab:
        if colab.get("pool") is not None:
            out["LABMON_COLAB_POOL"] = str(colab["pool"]).strip()
        if colab.get("high_mem") is not None:
            hm = colab["high_mem"]
            out["LABMON_HIGH_MEM"] = "1" if (hm is True or str(hm).strip().lower() in ("1", "true", "yes")) else "0"
        for ck, ek in (("work_dir", "LABMON_WORK_DIR"), ("out_dir", "LABMON_OUT_DIR"), ("ckpt_dir", "LABMON_CKPT_DIR")):
            if colab.get(ck) is not None:
                out[ek] = _abs_task_path(colab[ck])
    return out


def apply_task_env(env, proj_root, shared_root=None, *, public_root=None, case_insensitive=False,
                   gpu_type=None, vram_gib=None, ram_gib=None, colab=None):
    """向任务子进程环境字典原地写入只读环境变量（唯一实现，#721 / #1171）。
    - case_insensitive=True（Windows）时先清除大小写变体再写规范大写键，避免双键冲突；
    - 无共享盘/纯 CPU/显存未知时显式设为 ""，既覆盖外层残留脏值又兼容 bash `set -u`；
    - 未显式传 colab 但外层 env 已含 LABMON_COLAB_POOL 时，自动规整保留 5 个 Colab 池扩展变量。"""
    eff_colab = colab
    if eff_colab is None and isinstance(env, dict):
        pool_v = ""
        for k, v in env.items():
            if isinstance(k, str) and (k.lower() if case_insensitive else k) == ("labmon_colab_pool" if case_insensitive else "LABMON_COLAB_POOL"):
                pool_v = str(v or "").strip()
                break
        if pool_v:
            def _pick(name):
                want = name.lower() if case_insensitive else name
                for ek, ev in env.items():
                    if isinstance(ek, str) and (ek.lower() if case_insensitive else ek) == want:
                        return ev
                return ""
            eff_colab = {
                "pool": pool_v,
                "high_mem": _pick("LABMON_HIGH_MEM"),
                "work_dir": _pick("LABMON_WORK_DIR"),
                "out_dir": _pick("LABMON_OUT_DIR"),
                "ckpt_dir": _pick("LABMON_CKPT_DIR"),
            }
    if public_root is None:
        public_root = env.get("LABMON_PUBLIC_ROOT")
    vals = task_env(proj_root, shared_root, public_root=public_root, gpu_type=gpu_type, vram_gib=vram_gib, ram_gib=ram_gib, colab=eff_colab)
    if case_insensitive:
        want = {k.lower() for k in vals}
        for existing in list(env.keys()):
            if isinstance(existing, str) and existing.lower() in want:
                env.pop(existing, None)
    env.update(vals)
    return env


# ---------- 统一任务运行阶段（PHASE）解析与汇总（#576、#786，唯一实现，Python 3.8 纯函数） ----------
PHASES = ("provisioning", "staging", "running", "postprocess", "grace")
PHASE_SET = frozenset(PHASES)
PHASE_RE = re.compile(r"^PHASE\s+(provisioning|staging|running|postprocess|grace)(?:\s|$)")
LOG_START_RE = re.compile(r"===== .* 开始（")   # 任务日志里每次开跑的分隔行（与 worker / probe.py 同一口径）


def normalize_phase(raw, *, allow_none=True):
    """校验并规范化任务/实例运行阶段（唯一实现，Python 3.8 兼容）：
    允许 provisioning / staging / running / postprocess / grace（大小写不敏感）；非法抛出 ValueError。"""
    if raw is None:
        if allow_none:
            return None
        raise ValueError("phase 不能为空")
    if not isinstance(raw, str):
        raise ValueError("phase 须为字符串")
    s = raw.strip().lower()
    if not s:
        if allow_none:
            return None
        raise ValueError("phase 不能为空")
    if s not in PHASE_SET:
        raise ValueError("phase 无效（仅支持 %s）：%r" % ("/".join(PHASES), raw))
    return s


def parse_phase(line):
    """从单行日志解析行首 `PHASE <provisioning|staging|running|postprocess|grace>` 阶段切换标记（唯一实现）。"""
    if not isinstance(line, str):
        return None
    m = PHASE_RE.search(line)
    if not m:
        return None
    return m.group(1).lower()


def log_lines(text):
    """按换行分行，回车覆盖只保留最后一段非空内容。"""
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    for i, line in enumerate(lines):
        if "\r" in line:
            lines[i] = next((part for part in reversed(line.split("\r")) if part.strip()), "")
    return lines


def read_log_phase(path, *, block_bytes=65536, max_scan_bytes=64 * 1024 * 1024, end_pos=None):
    """从任务日志文件逆向分块读取最新一次开跑分隔行（LOG_START_RE）之后的最后一条合法 PHASE 行（唯一实现，#786）。

    - 逆向按 block_bytes 读盘，命中最后一条 PHASE 行或遇到最新一次开跑分隔行即立刻停止，内存恒定 O(block_bytes)；
    - 兼容 \\r 覆盖进度条与 \\n 换行；忽略 `grace`（grace 仅由实例失败保修 grace_until 派生）；
    - end_pos 可选：只扫描 [0, end_pos) 区间（供 read_log_phase_cached 首次建缓存跳过末尾未完成半行）；
    - 文件不存在、不可读或本次开跑尚未打印 PHASE 行时返回 None。"""
    if not path:
        return None
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    limit = size if end_pos is None else min(size, max(0, int(end_pos)))
    if limit <= 0:
        return None
    try:
        with open(path, "rb") as fh:
            pos = limit
            scanned = 0
            carry = b""
            while pos > 0 and scanned < max_scan_bytes:
                step = min(block_bytes, pos, max_scan_bytes - scanned)
                pos -= step
                scanned += step
                fh.seek(pos)
                chunk = fh.read(step)
                if not chunk:
                    break
                buf = chunk + carry
                if pos > 0:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        nl = buf.find(b"\r")
                    if nl >= 0:
                        carry = buf[:nl + 1]
                        body = buf[nl + 1:]
                    else:
                        carry = buf
                        continue
                else:
                    carry = b""
                    body = buf
                text = body.decode("utf-8", errors="replace").replace("\r", "\n")
                for raw_line in reversed(text.splitlines()):
                    clean = raw_line.strip()
                    if not clean:
                        continue
                    if LOG_START_RE.match(clean):
                        return None
                    ph = parse_phase(clean)
                    if ph is not None and ph != "grace":
                        return ph
            if carry:
                text = carry.decode("utf-8", errors="replace").replace("\r", "\n")
                for raw_line in reversed(text.splitlines()):
                    clean = raw_line.strip()
                    if not clean:
                        continue
                    if LOG_START_RE.match(clean):
                        return None
                    ph = parse_phase(clean)
                    if ph is not None and ph != "grace":
                        return ph
    except OSError:
        return None
    return None


_PHASE_TAIL_MAX = 1024  # 末尾未换行短半行回退上限（PHASE 行极短；超过此长度的无换行行直接推进 offset 避免重复重读）


def _apply_phase_line(phase, raw_bytes):
    """按单行字节更新阶段（LOG_START_RE 重置为 None；合法非 grace PHASE 更新；其余保持原值）。"""
    clean = raw_bytes.decode("utf-8", errors="replace").strip()
    if not clean:
        return phase
    if LOG_START_RE.match(clean):
        return None
    ph = parse_phase(clean)
    if ph is not None and ph != "grace":
        return ph
    return phase


def _tail_unterminated(fh, size, max_pending=_PHASE_TAIL_MAX):
    """定位文件末尾最后一个 \\n/\\r 之后的未完成短半行，返回 (committed_off, partial_bytes)：
    - 若末尾为换行符或未完成行超过 max_pending（超长无换行行），推进 committed_off = size 且 partial = b""；
    - 否则 committed_off 停在该短半行行首，供下轮追加时从行首完整解析。"""
    if size <= 0:
        return 0, b""
    start = max(0, size - max_pending)
    fh.seek(start)
    tail = fh.read(size - start)
    sep = max(tail.rfind(b"\n"), tail.rfind(b"\r"))
    if sep >= 0:
        partial = tail[sep + 1:]
        return (start + sep + 1, partial) if partial else (size, b"")
    if start == 0 and len(tail) <= max_pending:
        return 0, tail
    return size, b""


def read_log_phase_cached(path, entry=None, *, block_bytes=65536, max_scan_bytes=64 * 1024 * 1024):
    """带文件签名缓存与追加增量解析的日志 PHASE 读取（唯一实现，#786）：
    统一状态不变式：
    - entry["phase"] 仅记录 offset 之前所有已完成换行行的阶段；
    - entry["offset"] 停在末尾未完成短半行（<= 1 KiB）的行首（超长无换行行直接推进至 size 防重复重读）；
    - entry["eff_phase"] 为含当前短半行即时判定的有效返回值；文件签名未变时直接命中缓存零读盘（含 None 负缓存）；
    - 纯追加时仅从 entry["offset"] 增量读取新增字节；首次建缓存、换 inode 或截断时同样保留末尾短半行，不漏分片写入的 PHASE 行。
    返回 (phase, new_entry)，文件不存在/不可读时返回 (None, None)。"""
    if not path:
        return None, None
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    dev = getattr(st, "st_dev", 0)
    ino = getattr(st, "st_ino", 0)
    size = int(st.st_size)
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    if size <= 0:
        return None, {
            "dev": dev, "ino": ino, "size": 0, "mtime_ns": mtime_ns,
            "offset": 0, "phase": None, "eff_phase": None,
        }
    if (
        isinstance(entry, dict)
        and entry.get("dev") == dev
        and entry.get("ino") == ino
        and entry.get("size") == size
        and entry.get("mtime_ns") == mtime_ns
    ):
        return entry.get("eff_phase"), entry
    if (
        isinstance(entry, dict)
        and entry.get("dev") == dev
        and entry.get("ino") == ino
        and isinstance(entry.get("offset"), int)
        and 0 <= entry["offset"] <= size
    ):
        committed_off = entry["offset"]
        phase = entry.get("phase")
        try:
            with open(path, "rb") as fh:
                fh.seek(committed_off)
                pending = b""
                pending_start = committed_off
                while True:
                    chunk = fh.read(block_bytes)
                    if not chunk:
                        break
                    buf = pending + chunk
                    sep = max(buf.rfind(b"\n"), buf.rfind(b"\r"))
                    if sep >= 0:
                        complete = buf[:sep + 1]
                        for raw_line in complete.replace(b"\r", b"\n").splitlines():
                            phase = _apply_phase_line(phase, raw_line)
                        committed_off = pending_start + sep + 1
                        pending = buf[sep + 1:]
                        pending_start = committed_off
                    else:
                        pending = buf
                        if len(pending) > _PHASE_TAIL_MAX:
                            # 超长无换行行不可能是 PHASE 行，直接推进 offset 防每轮重读
                            committed_off = pending_start + len(pending)
                            pending = b""
                            pending_start = committed_off
            if pending and len(pending) <= _PHASE_TAIL_MAX:
                eff_phase = _apply_phase_line(phase, pending)
                next_off = pending_start
            else:
                eff_phase = phase
                next_off = pending_start + len(pending)
            return eff_phase, {
                "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns,
                "offset": next_off, "phase": phase, "eff_phase": eff_phase,
            }
        except OSError:
            return None, None
    try:
        with open(path, "rb") as fh:
            committed_off, partial = _tail_unterminated(fh, size)
    except OSError:
        return None, None
    phase = read_log_phase(path, block_bytes=block_bytes, max_scan_bytes=max_scan_bytes, end_pos=committed_off) if committed_off > 0 else None
    eff_phase = _apply_phase_line(phase, partial) if partial else phase
    return eff_phase, {
        "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns,
        "offset": committed_off, "phase": phase, "eff_phase": eff_phase,
    }


def aggregate_phases(phases):
    """把同一实例上多路在跑任务的阶段汇总为实例级阶段（唯一实现，#786）：
    - 无在跑任务或存在任意 running（含 None/空）时返回 "running"（绝不因一路收尾/准备误豁免另一路 running）；
    - 全部在跑任务均为非 running 阶段时：全部一致返回该阶段；混合且含 postprocess 时返回 "postprocess"（受硬时长上限约束）；
      否则返回首个合法阶段。"""
    items = []
    for p in (phases or ()):
        if p is None or p == "" or p == "running":
            return "running"
        if p in PHASE_SET and p != "grace":
            items.append(p)
        else:
            return "running"
    if not items:
        return "running"
    if "postprocess" in items:
        return "postprocess"
    return items[0]


# ---------- 跨时区时间戳解析与格式化（#843，唯一实现，Python 3.8 纯标准库） ----------
TZ_SUFFIX_RE = re.compile(r"^(?:([Zz])|([+-])(\d\d):?(\d\d))$")
ISO_TIME_RE = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d)(?::(\d\d))?(?:\.(\d+))?([Zz]|[+-]\d\d:?\d\d)?$"
)
_EPOCH_TOK_RE = re.compile(r"^t(\d{9,12})$")


def epoch_tok(t):
    """current 尾部的无歧义 UTC epoch 段 `t<整型秒>`（#843），旧版 strptime 与 parse_attempt 均安全忽略。"""
    return "t%d" % int(round(float(t)))


def parse_epoch_tok(tok):
    """解析 current 行尾部的 `t<整型秒>` → float epoch 秒；不匹配返回 None。"""
    m = _EPOCH_TOK_RE.match(tok or "")
    return float(int(m.group(1))) if m else None


def parse_tz_offset(tz_str):
    """解析 ISO 8601 时区偏移后缀（Z / z / ±HH:MM / ±HHMM）为带符号秒数；不合法返回 None。"""
    if not isinstance(tz_str, str):
        return None
    m = TZ_SUFFIX_RE.match(tz_str.strip())
    if not m:
        return None
    if m.group(1):
        return 0
    hh, mm = int(m.group(3)), int(m.group(4))
    if hh > 23 or mm > 59:
        return None
    sec = hh * 3600 + mm * 60
    return -sec if m.group(2) == "-" else sec


def tz_from_offset(tz_offset):
    """将可选秒级 UTC 偏移转为 (是否合法, timezone|None)（看板 config.parse_time 与 worker 共用唯一实现，#843）。"""
    if tz_offset is None:
        return True, None
    if isinstance(tz_offset, bool):
        return False, None
    try:
        off_s = int(round(float(tz_offset)))
    except (TypeError, ValueError):
        return False, None
    if abs(off_s) >= 86400:
        return False, None
    return True, datetime.timezone(datetime.timedelta(seconds=off_s))


def local_tz_offset(t=None):
    """本机在时刻 t（缺省当前）的 UTC 偏移秒数（带符号，如 UTC+8 为 28800、UTC-5 为 -18000；正确处理夏令时）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    return int(round(off.total_seconds())) if off is not None else 0


def fmt_tz_time(t=None):
    """时刻（epoch 秒，缺省当前）→ 带明确时区偏移的文字 `YYYY-MM-DD HH:MM:SS±HH:MM`（UTC 写 +00:00，兼容 Python 3.8）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    sec = int(round(off.total_seconds())) if off is not None else 0
    sign = "+" if sec >= 0 else "-"
    sec = abs(sec)
    hh, rem = divmod(sec, 3600)
    mm = rem // 60
    return "%s%s%02d:%02d" % (dt.strftime("%Y-%m-%d %H:%M:%S"), sign, hh, mm)


def parse_iso_time(s, tz_offset=None):
    """解析完整日期时刻 `YYYY-MM-DD[ T]HH:MM[:SS][.ffffff][Z|±HH:MM|±HHMM]` 为 epoch 秒；认不出或偏移非法返回 None。
    显式带时区偏移时严格按该偏移换算（忽略本机与 tz_offset）；无偏移时优先按 tz_offset（秒）换算，否则回退本机时区。"""
    if not s:
        return None
    m = ISO_TIME_RE.match(str(s).strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, tz_raw = m.groups()
    us = int(frac[:6].ljust(6, "0")) if frac else 0
    if tz_raw is not None:
        off_s = parse_tz_offset(tz_raw)
        if off_s is None:
            return None
        tz = datetime.timezone(datetime.timedelta(seconds=off_s))
    else:
        ok_tz, tz = tz_from_offset(tz_offset)
        if not ok_tz:
            return None
    try:
        return datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0), us, tzinfo=tz).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


# ---------- 等待状态唯一短码/短标签与所需卡数提取（#859，看板/脱敏/前端共用，Python 3.8 纯标准库） ----------
# 每项：(状态短码, 短标签, 色调 bad|warn|info|mute, 普通用户匿名占位安全短文案——绝不含项目名/任务名/路径/主机名)
WAIT_STATES = (
    ("per_host", "本机并发已满", "info", "等本机这条清单的任务收尾，其他主机仍可接单"),
    ("job_time_unknown", "缺少时长", "bad", "缺少 est_min，且无%s。请填写 est_min 或选择不限时长的授权池。" % _JOB_HISTORY),
    (CANARY_WAIT, "等待同类试跑", "mute", "本池已有同类任务试跑，等它成功后再并行。其他合规池仍可认领。"),
    ("job_too_long", "超过时长上限", "bad", "超过本池单格时长上限。" + _JOB_LIMIT_HINT),
    ("dep_fail", "依赖失败", "bad", "前置依赖失败或成环"),
    ("miss", "缺文件", "bad", "缺少依赖文件"),
    ("lease", "超租期", "bad", "截止前跑不完"),
    ("nofit", "规格不符", "bad", "当前主机资源规格不足"),
    ("paused", "已暂停", "mute", "已暂停或停止放行"),
    ("dep", "等依赖", "warn", "等待前置依赖完成"),
    ("excl", "等独占排空", "warn", "等待独占资源排空"),
    ("gang", "等成组齐备", "info", "等待成组任务齐备"),
    ("tag", "等并发上限", "info", "等待同类任务并发配额"),
    ("vram", "等显存", "info", "等待可用显存"),
    ("cpu", "等 CPU", "info", "等待可用 CPU"),
    ("scratch", "等暂存空间", "info", "等待在跑任务释放暂存空间"),
    ("nofit_scratch", "暂存空间不足", "bad", "本机暂存空间不足或余量未知"),
    ("ram", "等内存", "info", "等待可用内存"),
    ("fair", "公平排位", "info", "按公平份额排队等待"),
    ("backlog", "待认领", "mute", "共享队列待认领排队"),
    ("other", "资源等待", "info", "等待可用资源"),
)
WAIT_STATE_MAP = {k: {"code": k, "label": lab, "tone": tone, "why": safe} for k, lab, tone, safe in WAIT_STATES}
_NOFIT_CODES = frozenset(("nofit_ram", "nofit_gpu_count", "nofit_vram_count", "nofit_vram", "nofit_cpu", "xgpu_nofit", "no_gpu", "no_gpu_darwin"))
_EXCL_CODES = frozenset(("crash_hold", "xhost_run", "xhost_hold", "xhost_theirs", "xhost_wait", "xgpu_none", "xgpu_theirs", "xgpu_wait", "pool_hold_other"))
CPU_CODES = ("cpu", "cpu_est", "cpu_other", "nofit_cpu")   # 算“因 CPU 被挡”的原因代码（WHY 的键）：记账不够、记账比实测多挡住的、labmon 之外占着、要的比配额还多
RAM_CODES = ("ram", "ram_est")       # 算“因内存被挡”的原因代码（WHY 的键）：真内存不够、在跑手写 ram= 记账虚高挡住的；事件去重合为一类（#873）


def wait_reason_code(code, why):
    """等待事件共用分类。无结构化代码时抹平数字、符号和小数余量的变化。"""
    if code in CPU_CODES:
        return "cpu"
    if code in RAM_CODES:
        return "ram"
    return str(code or re.sub(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)", "#", str(why or ""))[:160])


_VRAM_CODES = frozenset(("vram", "mps_busy", "ext_gpu"))
_CPU_CODES = frozenset(("cpu", "cpu_est", "cpu_other"))
_RAM_CODES = frozenset(("ram", "ram_est"))
_GANG_CODES = frozenset(("gang_hold", "gang_unk"))
_WHY_NGPU_RE = re.compile(r"要\s*(\d+)\s*张\s*GPU|×\s*(\d+)\s*张")


def wait_states_meta():
    """导出给前端（tools/gen_web_meta.py）的唯一等待状态规范列表 [[code, label, tone, safe_why], ...]。"""
    return [list(x) for x in WAIT_STATES]


def wait_state_info(code):
    """按短状态码取 {code, label, tone, why}；未知码安全回退 other。"""
    return WAIT_STATE_MAP.get(code) or WAIT_STATE_MAP["other"]


def wait_state(w):
    """等待/排队条目的唯一短状态分类函数（#859；pool._pool_queue_items 与 users._anon_waiting/_clean_waiting_row 共用）：
    优先读取结构化字段（dep / miss / held / code / backlog / pos），兼容旧版 worker 仅带 why 文案时按关键词安全归类。"""
    if not isinstance(w, dict):
        return "other"
    if w.get("other") and w.get("state") in WAIT_STATE_MAP:
        return w["state"]
    dep = w.get("dep")
    if dep in DEAD_DEPS:
        return "dep_fail"
    if w.get("miss"):
        return "miss"
    held = w.get("held")
    code = w.get("code") or ""
    why = str(w.get("why") or "")
    if held == "deadline" and w.get("state") == "paused":
        return "paused"
    if held == "deadline" or code == "cut" or "截止前跑不完" in why or "前跑不完" in why:
        return "lease"
    if held in ("pause", "pool_pause", "paused", "drain", "guest") or "已暂停" in why or "不放新任务" in why or "停止放行" in why:
        return "paused"
    if dep == "wait" or w.get("wait") or "等依赖" in why or (why.startswith("等 ") and ("跑完" in why or "跑成功" in why or ("/" in why and not why.startswith("等 /")))):
        return "dep"
    if code in JOB_LIMIT_CODES or code in (CANARY_WAIT, "per_host", "scratch", "nofit_scratch"):
        return code
    if w.get("backlog"):
        return "backlog"
    if code in _NOFIT_CODES or why.startswith("放不下") or "没有放得下的卡" in why or "看不到 GPU" in why or "本机无可用 GPU" in why:
        return "nofit"
    if code in _EXCL_CODES or "独占" in why or "预约排空" in why:
        return "excl"
    if code in _GANG_CODES or "成组" in why:
        return "gang"
    if code == "tag" or why.startswith("tag "):
        return "tag"
    if code in _VRAM_CODES or "显存" in why or "MPS" in why or "外部（如宿主机）占卡" in why:
        return "vram"
    if code in _CPU_CODES or w.get("cpu_wait") or "CPU" in why:
        return "cpu"
    if code in _RAM_CODES or "内存" in why:
        return "ram"
    pos = w.get("pos") if isinstance(w.get("pos"), dict) else None
    if pos and ((pos.get("n") or 1) > 1 or pos.get("behind")) or "屏障" in why or "让它先" in why:
        return "fair"
    if w.get("state") in WAIT_STATE_MAP:
        return w["state"]
    return "other"


def waiting_gpu_n(w):
    """从等待/排队条目提取所需 GPU 卡数（唯一实现，#859）：
    优先读新 worker 写的 gpu_n / ngpu；兼容旧版 worker 缺省时从 hold / excl / why / est 推断（未知返回 None）。"""
    if not isinstance(w, dict):
        return None
    for k in ("gpu_n", "ngpu"):
        v = w.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    name = w.get("name")
    if name and is_hold(name):
        return 0
    why = str(w.get("why") or "")
    m = _WHY_NGPU_RE.search(why)
    if m:
        g = m.group(1) or m.group(2)
        if g and g.isdigit():
            return int(g)
    est = w.get("est")
    if isinstance(est, dict):
        vr = est.get("vram")
        if isinstance(vr, (int, float)) and not isinstance(vr, bool):
            if vr > 0:
                return 1
            if vr == 0 and not w.get("excl"):
                return 0
    if w.get("excl") == "gpu":
        return 1
    return None


ETA_REASON_KEYS = ("ext_busy", "unknown_run", "host_cut", "fair_share", "static_cap")
ETA_REASON_SUBS = ("ram", "cpu", "vram", "card_cap", "tag", "scratch")
_ETA_REASON_RANK = {k: i for i, k in enumerate(ETA_REASON_KEYS)}


def clean_eta_reasons(items, limit=3):
    """校验并拷贝推演瓶颈归因列表（唯一实现，worker/collect/users 共用，#920）：
    仅留白名单枚举键 k、正整数 n、有限时间戳 at 与白名单子类型 sub，物理杜绝自由文本与隐私泄露。"""
    if not isinstance(items, (list, tuple)):
        return []
    out, seen = [], {}
    for x in items:
        if not isinstance(x, dict):
            continue
        k = x.get("k")
        if k not in _ETA_REASON_RANK:
            continue
        rec = {"k": k}
        n = x.get("n")
        if _fin(n) and n > 0:
            ni = int(round(n))
            if ni >= 1:
                rec["n"] = ni
        at = x.get("at")
        if k == "host_cut" and _fin(at) and at > 0:
            ai = int(round(at))
            if ai >= 1:
                rec["at"] = ai
        sub = x.get("sub")
        if k == "static_cap" and sub in ETA_REASON_SUBS:
            rec["sub"] = sub
        if k in seen:
            old = seen[k]
            rn, on = rec.get("n", 0), old.get("n", 0)
            if rn > on:
                old["n"] = rec["n"]
                if "sub" in rec:
                    old["sub"] = rec["sub"]
                else:
                    old.pop("sub", None)
            elif rn == on and "sub" in rec:
                if "sub" not in old or rec["sub"] < old["sub"]:
                    old["sub"] = rec["sub"]
            if "at" in rec and ("at" not in old or rec["at"] < old["at"]):
                old["at"] = rec["at"]
        else:
            seen[k] = rec
            out.append(rec)
    out.sort(key=lambda r: _ETA_REASON_RANK[r["k"]])
    return out[:limit]


def merge_eta_reasons(groups, limit=3):
    """合并多条主导车道的瓶颈归因列表并取 Top limit（#920）。"""
    flat = []
    for g in groups or ():
        if isinstance(g, (list, tuple)):
            flat.extend(g)
    return clean_eta_reasons(flat, limit=limit)


def clean_eta_hi(v, base_ts=None):
    """校验推演保守上界 eta_hi（#920）：正有限数转整且严格晚于 base_ts。"""
    if not _fin(v) or v <= 0:
        return None
    hi = int(round(v))
    if hi < 1 or (base_ts is not None and (not _fin(base_ts) or hi <= int(round(base_ts)))):
        return None
    return hi


# 进度偏斜历史校验与 ETA 夹逼（#980，collect 与 worker.sched 共用唯一实现）
SKEW_MIN_SAMPLES, SKEW_PROJ_RATIO, SKEW_STABLE_SPREAD, SKEW_ELAPSED_GUARD, SKEW_CAP_MULT, SKEW_FALLBACK_MULT = 3, 1.4, 1.35, 0.90, 1.15, 1.25


def base_name(name):
    """同类任务：去掉末尾的种子、重复编号（x4_s146_seed0 → x4）。"""
    return re.sub(r"([_-](s|seed|rep)\d+)+$", "", name)


# reset-hist 用 inspect.getsource 抽取函数，缓存包装留在模块内。
base_name = lru_cache(maxsize=4096)(base_name)
HIST_RESET_KEEP_S = 90 * 86400


def hist_reset_rule(r, t):
    """规整一条水印。全项目必须显式指定 all_tags，局部规则的 tag 和 name 取交集。"""
    proj = r.get("project")
    if not isinstance(proj, str) or not proj.strip() or not isinstance(r.get("dur", False), bool):
        return None
    proj = proj.strip()
    tag = r.get("tag")
    tag = tag.strip() if isinstance(tag, str) and tag.strip() else None
    name = r.get("name")
    name = base_name(name.strip()) if isinstance(name, str) and name.strip() else None
    all_tags = r.get("all_tags") is True
    if all_tags == bool(tag or name):
        return None
    rule = {"project": proj, "tag": tag, "name": name, "t": t}
    if all_tags:
        rule["all_tags"] = True
    if r.get("dur") is True:
        rule["dur"] = True
    return rule


def normalize_hist_resets(rules, now=None):
    """同一范围保留最新的联合水印，以及比它更新的资源水印。旧 worker 取两者最大 t 仍得到正确资源边界。"""
    cutoff = (time.time() if now is None else now) - HIST_RESET_KEEP_S
    best = {}
    for r in rules or ():
        if not isinstance(r, dict):
            continue
        raw_t = r.get("t")
        if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float, str)):
            continue
        try:
            t = float(raw_t)
        except ValueError:
            continue
        if t < cutoff:
            continue
        rule = hist_reset_rule(r, t)
        if not rule:
            continue
        key = (rule["project"], rule["tag"] or "", rule["name"] or "", bool(rule.get("all_tags")))
        group = best.setdefault(key, {})
        dur = bool(rule.get("dur"))
        if dur not in group or t > group[dur]["t"]:
            group[dur] = rule
    out = []
    for key in sorted(best):
        both, peak = best[key].get(True), best[key].get(False)
        if both:
            out.append(both)
        if peak and (not both or peak["t"] > both["t"]):
            out.append(peak)
    return out


def clamp_progress_eta(el_s, rem_s, hist_med_s, hist_max_s, hist_n, *, skew_confirmed=False, clean_progress_hist=False):
    """基于历史已完成实测分布校验线性进度外推剩余秒数，返回 (调整后剩余秒数, 是否夹逼)（#980）。"""
    if (not isinstance(hist_n, int) or hist_n < SKEW_MIN_SAMPLES or not hist_med_s or hist_med_s <= 0
            or not rem_s or rem_s <= 0 or el_s is None or el_s < 0):
        return rem_s, False
    hmed = float(hist_med_s)
    hmax = float(hist_max_s) if (hist_max_s is not None and hist_max_s >= hmed) else hmed
    proj = float(el_s) + float(rem_s)
    if skew_confirmed:
        cap = max(hmax, hmed * SKEW_CAP_MULT)
        if proj <= cap:
            return rem_s, False
        if el_s < cap:
            t = max(60.0, cap - el_s)
            return (t, True) if t < rem_s else (rem_s, False)
        ov = overrun_left(el_s)
        return (ov, True) if rem_s > ov * 1.1 else (rem_s, False)
    if not clean_progress_hist and hmax <= hmed * SKEW_STABLE_SPREAD and el_s < hmed * SKEW_ELAPSED_GUARD and proj > hmed * SKEW_PROJ_RATIO:
        t = max(60.0, max(hmax, hmed * SKEW_FALLBACK_MULT) - el_s)
        return (t, True) if t < rem_s else (rem_s, False)
    return rem_s, False


def job_gpu_models(host_gpus, raw_gpus):
    """按主机 info['gpus'] 的整卡号 'i' 与 'uuid' 映射任务所用 GPU 型号（唯一实现，看板与 worker 共用，#980）。
    任一元素为 None/bool/非法或超长数字串/未命中映射表时返回 None。"""
    if not isinstance(raw_gpus, list) or not raw_gpus:
        return None
    gs = [g for g in (host_gpus or ()) if isinstance(g, dict) and g.get("name")]
    by_u = {str(g["uuid"]): g["name"] for g in gs if g.get("uuid")}
    by_i = {g["i"]: g["name"] for g in gs if isinstance(g.get("i"), int) and not isinstance(g.get("i"), bool)}
    out = []
    for x in raw_gpus:
        if x is None or isinstance(x, bool):
            return None
        if isinstance(x, int):
            m = by_i.get(x)
        elif isinstance(x, str):
            m = by_u.get(x) if x in by_u else (by_i.get(int(x)) if len(x) <= 6 and x.isascii() and x.isdigit() else None)
        else:
            m = None
        if not m:
            return None
        out.append(m)
    return out


def job_gpu_model_counts(host_gpus, raw_gpus, excl=None):
    """按任务所用 GPU 统计各卡型张数 {model: count}（唯一实现，看板与 worker 共用，#1128）。
    excl == 'host' 时按主机全部物理卡统计；否则复用 job_gpu_models 按任务所用 GPU 统计。"""
    if excl == "host":
        models = [str(g["name"]).strip() for g in (host_gpus or ()) if isinstance(g, dict) and str(g.get("name") or "").strip()]
    else:
        raw = job_gpu_models(host_gpus, raw_gpus)
        models = [str(m).strip() for m in (raw or ()) if str(m or "").strip()]
    counts = {}
    for m in models:
        counts[m] = counts.get(m, 0) + 1
    return counts


def mixed_gpu_clamp_ok(host_gpus, raw_gpus, gpu_n, hist_gpu=None, hist_cpu=False):
    """核对混型号主机上的任务是否允许按 hist_gpu 或 hist_host(hist_cpu) 夹逼（唯一实现，看板与 worker 共用，#980）。
    同构单型号主机直接放行（若指定 hist_gpu 须等于唯一型号）；混型号主机有 hist_gpu 时须严格逐卡等于 hist_gpu，
    无 hist_gpu 时仅允许原始 raw_gpus 为空、显式占卡 gpu_n == 0 且 hist_cpu 为真的纯 CPU 任务。"""
    gs = [g for g in (host_gpus or ()) if isinstance(g, dict) and g.get("name")]
    mods = {g["name"] for g in gs}
    if len(mods) <= 1:
        return True if (not hist_gpu or not mods) else (next(iter(mods)) == hist_gpu)
    if not hist_gpu:
        return bool(hist_cpu and gpu_n == 0 and not isinstance(gpu_n, bool) and not raw_gpus)
    ms = job_gpu_models(gs, raw_gpus)
    return bool(ms and all(m == hist_gpu for m in ms))
