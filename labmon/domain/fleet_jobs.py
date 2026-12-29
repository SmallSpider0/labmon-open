"""平台作业解析、角色状态、失败与停机证据。"""

from __future__ import annotations

import json
import re
from types import MappingProxyType
from typing import Any, Callable, Literal

_ACTIVE_COUNT_KEYS = ("waitingCount", "pendingCount", "queueCount", "startingCount", "creatingCount")
_ACTIVE_STATUS = frozenset({"0", "1", "6",
                            "running", "pending", "queued", "queueing", "waiting", "starting", "creating", "scheduling",
                            "运行中", "排队中", "等待中", "等待", "启动中", "调度中", "创建中"})
_FAILED_STATUS = frozenset({"failed", "fail", "error", "errored", "exception", "abnormal", "crashed", "aborted",
                            "terminated", "rejected", "killed",
                            "失败", "异常", "错误", "已失败", "运行失败", "启动失败", "创建失败", "调度失败", "已终止"})
_ROLE_STATUS_NAMES = MappingProxyType({"0": "创建中", "1": "运行中", "2": "已结束", "3": "失败", "4": "暂停", "5": "已停止", "6": "等待中"})
_ROLE_FAIL_CODES = frozenset({"3"})
_ROLE_TERMINAL_CODES = frozenset({"2", "4", "5"})
_ROLE_ALL_TERMINAL_CODES = _ROLE_TERMINAL_CODES | _ROLE_FAIL_CODES
_STOPPED_STATUS = _ROLE_ALL_TERMINAL_CODES | _FAILED_STATUS | frozenset({
    "stopped", "stop", "finished", "finish", "succeeded", "success", "done", "completed",
    "canceled", "cancelled", "paused", "已停止", "已结束", "停止", "已完成", "已取消", "暂停",
})
_FAIL_DETAIL_KEYS = ("errorMsg", "failReason", "errMsg", "reason", "remark", "message", "msg", "statusMsg")
SYNC_GRACE_S = 300               # 平台核对时刻允许早于 link_step 首次连不上时刻这么多秒（作业刚停用户就点核对、看板随后首次探失败）


def parse_jobjson(text: str) -> dict:
    """作业详情“Json 文件”的文本 → dict。它不是合法 JSON：数组元素前带 "0": 序号，还有多余的逗号。"""
    out, stack, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            k = j + 1
            while k < n and text[k] in " \t\r\n":
                k += 1
            if stack and stack[-1] == "[" and k < n and text[k] == ":":
                i = k + 1                                 # 数组里的 "0": 序号，去掉
                continue
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if c in "[{":
            stack.append(c)
        elif c in "]}" and stack:
            stack.pop()
        out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def roles_gpu_total(roles: list[dict] | None, *, pos_gpus: Callable[[object], int | None]) -> int | None:
    """从平台作业角色列表（workTaskRoleVOList / cli.roles 返回）汇总正整数 gpuTotal 总卡数；
    空列表或任一角色缺失有效正整数卡数时返回 None（不返回残缺局部和）。"""
    role_rows = [role for role in (roles or []) if isinstance(role, dict)]
    if not role_rows:
        return None
    total = 0
    for role in role_rows:
        g = pos_gpus(role.get("gpuTotal"))
        if g is None:
            return None
        total += g
    return total


def from_detail(d: dict, *, pos_gpus: Callable[[object], int | None]) -> dict:
    """作业详情（Json 文件，或 getWorkTaskInfo 的返回）→ 开机参数里的字段。
    多 role 作业须所有角色均具正整数 gpuTotal 才汇总为总卡数，单 role 行为完全兼容原语义。"""
    roles = [x for x in (d.get("workTaskRoleVOList") or []) if isinstance(x, dict)]
    r = roles[0] if roles else {}
    pm = r.get("portMap") or {}
    if isinstance(pm, str):
        try:
            pm = json.loads(pm)
        except ValueError:
            pm = {}
    gpu = roles_gpu_total(roles, pos_gpus=pos_gpus) if len(roles) > 1 else r.get("gpuTotal")
    out = {"image": r.get("imageName"), "ip": r.get("ipAddress"), "ports": {str(k): str(v) for k, v in pm.items()},
           "cpu": r.get("cpuCoreNumber"), "memory": r.get("memory"), "disk": r.get("hardDisk"), "gpu": gpu,
           "container": r.get("containerId"), "role_id": r.get("id"), "pool": d.get("poolName"), "created": d.get("createTime"),
           "env": d.get("envMap") or None, "gpu_uuids": d.get("uuidList") or None}
    return {k: v for k, v in out.items() if v not in (None, {}, [])}


