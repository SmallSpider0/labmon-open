"""读取并补全 monitor.toml 与用户级主机清单（~/.config/labmon/hosts.toml）。所有缺省值集中在这里，collect.py 只读补全后的字典。

配置示例与逐项说明见仓库的 examples/monitor.toml。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import datetime
import difflib
from .worker.osutil import lock_file, unlock_file
import hashlib
import functools
import ipaddress
import ssl
import json
import math
import os
import re
import secrets
import shlex
import threading
import time
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, ParamSpec, Protocol, Sequence, TypeGuard, TypedDict, TypeVar, cast
from urllib.parse import urlsplit

from . import storage, util
from .records import log_events
from .storage import mount_roots, public_root as public_resource_root, shared_mount_for, shared_mounts  # noqa: F401 — 共享挂载查询沿用原入口
from .state import file_sig, state_root, write_atomic
from .worker.pure import active_limit, DOMAIN, GIB, GROUP_RE as AUTO_GROUP_RE, HOLD_RE, POOL, POOL_ID_RE, POOL_PREFIX, STALE_S, WIN_DRIVE_RE, has_path_anchor, is_abs_path, is_win_relative, is_pool_id, is_shared_host, norm_path, parse_iso_time, parse_tz_offset, path_parts, path_under, pool_host_id, pool_id_of, tz_from_offset  # noqa: F401 — 与 worker 共用唯一实现

if TYPE_CHECKING:
    _P = ParamSpec("_P")
    _R = TypeVar("_R")
    _T = TypeVar("_T")
    _Host = TypeVar("_Host", bound=Mapping[str, Any])

    class SshRunner(Protocol):
        """队列操作与外部主机回收流程共用的远端命令回调。"""
        def __call__(self, host: dict, cmd: str, /, *, stdin: str = "") -> tuple[int, str]: ...

    class ProjectBrief(TypedDict):
        id: str
        interval: float
        stale_min: float
        done: dict[str, str]

    class Actor(Protocol):
        """主机与算力池权限判定只读取身份中的账号与角色。"""
        name: str
        role: str

    class _MemberState(TypedDict):
        on: bool
        auto: bool
        opt_out: bool
        hosted: bool
        account: str | None
        can_toggle: bool
        worker_up: bool
        state: str
        blocked: bool
        why: str

    class _RelaunchState(TypedDict):
        can_relaunch: bool
        blocked: bool
        code: str
        why: str

# 计划项（分组）、项目、全站成员与共享盘的唯一 24 色感知高对比配色顺序（12 黄金主色 + 12 扩展区分色；
# 前 12 色参考 Tableau 10 / Okabe-Ito 并按 CIELAB 拉开感知色距，两两 Lab ΔE >= 26.7、前 8 色 >= 30.8、前 11 色仅 1 个绿色；
# 第 13–24 位补齐浅/深双主题清晰且远离中性灰与警示红的高区分扩展色，全 24 色两两 Lab ΔE >= 23.3；
# 中性灰保留给无归属匿名/外部任务；须与 common.js:MEMBER_PALETTE 保持完全一致）；配置里写 color 可覆盖
PRIMARY_PALETTE_SIZE = 12
PALETTE = [
    "#2563EB", "#E86A17", "#7C4DFF", "#139C6E", "#D83A84", "#C8920A",
    "#0694B3", "#8D5524", "#B832C9", "#3B5298", "#E07A9A", "#6B8E23",
    "#4C94EE", "#D08E7C", "#10827C", "#8E3A76", "#16B234", "#A694D0",
    "#88464C", "#A6A064", "#7040A6", "#106A22", "#E870E2", "#5E5E1C",
]
LEGACY_PALETTE_MAP = {  # 可删（2027-06-01 后可删）：旧 12 色/8 色自动色板到新唯一 12 色板的 1:1 迁移映射，杜绝历史落盘旧色与新色同屏混打近色
    "#7F77DD": "#7C4DFF", "#1D9E75": "#139C6E", "#D85A30": "#E86A17", "#378ADD": "#2563EB",
    "#D4537E": "#D83A84", "#BA7517": "#8D5524", "#639922": "#6B8E23", "#0F9D9A": "#0694B3",
    "#0E8A9B": "#0694B3", "#9B5DE5": "#B832C9", "#C89B14": "#C8920A", "#E05A6D": "#E07A9A",
    "#2E7DD1": "#2563EB", "#E06D2B": "#E86A17", "#7C5CE0": "#7C4DFF", "#169C72": "#139C6E",
    "#D44A86": "#D83A84", "#C78A16": "#C8920A", "#0C8FA8": "#0694B3", "#B84A39": "#8D5524",
    "#4F5BD5": "#3B5298", "#9A6324": "#8D5524", "#A948B8": "#B832C9",
}
COLOR_NEAR_DE = 20.0           # CIELAB ΔE76 近色避让阈值：自动分配色优先与已用色/手填色保持至少此感知色距
LEGACY_GRAY_COLOR = "#888780"  # 可删（2027-06-01 后可删）：旧 8 色调色板第 8 色中性灰，用于读取历史 colors.json 时自动迁出
COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")
GRAY_CHROMA_MIN = 28           # RGB 极差（max - min）低于此值判为低饱和中性灰，保留给他人占用/外部任务
PORT = 8765                    # 看板服务的缺省端口（labmon serve / service install --port）
POOL_LABEL = "算力池"
DOMAIN_LABEL = "同盘共享清单"   # 域 domain（#671 B4）在登记视图、项目页上的名字：同一共享盘上这个项目能用的几台一起逐行领
PLATFORM_KINDS = ("scm", "other", "none")          # 主机平台分类：SCM 集群平台 / 外部平台租用 / 自有机器
SHARE_MODES = ("pool", "borrow", "private")        # 主机共享分类：可入算力池 / 仅手动借用 / 仅自用
SSH_KEY_MODES = ("managed", "system")              # 主机 SSH 密钥模式：看板托管专用密钥 / 宿主机默认密钥
TRANSPORT_MODES = ("ssh", "agent")                 # 主机传输通道：入站 SSH / 出站 HTTPS Agent（免入站 SSH，#402）
CLUSTER_DATA_ROOT = "/data/labmon"
STANDALONE_DATA_ROOT = "~/.local/share/labmon/work"  # 独立主机缺省隔离工作根目录
DISK_WARN_GB = 20                                  # 独立主机本地盘预警线（GiB）
DISK_STOP_GB = 10                                  # 独立主机本地盘准入停止线（GiB，0 关闭）


def is_legacy_gray(val: object) -> bool:
    """判断颜色值是否为历史旧中性灰（#888780，大小写不敏感）。"""
    return isinstance(val, str) and val.strip().upper() == LEGACY_GRAY_COLOR


def _vivid_hex_color(val: object) -> str | None:
    """校验并返回合法的高饱和 6 位大写 #RRGGBB；非合法色值、历史旧灰或低饱和中性灰返回 None。"""
    s = val.strip() if isinstance(val, str) else ""
    if not COLOR_RE.fullmatch(s) or is_legacy_gray(s):
        return None
    r, g, b = int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16)
    if max(r, g, b) - min(r, g, b) < GRAY_CHROMA_MIN:
        return None
    return s.upper()


def migrate_palette_color(val: object) -> str | None:
    """将历史自动色板颜色无损迁入当前唯一 24 色 PALETTE；非旧色板的合法高饱和自定义色原样保留，旧灰/非法返回 None。"""
    col = _vivid_hex_color(val)
    if not col:
        return None
    return LEGACY_PALETTE_MAP.get(col, col)


def _hex_to_lab(col: str) -> tuple[float, float, float]:
    """6 位 #RRGGBB → D65 CIELAB (L*, a*, b*)。"""
    r, g, b = int(col[1:3], 16) / 255.0, int(col[3:5], 16) / 255.0, int(col[5:7], 16) / 255.0
    lr, lg, lb = ((((c + 0.055) / 1.055) ** 2.4) if c > 0.04045 else (c / 12.92) for c in (r, g, b))
    x = (lr * 0.4124564 + lg * 0.3575761 + lb * 0.1804375) / 0.95047
    y = lr * 0.2126729 + lg * 0.7151522 + lb * 0.0721750
    z = (lr * 0.0193339 + lg * 0.1191920 + lb * 0.9503041) / 1.08883
    fx, fy, fz = ((t ** (1.0 / 3.0)) if t > 0.008856 else (7.787 * t + 16.0 / 116.0) for t in (x, y, z))
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def color_lab_distance(c1: str, c2: str) -> float:
    """计算两个 #RRGGBB 颜色的感知色距（CIELAB ΔE76，全站唯一感知色距实现，#1251）。"""
    l1, a1, b1 = _hex_to_lab(c1)
    l2, a2, b2 = _hex_to_lab(c2)
    return math.sqrt((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2)


def _min_lab_distance(cand: str, refs: Iterable[str]) -> float:
    best = math.inf
    for ref in refs:
        d = color_lab_distance(cand, ref)
        if d < best:
            best = d
    return best


def _pick_distinct_palette_color(
    avoid: set[str],
    counts: Mapping[str, int],
    *,
    palette: Sequence[str] = PALETTE,
    active_counts: Mapping[str, int] | None = None,
    active_colors: Iterable[str] = (),
    soft_avoid: set[str] | None = None,
) -> str:
    """从 palette 中挑选最佳不撞色/不近色：优先未用且与 avoid 最小 Lab ΔE >= COLOR_NEAR_DE 的首个色
    （若有 soft_avoid，先在不触发 soft_avoid 的未用色中寻找，避免无谓顶掉休眠成员既有稳定色）；
    其次挑与 avoid 最小 ΔE 最大的未用色；色板全满时按 (active_counts[c], total_counts[c], -min_active_lab_dist) 选色，
    优先复用休眠成员色，避免与同屏活跃成员撞色。"""
    valid_refs = [c for c in avoid if COLOR_RE.fullmatch(c)]
    free = [c for c in palette if c not in avoid]
    if free:
        if not valid_refs:
            if soft_avoid:
                for c in free:
                    if c not in soft_avoid:
                        return c
            return free[0]
        if soft_avoid:
            for c in free:
                if c not in soft_avoid and _min_lab_distance(c, valid_refs) >= COLOR_NEAR_DE:
                    return c
        for c in free:
            if _min_lab_distance(c, valid_refs) >= COLOR_NEAR_DE:
                return c
        return max(free, key=lambda c: _min_lab_distance(c, valid_refs))
    act_refs = [c for c in active_colors if COLOR_RE.fullmatch(c)]
    dist_refs = act_refs or valid_refs
    ac = active_counts or {}
    return min(
        palette,
        key=lambda c: (
            ac.get(c, 0),
            counts.get(c, 0),
            -_min_lab_distance(c, dist_refs) if dist_refs else 0.0,
        ),
    )


def validate_project_color(val: object, field: str = "color") -> str:
    """校验项目顶层主色（monitor.toml 的 color）：须为合法 6 位 #RRGGBB 且非低饱和中性灰（中性灰保留给他人占用/外部任务）。"""
    s = str(val).strip() if isinstance(val, str) else ""
    if not COLOR_RE.fullmatch(s):
        raise ConfigError(f"项目颜色要写成 #rrggbb：{val!r}", field)
    vivid = _vivid_hex_color(s)
    if not vivid:
        raise ConfigError(f"项目颜色 {s} 过于接近中性灰（中性灰保留给他人占用/外部任务），请改用饱和彩色", field)
    return vivid


def resolve_person_colors(
    base_people: Iterable[str],
    visible_people: Iterable[str],
    existing_colors: Mapping[str, Any] | None = None,
    *,
    aliases: Mapping[str, str] | None = None,
    visible_accounts: Iterable[str] = (),
    reserved_colors: Iterable[str] = (),
    priority_people: Iterable[str] = (),
) -> dict[str, str]:
    """全站唯一无碰撞人员配色表算法（#1251、#1266）：
    - 先对与查看者无关的全组规范基线人名池做确定性分配（base_people 为规范人员身份，绝不经 aliases 二次转义）：
      1) priority_people（当前活跃成员）排在非活跃/历史目录主之前，优先保留前 12 黄金主色中的未冲突稳定色，
         空位（或仅被休眠成员占据的槽位）优先分给其余活跃成员，活跃 > 12 人时再保留/分配第 13–24 扩展色；
      2) 休眠/历史成员随后保留不与活跃/手填/已用色冲突的稳定色，其余从 24 色 PALETTE 分配（24 人以内严格 0 碰撞）；
      3) 超 24 色全满时按 (active_counts, total_counts, -min_active_lab_dist) 优先复用休眠成员色，避免与同屏活跃成员撞色；
    - aliases 仅用于账号别名归并：若某账号名与已知规范人员名忽略大小写重名，规范人员名绝不被转义且在输出键中永远优先；
    - visible_accounts 为明确来自账号字段的可见账号名，归并至绑定人员同色且绝不覆盖同名规范人员键；
    - 最终严格按 visible_people ∪ visible_accounts 白名单裁剪返回，绝不泄露任何不可见成员。"""
    vis_people = {s for p in visible_people if isinstance(p, str) and (s := p.strip())}
    vis_accts = {s for a in visible_accounts if isinstance(a, str) and (s := a.strip())}
    if not vis_people and not vis_accts:
        return {}

    raw_alias_cf: dict[str, str] = {}
    for k, v in (aliases or {}).items():
        if isinstance(k, str) and isinstance(v, str):
            ks, vs = k.strip(), v.strip()
            if ks and vs:
                raw_alias_cf[ks.casefold()] = vs

    # 1. 建立规范人员池（base_people 与 aliases 目标人员均视为规范身份，绝不再次套用 aliases 转义）
    canon_pool: dict[str, str] = {}
    base_clean = sorted({s for x in base_people if isinstance(x, str) and (s := x.strip())}, key=lambda n: (n.casefold(), n))
    for s in base_clean:
        canon_pool.setdefault(s.casefold(), s)
    for target in sorted(set(raw_alias_cf.values()), key=lambda n: (n.casefold(), n)):
        canon_pool.setdefault(target.casefold(), target)
    known_canon_cf = set(canon_pool.keys())
    # 仅不与已知规范人员重名的别名可安全用于未显式标注身份的键
    safe_alias_cf = {kcf: vs for kcf, vs in raw_alias_cf.items() if kcf not in known_canon_cf or kcf == vs.casefold()}

    def _person_canon_key(name: str) -> str:
        cf = name.casefold()
        if cf in known_canon_cf:
            return cf
        return safe_alias_cf.get(cf, name).casefold()

    for s in sorted(vis_people, key=lambda n: (n.casefold(), n)):
        cf = s.casefold()
        c = s if cf in known_canon_cf else safe_alias_cf.get(cf, s)
        canon_pool.setdefault(c.casefold(), c)
    for a in sorted(vis_accts, key=lambda n: (n.casefold(), n)):
        target = raw_alias_cf.get(a.casefold(), a)
        canon_pool.setdefault(target.casefold(), target)

    reserved_set = {c for raw in reserved_colors if (c := _vivid_hex_color(raw))}
    existing_by_cf: dict[str, str] = {}
    if isinstance(existing_colors, Mapping):
        items = sorted(
            ((k.strip(), v) for k, v in existing_colors.items() if isinstance(k, str) and k.strip() and k.strip() != "公共"),
            key=lambda kv: (kv[0].casefold(), kv[0]),
        )
        for is_alias_pass in (False, True):
            for k, v in items:
                col = migrate_palette_color(v)
                if not col:
                    continue
                kcf = k.casefold()
                ccf = _person_canon_key(k)
                if (kcf != ccf) != is_alias_pass:
                    continue
                existing_by_cf.setdefault(ccf, col)

    priority_cf: set[str] = set()
    for p in priority_people:
        if isinstance(p, str) and (ps := p.strip()):
            priority_cf.add(_person_canon_key(ps))

    ordered_cf = sorted(canon_pool.keys(), key=lambda cf: (0 if cf in priority_cf else 1, cf, canon_pool[cf]))
    active_cf = [cf for cf in ordered_cf if cf in priority_cf]
    dormant_cf = [cf for cf in ordered_cf if cf not in priority_cf]

    primary_palette = PALETTE[:PRIMARY_PALETTE_SIZE]
    ext_set = set(PALETTE[PRIMARY_PALETTE_SIZE:])
    dormant_existing_set = {existing_by_cf[cf] for cf in dormant_cf if cf in existing_by_cf}

    canon_color: dict[str, str] = {}
    used_colors: set[str] = set()
    active_colors: set[str] = set(reserved_set)
    counts: dict[str, int] = {c: 1 for c in reserved_set}
    active_counts: dict[str, int] = {c: 1 for c in reserved_set}

    def _can_keep(ec: str | None) -> bool:
        if not ec or ec in used_colors or ec in reserved_set:
            return False
        if reserved_set and _min_lab_distance(ec, reserved_set) < COLOR_NEAR_DE:
            return False
        if used_colors and _min_lab_distance(ec, used_colors) < COLOR_NEAR_DE:
            return False
        return True

    def _record(cf: str, col: str, *, is_active: bool) -> None:
        canon_color[cf] = col
        used_colors.add(col)
        counts[col] = counts.get(col, 0) + 1
        if is_active:
            active_colors.add(col)
            active_counts[col] = active_counts.get(col, 0) + 1

    def _has_primary_slot() -> bool:
        avoid = used_colors | reserved_set
        refs = [c for c in avoid if COLOR_RE.fullmatch(c)]
        for c in primary_palette:
            if c not in avoid and (not refs or _min_lab_distance(c, refs) >= COLOR_NEAR_DE):
                return True
        return False

    # 活跃成员阶段 1a：优先保留已位于前 12 黄金主色（或非扩展自定义色）中的未冲突稳定色
    for cf in active_cf:
        ec = existing_by_cf.get(cf)
        if ec and ec not in ext_set and _can_keep(ec):
            _record(cf, ec, is_active=True)
    # 活跃成员阶段 2a：前 12 黄金主色仍有空位时优先分配（含位于扩展色者的升级，尽量避开休眠成员既有稳定色）
    rem_active: list[str] = []
    for cf in active_cf:
        if cf in canon_color:
            continue
        if _has_primary_slot():
            picked = _pick_distinct_palette_color(
                used_colors | reserved_set, counts, palette=primary_palette,
                active_counts=active_counts, active_colors=active_colors, soft_avoid=dormant_existing_set,
            )
            _record(cf, picked, is_active=True)
        else:
            rem_active.append(cf)
    # 活跃成员阶段 1b & 2b：前 12 黄金主色已满时，先保留剩余活跃成员已有扩展稳定色，再按 24 色分配
    for cf in rem_active:
        ec = existing_by_cf.get(cf)
        if _can_keep(ec):
            assert ec is not None
            _record(cf, ec, is_active=True)
    for cf in rem_active:
        if cf in canon_color:
            continue
        picked = _pick_distinct_palette_color(
            used_colors | reserved_set, counts, palette=PALETTE,
            active_counts=active_counts, active_colors=active_colors,
        )
        _record(cf, picked, is_active=True)

    # 休眠/历史成员阶段 1 & 2：先保留不与活跃/手填/已用色冲突的稳定色，其余从 24 色分配（满色优先复用休眠色）
    for cf in dormant_cf:
        ec = existing_by_cf.get(cf)
        if _can_keep(ec):
            assert ec is not None
            _record(cf, ec, is_active=False)
    for cf in dormant_cf:
        if cf in canon_color:
            continue
        picked = _pick_distinct_palette_color(
            used_colors | reserved_set, counts, palette=PALETTE,
            active_counts=active_counts, active_colors=active_colors,
        )
        _record(cf, picked, is_active=False)

    # 规范人员键优先输出，明确账号键仅在键名不冲突时补充，绝不覆盖同名规范人员主色
    out: dict[str, str] = {}
    for v in sorted(vis_people, key=lambda n: (n.casefold(), n)):
        out[v] = canon_color[_person_canon_key(v)]
    for a in sorted(vis_accts, key=lambda n: (n.casefold(), n)):
        if a not in out:
            out[a] = canon_color[raw_alias_cf.get(a.casefold(), a).casefold()]
    return {k: out[k] for k in sorted(out, key=lambda n: (n.casefold(), n))}


def resolve_project_colors(
    projects: Iterable[Mapping[str, Any]],
    person_colors: Mapping[str, str] | None = None,
    existing_colors: Mapping[str, Any] | None = None,
    *,
    project_people: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    """全站唯一项目色协调算法（#1251）：
    1) 手填 color（monitor.toml 显式配置的合法非灰颜色）原样保留，并计入已占用色；
    2) 未手填 color 且归属某成员的第 1 个活跃项目，直接继承该成员唯一主色 person_colors[person]（未与手填色撞色/近色时）；
    3) 同一成员第 2 个及以后默认色项目，或无主默认色项目，从唯一 24 色 PALETTE 优先挑选既不撞已用项目色、也不撞全部成员主色且 Lab ΔE >= COLOR_NEAR_DE 的高对比色；
    4) 历史非活跃项目迁出旧灰并保留于返回字典。"""
    pcols_exact: dict[str, str] = {}
    pcols_cf: dict[str, str] = {}
    for name, raw in (person_colors or {}).items():
        if isinstance(name, str) and (ns := name.strip()):
            col = migrate_palette_color(raw)
            if col:
                pcols_exact[ns] = col
                pcols_cf.setdefault(ns.casefold(), col)
    all_person_cols = set(pcols_exact.values())

    active_rows: list[Mapping[str, Any]] = []
    seen_ids: set[str] = set()
    for p in projects:
        pid = p.get("id")
        if isinstance(pid, str) and pid and pid not in seen_ids:
            seen_ids.add(pid)
            active_rows.append(p)

    out: dict[str, str] = {}
    used: set[str] = set()
    counts: dict[str, int] = {}

    def _assign(pid: str, col: str) -> None:
        out[pid] = col
        used.add(col)
        counts[col] = counts.get(col, 0) + 1

    # 1. 手填项目主色优先锁定
    default_rows: list[Mapping[str, Any]] = []
    for p in active_rows:
        pid = str(p["id"])
        raw_manual = p.get("color")
        manual = _vivid_hex_color(raw_manual)
        if manual:
            _assign(pid, manual)
        else:
            default_rows.append(p)

    # 2. 归属某成员的首个默认色项目直接锚定该成员主色（保证一人一项目跨视角/跨页 100% 同色）
    anchored_people: set[str] = set()
    remaining_rows: list[Mapping[str, Any]] = []
    for p in default_rows:
        pid = str(p["id"])
        raw_person = (project_people or {}).get(pid) or p.get("person")
        ps = raw_person.strip() if isinstance(raw_person, str) and raw_person.strip() else ""
        pcf = ps.casefold()
        pcol = (pcols_exact.get(ps) or pcols_cf.get(pcf)) if ps else None
        if (
            pcol
            and pcf not in anchored_people
            and pcol not in used
            and (not used or _min_lab_distance(pcol, used) >= COLOR_NEAR_DE)
        ):
            anchored_people.add(pcf)
            _assign(pid, pcol)
        else:
            remaining_rows.append(p)

    # 3. 成员第 2 个及以后默认色项目、无主默认色项目：避开所有已用项目色与全部成员主色
    for p in remaining_rows:
        pid = str(p["id"])
        avoid_full = used | all_person_cols
        ex = migrate_palette_color((existing_colors or {}).get(pid))
        if (
            ex
            and ex in PALETTE
            and ex not in avoid_full
            and (not avoid_full or _min_lab_distance(ex, avoid_full) >= COLOR_NEAR_DE)
        ):
            _assign(pid, ex)
            continue
        if any(c not in avoid_full for c in PALETTE):
            _assign(pid, _pick_distinct_palette_color(avoid_full, counts))
        else:
            _assign(pid, _pick_distinct_palette_color(used, counts))

    # 4. 保留历史非活跃项目色（同时迁出旧灰）
    for pid, raw in (existing_colors or {}).items():
        if not isinstance(pid, str) or not pid or pid in out:
            continue
        mig = migrate_palette_color(raw)
        out[pid] = mig if mig else _pick_distinct_palette_color(used | all_person_cols, counts)
    return out


def pick_color(
    colors: dict[str, str],
    key: str,
    taken: Iterable[str] = (),
    active: Iterable[str] | Mapping[str, int] | None = None,
) -> str:
    """给 key 定一个颜色并记进 colors（调用方存盘），以后不随排序变：
    - 若原色为历史旧中性灰（LEGACY_GRAY_COLOR），视为待重分自动迁出灰色；
    - 优先挑 PALETTE 中既不在 colors 也不在 taken 中的未用色；
    - 24 色均已用过时，优先挑 active（活跃项目已用色计数/集合）中出现次数最少的纯彩色（同次数按 PALETTE 顺序稳定选择）。"""
    cur = colors.get(key)
    if cur and not is_legacy_gray(cur):
        return cur
    used = {str(v).upper() for k, v in colors.items() if k != key and v and not is_legacy_gray(v)}
    used |= {str(c).upper() for c in taken if c and not is_legacy_gray(c)}
    free = [c for c in PALETTE if c.upper() not in used]
    if free:
        colors[key] = free[0]
        return colors[key]
    counts: dict[str, int] = {}
    if active is not None:
        if isinstance(active, Mapping):
            counts = {str(k).upper(): int(v) for k, v in active.items() if k and not is_legacy_gray(k)}
        else:
            for c in active:
                if c and not is_legacy_gray(c):
                    cu = str(c).upper()
                    counts[cu] = counts.get(cu, 0) + 1
    else:
        for k, v in colors.items():
            if k != key and v and not is_legacy_gray(v):
                vu = str(v).upper()
                counts[vu] = counts.get(vu, 0) + 1
    colors[key] = min(PALETTE, key=lambda c: counts.get(c.upper(), 0))
    return colors[key]


def effective_project_color(
    cfg: Mapping[str, Any],
    glob_colors: Mapping[str, Any] | None = None,
    snap: Mapping[str, Any] | None = None,
) -> str | None:
    """计算项目的有效全站主色：优先 monitor.toml 顶层 color，其次全局 colors 映射，最后回退项目快照的 project_color（均过滤历史旧灰）。"""
    for cand in (cfg.get("color"), (glob_colors or {}).get(cfg.get("id", "")), (snap or {}).get("project_color")):
        if isinstance(cand, str) and cand and not is_legacy_gray(cand):
            return cand
    return None


def group_count(cfg: Mapping[str, Any], snap: Mapping[str, Any] | None = None) -> int:
    """计算项目的全部计划项数（monitor.toml 写明组 + 快照里尚未写入配置的自动归组），供单组继承主色唯一判定。"""
    cfg_groups = cfg.get("groups") or []
    cfg_ids = {g.get("id") for g in cfg_groups}
    extra_auto = sum(1 for g in (snap or {}).get("groups") or [] if g.get("auto") and g.get("id") not in cfg_ids)
    return len(cfg_groups) + extra_auto


def effective_group_color(
    g: Mapping[str, Any],
    total_groups: int,
    project_color: str | None = None,
) -> tuple[str, bool]:
    """计算计划项的有效显示色与是否沿用了项目主色（(color, inherited)）。
    仅当项目全部计划项（写明组 + 自动组）合计只有 1 个、且该组为自动组或未在 monitor.toml 显式写 color（_color_default）
    且存在有效 project_color 时，沿用项目主色；否则返回组自身 color。"""
    inherited = bool(project_color) and total_groups == 1 and bool(g.get("auto") or g.get("_color_default"))
    return (str(project_color) if inherited else str(g["color"])), inherited


def fmt_time(t: float, year: bool = False, sec: bool = False, date: bool = True) -> str:
    """时刻（epoch 秒）→ 本机时区的文字。页面文案、记录、通知、主机清单与命令行里的时刻都经它，缺省 MM-DD HH:MM；
    year 带年份（写进文件再读回来的用它，parse_time 不用猜年份），sec 带秒，date=False 只要 HH:MM。"""
    return time.strftime(("%Y-" if year else "") + ("%m-%d " if date else "") + "%H:%M" + (":%S" if sec else ""), time.localtime(t))


def fmt_dur(s: float) -> str:
    """时长（秒）→ 文字，与页面上的 dur（common.js）同一口径：1 分钟内写秒、90 分钟内写分钟、两天内写小时、再长写天。看板 Python 侧的文案都经它。"""
    return f"{round(s)} 秒" if s < 60 else f"{round(s / 60)} 分钟" if s < 5400 else f"{s / 3600:.1f} 小时" if s < 48 * 3600 else f"{s / 86400:.1f} 天"


_DATE_ONLY_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)")
_NOYEAR_RE = re.compile(r"(\d\d-\d\d)([ T]\d\d:\d\d(?::\d\d)?(?:\.\d+)?([Zz]|[+-]\d\d:?\d\d)?)?")
_DAY_RE = re.compile(r"(今天|明天|后天)?\s*(\d{1,2}):(\d\d)")
_DAYS = {None: 0, "今天": 0, "明天": 1, "后天": 2}
NEXT_YEAR_S = 182 * 86400        # 不带年份的到期早于现在超过这么久才算明年（12 月底写 01-05）；近半年内的当作写错，由调用方报“已经过去”


def parse_time(s: object, t: float | None = None, future: bool = False, rel: bool = False,
               tz_offset: int | float | None = None, day_end: bool = True) -> float | None:
    """文字 → 时刻（epoch 秒），认不出返回 None。认 YYYY-MM-DD[ HH:MM[:SS][.ffffff][Z|±HH:MM|±HHMM]] 与不带年份的 MM-DD[ HH:MM[:SS][Z|±HH:MM|±HHMM]]
    （日期与时刻之间写 T 也行；TOML 原生日期时间 str() 出来的也认）；只写日期时缺省取当天结束（23:59:59，面向到期日），day_end=False 取当天零点（00:00:00，面向过去发生时刻如 report --at）。
    底层 ISO/时区偏移换算全部委托 worker.pure.parse_iso_time / tz_from_offset（唯一实现，#843）；本函数只叠加相对时间、缺省年份与到期语义。
    rel：也认按 t 那天算的「今天 / 明天 / 后天 HH:MM」与只写「HH:MM」（今天）。只有命令行（__main__.parse_until、host return --at、report --at）传，
    读主机清单、记录等落盘文字时不认：那样的原文每天读出来都不一样（约定永远到不了），照旧报“认不出”。
    不带年份的按 t（缺省现在）定年份：记录（缺省）不晚于 t 一天，再晚就算去年；future（命令行写的到期）早于 t 半年以上（NEXT_YEAR_S）才算明年，
    近半年内已经过去的照写（调用方报“已经过去”，免得今天下午写成上午的时刻变成明年）。"""
    s = str(s or "").strip()
    if not s:
        return None
    t = time.time() if t is None else t
    m = rel and _DAY_RE.fullmatch(s)
    if m:
        hh, mm = int(m[2]), int(m[3])
        if hh > 23 or mm > 59:
            return None
        ok_tz, tz = tz_from_offset(tz_offset)
        if not ok_tz:
            return None
        if tz is not None:
            day = datetime.datetime.fromtimestamp(t, tz).date() + datetime.timedelta(days=_DAYS[m[1]])
            return datetime.datetime(day.year, day.month, day.day, hh, mm, 0, tzinfo=tz).timestamp()
        lt = time.localtime(t)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + _DAYS[m[1]], hh, mm, 0, 0, 0, -1))
    day_suffix = " 23:59:59" if day_end else " 00:00:00"
    # 完整日期时间与完整纯日期（按 day_end 补 23:59:59 或 00:00:00）：直接委托 worker.pure.parse_iso_time 唯一实现
    if _DATE_ONLY_RE.fullmatch(s):
        return parse_iso_time(f"{s}{day_suffix}", tz_offset=tz_offset)
    v = parse_iso_time(s, tz_offset=tz_offset)
    if v is not None:
        return v
    # 不带年份的 MM-DD[ HH:MM[:SS][.ffffff][Z|±HH:MM|±HHMM]]：按 t 推年份后委托 parse_iso_time
    m = _NOYEAR_RE.fullmatch(s)
    if not m:
        return None
    md, tail, tz_raw = m.groups()
    if tz_raw is not None:
        off_s = parse_tz_offset(tz_raw)
        if off_s is None:
            return None
        ref_tz: datetime.timezone | None = datetime.timezone(datetime.timedelta(seconds=off_s))
    else:
        ok_tz, ref_tz = tz_from_offset(tz_offset)
        if not ok_tz:
            return None
    suffix = tail if tail else day_suffix
    year = datetime.datetime.fromtimestamp(t, ref_tz).year if ref_tz is not None else time.localtime(t).tm_year
    v = parse_iso_time(f"{year:04d}-{md}{suffix}", tz_offset=tz_offset)
    if v is None:
        return None
    if future and v < t - NEXT_YEAR_S:
        v = parse_iso_time(f"{year + 1:04d}-{md}{suffix}", tz_offset=tz_offset)
    elif not future and v > t + 86400:
        v = parse_iso_time(f"{year - 1:04d}-{md}{suffix}", tz_offset=tz_offset)
    return v


