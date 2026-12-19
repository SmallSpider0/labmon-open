"""服务端存储域。只解析配置和快照，不读本机文件，也不探测远端挂载。"""
from __future__ import annotations

from typing import Any, Mapping, TypedDict

from .worker.pure import POOL_ID_RE, is_abs_path, matching_mount, norm_path, sensitive_root_reason

DEFAULT_WORKER_HOME_DIR = "labmon"
_DOMAIN_PATHS = ("data_root", "worker_home", "shared")


class HostStorage(TypedDict, total=False):
    """共享主机的可见挂载字段，不含连接信息或整个存储域表。"""
    shared: list[str]
    storage_id: str
    read_storage: list[str]


def mount_roots(shared: object) -> list[str]:
    values = shared if isinstance(shared, (list, tuple)) else [shared]
    return [s.strip().rstrip("/") for s in values if isinstance(s, str) and s.strip()]


def shared_mounts(shared: object) -> list[str]:
    """共享盘挂载点只认有效绝对路径，供看板和 worker 使用。"""
    return [norm_path(r) for r in mount_roots(shared) if is_abs_path(r)]


def shared_mount_for(shared: object, data_root: object, path: str | None = None) -> str | None:
    """显式路径只认包含它的最长挂载点。未指定路径时匹配工作根，未命中则取首个有效挂载点。"""
    roots = shared_mounts(shared)
    target = path if path is not None else data_root
    return matching_mount(target, roots) or (roots[0] if roots and path is None else None)


def storage_domain_id(h: Mapping[str, Any]) -> str | None:
    """旧式主机没有命名域。临时机的 storage 是用量列表。"""
    key = h.get("storage_id", h.get("storage"))
    return key if isinstance(key, str) and key else None


def storage_root(h: Mapping[str, Any]) -> str:
    """当前主机的工作根，保留旧配置的分层目录。"""
    return str(h.get("data_root") or "")


def _shared(h: Mapping[str, Any]) -> object:
    return None if h.get("standalone") else h.get("shared")


def shared_roots(h: Mapping[str, Any]) -> list[str]:
    """可达的共享挂载点，命名域的主根在前。"""
    return shared_mounts(_shared(h))


def public_root(h: Mapping[str, Any]) -> str:
    """公共资源优先取覆盖工作根的共享挂载点，缺省沿用工作根。"""
    work = storage_root(h)
    return shared_mount_for(_shared(h), work) or work.rstrip("/")


def host_storage(h: Mapping[str, Any], cfg: Mapping[str, Any] | None = None) -> HostStorage:
    """配置、快照与授权成员共用的挂载投影。原始主机条目可随整份配置传入。"""
    if cfg is not None and isinstance(h.get("storage"), str):
        h = _resolve_host(dict(h), _domains(cfg.get("storage", {})))
    out: HostStorage = {"shared": shared_roots(h)}
    if key := storage_domain_id(h):
        out["storage_id"] = key
        out["read_storage"] = list(h.get("read_storage") or [])
    return out


def inherit_domain(host: dict, template: dict, *, write: bool = False) -> None:
    """模板路径未被组内配置替换时才继承域。落盘只写引用，避免固化推导路径。"""
    key = storage_domain_id(template)
    if not key or any(host.get(k) != template.get(k) for k in _DOMAIN_PATHS):
        return
    host["read_storage"] = list(template.get("read_storage") or [])
    if write:
        for k in _DOMAIN_PATHS:
            host.pop(k, None)
        host["storage"] = key
    else:
        host["storage_id"] = key


def _slashes(raw: str) -> str:
    # 重复的前导斜杠不能绕过系统目录和挂载点校验。
    value = raw.strip().replace("\\", "/")
    return "/" + value.lstrip("/") if value.startswith("//") else value


def _directory(raw: object, field: str) -> str:
    if not isinstance(raw, str) or not is_abs_path(raw):
        raise ValueError(f"{field} 必须是非空绝对路径")
    # 在 norm_path 消掉 .. 之前校验原始路径段。
    if any(ord(c) < 32 for c in raw):
        raise ValueError(f"{field} 不能包含控制字符")
    value = _slashes(raw)
    reason = sensitive_root_reason(value)
    path = norm_path(value)
    if reason or path.lower() == "/var":
        raise ValueError(f"{field} 不能包含 .. 或控制字符，也不能使用根目录或系统敏感目录")
    return path