def _running(j: dict) -> bool:
    return int(j.get("runningCount") or 0) >= 1


def _all_raw_statuses(d: dict) -> list[str]:
    """提取作业行或角色对象上所有非空状态字段（同时核对 status 与 taskStatus，防冲突字段被首个字段遮蔽，#1150）。"""
    out: list[str] = []
    for k in ("status", "taskStatus"):
        v = d.get(k)
        if v is not None and not isinstance(v, bool):
            s = str(v).strip()
            if s:
                out.append(s)
    return out


def _raw_status(d: dict) -> str:
    """提取作业行或角色对象的原始状态值（兼容整数 0，避免把 0 当 falsy 跳过）。"""
    vals = _all_raw_statuses(d)
    return vals[0] if vals else ""


def _job_active(j: dict) -> bool:
    """平台上该作业（或角色）是否仍处于运行中或排队/创建/等待中（用于异常停机二次核对与 submit_job 轮询，#321、#567）。"""
    if _running(j):
        return True
    for k in _ACTIVE_COUNT_KEYS:
        try:
            if int(j.get(k) or 0) >= 1:
                return True
        except (TypeError, ValueError):
            pass
    return any(s.lower() in _ACTIVE_STATUS for s in _all_raw_statuses(j))


def _has_unknown_status(row: dict) -> bool:
    """列表行是否带有既非活跃也非已知终态的未知/冲突状态字段（_job_evidence、find_old、_old_job 与 _check_recover_slot 共用，#1150）。"""
    return any(st.lower() not in _STOPPED_STATUS and st.lower() not in _ACTIVE_STATUS for st in _all_raw_statuses(row))


def _row_status_ambiguous(row: dict) -> bool:
    """非活跃列表行若未具备明确终态证据（含未知/冲突状态、仅有非 runningCount 计数、或完全缺失状态与计数字段），
    统一视为状态不明，绝不凭空当作已停（_job_evidence、_lookup_job、find_old、_old_job 与 _check_recover_slot 唯一共用，#1150）。"""
    return (not _job_active(row)) and (not _row_confirmed_stopped(row))


def _row_confirmed_stopped(row: dict) -> bool:
    """严格判断列表行是否具备明确非活跃终态证据（stop_job 与 run_grab_reconcile 唯一共用，#1150）：
    - 任一活跃迹象（_job_active，含 status/taskStatus 任一字段活跃）直接返回 False；
    - 存在非空 status/taskStatus 时要求全部非空状态值均在已知终态集合 _STOPPED_STATUS 内，拒绝未知或冲突状态伪造停机；
    - 缺失状态字段时（SCM /workManage/list 正常行），要求存在合法整数 runningCount == 0 且已提供的活跃计数键均为 0，
      仅有 waitingCount=0 或缺 runningCount 绝不判停。"""
    if _job_active(row):
        return False
    sts = [s.lower() for s in _all_raw_statuses(row)]
    if sts:
        return all(st in _STOPPED_STATUS for st in sts)
    rc = row.get("runningCount")
    if rc is None or isinstance(rc, bool):
        return False
    try:
        if int(rc) != 0:
            return False
    except (TypeError, ValueError):
        return False
    for k in _ACTIVE_COUNT_KEYS:
        v = row.get(k)
        if v is None or isinstance(v, bool):
            continue
        try:
            if int(v) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _roles_state(roles: list[dict] | None) -> tuple[Literal["active", "terminal", "unknown"], bool]:
    """多角色状态严格转换：返回 (state, has_unknown_code)。
    - 任一角色为活跃态（0/1/6 等）→ active；
    - 角色非空且全部角色 status ∈ {2,3,4,5} → terminal；
    - 空角色、缺 status、含未知状态码 → unknown（若含非空未识别状态码则 has_unknown_code=True）。"""
    if not isinstance(roles, (list, tuple)):
        return "unknown", False
    role_rows = [r for r in roles if isinstance(r, dict)]
    if not role_rows:
        return "unknown", False
    if any(_job_active(r) for r in role_rows):
        return "active", False
    all_sts = [[s.lower() for s in _all_raw_statuses(r)] for r in role_rows]
    if all(sts and all(st in _ROLE_ALL_TERMINAL_CODES for st in sts) for sts in all_sts):
        return "terminal", False
    has_unknown_code = any(bool(st) and st not in _ROLE_ALL_TERMINAL_CODES for sts in all_sts for st in sts)
    return "unknown", has_unknown_code