def check_future(v: float | None, what: str = "到期时间", t: float | None = None) -> None:
    """时刻要在将来，已经过去的（含正好现在）抛 ConfigError；None（不约定、无期限）放过。借用的约定（borrow.begin、set_swap、serve 开始借用前）、
    优先的到期（serve._sched）与命令行的到期（__main__.parse_until 转成退出）都经它，what 是提示里的说法。"""
    if v is not None and v <= (time.time() if t is None else t):
        raise ConfigError(f"{what} {fmt_time(v)} 已经过去了：换一个更晚的时刻")


def shell_path(p: str) -> str:
    """把路径安全拼进 POSIX shell 命令：支持以 ~ 或 ~/ 开头的远端用户家目录展开，其余字符全走 shlex.quote。"""
    s = str(p)
    if s == "~":
        return '"$HOME"'
    if s.startswith("~/"):
        return '"$HOME"/' + shlex.quote(s[2:])
    return shlex.quote(s)


def _is_member_host(h: _Host | None) -> TypeGuard[_Host]:
    """统一识别组员自动接入机。旧快照缺少能力来源时，仍保留组员归属字段。"""
    if not h:
        return False
    if h.get("member_auto") or h.get("host_kind") == "member":
        return True
    c = h.get("caps")
    if isinstance(c, Mapping) and (c.get("source") == "member" or c.get("tenancy") == "member_auto"):
        return True
    # 新快照的 host_kind 为 personal，公共主机也有两个值为 None 的归属键。
    return any(isinstance(v, str) and v.strip() for v in (h.get("member_account"), h.get("member_holder")))


def host_platform(h: Mapping[str, Any] | None, *, fleet_ids: set[str] | frozenset[str] | None = None,
                  fleet_servers: list[dict] | None = None) -> str:
    """主机的平台分类（唯一实现）：scm（SCM 平台）/ other（外平台租用，只做租期提醒不做平台操作）/ none（自有机器）。
    显式写了 platform_kind 时校验合法值；未写时按已有字段与组内服务器归属（member_auto、fleet_server、fleet_ids 或 [[fleet.servers]] 同 id / 未归还同 ssh:port）
    自动推断，确保历史已升格入池的旧 hosts.toml 零改写即识别为 scm（#907）。"""
    h = h or {}
    v = h.get("platform_kind")
    if v is not None:
        if not isinstance(v, str) or v not in PLATFORM_KINDS:
            raise ConfigError(f"主机 {h.get('id', '?')} 的 platform_kind 只能写 {' / '.join(PLATFORM_KINDS)}，写的是 {v!r}")
        return v
    if any(h.get(k) for k in ("platform_job", "platform", "platform_pool", "platform_holder")):
        return "scm"
    if _is_member_host(h) or h.get("fleet_server"):
        return "scm"
    if fleet_ids is not None and str(h.get("id") or "") in fleet_ids:
        return "scm"
    if fleet_servers is not None:
        if fleet_server_for_host(h, servers=fleet_servers) is not None:
            return "scm"
    elif fleet_ids is None or bool(fleet_ids):
        if fleet_server_for_host(h) is not None:
            return "scm"
    if h.get("lease_until") or h.get("lease_days"):
        return "other"
    return "none"


def host_transport(h: Mapping[str, Any] | None) -> str:
    """主机的传输通道（唯一实现，#402）：ssh（入站 SSH，缺省）或 agent（出站 HTTPS Agent，免入站 SSH）。"""
    h = h or {}
    v = h.get("transport")
    if v is None or v == "":
        return "ssh"
    if not isinstance(v, str) or v not in TRANSPORT_MODES:
        raise ConfigError(f"主机 {h.get('id', '?')} 的 transport 只能写 {' / '.join(TRANSPORT_MODES)}，写的是 {v!r}")
    return v


def is_agent(h: Mapping[str, Any] | None) -> bool:
    """主机是否经出站 HTTPS Agent 通道接入（唯一实现，#402）。"""
    return host_transport(h) == "agent"


def is_standalone(h: Mapping[str, Any] | None) -> bool:
    """这台主机是不是独立主机（不共享集群 worker_home，唯一实现）。
    显式写了 standalone 时直接按它；未写时：声明了 shared 共享盘的不是独立机，否则显式标了 transport=agent、
    platform_kind=other|none、写了外平台 lease_until（且无 SCM 字段）、归属 owner 或托管密钥 ssh_key=managed 的判为独立机；旧式集群配置缺省 False。"""
    if not h:
        return False
    if "standalone" in h and h["standalone"] is not None:
        if not isinstance(h["standalone"], bool):
            raise ConfigError(f"主机 {h.get('id', '?')} 的 standalone 要写 true 或 false，写的是 {h['standalone']!r}")
        return h["standalone"]
    if h.get("shared"):
        return False
    if host_transport(h) == "agent":
        return True
    pk_raw = h.get("platform_kind")
    if pk_raw is not None:
        return host_platform(h) != "scm"
    if h.get("lease_until") and not any(h.get(k) for k in ("platform_job", "platform", "platform_pool", "platform_holder")):
        return True
    if h.get("owner") or h.get("ssh_key") == "managed":
        return True
    return False


def host_quiet_offline(h: Mapping[str, Any] | None) -> bool:
    """仅外部独立机可静默链路提醒，旧快照和未配置主机默认提醒。"""
    if not h or h.get("quiet_offline") is not True:
        return False
    from .users import is_external_host
    return is_external_host(h)


def host_share(h: Mapping[str, Any] | None) -> str:
    """主机的共享分类（唯一实现）：pool（可入池）/ borrow（仅手动借用）/ private（仅自用）。
    缺省：SCM 集群共享盘且允许普通用户（share_host）的为 pool，其余（独立主机、外平台、自有机、本机回环）强制缺省 private。"""
    h = h or {}
    v = h.get("share")
    if v is not None:
        if not isinstance(v, str) or v not in SHARE_MODES:
            raise ConfigError(f"主机 {h.get('id', '?')} 的 share 只能写 {' / '.join(SHARE_MODES)}，写的是 {v!r}")
        return v
    return "pool" if host_platform(h) == "scm" and not is_standalone(h) and share_host(h) else "private"


def host_ssh_key(h: dict | None) -> str:
    """主机的 SSH 密钥模式（唯一实现）：managed（看板 LABMON_SECRETS/ssh_keys 托管专用密钥）或 system（宿主机默认密钥，缺省）。"""
    h = h or {}
    v = h.get("ssh_key")
    if v is None:
        return "system"
    if not isinstance(v, str) or v not in SSH_KEY_MODES:
        raise ConfigError(f"主机 {h.get('id', '?')} 的 ssh_key 只能写 {' / '.join(SSH_KEY_MODES)}，写的是 {v!r}")
    return v


def _norm_win_path(p: str) -> str:
    """仅对 Windows 盘符路径或含反斜杠路径复用 worker.pure.norm_path，保持纯 POSIX 路径的符号链接/.. 语义不变。"""
    return norm_path(p) if ("\\" in p or WIN_DRIVE_RE.match(p)) else p


def home_key(h: dict) -> tuple:
    """主机的 worker_home 共享域唯一键（唯一实现）：共享盘主机按路径共用 ("shared", worker_home)；
    独立主机按主机隔离 ("host", id, worker_home)，防止多台独立机默认路径撞名串扰。"""
    wh = _norm_win_path(str(h["worker_home"])).rstrip("/")
    return ("host", str(h["id"]), wh) if is_standalone(h) else ("shared", wh)


def reg_key(hid: str, home: str | None) -> str:
    """登记视图（overview._regs）里一项的身份（唯一实现，#671 B4、#699）：主机与池入口按 id；域 domain 每个 worker_home 一份，键带上 home（制表符隔开，主机 id 里不会有）。
    按主机找登记项、按登记项建索引的（overview._regs、collect.reg_queues、queuectl 的短期新登记）都用它，不各自按 host 认；页面同一口径是 common.js 的 regOf。"""
    return f"{hid}\t{str(home or '').rstrip('/')}" if hid == DOMAIN else hid


def _check_num(hid: str, key: str, v: object, *, positive: bool = False) -> None:
    if v is None:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (v <= 0 if positive else v < 0):
        want = "正数" if positive else "非负数"
        raise ConfigError(f"主机 {hid} 的 {key} 要写{want}，写的是 {v!r}")


def check_user_root_prefix(urp: object, ctx: str, *, allow_tilde: bool = False) -> str | None:
    """校验用户目录围栏 user_root_prefix（[pools.<id>] 与公共固定独立主机 [[hosts]] 共用唯一实现）。"""
    if urp is None:
        return None
    if not isinstance(urp, str) or not urp.strip():
        raise ConfigError(f"{ctx} user_root_prefix 要写非空绝对路径（可含 {{user}}、{{user_lower}}、{{person}} 或 {{disk_dir}} 占位符）")
    urp = urp.strip()
    abs_ok = (urp.startswith("~/") or is_abs_path(urp)) if allow_tilde else urp.startswith("/")
    if "\x00" in urp or "\n" in urp or "\r" in urp or not abs_ok or ".." in path_parts(urp):
        raise ConfigError(f"{ctx} user_root_prefix 必须是绝对路径且不能含 .. 或换行")
    return urp


def maintenance_file() -> Path:
    from .state import state_dir
    return state_dir() / "hostmaint.json"


def maintenance_rows() -> dict:
    from .state import load_json_strict
    data = load_json_strict(maintenance_file(), {"version": 1, "hosts": {}})
    if data.get("version") != 1 or not isinstance(data.get("hosts"), dict):
        raise ConfigError("主机维护记录损坏")
    return data["hosts"]


def maintenance_hosts(*, draining: bool = False, renewal: bool = False, hosts: list[dict] | None = None) -> set[str]:
    """生命周期互斥与池内错峰共用。异机接管时保留 worker 的维护锁。"""
    from .state import snapshot
    from .worker.common import maintenance_override
    rows = maintenance_rows()
    # 立即维护从受理起互斥。远期预约等续租释放后才进入排空，不能按当前时间挡住续租。
    include_plans = not (draining or renewal)
    out = {hid for hid, e in rows.items() if e.get("id") and (
        include_plans or e["state"] != "scheduled" or (renewal and e["window_start"] <= e["created_at"]))}
    observed = hosts if hosts is not None else (snapshot().get("hosts") or [])
    for h in observed:
        if any(maintenance_override(o) and (include_plans or o.get("kind") == "drain")
               for o in (h.get("status") or {}).get("overrides") or []):
            out.add(h["id"])
    return out


def ensure_not_maintaining(hid: str) -> None:
    if hid in maintenance_hosts():
        raise ConfigError(f"{hid} 已安排维护，请先结束维护")


MAINT_DEFAULTS = {"maint_auto": False, "maint_window": "02:00-07:00", "maint_before_days": 5,
                  "maint_security": False, "maint_dashboard": False, "maint_win_task": False}


def _check_dashboard(hosts: list[dict]) -> None:
    if sum(bool(h.get("maint_dashboard")) for h in hosts if not h.get("returned")) > 1:
        raise ConfigError("同一看板最多绑定一台维护宿主机")


def _check_maintenance(h: dict) -> None:
    for key in h:
        if key.startswith("maint_") and key not in MAINT_DEFAULTS:
            raise ConfigError(f"不支持主机配置 {key}")
    days, window = h["maint_before_days"], h["maint_window"]
    if type(days) is not int or not 1 <= days <= 14:
        raise ConfigError("maint_before_days 要填 1–14 的整数")
    if not isinstance(window, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]", window) or window[:5] == window[6:]:
        raise ConfigError("maint_window 要填起止时间不同的窗口，如 02:00-07:00")
    for k, default in MAINT_DEFAULTS.items():
        if isinstance(default, bool) and type(h[k]) is not bool:
            raise ConfigError(f"{k} 要写 true 或 false")
    if h["maint_win_task"] and not h["maint_dashboard"]:
        raise ConfigError("Windows 执行器仅限本地看板宿主")
    if h["maint_auto"] or h["maint_win_task"]:
        from . import caps
        c = caps.host_caps(h, pool_map={})
        if h.get("borrow_until") or c.tenancy != "public" or not caps.supports(c, "host_maint")[0]:
            raise ConfigError("只有公共常驻受管主机可开启自动维护或出票")


def norm_host_short(raw: object, hid: str = "") -> str | None:
    """归一化主机可选短名（配置与快照共用唯一口径）：去首尾空白，非空保留，空白或未配返回 None。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        who = f"主机 {hid} 的 " if hid else ""
        raise ConfigError(f"{who}short 要写字符串，写的是 {raw!r}")
    return raw.strip() or None


def host_defaults(h: dict) -> dict:
    """一台主机的缺省值（项目配置的 [[hosts]] 与用户级主机清单共用）：端口、Python、分类、传输通道与共享域、
    工作根目录（data_root：集群主机缺省 /data/labmon，独立主机缺省 ~/.local/share/labmon/work）、
    与其它主机共用的目录（shared）、worker 目录、本地临时目录（local_dir）、水位与名称。"""
    if isinstance(h.get("storage"), str):
        # 单独传入原始主机时也按清单解析。批量读取已在 TOML 缓存前解析完毕。
        hf = hosts_file()
        domains = _read_toml(hf).get("storage", {}) if hf.exists() else {}
        h = _storage_config({"storage": domains, "hosts": [h]})["hosts"][0]
    hid = str(h["id"])
    tr = host_transport(h)
    pk = host_platform(h)
    standalone = is_standalone(h)
    sh = host_share(h)
    sk = host_ssh_key(h)
    raw_until = h.get("lease_until")
    if raw_until is not None and raw_until != "":
        if parse_time(str(raw_until)) is None:
            raise ConfigError(f"主机 {hid} 的 lease_until「{raw_until}」认不出：写成 2026-12-01 18:00 这样")
    for k, pos in (("disk_warn_gb", False), ("disk_stop_gb", False), ("tmp_stop_gb", False), ("disk_quota_gb", True),
                   ("cpu_quota", True), ("mem_quota_gb", True), ("vram_quota_gb", True), ("mps_vram_gb", True)):
        _check_num(hid, k, h.get(k), positive=pos)
    for k in ("allow_outside_root", "allow_shared_gpu", "quiet_offline"):
        if k in h and h[k] is not None and not isinstance(h[k], bool):
            raise ConfigError(f"主机 {hid} 的 {k} 要写 true 或 false，写的是 {h[k]!r}")
    if "owner" in h and h["owner"] is not None and (not isinstance(h["owner"], str) or not h["owner"].strip()):
        raise ConfigError(f"主机 {hid} 的 owner 要写非空账号名")
    pub_sa = is_public_standalone({**h, "standalone": standalone})
    raw_u = h.get("users")
    has_star_user = isinstance(raw_u, list) and any(str(x).strip() == "*" for x in raw_u)
    if has_star_user and is_personal_host({**h, "standalone": standalone}):
        raise ConfigError(f"个人主机 {hid} 的 users 不能使用通配符 \"*\"")
    raw_wp = h.get("weight_pool")
    wp: str | None = None
    if raw_wp is not None and raw_wp != "":
        if not isinstance(raw_wp, str) or not raw_wp.strip():
            raise ConfigError(f"主机 {hid} 的 weight_pool 要写非空算力池 ID")
        if pub_sa:
            wp = raw_wp.strip()
    mw: dict[str, int | float] = {}
    if pub_sa and h.get("member_weights") is not None:
        mw = check_member_weights(h.get("member_weights"), f"主机 {hid}")
    urp = check_user_root_prefix(h.get("user_root_prefix"), f"主机 {hid} 的", allow_tilde=True)
    # 缺省目录供 worker 自身使用，未指定工作根时不宣告公共资源。
    if standalone and "data_root" not in h:
        h = dict(h, data_root_defaulted=True)
    default_root = STANDALONE_DATA_ROOT if standalone else CLUSTER_DATA_ROOT
    h = {**MAINT_DEFAULTS, "port": 22, "python": "python3", "data_root": default_root, **h}
    _check_maintenance(h)
    if urp is not None:
        h["user_root_prefix"] = urp
    if has_star_user and pub_sa:
        h["users"] = ["*"]
    if wp:
        h["weight_pool"] = wp
    else:
        h.pop("weight_pool", None)
    if mw:
        h["member_weights"] = mw
    else:
        h.pop("member_weights", None)
    short = norm_host_short(h.get("short"), hid)
    h["id"] = hid
    h["short"] = short
    h["transport"] = tr
    h["platform_kind"] = pk
    h["standalone"] = standalone
    h["quiet_offline"] = host_quiet_offline(h)
    h["share"] = sh
    h["ssh_key"] = sk
    if tr == "agent" and not h.get("worker"):
        h["worker"] = "auto"
    h.setdefault("label", h["id"])
    if is_win_relative(h["data_root"]):
        raise ConfigError(f"主机 {hid} 的 data_root 不能依赖当前盘符或盘内当前目录")
    dr_base = _norm_win_path(str(h["data_root"])).rstrip("/")
    h.setdefault("worker_home", dr_base + "/" + storage.DEFAULT_WORKER_HOME_DIR)
    if standalone:
        h.setdefault("local_dir", dr_base + "/.tmp")
        h.setdefault("disk_warn_gb", DISK_WARN_GB)
        h.setdefault("disk_stop_gb", DISK_STOP_GB)
    # 与其它主机共用的目录（如 NFS 的 /root/data1）：归还后经别的主机读队列状态；第一个由 worker 按人统计用量（组内服务器的「共享盘」）
    h.setdefault("shared", [])
    return h


class _HostsLock:
    """改配置文件（用户级主机清单、项目的 monitor.toml）的“读 → 改 → 校验 → 写”整段互斥：线程之间（HTTP、工作台、组内操作线程）一把 RLock，
    进程之间（看板服务与本机命令行，#18）状态根 hosts.lock 上的 flock。可重入：同一线程只在最外层拿、放文件锁（_depth 只由持着 RLock 的线程改）。
    锁文件放状态根、不放主机清单旁边：测试的 LABMON_HOSTS 指着仓库里不存在的文件；冷备跳过 *.lock。"""

    def __init__(self) -> None:
        self._r = threading.RLock()
        self._depth = 0
        self._fh = None
        self._tok = None

    def __enter__(self) -> _HostsLock:
        self._r.acquire()
        if self._depth == 0:
            try:
                state_root().mkdir(parents=True, exist_ok=True)
                fh = open(state_root() / "hosts.lock", "a")
                try:
                    tok = lock_file(fh)
                except BaseException:
                    fh.close()
                    raise
            except BaseException:
                self._r.release()
                raise
            self._fh = fh
            self._tok = tok
        self._depth += 1
        return self

    def __exit__(self, *exc: object) -> None:
        self._depth -= 1
        if self._depth == 0:
            fh, self._fh = self._fh, None
            tok, self._tok = self._tok, None
            try:
                unlock_file(tok)
            finally:
                if fh is not None:
                    fh.close()
        self._r.release()


HOSTS_LOCK = _HostsLock()


def _hosts_edit(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """装饰改配置文件的函数（主机清单，以及页面上改项目配置的 set_project）：整个函数（含读文件）都在 HOSTS_LOCK 里，
    两个线程不会各读一份旧文本、后写的覆盖先写的。"""
    @functools.wraps(fn)
    def wrapped(*a: _P.args, **kw: _P.kwargs) -> _R:
        with HOSTS_LOCK:
            return fn(*a, **kw)
    return wrapped


class ConfigError(ValueError):
    """配置不对。field：页面上改项目配置时出错的那一项（set_project 填 PROJ_KEYS、ALERT_KEYS 的键或 groups、markers），POST /project/config 回给页面标到那一行。"""

    def __init__(self, msg: str = "", field: str | None = None) -> None:
        super().__init__(msg)
        self.field = field


def _expand(p: str, base: Path) -> str:
    p = os.path.expanduser(p)
    return str(p if os.path.isabs(p) else (base / p))


def hosts_file() -> Path:
    """用户级主机清单：各项目共用的 SSH、挂载点、保活检查等写在这里，项目配置只按 id 引用。"""
    return Path(os.environ.get("LABMON_HOSTS", "~/.config/labmon/hosts.toml")).expanduser()


_TOML_CACHE_LOCK = threading.Lock()
_TOML_CACHE_MAX = 64
# path -> (file_sig, parsed_dict)
_TOML_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict]] = OrderedDict()

_POOLS_CACHE_LOCK = threading.Lock()
_POOLS_CACHE_MAX = 16
# path -> (file_sig, parsed_pools)
_POOLS_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict[str, dict]]] = OrderedDict()


def _clone_toml(v: _T) -> _T:
    """递归克隆 dict/list，彻底防止调用方原地修改污染 TOML/pools 进程内缓存（#518）。"""
    if isinstance(v, dict):
        return cast("_T", {k: _clone_toml(x) for k, x in v.items()})
    if isinstance(v, list):
        return cast("_T", [_clone_toml(x) for x in v])
    return v


def _storage_config(data: dict) -> dict:
    try:
        return storage.normalize(data)
    except ValueError as e:
        raise ConfigError(str(e)) from e


def _read_toml(path: Path) -> dict:
    """按完整路径与 file_sig 缓存 TOML 解析结果，返回递归克隆以防调用方原地污染（#518）。"""
    key = str(path)
    sig = file_sig(path)
    if sig is not None:
        with _TOML_CACHE_LOCK:
            hit = _TOML_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                _TOML_CACHE.move_to_end(key)
                return _clone_toml(hit[1])
    else:
        with _TOML_CACHE_LOCK:
            _TOML_CACHE.pop(key, None)
    try:
        with open(path, "rb") as f:
            st1 = os.fstat(f.fileno())
            sig1 = (st1.st_ino, st1.st_mtime_ns, st1.st_size)
            data = tomllib.load(f)
            st2 = os.fstat(f.fileno())
            sig2 = (st2.st_ino, st2.st_mtime_ns, st2.st_size)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"读不了配置 {path}：{e}") from e
    if path == hosts_file():
        data = _storage_config(data)
    if sig1 == sig2 and file_sig(path) == sig2:
        with _TOML_CACHE_LOCK:
            _TOML_CACHE[key] = (sig2, data)
            _TOML_CACHE.move_to_end(key)
            while len(_TOML_CACHE) > _TOML_CACHE_MAX:
                _TOML_CACHE.popitem(last=False)
    return _clone_toml(data)


LEGACY_POOL_KEYS = ("lend", "lend_hours", "borrow_pool")


def check_legacy_pool(hf: Path, item: dict) -> None:
    """旧借用型算力池字段校验唯一实现（#212 已删除）：user_hosts() 与 fleet.conf() 共用，
    确保残留 lend / lend_hours / borrow_pool 的主机绝不会进入调度、采集或自动拉起流程。"""
    bad = [k for k in LEGACY_POOL_KEYS if k in item]
    if bad:
        raise ConfigError(f"{hf} 里 {item.get('id')} 含有已删除的旧借用型算力池字段（{'、'.join(bad)}），请从主机清单移除")


def check_fleet_manage(hf: Path, item: dict) -> None:
    """[[fleet.servers]] 的 manage 字段校验（#224）：缺省或不写跟随账号状态自动接入，写时须为布尔值。"""
    if "manage" in item and not isinstance(item["manage"], bool):
        raise ConfigError(f"{hf} 里 {item.get('id')} 的 manage 只能写 true 或 false，写的是 {item['manage']!r}")


def _ssh_port_pair(h: Mapping[str, Any]) -> tuple[str, int] | None:
    ssh = str(h.get("ssh") or "").strip().lower()
    if not ssh:
        return None
    try:
        port = int(h.get("port") or PORT)
    except (TypeError, ValueError):
        return None
    return ssh, port


