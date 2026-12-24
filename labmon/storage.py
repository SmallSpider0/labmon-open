"""服务端存储域。解析配置、快照与成员目录绑定，不读本机文件，也不探测远端挂载。"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Literal, Mapping, NamedTuple, TypedDict

from .worker import pure as WP
from .worker.pure import POOL_ID_RE, is_abs_path, matching_mount, norm_path, sensitive_root_reason

DEFAULT_WORKER_HOME_DIR = "labmon"
PUBLIC_RES_DIRS = WP.PUBLIC_RES_DIRS
_RESERVED = {*PUBLIC_RES_DIRS, DEFAULT_WORKER_HOME_DIR, "users", "projects", "archive"}
_DOMAIN_PATHS = ("data_root", "worker_home", "shared")


class HostStorage(TypedDict, total=False):
    """共享主机的可见挂载字段，不含连接信息或整个存储域表。"""
    shared: list[str]
    storage_id: str
    read_storage: list[str]


def _trim_root(path: str) -> str:
    """去掉尾斜杠时保留 Windows 盘根。"""
    trimmed = path.rstrip("/")
    return path[:3] if len(trimmed) == 2 and WP.WIN_DRIVE_RE.match(path) else trimmed


def mount_roots(shared: object) -> list[str]:
    values = shared if isinstance(shared, (list, tuple)) else [shared]
    return [_trim_root(s.strip()) for s in values if isinstance(s, str) and s.strip()]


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


def public_root(h: Mapping[str, Any], *, home_kind: str | None = None) -> str:
    """独立机只认配置的工作根，临时实例的公共挂载由执行端显式指定。"""
    if home_kind is None:
        from .caps import caps_of_entry
        home_kind = caps_of_entry(h, pool_map={}).home[0]
    if home_kind == "ephemeral":
        return str((h.get("status") or {}).get("public_root") or "")
    if h.get("data_root_defaulted"):
        return ""
    work = storage_root(h)
    return shared_mount_for(_shared(h), work) or _trim_root(work)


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


def _check_domain_id(key: str) -> None:
    if not isinstance(key, str) or not POOL_ID_RE.fullmatch(key):
        raise ValueError("存储域 ID 须以字母开头，只含字母、数字、下划线或短横线，最多 32 位")


def _domains(raw: object) -> dict[str, dict]:
    if not isinstance(raw, dict):
        raise ValueError("存储域要写成 [storage.<id>] 表")
    domains = {}
    for key, row in raw.items():
        _check_domain_id(key)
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


class MemberDirs(NamedTuple):
    """新建首选、已确认可访问的目录和首选来源。只有显式绑定能给出访问集合。"""
    primary: str
    allowed: tuple[str, ...]
    source: Literal["bound", "discovered", "new"]


def member_domain(host_or_domain: str | Mapping[str, Any]) -> str:
    key = host_or_domain if isinstance(host_or_domain, str) else storage_domain_id(host_or_domain)
    if not key:
        raise ValueError("请指定有效的主存储域")
    _check_domain_id(key)
    return key


def _dir_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


def _check_name(name: object, reserved: set[str]) -> str:
    if (not isinstance(name, str) or not name or name != name.strip() or name.startswith(".")
            or name.endswith(".") or ".." in name or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name)):
        raise ValueError("个人目录须为非隐藏的一级目录名，不能有首尾空白、路径分隔符、连续两点或非法字符")
    stem = name.partition(".")[0].rstrip().upper()
    if (re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", stem)
            or _dir_key(name) in _RESERVED or _dir_key(name) in reserved):
        raise ValueError(f"个人目录 {name} 与保留目录或设备名冲突")
    return name


def _table(data: dict, key: str) -> dict:
    table = data.get(key, {})
    if not isinstance(table, dict):
        raise ValueError(f"owners.json 中的 {key} 须为对象，请管理员检查存储域绑定")
    return table


def _members(data: dict, domain: str) -> dict:
    return _table(_table(_table(data, "storage"), domain), "members")


def member_references(data: dict, account: str) -> list[str]:
    """删号和移除域配置后仍须能查到原记录，不能按当前账号或主机过滤。"""
    refs = []
    for domain in _table(data, "storage"):
        for name, row in _members(data, domain).items():
            if name.strip().lower() == account.strip().lower():
                aliases = row.get("aliases") if isinstance(row, dict) else None
                dirs = [row.get("primary")] if isinstance(row, dict) else []
                if isinstance(aliases, list):
                    dirs.extend(aliases)
                label = "、".join(d for d in dirs if isinstance(d, str) and d)
                refs.append(f"存储域 {domain}（{label or '绑定异常'}，请先解绑或迁移）")
    return refs


class _Binding(NamedTuple):
    uid: str | None
    dirs: tuple[str, ...]

    def matches(self, user: dict) -> bool:
        return isinstance(self.uid, str) and bool(self.uid) and self.uid == user.get("uid")


def _checked_members(data: dict, domain: str, reserved: set[str]) -> dict[str, _Binding]:
    """读写共用校验。已删账号、代次过期的目录也保留占位，直到管理员明确解绑。"""
    result: dict[str, _Binding] = {}
    occupied: set[str] = set()
    for account, row in _members(data, domain).items():
        key = account.strip().lower()
        if not key or key in result or not isinstance(row, dict) or not isinstance(row.get("aliases", []), list):
            raise ValueError(f"存储域 {domain} 的成员绑定重复或格式错误，请管理员重新确认")
        dirs = tuple(_check_name(d, reserved) for d in (row.get("primary"), *row.get("aliases", [])))
        for name in dirs:
            folded = _dir_key(name)
            if folded in occupied:
                raise ValueError(f"存储域 {domain} 的个人目录 {name} 重复，请管理员重新确认")
            occupied.add(folded)
        result[key] = _Binding(row.get("uid"), dirs)
    return result


def update_member_dirs(data: dict, domain: str, account: str, uid: str | None,
                       primary: str | None, aliases: list[str], reserved: set[str]) -> None:
    """在持锁的原始记录上整组替换。允许为已删账号和已移除的存储域解绑。"""
    key = account.strip().lower()
    members = _members(data, domain)
    matches = [name for name in members if name.strip().lower() == key]
    if primary is None and (aliases or not matches):
        raise ValueError("解绑须指定已有的成员绑定，不能同时填写别名")
    if not isinstance(aliases, list) or (primary is not None and not uid):
        raise ValueError("请指定有效账号，历史别名须为列表")
    for name in matches:
        del members[name]
    if primary is None:
        return
    members[key] = {"primary": primary, "aliases": aliases, "uid": uid}
    data.setdefault("storage", {}).setdefault(domain, {})["members"] = members
    _checked_members(data, domain, reserved)


def member_owners(data: dict, domain: str, users: dict, people: dict, reserved: set[str]) -> dict[str, str]:
    """已确认的个人目录按本代账号关联的人员分组，缺人员绑定时保留账号名。"""
    checked = _checked_members(data, domain, reserved)
    owners = {}
    for name, user in users.items():
        binding = checked.get(name.lower())
        if binding and binding.matches(user):
            for directory in binding.dirs:
                owners[directory] = people[name][0] or name
    return owners


def resolve_member_dirs(account: str, host_or_domain: str | Mapping[str, Any], *, data: dict,
                        user: dict, reserved: set[str], discover: Callable[[], Mapping[str, str]]) -> MemberDirs:
    """有绑定只认本代。无绑定时按同盘目录推导唯一候选，冲突时禁止回退。"""
    domain = member_domain(host_or_domain)
    key = account.strip().lower()
    members = _checked_members(data, domain, reserved)
    if binding := members.get(key):
        if binding.matches(user):
            return MemberDirs(binding.dirs[0], binding.dirs, "bound")
        raise ValueError(f"存储域 {domain} 的账号身份代次不匹配，请管理员重新确认绑定")
    relations = discover()
    candidates = [name for name, kind in relations.items() if kind == "self"]
    if len(candidates) > 1:
        raise ValueError(f"存储域 {domain} 有多个候选目录，请管理员显式绑定")
    primary = _check_name(candidates[0] if candidates else key, reserved)
    occupied = {_dir_key(d) for row in members.values() for d in row.dirs}
    occupied.update(_dir_key(name) for name, kind in relations.items() if kind != "self")
    if _dir_key(primary) in occupied:
        raise ValueError(f"存储域 {domain} 的候选目录已被占用，请管理员确认绑定")
    return MemberDirs(primary, (), "discovered" if candidates else "new")


class ProjectDirs(NamedTuple):
    """个人前缀、范围说明与实盘校验参数。别名只用于已有清单。"""
    prefix: str | None = None
    label: str = ""
    child: bool = False
    aliases: tuple[str, ...] = ()
    work: str = ""
    outside: bool = False
    shared: str = ""

    def base(self, fallback: str = "") -> str:
        root = self.prefix or fallback or self.work
        return projects_dir(root) if root else ""

    def reuse(self, root: str) -> bool:
        """共享盘新增清单不沿用别名或其他成员的登记。"""
        return not self.shared or _inside(root, self.base(), True)


def projects_dir(prefix: str) -> str:
    """前缀可能已包含 projects，项目初始化与清单推导只追加一次。"""
    base = prefix.rstrip("/")
    return base if base.endswith("/projects") else f"{base}/projects"


def allow_outside_root(h: Mapping[str, Any], owner: str | None, account: str | None) -> bool:
    """只给开启原地运行的机主，保留无用户的内部调用。"""
    return bool(h.get("allow_outside_root") and (account is None or owner == account.lower()))


def _expand_user_prefix(tmpl: str, account: str, person: str | None, directory: str) -> str:
    if not any(tok in tmpl for tok in WP.USER_PREFIX_PLACEHOLDERS):
        return WP.list_path(tmpl, account)
    return norm_path(tmpl.replace("{user}", account).replace("{user_lower}", account.lower())
                     .replace("{person}", person or account).replace("{disk_dir}", directory))


def project_dirs(account: str, label: str, *, work: str = "", shared: str = "",
                 member: MemberDirs | None = None, template: str = "", person: str | None = None,
                 outside: bool = False) -> ProjectDirs:
    """统一生成新建前缀和旧目录范围。标准布局仅允许 projects 下的项目子目录。"""
    # 旧池常预填标准模板。命名域的目录名只取本域绑定，不借用全局计量表。
    if shared and template:
        for token in WP.USER_PREFIX_PLACEHOLDERS:
            base = WP.list_path(shared, token)
            if norm_path(template) in (base, projects_dir(base)):
                template = ""
                break

    def prefix(directory: str) -> str:
        if template:
            return _expand_user_prefix(template, account, person, directory)
        if work:
            return WP.list_path(work, f"users/{account.lower()}/projects")
        return projects_dir(WP.list_path(shared, directory))

    primary = prefix(member.primary if member else "")
    aliases = tuple(prefix(d) for d in member.allowed if d != member.primary) if member else ()
    return ProjectDirs(primary, label, not template, aliases, work, outside, shared)


def _tilde_prefix_ok(nr: str, tilde_pref: str, require_child: bool) -> bool:
    """当受控前缀含 ~/（远端 HOME 未知）时按路径段严格比对，绝不用看板本机 HOME 展开远端路径。"""
    rel_segs = WP.path_parts(tilde_pref[2:])
    nr_segs = WP.path_parts(nr)
    if not rel_segs or len(nr_segs) < len(rel_segs) + 1:
        return False
    win = bool(WP.WIN_DRIVE_RE.match(nr))
    norm = (lambda s: s.lower()) if win else (lambda s: s)
    want = [norm(s) for s in rel_segs]
    got = [norm(s) for s in nr_segs]
    min_after = 1 if require_child else 0
    # 前置至少 1 段 HOME（如 /root、/home/lab、C:/Users/lab），且后置满足 require_child
    max_start = len(got) - len(want) - min_after
    for i in range(1, max_start + 1):
        if got[i:i + len(want)] == want:
            return True
    return False


def _inside(root: str, prefix: str, child: bool) -> bool:
    if prefix.startswith("~/") and not root.startswith("~/"):
        return _tilde_prefix_ok(root, prefix, child)
    return WP.path_under(root, prefix) and (not child or WP.path_key(root) != WP.path_key(prefix))


def project_fence(dirs: ProjectDirs, root: str, *, create: bool = False, init_base: bool = False,
                  registered: Callable[[], bool] | None = None) -> tuple[str | None, bool]:
    """选择实际命中的围栏，供 worker 复核。旧项目只按已核实的具体根目录放行。"""
    if not dirs.prefix:
        return None, False
    if init_base and WP.path_key(root) == WP.path_key(dirs.base()):
        return dirs.prefix, False
    child = dirs.child or create
    if _inside(root, dirs.prefix, child):
        return dirs.prefix, child
    if not create:
        for alias in dirs.aliases:
            if _inside(root, alias, child):
                return alias, child
    if dirs.work:
        if _inside(root, projects_dir(dirs.work), True) and registered and registered():
            return projects_dir(dirs.work), True
        if (dirs.outside and not _inside(root, WP.list_path(dirs.work, "users"), False)
                and not _inside(dirs.work, root, False) and not _inside(dirs.prefix, root, False)
                and not _inside(projects_dir(dirs.work), root, False)):
            return None, False
    hint = f"{dirs.prefix}/<项目>/" if child else f"{dirs.prefix}/"
    raise ValueError(f"{dirs.label}要求清单目录位于 {hint} 下（当前：{root}）")