def _roles_running(roles: list[dict]) -> bool:
    """创建中或排队中仍算活跃，但不能作为新机已运行的证据。"""
    return any(_raw_status(r) == "1" or _running(r) for r in roles if isinstance(r, dict))


def synthetic_row_from_roles(slot: dict, known_id: str, roles: list[dict], boot_rec: dict | None, *,
                             pos_gpus: Callable[[object], int | None],
                             default_created: str | None = None) -> dict:
    """已知 ID 经 roles 确认活跃但未出现在首页时，构造与列表行兼容的最小行结构。
    优先取角色自带 createTime → boot_rec.created → default_created，确保新提交场景永不产出 createTime=None。"""
    is_run = _roles_running(roles)
    is_wait = any(_raw_status(r) in ("0", "6") for r in roles if isinstance(r, dict))
    role_created = next((r.get("createTime") for r in roles if isinstance(r, dict) and r.get("createTime")), None)
    created = role_created or (boot_rec or {}).get("created") or default_created
    row: dict[str, Any] = {
        "id": known_id,
        "taskName": slot["job"],
        "poolName": slot["pool"],
        "runningCount": 1 if is_run else 0,
        "waitingCount": 1 if (is_wait and not is_run) else 0,
        "createTime": created,
    }
    first_st = next((_raw_status(r) for r in roles if isinstance(r, dict) and _raw_status(r)), "")
    if first_st:
        row["status"] = first_st
    g = roles_gpu_total(roles, pos_gpus=pos_gpus)
    if g is not None:
        row["gpuTotal"] = g
    return row


def _slot_job_key(j: dict) -> tuple[str | None, str | None]:
    return j.get("taskName"), j.get("poolName")


def _clone_ssh_port(c: dict | None) -> str | None:
    """从克隆配置提取 22 端口映射的宿主机端口（供 submit_job 在历史截断时交叉验证新作业）。"""
    if not isinstance(c, dict):
        return None
    for role in c.get("cloneTaskRoleVOList") or []:
        if not isinstance(role, dict):
            continue
        for pm in role.get("cloneTaskHostPortDTOList") or []:
            if isinstance(pm, dict) and str(pm.get("containerPort")) == "22" and pm.get("hostPort") not in (None, ""):
                return str(pm["hostPort"])
    return None


def _fail_detail(d: dict, limit: int = 250) -> str:
    """提取作业行或角色的报错说明（截断至 limit 字保留核心报错）。"""
    for k in _FAIL_DETAIL_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip()
            return s if len(s) <= limit else s[:limit] + "…"
    return ""


def _fmt_fail_msg(prefix: str, raw_st: str, detail: str, *, fallback_st: str = "异常") -> str:
    st_label = _ROLE_STATUS_NAMES.get(raw_st, raw_st) or fallback_st
    if detail:
        return f"{prefix}（{st_label}）：{detail}"
    return f"{prefix}（{st_label}），请到平台查看作业日志"