def _host_fleet_match_kind(h: Mapping[str, Any] | None, s: dict | None, *, include_returned: bool = False) -> int:
    """判断 [[hosts]] 条目 h 与 [[fleet.servers]] 条目 s 是否关联（唯一核心规则，#907）：
    返回匹配优先级：3=显式 fleet_server 指向 s['id']，2=同 id，1=同 (ssh, port)，0=不匹配。
    - 严格排除虚拟/借用条目（ephemeral / member_auto / 直接借用 guest）与自用槽位（mine）；
    - include_returned=False（在用升格判定）：已归还主机一律返回 0；
    - include_returned=True（清单占位与历史归属判定）：已归还主机仍按 fleet_server / 同 id 匹配，
      但绝不按 (ssh, port) 匹配（旧机归还后同地址可由新机复用）。"""
    if not isinstance(h, Mapping) or not isinstance(s, dict) or s.get("mine"):
        return 0
    if h.get("ephemeral") or _is_member_host(h) or _is_direct_borrow_host(h):
        return 0
    returned = bool(h.get("returned"))
    if returned and not include_returned:
        return 0
    sid = str(s.get("id") or "")
    if sid:
        if str(h.get("fleet_server") or "") == sid:
            return 3
        if str(h.get("id") or "") == sid:
            return 2
    if not returned:
        hp = _ssh_port_pair(h)
        if hp is not None and hp == _ssh_port_pair(s):
            return 1
    return 0


def _is_direct_borrow_host(h: Mapping[str, Any] | None) -> bool:
    """是否直接借用的组内主机条目（guest_host，排除换人借用的自用主机 swap）。"""
    b = h.get("borrow") if isinstance(h, Mapping) else None
    return isinstance(b, dict) and not b.get("swap")


def _read_fleet_servers_raw() -> list[dict]:
    """只读返回 hosts.toml 中 [[fleet.servers]] 原始条目列表（复用 _read_toml 缓存，文件缺失或损坏返回空）。"""
    hf = hosts_file()
    if not hf.exists():
        return []
    try:
        d = _read_toml(hf)
    except Exception:
        return []
    return [s for s in ((d.get("fleet") or {}).get("servers") or []) if isinstance(s, dict) and s.get("id")]


def _read_hosts_raw() -> list[dict]:
    """只读返回 hosts.toml 中 [[hosts]] 原始条目列表（复用 _read_toml 缓存，文件缺失或损坏返回空）。"""
    hf = hosts_file()
    if not hf.exists():
        return []
    try:
        d = _read_toml(hf)
    except Exception:
        return []
    return [h for h in (d.get("hosts") or []) if isinstance(h, dict) and h.get("id")]


def host_for_fleet_server(s: dict | None, raw_hosts: list[dict] | None = None, *, include_returned: bool = False) -> dict | None:
    """给定 [[fleet.servers]] 一项，复用唯一核心关联规则查找匹配的 [[hosts]] 条目（唯一实现，#907）：
    - 优先级：显式 fleet_server > 同 id > 在用同 (ssh, port)；
    - include_returned=False：仅返回在用常驻主机（promoted_fleet_host 使用）；
    - include_returned=True：含已归还的同 id 占位条目（member_manage_state 的 hosted 判定使用）。"""
    if not isinstance(s, dict) or s.get("mine"):
        return None
    hs = _read_hosts_raw() if raw_hosts is None else [h for h in raw_hosts if isinstance(h, dict)]
    best, best_rank = None, 0
    for h in hs:
        rank = _host_fleet_match_kind(h, s, include_returned=include_returned)
        if rank > best_rank:
            best, best_rank = h, rank
            if rank == 3:
                break
    return best


def fleet_server_for_host(h: Mapping[str, Any] | None, servers: list[dict] | None = None, *, include_returned: bool = True) -> dict | None:
    """给定 [[hosts]] 主机条目，复用唯一核心关联规则反查关联的 [[fleet.servers]] 条目（唯一实现，#907）：
    - 优先级：显式 fleet_server > 同 id > 在用同 (ssh, port)（兼容历史未写 platform_kind 的旧配置，全部旧清单补齐后可删）；
    - 默认 include_returned=True：已归还主机仍按 fleet_server / 同 id 保留平台归属，绝不按 (ssh, port) 匹配。"""
    if not isinstance(h, Mapping):
        return None
    srvs = _read_fleet_servers_raw() if servers is None else [s for s in servers if isinstance(s, dict) and s.get("id")]
    best, best_rank = None, 0
    for s in srvs:
        rank = _host_fleet_match_kind(h, s, include_returned=include_returned)
        if rank > best_rank:
            best, best_rank = s, rank
            if rank == 3:
                break
    return best


def promoted_fleet_host(s: dict | None, raw_hosts: list[dict] | None = None) -> dict | None:
    """给定 [[fleet.servers]] 一项，复用唯一核心关联规则查找其在 [[hosts]] 中对应的在用常驻主机条目（唯一实现，#907）。"""
    return host_for_fleet_server(s, raw_hosts=raw_hosts, include_returned=False)


def is_promoted_fleet(s: dict | None, raw_hosts: list[dict] | None = None) -> bool:
    """判断 [[fleet.servers]] 条目是否已升格登记为在用常驻主机 [[hosts]]（唯一实现，#907）。"""
    return promoted_fleet_host(s, raw_hosts=raw_hosts) is not None


def fleet_host_id(s: dict | None, raw_hosts: list[dict] | None = None) -> str:
    """返回 [[fleet.servers]] 或 fleetboot.mine 条目对应的 worker 主机 id（唯一实现，#907）：
    标准升格与自用/借用均返回 s['id']；历史异名同 (ssh, port) 旧配置解析为对应 [[hosts]] 条目 id。"""
    if not isinstance(s, dict):
        return ""
    if s.get("mine"):
        return str(s.get("id") or "")
    h = promoted_fleet_host(s, raw_hosts=raw_hosts)
    return str(h.get("id") or "") if h is not None and h.get("id") else str(s.get("id") or "")


def is_scm_slot(s: dict | None, raw_hosts: list[dict] | None = None) -> bool:
    """判断平台槽位（fleetboot.slots 一项）是否为受管 SCM 常驻主机（自用主机或升格常驻主机，唯一实现，#907）。
    不含普通组内他人机、member_auto 与直接借用机；用于 renew.begin/after 本地盘保护与 run_ka 续跑判定。"""
    return bool(s and (s.get("mine") or is_promoted_fleet(s, raw_hosts=raw_hosts)))


def is_fleet_worker_managed(s: dict | None, raw_hosts: list[dict] | None = None) -> bool:
    """判断平台槽位是否由常驻或借用 worker 接管（自用主机、借用中组内机或升格常驻主机，唯一实现，#907）。
    统一替换全仓零散的 `s.get('mine') or F.borrowed(s)`；借用判定委托 fleet.borrowed 唯一实现，未入池、未借用的组内他人机严格返回 False。"""
    if not isinstance(s, dict):
        return False
    if s.get("mine"):
        return True
    from . import fleet as F
    if F.borrowed(s):
        return True
    return is_promoted_fleet(s, raw_hosts=raw_hosts)


def is_scm_managed_host(h: Mapping[str, Any] | None, *, fleet_servers: list[dict] | None = None) -> bool:
    """判断主机是否为受管 SCM 常驻主机（配置态与快照态严格等价，唯一实现，#907）：
    - 覆盖自用 SCM 主机与升格入池的组内 SCM 常驻主机（含历史旧配置兼容识别）；
    - 严格排除临时主机（ephemeral）、组员自动接入（member_auto）、直接借用（guest）、外租（other）与自有（none）。"""
    if not isinstance(h, Mapping) or h.get("ephemeral") or _is_member_host(h) or _is_direct_borrow_host(h):
        return False
    c = h.get("caps")
    if isinstance(c, dict):
        return c.get("source") == "hosts" and c.get("platform_ops") == "scm"
    return host_platform(h, fleet_servers=fleet_servers) == "scm"


def member_owner(h: Mapping[str, Any] | None) -> str | None:
    """自动接入组员服务器（member_auto，#224/#236）的归属账号名（小写）；非 member_auto 返回 None。"""
    if not _is_member_host(h):
        return None
    acc = h.get("member_account")
    if isinstance(acc, str) and acc.strip():
        return acc.strip().lower()
    us = h.get("users")
    if isinstance(us, list) and us and str(us[0]).strip():
        return str(us[0]).strip().lower()
    return None


def is_other_member_auto(h: Mapping[str, Any] | None, who: str | Actor | None = None) -> bool:
    """判断主机 h 是否属于他人（非 who 本人）的自动接入组员服务器（唯一实现，#236）：
    - 非 member_auto 主机一律返回 False；
    - who 为 None 时（不针对特定本人，即全局管理员自用视角），所有 member_auto 均视为他人私有返回 True；
    - who 为账号名或带 .name 的 Ident 时，归属账号与 who 一致（如普通组员本人，或管理员本人恰好持有该服务器）返回 False，其余返回 True。"""
    if not _is_member_host(h):
        return False
    if who is None:
        return True
    name = (cast("Actor", who).name if hasattr(who, "name") else str(who)).strip().lower()
    owner = member_owner(h)
    return not owner or owner != name


def host_owner(h: Mapping[str, Any] | None) -> str | None:
    """主机归属账号（小写，唯一实现，#481）：
    - 自动接入组员服务器（member_auto）：复用 member_owner(h)；
    - 非借用独立主机（is_standalone）：取 h["owner"]（小写）；
    - 其余（公共集群机、借用机、未填 owner 的公共固定独立机）：返回 None。
    配置态与 overview._host_entry() 快照态 100% 等价。"""
    if not h or h.get("ephemeral"):
        return None
    if _is_member_host(h):
        return member_owner(h)
    if is_standalone(h) and not h.get("borrow"):
        return str(h.get("owner") or "").strip().lower() or None
    return None


def is_personal_host(h: _Host | None) -> TypeGuard[_Host]:
    """判断主机 h 是否属于个人主机（所有权与管理权的唯一判定，#481）：
    自动接入组员服务器（member_auto）或填了 owner 的非借用独立主机（不含临时主机 ephemeral）。
    配置态与 overview._host_entry() 快照态 100% 等价（不依赖 users 或 user_root_prefix）。"""
    if not h or h.get("ephemeral"):
        return False
    # 已归还的项目主机可能只剩能力快照。缺少机主信息不能让个人机变成公共机。
    caps = h.get("caps")
    if "owner" not in h and isinstance(caps, Mapping) and caps.get("tenancy") in ("personal", "owner_shared"):
        return True
    return _is_member_host(h) or (is_standalone(h) and not h.get("borrow") and bool(host_owner(h)))


def host_shared_users(h: Mapping[str, Any] | None, *, effective: bool = False) -> list[str]:
    """个人独立主机已显式共享的他人账号列表（小写去重，不含机主本人，唯一实现，#481）。
    能力分类只看配置，统计人数时传 effective 过滤失效账号。"""
    if not h or _is_member_host(h) or not is_personal_host(h):
        return []
    owner = host_owner(h)
    shared = [u for u in host_users(h) if u != owner]
    if effective and shared:
        from .users import _read, effective_members
        return effective_members(shared, _read()["users"])
    return shared


def host_kind(h: Mapping[str, Any] | None) -> str:
    """主机三态分类标签（唯一实现，#481）："public" | "personal" | "owner_shared"。
    - 非个人主机（公共固定独立机、集群机、借用机）："public"；
    - 个人主机未共享（含 member_auto）："personal"；
    - 个人独立主机已共享给他人（配置态 host_shared_users 非空，或快照态透传 host_kind="owner_shared" / shared_count>0）："owner_shared"。
    配置态与 overview._host_entry() 快照态 100% 等价。"""
    if not is_personal_host(h):
        return "public"
    if _is_member_host(h):
        return "personal"
    if host_shared_users(h):
        return "owner_shared"
    if h.get("host_kind") == "owner_shared" or (isinstance(h.get("shared_count"), int) and h["shared_count"] > 0):
        return "owner_shared"
    return "personal"


def is_other_private_host(h: Mapping[str, Any] | None, who: str | Actor | None = None) -> bool:
    """判断主机 h 对 who 而言是否属于他人不可见的个人私有主机（唯一实现，#479/#481）：
    - who 为 None（全局/非本人视角）：等价于 is_personal_host(h)；
    - 给了 who 时：
      * member_auto 复用 is_other_member_auto(h, who)；
      * 个人独立主机返回 name != owner and name not in host_users(h)（管理员与普通用户一视同仁，未显式列入 users 均不可见不可用）；
      * 非个人主机（含 owner 留空的公共固定独立机与集群机）返回 False。"""
    if not h:
        return False
    if who is None:
        return is_personal_host(h)
    if _is_member_host(h):
        return is_other_member_auto(h, who)
    if not is_personal_host(h):
        return False
    owner = host_owner(h)
    name = (cast("Actor", who).name if hasattr(who, "name") else str(who)).strip().lower()
    return name != owner and name not in host_users(h)


def is_admin_private_host(h: dict) -> bool:
    """判断主机 h 是否属于管理员可使用的个人主机（机主为管理员，或已显式共享给某管理员账号的个人独立主机），
    供历史无主项目（owner=None）前后台采集、compute_scope 与下游依赖链提醒（depchain）权限对齐（#479/#481）。"""
    if not h or not is_personal_host(h):
        return False
    accts = [x for x in [host_owner(h), *host_shared_users(h)] if x]
    if not accts:
        return False
    from .users import account as _account
    return any((acc := _account(u)) is not None and acc.get("role") == "admin" for u in accts)


def own_hosts(who: str | Actor | None = None, *, hosts: list[dict] | None = None) -> list[dict]:
    """在用主机中排除他人个人私有主机（唯一实现，#236/#479）：管理员总览/CLI 默认主机列表共用。"""
    src = active_hosts() if hosts is None else hosts
    return [h for h in src if not is_other_private_host(h, who)]


_UNSET = object()


def _project_owner(pid: str | None, owner: object = _UNSET) -> str | None:
    """解析项目配置/采集应核对的项目主人：调用方显式传了 owner（含 None）直接用，未传时按项目 id 查 users.owner_of。"""
    if owner is not _UNSET:
        return cast(str | None, owner)
    if not pid:
        return None
    from .users import owner_of
    return owner_of(str(pid))


def project_host_for_owner(h: dict, owner: str | None = None) -> dict:
    """将用户级主机清单里的主机适配为某项目（主人为 owner）视角的主机条目（唯一实现，#244/#479）：
    - 非他人个人私有主机原样返回；历史无主项目（owner is None）归管理员使用，同步放行管理员名下的个人私有主机；
    - 属于他人的个人私有主机（含 member_auto 与他人私有独立机）一律降级为已归还态，
      剥离 SSH/探针/实时字段（保留历史 borrow_returned 与共享盘代读所需字段），绝不当成本项目在用主机采集或计入 KPI。"""
    if not is_other_private_host(h, owner) or (owner is None and is_admin_private_host(h)):
        return h
    out = {
        "id": str(h["id"]),
        "label": h.get("label") or str(h["id"]),
        "returned": h.get("returned") or h.get("borrow_returned") or "1970-01-02 00:00",
        "other_member_auto": True,
    }
    for k in ("short", "data_root", "worker_home", "shared", "standalone", "platform_kind"):
        if k in h:
            out[k] = h[k]
    return out


def stopped_blocks_relaunch(stopped: str | None, *, is_member: bool = False) -> bool:
    """hosts/<id>/stopped 标记是否应阻止看板自动拉起 worker（唯一实现，#236）：
    - 空值或 auto:*（切仅监控 / 删账号 / 借用归还等生命周期停机）：不阻断自动拉起；
    - manual:*（手动 labmon worker stop 写入）：一律阻断自动拉起；
    - 旧版纯时间戳（无 manual:/auto: 前缀）：对普通自用主机保持兼容仍阻断，对 member_auto 不阻断，
      避免历史借用归还/旧版停机留下的纯时间戳永久锁死新接入的组员服务器。"""
    s = str(stopped or "").strip()
    if not s or s.startswith("auto:"):
        return False
    if s.startswith("manual:"):
        return True
    return not is_member


def host_online(h: Mapping[str, Any]) -> bool:
    return not (
        h.get("returned")
        or h.get("error")
        or h.get("status_error")
        or h.get("lan_off")
        or h.get("stale")
        or h.get("worker_up") is False
    )


def worker_slow(e: Mapping[str, Any]) -> bool:
    """worker 慢的唯一判定（#599）：状态不新鲜（或还没有状态），但这一轮采集核实 worker 进程还在（worker_alive，fetch 的 _alive_sh 或 Agent 的 ls）。
    连不上、状态读不出、本机不在内网（沿用旧数据，没核实进程）都不算。worker_up 仍只表示状态新鲜（调度判断照旧不信旧状态）；
    慢的不自动拉起（config.relaunch_state 的 slow），页面写「worker 慢」不写「worker 不在」。"""
    return (e.get("worker_alive") is True and not e.get("worker_up") and not e.get("error")
            and not e.get("status_error") and not e.get("lan_off"))


def worker_on(h: dict | None) -> bool:
    """工作台快照里这台的 worker 进程在不在的唯一判定（#614）：状态新鲜（worker_up），或进程在、只是单轮慢（config.worker_slow，#599）。
    连不上、状态过期且进程不在（或没核实）都算不在。看「worker 在不在管事」的都用它（api 的 status 写运行中、collect 判登记车道有没有 worker 在管）。"""
    return bool(h and (h.get("worker_up") or h.get("worker_slow")))


def relaunch_state(h: dict | None, *, member_auto: bool | None = None, relaunch_rec: dict[str, Any] | None = None) -> _RelaunchState:
    """单台主机此刻自动拉起 worker 的唯一状态判定（overview.relaunch 与 config.member_manage_state 共用，#236）。
    返回 {can_relaunch, blocked, code, why}：
    - running：worker 正常运行中；
    - slow：worker 进程在、只是这一轮还没写完状态（#599），不拉起也不算受阻；
    - pending：可自动拉起，等待下一次拉起；
    - relaunch_failed：可自动拉起，但最近一次拉起退出码非 0（等待冷却后重试）；
    - manual_stopped / ssh_error / status_error / lan_off / not_auto / ephemeral：当前阻断或不自动拉起。"""
    if h is None:
        return {"can_relaunch": True, "blocked": False, "code": "pending", "why": "等待自动拉起 worker"}
    if h.get("ephemeral"):
        return {"can_relaunch": False, "blocked": False, "code": "ephemeral", "why": "临时主机不自动拉起"}
    if h.get("worker_up") and (h.get("status") or member_auto):
        return {"can_relaunch": False, "blocked": False, "code": "running", "why": "worker 运行中"}
    if h.get("worker_slow"):                 # 进程在、这一轮还没写完状态（config.worker_slow，#599）：替换也要等它这一轮跑完，不拉
        st_t = (h.get("status") or {}).get("t")
        return {"can_relaunch": False, "blocked": False, "code": "slow",
                "why": "worker 在但这一轮慢（" + (f"状态停在 {fmt_time(st_t)}" if st_t else "还没写出状态") + "），不替换"}
    is_ma = _is_member_host(h) if member_auto is None else bool(member_auto)
    auto = bool(h.get("auto")) if "auto" in h else is_ma
    if not auto:
        return {"can_relaunch": False, "blocked": True, "code": "not_auto", "why": "未开启自动拉起"}
    if h.get("lan_off"):
        return {"can_relaunch": False, "blocked": True, "code": "lan_off", "why": "看板当前不在内网，暂无法自动拉起 worker"}
    if h.get("error"):
        return {"can_relaunch": False, "blocked": True, "code": "ssh_error", "why": f"主机连不上（{h['error']}），暂无法自动拉起 worker"}
    if h.get("status_error"):
        return {"can_relaunch": False, "blocked": True, "code": "status_error", "why": f"worker 状态文件异常（{h['status_error']}），暂不自动拉起"}
    stopped = h.get("stopped")
    if stopped_blocks_relaunch(stopped, is_member=is_ma):
        ts_txt = str(stopped).strip()
        if ts_txt.startswith("manual:"):
            ts_txt = ts_txt[len("manual:"):].strip()
        hid = str(h.get("id") or "")
        hint = f"可点击「恢复拉起」或运行 labmon worker start {hid}" if is_ma else f"需运行 labmon worker start {hid} 恢复"
        return {"can_relaunch": False, "blocked": True, "code": "manual_stopped",
                "why": f"已手动停用 worker（{ts_txt}），不自动拉起（{hint}）"}
    if isinstance(relaunch_rec, dict) and relaunch_rec.get("rc"):
        err = str(relaunch_rec.get("err") or "").strip()
        why = f"上次自动拉起失败（退出码 {relaunch_rec['rc']}）" + (f"：{err}" if err else "") + "，10 分钟后重试"
        return {"can_relaunch": True, "blocked": False, "code": "relaunch_failed", "why": why}
    return {"can_relaunch": True, "blocked": False, "code": "pending", "why": "等待自动拉起 worker"}


def member_manage_state(s: dict, hosts: list[dict], *, links: dict | None = None,
                        snap_e: dict | None = None, relaunch_rec: dict[str, Any] | None = None) -> _MemberState:
    """单台 [[fleet.servers]] 自动接入本人调度的状态唯一判定（#224/#236）：
    user_hosts()、fleetview.view()、fleet.set_member_manage() 共用；开启后的拉起状态统一复用 relaunch_state()。"""
    from .users import people_of, person_account
    if links is None:
        links = people_of()
    holder = str(s.get("holder") or "")
    acct = person_account(holder, links)
    hosted = host_for_fleet_server(s, raw_hosts=hosts, include_returned=True) is not None
    is_borrowed = bool(s.get("borrow_since")) and not s.get("borrow_returned")
    opt_out = s.get("manage") is False
    worker_up = bool((snap_e or {}).get("worker_up"))
    if hosted:
        return {"on": False, "auto": False, "opt_out": False, "hosted": True, "account": acct,
                "can_toggle": False, "worker_up": worker_up, "state": "hosted", "blocked": False,
                "why": "已在主机清单 [[hosts]] 单独配置"}
    if is_borrowed:
        return {"on": False, "auto": False, "opt_out": opt_out, "hosted": False, "account": acct,
                "can_toggle": False, "worker_up": worker_up, "state": "borrowed", "blocked": False,
                "why": "当前处于借用中，归还后按本人设置恢复"}
    if not acct:
        return {"on": False, "auto": False, "opt_out": opt_out, "hosted": False, "account": None,
                "can_toggle": False, "worker_up": False, "state": "no_account", "blocked": False,
                "why": "未开通看板账号，保持只读"}
    if opt_out:
        return {"on": False, "auto": False, "opt_out": True, "hosted": False, "account": acct,
                "can_toggle": True, "worker_up": False, "state": "opt_out", "blocked": False,
                "why": "已切为仅监控（不自动拉起 worker）"}
    rs = relaunch_state(snap_e, member_auto=True, relaunch_rec=relaunch_rec)
    if rs["code"] == "running":
        why = "已接入本人调度（worker 运行中）"
    elif rs["code"] == "pending":
        why = "已接入本人调度（等待自动拉起 worker）"
    else:
        why = f"已接入本人调度，但{rs['why']}"
    return {"on": True, "auto": True, "opt_out": False, "hosted": False, "account": acct,
            "can_toggle": True, "worker_up": worker_up, "state": rs["code"], "blocked": bool(rs["blocked"]),
            "why": why}


def fleet_host_label(s: dict) -> str:
    """组内服务器作为受管/常驻主机时的显示名唯一实现（member_host 与 pool.promote_fleet_server 共用，#434）。"""
    node = str(s.get("ssh") or "").rsplit(".", 1)[-1] or str(s["id"])
    lbl = str(s.get("label") or "").strip()
    holder = str(s.get("holder") or "").strip()
    return lbl if lbl and lbl != holder else (f"{node}（{holder}）" if holder else node)


def member_host(s: dict, hosts: list[dict], acct: str, fleet_cfg: dict | None = None) -> dict:
    """已开账号的组员名下 [[fleet.servers]] 自动接入本人调度时的受管主机条目（#224/#236）：
    复用模板或 [fleet] 的 SSH/python/data_root/worker_home/shared/mounts/checks，不继承 ka_bin（不碰用户自开保活），
    仅开放给持有人本人（users=[acct]，member_account=acct），普通账号另标 member_restrict（worker 启动时启用项目白名单硬隔离，防遗留队列越权放行），
    不写 platform_job/platform_pool 以免被误当成 [[hosts]] 自用机。"""
    from .fleet import state_file                 # fleet 在上层 import 本模块，这里只能延迟 import
    from .users import account as _account
    tpl = _guest_tpl(hosts)
    fcfg = fleet_cfg or {}
    base = {k: tpl[k] for k in ("python", "data_root", "worker_home", "shared", "mounts", "checks") if k in tpl}
    for k in ("python", "data_root", "worker_home", "shared"):
        if fcfg.get(k):
            base[k] = fcfg[k]
        if s.get(k):
            base[k] = s[k]
    storage.inherit_domain(base, tpl)
    holder = str(s.get("holder") or "")
    label = fleet_host_label(s)
    acc = _account(acct)
    out = {**base,
           "id": str(s["id"]), "label": label, "ssh": s.get("ssh"), "port": s.get("port", PORT),
           "known_hosts": str(state_file("known_hosts")), "worker": "auto", "platform_kind": "scm",
           "users": [acct], "share": "private", "member_auto": True, "member_holder": holder,
           "member_account": acct, "member_restrict": (acc or {}).get("role") != "admin"}
    if fcfg.get("lease_days") is not None:
        out["lease_days"] = fcfg["lease_days"]
    if s.get("borrow_returned"):
        out["borrow_returned"] = s["borrow_returned"]
    return out


def user_hosts() -> list[dict]:
    """用户级主机清单里的主机（还没补缺省值；已归还的也在，带 returned）：[[hosts]]，加上借过的组内服务器（guest_host），
    以及已开通看板账号且未显式退出的组员名下服务器（member_host，#224）。
    借用中由看板拉起 worker，还了（borrow_returned）若持有人已开账号且未退出则恢复为 member_host，否则和归还的自用主机一样不再连接。
    borrow 字段：{holder, since, until, for, light（借来时对方在轻用）, away（对方说好不用到几点）}（since、until、away 是 epoch 秒；手写的 borrow_until 认不出时 until 为 None、原文在 until_bad，
    borrow.check 提醒一次）；自用主机写了 borrow_until 的（换给自己借来的）也有，holder 取 borrow_from，swap 为真。"""
    hf = hosts_file()
    if not hf.exists():
        return []
    d = _read_toml(hf)
    hosts = [dict(h) for h in d.get("hosts", [])]
    _check_dashboard(hosts)
    if any(is_shared_host(str(h.get("id"))) for h in hosts):
        bad = next(str(h.get("id")) for h in hosts if is_shared_host(str(h.get("id"))))
        raise ConfigError(f"{hf} 的 [[hosts]] 不能叫 {bad}：它是共享清单入口（算力池或域）的保留 id")
    for h in hosts:
        check_legacy_pool(hf, h)
        if h.get("borrow_until"):
            h["borrow"] = {"holder": h.get("borrow_from"), "since": None, **_until(h["borrow_until"]), "for": None, "swap": True}
    fleet_raw = d.get("fleet") or {}
    servers = fleet_raw.get("servers", [])
    if servers:
        for h in hosts:
            fsrv = fleet_server_for_host(h, servers)
            if fsrv is not None:
                if h.get("platform_kind") is None:
                    h["platform_kind"] = "scm"
                if not h.get("returned") and h.get("fleet_server") is None:
                    h["fleet_server"] = str(fsrv["id"])
    for s in servers:
        check_legacy_pool(hf, s)
        check_fleet_manage(hf, s)
    extra: list[dict] = []
    if servers:
        from .users import people_of
        links = people_of()
        for s in servers:
            ms = member_manage_state(s, hosts, links=links)
            if ms.get("hosted"):
                continue
            if s.get("borrow_since") and not s.get("borrow_returned"):
                extra.append(guest_host(s, hosts))
                continue
            if ms["on"] and ms["account"]:
                extra.append(member_host(s, hosts, ms["account"], fleet_raw))
            elif s.get("borrow_since"):
                extra.append(guest_host(s, hosts))
    return hosts + extra


def _until(v: object) -> dict:
    """主机清单里约定还的时刻 borrow_until → {until: epoch 秒, until_bad: 认不出的原文}（labmon 自己写的带年份，手写的可能写错）。"""
    t = parse_time(v)
    return {"until": t, "until_bad": None if t or not v else str(v)}


def active_hosts() -> list[dict]:
    """在用的主机（自用的与借用中的），已补缺省值：all_hosts 去掉已归还的。"""
    return [h for h in all_hosts() if not h.get("returned")]


