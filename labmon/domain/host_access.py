"""主机下发范围。先确定需要解析的账号，再按登记归属过滤项目。"""

from collections.abc import Iterable, Mapping
from typing import NamedTuple


class ProjectScope(NamedTuple):
    """指定账号时按账号解析，否则直接使用项目集合。None 不限，空集合拒绝全部。"""
    accounts: set[str] | None = None
    projects: set[str] | None = None


def member_accounts(owner: str | None) -> set[str]:
    return {owner} if owner else set()


def host_project_scope(source: str, *, personal: bool = False, owner: str | None = None,
                       users: Iterable[str] = (), public: bool = False, admins: Iterable[str] | None = None,
                       bound: Iterable[str] = ()) -> ProjectScope:
    """临时机按实例绑定，组员机只认持有人。公共独立机未启用账号库时 admins 为 None。"""
    if source == "ephemeral":
        return ProjectScope(projects=set(bound))
    if personal:
        accounts = member_accounts(owner)
        if source != "member":
            accounts.update(users)
        return ProjectScope(accounts=accounts)
    if public and admins is not None:
        granted = {u for u in users if u}
        if "*" not in granted:
            return ProjectScope(accounts=granted.union(admins))
    return ProjectScope()


def priority_owner(source: str, *, personal: bool, shared: bool, owner: str | None) -> str | None:
    """仅共享个人独立机的机主项目有非抢占优先权。"""
    if source == "member" or not personal or not shared:
        return None
    return owner or None


def projects_for_accounts(accounts: Mapping[str, dict | None], owners: Iterable[tuple[str, str | None]],
                          *, unowned: bool = True) -> set[str]:
    """账号名忽略大小写。仅管理员可以纳入历史无主项目。"""
    names = {(acc.get("name", key) if acc else key).lower() for key, acc in accounts.items()}
    allow_unowned = unowned and any(acc and acc.get("role") == "admin" for acc in accounts.values())
    return {pid for pid, owner in owners if (allow_unowned if owner is None else owner.lower() in names)}