def _job_failed(j: dict, roles: list[dict] | None = None) -> str | None:
    """平台上该作业是否已进入明确失败或非运行终态（用于 submit_job 快速识别失败避免空等超时，#562、#567）。
    若列表行仍处于运行/排队/等待/创建等活跃态（_job_active），绝不判失败。
    同时支持列表行本身（failedCount/status/taskStatus）与角色详情 workTaskRoleVOList（status 0/1/6 活跃、3 失败、2/4/5 非运行终态及 remark）。"""
    if _job_active(j):
        return None
    try:
        failed_n = int(j.get("failedCount") or 0)
    except (TypeError, ValueError):
        failed_n = 0
    raw_st = _raw_status(j)
    st_low = raw_st.lower()
    if failed_n >= 1 or st_low in _FAILED_STATUS or st_low in _ROLE_FAIL_CODES:
        return _fmt_fail_msg("平台新作业进入失败终态", raw_st, _fail_detail(j), fallback_st="失败" if failed_n >= 1 else "异常")
    role_rows = [r for r in (roles or ()) if isinstance(r, dict)]
    if not role_rows:
        return None
    # 1) 任一角色明确失败（status=="3" 或命中 _FAILED_STATUS）：立即返回失败原因
    for role in role_rows:
        r_st = _raw_status(role)
        r_low = r_st.lower()
        if r_low in _ROLE_FAIL_CODES or r_low in _FAILED_STATUS:
            return _fmt_fail_msg("平台新作业进入失败终态", r_st, _fail_detail(role), fallback_st="失败")
    # 2) 无明确失败角色时，任一角色仍处于活跃态（0 创建中 / 1 运行中 / 6 等待中 等）则继续等
    if any(_job_active(role) for role in role_rows):
        return None
    # 3) 全部角色均已进入非运行终态（2 成功/已结束、4 暂停、5 停止）：判定为未进入运行态的终态失败
    if all(_raw_status(role).lower() in _ROLE_TERMINAL_CODES for role in role_rows):
        picked = next((role for role in role_rows if _fail_detail(role)), role_rows[0])
        return _fmt_fail_msg("平台新作业未进入运行态", _raw_status(picked), _fail_detail(picked), fallback_st="已终止")
    return None


def _is_unique_attempt_job(job_name: Any, attempt_id: Any) -> bool:
    """判断作业名是否携带本轮唯一尝试 ID 后缀（submit_job 与 run_grab_reconcile 唯一共用，#1503）。"""
    return bool(attempt_id and job_name and str(job_name).endswith("-" + str(attempt_id)))


def _is_capacity_refusal(msg: str) -> bool:
    """只在平台明确拒收本次提交后识别库存竞争/释放同步延迟，权限与配额错误绝不误判（submit_job 与 run_grab 唯一共用）。"""
    msg = msg.casefold()
    if any(word in msg for word in ("权限", "配额", "余额", "quota", "permission", "privilege", "balance")):
        return False
    return any(word in msg for word in (
        "超出可用数量", "可用数量不足", "资源不足", "库存不足", "无可用", "已满", "capacity", "insufficient",
    ))


def drop_pending(e: dict | None) -> bool:
    """这一台在看板上关了机、登记还没删成（dropped.pending）：自动续租与自动拉起的候选（_active_slots）不算它，finish_drops 下一轮再删。"""
    return bool(((e or {}).get("dropped") or {}).get("pending"))


def _grab_short_spec_reason(note: str | None) -> str:
    txt = str(note or "")
    if "排队" in txt:
        return "排队中"
    if "不可调度" in txt:
        return "不可调度"
    if "超过规格上限" in txt:
        return "无足卡规格"
    return "无兼容规格"


def stopped_evidence(plat: dict, sid: str, after: float | None, down_since: float | None,
                     require_evidence: bool) -> tuple[float, object] | None:
    """先核对时刻与身份。旧记录可缺证据字段，仍需继续比对开机记录。"""
    pt = plat.get("t")
    if not pt or sid not in (plat.get("stopped") or ()):
        return None
    if after is not None and pt < after:
        return None
    if down_since is not None and pt < down_since - SYNC_GRACE_S:
        return None
    ev = (plat.get("stopped_evidence") or {}).get(sid)
    if require_evidence:
        if not isinstance(ev, dict) or not ev.get("identity_ok"):
            return None
    elif isinstance(ev, dict) and ev.get("identity_ok") is False:
        return None
    return pt, ev


def stopped_matches(evidence: tuple[float, object], b_rec: dict, cur_jid: str | None) -> tuple[bool, float | None]:
    """核对后更换作业时，旧停机证据失效。"""
    pt, ev = evidence
    if isinstance(ev, dict) and ev.get("job_id") not in (None, ""):
        if cur_jid is not None and cur_jid != str(ev["job_id"]):
            return False, None
    elif cur_jid is not None:
        ev_t = ev.get("confirmed_at") if isinstance(ev, dict) and ev.get("confirmed_at") else pt
        if (b_rec.get("t") or 0) > ev_t:
            return False, None
    return True, pt