def all_hosts() -> list[dict]:
    """主机清单里的全部主机（已补缺省值），在用的在前、已归还的在后。自用主机全关了时，平台账号（fleetops.platform_conf）、
    旧主机的使用人（fleet.legacy_person）与按人沿用的端口（fleetboot.back_port）仍会读取已归还的主机。"""
    return sorted((host_defaults(h) for h in user_hosts()), key=lambda h: bool(h.get("returned")))


def rank_online(cands: list[dict], snap: dict | None = None, priority: dict[str, int] | None = None) -> list[dict]:
    """仅在在线且 worker 运行中的候选间应用优先级，其余保持原序。"""
    if snap is None:
        from .state import snapshot
        snap = snapshot()
    online = {str(e.get("id")) for e in (snap or {}).get("hosts") or [] if not e.get("error") and e.get("worker_up")}
    ranks = priority or {}
    cands.sort(key=lambda h: ranks.get(str(h["id"]), 2) if str(h["id"]) in online else 3)
    return cands


def home_candidates(home: str | tuple, hosts: list[dict], *, snap: dict | None = None) -> list[dict]:
    """同盘在用候选，常驻机在前。有本轮快照时优先在线 worker。"""
    cands = sorted((h for h in hosts if _same_home(h, home)), key=_is_member_host)
    return rank_online(cands, snap) if snap is not None else cands


def home_host(home: str | tuple, hosts: list[dict] | None = None) -> dict | None:
    """一个 worker_home 共享域由哪台在用主机代读、代办：照主机清单顺序优先挑非 member_auto 的匹配在用主机（hosts 缺省 active_hosts），
    全为 member_auto 时再兜底挑第一台匹配机。
    home 可以是 home_key(h) 返回的元组，或共享盘 worker_home 路径字符串（仅匹配非独立主机，防独立主机默认路径撞名）。
    工作台读已归还主机留下的登记、移除已归还主机上的登记（workerctl.run_out 的 rm）都经它：没有就是 None。"""
    return next(iter(home_candidates(home, active_hosts() if hosts is None else hosts)), None)


def _same_home(h: dict, home: str | tuple) -> bool:
    """主机 h 是不是属于共享域 home（经 home_key 统一判定）：home 为元组时精确比对 home_key(h)；
    home 为字符串时只匹配非独立主机且 worker_home 路径相同（末尾 / 不算）。"""
    if isinstance(home, tuple):
        return home_key(h) == home
    return not is_standalone(h) and h["worker_home"].rstrip("/") == home.rstrip("/")


def home_peers(hid: str, hosts: list[dict] | None = None) -> list[str]:
    """与 hid 共用 worker_home 共享域的在用主机 id（含 hid 自己，照主机清单顺序；hosts 缺省 active_hosts，含借来的）。
    独立主机（is_standalone）自成一域，只返回自己。hid 不在用时为 []。"""
    act = active_hosts() if hosts is None else hosts
    me = next((h for h in act if str(h["id"]) == str(hid)), None)
    if not me:
        return []
    key = home_key(me)
    return [str(h["id"]) for h in act if home_key(h) == key]


def share_host(h: Mapping[str, Any] | None) -> bool:
    """普通用户的清单由主机上的系统账号执行。看板本机和回环 SSH 只给管理员；
    出站 HTTPS Agent 主机（transport=agent，#402）走独立主机令牌与受限控制面，支持管理员经 users 分配公共固定机或普通用户绑定本人私有个人机。"""
    if is_agent(h):
        return True
    ssh = str((h or {}).get("ssh") or "").strip().rsplit("@", 1)[-1].lower().strip("[]").rstrip(".")
    return bool(ssh and not ssh.startswith("127.") and ssh not in {"localhost", "::1", "0.0.0.0", "::"})


def host_users(h: Mapping[str, Any] | None) -> list[str]:
    """主机清单里一台主机允许哪些普通用户用（主机项的 users = [...]，#167/#1260；公共固定独立机允许 "*" 表示全组成员；外部机 owner 天然包含；管理员不用列）：账号名，小写去重；没写、写错类型的是空（只有管理员）。"""
    if not share_host(h):
        return []
    v = (h or {}).get("users")
    out = [str(x).strip().lower() for x in v if str(x).strip()] if isinstance(v, list) else []
    if "*" in out:
        if is_public_standalone(h):
            return ["*"]
        out = [x for x in out if x != "*"]
    owner = (h or {}).get("owner")
    if isinstance(owner, str) and owner.strip():
        out.append(owner.strip().lower())
    return list(dict.fromkeys(out))


def host_allows_user(h: Mapping[str, Any] | None, user: str | None) -> bool:
    """判断账号 user 是否命中主机 h 的授权成员名单（含公共固定独立机 users = ["*"] 全组成员通配，唯一实现，#1260）。"""
    low = str(user or "").strip().lower()
    if not low:
        return False
    us = host_users(h)
    return low in us or ("*" in us and is_public_standalone(h))


def is_public_standalone(h: Mapping[str, Any] | None) -> bool:
    """判定是否为公共固定独立主机（唯一实现，#423/#481）：
    独立主机、非临时主机、非借用、非自动接入组员服务器，且 owner 留空（凡填了 owner 的独立机一律为个人独立主机）。
    配置态与 overview._host_entry() 快照态 100% 等价。"""
    if not h or h.get("ephemeral") or not is_standalone(h) or h.get("borrow") or _is_member_host(h):
        return False
    return not host_owner(h)


def host_weight_pool(h: Mapping[str, Any] | None) -> str | None:
    """公共固定独立主机锚定的共有算力池 ID（唯一实现，#1260）；个人主机与非独立机返回 None。"""
    if not h or not is_public_standalone(h):
        return None
    wp = h.get("weight_pool")
    return wp.strip() if isinstance(wp, str) and wp.strip() else None


def default_weight_pool(h: Mapping[str, Any], pool_map: Mapping | None = None) -> str | None:
    """尚未开放且未选过权重来源的公共独立机，首次共享优先同步默认池。"""
    if (not is_public_standalone(h) or not share_host(h) or host_users(h) or host_weight_pool(h)
            or h.get("weight_local") or h.get("member_weights") is not None):
        return None
    pm = pools() if pool_map is None else pool_map
    return POOL if POOL in pm else next(iter(pm), None)


def _sharing_update(old: dict, updates: dict) -> dict:
    """三条主机写入路径共用。仅未共享时需额外记住显式均分，避免再次开放时自动绑池。"""
    if not {"users", "weight_pool", "member_weights"} & updates.keys():
        return updates
    new = {**old, **updates}
    if not is_public_standalone(new):
        return {**updates, "weight_local": None} if old.get("weight_local") else updates
    explicit = "weight_pool" in updates or "member_weights" in updates
    shared = bool(host_users(new))
    if shared and not explicit and (wp := default_weight_pool({**new, "users": old.get("users")})):
        return {**updates, "weight_pool": wp}
    if not shared and not host_weight_pool(new) and not new.get("member_weights") and (explicit or host_users(old)):
        return {**updates, "weight_local": True}
    if old.get("weight_local") and (shared or explicit):
        return {**updates, "weight_local": None}
    return updates


def host_member_weights(h: Mapping[str, Any] | None, pool_map: Mapping[str, Mapping[str, Any]] | None = None,
                        *, users_map: dict | None = None) -> dict[str, int | float]:
    """公共固定机按本机授权取有效权重。池仅提供权重值，快照已按本机授权裁剪。"""
    if not h or not is_public_standalone(h):
        return {}
    wp = host_weight_pool(h)
    projected = "caps" in h and "users" not in h
    source = pool_map.get(wp, h) if wp and pool_map is not None and not projected else h
    raw = source.get("member_weights")
    if not raw:
        return {}
    try:
        weights = check_member_weights(raw, f"主机 {h.get('id', '?')}")
    except ConfigError:
        return {}
    if projected:
        # 快照不含授权名单，不从源池补回已被裁剪的权重。
        from .users import resolve_accounts
        valid, _ = resolve_accounts(weights, users_map=users_map)
        return {k.lower(): weights[k.lower()] for k in valid}
    return effective_weights(host_users(h), weights, users_map=users_map)


def host_weight_fields(h: Mapping, pool_map: Mapping | None, *, users_map: dict | None = None) -> dict:
    """主机配置、快照与单机看板共用同一份生效权重及来源。"""
    wp = host_weight_pool(h)
    if pool_map is not None and wp not in pool_map:
        wp = None
    label = str(pool_map[wp].get("label") or wp) if wp and pool_map is not None else None
    return {"weight_pool": wp, "weight_pool_label": label, "member_weights": host_member_weights(h, pool_map, users_map=users_map)}


def _remove_account_refs(cfg: dict, field: str, low: str) -> dict:
    """只移除指定账号的成员和权重，保留其他键的写法和值。"""
    updates: dict = {}
    members = cfg.get(field)
    if isinstance(members, list):
        kept = [m for m in members if str(m).strip().lower() != low]
        if kept != members:
            updates[field] = kept or ([] if field == "members" else None)
    weights = cfg.get("member_weights")
    if isinstance(weights, dict):
        rest = {k: v for k, v in weights.items() if k.strip().lower() != low}
        if rest != weights:
            updates["member_weights"] = rest or None
    return updates


def _check_removed(text: str, section: str, low: str) -> None:
    """复核解析结果，点号键等无法原地改写的授权不能静默漏过。"""
    data = _storage_config(tomllib.loads(text))
    hosts = section == "hosts"
    entries = ((h["id"], h) for h in data.get("hosts", [])) if hosts else data["pools"].items()
    for key, cfg in entries:
        if refs := _remove_account_refs(cfg, "users" if hosts else "members", low):
            raise ConfigError(f"无法清除 {section} 中 {key} 的 {next(iter(refs))}，请检查表头和键名")


@_hosts_edit
def set_host_users(name: str, hosts: list[str], by: str, *, removing: bool = False, keep_standalone: bool = False) -> str:
    """「人员与账号」里改一个普通用户能用哪些主机（#167/#479/#481/#1260）：主机清单各 [[hosts]] 块的 users 里加上或去掉 name，只改动到的那几块的这一行
    （去空了删掉这一行）。hosts 里不在主机清单的报错。
    - 人员页传 keep_standalone，防止旧名单覆盖共享主机页刚保存的授权。
    - 公共固定独立机配了 users = ["*"]（全组成员）时，单人分配与删号均保持 "*" 不变；
    - removing=False（常规公共主机分配）：禁止分配任何个人主机，且写回循环一律跳过 is_personal_host(rh)，撤权时同步清理该机本机 member_weights 中的对应账号；
    - removing=True（users.remove 删号清理）：清空 name 在所有主机（含他人共享个人机）中的 users 项，并同步清理公共固定机本机 member_weights 中的该账号。返回说明。"""
    if not removing:
        from . import users as U
        account = U.account(name)
        if not account:
            raise U.Denied(404, f"没有账号 {name}")
        name = account["name"]
        if account["role"] == "admin":
            raise U.Denied(409, f"{name} 是管理员：本来就能用全部主机")
    p, low = hosts_file(), name.strip().lower()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    bl = _blocks(lines, "[[hosts]]")
    known = {b for _, _, b in bl if b}
    bad = sorted(set(hosts) - known)
    if bad:
        raise ConfigError(f"主机清单里没有 {'、'.join(bad)}")
    raw = {str(h.get("id")): h for h in (_read_toml(p).get("hosts") or [])} if p.exists() else {}
    for hid in raw.keys() - known:
        if _remove_account_refs(raw[hid], "users", low):
            raise ConfigError(f"无法定位主机 {hid}，请改写成 [[hosts]] 段后再修改授权")
    local = sorted(hid for hid in hosts if not share_host(raw.get(hid)))
    if local:
        raise ConfigError(f"看板本机不能开给普通用户：{'、'.join(local)}")
    if not removing:
        priv = sorted(hid for hid in hosts if is_personal_host(raw.get(hid)))
        if priv:
            raise ConfigError(f"个人私有主机不能经账号主机分配修改（由机主独立管理共享）：{'、'.join(priv)}")
    add, rm, mw_rm = [], [], []
    for s, end, bid in reversed(bl):
        if not bid:
            continue
        rh = raw.get(bid, {})
        if not removing and (is_personal_host(rh) or (keep_standalone and is_public_standalone(rh))):
            continue
        cur = rh["users"] if isinstance(rh.get("users"), list) else []
        if not removing and "*" in (str(x).strip() for x in cur):
            continue
        updates = _remove_account_refs(rh, "users", low)
        if bid in hosts:
            if "users" in updates:
                continue
            updates = {"users": [*cur, name]}
            add.append(bid)
        elif "users" in updates:
            rm.append(bid)
        elif not removing:
            continue
        if "member_weights" in updates:
            mw_rm.append(bid)
        if not updates:
            continue
        updates = _sharing_update(rh, updates)
        body = lines[s + 1:end]
        if "member_weights" in updates:
            body = _strip_host_subtable(body, "member_weights")
        lines = lines[:s + 1] + _set_keys(body, updates, p) + lines[end:]
    if not add and not rm and not mw_rm:
        return f"{name} 能用的主机没有变"
    what = "；".join(x for x in (
        f"能用 {'、'.join(sorted(add))}" if add else "",
        f"不再能用 {'、'.join(sorted(rm))}" if rm else "",
        f"移除主机权重 {'、'.join(sorted(mw_rm))}" if mw_rm and not rm else "",
    ) if x)
    _write_checked(p, "".join(lines), f"{by} 改了 {name} 能用的主机：{what}",
                   check=(lambda text: _check_removed(text, "hosts", low)) if removing else None)
    return f"{name} {what}"


def _find_pool_block(lines: list[str], pid: str) -> list[tuple[int, int, str | None]]:
    """在 hosts.toml 各行中定位 [pools.<pid>]（兼容引号写法）块。"""
    return _blocks(lines, f"[pools.{pid}]")


def _strip_subtable(block: list[str], path: tuple[str, ...]) -> list[str]:
    """移除指定子表，避免与改写后的顶层内联表冲突。"""
    out: list[str] = []
    skip = False
    for ln in block:
        if ln.lstrip().startswith("["):
            skip = _table_path(ln) == path
            if skip:
                while out and not out[-1].strip():
                    out.pop()
        if not skip:
            out.append(ln)
    return out


def _strip_pool_subtable(block: list[str], pid: str, sub: str) -> list[str]:
    return _strip_subtable(block, ("pools", pid, sub))


def _strip_host_subtable(block: list[str], sub: str) -> list[str]:
    return _strip_subtable(block, ("hosts", sub))


@_hosts_edit
def remove_pool_member(name: str, by: str) -> list[str]:
    """删除账号时同步移除主机清单 [pools.*].members 与 [pools.*].member_weights 里显式列出的该账号（#212/#455，users.remove 调）：
    不触碰 "*" 通配项；无改动时不写文件。返回改动过的共有池 id 列表。"""
    p, low = hosts_file(), name.strip().lower()
    if not low or not p.exists():
        return []
    raw_pools = _read_toml(p).get("pools")
    if not isinstance(raw_pools, dict) or not raw_pools:
        return []
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    targets: list[tuple[int, int, str, dict]] = []
    for pid, cfg in raw_pools.items():
        if not isinstance(cfg, dict):
            continue
        updates = _remove_account_refs(cfg, "members", low)
        if not updates:
            continue
        bl = _find_pool_block(lines, str(pid))
        if not bl:
            raise ConfigError(f"无法定位算力池 {pid}，请改写成 [pools.{pid}] 段后再删账号")
        s, end, _ = bl[0]
        targets.append((s, end, str(pid), updates))
    if not targets:
        return []
    rm: list[str] = []
    for s, end, pid, updates in sorted(targets, key=lambda x: -x[0]):
        body = lines[s + 1:end]
        if "member_weights" in updates:
            body = _strip_pool_subtable(body, pid, "member_weights")
        lines = lines[:s + 1] + _set_keys(body, updates, p) + lines[end:]
        rm.append(pid)
    rm.sort()
    _write_checked(p, "".join(lines), f"{by} 删账号 {name} 时移除共有池成员与权重：{'、'.join(rm)}",
                   check=lambda text: _check_removed(text, "pools", low))
    return rm


HOST_RE = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9.\-]+)(?::(\d{1,5}))?")    # Host 头与 [server] 里的“主机[:端口]”：名字或 IP（IPv6 带方括号），可带端口


def host_pair(h: str, dport: int) -> tuple[str, int] | None:
    """Host 头或 [server] 里写的“主机[:端口]” → (主机, 端口)：不分大小写，没写端口的按 dport（浏览器访问缺省端口时不带）；写法不对为 None。"""
    m = HOST_RE.fullmatch((h or "").strip().lower())
    return (m[1].strip("[]"), int(m[2] or dport)) if m else None


CLIENT_HEADER = "X-Labmon-Client"
COMMIT_HEADER = "X-Labmon-Commit"
SKILL_CHANGED_HEADER = "X-Labmon-Skill-Changed"
UI_VERSION_HEADER = "X-Labmon-UI-Version"
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SERVER_KEYS = ("lan_bind", "tls_cert", "tls_key", "lan_hosts", "public_hosts", "public_url", "ca_cert", "min_client_commit", "ephemeral_urls")
_PUBLIC_URL_PATH_RE = re.compile(r"(?:/[a-zA-Z0-9_.~/-]*)?")


def _check_public_url(hf: Path, raw: object) -> str | None:
    """校验 [server].public_url（#852）：可选完整公网入口 https:// URL（允许反向代理子路径前缀），
    禁止空白、控制字符、逗号、凭据、query/fragment、非安全路径字符与 ./.. 路径段，规范去除尾斜杠。"""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise ConfigError(f"{hf} 的 [server] public_url 要写成非空 \"https://...\" 字符串，写的是 {raw!r}")
    if any(ord(c) < 0x20 or ord(c) == 0x7f or c.isspace() for c in raw) or "," in raw:
        raise ConfigError(f"{hf} 的 [server] public_url 不能含空白、控制字符或逗号：{raw!r}")
    if not raw.startswith("https://"):
        raise ConfigError(f"{hf} 的 [server] public_url 只接受 https:// 入口：{raw!r}")
    try:
        u = urlsplit(raw)
        port = u.port
    except ValueError:
        raise ConfigError(f"{hf} 的 [server] public_url 不是合法的 https:// URL：{raw!r}") from None
    hp = host_pair(u.netloc, 443)
    if (
        "?" in raw or "#" in raw
        or u.username is not None or u.password is not None
        or u.query or u.fragment
        or not u.hostname or hp is None or not (1 <= hp[1] <= 65535)
        or (port is not None and port == 0)
        or not _PUBLIC_URL_PATH_RE.fullmatch(u.path)
        or bool({".", ".."} & set(u.path.split("/")))
    ):
        raise ConfigError(f"{hf} 的 [server] public_url 须为不含凭据与查询串的合法 https:// URL（可带子路径前缀）：{raw!r}")
    return raw.rstrip("/")


def _check_ephemeral_urls(hf: Path, raw: object) -> list[str]:
    """校验 [server].ephemeral_urls（#435）：可选字符串列表，每项须为合法 https:// URL（拒绝凭据、query/fragment、控制字符、空白与逗号），去尾斜杠并保序去重。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{hf} 的 [server] ephemeral_urls 要写成 [\"https://...\"] 字符串列表，写的是 {raw!r}")
    out: list[str] = []
    for x in raw:
        if not isinstance(x, str) or not x:
            raise ConfigError(f"{hf} 的 [server] ephemeral_urls 每项都要是非空 https:// URL，写的是 {x!r}")
        if any(ord(c) < 0x20 or ord(c) == 0x7f or c.isspace() for c in x) or "," in x:
            raise ConfigError(f"{hf} 的 [server] ephemeral_urls 不能含空白、控制字符或逗号：{x!r}")
        if not x.startswith("https://"):
            raise ConfigError(f"{hf} 的 [server] ephemeral_urls 只接受 https:// 入口：{x!r}")
        u = urlsplit(x)
        hp = host_pair(u.netloc, 443)
        if "?" in x or "#" in x or u.username is not None or u.password is not None or u.query or u.fragment or hp is None or not (1 <= hp[1] <= 65535):
            raise ConfigError(f"{hf} 的 [server] ephemeral_urls 须为不含凭据与查询串的合法 https:// URL：{x!r}")
        out.append(x.rstrip("/"))
    return list(dict.fromkeys(out))


def server() -> dict:
    """看板服务的两个入口（主机清单的 [server]，#165）：内网入口绑哪（lan_bind，缺省 127.0.0.1）、它的 HTTPS 证书（tls_cert、tls_key，PEM；相对路径按主机清单所在目录）、
    两个入口各另认哪些 Host（lan_hosts、public_hosts：浏览器地址栏里的“主机[:端口]”，公网入口的是反代传进来的）；
    public_url：可选的完整公网访问基地址（https://...，可含反向代理子路径前缀，#852），用于生成公网双入口链接与安装命令（与 Host 白名单 public_hosts 职责分离）；
    ca_cert：签这些证书的小 CA 的公钥证书（不是私钥），看板发客户端时随包附上（#167，dist.py），没写不附。没有这一段时与以前一样：只绑本机、明文、只认 127.0.0.1 与 localhost。
    写错抛 ConfigError：不认识的键（拼错的安全设置不能悄悄不生效）、证书只给了一半、内网入口绑到非本机地址却没配证书（口令不在内网上明文传）。
    min_client_commit：可选的最低客户端提交号（启动时再核对提交历史，#199）。
    ephemeral_urls：可选的海外推模式边缘入口 https:// URL 列表（#435），经 GET /api/me 下发供 labmon url 自动拼接 Colab LABMON_URL。
    端口不在这里：只在命令行（--port、--public-port），由 labmon service 写进托管配置。入口设置在启动时读取，改了要重启服务；安装下载每次请求都读取 ca_cert。"""
    hf = hosts_file()
    d = (_read_toml(hf).get("server") or {}) if hf.exists() else {}
    if not isinstance(d, dict):
        raise ConfigError(f"{hf} 的 [server] 要是一节")
    bad = sorted(set(d) - set(SERVER_KEYS))
    if bad:
        raise ConfigError(f"{hf} 的 [server] 不认识 {'、'.join(bad)}（能写的：{'、'.join(SERVER_KEYS)}）")
    out = {"lan_bind": str(d.get("lan_bind") or "127.0.0.1").strip(), "tls_cert": None, "tls_key": None, "ca_cert": None}
    minimum = d.get("min_client_commit")
    if minimum is not None and (not isinstance(minimum, str) or not COMMIT_RE.fullmatch(minimum)):
        raise ConfigError(f"{hf} 的 [server] min_client_commit 要写完整的 40 位小写提交号")
    out["min_client_commit"] = minimum
    out["public_url"] = _check_public_url(hf, d.get("public_url"))
    out["ephemeral_urls"] = _check_ephemeral_urls(hf, d.get("ephemeral_urls"))
    for k in ("tls_cert", "tls_key", "ca_cert"):
        if d.get(k):
            out[k] = _expand(str(d[k]), hf.parent)
    if bool(out["tls_cert"]) != bool(out["tls_key"]):
        raise ConfigError(f"{hf} 的 [server] tls_cert 与 tls_key 要一起写")
    for k in ("lan_hosts", "public_hosts"):
        v = d.get(k) or []
        if not isinstance(v, list) or not all(isinstance(x, str) and host_pair(x, 443) for x in v):
            raise ConfigError(f"{hf} 的 [server] {k} 要写成 [\"主机\", \"主机:端口\"]（浏览器地址栏里的主机与端口），写的是 {v!r}")
        out[k] = [x.strip().lower() for x in v]
    try:
        ipaddress.IPv4Address(out["lan_bind"])
    except ValueError:
        raise ConfigError(f"{hf} 的 [server] lan_bind 要写一个 IPv4 地址（本机网卡的，或 0.0.0.0 绑所有网卡），写的是 {out['lan_bind']!r}") from None
    if not _loopback(out["lan_bind"]) and not out["tls_cert"]:
        raise ConfigError(f"{hf} 的 [server] lan_bind = {out['lan_bind']!r} 不是本机地址：要配 tls_cert、tls_key（内网上不明文传口令与会话）")
    return out


def lan_url(port: int, conf: dict | None = None) -> tuple[str, "ssl.SSLContext | None"]:
    """本机命令行与脚本（tools/deploy.py）怎么连内网入口（#165）：(根地址, TLS 上下文或 None)。绑 0.0.0.0 时经 127.0.0.1，否则经绑的地址；
    有证书时只信任 [server] 的 tls_cert 这一张（钉住证书，不看主机名：经 127.0.0.1 连时证书上没有这个名字）。"""
    conf = server() if conf is None else conf
    addr = "127.0.0.1" if conf["lan_bind"] == "0.0.0.0" else conf["lan_bind"]
    if not conf["tls_cert"]:
        return f"http://{addr}:{port}", None
    return f"https://{addr}:{port}", pinned(conf["tls_cert"])


def pinned(cert: str) -> ssl.SSLContext:
    """只信任 cert 这一张证书的 TLS 上下文（钉住证书，不看主机名）：本机连内网入口（lan_url）与部署脚本远端模式连常驻机（deploy.toml 的 ca）共用。"""
    ctx = ssl.create_default_context(cafile=cert)
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    ctx.check_hostname = False
    return ctx


def _loopback(addr: str) -> bool:
    return ipaddress.IPv4Address(addr).is_loopback


def _sched_config() -> dict:
    hf = hosts_file()
    return (_read_toml(hf).get("sched") or {}) if hf.exists() else {}


def _active_ovr(d: dict, kind: str, now: float) -> dict:
    return {p: u for p, u in _sched_ovr(d, kind) if u is not False and (u is None or u > now)}


@dataclass(frozen=True)
class ProjectPauses:
    """一次选单只读一次配置。单池暂停不下发给普通主机。"""

    global_projects: dict[str, float | None]
    pools: dict[tuple[str, str], float | None]

    def reason(self, pool: str, project: str) -> str | None:
        if project in self.global_projects:
            return "项目已暂停"
        if (pool, project) in self.pools:
            return "项目在本池已暂停"
        return None


def project_pauses(t: float | None = None) -> ProjectPauses:
    d = _sched_config()
    now = util.now() if t is None else t
    local = {_pool_pause_target(k): u for k, u in _active_ovr(d, "colab_pause", now).items()}
    return ProjectPauses(_active_ovr(d, "pause", now), local)


def _pool_pause_target(key: str) -> tuple[str, str]:
    pool, _, project = key.rpartition(":")
    return pool, project


def pool_pause_key(pool: str, project: str) -> str:
    return f"{pool}:{project}"


def sched(t: float | None = None) -> dict:
    """调度设置：用户级主机清单的 [sched]（不放项目的 monitor.toml：项目不能自己给自己提优先级）。看板原样写给各主机的 worker（sched.json），
    缺省值在 worker：half_life_h（项目之间比的 GPU 用量的半衰期，小时）、wait_cap_min（卡在资源上等这么久就不再被越过，只许回填）、
    [sched.weight] 各项目的权重（不写为 1）。不是正数的值不下发。
    [sched.pause]、[sched.focus] 是项目级的暂停与优先（所有主机，含之后加入的，#96）：一个项目一行，值是到期时刻（labmon 写的带年份）或 true（无期限），
    下发成 {项目: 到期 epoch 秒 | None}；已到期的（t 缺省现在）与认不出的不下发。
    [sched.target_pause] 按池入口或主机 ID 索引，由 overview._worker_pauses 选出每台的有效规则。"""
    d = _sched_config()
    ok = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    w = {str(k): v for k, v in (d.get("weight") or {}).items() if ok(v)}
    out = {**{k: d[k] for k in ("half_life_h", "wait_cap_min") if ok(d.get(k))}, **({"weight": w} if w else {})}
    now = time.time() if t is None else t
    rules = {r["target"]: r for r in _target_pauses(d) if r["until"] is None or r["until"] > now}
    if rules:
        out["target_pause"] = rules
    for kind in SCHED_OVR:
        o = _active_ovr(d, kind, now)
        if o:
            out[kind] = o
    return out


SCHED_OVR = {"pause": "暂停", "focus": "优先"}      # 项目级的临时指令：记在主机清单 [sched.<kind>]，所有主机生效


def _sched_ovr(d: dict, kind: str) -> list[tuple[str, float | None | bool]]:
    """[sched] 里 [sched.<kind>] 各行：(项目, 到期 epoch 秒；true 为 None；认不出的为 False)。"""
    v = d.get(kind)
    return [(str(p), None if u is True else parse_time(u) or False) for p, u in (v.items() if isinstance(v, dict) else [])]


def _sched_rows(lines: list[str], sec: str, key: str, val: object) -> list[str] | None:
    """主机清单 [sched.<sec>] 里 key 这一行改成 val（None 删掉；没有这一段就加在文件末尾）后的各行；没变返回 None。"""
    b = _blocks(lines, f"[sched.{sec}]")
    if not b and any(re.match(r"\s*%s\s*=" % sec, l) for s, end, _ in _blocks(lines, "[sched]") for l in lines[s + 1:end]):
        raise ConfigError(f"{hosts_file()} 里 [sched] 的 {sec} 写成了内联表，改成 [sched.{sec}] 段（每个项目一行）再在页面上改")
    if b:
        s, end, _ = b[0]
        block = _set_keys(lines[s + 1:end], {key: val})
        return None if block == lines[s + 1:end] else lines[:s + 1] + block + lines[end:]
    if val is None:
        return None
    v = _set_keys([], {key: val})[0]
    return ("".join(lines) + ("\n" if lines and not lines[-1].endswith("\n") else "") + f"\n[sched.{sec}]\n{v}").splitlines(keepends=True)


def _target_by_key(target: str) -> str:
    """目标与项目可能同名，避免项目恢复误删管理员记录。"""
    return "target:" + target


def _drop_target_pause(lines: list[str], target: str) -> list[str]:
    """随目标一起删除，避免下次同名建池或加机继承过时的限制。"""
    if _blocks(lines, "[sched.target_pause]"):
        for sec, key in (("target_pause", target), ("pause_by", _target_by_key(target))):
            updated = _sched_rows(lines, sec, _toml_key(key), None)
            if updated is not None:
                lines = updated
    return lines


def _sched_set(sec: str, project: str, val: object, why: str, ev: dict | None = None, also: dict | None = None) -> bool:
    """改主机清单 [sched.<sec>] 里这个项目的一行（val 为 None 删掉；没有这一段就加在文件末尾）。权重、项目级暂停与优先共用。
    also：同一次写入里一起改的别的段 {段: 值}（暂停是谁下的 [sched.pause_by]，#16）。
    sec 那行改了返回 True；要删的本来就没有返回 False（also 的行变了照样写）。ev：记录里替换的字段（暂停、优先记成 override 种类，时间线据此画区间）。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    main, cur = False, lines
    for i, (s, v) in enumerate([(sec, val), *(also or {}).items()]):
        key = _target_by_key(project) if sec == "target_pause" and s == "pause_by" else project
        new = _sched_rows(cur, s, _toml_key(key), v)
        if new is not None:
            cur, main = new, main or i == 0
    if cur is not lines:
        _write_checked(p, "".join(cur), why, ev and {"host": None, "hosts": None, **ev})    # 项目级的指令不属于哪台（改动的行挨着哪台的块不算）
    return main