def _domains(raw: object) -> dict[str, dict]:
    if not isinstance(raw, dict):
        raise ValueError("存储域要写成 [storage.<id>] 表")
    domains = {}
    for key, row in raw.items():
        if not isinstance(key, str) or not POOL_ID_RE.fullmatch(key):
            raise ValueError("存储域 ID 须以字母开头，只含字母、数字、下划线或短横线，最多 32 位")
        name = f"[storage.{key}]"
        if not isinstance(row, dict) or "root" not in row:
            raise ValueError(f"{name} 必须填写 root")
        root = _directory(row["root"], f"{name} 的 root")
        home = _directory(row.get("worker_home", f"{root}/{DEFAULT_WORKER_HOME_DIR}"), f"{name} 的 worker_home")
        domains[key] = {**row, "root": root, "worker_home": home}
    return domains


def check_local_dir(h: Mapping[str, Any]) -> None:
    """只限制命名域，旧式共享机可能已有盘内临时目录。"""
    local = h.get("local_dir")
    if storage_domain_id(h) and local:
        if not isinstance(local, str) or matching_mount(_slashes(local), shared_roots(h)):
            raise ValueError(f"主机 {h.get('id')} 的 local_dir 必须是共享挂载点以外的本地目录")


def _resolve_host(h: dict, domains: dict[str, dict]) -> dict:
    name = f"主机 {h.get('id', '?')}"
    if "storage" not in h:
        if "read_storage" in h and not storage_domain_id(h):
            raise ValueError(f"{name} 使用 read_storage 时须指定主存储域 storage")
        return h
    if "data_root" in h:
        raise ValueError(f"{name} 不能同时填写 storage 和 data_root")
    if h.get("standalone", False) is not False:
        raise ValueError(f"{name} 指定 storage 后不能设 standalone = true，请省略 standalone")
    primary = h["storage"]
    reads = h.get("read_storage", [])
    if not isinstance(reads, list):
        raise ValueError(f"{name} 的 read_storage 必须是存储域 ID 列表")
    for key in (primary, *reads):
        if not isinstance(key, str) or key not in domains:
            raise ValueError(f"{name} 引用了未定义的存储域 {key!r}")
    domain = domains[primary]
    home = domain["worker_home"]
    if "worker_home" in h and _directory(h["worker_home"], f"{name} 的 worker_home") != home:
        raise ValueError(f"{name} 的 worker_home 与 [storage.{primary}] 不一致，请删除主机上的覆盖值")
    ids = list(dict.fromkeys([primary, *reads]))
    mounts = list(dict.fromkeys(domains[k]["root"] for k in ids))
    out = dict(h, storage_id=primary, read_storage=ids[1:], standalone=False,
               data_root=domain["root"], worker_home=home, shared=mounts)
    del out["storage"]
    check_local_dir(out)
    return out


def normalize(data: dict) -> dict:
    """从原始主机清单推导运行时字段。只替换新格式的条目，保留其余字段。"""
    hosts = data.get("hosts") or []
    if "storage" not in data and not any(isinstance(h, dict) and ("storage" in h or "read_storage" in h) for h in hosts):
        return data
    domains = _domains(data.get("storage", {}))
    resolved = [_resolve_host(h, domains) if isinstance(h, dict) else h for h in hosts]
    by_id = {str(h.get("id")): storage_domain_id(h) for h in resolved if isinstance(h, dict)}
    pools = data.get("pools")
    if isinstance(pools, dict):
        for pid, pool in pools.items():
            names = pool.get("hosts") if isinstance(pool, dict) else None
            if isinstance(names, list):
                ids = {by_id.get(key.strip()) for key in names if isinstance(key, str)}
                if len(ids - {None}) > 1:
                    raise ValueError(f"[pools.{pid}] 中的主机必须引用同一个主存储域 storage")
    return {**data, "storage": domains, "hosts": resolved}
