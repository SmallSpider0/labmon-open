"""临时实例类型、计费归属与活跃数。只读调用方提供的观测和租约。"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, cast


COLAB_POOL_PREFIX = "colab:"
USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
COLAB_POOL_RE = re.compile(r"^colab:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
UNMONITORED_GAP_S = 600          # ephemeral_unmonitored：首次偏高后要再隔满 10 分钟的一次同步仍偏高才报（避开开卡空档与 --unassign-delay 300 宽限，#676）


def valid_endpoint(value: object) -> bool:
    """只接受不透明的实例标识，禁止把代理地址或查询串当作端点。"""
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}", value))


def web_session_key(endpoint: str) -> str:
    """池内稳定索引。所有远端操作仍核对完整端点，绝不把该键传给 CLI。"""
    return "web-" + hashlib.sha256(endpoint.encode()).hexdigest()[:24]


class ColabPoolError(Exception):
    """Colab 池配置、权限或原生队列操作错误，附带 HTTP 状态码。"""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = int(code)
        self.msg = str(msg)


def is_colab_pool_entry(hid: object) -> bool:
    """判断入口字符串是否以 colab: 开头（供 config.is_entry 统一识别）。"""
    return isinstance(hid, str) and hid.startswith(COLAB_POOL_PREFIX)


def is_colab_pool_id(hid: object) -> bool:
    """判断字符串是否为合法的 colab:<owner> 池标识。"""
    return isinstance(hid, str) and bool(COLAB_POOL_RE.fullmatch(hid))


def colab_pool_owner(hid: object) -> str | None:
    """从 colab:<owner> 提取 owner 部分，非法返回 None。"""
    if not is_colab_pool_id(hid):
        return None
    return cast(str, hid)[len(COLAB_POOL_PREFIX):]


def colab_pool_id(owner: str) -> str:
    """按账号名构造规范化 Colab 池 ID（colab:<owner_lower>）。"""
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner.strip()):
        raise ColabPoolError(400, f"Colab 池主账号名不合法：{owner!r}")
    return f"{COLAB_POOL_PREFIX}{owner.strip().lower()}"


def canonical_pool_id(hid: object) -> str:
    """校验并规范化 colab:<owner> 入口字符串，非法抛 400。"""
    if not isinstance(hid, str) or not is_colab_pool_id(hid.strip()):
        raise ColabPoolError(400, f"Colab 池标识格式不对：{hid!r}（应为 colab:<账号名>）")
    s = hid.strip()
    return f"{COLAB_POOL_PREFIX}{s[len(COLAB_POOL_PREFIX):].lower()}"


def _accel_spec(kind: str, vram_gb: float, ram_gb: int | None, cu_label: str, cu_level: int, *,
                tflops: int = 0, tflops_label: str = "", cu_rate_ref: float = 0.0,
                high_ram_gb: int | None = None, fixed_high_mem: bool = False, **details: Any) -> dict[str, Any]:
    """参考消耗与算力只供选档比较，不参与计费。未知的内存档不推算容量。"""
    return dict(type=kind, vram_gb=vram_gb, ram_gb=ram_gb, high_ram_gb=high_ram_gb,
                tflops=tflops, tflops_label=tflops_label, cu_label=cu_label, cu_level=cu_level,
                cu_rate_ref=cu_rate_ref, supports_high_mem=not fixed_high_mem,
                fixed_high_mem=fixed_high_mem, **details)


# 标称容量只供展示。worker_vram_mib 按小规格整 GiB 向下取值，另由 worker 统一预留余量。
COLAB_ACCEL_SPECS = {
    "T4": _accel_spec("GPU", 16, 13, "~1.1–1.8 CU/h", 1, worker_vram_mib=15 * 1024, tflops=65, tflops_label="65 TFLOPS", cu_rate_ref=1.5, high_ram_gb=51),
    "L4": _accel_spec("GPU", 24, 53, "~1.7–3.0 CU/h", 2, worker_vram_mib=22 * 1024, tflops=121, tflops_label="121 TFLOPS", cu_rate_ref=2.4, fixed_high_mem=True),
    "A100": _accel_spec("GPU", 40, 84, "~5.4–11.8 CU/h", 3, worker_vram_mib=39 * 1024, tflops=312, tflops_label="312 TFLOPS", cu_rate_ref=8.6, high_ram_gb=167, vram_label="40/80 GB", vram_max_gb=80),
    "G4": _accel_spec("GPU", 96, 177, "~8.7+ CU/h", 3, worker_vram_mib=89 * 1024, tflops=500, tflops_label="~500 TFLOPS", cu_rate_ref=10.0, fixed_high_mem=True, model="RTX PRO 6000"),
    "H100": _accel_spec("GPU", 80, 230, "~18+ CU/h", 4, worker_vram_mib=79 * 1024, tflops=989, tflops_label="~989 TFLOPS", cu_rate_ref=18.0, fixed_high_mem=True),
    "CPU": _accel_spec("CPU", 0, 13, "~0.07–0.24 CU/h", 1, tflops=0, tflops_label="纯 CPU", cu_rate_ref=0.15, high_ram_gb=51),
    "v5e1": _accel_spec("TPU", 16, 47, "~4.5 CU/h", 2, tflops=197, tflops_label="197 TFLOPS", cu_rate_ref=4.5, fixed_high_mem=True),
    "v6e1": _accel_spec("TPU", 32, None, "~4.1 CU/h", 2, tflops=918, tflops_label="918 TFLOPS", cu_rate_ref=4.1, fixed_high_mem=True),
}
VALID_COLAB_ACCELS = tuple(COLAB_ACCEL_SPECS)


def matching_lease(rec, leases):
    lease = leases.get(rec.get("host_id") or rec.get("id"))
    if lease and (not lease.get("instance_id") or lease["instance_id"] == rec.get("instance_id")):
        return lease
    return None


def is_colab_instance(rec: Mapping[str, Any], lease=None) -> bool:
    """托管绑定、明确的类型或 Colab 标识。个人池和单价均不能证明机器类型。"""
    if lease or is_colab_pool_id(rec.get("colab_pool")):
        return True
    if isinstance(rec.get("colab_instance"), bool):
        return rec["colab_instance"]
    kind = str(rec.get("kind") or "").strip().lower()
    if kind:
        return kind == "colab"
    hid = str(rec.get("host_id") or rec.get("id") or "")
    if hid.lower().startswith("colab") or "colab" in str(rec.get("label") or "").lower():
        return True
    return _declares_colab_accel(rec)


def _declares_colab_accel(rec: Mapping[str, Any]) -> bool:
    # Agent 会把普通 GPU 名自动填入 accel。只有推模式的主动规格声明可单独作为依据。
    if rec.get("mode") == "agent" or rec.get("eph"):
        return False
    accel = re.sub(r"^(?:\d+x|NVIDIA |Tesla )", "", str(rec.get("accel") or "").strip(), flags=re.I)
    return accel in COLAB_ACCEL_SPECS or accel in ("P100", "V100", "TPU") or accel.startswith("TPU ")


def instance_pool(rec, lease, owner_of):
    """每个实例只归一池。同实例租约优先，其次是托管池、已登记的个人池、项目主人和上报人。"""
    for key in ((lease or {}).get("pool_id"), rec.get("colab_pool"), rec.get("personal_pool")):
        if is_colab_pool_id(key):
            return canonical_pool_id(key)
    owner = (owner_of(rec["project"]) if rec.get("project") else None) or rec.get("pushed_by")
    return colab_pool_id(owner) if isinstance(owner, str) and USER_ID_RE.fullmatch(owner) else None


def counts_as_active(rec, lease, owner_of, pool_id):
    """只有本池在线的 Colab 物理机可抵扣本次活跃数。"""
    return (rec.get("state") == "online" and is_colab_instance(rec, lease)
            and instance_pool(rec, lease, owner_of) == pool_id)


def attach_colab_pool(entry, rec: Mapping[str, Any]) -> None:
    entry["colab_instance"] = is_colab_instance(rec)
    if rec.get("colab_pool"):
        entry["colab_pool"] = str(rec["colab_pool"])
    elif rec.get("personal_pool") and entry["colab_instance"]:
        entry["personal_pool"] = str(rec["personal_pool"])


def same_pool_idle(old, pool_id):
    """跨项目接替仅允许同池空闲实例。"""
    return bool(pool_id and old.get("colab_pool") == pool_id
                and not any(isinstance(j, dict) and j.get("status") == "running" for j in (old.get("jobs") or [])))


def same_binding(old, pid, bind, expected_launch_op_id):
    """重连时只有原任务和启动凭证均未改变才能继承日志与同步状态。"""
    return (
        isinstance(old, dict)
        and str(old.get("project") or "") == pid
        and (old.get("colab_pool") or None) == bind.get("colab_pool")
        and (old.get("materialized_job") or None) == bind.get("materialized_job")
        and (old.get("expected_launch_op_id") or None) == expected_launch_op_id
    )


def registration(rec, leases, owner_of, *, old=None, materialized_job=None):
    """注册和推模式共用。调用方只传同实例旧记录和已核验的池。"""
    old = old or {}
    rec = dict(rec, colab_pool=rec.get("colab_pool") or old.get("colab_pool"),
               personal_pool=old.get("personal_pool"))
    lease = matching_lease(rec, leases)
    if not rec.get("kind") and "colab_instance" in old:
        rec["colab_instance"] = old["colab_instance"]
    if not is_colab_instance(rec, lease):
        return {"colab_instance": False}
    pid = instance_pool(rec, lease, owner_of)
    if not (lease or rec["colab_pool"]):
        out: dict[str, Any] = {"colab_instance": True}
        if pid:
            out.update(personal_pool=pid, billing_kind="personal")
        return out
    return _pool_registration(pid, lease, old, materialized_job)


def _pool_registration(pid, lease, old, materialized_job):
    out: dict[str, Any] = {"colab_instance": True, "colab_pool": pid, "billing_kind": "pool"}
    if lease:
        if lease.get("attempt_id"):
            out["attempt_id"] = lease["attempt_id"]
        if lease.get("job_id") is None:
            return out
        out["pool_job_id"] = lease["job_id"]
    if isinstance(materialized_job, str) and materialized_job.strip():
        out["materialized_job"] = materialized_job.strip()
    elif materialized_job is True or (not lease and old.get("materialized_job")):
        out["materialized_job"] = old.get("materialized_job") or True
    return out


@dataclass
class Observation:
    """同一份实例观测用于入账、在线计数和选择告警项目。"""
    records: list[dict]
    online: list[dict]
    ended: float | None
    projects: list[str]

    def home(self, previous):
        if previous in self.projects:
            return previous
        candidates = (r for r in self.records if r.get("project") in self.projects)
        recent = max(candidates, key=_rec_active_t, default=None)
        return recent["project"] if recent else next(iter(self.projects), None)


def observe(pool_id, records, leases, owner_of, projects):
    mine, online = [], []
    ended = None
    for rec in records:
        lease = matching_lease(rec, leases)
        active = rec.get("state") == "online"
        if active:
            if not counts_as_active(rec, lease, owner_of, pool_id):
                continue
        elif not is_colab_instance(rec, lease) or instance_pool(rec, lease, owner_of) != pool_id:
            continue
        if lease:
            rec = dict(rec, colab_pool=pool_id, billing_kind="pool")
            rec.pop("personal_pool", None)
        mine.append(rec)
        if active:
            online.append(rec)
        else:
            end = rec.get("down_at") or rec.get("last_seen")
            if type(end) in (int, float) and math.isfinite(end) and end > 0:
                ended = max(ended or 0., float(end))
    return Observation(mine, online, ended, projects)


def _rec_active_t(rec: dict) -> float:
    ts = [rec.get(k) for k in ("last_seen", "down_at", "started_at")]
    return max((float(x) for x in ts if type(x) in (int, float)), default=0.)


ACTIVE_FIELDS = ("active", "active_at", "over_since", "over_project")


def metrics_watermark(state):
    """旧状态可能只有活跃采样时刻，不能用最近一次 Drive 或余额同步代替。"""
    return max((x for x in (state.get("metrics_updated"), state.get("active_at"))
                if type(x) in (int, float)), default=-1.)


@dataclass
class UsageSample:
    """事务接收实例快照，提交后才消费唤醒和费率回填。"""
    records: list[dict]
    observed: Observation | None = None
    accepted: bool = False
    previous_home: str | None = None

    def merge_active(self, merged, active, seen):
        obs = self.observed
        self.accepted = True
        self.previous_home = merged.get("over_project")
        since = home = None
        if obs is not None and active is not None and active > len(obs.online):
            since = merged.get("over_since")
            if since is None:
                since = seen
            home = obs.home(self.previous_home)
        merged.update(active=active, active_at=seen, over_since=since, over_project=home)