def _norm_weight_val(w: object, what: str = "权重", *, keep_one: bool = False) -> int | float | None:
    """校验并规整调度权重（set_weight 与 check_member_weights 共用唯一实现，#455）：
    允许 (0, 1000] 的有限正数；等于 1 默认返回 None，keep_one 保留显式值，其余整数去小数点、小数保留 3 位。"""
    if w is None:
        return None
    if not (isinstance(w, (int, float)) and not isinstance(w, bool) and 0 < w <= 1000 and math.isfinite(w)):
        raise ConfigError(f"{what}要写 0 到 1000 之间的正数")
    fw = round(float(w), 3)
    if fw == 0:
        raise ConfigError(f"{what}保留三位小数后须大于 0")
    if fw == 1 and not keep_one:
        return None
    return int(fw) if fw.is_integer() else fw


def check_member_weights(raw: object, where: str, *, preserve_ones: bool = False, pool: dict | None = None, users_map: dict | None = None) -> dict[str, int | float]:
    """校验并归一化共有算力池的 member_weights = { user = weight }（pools 与 save_pool 共用唯一实现，#455）：
    - None 返回 {}；否则须为映射，键为非空、非 "*" 的账号名（转小写，拒绝大小写重名）；
    - 值经 _norm_weight_val 校验（0 < w <= 1000），仅共有池管理员保留显式 1。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} 的 member_weights 要写成 {{ 账号名 = 正数权重 }} 映射")
    out: dict[str, int | float] = {}
    admins = _pool_admins(pool, users_map)
    seen: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise ConfigError(f"{where} 的 member_weights 账号名不能为空")
        raw_k = k.strip()
        low = raw_k.lower()
        if low == "*":
            raise ConfigError(f"{where} 的 member_weights 不能使用通配符 \"*\"")
        if low in seen:
            raise ConfigError(f"{where} 的 member_weights 账号名重复：{seen[low]} 与 {raw_k}")
        seen[low] = raw_k
        nv = _norm_weight_val(v, f"{where} 中 {raw_k} 的权重", keep_one=low in admins)
        if nv is not None:
            out[low] = nv
    if preserve_ones and pool:
        # 旧编辑器省略所有 ×1。升级后可删，显式 null 仍表示移除。
        for user, value in (pool.get("member_weights") or {}).items():
            if user.lower() in admins and user.lower() not in seen and value == 1:
                out[user.lower()] = 1
    return out


@_hosts_edit
def set_weight(project: str, w: float | None) -> str:
    """页面上改项目的调度权重：只改 [sched.weight] 里这一行；w 为 None 或 1 删掉这一行（没写的就是 1）。
    改完看板下一轮采集写进各主机的 sched.json，worker 再下一轮生效。返回说明。"""
    w = _norm_weight_val(w, "权重")
    msg = f"把 {project} 的调度权重改成 {w or 1}"
    if not _sched_set("weight", project, w, msg):
        return f"{project} 的权重本来就是 1"
    return msg + "：worker 约 1 分钟内生效"


def sched_ovr_text(kind: str, project: str, until: float | None) -> str:
    """项目级暂停、优先的一句话（记录、命令行与页面的回执）：暂停 X，到 MM-DD HH:MM / 无期限。"""
    return f"{SCHED_OVR[kind]} {project}，" + (f"到 {fmt_time(until)}" if until else "无期限")


def pause_by(d: dict | None = None) -> dict[str, str]:
    """项目级暂停是谁下的（#16）：主机清单 [sched.pause_by]，{项目: 账号名}；看板随 [sched.pause] 一起写、一起删，worker 不读。
    没有这一行的暂停（手写的、#16 之前下的）当管理员下的：普通用户撤不掉（users.need_pause）。"""
    if d is None:
        d = _sched_config()
    v = d.get("pause_by")
    return {str(p): str(b) for p, b in v.items() if isinstance(b, str)} if isinstance(v, dict) else {}


def _sched_until(kind: str, until: float | None) -> float | None:
    """暂停落盘精确到秒，向上取整，避免提前恢复付费抢卡。"""
    check_future(until)
    return math.ceil(until) if kind == "pause" and until is not None else until


@_hosts_edit
def set_sched_ovr(kind: str, project: str, on: bool, until: float | None = None, by: str | None = None,
                  *, host: str | None = None) -> str:
    """项目级的暂停（kind pause）、优先（focus）：加（on，until 为到期，None 无期限；已经过去的拒绝）或撤，写主机清单 [sched.<kind>] 里这一行。
    暂停另在同一次写入里记 by（谁下的，[sched.pause_by]；撤的时候一起删，#16）。
    全局指令随 sched.json 写给各在用主机。host 仅接收已核权的 Colab 池，单池暂停由看板直接执行。"""
    if kind not in SCHED_OVR or (host and kind != "pause"):
        raise ConfigError(f"不认识的项目级指令 {kind}")
    who = {"pause_by": by if on else None} if kind == "pause" else None
    sec, key = ("colab_pause", pool_pause_key(host, project)) if host else (kind, project)
    scope = host or "所有主机"
    event: dict[str, Any] = {"kind": "override", "act": "add" if on else "rm", "okind": kind, "target": project, "host": host}
    if on:
        until = _sched_until(kind, until)
        what = sched_ovr_text(kind, project, until)
        event["until"] = round(until) if until else None
        _sched_set(sec, key, fmt_time(until, year=True, sec=kind == "pause") if until else True, f"临时指令：{what}（{scope}）", event, who)
        return f"{what}（{host}）" if host else f"{what}：所有主机（含之后加入的）约 1 分钟内生效"
    if not _sched_set(sec, key, None, f"撤销临时指令：{SCHED_OVR[kind]} {project}（{scope}）", event, who):
        return f"{project} 本来就没有{SCHED_OVR[kind]}（{scope}的）"
    return f"撤销 {project} 的{SCHED_OVR[kind]}：" + (host or "所有主机约 1 分钟内生效")


def _target_pauses(d: dict) -> list[dict]:
    """目标以池入口或主机 id 为键，作用域由键确定，保留秒级截止。"""
    by = pause_by(d)
    return [{"scope": "pool" if is_pool_id(k) else "host", "target": k, "until": v.get("until"),
             "reason": v.get("reason", ""), "by": by.get(_target_by_key(k)), "allow_projects": v.get("allow_projects", [])}
            for k, v in (d.get("target_pause") or {}).items()]


@_hosts_edit
def set_target_pause(target: str, act: str, *, until: float | None = None, by: str | None = None,
                     allow_projects: list[str] | None = None, reason: str = "") -> str:
    """沿用临时指令原子写与到期清理。审计记录不收录名单与自由文本。"""
    value = None
    if act == "add":
        if until is not None:
            try:
                datetime.datetime.fromtimestamp(until)
            except (OverflowError, OSError, ValueError) as exc:
                raise ConfigError("到期时间要用有效的 Unix 秒") from exc
        check_future(until)
        value = {"allow_projects": sorted(set(allow_projects or [])), "reason": reason, "until": until}
    what = {"add": "暂停放行", "rm": "恢复放行", "expire": "暂停放行到期"}[act] + " " + target
    if until:
        what += "，到 " + fmt_time(until)
    ev = {"kind": "override", "act": act, "okind": "target_pause", "target": target, "until": until, "detail": ""}
    _sched_set("target_pause", target, value, what, ev, {"pause_by": by if value else None})
    return what


@_hosts_edit
def expire_sched(t: float | None = None) -> list[str]:
    """删掉主机清单里已到期的目标暂停、项目暂停与优先，各记一条到期记录；看板每轮采集调一次。
    worker 自己也跳过过期的（看板没开时照样到期），这里只是清掉那行、记一笔。认不出的手写值不动（sched 不下发）。返回删了的说明。"""
    t = time.time() if t is None else t
    d = _sched_config()
    out = []
    for r in _target_pauses(d):
        if r["until"] is not None and r["until"] <= t:
            out.append(set_target_pause(r["target"], "expire", until=r["until"]))
    for sec in (*SCHED_OVR, "colab_pause"):
        kind = "pause" if sec == "colab_pause" else sec
        for key, u in _sched_ovr(d, sec):
            if u and u <= t:
                host, p = _pool_pause_target(key) if sec == "colab_pause" else (None, key)
                what = f"{SCHED_OVR[kind]} {p}，到 {fmt_time(u)}"
                _sched_set(sec, key, None, f"临时指令到期：{what}（{host or '所有主机'}）",
                           {"kind": "override", "act": "expire", "okind": kind, "target": p, "host": host, "until": round(u)},
                           {"pause_by": None} if kind == "pause" else None)
                out.append(what)
    return out


def _guest_tpl(hosts: list[dict]) -> dict:
    """借来的主机与算力池照抄哪台自用主机（同一套镜像与共享盘）：跳过独立主机，取第一台在用、不是换来借的；都不在用取第一台非独立主机；没有为 {}。hosts：[[hosts]] 各块。"""
    cand = [h for h in hosts if not is_standalone(h)]
    return next((h for h in cand if not h.get("returned") and not h.get("borrow")), cand[0] if cand else {})


POOL_KEYS = ("share_group", "fair_epoch", "owner", "label", "hosts", "members", "exclusive", "user_root_prefix", "member_weights", "auto_renew", "admin_priority", "max_job_min")
POOL_RESERVED_IDS = frozenset({"new", "edit", "options", "save", "remove", DOMAIN})   # DOMAIN：域的认领来源 id 与池 id 同一个命名空间（#671 B4）


def _pool_admins(pool: dict | None, users_map: dict | None) -> set[str]:
    from .users import _admins, _read
    if pool is None or pool.get("owner"):
        return set()
    return {u.lower() for u in _admins(_read() if users_map is None else {"users": users_map})}


def normalize_share_group(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError("share_group 要写字符串或留空")
    group = value.strip().lower()
    if group and not POOL_ID_RE.fullmatch(group):
        raise ConfigError("互通组名须字母开头，仅含字母、数字、_ 或 -，最多 32 位")
    return group or None


def pool_share_scope(pid: str, pool_map: Mapping) -> list[str]:
    """只从已校验的同盘共有池配置派生记账范围，不参与清单授权。"""
    group = pool_map[pid].get("share_group")
    return sorted(p for p, cfg in pool_map.items() if cfg.get("share_group") == group) if group else [pid]


def _check_pools_toml(text: str) -> dict:
    """整份主机清单与共有算力池校验（save_pool / remove_pool 共用）：先过 _check_hosts_toml，再过 pools() 唯一强校验。"""
    d = _check_hosts_toml(text)
    pools(d)
    return d


def _last_pool_end(lines: list[str]) -> int:
    """找到 hosts.toml 中最后一个 [pools.*] 块的结束行；没有时返回文件末尾。"""
    ends = [end for line in lines if line.lstrip().startswith("[") and _table_path(line)[:1] == ("pools",)
            for _, end, _ in _blocks(lines, line.strip())]
    return max(ends, default=len(lines))


def weight_users(members: list[str] | dict, *, users_map: dict | None = None) -> set[str]:
    """主机传授权名单，算力池传完整配置，以便区分池主和实验室管理员。"""
    from .users import _read, effective_members, pool_members
    accounts = _read()["users"] if users_map is None else users_map
    if isinstance(members, dict):
        if members.get("owner"):
            return set(pool_members(members, accounts))
        members = members.get("members") or []
    return set(effective_members(members, accounts)) | {k.lower() for k, u in accounts.items() if u.get("role") == "admin"}


def normalize_max_job_min(value: object, owner: object = None) -> int | None:
    if value is None or (type(value) is int and value == 0):
        return None
    if owner:
        raise ConfigError("个人池不支持单格任务时长上限")
    if not (limit := active_limit(value)):
        raise ConfigError("max_job_min 要填安全范围内的正整数分钟")
    return limit


def priority_admins(cfg: dict, accounts: dict) -> set[str]:
    """共有池中享有非抢占优先的账号，沿用账号库原名。"""
    from .users import _admins
    return set(_admins({"users": accounts})) if cfg.get("admin_priority") and not cfg.get("owner") else set()


def effective_weights(members: list[str] | dict, weights: dict, *, users_map: dict | None = None,
                      keep_unknown: bool = False) -> dict[str, int | float]:
    """权重本身不授权。仅在未提交权重、随名单更新旧配置时保留未知账号。"""
    from .users import _read
    accounts = _read()["users"] if users_map is None else users_map
    allowed = weight_users(members, users_map=accounts)
    if isinstance(members, dict):
        allowed.difference_update(k.lower() for k in priority_admins(members, accounts))
    if keep_unknown:
        allowed.update(weights.keys() - {k.lower() for k in accounts})
    return {k.strip().lower(): v for k, v in weights.items() if k.strip().lower() in allowed}


@_hosts_edit
def save_pool(pid: str, *, label: str | None = None, hosts: list[str], members: list[str] | None = None,
              exclusive: bool = True, user_root_prefix: object = _UNSET, member_weights: object = _UNSET, auto_renew: object = _UNSET,
              admin_priority: object = _UNSET, share_group: object = _UNSET, max_job_min: object = _UNSET, create: bool = False, by: str = "看板", snap: dict | None = None) -> dict:
    """管理员新建或编辑共有型算力池 [pools.<id>]（#240/#330/#455，唯一落盘入口）：
    走 HOSTS_LOCK 原子改写 hosts.toml，复用 pools() 同套强校验（合法 id、非保留名、同 worker_home、
    单机单池互斥、禁独立机/借用机/本机入池、可选 user_root_prefix 路径校验、可选 member_weights 校验与归一化）并校验显式成员账号存在；
    编辑已有池且仍有未完成清单时禁止切换到另一共享域。返回 {"pool", "changed", "msg"}。"""
    from .users import _read, resolve_accounts
    pid = str(pid or "").strip()
    if not POOL_ID_RE.fullmatch(pid):
        raise ConfigError("算力池 ID 不合法：须字母开头，仅含字母、数字、_ 或 -，最多 32 位")
    if pid.lower() in POOL_RESERVED_IDS:
        raise ConfigError(f"算力池 ID 不能使用保留名 {pid}")
    if label is not None:
        if not isinstance(label, str):
            raise ConfigError("算力池显示名称要是字符串")
        label = label.strip() or None
        if label and len(label) > LABEL_MAX:
            raise ConfigError(f"算力池显示名称最多 {LABEL_MAX} 个字")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(x, str) and x.strip() for x in hosts):
        raise ConfigError("至少选择一台常驻集群主机加入算力池")
    norm_hosts = list(dict.fromkeys(x.strip() for x in hosts))
    raw_members = [] if members is None else members
    if not isinstance(raw_members, list) or not all(isinstance(x, str) and x.strip() for x in raw_members):
        raise ConfigError("池成员要写成账号名列表（或 \"*\"）")
    accounts = _read()["users"]
    valid, missing = resolve_accounts(raw_members, users_map=accounts, allow_all=True)
    if missing:
        raise ConfigError(f"池成员账号不存在：{'、'.join(missing)}（请先在「人员与账号」开通账号）")
    norm_members = [k.lower() for k in valid]
    if not isinstance(exclusive, bool):
        raise ConfigError("提交模式 exclusive 要是布尔值")
    norm_ar = _UNSET
    if auto_renew is not _UNSET:
        if auto_renew is None or isinstance(auto_renew, bool):
            norm_ar = auto_renew
        else:
            raise ConfigError("算力池优雅自动续租 auto_renew 要是布尔值（true/false）或留空跟随全局")
    norm_urp = _UNSET
    if user_root_prefix is not _UNSET:
        if user_root_prefix is None:
            norm_urp = None
        elif isinstance(user_root_prefix, str):
            norm_urp = user_root_prefix.strip() or None
        else:
            raise ConfigError("成员项目目录围栏 user_root_prefix 要是字符串")
    p = hosts_file()
    raw = _read_toml(p) if p.exists() else {}
    raw_pools = raw.get("pools")
    if raw_pools is not None and not isinstance(raw_pools, dict):
        raise ConfigError(f"{p} 的 [pools] 要写成 [pools.<id>] 表")
    existing = raw_pools or {}
    if create and pid in existing:
        raise ConfigError(f"算力池 {pid} 已存在")
    if not create and pid not in existing:
        raise ConfigError(f"找不到算力池 {pid}")
    pool_cfg = {**(existing.get(pid) or {}), "members": norm_members}
    if admin_priority is not _UNSET:
        if not isinstance(admin_priority, bool):
            raise ConfigError("管理员非抢占优先 admin_priority 要是布尔值")
        pool_cfg["admin_priority"] = admin_priority
    norm_mw = _UNSET
    if member_weights is not _UNSET:
        checked_mw = check_member_weights(member_weights, f"算力池 {pid}", pool=pool_cfg, users_map=accounts,
                                          preserve_ones=share_group is _UNSET)
        norm_mw = effective_weights(pool_cfg, checked_mw, users_map=accounts) or None
    elif not create:
        prev_mw_raw = (existing.get(pid) or {}).get("member_weights")
        if isinstance(prev_mw_raw, dict) and prev_mw_raw:
            prev_checked = check_member_weights(prev_mw_raw, f"算力池 {pid}", pool=pool_cfg, users_map=accounts)
            pruned = effective_weights(pool_cfg, prev_checked, users_map=accounts, keep_unknown=True)
            if pruned != prev_checked:
                norm_mw = pruned or None
    raw_hosts = raw.get("hosts") or []
    prev_hosts = set((existing.get(pid) or {}).get("hosts") or []) if not create else set()
    returned_ids = {str(h["id"]) for h in raw_hosts if isinstance(h, dict) and h.get("id") and h.get("returned")}
    bad_ret = [hid for hid in norm_hosts if hid in returned_ids and hid not in prev_hosts]
    if bad_ret:
        raise ConfigError(f"主机 {'、'.join(bad_ret)} 已归还，不能加入共有算力池")
    old_text = p.read_text(encoding="utf-8") if p.exists() else ""
    lines = old_text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    kv: dict = {"label": label, "hosts": norm_hosts, "members": norm_members, "exclusive": exclusive}
    if create:
        kv["fair_epoch"] = str(time.time_ns())
    if share_group is not _UNSET:
        kv["share_group"] = normalize_share_group(share_group)
    if max_job_min is not _UNSET:
        kv["max_job_min"] = normalize_max_job_min(max_job_min, pool_cfg.get("owner"))
    if admin_priority is not _UNSET or pool_cfg.get("admin_priority") is False:
        kv["admin_priority"] = pool_cfg.get("admin_priority") or None
    if norm_urp is not _UNSET:
        kv["user_root_prefix"] = norm_urp
    if norm_mw is not _UNSET:
        kv["member_weights"] = norm_mw
    if norm_ar is not _UNSET:
        kv["auto_renew"] = norm_ar
    if create:
        if any(re.match(r"\s*%s\s*=" % re.escape(pid), l) for s, end, _ in _blocks(lines, "[pools]") for l in lines[s + 1:end]):
            raise ConfigError(f"{p} 里 [pools] 已含 {pid} 内联定义，请先清理或改写成 [pools.{pid}] 段")
        at = _last_pool_end(lines)
        block = [f"[pools.{pid}]\n"] + [f"{k} = {_toml_val(v)}\n" for k, v in kv.items() if _toml_val(v) is not None]
        before = ["\n"] if at > 0 and lines[at - 1].strip() else []
        after = ["\n"] if at < len(lines) and lines[at].strip() else []
        new_lines = lines[:at] + before + block + after + lines[at:]
    else:
        bl = _find_pool_block(lines, pid)
        if not bl:
            raise ConfigError(f"{p} 里的算力池 {pid} 写成了内联表，请改写成 [pools.{pid}] 段后再在页面上编辑")
        s, end, _ = bl[0]
        body = lines[s + 1:end]
        if norm_mw is not _UNSET:
            body = _strip_pool_subtable(body, pid, "member_weights")
        new_lines = lines[:s + 1] + _set_keys(body, kv, p) + lines[end:]
    new_text = "".join(new_lines)
    parsed = _check_pools_toml(new_text)
    saved = pools(parsed)[pid]
    old_pool = None
    if not create:
        try:
            old_pm = pools(raw)
        except ConfigError:
            old_pm = {}
        old_pool = old_pm.get(pid)
        if old_pool and old_pool["worker_home"].rstrip("/") != saved["worker_home"].rstrip("/"):
            from .pool import pool_activity
            act = pool_activity(pid, snap=snap, pool_map=old_pm)
            if act["lists"]:
                raise ConfigError(
                    f"算力池 {pid} 仍有 {act['lists']} 条没跑完的清单，不能切换到另一共享域"
                    f"（{old_pool['worker_home']} → {saved['worker_home']}）；请先等清单跑完或撤回后再切换"
                )
    if not create and new_text == old_text:
        return {"pool": saved, "changed": False, "msg": f"算力池「{saved['label']}」（{saved['host_id']}）配置没有变动"}
    p.parent.mkdir(parents=True, exist_ok=True)
    action = "新建" if create else "修改"
    mode_txt = "独占" if exclusive else "开放"
    mem_txt = "全部用户" if norm_members == ["*"] else ("、".join(norm_members) if norm_members else "仅管理员")
    mw_saved = saved.get("member_weights") or {}
    mw_txt = f"，权重：{'、'.join(f'{k}×{v:g}' for k, v in sorted(mw_saved.items()))}" if mw_saved else ""
    why = f"{by} {action}了共有算力池「{saved['label']}」（{saved['host_id']}，{mode_txt}，主机：{'、'.join(norm_hosts)}，成员：{mem_txt}{mw_txt}）"
    cleared = sorted((old_pool["member_weights"].keys() - weight_users(pool_cfg, users_map=accounts))
                     & weight_users(old_pool, users_map=accounts)) if old_pool else []
    cleanup = f"；已同步清理移出成员的独立权重：{'、'.join(cleared)}" if cleared else ""
    _write_checked(p, new_text, why + cleanup, {"host": None, "hosts": None}, check=_check_pools_toml)
    removed_hosts = [h for h in (existing.get(pid) or {}).get("hosts", []) if h not in norm_hosts] if not create else []
    extra = f"；移出的主机 {'、'.join(removed_hosts)} 不再认领本池的行（在跑的照常跑完）" if removed_hosts else ""
    return {"pool": saved, "changed": True, "msg": f"已{action}算力池「{saved['label']}」（{saved['host_id']}）{extra}{cleanup}"}


PoolWeightUpdate = tuple[str, dict[str, int | float]]


@_hosts_edit
def set_pool_member_weight(pid: str, user: str, weight: object, *, by: str = "看板") -> dict:
    """锁内只改本池一个成员，保留其余配置，返回当前有效权重。"""
    from .users import _read
    cfg = pools().get(pid)
    if not cfg:
        raise ConfigError("找不到算力池")
    accounts = _read()["users"]
    user = user.strip().lower()
    priority = {k.lower() for k in priority_admins(cfg, accounts)}
    if user in priority:
        raise ConfigError("该池已开启管理员非抢占优先，无需为管理员设置公平权重")
    if user not in weight_users(cfg, users_map=accounts):
        raise ConfigError("该账号无权使用本池")
    value = _norm_weight_val(weight, keep_one=user in _pool_admins(cfg, accounts))
    weights = {k: v for k, v in cfg["member_weights"].items() if k not in priority}
    if value is None:
        weights.pop(user, None)
    else:
        weights[user] = value
    changed = weights != cfg["member_weights"]
    action = "恢复默认权重 1" if value is None else f"权重调整为 {value:g}"
    msg = f"算力池「{cfg['label']}」成员 {user} " + (action if changed else "权重没有变动")
    if changed:
        p = hosts_file()
        _write_host(p, p.read_text(encoding="utf-8").splitlines(keepends=True), None, f"{by} {msg}", (pid, weights))
    return {"id": pid, "user": user, "weight": value or 1, "changed": changed, "msg": msg,
            "member_weights": effective_weights(cfg, weights, users_map=accounts)}


def _write_host(p: Path, lines: list[str], hid: str | None, why: str, pool_update: PoolWeightUpdate | None) -> Path:
    """在同一份候选文本中合并主机和锚定池修改，全部校验通过后只写一次。"""
    if pool_update is not None:
        pid, weights = pool_update
        blocks = _find_pool_block(lines, pid)
        if not blocks:
            raise ConfigError(f"{p} 里的算力池 {pid} 请改写成 [pools.{pid}] 段后再编辑权重")
        start, end, _ = blocks[0]
        body = _strip_pool_subtable(lines[start + 1:end], pid, "member_weights")
        lines[start + 1:end] = _set_keys(body, {"member_weights": weights or None}, p)
        if hid is not None:
            why += f"，同步更新共有算力池 {pid} 成员权重"
    return _write_checked(p, "".join(lines), why, {"host": hid, "hosts": None}, check=_check_pools_toml)


