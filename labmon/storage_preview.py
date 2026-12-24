"""离线存储迁移预览。只读原始配置与指定的本地目录，不访问看板。"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from . import caps, config, disk, storage
from .worker import osutil, pure
from .worker.disk import Pace, SCAN_IOPS

BLOCK = "禁止直接 mv（含硬编码前缀/venv，建议只读保留或重建）"
REVIEW = "人工确认后可归档/迁入公共区或成员目录"


def _reserved_dirs(spec: dict) -> set[str]:
    """成员绑定与历史扫描共用迁移前后的一级保留目录。"""
    return {storage._dir_key(top) for home in [spec["worker_home"], *spec.get("worker_homes", [])]
            if (top := disk.shared_top_dir(home, spec["root"], allow_nested=True))}


def migration_preview(data: dict, owners: dict) -> dict:
    """保留已有域，只为明确的旧共享挂载生成新表。全程不改输入。"""
    issues: list[str] = []
    rows = []
    domains: dict[str, dict] = {}
    raw = data.get("storage", {})
    hosts = data.get("hosts", [])
    if not isinstance(hosts, list) or any(not isinstance(h, dict) for h in hosts):
        raise ValueError("主机清单须使用 [[hosts]]")
    if not isinstance(raw, dict):
        storage._domains(raw)
    for key, spec in raw.items():
        try:
            domains.update(storage._domains({key: spec}))
        except ValueError as exc:
            issues.append(str(exc))

    current = domains.copy()

    def identify(root: str) -> str:
        matches = [key for key, spec in domains.items() if spec["root"] == root]
        if len(matches) > 1:
            raise ValueError(f"{root} 对应多个域，请人工指定 storage")
        if matches:
            return matches[0]
        n = 1
        while f"shared{n:02}" in raw or f"shared{n:02}" in domains:
            n += 1
        key = f"shared{n:02}"
        domains.update(storage._domains({key: {"root": root}}))
        return key

    fallback = ""
    if "shared_root" in data:
        issues.append("顶层 shared_root 仅作迁移线索。共用容器账号不能确定成员归属，请逐机核对挂载后移除此项")
        try:
            fallback = storage._directory(data["shared_root"], "shared_root")
        except ValueError as exc:
            issues.append(str(exc))

    planned = []
    users: dict[str, set[str]] = {}
    fleet = data["fleet"] if isinstance(data.get("fleet"), dict) else {}
    servers = fleet["servers"] if isinstance(fleet.get("servers"), list) else []
    active: dict[str, set[str]] = {}
    host_domains: dict[str, list[str]] = {}

    def remember(home: str | None, keys: list[str]) -> None:
        if path := caps.norm_shared_home_path(home):
            root = pure.matching_mount(path, [domains[k]["root"] for k in keys])
            for k in keys:
                if domains[k]["root"] == root:
                    active.setdefault(k, set()).add(path)

    for h in hosts:
        name = str(h.get("id", "?"))
        changes = []
        try:
            target = h
            resolved = storage._resolve_host(h, current)
            home = resolved.get("worker_home")
            if "storage" not in h:
                cap = caps.host_caps(h, pool_map={}, fleet_servers=servers)
                if cap.home[0] != "shared":
                    continue
                mounts = [storage._directory(path, f"{name} 的 shared") for path in storage.mount_roots(h.get("shared"))]
                if not mounts and fallback and not h.get("shared"):
                    mounts = [fallback]
                if not mounts:
                    issues.append(f"{name} 未确定共享挂载，请核对 shared，不能仅凭 data_root 推断")
                    continue
                work = storage.storage_root(h) or config.CLUSTER_DATA_ROOT
                root = storage.shared_mount_for(mounts, work)
                if not root:
                    continue
                key = identify(root)
                reads = [identify(m) for m in dict.fromkeys(mounts) if m != root]
                changes.append(f"{disk.LEGACY_DOMAIN} → {key}，确认同路径确为同盘，移除主机 shared、data_root 和 standalone")
                if fallback and fallback != root:
                    issues.append(f"{name} 挂载与顶层 shared_root 不同，请确认以 {root} 为准")
                if reads:
                    changes.append("核对 read_storage 对应的附加挂载和只读权限")
                if pure.norm_path(work) != root:
                    kind = "疑似成员子目录" if disk.shared_top_dir(pure.norm_path(work), root, allow_nested=True) else "与共享根不一致"
                    issues.append(f"{name} data_root={work} {kind}，请改用 storage 指向共享根 {root}")
                    changes.append(f"data_root 从 {work} 改为 {root}")
                home = cap.home[1]
                if home != domains[key]["worker_home"]:
                    changes.append(f"worker_home 从 {home} 变为 {domains[key]['worker_home']}，先核对租约与登记，确认后移除覆盖")
                target = {k: v for k, v in h.items() if k not in (*storage._DOMAIN_PATHS, "standalone")}
                target.update(storage=key, read_storage=reads)
                resolved = storage._resolve_host(target, domains)
            keys = [resolved["storage_id"], *resolved["read_storage"]]
            host_domains[name] = keys
            remember(home, keys)
            planned.append(target)
            users.setdefault(target["storage"], set()).update(config.host_users(resolved))
            root = storage.public_root(resolved, home_kind="shared")
            project = storage.project_dirs("", "", shared=root, member=storage.MemberDirs("<member>", (), "new"))
            if "storage" in h and h.get("shared"):
                changes.append("命名域已决定挂载，请核对 read_storage 后移除 shared")
            if h.get("user_root_prefix"):
                changes.append("核对 user_root_prefix 与标准项目目录的差异")
            rows.append(dict(id=name, storage=resolved["storage_id"], read_storage=resolved["read_storage"],
                             public_root=root, project_root=project.base() + "/<proj>", confirm=changes))
        except ValueError as exc:
            issues.append(str(exc))
    try:
        storage.normalize({"hosts": planned, "storage": domains, "pools": data.get("pools")})
    except ValueError as exc:
        issues.append(str(exc))

    # 常规池继承成员主机的目录，离线清单还可能带有已解析的池路径。
    pools = data.get("pools")
    if isinstance(pools, dict):
        for pool in pools.values():
            if isinstance(pool, dict) and isinstance(pool.get("hosts"), list):
                for hid in pool["hosts"]:
                    if isinstance(hid, str):
                        remember(pool.get("worker_home"), host_domains.get(hid.strip(), []))
    for server in servers or [{}]:
        if isinstance(server, dict) and not server.get("standalone"):
            remember(server.get("worker_home") or fleet.get("worker_home"), list(domains))

    report_domains = {k: dict(root=d["root"], worker_home=d["worker_home"], worker_homes=sorted(active.get(k, set())))
                      for k, d in domains.items()}
    snippets = []
    members = {}
    for key, spec in report_domains.items():
        if key not in raw:
            snippets.append(f"[storage.{key}]\nroot = {config._toml_val(spec['root'])}")
        try:
            bound = storage._checked_members(owners, key, _reserved_dirs(spec))
            members[key] = {d: account for account, binding in bound.items() for d in binding.dirs}
            missing = users.get(key, set()).difference(bound)
            if missing:
                issues.append(f"{key} 以下授权账号缺少成员绑定：{'、'.join(sorted(missing))}")
            elif not bound or any(not b.uid for b in bound.values()):
                issues.append(f"{key} 缺少成员绑定或账号代次，请核对主目录、历史别名与 uid")
        except ValueError as exc:
            issues.append(str(exc))
    return dict(diagnostics=issues, toml="\n\n".join(snippets), hosts=rows, members=members, history=None,
                domains=report_domains)


def _risks(path: Path, pace: Pace) -> list[str]:
    """只查元数据。遇到链接只读目标文本，读不全时不给出可迁入建议。"""
    pending = [path]
    risks = set()
    while pending:
        item = pending.pop()
        try:
            pace()
            st = item.lstat()
            if item.name in ("pyvenv.cfg", "conda-meta") or (item.parent.name == "bin" and item.name in ("activate", "python")):
                risks.add(item.name if item.parent.name != "bin" else f"bin/{item.name}")
            if osutil.is_reparse_point(item, st):
                if pure.has_path_anchor(os.readlink(item)):
                    risks.add("绝对路径符号链接")
            elif stat.S_ISDIR(st.st_mode):
                pending.extend(item.iterdir())
        except OSError:
            risks.add("核查不完整")
    return sorted(risks)


def scan_history(root: Path, report: dict, domain: str | None = None) -> list[dict]:
    """只深入候选目录。无绑定时仅按 projects 结构辨认待确认的个人根。"""
    if osutil.is_reparse_point(root, root.lstat()):
        raise ValueError("扫描根不能是符号链接")
    domains = report["domains"]
    if domain is None and len(domains) == 1:
        domain = next(iter(domains))
    if (domain or domains) and domain not in domains:
        raise ValueError("请用 --domain 指定扫描目录对应的存储域")
    spec = domains.get(domain, {})
    members = report["members"].get(domain, {})
    reserved = _reserved_dirs(spec) if spec else set()
    public = disk.public_dirs_for(spec.get("root"), [], [], [])
    pace = Pace(SCAN_IOPS)
    result = []

    def candidate(path: Path, reason: str) -> None:
        risks = _risks(path, pace)
        result.append(dict(path=path.relative_to(root).as_posix(), reason=reason, risks=risks,
                           advice=BLOCK if risks else REVIEW))

    def directory(path: Path) -> bool:
        pace()
        st = path.lstat()
        return stat.S_ISDIR(st.st_mode) and not osutil.is_reparse_point(path, st)

    for top in sorted(root.iterdir()):
        if storage._dir_key(top.name) in reserved:
            continue
        if not directory(top):
            if top.is_symlink():
                candidate(top, "根下链接")
            continue
        if disk.owner_of(top.name, members, [], public) == disk.PUBLIC:
            continue
        projects = Path(storage.projects_dir(top.as_posix()))
        try:
            standard = projects != top and directory(projects)
        except FileNotFoundError:
            standard = False
        if top.name not in members and (not standard or members):
            candidate(top, "未绑定的成员目录，请核对项目归属" if standard else "根下裸目录，核对项目或旧工作区归属")
            continue
        for child in sorted(top.iterdir()):
            if child == projects and standard:
                continue
            if directory(child) or child.is_symlink():
                misplaced = child.name in members and members[child.name] != members.get(top.name)
                candidate(child, "疑似放错成员目录，请核对归属" if misplaced else "成员目录下的非标准目录或链接")
    return result


def render(report: dict) -> str:
    lines = ["① 当前配置诊断", *(report["diagnostics"] or ["未发现静态配置问题"]),
             "② 推荐迁移片段（仅预览）", report["toml"] or "没有新增存储域"]
    for row in report["hosts"]:
        reads = f"  read_storage = {config._toml_val(row['read_storage'])}" if row["read_storage"] else ""
        lines.append(f"{row['id']}  storage = {config._toml_val(row['storage'])}{reads}  "
                     f"public_root={row['public_root']}  project_root={row['project_root']}")
        lines.extend(f"  需确认：{change}" for change in row["confirm"])
    lines.append("③ 历史目录人工核查清单")
    if not report["history"]:
        lines.append("未指定 --scan-root，未扫描" if report["history"] is None else "未发现候选目录")
    for item in report["history"] or []:
        lines.append("  ".join(filter(None, [item["path"], item["reason"], "、".join(item["risks"]), item["advice"]])))
    return "\n".join(lines)