@_hosts_edit
def remove_pool(pid: str, *, force: bool = False, by: str = "看板", snap: dict | None = None) -> str:
    """管理员删除共有型算力池 [pools.<id>]（#240/#1260，唯一落盘入口）：
    默认拦截共享队列里还有清单的算力池；force=True 时移除段落（不中断已在主机上运行的任务）；
    同时自动解除所有 weight_pool == pid 的公共固定独立机锚定，本机沿用删除前生效的池权重，均分时清除旧兜底。"""
    from .pool import pool_activity
    pid = str(pid or "").strip()
    if not pid:
        raise ConfigError("请指定要删除的算力池 ID")
    p = hosts_file()
    if not p.exists():
        raise ConfigError(f"找不到算力池 {pid}")
    raw = _read_toml(p)
    raw_pools = raw.get("pools")
    if not isinstance(raw_pools, dict) or pid not in raw_pools:
        raise ConfigError(f"找不到算力池 {pid}")
    try:
        pm = pools(raw)
        pcfg = pm.get(pid)
    except ConfigError:
        pm, pcfg = {}, None
    act = pool_activity(pid, snap=snap, pool_map=pm)
    if act["lists"] and not force:
        raise ConfigError(f"算力池 {pid} 仍有 {act['lists']} 条没跑完的清单：请先撤回或等待跑完后再删除，或勾选强制删除")
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    bl = _find_pool_block(lines, pid)
    if not bl:
        raise ConfigError(f"{p} 里的算力池 {pid} 写成了内联表，请手动从 hosts.toml 移除")
    s, end, _ = bl[0]
    while s > 0 and not lines[s - 1].strip():
        s -= 1
    sep = ["\n"] if s > 0 and end < len(lines) and lines[end].strip() else []
    phid = (pcfg or {}).get("host_id") or (POOL if pid == POOL else f"{POOL_PREFIX}{pid}")
    lines = _drop_target_pause(lines[:s] + sep + lines[end:], phid)
    raw_hosts = {str(h.get("id")): h for h in (raw.get("hosts") or []) if isinstance(h, dict) and h.get("id")}
    unanchored: list[str] = []
    for hs, hend, hid in reversed(_blocks(lines, "[[hosts]]")):
        if not hid:
            continue
        rh = raw_hosts.get(hid)
        if not rh or str(rh.get("weight_pool") or "").strip() != pid:
            continue
        upd: dict = {"weight_pool": None}
        body = lines[hs + 1:hend]
        if is_public_standalone(rh):
            upd["member_weights"] = host_member_weights(rh, pm) or None
            upd = _sharing_update(rh, upd)
            body = _strip_host_subtable(body, "member_weights")
            if pcfg:
                result = "沿用删除前生效的池权重" if upd["member_weights"] else "继续均分"
                hid = f"{hid}（{result}）"
        lines = lines[:hs + 1] + _set_keys(body, upd, p) + lines[hend:]
        unanchored.append(hid)
    unanchored.sort()
    new_text = "".join(lines)
    label = (pcfg or {}).get("label") or pid
    why = f"{by} 删除了共有算力池「{label}」（{phid}）" + ("（强制）" if force and act["lists"] else "")
    _write_checked(p, new_text, why, {"host": None, "hosts": None}, check=_check_pools_toml)
    tail = (f"（在跑的任务不受中断、照常跑完；池里残留的清单可用 labmon worker rm {phid} ROOT JOBS 清理）" if act["lists"] else "")
    anchor_note = ""
    if unanchored:
        anchor_note = f"；已解除 {'、'.join(unanchored)} 的权重锚定"
    return f"已删除算力池「{label}」（{phid}）{tail}{anchor_note}"


def pools(data: dict | None = None) -> dict[str, dict]:
    """共有型算力池配置解析与强校验唯一实现（hosts.toml 的 [pools.<id>]，#212，热读取免重启）。
    返回 {pid: {id, host_id, label, hosts, active_hosts, members, exclusive, worker_home}}（保序）；池里的清单只走共享队列（#581、#671）。
    强校验：
    - 池 id 匹配 POOL_ID_RE，且不得与任何 [[hosts]] 或 [[fleet.servers]] 的 id 重名；
    - hosts 必选非空，每台须在 [[hosts]] 声明、满足 share_host（非看板本机与回环 SSH）、非独立主机、非借用主机、非出站 Agent 主机（POOL_AGENT_WHY）；
    - 同池所有主机必须共用同一个 worker_home（同一共享盘域）；
    - 一台主机至多属于一个共有池（互斥）。"""
    hf = hosts_file()
    cache_key: str | None = None
    cache_sig: tuple[int, int, int] | None = None
    if data is None:
        from .users import _read_entry
        cache_key = str(hf) + ":" + _read_entry()[1]
        cache_sig = file_sig(hf)
        if cache_sig is None:
            with _POOLS_CACHE_LOCK:
                _POOLS_CACHE.pop(cache_key, None)
            return {}
        with _POOLS_CACHE_LOCK:
            hit = _POOLS_CACHE.get(cache_key)
            if hit is not None and hit[0] == cache_sig:
                _POOLS_CACHE.move_to_end(cache_key)
                return _clone_toml(hit[1])
        data = _read_toml(hf)
    else:
        data = _storage_config(data)
    raw_pools = data.get("pools")
    if raw_pools is None:
        if cache_key is not None and cache_sig is not None and file_sig(hf) == cache_sig:
            with _POOLS_CACHE_LOCK:
                _POOLS_CACHE[cache_key] = (cache_sig, {})
                _POOLS_CACHE.move_to_end(cache_key)
                while len(_POOLS_CACHE) > _POOLS_CACHE_MAX:
                    _POOLS_CACHE.popitem(last=False)
        return {}
    if not isinstance(raw_pools, dict):
        raise ConfigError(f"{hf} 的 [pools] 要写成 [pools.<id>] 表")
    raw_hosts = [dict(h) for h in data.get("hosts", [])]
    for h in raw_hosts:
        check_legacy_pool(hf, h)
        if h.get("borrow_until"):
            h["borrow"] = {"holder": h.get("borrow_from"), "swap": True}
    fleet_srvs = (data.get("fleet") or {}).get("servers", []) or []
    for s in fleet_srvs:
        check_legacy_pool(hf, s)
    host_by = {str(h["id"]): host_defaults(h) for h in raw_hosts if "id" in h}
    fleet_ids = {str(s["id"]) for s in fleet_srvs if isinstance(s, dict) and "id" in s}
    taken_ids = set(host_by) | fleet_ids
    seen_host: dict[str, str] = {}
    out: dict[str, dict] = {}
    group_homes: dict[str, tuple] = {}
    for pid, sec in raw_pools.items():
        pid = str(pid)
        if not POOL_ID_RE.fullmatch(pid):
            raise ConfigError(f"{hf} 的 [pools.{pid}] 池 id 不合法：须字母开头，仅含字母、数字、_ 或 -，最多 32 位")
        if pid in taken_ids:
            raise ConfigError(f"{hf} 的 [pools.{pid}] 与已有主机或组内服务器 {pid} 重名")
        if pid == DOMAIN:
            raise ConfigError(f"{hf} 的 [pools.{pid}] 不能叫 {DOMAIN}：它是域共享清单的保留名")
        if not isinstance(sec, dict):
            raise ConfigError(f"{hf} 的 [pools.{pid}] 要是一节表")
        bad = sorted(set(cast(dict[str, object], sec)) - set(POOL_KEYS))
        if bad:
            raise ConfigError(f"{hf} 的 [pools.{pid}] 不认识 {'、'.join(bad)}（能写的：{'、'.join(POOL_KEYS)}）")
        if "owner" in sec and (not isinstance(sec["owner"], str) or not sec["owner"].strip()):
            raise ConfigError(f"[pools.{pid}] owner 要写非空账号")
        raw_h = sec.get("hosts")
        if not isinstance(raw_h, list) or not raw_h or not all(isinstance(x, str) and x.strip() for x in raw_h):
            raise ConfigError(f"{hf} 的 [pools.{pid}] 必须写非空 hosts = [\"主机 id\", ...]")
        hids = list(dict.fromkeys(x.strip() for x in raw_h))
        homes: dict[str, tuple] = {}
        active_hids = []
        for hid in hids:
            if hid in fleet_ids and hid not in host_by:
                raise ConfigError(f"{hf} 的 [pools.{pid}] 主机 {hid} 是借用的组内服务器，共有池只能包含常驻 [[hosts]]")
            h = host_by.get(hid)
            if h is None:
                raise ConfigError(f"{hf} 的 [pools.{pid}] 主机 {hid} 不在 [[hosts]] 里")
            if not share_host(h):
                raise ConfigError(f"{hf} 的 [pools.{pid}] 主机 {hid} 是看板本机或回环 SSH，不能配入共有池")
            from .caps import host_caps as _host_caps, supports as _supports
            ok_join, join_why = _supports(_host_caps(h, pool_map={}), "pool_join")
            if not ok_join:
                raise ConfigError(f"{hf} 的 [pools.{pid}] 主机 {hid}：{join_why}")
            if hid in seen_host:
                raise ConfigError(f"{hf} 的主机 {hid} 同时出现在 [pools.{seen_host[hid]}] 与 [pools.{pid}]：一台主机至多属于一个共有池")
            seen_host[hid] = pid
            homes[hid] = home_key(h)
            if not h.get("returned"):
                active_hids.append(hid)
        uniq_homes = set(homes.values())
        if len(uniq_homes) > 1:
            detail = "；".join(f"{hid}={host_by[hid]['worker_home']}" for hid in hids)
            raise ConfigError(
                f"{hf} 的 [pools.{pid}] 主机必须共用同一个 worker_home 调度元数据目录（当前：{detail}）；"
                "如需合并入同一算力池，请将相关主机在 hosts.toml 中的 worker_home 统一设为多用户公共路径"
                "（如 /root/data1/labmon）并重启对应 worker（各成员项目代码与数据目录由 user_root_prefix 各自隔离）"
            )
        group = normalize_share_group(sec.get("share_group"))
        if group:
            home = homes[hids[0]]
            if sec.get("owner"):
                raise ConfigError("个人池不能设置互通组")
            if home[0] != "shared" or group_homes.setdefault(group, home) != home:
                raise ConfigError(f"互通组 {group} 的共有池必须使用同一共享盘")
        epoch = sec.get("fair_epoch")
        if epoch is not None and (not isinstance(epoch, str) or not epoch.isdigit()):
            raise ConfigError("fair_epoch 要写池创建代次字符串")
        wh = host_by[hids[0]]["worker_home"]
        raw_m = sec.get("members", [])
        if not isinstance(raw_m, list) or not all(isinstance(x, str) and x.strip() for x in raw_m):
            raise ConfigError(f"{hf} 的 [pools.{pid}] members 要写成字符串列表（账号名或 \"*\"）")
        members = list(dict.fromkeys(x.strip().lower() for x in raw_m))
        excl = sec.get("exclusive", True)
        if not isinstance(excl, bool):
            raise ConfigError(f"{hf} 的 [pools.{pid}] exclusive 要写 true 或 false")
        lbl = sec.get("label")
        if lbl is not None and (not isinstance(lbl, str) or not lbl.strip()):
            raise ConfigError(f"{hf} 的 [pools.{pid}] label 要写非空字符串")
        label = lbl.strip() if isinstance(lbl, str) else (POOL_LABEL if pid == POOL else pid)
        urp = check_user_root_prefix(sec.get("user_root_prefix"), f"{hf} 的 [pools.{pid}]", allow_tilde=False)
        mw = check_member_weights(sec.get("member_weights"), f"{hf} 的 [pools.{pid}]", pool=sec)
        limit = normalize_max_job_min(sec.get("max_job_min"), sec.get("owner"))
        priority = sec.get("admin_priority", False)
        if not isinstance(priority, bool):
            raise ConfigError(f"[pools.{pid}] admin_priority 要写 true 或 false")
        if priority and sec.get("owner"):
            raise ConfigError("仅共有算力池支持管理员非抢占优先")
        ar = sec.get("auto_renew")
        if ar is not None and not isinstance(ar, bool):
            raise ConfigError(f"{hf} 的 [pools.{pid}] auto_renew 要写 true 或 false")
        out[pid] = {
            "id": pid,
            "host_id": pool_host_id(pid),
            "share_group": group,
            **({"fair_epoch": epoch} if epoch else {}),
            **({"owner": sec["owner"].strip()} if sec.get("owner") else {}),
            "label": label,
            "hosts": hids,
            "active_hosts": active_hids,
            "members": members,
            "member_weights": mw,
            "exclusive": excl,
            "admin_priority": priority,
            **({"max_job_min": limit} if limit else {}),
            "worker_home": wh,
            "user_root_prefix": urp,
            "auto_renew": ar,
        }
    if cache_key is not None and cache_sig is not None and file_sig(hf) == cache_sig:
        with _POOLS_CACHE_LOCK:
            _POOLS_CACHE[cache_key] = (cache_sig, _clone_toml(out))
            _POOLS_CACHE.move_to_end(cache_key)
            while len(_POOLS_CACHE) > _POOLS_CACHE_MAX:
                _POOLS_CACHE.popitem(last=False)
    return out


def is_entry(hid: object) -> bool:
    """命令行与接口里写的 host 是不是共享清单入口而不是某一台主机（唯一实现，#671 B4、#1169）：
    算力池 pool、pool:<id>（写错的 pool:… 也算，由 resolve_pool 报错）、域 domain、或 Colab 池 colab:<owner>。
    路由鉴权、queue 各命令、worker add/rm 据它分开走：入口不按物理主机鉴权，共有池按成员（resolve_pool），
    Colab 池按池成员（colabpool.need_pool_member），域按项目（pool.domain_home 定在哪块盘）。"""
    return isinstance(hid, str) and (is_shared_host(hid) or hid.startswith(POOL_PREFIX) or hid.startswith("colab:"))


def resolve_pool(hid: str, pool_map: dict[str, dict] | None = None, *, who: Actor | None = None) -> dict | None:
    """将命令行/接口中的池入口（pool 或 pool:<id>）解析为共有池配置 dict；非池入口返回 None。
    全配置仅 1 个池时，默认入口 pool 自动指向该池；多池且未配 [pools.pool] 时报错提示显式写 pool:<id>。
    传入普通用户 who（role != "admin"）时先经 pool.user_pools(who, pm) 筛出该用户有权使用的池集合再解析：
    仅属 1 个池时 pool 自动指向该唯一有权池；属多个池时报错仅列出有权池、绝不泄露无权池 ID；
    属 0 个池或显式指定无权命名池时返回 None（由鉴权路径统一 403，防枚举）。"""
    if not isinstance(hid, str):
        return None
    if hid != POOL and not hid.startswith(POOL_PREFIX):
        return None
    pm = pools() if pool_map is None else pool_map
    scoped = who is not None and getattr(who, "role", None) != "admin"
    if scoped:
        from . import pool as _PO
        pm = _PO.user_pools(cast("Actor", who), pm)
    if hid == POOL:
        if POOL in pm:
            return pm[POOL]
        if len(pm) == 1:
            return next(iter(pm.values()))
        if len(pm) > 1:
            choices = "、".join(p.get("host_id") or pool_host_id(k) for k, p in pm.items())
            raise ConfigError(f"当前配置了多个算力池，请明确指定池入口：{choices}")
        return None
    pid = pool_id_of(hid)
    if not pid or pid not in pm:
        if scoped:
            return None
        known = f"（可用：{'、'.join(p.get('host_id') or pool_host_id(k) for k, p in pm.items())}）" if pm else "（hosts.toml 尚未配置 [pools.<id>]）"
        raise ConfigError(f"找不到算力池 {hid}{known}")
    return pm[pid]


def expand_pool_hosts(host_ids: list[str], *, who: Actor | None = None) -> list[str]:
    """将主机列表中的共有池入口（pool / pool:<id>）经 resolve_pool(..., who=who) 展开为该池 active_hosts（去重保序，唯一实现）。
    普通用户无权或未配置该池时保留原串交调用方鉴权（403）；池有效但当前无在用主机时抛 ConfigError 提示。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in host_ids:
        hid = str(raw)
        if is_entry(hid):
            pcfg = resolve_pool(hid, who=who)
            if pcfg is None:
                if hid not in seen:
                    seen.add(hid)
                    out.append(hid)
                continue
            act = [str(x) for x in (pcfg.get("active_hosts") or [])]
            if not act:
                raise ConfigError(f"算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有在用主机")
            for x in act:
                if x not in seen:
                    seen.add(x)
                    out.append(x)
        else:
            if hid not in seen:
                seen.add(hid)
                out.append(hid)
    return out


def host_pool(hid: str, pool_map: dict[str, dict] | None = None) -> dict | None:
    """一台常驻主机所属的共有池配置 dict；不属于任何共有池返回 None。"""
    pm = pools() if pool_map is None else pool_map
    hid = str(hid)
    return next((p for p in pm.values() if hid in p["hosts"]), None)


def pool_home(pid_or_hid: str | None = None, hosts: list[dict] | None = None) -> str | None:
    """算力池登记所在的 worker_home（#24、#212）：优先取 [pools.<id>] 对应池的 worker_home；
    尚未配置 [pools.*] 或清理已删池的历史登记时，回退到自用模板主机的 worker_home。"""
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    if pid_or_hid:
        if pid_or_hid in pm:
            return pm[pid_or_hid]["worker_home"]
        pid = pool_id_of(pid_or_hid)
        if pid and pid in pm:
            return pm[pid]["worker_home"]
        if pid_or_hid == POOL and len(pm) == 1:
            return next(iter(pm.values()))["worker_home"]
    elif pm:
        p = pm.get(POOL) or (next(iter(pm.values())) if len(pm) == 1 else None)
        if p:
            return p["worker_home"]
    if hosts is None:
        hf = hosts_file()
        hosts = [dict(h) for h in _read_toml(hf).get("hosts", [])] if hf.exists() else []
    tpl = _guest_tpl(hosts)
    return host_defaults({"id": POOL, **{k: tpl[k] for k in ("data_root", "worker_home") if k in tpl}})["worker_home"] if tpl else None


def guest_host(s: dict, hosts: list[dict]) -> dict:
    """借来的组内服务器当调度主机用时的样子：id 用组内服务器的，照抄一台在用自用主机（_guest_tpl）的 python、data_root、worker_home（显式配的；与 pool_home 同一个目录选择）、shared、mounts、checks
    （同一套镜像与共享盘），ssh 主机密钥沿用组内服务器的 known_hosts。hosts：[[hosts]] 各块。"""
    from .fleet import state_file                 # fleet 在上层 import 本模块，这里只能延迟 import
    tpl = _guest_tpl(hosts)
    node = str(s.get("ssh", "")).rsplit(".", 1)[-1] or str(s["id"])
    return {**{k: tpl[k] for k in ("python", "data_root", "worker_home", "ka_bin", "shared", "storage_id", "read_storage", "mounts", "checks") if k in tpl},
            "id": str(s["id"]), "label": f"{node}（借 {s.get('holder')}）", "ssh": s.get("ssh"), "port": s.get("port", 22),
            "known_hosts": str(state_file("known_hosts")), "worker": "auto", "platform_kind": "scm", "returned": s.get("borrow_returned"),
            "borrow": {"holder": str(s.get("holder")), "since": parse_time(s.get("borrow_since")), **_until(s.get("borrow_until")),
                       "for": s.get("borrow_for") or None, "light": bool(s.get("borrow_light")),
                       "away": parse_time(s.get("borrow_away"))}}


def _merge_items(base: list, extra: list, key: str) -> list:
    """按 key 合并两组条目：同 key 的字段由项目覆盖，detail 列表拼接；其余按先后追加。"""
    out = [dict(b) if isinstance(b, dict) else {key: b} for b in base]
    idx = {b.get(key): i for i, b in enumerate(out)}
    for e in extra:
        e = e if isinstance(e, dict) else {key: e}
        i = idx.get(e.get(key))
        if i is None:
            idx[e.get(key)] = len(out)
            out.append(dict(e))
            continue
        merged = {**out[i], **e}
        if isinstance(out[i].get("detail"), list) and isinstance(e.get("detail"), list):
            merged["detail"] = out[i]["detail"] + [d for d in e["detail"] if d not in out[i]["detail"]]
        out[i] = merged
    return out


def _merge_host(base: dict, proj: dict) -> dict:
    if storage.storage_domain_id(base):
        for field in ("storage", "storage_id", "read_storage", "standalone", "data_root", "worker_home", "shared"):
            if field in proj:
                raise ConfigError(f"主机 {base['id']} 的 {field} 已由存储域确定，请在 hosts.toml 中配置")
    if "quiet_offline" in proj:
        raise ConfigError("quiet_offline 只能在 hosts.toml 中配置")
    h = {**base, **proj}
    if "local_dir" in proj:
        try:
            storage.check_local_dir(h)
        except ValueError as e:
            raise ConfigError(str(e)) from e
    for k, key in (("mounts", "path"), ("checks", "id")):
        if k in base or k in proj:
            h[k] = _merge_items(base.get(k, []), proj.get(k, []), key)
    return h


def _resolve_hosts(cfg: dict, owner: object = _UNSET) -> None:
    """项目的 [[hosts]] 与用户级主机清单合并；队列引用了但项目没列的主机直接取用户级的。
    对非本项目主人归属的他人 member_auto 主机统一经 project_host_for_owner 降级为已归还态（#244）。"""
    eff_owner = _project_owner(cfg.get("id"), owner)
    hf = hosts_file()
    user = {}
    if hf.exists():
        for h in user_hosts():
            if "id" not in h:
                raise ConfigError(f"{hf} 里的 [[hosts]] 缺 id")
            user[str(h["id"])] = h
        cfg["hosts_file"] = str(hf)
    hosts = []
    for h in cfg.get("hosts", []):
        if "id" not in h:
            raise ConfigError("[[hosts]] 缺 id")
        hid = str(h["id"])
        if is_entry(hid):
            raise ConfigError(
                f"monitor.toml 的 [[hosts]] 不能写算力池入口 {hid}："
                "共有算力池由看板统一管理，无需写进 [[hosts]]（删除该段后重推即可，队列直接用 labmon queue new / worker add 提交到算力池）"
            )
        raw = user.get(hid, {})
        base = project_host_for_owner(raw, eff_owner)
        if base is not raw:
            merged = _merge_host(base, {k: v for k, v in h.items() if k not in ("ssh", "port", "checks", "mounts", "worker", "returned")})
            merged["returned"] = base["returned"]
            hosts.append(merged)
        else:
            hosts.append(_merge_host(raw, h))
    listed = {h["id"] for h in hosts}
    for q in cfg.get("queues", []):
        if q.get("host") is not None:
            q["host"] = str(q["host"])             # 写成 host = 29（TOML 整数）的也按 "29" 认
        hid = q.get("host")
        if hid is not None and hid not in listed and hid in user:
            hosts.append(_merge_host(project_host_for_owner(user[hid], eff_owner), {}))
            listed.add(hid)
    cfg["hosts"] = hosts


def _reader(q: dict, hosts: list[dict], snap: dict | None = None) -> str | None:
    """队列所在主机已归还时，找一台在用的、与它共用队列目录的主机代读队列状态（只读文件，不看进程）。
    算力池（h 的 pool，#24）：池共享队列里的清单由与池同一个 worker_home 的在用主机代读（home_candidates）。"""
    h = next(x for x in hosts if x["id"] == q["host"])
    if h.get("pool"):
        cands = home_candidates(h["worker_home"], [x for x in hosts if not x["returned"] and not x.get("pool")], snap=snap)
        return cands[0]["id"] if cands else None
    if not h["returned"] or is_standalone(h):
        return None
    root = str(q.get("root", "")).split("*")[0]
    for p in h["shared"]:
        p = p.rstrip("/") + "/"
        if root.startswith(p):
            for o in hosts:
                if not o["returned"] and not is_standalone(o) and o["id"] != h["id"] and p in [s.rstrip("/") + "/" for s in o["shared"]]:
                    return o["id"]
    return None


def _clear_host_probe_cache(hid: str) -> None:
    """主机归还/摘除/登记/复用 ID 成功后清理各项目残留的 last_probe_<hid>.json 与瞬态运行状态（#1505）。"""
    from . import util
    from .state import clear_host_probe_cache
    clear_host_probe_cache(hid, now=util.now())


@_hosts_edit
def set_returned(hid: str, when: str | None) -> Path:
    """在用户级主机清单里给主机写上（when 为 None 时去掉）returned = "…"，只改这一行，其余原样保留。"""
    ensure_not_maintaining(hid)
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    for s, end, bid in _blocks(lines, "[[hosts]]"):
        if bid != hid:
            continue
        block = _set_keys(lines[s + 1:end], {"returned": None})
        if when is not None:
            at = next(i for i, l in enumerate(block) if re.match(r"\s*id\s*=", l)) + 1
            block.insert(at, f'returned = "{when}"   # 已归还：不再连接（labmon host restore {hid} 恢复）\n')
        out = _write_checked(p, "".join(lines[:s + 1] + block + lines[end:]), f"{hid} 标为已归还" if when is not None else f"{hid} 恢复使用", check=_check_hosts_toml)
        _clear_host_probe_cache(hid)
        return out
    raise ConfigError(f"{p} 里没有主机 {hid}（只能标记用户级主机清单里的主机）")


@_hosts_edit
def set_fleet_holder(sid: str, holder: str, job: str | None = None) -> Path:
    """在用户级主机清单 [[fleet.servers]] 里把这一台的 holder 改掉（开机换人时），只改这一行，行尾注释与其余原样保留；
    job：平台作业名与名字不同时（同名作业已在跑，加了后缀）写一行 job，相同就去掉。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    for s, end, bid in _blocks(lines, "[[fleet.servers]]"):
        if bid != sid:
            continue
        k = next((i for i in range(s + 1, end) if re.match(r"\s*holder\s*=", lines[i])), None)
        if k is None:
            raise ConfigError(f"{p} 里 {sid} 那一台没有 holder 行")
        m = re.match(r"""(\s*holder\s*=\s*)("[^"]*"|'[^']*')(.*)$""", lines[k].rstrip("\n"))
        if not m:
            raise ConfigError(f"{p} 里 {sid} 的 holder 行看不懂：{lines[k].strip()}")
        lines[k] = f'{m.group(1)}"{holder}"{m.group(3)}\n'
        block = [l for l in lines[s + 1:end] if not re.match(r"\s*(?:job|manage)\s*=", l)]
        if job and job != holder:
            block.insert(next(i for i, l in enumerate(block) if re.match(r"\s*holder\s*=", l)) + 1, f'job = "{job}"   # 平台作业名（同名作业已在跑，加了后缀）\n')
        return _write_checked(p, "".join(lines[:s + 1] + block + lines[end:]), f"{sid} 的使用人改为 {holder}")
    raise ConfigError(f"{p} 的 [[fleet.servers]] 里没有 {sid}")


@functools.lru_cache(maxsize=256)
def _table_path(line: str) -> tuple[str, ...]:
    """沿用 TOML 的键解析规则，区分带引号的单个键和多级表路径。"""
    try:
        node = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return ()
    path = []
    while isinstance(node, dict) and node:
        key, node = next(iter(node.items()))
        path.append(key)
    return tuple(path)


def _blocks(lines: list[str], head: str) -> list[tuple[int, int, str | None]]:
    """head（如 [[hosts]]、[[fleet.servers]]、[fleet]、[[groups]]）各块，连同它自己的子表（[[hosts.checks]]、[groups.done_when] 等）：(起始行, 结束行, id)。
    块结束于下一个不是本表子表的 [ 开头的行，块尾的空行与整行注释不算本块。表头行尾的注释（[[markers]]   # 截稿日）照样认（Codex 审查 #128）。"""
    path = _table_path(head)
    headers = [(i, _table_path(line)) for i, line in enumerate(lines) if line.lstrip().startswith("[")]
    out = []
    for j, (s, key) in enumerate(headers):
        if key != path or lines[s].lstrip().startswith("[[") != head.startswith("[["):
            continue
        end = len(lines)
        for pos in range(j + 1, len(headers)):
            i, sub = headers[pos]
            if sub == path or sub[:len(path)] != path:
                end = i
                break
        while end > s + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        ident = next((line for line in lines[s + 1:end] if re.match(r"""\s*(?:id|"id"|'id')\s*=""", line)), None)
        try:
            bid = str(tomllib.loads(ident)["id"]) if ident else None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{head} 的 id 需要写在一行") from exc
        out.append((s, end, bid))
    return out


def keep_section(new: str, old: str, head: str = "[server]") -> str:
    """主机清单里每台各一份的段（[server]，#197）：new（如备份里的）里 head 那一段换成 old（这台原来的）里的，
    old 里没有就删掉 new 里的，new 里没有就接在末尾；连同紧贴在表头上方的整行注释一起换。其余原样。合出来解析不了抛 ConfigError。"""
    def cut(text: str) -> tuple[list[str], int, int] | None:
        lines = text.splitlines(keepends=True)
        b = _blocks(lines, head)
        if not b:
            return None
        s, end, _ = b[0]
        while s > 0 and lines[s - 1].lstrip().startswith("#"):
            s -= 1
        return lines, s, end
    n, o = cut(new), cut(old)
    mine = "".join(o[0][o[1]:o[2]]) if o else ""
    if mine and not mine.endswith("\n"):
        mine += "\n"
    if n:
        lines, s, end = n
        if not mine:                                 # 连同前面的一个空行删掉
            s -= 1 if s and not lines[s - 1].strip() else 0
        out = "".join(lines[:s]) + mine + "".join(lines[end:])
    else:
        out = new
        if mine:
            out += ("\n" if out and not out.endswith("\n") else "") + ("\n" if out.strip() else "") + mine
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"合上这台原来的 {head} 后主机清单解析不了：{e}") from e
    return out


def _write_checked(p: Path, text: str, why: str | None = None, ev: dict | None = None, check: Callable[[str], object] | None = None) -> Path:
    """改完先校验再写；改了哪些行记进记录：why 是正文（为什么改），改动的行放 detail，动到的主机或服务器放 host / hosts；
    ev 替换记录里的字段（缺省 kind 为 config；项目级暂停、优先记成 override 种类，带 act、okind、target、until）。
    check(text) 缺省校验 TOML 和主机清单存储域。项目配置传整套 load 校验，抛 ConfigError 就不写。"""
    try:
        if check:
            check(text)
        elif p == hosts_file():
            _storage_config(tomllib.loads(text))
        else:
            tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"改完的 {p} 解析不了，未写入：{e}") from e
    except ConfigError as e:
        raise ConfigError(f"改完的 {p} 校验不过，未写入：{e}") from e
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    if p == hosts_file():
        from .pool import config_change
        with config_change(old, text):
            write_atomic(p, text)
    else:
        write_atomic(p, text)
    note, ids = _diff_note(old, text)
    if note:
        log_events([{"kind": "config", "host": ids[0] if len(ids) == 1 else None, "hosts": ids if len(ids) > 1 else None,
                     "msg": why or f"改了 {p.name}", "detail": note, **(ev or {})}])
    return p


def _diff_note(old: str, new: str) -> tuple[str, list[str]]:
    """配置文件改了哪些行（给记录看）：每处写所在块的 id（或段名）与旧行 → 新行，空行与注释不算；另返回动到的块 id（不含段名）。
    变动本身以表头 [ 开头（新增/删除/替换整段）时不向前借用上一块的 id，避免新增独立段误挂到相邻无关主机（#535）。"""
    a, b, out, ids = old.splitlines(), new.splitlines(), [], []
    def where(lines: list[str]) -> str | None:
        found_id = None
        for l in reversed(lines):
            mh = re.match(r"\s*(\[\[?[^\]]+\]\]?)", l)
            if mh:
                hdr = mh.group(1)
                return found_id if (found_id and hdr.startswith("[[")) else hdr
            if found_id is None:
                mi = re.match(r"""\s*id\s*=\s*["']?([^"'\s#]+)""", l)
                if mi:
                    found_id = mi.group(1)
        return found_id
    def is_hdr(ls: list[str]) -> bool:
        for l in ls:
            s = l.strip()
            if s and not s.startswith("#"):
                return bool(re.match(r"\[\[?[^\]]+\]\]?\s*(?:#.*)?$", s))
        return False
    def txt(ls: list[str]) -> str:
        # 删池、删主机也会连带删除暂停规则，变更摘要不记录名单与原因。
        return " / ".join("目标暂停设置" if "allow_projects =" in x else x.strip()
                          for x in ls if x.strip() and not x.strip().startswith("#"))[:160]
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        x, y = txt(a[i1:i2]), txt(b[j1:j2])
        if op == "equal" or not (x or y):
            continue
        w = None if (is_hdr(a[i1:i2]) or is_hdr(b[j1:j2])) else where(b[:j1] if y else a[:i1])
        out.append(f"{w + ' ' if w else ''}{f'{x} → {y}' if x and y else f'加了 {y}' if y else f'删了 {x}'}")
        if w and not w.startswith("[") and w not in ids:
            ids.append(w)
    return "；".join(out)[:400], ids


@_hosts_edit
def add_fleet_server(sid: str, holder: str, ssh: str, port: int, pool: str, job: str | None = None,
                     *, gpus: int | None = None, manage: bool | None = None, comment: str | None = None) -> Path:
    """看板开了新服务器或平台一键登记：在用户级主机清单最后一个 [[fleet.servers]] 块后面加一块（没有就加在文件末尾），其余原样保留。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    blocks = _blocks(lines, "[[fleet.servers]]")
    if any(b[2] == sid for b in blocks):
        raise ConfigError(f"{p} 的 [[fleet.servers]] 里已有 {sid}")
    tag = (comment or "看板开新的时加的").replace("\r", " ").replace("\n", " ").strip()
    extra = [f"job = {json.dumps(job, ensure_ascii=False)}\n"] if job and job != holder else []
    if gpus is not None and not isinstance(gpus, bool) and int(gpus) > 1:
        extra.append(f"gpus = {int(gpus)}\n")
    if manage is not None:
        extra.append(f"manage = {'true' if manage else 'false'}\n")
    new = [
        f"[[fleet.servers]]\nid = {json.dumps(sid, ensure_ascii=False)}\n"
        f"holder = {json.dumps(holder, ensure_ascii=False)}   # {tag}\n"
        + "".join(extra)
        + f"ssh = {json.dumps(ssh, ensure_ascii=False)}\nport = {int(port)}\npool = {json.dumps(pool, ensure_ascii=False)}\n"
    ]
    at = blocks[-1][1] if blocks else len(lines)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    before = ["\n"] if at and lines[at - 1].strip() else []
    after = ["\n"] if at < len(lines) and lines[at].strip() else []
    out = _write_checked(p, "".join(lines[:at] + before + new + after + lines[at:]), f"加了组内服务器 {holder}（{sid}）")
    _clear_host_probe_cache(sid)
    return out


@_hosts_edit
def remove_fleet_server(sid: str) -> Path:
    """在用户级主机清单里删掉这一台的 [[fleet.servers]] 块（连同它前面紧挨着的空行），其余原样保留。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    for s, end, bid in _blocks(lines, "[[fleet.servers]]"):
        if bid == sid:
            while s > 0 and not lines[s - 1].strip():
                s -= 1
            out = _write_checked(p, "".join(lines[:s] + lines[end:]), f"从清单里删了组内服务器 {sid}")
            _clear_host_probe_cache(sid)
            return out
    raise ConfigError(f"{p} 的 [[fleet.servers]] 里没有 {sid}")


def _check_hosts_toml(text: str) -> dict:
    """整份主机清单校验（add_host / edit_host / remove_host 共用）：TOML 合法、无重复主机 id、每块 [[hosts]] 过 host_defaults。"""
    d = _storage_config(tomllib.loads(text))
    seen = set()
    for h in d.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            raise ConfigError("[[hosts]] 块缺少 id")
        hid = str(h["id"])
        if hid in seen:
            raise ConfigError(f"主机清单里有重复的 id：{hid}")
        seen.add(hid)
        host_defaults(h)
    _check_dashboard(d.get("hosts") or [])
    return d


@_hosts_edit
def add_host(entry: dict, why: str, *, allow_fleet_id: bool = False, pool_update: PoolWeightUpdate | None = None) -> Path:
    """在用户级主机清单追加一块 [[hosts]]（外部主机与组内服务器登记常驻的唯一落盘入口），跳过值为 None 的键，全文件过 _check_hosts_toml 后原子写入。
    allow_fleet_id=True 仅用于将 [[fleet.servers]] 登记为同 id 常驻 [[hosts]]（#434）；外部主机保持默认 False 拦截重名。"""
    p = hosts_file()
    hid = str(entry.get("id") or "").strip()
    if not hid:
        raise ConfigError("主机 id 不能为空")
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    raw = _read_toml(p) if p.exists() else {}
    if any(str(x.get("id")) == hid for x in raw.get("hosts") or []):
        raise ConfigError(f"主机清单里已有主机 {hid}")
    if not allow_fleet_id and any(str(x.get("id")) == hid for x in (raw.get("fleet") or {}).get("servers") or []):
        raise ConfigError(f"主机 id {hid} 与组内服务器重名")
    row = {k: v for k, v in _sharing_update({}, entry).items() if v is not None}
    row = _host_generation({}, row)
    updated = _append_blocks(lines, "[[hosts]]", [row])
    p.parent.mkdir(parents=True, exist_ok=True)
    out = _write_host(p, updated, hid, why, pool_update)
    _clear_host_probe_cache(hid)
    return out


def _host_generation(old: dict, updates: dict) -> dict:
    """代次只由清单写端分配。切入 Agent、变更机主时换代，普通编辑不改。"""
    updates = dict(updates)
    provision = "host_gen" in updates and not old.get("host_gen")
    updates.pop("host_gen", None)
    new = {**old, **updates}
    if is_agent(new):
        if provision or not is_agent(old) or host_owner(old) != host_owner(new):
            updates["host_gen"] = secrets.token_hex(16)
    elif "host_gen" in old:
        updates["host_gen"] = None
    return updates


@_hosts_edit
def edit_host(hid: str, updates: dict, why: str, *, pool_update: PoolWeightUpdate | None = None) -> Path:
    """修改用户级主机清单里指定 [[hosts]] 块的顶层键（值为 None 删掉该行），保留注释与其他块，过 _check_hosts_toml 后原子写入。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    for s, end, bid in _blocks(lines, "[[hosts]]"):
        if bid != hid:
            continue
        body = lines[s + 1:end]
        if {"owner", "ssh", "port", "transport", "worker_home", "returned", "borrow_until", "id"} & updates.keys():
            ensure_not_maintaining(hid)
        old = next(h for h in _read_toml(p)["hosts"] if h.get("id") == hid)
        updates = _host_generation(old, _sharing_update(old, updates))
        if "member_weights" in updates:
            body = _strip_host_subtable(body, "member_weights")
        block = _set_keys(body, updates, p)
        return _write_host(p, lines[:s + 1] + block + lines[end:], hid, why, pool_update)
    raise ConfigError(f"主机清单里没有主机 {hid}")


_DELETE_MARK = "# labmon-agent-delete "


def _delete_mark(deletion_id: str) -> str:
    return _DELETE_MARK + hashlib.sha256(deletion_id.encode("ascii")).hexdigest() + "\n"


def host_deletion_applied(hid: str, deletion_id: str) -> bool:
    """持有 HOSTS_LOCK 时核对提交证据，配置缺失或不可读不能当作已删。"""
    path = hosts_file()
    with path.open(encoding="utf-8") as stream:
        marked = stream.readline() == _delete_mark(deletion_id)
    return marked and not any(h["id"] == hid for h in _read_toml(path).get("hosts", []))


@_hosts_edit
def remove_host(hid: str, why: str, *, deletion_id: str | None = None, host_gen: str | None = None) -> Path:
    """从用户级主机清单删掉指定 [[hosts]] 块（连同其上方紧邻空行），过 _check_hosts_toml 后原子写入。"""
    ensure_not_maintaining(hid)
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    for s, end, bid in _blocks(lines, "[[hosts]]"):
        if bid != hid:
            continue
        while s > 0 and not lines[s - 1].strip():
            s -= 1
        lines = _drop_target_pause(lines[:s] + lines[end:], hid)
        if deletion_id:
            current = next(h for h in _read_toml(p)["hosts"] if h["id"] == hid)
            if current.get("host_gen") != host_gen or not is_agent(current):
                raise ConfigError("主机代次或传输方式已变化，取消删除")
            # 与删块同次原子替换。仅留最近一次事务的随机摘要，空清单也能区分删机与文件截断。
            if lines and lines[0].startswith(_DELETE_MARK):
                lines.pop(0)
            lines.insert(0, _delete_mark(deletion_id))
        out = _write_checked(p, "".join(lines), why, {"host": hid, "hosts": None}, check=_check_hosts_toml)
        _clear_host_probe_cache(hid)
        return out
    raise ConfigError(f"主机清单里没有主机 {hid}")


TOML_DT = r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2})?"   # 原生日期时间（日期与时刻之间可以是空格）


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k, ensure_ascii=False)


def _toml_val(v: object) -> str | None:
    """一个值写成 TOML（_set_keys 与 _append_blocks 共用）：布尔、数、单行数组、单行扁平内联表（空 dict 为 None）；字符串按 JSON 转义写成基本字符串；None 为 None。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in v) + "]"
    if isinstance(v, dict):
        items = [f"{_toml_key(str(k))} = {_toml_val(val)}" for k, val in sorted(v.items()) if _toml_val(val) is not None]
        return "{ " + ", ".join(items) + " }" if items else None
    return json.dumps(str(v), ensure_ascii=False)


def _set_keys(block: list[str], keys: dict, path: Path | None = None) -> list[str]:
    """块的顶层（第一个子表之前）逐个改键：值为 None 删掉这一行；没有就加在 id 行后面。行尾注释保留。
    对整份文件调就是改文件顶层的键（第一个表头之前）；path 只用于报错（缺省主机清单）。字符串按 JSON 转义写成 TOML 基本字符串。"""
    top = next((i for i, l in enumerate(block) if l.lstrip().startswith("[")), len(block))
    head, rest = block[:top], block[top:]
    for k, v in keys.items():
        key_rx = r"""(?:{0}|"{0}"|'{0}')""".format(re.escape(k))
        i = next((n for n, l in enumerate(head) if re.match(r"\s*%s\s*=" % key_rx, l)), None)
        val = _toml_val(v)
        if i is None:
            if val is not None:
                at = next((n for n, l in enumerate(head) if re.match(r"\s*id\s*=", l)), -1) + 1
                head.insert(at, f"{k} = {val}\n")
        elif val is None:
            if re.match(r"\s*%s\s*=\s*(\{[^}]*$|\[[^\]]*$)" % key_rx, head[i]):
                raise ConfigError(f"{path or hosts_file()} 里 {k} 写成了多行表或数组，改成单行再试：{head[i].strip()}")
            head.pop(i)
        else:
            if isinstance(v, dict):
                if re.match(r"\s*%s\s*=\s*\{[^}]*$" % key_rx, head[i]):
                    raise ConfigError(f"{path or hosts_file()} 里 {k} 写成了多行内联表，改成单行再试：{head[i].strip()}")
            elif re.match(r"\s*%s\s*=\s*(\{|\[[^\]]*$)" % key_rx, head[i]):      # 内联表、跨行的数组：这里只改单行的值
                raise ConfigError(f"{path or hosts_file()} 里 {k} 写成了内联表或多行数组，改成单行再试：{head[i].strip()}")
            # 旧值按整个 TOML 值认：基本字符串里的转义（\" 等）不算结尾，中间有空格的原生日期时间与单行内联表整个算（Codex 审查 #128）
            m = cast(re.Match[str], re.match(r"""(\s*%s\s*=\s*)("(?:[^"\\]|\\.)*"|'[^']*'|\[[^\]]*\]|\{(?:[^"}]|"(?:[^"\\]|\\.)*")*\}|%s|[^\s#]+)(.*)$""" % (key_rx, TOML_DT), head[i].rstrip("\n")))
            head[i] = f"{m.group(1)}{val}{m.group(3)}\n"
    return head + rest


@_hosts_edit
def set_fleet_keys(keys: dict, why: str | None = None, sid: str | None = None, host: str | None = None) -> Path:
    """改用户级主机清单 [fleet] 段的顶层键（如页面上认作保活时的 keepalive），sid 给了就改这一台的 [[fleet.servers]] 块
    （如保活守护的开关 guard、借用），host 给了就改这台自用主机的 [[hosts]] 块（如约定归还）；只动这几行，why 进记录。"""
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    if host and keys.get("borrow_until"):
        ensure_not_maintaining(host)
    b = [x for x in _blocks(lines, "[[fleet.servers]]") if x[2] == sid] if sid else \
        [x for x in _blocks(lines, "[[hosts]]") if x[2] == host] if host else _blocks(lines, "[fleet]")
    if not b:
        raise ConfigError(f"{p} 里没有 {f'组内服务器 {sid}' if sid else f'主机 {host}' if host else '[fleet] 段'}")
    s, end, _ = b[0]
    return _write_checked(p, "".join(lines[:s + 1] + _set_keys(lines[s + 1:end], keys) + lines[end:]), why)


FLEET_AUTO_DEFAULTS = {
    "auto_relogin": True, "auto_relogin_lead_h": 12, "auto_relogin_cool_min": 30,
    "pool_auto_renew": True,
    "auto_renew": False, "auto_renew_h": 24, "auto_renew_drain_h": 2,
    "force_warn_min": 60, "grace_stop_min": 40, "force_renew_min": 30,
    "auto_renew_ignore_mine_lw": False,
    "auto_recover": False, "auto_recover_min": 3, "auto_recover_cool_min": 30,
}
FLEET_AUTO_BOOLS = ("auto_relogin", "pool_auto_renew", "auto_renew", "auto_renew_ignore_mine_lw", "auto_recover")
FLEET_AUTO_NUMS = (
    ("auto_relogin_lead_h", 1, 24, "临期自动续登提前量（小时）"),
    ("auto_relogin_cool_min", 5, 240, "异地互踢续登冷却（分钟）"),
    ("auto_renew_h", 1, 72, "温和自动续租窗口（小时）"),
    ("auto_renew_drain_h", 0.5, 12, "硬排空提前量（小时）"),
    ("force_warn_min", 0, 360, "临期强续预警（分钟）"),
    ("grace_stop_min", 0, 360, "强续前优雅停（分钟）"),
    ("force_renew_min", 0, 180, "临期强续门槛（分钟）"),
    ("auto_recover_min", 1, 60, "自动拉起连续失联门槛（分钟）"),
    ("auto_recover_cool_min", 5, 240, "自动拉起核对冷却（分钟）"),
)
FLEET_AUTO_KEYS = (*FLEET_AUTO_BOOLS, *(k for k, *_ in FLEET_AUTO_NUMS))


@_hosts_edit
def set_fleet_auto(vals: dict, why: str | None = None, by: str | None = None) -> dict:
    """原子更新主机清单 [fleet] 段的自动续租与异常停机自动拉起配置（唯一实现，#323/#908）：
    - 走 HOSTS_LOCK，保留全部注释、其他配置段与 [fleet] 下其余键；
    - 已有键原地替换、缺键插到 [fleet] 块顶层、缺 [fleet] 段安全追加；
    - 严格校验类型、范围与窗口先后约束（force_renew_min <= grace_stop_min <= min(force_warn_min, auto_renew_h * 60)、auto_renew_drain_h <= auto_renew_h），非法值抛 ConfigError。"""
    if not isinstance(vals, dict) or not vals:
        raise ConfigError("没有要修改的自动运维设置")
    bad = [k for k in vals if k not in FLEET_AUTO_KEYS]
    if bad:
        raise ConfigError(f"不认识的自动运维设置项：{'、'.join(str(x) for x in bad)}")
    clean: dict = {}
    for bk in FLEET_AUTO_BOOLS:
        if bk in vals:
            v = vals[bk]
            if not isinstance(v, bool):
                raise ConfigError(f"{bk} 要是布尔值（true 或 false）")
            clean[bk] = v
    for k, lo, hi, label in FLEET_AUTO_NUMS:
        if k in vals:
            v = vals[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ConfigError(f"{label}（{k}）要是 {lo}–{hi} 之间的数字")
            if not lo <= v <= hi:
                raise ConfigError(f"{label}（{k}）要在 {lo}–{hi} 之间，当前为 {v}")
            clean[k] = int(v) if isinstance(v, float) and v.is_integer() else v
    p = hosts_file()
    raw = _read_toml(p) if p.exists() else {}
    raw_fleet = raw.get("fleet") or {}
    cur = {**FLEET_AUTO_DEFAULTS, **{k: v for k, v in raw_fleet.items() if k in FLEET_AUTO_KEYS}}
    merged: dict[str, float] = {**cur, **clean}
    win_min = merged["auto_renew_h"] * 60
    # 兼容历史未显式写 grace_stop_min / auto_renew_drain_h 的旧 hosts.toml：仅改动其它项时不因默认值与历史小窗口冲突而报错
    if "grace_stop_min" not in clean and "grace_stop_min" not in raw_fleet:
        fw, fr = merged["force_warn_min"], merged["force_renew_min"]
        if fw == 0 or win_min == 0:
            merged["grace_stop_min"] = 0
        else:
            cap = min(fw, win_min)
            if merged["grace_stop_min"] > cap or merged["grace_stop_min"] < fr:
                merged["grace_stop_min"] = cap if cap >= fr else 0
    if "auto_renew_drain_h" not in clean and "auto_renew_drain_h" not in raw_fleet:
        if merged["auto_renew_h"] > 0 and merged["auto_renew_drain_h"] > merged["auto_renew_h"]:
            merged["auto_renew_drain_h"] = merged["auto_renew_h"]
    if merged["force_renew_min"] > merged["force_warn_min"]:
        raise ConfigError(f"临期强续门槛（{merged['force_renew_min']} 分钟）不能大于临期强续预警（{merged['force_warn_min']} 分钟）")
    if merged["grace_stop_min"] > 0:
        if merged["grace_stop_min"] < merged["force_renew_min"]:
            raise ConfigError(f"强续前优雅停（{merged['grace_stop_min']} 分钟）不能小于临期强续门槛（{merged['force_renew_min']} 分钟）")
        if merged["force_warn_min"] > 0 and merged["grace_stop_min"] > merged["force_warn_min"]:
            raise ConfigError(f"强续前优雅停（{merged['grace_stop_min']} 分钟）不能大于临期强续预警（{merged['force_warn_min']} 分钟）")
        if merged["grace_stop_min"] > win_min:
            raise ConfigError(
                f"强续前优雅停（{merged['grace_stop_min']} 分钟）不能大于温和自动续租窗口（{merged['auto_renew_h']} 小时 = {win_min:g} 分钟）"
            )
    if merged["auto_renew_h"] > 0 and merged["auto_renew_drain_h"] > merged["auto_renew_h"]:
        raise ConfigError(f"硬排空提前量（{merged['auto_renew_drain_h']} 小时）不能大于温和自动续租窗口（{merged['auto_renew_h']} 小时）")
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    b = _blocks(lines, "[fleet]")
    if b:
        s, end, _ = b[0]
        new_lines = lines[:s + 1] + _set_keys(lines[s + 1:end], clean, p) + lines[end:]
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        sep = ["\n"] if lines and lines[-1].strip() else []
        new_lines = lines + sep + ["[fleet]\n"] + _set_keys([], clean, p)
    p.parent.mkdir(parents=True, exist_ok=True)
    msg = why or (f"{by} 修改自动运维设置" if by else "修改自动运维设置")
    _write_checked(p, "".join(new_lines), msg, ev={"who": by} if by else None)
    return merged


@_hosts_edit
def add_mine_host(hid: str, job: str, ssh: str, port: int, pool: str, label: str | None = None,
                  holder: str | None = None, *, update_label: bool = False) -> tuple[Path, str]:
    """看板把一台换给自己或一键纳管自有平台作业：主机清单里有同一 ssh 与端口、已归还的自用主机就恢复它，否则照抄一台自用主机
    （写了 platform_job 的，连同 worker、保活检查等）加一块，改 id、label、ssh、port、platform_job、platform_pool。返回 (文件, 主机 id)。"""
    from .fleet import host_holder, legacy_person                # fleet 在上层 import 本模块
    p = hosts_file()
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    raw = _read_toml(p) if p.exists() else {}
    hosts = raw.get("hosts", [])
    fleet = raw.get("fleet")
    fleet_server_ids = {str(x.get("id")) for x in (fleet or {}).get("servers") or [] if x.get("id") is not None}
    keys = {"returned": None, "platform_holder": holder, "platform_job": job, "platform_pool": pool, "borrow_until": None, "borrow_from": None}   # 上次借来时的约定不带过来

    def inherited_users(source: dict) -> list[str] | None:
        from .users import resolve_accounts
        if holder is not None and (host_holder(source, fleet) or "").casefold() != holder.casefold():
            return None
        current = source.get("users")
        if not isinstance(current, list):
            return None
        valid, _ = resolve_accounts(current)
        return valid or None

    for s, end, bid in _blocks(lines, "[[hosts]]"):
        h = next((x for x in hosts if str(x.get("id")) == bid), {})
        if h.get("ssh") == ssh and int(h.get("port") or 22) == int(port):
            if not h.get("returned"):
                raise ConfigError(f"{p} 里已有在用的主机 {bid}（{ssh}:{port}）")
            if bid in fleet_server_ids:
                raise ConfigError(f"{p} 里主机 id {bid} 已被组内服务器占用")
            keys["users"] = inherited_users(h)
            if update_label and label:
                keys["label"] = label
            updated = lines[:s + 1] + _set_keys(lines[s + 1:end], keys) + lines[end:]
            # 首次给旧主机写显式归属时，先把旧清单推断的人名固化。与主机改动同一次覆盖写。
            if holder is not None and not h.get("platform_holder") and fleet is not None and not fleet.get("me"):
                if original := legacy_person(fleet):
                    start, end, _ = _blocks(updated, "[fleet]")[0]
                    updated[start + 1:end] = _set_keys(updated[start + 1:end], {"me": original})
            out = _write_checked(p, "".join(updated), f"{bid} 换给自己，恢复成自用主机")
            _clear_host_probe_cache(cast(str, bid))
            return out, cast(str, bid)
    if hid in fleet_server_ids:
        raise ConfigError(f"{p} 里主机 id {hid} 已被组内服务器占用")
    if any(str(x.get("id")) == hid for x in hosts):
        raise ConfigError(f"{p} 里已有主机 {hid}")
    tpl = sorted((b for b in _blocks(lines, "[[hosts]]") if any(str(x.get("id")) == b[2] and x.get("platform_job") for x in hosts)),
                 key=lambda b: bool(next(x for x in hosts if str(x.get("id")) == b[2]).get("returned")))
    if not tpl:
        raise ConfigError(f"{p} 里没有自用主机（写了 platform_job 的 [[hosts]]）可照抄")
    s, end, _ = tpl[0]
    template = next(x for x in hosts if str(x.get("id")) == tpl[0][2])
    keys["users"] = inherited_users(template)
    block = _set_keys(lines[s + 1:end], {"id": hid, "label": label or hid, "ssh": ssh, "port": int(port), **keys})
    block = [l for l in block if not re.match(r"\s*#", l)]               # 照抄的整行注释是原主机的，不带过来
    new = ["\n", f"# {label or hid}：看板换给自己时加的（照抄 {tpl[0][2]}）\n", "[[hosts]]\n"] + block
    at = max(e for _, e, _ in _blocks(lines, "[[hosts]]"))
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    out = _write_checked(p, "".join(lines[:at] + new + (["\n"] if at < len(lines) and lines[at].strip() else []) + lines[at:]), f"{hid} 换给自己，加成自用主机")
    _clear_host_probe_cache(hid)
    return out, hid


# 页面上能改的项目配置（#122）：顶层键与 [alerts] 的阈值，(说法, 单位, 下限, 上限, 缺省)；整数的写成整数。
# 缺省值 load 照它补，取值范围 set_project 照它查；页面经 serve.cfg_info 的 spec 取这两张表（#133），不另抄一份
PROJ_KEYS = {"title": ("标题", "", None, None, "实验监控"), "interval": ("采集间隔", "秒", 30, 3600, 120), "refresh": ("页面刷新", "秒", 10, 3600, 60),
             "hide_done_hours": ("车道收起", "小时", 1, 720, 24), "auto_groups": ("自动归组", "", None, None, True)}
ALERT_KEYS = {"gpu_idle_util": ("GPU 空闲线", "%", 0, 100, 5.0), "gpu_idle_min": ("GPU 空闲多久告警", "分钟", 1, 1440, 15),
              "stale_min": ("数据多久算过期", "分钟", 1, 1440, 5), "log_silent_min": ("日志多久没更新告警", "分钟", 0, 1440, 0)}
INT_KEYS = {"interval", "refresh", "gpu_idle_min", "stale_min", "log_silent_min"}
STALE_RUNS, STALE_PAD_S = 3, 60        # 数据过期至少等这么多次采集，再加这么多秒余量（stale_limit）


def stale_limit(interval: float, stale_min: float) -> float:
    """项目快照多久没更新算过期（秒）：max(3×采集间隔, stale_min 分钟) + 1 分钟。labmon wait 的 collector_stale、项目页顶栏标红、
    「项目配置」那一行的说法都按它（项目快照的 thresholds.stale_s、serve.cfg_info 的 stale）；interval 取 monitor.toml 的。"""
    return max(STALE_RUNS * interval, stale_min * 60) + STALE_PAD_S
TITLE_MAX, LABEL_MAX = 60, 40          # 标题、计划项与里程碑名字的最多字数
# 自动归组（auto_groups）：不属于任何 [[groups]] 的任务按名字前缀（第一个 _ 或 - 及之前，如 x5_）成组，组 id 就是这个前缀。
# collect._group_of 按它归组；set_project 把自动组写成 [[groups]] 时按它认 id（#150）


def cfg_spec() -> dict:
    """页面上能改的项的说法、单位、范围、是否整数、缺省（serve.cfg_info 的 spec，页面按它画档位、当场校验）。"""
    spec = {k: {"name": n, "unit": u, "lo": lo, "hi": hi, "int": k in INT_KEYS, "dft": d} for k, (n, u, lo, hi, d) in {**PROJ_KEYS, **ALERT_KEYS}.items()}
    spec["title"]["max"] = TITLE_MAX
    spec["label"] = {"name": "名字", "max": LABEL_MAX}
    return spec


def _proj_val(k: str, v: str | float, spec: tuple) -> str | bool | int | float:
    """页面提交的一项换成要写的值，不对抛 ConfigError。"""
    name, unit, lo, hi = spec[:4]
    if k == "title":
        v = str(v or "").strip()
        if not v or len(v) > TITLE_MAX:
            raise ConfigError(f"标题不能空，最多 {TITLE_MAX} 个字", k)
        return v
    if k == "auto_groups":
        if not isinstance(v, bool):
            raise ConfigError("自动归组只能开或关", k)
        return v
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{name}要填数：{v!r}", k) from None
    if not lo <= x <= hi:
        raise ConfigError(f"{name}要在 {lo}–{hi} {unit}之间", k)
    if k in INT_KEYS:
        if x != int(x):
            raise ConfigError(f"{name}要填整数", k)
        return int(x)
    return int(x) if x == int(x) else x


def _append_blocks(lines: list[str], head: str, rows: list[dict]) -> list[str]:
    """在最后一个 head 块后面（没有就在文件末尾）接上新块，每块一个空行隔开，键按 rows 里的先后写（值的写法同 _set_keys）。"""
    if not rows:
        return lines
    bl = _blocks(lines, head)
    at = bl[-1][1] if bl else len(lines)
    new = [x for kv in rows for x in ["\n", head + "\n"] + [f"{k} = {_toml_val(v)}\n" for k, v in kv.items()]]
    if not bl and (not lines or not lines[-1].strip()):
        new = new[1:]
    return lines[:at] + new + lines[at:]


def _move_groups(lines: list[str], order: list[str], colors: dict) -> list[str]:
    """[[groups]] 各块按 order（计划项 id）重排：第 n 个块的位置放新顺序的第 n 块，块之间的空行、注释与别的段不动。
    没写 color 的补上此刻的颜色，免得缺省按顺序取的调色板跟着顺序变。order 要正好是现有的这些 id。"""
    bl = _blocks(lines, "[[groups]]")
    if sorted(order) != sorted(b[2] for b in bl if b[2]):
        raise ConfigError("计划项对不上 monitor.toml 里的 [[groups]]（刚被改过？刷新页面再试）", "groups")
    if order == [b[2] for b in bl]:
        return lines
    segs = {}
    for s, end, gid in bl:
        block = lines[s:end]
        if not any(re.match(r"\s*color\s*=", l) for l in block[1:]) and colors.get(gid):
            block = block[:1] + _set_keys(block[1:], {"color": colors[gid]})
        segs[gid] = block
    # 块按位置一一换成新顺序的块：块之间原有的空行、注释、别的段都留在原处
    out, at = [], 0
    for (s, end, _), gid in zip(bl, order):
        out += lines[at:s] + segs[gid]
        at = end
    return out + lines[at:]


@_hosts_edit
def set_project(
    path: str | Path,
    changes: dict,
    why: str | None = None,
    ev: dict | None = None,
    *,
    project_color: str | None = None,
    total_groups: int | None = None,
) -> list[str]:
    """页面上改项目的 monitor.toml（#122）：只改相关的行、保留注释，改完按 load 整套校验再原子写入，记一条配置改动。
    changes 可有 PROJ_KEYS 里的顶层键、alerts {ALERT_KEYS 里的}、groups [{id, label, color（可选，#rrggbb）}]（按新顺序；带 auto: true 与 color 的是自动归出的组，
    写成新的 [[groups]]：id 与 prefix 都是它的前缀，#150）、markers [{date, label}]（整组换掉）。
    出错抛的 ConfigError 带 field（出错的那一项），页面标到那一行。
    返回逐项说明（没变的不算）；什么都没变返回 []、不写。id、out_dir、[[hosts]]、[[queues]] 与写明计划项的归组规则不在这里改。"""
    p = Path(path).expanduser().resolve()
    old = p.read_text(encoding="utf-8")
    cfg = load(p, old)
    lines, said = old.splitlines(keepends=True), []
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    bad = [k for k in changes if k not in PROJ_KEYS and k not in ("alerts", "groups", "markers")]
    if bad:
        raise ConfigError(f"页面上不能改 {'、'.join(bad)}", bad[0])
    top = {}
    for k in [k for k in PROJ_KEYS if k in changes]:                  # 说明按固定顺序，不随页面交上来的先后
        v = _proj_val(k, changes[k], PROJ_KEYS[k])
        if v != cfg.get(k):
            top[k] = v
            name, unit = PROJ_KEYS[k][:2]
            f = lambda x: ("开" if x else "关") if k == "auto_groups" else f"{x}{(' ' + unit) if unit else ''}"   # noqa: E731
            said.append(f"{name} {f(cfg.get(k))} → {f(v)}")
    if top:
        lines = _set_keys(lines, top, p)
    al = {}
    ch = changes.get("alerts") or {}
    bad = [k for k in ch if k not in ALERT_KEYS]
    if bad:
        raise ConfigError(f"页面上不能改告警的 {'、'.join(bad)}", bad[0])
    for k in [k for k in ALERT_KEYS if k in ch]:
        v = _proj_val(k, ch[k], ALERT_KEYS[k])
        if v != cfg["alerts"].get(k):
            al[k] = v
            name, unit = ALERT_KEYS[k][:2]
            said.append(f"{name} {cfg['alerts'].get(k)} → {v} {unit}")
    if al:
        b = _blocks(lines, "[alerts]")
        if b:
            s, end, _ = b[0]
            lines = lines[:s + 1] + _set_keys(lines[s + 1:end], al, p) + lines[end:]
        elif any(re.match(r"\s*alerts\s*=", l) for l in lines):
            raise ConfigError(f"{p} 里 alerts 写成了内联表，改成 [alerts] 段再在页面上改", next(iter(al)))
        else:
            lines += ["\n", "[alerts]\n"] + _set_keys([], al, p)
    if "groups" in changes:
        gs = [(str(g.get("id")), str(g.get("label") or "").strip(), g.get("color"), bool(g.get("auto"))) for g in changes["groups"] or []]
        now, add = {g["id"]: g for g in cfg["groups"]}, []
        pcol = effective_project_color(cfg, {cfg["id"]: project_color} if project_color else None)
        ntotal = len(cfg["groups"]) if total_groups is None else total_groups
        for gid, label, color, auto in gs:
            if not label or len(label) > LABEL_MAX:
                raise ConfigError(f"计划项的名字不能空，最多 {LABEL_MAX} 个字", "groups")
            if color is not None and not COLOR_RE.fullmatch(str(color)):
                raise ConfigError(f"计划项的颜色要写成 #rrggbb：{color!r}", "groups")
            if auto:                 # 自动归出的组写成 [[groups]]（#150）：id 即前缀，钉住此刻的颜色
                if gid in now or any(a["id"] == gid for a in add):
                    raise ConfigError(f"计划项 {gid} 已经写在 monitor.toml 里了（刚被改过？刷新页面再试）", "groups")
                if not AUTO_GROUP_RE.fullmatch(gid) or color is None:
                    raise ConfigError(f"{gid!r} 不是自动归出的计划项（要带前缀与颜色）", "groups")
                add.append({"id": gid, "label": label, "prefix": gid, "color": str(color)})
                continue
            if gid not in now:
                raise ConfigError(f"monitor.toml 里没有计划项 {gid}（刚被改过？刷新页面再试）", "groups")
            eff_old, _ = effective_group_color(now[gid], ntotal, pcol)
            kv = {"label": label} if label != now[gid]["label"] else {}
            if color is not None and str(color).lower() != eff_old.lower():
                kv["color"] = str(color)
            if kv:
                s, end, _ = next(b for b in _blocks(lines, "[[groups]]") if b[2] == gid)
                lines = lines[:s + 1] + _set_keys(lines[s + 1:end], kv, p) + lines[end:]
                if "label" in kv:
                    said.append(f"计划项 {gid} 改名 {now[gid]['label']} → {label}")
                if "color" in kv:
                    said.append(f"计划项 {label} 换色 {eff_old} → {kv['color']}")
        order = [gid for gid, _, _, _ in gs]
        # [[groups]] 的先后也是归组匹配的先后：写明组要是用 prefix、又以新组的前缀开头，新组排在它前面就会抢走它的任务（match 的判断不了，同写明组之间换顺序）
        pos = {gid: i for i, gid in enumerate(order)}
        for a in add:
            hit = next((g for g in cfg["groups"] if str(g.get("prefix", "")).startswith(a["id"]) and pos.get(g["id"], -1) > pos[a["id"]]), None)
            if hit:
                raise ConfigError(f"自动组 {a['label']} 排在 {hit['label']} 前面会把它的任务（前缀 {hit['prefix']}）归过来：放到它后面再保存", "groups")
        if add:
            lines = _append_blocks(lines, "[[groups]]", add)
            said += [f"自动归出的计划项 {a['label']} 写成 [[groups]]（prefix = {a['prefix']}，颜色 {a['color']}）" for a in add]
        if order != [g["id"] for g in cfg["groups"]] + [a["id"] for a in add]:
            lines = _move_groups(lines, order, {g["id"]: effective_group_color(g, ntotal, pcol)[0] for g in cfg["groups"]})
            said.append("计划项顺序改成 " + "、".join(label for _, label, _, _ in gs))
    if "markers" in changes:
        ms = []
        for m in changes["markers"] or []:
            d, label = str(m.get("date") or "").strip().replace("T", " "), str(m.get("label") or "").strip()
            if parse_time(d) is None:
                raise ConfigError(f"里程碑日期格式不对：{d or '没填'}（YYYY-MM-DD 或 YYYY-MM-DD HH:MM）", "markers")
            if len(label) > LABEL_MAX:
                raise ConfigError(f"里程碑名字最多 {LABEL_MAX} 个字", "markers")
            ms.append((d, label or d))
        was = [(m["date"], m["label"]) for m in cfg["markers"]]
        if ms != was:
            lines = _set_markers(lines, ms)
            said.append("里程碑改成 " + ("、".join(f"{d} {lb}" if lb != d else d for d, lb in ms) if ms else "没有"))
    if not said:
        return []
    _write_checked(p, "".join(lines), why or f"看板页面上改了 {cfg['id']} 的 monitor.toml：" + "；".join(said),
                   {"host": None, "hosts": None, "project": cfg["id"], **(ev or {})}, check=lambda t: load(p, t))
    return said


def _set_markers(lines: list[str], ms: list[tuple[str, str]]) -> list[str]:
    """[[markers]] 整组换成 ms：已有的块逐个改 date、label（多的删掉，连同前面紧挨着的空行），不够的接在最后一块后面（没有就加在文件末尾）。"""
    bl = _blocks(lines, "[[markers]]")
    for s, end, _ in reversed(bl[len(ms):]):             # 先删多的（从后往前），再改留下的：改块会插行，删的不能按改前的行号（Codex 审查 #128）
        while s > 0 and not lines[s - 1].strip():
            s -= 1
        lines = lines[:s] + lines[end:]
    bl = _blocks(lines, "[[markers]]")
    for (s, end, _), (d, label) in reversed(list(zip(bl, ms))):
        lines = lines[:s + 1] + _set_keys(lines[s + 1:end], {"date": d, "label": label}) + lines[end:]
    return _append_blocks(lines, "[[markers]]", [{"date": d, "label": label} for d, label in ms[len(bl):]])


def _norm_host(h: dict) -> dict:
    """项目里的一台主机补全（load 与 with_queues 共用）：缺省值、归还时刻、挂载点、自定义检查。"""
    h = host_defaults(h)
    h.setdefault("ssh", None)            # 缺省即本机：直接用本机 Python 跑探针
    # 已归还（借来的机器还回去了）：不再连接、不报这台机器的告警；值为归还时刻（epoch 秒，清单里写的文字经 parse_time），页面据此标注
    raw = h.get("returned")
    h["returned"] = parse_time(raw) if raw else None
    if raw and h["returned"] is None:        # 认不出就报错，不然这台会被当成在用、又去连
        raise ConfigError(f"主机 {h['id']} 的 returned「{raw}」认不出：写成 2026-11-04 18:40 这样")
    h["mounts"] = [m if isinstance(m, dict) else {"path": m} for m in h.get("mounts", [])]
    for m in h["mounts"]:
        m.setdefault("label", m["path"])
    for c in h.setdefault("checks", []):
        if "id" not in c or "cmd" not in c:
            raise ConfigError(f"主机 {h['id']} 的 [[hosts.checks]] 需要 id 与 cmd")
        c.setdefault("label", c["id"])
        c.setdefault("detail", [])
    return h


def _norm_queue(q: dict, hosts: list[dict], hide: float = 24, *, snap: dict | None = None) -> dict:
    """一条队列补全（load 与 with_queues 共用）：自动发现、缺省值、所在主机、已归还时经哪台代读（_reader）。
    hide：项目顶层的 hide_done_hours（队列自己没写时用它，缺省 24）。"""
    if "id" not in q:
        raise ConfigError("[[queues]] 缺 id")
    q = dict(q)
    # root 或 jobs 含通配符：自动发现，每个匹配的清单一条车道。车道名由采集时按主机编号（collect._lane_specs），
    # label 只是可选的用途（实验之外的角色，如“训练方”），不写实验名
    q["discover"] = any(c in str(q.get("root", "")) + str(q.get("jobs", "")) for c in "*?[")
    q.setdefault("hide_done_hours", hide)    # 不是 monitor.toml 写明的车道：没有在跑与排队的、这么久没有活动就收起（collect._quiet）
    q.setdefault("type", "gpu_queue")
    q.setdefault("host", hosts[0]["id"])      # 项目里写的 host 已在 _resolve_hosts 转成字符串
    if q["host"] not in [h["id"] for h in hosts]:
        raise ConfigError(f"队列 {q['id']} 的 host={q['host']} 既不在 [[hosts]] 里，也不在 {hosts_file()} 里")
    q["read_via"] = _reader(q, hosts, snap)
    return q


def with_queues(cfg: dict, queues: list[dict], owner: object = _UNSET,
                scope_hosts: list[str] | None = None, extra_hosts: set[str] | None = None, *, snap: dict | None = None) -> dict:
    """项目配置换一组队列（collect.reg_queues 按 worker 登记拼的），返回新配置、不改原来的：队列用到、项目里还没有的主机
    从用户级主机清单取（同 _resolve_hosts，他人 member_auto 按项目主人降级为已归还态，#244），已在的主机不动；队列在已归还的主机上、项目里又没有能代读它的在用主机时，
    也从清单里补一台（_reader 的规则）；队列补全同 load（主机换了，代读的主机跟着重算）。用户级主机清单里也没有的主机，它的队列丢掉。
    算力池里的登记（host 为 POOL，#24）：补一台合成主机 {id: pool, pool: true}（不探测），代读它的在用主机项目里没有时补进来、标 reader_only；
    域 domain 的共享清单（#671 B4）同样补一台 {id: domain, pool: true}，worker_home 取项目的域登记所在的那块盘（collect.reg_queues 带的 reg_home，一个项目只在一块盘上）。
    scope_hosts 非 None 时（#417）：按项目级可用算力范围（projects.compute_scope）唯一收口——范围内主机按 scope_hosts 顺序补全并前置，
    不在范围内但仍有队列或仍在跑跨机任务（extra_hosts）的主机保留并标 out_of_scope=True（仅代读的标 reader_only=True），无队列的历史僵尸主机直接丢弃。"""
    eff_owner = _project_owner(cfg.get("id"), owner)
    hosts = [_norm_host(project_host_for_owner(h, eff_owner)) if is_other_private_host(h, eff_owner) else h for h in cfg["hosts"]]
    ids = {h["id"] for h in hosts}
    pool: list = []                                   # 用户级主机清单里、项目还没有的主机（补全过），要用时才读

    def more() -> list:
        if not pool:
            pool.extend(_norm_host(_merge_host(project_host_for_owner(h, eff_owner), {})) for h in user_hosts() if "id" in h and str(h["id"]) not in ids)
        return [h for h in pool if h["id"] not in ids]

    def add(hid: str) -> None:
        h = next((x for x in more() if x["id"] == hid), None)
        if h:
            hosts.append(h)
            ids.add(hid)
    if scope_hosts is not None:
        for hid in scope_hosts:
            if hid not in ids:
                add(hid)
    if extra_hosts:
        for hid in sorted(extra_hosts):
            if hid not in ids:
                add(hid)
    for q in queues:
        if q.get("host") is not None and q["host"] not in ids:
            add(q["host"])
    pm = {}
    if any(is_pool_id(q.get("host")) for q in queues):
        try:
            pm = pools()
        except ConfigError:
            pm = {}
    for phid in list(dict.fromkeys(q["host"] for q in queues if is_shared_host(q.get("host")) and q["host"] not in ids)):
        if phid == DOMAIN:
            # 一个项目的域登记只在一块盘上（pool.domain_home 在 queue new、worker add、搬进域时守住，#699）：collect.reg_queues 按本轮看到的登记
            # 把项目的域车道都标成这块盘（换盘后留着的旧车道不决定）。分在几块盘上只会是快照没跟上时两次新建撞在一起，各项操作都报 409；这里取排在前面的那块，不随车道顺序变
            home = min((cast(str, q["reg_home"]) for q in queues if q.get("host") == DOMAIN and q.get("reg_home")), default=None)
            if not home:
                continue
            hosts.append(_norm_host({"id": DOMAIN, "label": DOMAIN_LABEL, "pool": True, "pool_id": DOMAIN, "worker_home": home}))
        else:
            p = next((x for x in pm.values() if x["host_id"] == phid), None)
            home = p["worker_home"] if p else pool_home(phid)
            if not home:
                continue
            lbl = p["label"] if p else (POOL_LABEL if phid == POOL else phid)
            hosts.append(_norm_host({"id": phid, "label": lbl, "pool": True, "pool_id": p["id"] if p else pool_id_of(phid), "worker_home": home}))
        ids.add(phid)
        if _reader({"host": phid}, hosts) is None and (readers := home_candidates(home, [h for h in more() if not h["returned"]], snap=snap)):
            r = readers[0]
            hosts.append(dict(r, reader_only=True))   # 不是本项目的主机，只替池代读：不进项目快照（collect._hosts）
            ids.add(r["id"])
    for q in queues:
        if q.get("host") in ids and next(h for h in hosts if h["id"] == q["host"])["returned"] and _reader(q, hosts) is None:
            r = _reader(q, hosts + more())
            if r:
                add(r)
    norm_qs = [_norm_queue(q, hosts, cfg["hide_done_hours"], snap=snap) for q in queues if q.get("host") is None or q["host"] in ids]
    if scope_hosts is not None:
        by_id = {h["id"]: h for h in hosts}
        q_hosts = {q["host"] for q in norm_qs if q.get("host")}
        via_hosts = {q["read_via"] for q in norm_qs if q.get("read_via")}
        ordered: list[dict] = []
        seen: set[str] = set()
        for hid in scope_hosts:
            if hid in by_id and hid not in seen:
                h = {k: v for k, v in by_id[hid].items() if k not in ("reader_only", "out_of_scope")}
                ordered.append(h)
                seen.add(hid)
        for h in hosts:
            hid = h["id"]
            if hid in seen:
                continue
            if h.get("pool") or h.get("ephemeral"):
                ordered.append(h)
                seen.add(hid)
            elif hid in q_hosts or (extra_hosts and hid in extra_hosts):
                ordered.append({**{k: v for k, v in h.items() if k != "reader_only"}, "out_of_scope": True})
                seen.add(hid)
        for hid in via_hosts:
            if hid in by_id and hid not in seen:
                ordered.append({**{k: v for k, v in by_id[hid].items() if k != "out_of_scope"}, "reader_only": True})
                seen.add(hid)
        hosts = ordered
    return dict(cfg, hosts=hosts, queues=norm_qs)


def sources(cfg: dict) -> list[str]:
    """决定这份配置内容的文件：项目配置，以及用到的用户级主机清单（服务据此判断要不要重读）。"""
    return [cfg["config_path"]] + ([cfg["hosts_file"]] if cfg.get("hosts_file") else [])


def done_key(src: str) -> str:
    """done_when 指的文件在登记目录 files/ 下的位置（#161）：monitor.toml 里写的相对路径原样用；带根分隔符或盘符、~ 开头、带 .. 的换成 _abs/<哈希>-<文件名>，不会写出 files/。"""
    anchored = has_path_anchor(src)
    path = norm_path(src) if anchored else src
    p = PureWindowsPath(path) if is_win_relative(src) else PurePosixPath(path)
    if src.startswith("~") or anchored or ".." in p.parts or not p.parts:
        return f"_abs/{hashlib.sha1(src.encode()).hexdigest()[:10]}-{p.name or 'file'}"
    return str(p)


def done_files(cfg: dict) -> list[str]:
    """配置里 done_when 用到的文件（monitor.toml 里写的原文，去重保序）：随 labmon project push 上传的就是这些。"""
    return list(dict.fromkeys(g["done_when"]["src"] for g in cfg.get("groups", []) if g.get("done_when")))


def _proj_id(cfg: dict, base: Path) -> str:
    """项目 id：看板地址 /p/<id>/、登记目录名，也是 worker 的项目名（worker add --project、pause、focus）；没写时沿用以前的缺省：out_dir 的目录名，再没有是 default。"""
    od = cfg.get("out_dir")
    return str(cfg.get("id") or (Path(_expand(str(od), base)).name if od else "default"))


def brief(path: str | Path, text: str | None = None) -> ProjectBrief:
    """命令行在项目目录里读本地这份 monitor.toml（#162）：只做 TOML 解析，取项目 id、采集间隔、stale_min（wait 连不上看板多久提示一次、连回来报 server_back，
    与 collector_stale 同一门槛）与 done_when 的文件 {monitor.toml 里写的路径: 本地路径}。不做整套校验：那要用户级主机清单，只在看板服务那边（load）；
    推上去由服务端校验。语法不对抛 ConfigError；类型不对的取缺省、不抛（id 照样 str 一下）。"""
    path = Path(path).expanduser().resolve()
    try:
        d = _read_toml(path) if text is None else tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"读不了配置 {path}：{e}") from e
    al = cast(dict, d.get("alerts")) if isinstance(d.get("alerts"), dict) else {}
    num = lambda v, k: v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else k[4]   # noqa: E731
    done = {}
    for g in cast(list, d.get("groups")) if isinstance(d.get("groups"), list) else []:     # 类型不对的不在这里抛：推上去由看板校验（400，wait 当一条推不上报）
        dw = g.get("done_when") if isinstance(g, dict) else None
        if isinstance(dw, dict) and dw.get("file"):
            done[str(dw["file"])] = _expand(str(dw["file"]), path.parent)
    return {"id": _proj_id(d, path.parent), "interval": num(d.get("interval"), PROJ_KEYS["interval"]),
            "stale_min": num(al.get("stale_min"), ALERT_KEYS["stale_min"]), "done": done}


def load(path: str | Path, text: str | None = None, files: Path | None = None, owner: object = _UNSET) -> dict:
    """读项目配置并补全缺省值、校验（不对抛 ConfigError）。text 给了就按它、不读文件（页面上改配置、推上来的配置先校验文本）。
    files：看板上登记的项目（projects.load_cfg）给 files/ 目录，done_when 的文件取那里的（done_key）；不给按配置文件所在目录找（项目目录里的工作副本）。
    owner：项目主人（缺省按项目 id 查 users.owner_of，供 _resolve_hosts 隔离他人 member_auto 主机）。
    out_dir 与 [local] 不再生效（#161：输出目录固定在登记目录的 out/；「本机」一栏 #164 删了）：读到了从配置里拿掉、记进 ignored，labmon check 提示。"""
    path = Path(path).expanduser().resolve()
    if text is None:
        cfg = _read_toml(path)
    else:
        try:
            cfg = tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"读不了配置 {path}：{e}") from e
    base = path.parent
    cfg["config_path"] = str(path)
    cfg["base_dir"] = str(base)
    cfg["id"] = _proj_id(cfg, base)
    _resolve_hosts(cfg, owner=owner)
    for k in ("title", "interval", "refresh", "hide_done_hours", "auto_groups"):   # 缺省值都在 PROJ_KEYS、ALERT_KEYS（页面经 cfg_info 的 spec 取同一份）
        cfg.setdefault(k, PROJ_KEYS[k][4])
    if "color" in cfg and cfg["color"] is not None:
        cfg["color"] = validate_project_color(cfg["color"], "color")
    else:
        cfg.pop("color", None)
    cfg["ignored"] = [k for k in ("out_dir", "local") if k in cfg]
    cfg.pop("out_dir", None)
    cfg.pop("local", None)
    cfg.setdefault("history_hours", 24)      # interval 采集间隔（秒）、refresh 页面自刷新间隔（秒）；hide_done_hours：不是 monitor.toml 写明的车道跑完这么久没动就收起，[[queues]] 里单条写的优先

    hosts = cfg["hosts"]
    queues = cfg.setdefault("queues", [])
    if not hosts and queues:                 # 不写主机的队列缺省在本机；[[queues]] 可选（车道按 worker 登记生成，collect.reg_queues），都没写时不补
        hosts.append({"id": "local"})
    hosts[:] = [_norm_host(h) for h in hosts]
    host_ids = [h["id"] for h in hosts]
    if len(set(host_ids)) != len(host_ids):
        raise ConfigError("主机 id 重复")
    queues[:] = [_norm_queue(q, hosts, cfg["hide_done_hours"]) for q in queues]
    if len({q["id"] for q in queues}) != len(queues):
        raise ConfigError("队列 id 重复")

    # auto_groups：不属于任何计划项的任务按名字前缀（第一个 _ 或 - 之前）自动归组
    for i, g in enumerate(cfg.setdefault("groups", [])):
        if "id" not in g or not ("prefix" in g or "match" in g):
            raise ConfigError("[[groups]] 需要 id，以及 prefix 或 match（正则）之一")
        g.setdefault("label", g["id"])
        if not g.get("color"):
            g["_color_default"] = True
            g["color"] = PALETTE[i % len(PALETTE)]
        dw = g.get("done_when")
        if dw:
            if "file" not in dw or "pattern" not in dw:
                raise ConfigError(f"计划项 {g['id']} 的 done_when 需要 file 与 pattern")
            dw["src"] = str(dw["file"])                   # monitor.toml 里写的原文（推的时候按它找本地文件、定 files/ 下的位置）
            dw["file"] = str(files / done_key(dw["src"])) if files is not None else _expand(dw["src"], base)

    # 里程碑（截稿日等）：画在时间线上，顶部指标块显示离下一个里程碑的余量。只写日期时取当天结束（23:59:59）
    for m in cfg.setdefault("markers", []):
        if "date" not in m:
            raise ConfigError("[[markers]] 需要 date（YYYY-MM-DD 或 YYYY-MM-DD HH:MM）")
        d = str(m["date"]).replace("T", " ")          # 也接受 TOML 原生日期 / 日期时间
        m["ts"] = parse_time(d)
        if m["ts"] is None:
            raise ConfigError(f"里程碑日期格式不对：{m['date']}")
        m["date"] = d
        m.setdefault("label", d)

    al = cfg.setdefault("alerts", {})
    for k, spec in ALERT_KEYS.items():       # log_silent_min >0 时：运行中任务的日志这么久没更新就告警
        al.setdefault(k, spec[4])
    return cfg


_CAPS_EXPORTS = frozenset({
    "CAP_PROFILES",
    "ENV_PATH_KEYS",
    "FEATURE_NEEDS",
    "HostCaps",
    "HostRuntime",
    "caps_from_dict",
    "caps_of_entry",
    "caps_to_dict",
    "feature_meta",
    "host_caps",
    "host_env",
    "host_env_sh",
    "host_features",
    "host_runtime",
    "host_tags",
    "host_unsupported",
    "render_caps_matrix_md",
    "supports",
})


def __getattr__(name: str) -> object:
    """转发 labmon.caps 唯一能力模型导出，避免 caps.py 导入 config.py 时循环依赖（#690 U1 / #704）。"""
    if name in _CAPS_EXPORTS:
        from . import caps as _caps
        return getattr(_caps, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
