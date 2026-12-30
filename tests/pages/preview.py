"""改页面时的离线预览：用页面测试的快照（snapshots.py）生成在线总览壳和项目页到临时目录（退出时删掉），起一个只读的静态服务看。

    python3.11 tests/pages/preview.py [--port 8799] [--kind normal|evil|sparse|dense|many|overdue|longq|moved|deps|ephemeral|ephemeral_par|scale|lite] [--as admin|public|user|empty] [--prefix /pfx]

不 ssh、不连平台、不发通知，不碰 8765 上的看板与 ~/.local/state/labmon（状态目录指到临时目录）。
目录布局照看板服务：/ 是工作台，/p/<项目>/ 是项目页，页面定时取的 /overview.json、/records.json、
/p/<项目>/snapshot.json、events.json 都放了同一份快照，取得到。没放的只有：
- 组内服务器详情 /fleet/<id>.json、/fleet/person/<名字>.json、/fleet/plan.json、/fleet/op.json：GET 返回 404，抽屉里的曲线与人员详情不出；
- 所有 POST（立即采集、续租、平台操作、改权重、登录、账号的操作）：返回 501，页面上提示“立即采集失败”之类。
浏览器控制台里只会有这几类 404 / 501，别的报错都是页面的问题。
看板账号（#160）：--as 定“我是谁”（admin 从内网入口来的管理员、public 从公网入口来的管理员、user 普通用户），在临时状态目录里建几个假账号、
会话与令牌，页面上的 ME、/api/me、/api/users（管理员）与普通用户看到的快照（users.view）都照看板服务的同一套函数出；/login 是登录页。
--prefix /pfx：照 TX 的 nginx 把整套挂在 /pfx/ 下（#165），看页面上的请求与链接是不是都留在前缀里（出了前缀的在控制台是 404）。
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

# 快照函数按名字取：labmon 要等 main 把 LABMON_STATE 指到临时目录后才导入（导入本模块不改环境、不建目录，测试也能直接调 build）
KINDS = {"normal": ("overview", "project", "records", "project_events"),
         "evil": ("overview_evil", "project_evil", "records_evil", "project_events_evil"),
         "sparse": ("overview_sparse", "project_sparse", "records", "project_events"),
         "trust": ("overview_timeline_trust", "project", "records", "project_events"),
         "dense": ("overview_dense", "project_dense", "records", "project_events"),
         "many": ("overview_dense", "project_many", "records", "project_events"),
         "overdue": ("overview", "project_overdue", "records", "project_events_overdue"),
         "longq": ("overview", "project_longq", "records", "project_events"),
         "moved": ("overview", "project_moved", "records", "project_events"),
         "deps": ("overview", "project_deps", "records", "project_events"),
         "par10": ("overview", "project_par10", "records", "project_events"),
         "shared": ("overview_shared", "project_shared", "records", "project_events"),
         "ephemeral": ("overview_ephemeral", "project_ephemeral", "records", "project_events"),
         "scale": ("overview_scale", "project_scale", "records", "project_events"),     # #650：时间线性能基准（40 台 × 8 卡约 2.4 万条占用、项目页 40 条车道）
         "lite": ("overview_lite", "project", "records", "project_events"),     # #603：/overview.json 的汇总形状（推演车道只带 end 与在跑的行、todo 只带 n）
         "profiles": ("overview_profiles", "project", "records", "project_events"),     # #690 U2+S5：10 类全档案主机快照（含 caps / tags）
         "multigpu": ("overview_multigpu", "project_multigpu", "records", "project_events"),     # #889 PR3：多卡主机、模型并行、异构混池与 8 卡机预览
         "pool_timeline": ("overview_pool_timeline", "project_shared", "records", "project_events"),     # #1081：总览共享清单时间线（物理行池预计、池待领泳道、去重队列数与受阻提示）
         "pool_backlog": ("overview_pool_backlog", "project_shared", "records", "project_events"),     # #1253：大积压共有算力池（260+ 多成员短任务 + 高排位 4 卡独占晚开跑任务，时间线视窗流式加载 + 等待表分页加载更多）
         "grab": ("overview_grab", "project", "records", "project_events"),     # #1098：目标池自动抢卡抽屉、待善后双机并存、熔断与卡片标记预览
         "recover": ("overview_recover", "project", "records", "project_events"),     # #1509：平台故障自动拉起 15s 侦测、满卡守候、保底回迁与独立策略抽屉预览
         "merge": ("overview_merge", "project", "records", "project_events"),     # #1508：同物理节点多台单卡合并多卡抽屉预览
         "colab": ("overview_colab", "project_ephemeral", "records", "project_events"),     # #1173：统一 Colab 独立页（单人/3人多人池、趋势过滤、离池Drive残留、尾日志抽屉）预览
         "colab_invite": ("overview_colab_invite", "project_ephemeral", "records", "project_events"),     # #1216：Colab 邀请确认、接受填邮箱、三分区成员管理与分级 Drive 共享预览
         "colab_auto_sync": ("overview_colab_auto_sync", "project_colab_auto_sync", "records", "project_events"),     # #1219：Colab 池自动三段 Drive 同步、排队阻塞、热卡多阶段与项目页本人 AI 优先取回入口预览
         "member_colors": ("overview_member_colors", "project_member_colors", "records", "project_events_member_colors"),     # #1235/#1251：双视角全站成员唯一高对比配色、项目锚定人主色、明文进度与无名灰斜纹对照预览
         "announcements": ("overview_announcements", "project_announcements", "records", "project_events"),     # #1291：全站公告三档顶栏横幅、系统暂停联动与三态管理抽屉预览
         "host_maint": ("overview_host_maint", "project", "records", "project_events"),     # #1369：主机优雅维护全状态（待重启风险、预约、排空、熔断与管理抽屉）双视角预览
         "vram_unacct": ("overview_vram_unacct", "project_vram_unacct", "records", "project_events"),     # #1443 PR 3b：逐卡显存归属（unknown / external / unavailable）同框对照预览
         "auth_scope": ("overview_auth_scope", "project_auth_scope_ro", "records", "project_events"),     # #1750 PR-2：管理员两层只读排障、他人项目抽屉与只读个人机/私有池预览
         "joint": ("overview_joint", "project_joint", "records", "project_events"),     # #1819 PR-4：同共享盘多算力池联合认领预览
         "per_host": ("overview_per_host", "project_per_host", "records", "project_events")}     # #1861 PR-2：清单单机并发上限预览


AS = {"admin": ("boss", "lan"), "public": ("boss", "public"), "user": ("amy", "lan"), "empty": ("carol", "lan")}     # --as：用哪个假账号、从哪个入口来


def _demo_avatar_png(rgb: tuple[int, int, int], size: int = 32) -> bytes:
    """生成纯标准库合成的圆形渐变 PNG 头像，仅用于离线预览（#458）。"""
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xffffffff
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    r, g, b = rgb
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            f = 0.78 + 0.22 * (x + y) / max(1, 2 * size - 2)
            rows.extend((min(255, int(r * f)), min(255, int(g * f)), min(255, int(b * f))))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


def accounts(who: str, *, kind: str = "normal"):
    """在当前 LABMON_STATE（main 已指到临时目录）里建几个假账号、会话与令牌，返回 (who 的 Ident, 入口)。口令哈希的轮数调低，只为快。"""
    from labmon import users as U
    it, U.ITER = U.ITER, 1000
    try:
        return _accounts(U, who, kind=kind)
    finally:
        U.ITER = it


def _accounts(U, who: str, *, kind: str = "normal"):
    ua = {"mac": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
          "phone": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
          "win": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}
    from labmon import fleetboot as FB
    raw = {}
    for name, role, pw in (("boss", "admin", True), ("amy", "user", True), ("bob", "user", True), ("carol", "user", who == "empty")):
        person = {"amy": "OWNER", "bob": "PERSON3", "carol": "Carol", "boss": "BOSS"}.get(name, name)
        FB.set_person(person, create=True, roster_only=True)
        code = U.add(name, role, "本机命令行" if name == "boss" else "boss", person=person)
        if pw:
            raw[name] = U.setup(name, code, name + " 的假口令", "lan", ua["mac"])[0]
    raw["public"] = U.login("boss", "boss 的假口令", "public", ua["phone"])[0]
    U.login("amy", "amy 的假口令", "lan", ua["win"])
    U.token_add("boss", "部署脚本", ["deploy"])
    U.token_add("boss", "命令行（lab-box）（管理员）", ["admin"])
    U.token_add("amy", "读数据的脚本", ["read"])
    U.token_add("amy", "命令行（laptop-01）", ["read"])
    for _ in range(U.FAIL_MAX):                      # bob 连着输错，锁着
        try:
            U.login("bob", "错的", "lan")
        except U.Denied:
            pass
    U.set_avatar("boss", _demo_avatar_png((55, 138, 221)))  # 合成预览头像（#458）
    if who == "user" and kind != "member_colors":
        U.set_avatar("amy", _demo_avatar_png((93, 202, 165)))
    from labmon import projects as PJ
    from labmon.state import save_json
    # 管理员日常只看本人与无主项目（users.admin_projects，#479），proj-b / proj-older 归 boss，--as admin/public 才有项目页与已归档项目可看
    for pid, owner in (("proj-a", "amy"), ("proj-b", "boss"), ("proj-member", "bob"), ("proj-carol", "carol"), ("proj-old", "amy"), ("proj-older", "boss")):
        f = PJ.cfg_file(pid)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'[project]\nid = "{pid}"\n', encoding="utf-8")
        save_json(f.parent / "meta.json", {"owner": owner})
    if kind == "announcements":
        from labmon import announcements as AN, state as ST, util as UT
        boss_ident = U.Ident("boss", "admin", frozenset({"admin", "read", "project"}), "session", "")
        now_t = UT.now()
        AN.change(boss_ident, "add", {"level": "info", "title": "新功能通知", "body": "全站公告与四档浅深外观已上线，使用方法见帮助。", "link": "#/help", "scope": "all"})
        AN.change(boss_ident, "add", {"level": "warn", "title": "共享盘清理", "body": "请移走不再使用的临时数据目录。", "link": "#/disk", "scope": "pool:pool", "ends_at": now_t + 24 * 3600})
        AN.change(boss_ident, "add", {"level": "warn", "title": "计划维护预告", "body": "看板将短暂重启升级，不影响在跑实验。", "starts_at": now_t + 2 * 3600, "ends_at": now_t + 6 * 3600, "scope": "all"})
        AN.change(boss_ident, "add", {"level": "urgent", "title": "机房电力检修", "body": "今晚 22:00 起机房短时切换供电，请提前保存断点。", "link": "#/hosts", "ends_at": now_t + 4 * 3600, "scope": "all"})
        ann_data = ST.load_json(ST.state_dir() / "announcements.json", {})
        ann_data.setdefault("items", {})["ann-expired-demo"] = {
            "id": "ann-expired-demo", "by": "boss", "created_at": now_t - 12 * 3600,
            "starts_at": now_t - 8 * 3600, "ends_at": now_t - 2 * 3600,
            "level": "info", "title": "昨日维护已完成", "body": "服务已恢复正常采集。",
            "link": "", "scope": "all", "dismissible": True,
        }
        save_json(ST.state_dir() / "announcements.json", ann_data)
    name, entry = AS[who]
    return U.ident({"Cookie": f"{U.COOKIE}={raw['public' if who == 'public' else name]}"}), entry


def _preview_ext_hosts(ident) -> list[dict]:
    """构造离线预览 /api/hosts.json 的示例独立主机元数据（#481、#775）。"""
    ext_demo = [
        {"id": "pub-fixed", "label": "实验室公共 4090", "standalone": True, "transport": "agent",
         "platform_kind": "none", "share": "private", "owner": "", "host_kind": "public", "quiet_offline": False, "shared_count": 2,
         "users": ["amy", "bob"] if ident.role == "admin" else [],
         "user_activity": {"amy": {"running": 1, "queued": 2, "queues": 1}} if ident.role == "admin" else None,
         "data_root": "/data/labmon", "cpu_quota": 16, "mem_quota_gb": 64, "vram_quota_gb": 24},
        {"id": "amy-mac", "label": "Amy 的 Mac Studio", "standalone": True, "transport": "agent",
         "platform_kind": "none", "share": "private", "owner": "amy", "host_kind": "owner_shared", "quiet_offline": True, "shared_count": 1,
         "users": ["amy", "bob"] if ident.name == "amy" else [],
         "user_activity": {"bob": {"running": 1, "queued": 1, "queues": 1}} if ident.name == "amy" else None,
         "data_root": "~/.local/share/labmon/work", "cpu_quota": 10, "mps_vram_gb": 48},
        {"id": "boss-box", "label": "Boss 的私有机", "standalone": True, "transport": "ssh",
         "ssh": "boss@192.0.2.88", "platform_kind": "none", "share": "private", "owner": "boss",
         "host_kind": "personal", "quiet_offline": True, "shared_count": 0, "users": ["boss"] if ident.name == "boss" else [],
         "data_root": "~/.local/share/labmon/work", "ssh_key_mode": "managed", "ssh_key_fp": "SHA256:demo"},
    ]
    if ident.name == "amy":
        return [x for x in ext_demo if x["id"] in ("pub-fixed", "amy-mac")]
    if ident.name == "carol":
        return []
    return ext_demo


def _preview_pool_expand(snap: dict) -> dict:
    """构造内网管理员离线预览 /api/pools/expand/preview 的合成数据（#1836 PR-2）。"""
    from pages import snapshots as _sn
    p_list = (snap.get("pool") or {}).get("pools") or []
    p0 = p_list[0]["id"] if len(p_list) >= 1 else "pool-east"
    p1 = p_list[1]["id"] if len(p_list) >= 2 else "pool-west"
    return _sn.pool_expand_preview(p0, p1)


def _preview_pool_options(kind: str, snap: dict, listing: dict) -> dict:
    """构造内网管理员离线预览 /api/pools/options.json 的假数据（#240）。"""
    p_list = (snap.get("pool") or {}).get("pools") or []
    return {
        "pools": [{"id": p["id"], "host_id": p["host_id"], "label": p["label"],
                   "hosts": [h["id"] for h in p.get("hosts") or []], "members": list(p.get("members") or []),
                   "member_weights": dict(p.get("member_weights") or {}),
                   "exclusive": bool(p.get("exclusive")), "worker_home": "/root/data1/labmon",
                   "user_root_prefix": "/root/data1/{user}",
                   "lists": (p.get("queue") or {}).get("lists", 0)} for p in p_list],
        "hosts": [
            {"id": "srv-a", "label": "srv-a（A6000）", "worker_home": "/root/data1/labmon", "gpus": 2, "gpu_names": ["NVIDIA RTX A6000", "NVIDIA RTX A6000"], "returned": False,
             "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
             "pool_id": p_list[0]["id"] if p_list else None, "pool_label": p_list[0]["label"] if p_list else None,
             "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
            {"id": "srv-c", "label": "srv-c（A6000 备用）", "worker_home": "/root/data1/labmon", "gpus": 4, "gpu_names": ["NVIDIA A100-SXM4-40GB", "NVIDIA A100-SXM4-40GB", "NVIDIA L40", "NVIDIA L40"], "returned": False,
             "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
             "pool_id": None, "pool_label": None,
             "from_fleet": True, "fleet_holder": "OWNER", "can_demote": True, "demote_why": ""},
            {"id": "srv-other", "label": "srv-other（异域集群）", "worker_home": "/data/other/labmon", "gpus": 4, "gpu_names": ["NVIDIA A100"] * 4, "returned": False,
             "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
             "pool_id": None, "pool_label": None,
             "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
            {"id": "srv-ext", "label": "ext-4090（独立机）", "worker_home": "~/.local/share/labmon/work/labmon", "gpus": 1, "gpu_names": ["NVIDIA GeForce RTX 4090"], "returned": False,
             "standalone": True, "borrow": False, "share_host": True, "eligible": False, "why": "独立主机不共享集群 worker_home，不可入池",
             "pool_id": None, "pool_label": None,
             "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
        ] if kind != "multigpu" else [
            {
                "id": h["id"], "label": h.get("label") or h["id"], "worker_home": "/root/data1/labmon",
                "gpus": len(((h.get("status") or {}).get("info") or {}).get("gpus") or []),
                "gpu_names": [g.get("name") or "" for g in (((h.get("status") or {}).get("info") or {}).get("gpus") or []) if g.get("name")],
                "returned": False, "standalone": False, "borrow": bool(h.get("borrow")),
                "share_host": True, "eligible": not bool(h.get("borrow")),
                "why": "借用主机不可入池" if h.get("borrow") else "",
                "pool_id": h.get("pool_id"), "pool_label": h.get("pool_label"),
                "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": "",
            }
            for h in (snap.get("hosts") or []) if isinstance(h, dict) and h.get("id")
        ],
        "fleet_servers": [
            {"id": "srv-d", "label": "srv-d", "holder": "OWNER", "pool": "pool-public",
             "state": "monitor_only", "status": "仅监控",
             "why": "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）", "can_manage": True, "can_promote": True},
            {"id": "srv-e", "label": "srv-e", "holder": "PERSON2", "pool": "pool-public",
             "state": "borrowed", "status": "借用中",
             "why": "借用中，不可入池（共有算力池仅支持常驻主机，与借卡解耦）", "can_manage": False, "can_promote": False},
        ],
        "users": [{"name": u["name"], "fleet_person": u.get("fleet_person")} for u in listing["users"] if u.get("role") != "admin"],
        "admins": [{"name": u["name"], "fleet_person": u.get("fleet_person")} for u in listing["users"] if u.get("role") == "admin"],
        "error": None,
    }


def _write_who_assets(out: Path, kind: str, snap: dict, who, C, S):
    """按登录身份裁剪快照并写出 /api/*、/fleet/*.json 与 /login.html，返回 (snap, me, acc)。"""
    from labmon import config as CF, fleet as F, push as P, users as U
    from unittest.mock import patch

    ident, entry = who
    hosts = [{"id": "srv-a", "label": "主机 A", "ssh": "root@192.0.2.1", "port": 15155, "worker_home": "/root/data1/labmon", "users": ["amy"]},
             {"id": "srv-b", "label": "主机 B", "ssh": "root@192.0.2.2", "port": 15156, "worker_home": "/root/data1/labmon"},
             {"id": "srv-old2", "label": "旧主机", "ssh": "root@192.0.2.3", "port": 15157, "returned": True}]
    if kind == "multigpu":
        hosts = [
            {"id": h["id"], "label": h.get("label") or h["id"], "ssh": f"root@192.0.2.{10 + idx}", "port": 15200 + idx,
             "worker_home": "/root/data1/labmon", **({"users": ["amy"]} if h["id"] != "brw2-a" else {})}
            for idx, h in enumerate(snap.get("hosts") or []) if isinstance(h, dict) and h.get("id")
        ]
    elif kind == "per_host":
        # per_host 预览给普通用户 amy 开放东/西两节点与同盘两池，方便完整验收调并发、缺能力提示与新建清单折栏
        hosts = [
            {"id": h["id"], "label": h.get("label") or h["id"], "ssh": f"root@192.0.2.{20 + idx}", "port": 15300 + idx,
             "worker_home": "/shared", "users": ["amy"]}
            for idx, h in enumerate(snap.get("hosts") or []) if isinstance(h, dict) and h.get("id")
        ]
    snap_pools = (snap.get("pool") or {}).get("pools") or []
    pm_home = "/shared" if kind == "per_host" else "/root/data1/labmon"
    pm_mock = {
        p["id"]: {
            "id": p["id"], "host_id": p["host_id"], "label": p["label"],
            "hosts": [h["id"] for h in p.get("hosts") or []],
            "active_hosts": [h["id"] for h in p.get("hosts") or [] if not h.get("returned")],
            "members": list(p.get("members") or []),
            "member_weights": dict(p.get("member_weights") or {}),
            "exclusive": bool(p.get("exclusive")),
            "worker_home": pm_home,
        }
        for p in snap_pools if isinstance(p, dict) and p.get("id")
    }
    if kind in ("joint", "per_host"):
        # 联合预览普通用户 amy 具备同盘两池成员资格（pool-east/pool-west），他人项目 proj-b 与未授权池继续隔离。
        for _pid in ("pool-east", "pool-west"):
            if _pid in pm_mock and "amy" not in pm_mock[_pid]["members"]:
                pm_mock[_pid]["members"].append("amy")
    orig_colab_pools = snap.get("colab_pools")
    orig_cser = snap.get("_colab_series")
    orig_chost = snap.get("_colab_host")
    orig_cinv = snap.get("_colab_invitations")
    orig_cmem = snap.get("_colab_members")
    orig_gemail = snap.get("_google_email")
    orig_qlogs = snap.get("_queue_logs")
    raw_snap = snap
    use_lite = kind in ("lite", "pool_backlog")
    preview_active_hosts = list(hosts)
    if ident.role == "admin" and isinstance(snap.get("disk"), dict):
        known_ids = {h["id"] for h in preview_active_hosts}
        for dm in snap["disk"].get("domains") or ():
            if not isinstance(dm, dict):
                continue
            dom_id = str(dm.get("domain_id") or "")
            if dm.get("kind") == "local" and dm.get("host"):
                hid = str(dm["host"])
                if hid not in known_ids:
                    preview_active_hosts.append(S.local_disk_host(hid))
                    known_ids.add(hid)
            elif dm.get("kind") == "shared" and dom_id and dom_id != "@shared":
                hid = f"srv-{dom_id}"
                if hid not in known_ids:
                    preview_active_hosts.append({"id": hid, "label": hid, "ssh": f"root@192.0.2.{100 + len(known_ids)}",
                                                 "storage_id": dom_id, "shared": f"/data/{dom_id}"})
                    known_ids.add(hid)
    from contextlib import ExitStack
    with ExitStack() as stack:
        stack.enter_context(patch.object(U, "user_hosts", return_value=hosts))
        stack.enter_context(patch.object(U, "active_hosts", return_value=preview_active_hosts))
        stack.enter_context(patch.object(CF, "pools", return_value=pm_mock))
        if kind == "per_host":
            # U.me 使用 users 模块顶部导入的 pools，离线预览无 joint.json 索引，补齐两处桩使普通用户 amy 可完整验收
            stack.enter_context(patch.object(U, "pools", return_value=pm_mock))
            stack.enter_context(patch.object(U, "_joint_views", return_value={
                "jreg-a": {"joint": "jreg-a", "pools": ["pool-east", "pool-west"], "joint_state": "active"},
            }))
        acc = U.access(ident, snap) if ident.role != "admin" else None
        snap, me = U.view(ident, snap, acc, lite=use_lite), U.me(ident, entry)
        if use_lite:
            ov_api = out / "api" / "overview"
            ov_api.mkdir(parents=True, exist_ok=True)
            full_occ = U.view_occ(ident, raw_snap, days=7, acc=acc)
            (ov_api / "occ_full.json").write_text(json.dumps(full_occ, ensure_ascii=False), encoding="utf-8")
        for pid in pm_mock:
            q_full = U.view_pool_queue(ident, raw_snap, pid, offset=0, limit=500, acc=acc)
            if q_full is not None:
                pdir = out / "api" / "pool" / str(pid)
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "queue_all.json").write_text(json.dumps(q_full, ensure_ascii=False), encoding="utf-8")
        listing = U.listing(directory=True) if ident.role == "admin" else None
        if listing is not None:
            listing["board"] = {"lan": "https://192.0.2.10:8443", "public": "https://board.example", "has_ca": True}
    if isinstance(orig_colab_pools, list) and orig_colab_pools:
        import copy as _cp
        vis_pools = []
        for raw_p in orig_colab_pools:
            if not isinstance(raw_p, dict):
                continue
            mems_low = {str(m).lower() for m in (raw_p.get("members") or [])}
            if ident.name.lower() not in mems_low:
                continue
            p_copy = _cp.deepcopy(raw_p)
            is_own = str(p_copy.get("owner") or "").lower() == ident.name.lower()
            p_copy["is_owner"] = is_own
            if not is_own:
                p_copy["expire_at"] = None
                for priv_k in ("subscription", "lots", "next_lot", "pre_open", "drive"):
                    p_copy.pop(priv_k, None)
                if isinstance(p_copy.get("provider_info"), dict):
                    p_copy["provider_info"].pop("configured", None)
            vis_pools.append(p_copy)
        snap["colab_pools"] = vis_pools
        if isinstance(orig_cser, dict):
            snap["_colab_series"] = {p["pool_id"]: orig_cser[p["pool_id"]] for p in vis_pools if p["pool_id"] in orig_cser}
        if isinstance(orig_chost, dict):
            ch_out = {}
            for p in vis_pools:
                pid = p["pool_id"]
                if pid in orig_chost:
                    hv = _cp.deepcopy(orig_chost[pid])
                    hv["is_owner"] = bool(p["is_owner"])
                    if not hv["is_owner"] and isinstance(hv.get("provider"), dict):
                        hv["provider"].pop("configured", None)
                    ch_out[pid] = hv
            snap["_colab_host"] = ch_out
        if isinstance(orig_qlogs, dict):
            snap["_queue_logs"] = _cp.deepcopy(orig_qlogs)
        if isinstance(orig_cinv, list):
            invs_for_me = _cp.deepcopy(orig_cinv) if ident.name.lower() == "boss" else []
            snap["_colab_invitations"] = invs_for_me
            snap["colab_invitation_count"] = len(invs_for_me)
        if isinstance(orig_cmem, dict):
            cm_out = {}
            for p in vis_pools:
                pid = p["pool_id"]
                if pid in orig_cmem and (bool(p["is_owner"]) or ident.role == "admin"):
                    mv = _cp.deepcopy(orig_cmem[pid])
                    mv["is_owner"] = bool(p["is_owner"])
                    mv["read_only"] = not bool(p["is_owner"])
                    cm_out[pid] = mv
            snap["_colab_members"] = cm_out
        if orig_gemail is not None:
            snap["_google_email"] = orig_gemail if ident.name.lower() == "boss" else f"{ident.name}@example.test"
    cats = P.event_cats(admin=ident.role == "admin")
    if ident.name == "boss":
        conf = {"push": "bark", "server": "https://api.day.app", "key": "eHhDemoKeyTf",
                "encrypt_key": "0123456789abcdef", "mute": []}
        push_obj = {"set": True, "kind": "bark", "server": conf["server"], "encrypted": True, "token": False,
                    "target": P.target(conf), "target_meta": P.target_meta(conf), "mute": [], "cats": cats}
    elif ident.name == "amy":
        conf = {"push": "ntfy", "server": "https://ntfy.sh", "topic": "labmon-demo-topic",
                "token": "tk_demo", "mute": ["host_lease"]}
        push_obj = {"set": True, "kind": "ntfy", "server": conf["server"], "encrypted": False, "token": True,
                    "target": P.target(conf), "target_meta": P.target_meta(conf), "mute": ["host_lease"], "cats": cats}
    else:
        push_obj = {"set": False, "mute": [], "cats": cats}
    push_obj.update(S.push_preferences(ident.name))
    me.update(commit="a1b2c3d000000000000000000000000000000000", push=push_obj)
    if ident.role != "admin" and isinstance(snap.get("fleet"), dict):
        # 普通用户预览：为本人持有的服务器写假曲线，抽屉内图表可直接渲染不报 404（#211）
        fdir = out / "fleet"
        fdir.mkdir(exist_ok=True)
        for s in (snap["fleet"].get("servers") or []) + (snap["fleet"].get("mine") or []):
            (fdir / f"{s['id']}.json").write_text(json.dumps({"id": s["id"], "series": S._series(30, 61.0, 1)}, ensure_ascii=False), encoding="utf-8")
    (out / "api").mkdir(exist_ok=True)
    ann_api: dict = {"announcements": list(snap.get("announcements") or [])}
    if "announcements_all" in snap:
        ann_api["all"] = list(snap["announcements_all"] or [])
    (out / "api" / "announcements.json").write_text(json.dumps(ann_api, ensure_ascii=False), encoding="utf-8")
    # 外部主机候选人列表与示例独立主机元数据（#481、#775，供离线预览 #/hosts/custom、#/ext/new、#/ext/share/<id> 零 404 渲染）
    (out / "api" / "hosts" / "external").mkdir(parents=True, exist_ok=True)
    (out / "api" / "hosts" / "external" / "candidates.json").write_text(
        json.dumps(U.share_candidates(), ensure_ascii=False), encoding="utf-8")
    (out / "api" / "hosts.json").write_text(json.dumps({"hosts": _preview_ext_hosts(ident), "pools": [], "missing": False}, ensure_ascii=False), encoding="utf-8")
    if kind == "profiles" and ident.role == "admin":
        # 管理员预览视角补齐一台与 /api/hosts 一致的离线非常驻独立机（mac-bob 为普通成员未共享机，admin 视图会过滤）
        import copy as _cp
        hosts_out = snap.setdefault("hosts", [])
        if not any(isinstance(h, dict) and h.get("id") == "boss-box" for h in hosts_out):
            tmpl = next((h for h in (raw_snap.get("hosts") or []) if isinstance(h, dict) and h.get("id") == "mac-bob"), None)
            if tmpl is not None:
                boss_h = _cp.deepcopy(tmpl)
                boss_h.update({
                    "id": "boss-box", "label": "Boss 的私有机", "transport": "ssh",
                    "owner": ident.name, "host_kind": "personal", "shared_count": 0,
                    "quiet_offline": True, "error": "Connection refused",
                    "worker_up": False, "worker_alive": False, "status": None,
                    "health": {"state": "down", "fails": 4, "since": snap["generated"] - 300, "why": "Connection refused"},
                })
                hosts_out.append(S._with_caps(boss_h))
    av_dir = out / "api" / "avatar"
    av_dir.mkdir(exist_ok=True)
    for av_name in set(((snap.get("avatars") or {}).get("users") or {})) | {"boss", "amy", "bob", "carol"}:
        got = U.read_avatar(av_name, viewer=ident)
        if got:
            (av_dir / f"{av_name}.png").write_bytes(got[0])
    (out / "api" / "ephemeral").mkdir(exist_ok=True)
    eph_usage = snap.get("ephemeral_usage") or {
        "days": 7, "since": int(snap["generated"] - 6 * 86400), "until": int(snap["generated"]),
        "total_gpu_hours": 0.0, "total_cu": 0.0, "unrated_hours": 0.0,
        "jobs_done": 0, "jobs_failed": 0, "jobs_running": 0, "total_hours": 0.0, "daily": [], "specs": [],
    }
    (out / "api" / "ephemeral" / "usage.json").write_text(json.dumps(eph_usage, ensure_ascii=False), encoding="utf-8")
    if listing:
        people = (snap.get("fleet") or {}).get("ops", {}).get("people", {})
        registered = {**F.registered_people(), **people}
        with patch.object(F, "registered_people", return_value=registered):
            listing["person_choices"] = U.free_people({u["name"]: {"fleet_person": u["fleet_person"]} for u in listing["users"]})
            listing["people"] = sorted(registered)
        (out / "api" / "users.json").write_text(json.dumps(listing, ensure_ascii=False), encoding="utf-8")
        if entry == "lan":
            # 仅内网管理员离线预览提供 /api/pools/options 与 /api/pools/expand/preview 假数据，验证抽屉交互且零 404（#240、#1836）
            (out / "api" / "pools").mkdir(parents=True, exist_ok=True)
            (out / "api" / "pools" / "options.json").write_text(json.dumps(_preview_pool_options(kind, snap, listing), ensure_ascii=False), encoding="utf-8")
            (out / "api" / "pools" / "expand").mkdir(parents=True, exist_ok=True)
            (out / "api" / "pools" / "expand" / "preview.json").write_text(json.dumps(_preview_pool_expand(snap), ensure_ascii=False), encoding="utf-8")
            # 内网管理员离线预览提供 /api/host/maint 合成管理详情（#1369）
            hm_map = {}
            for h in snap.get("hosts") or []:
                m = h.get("maintenance")
                if not isinstance(m, dict):
                    continue
                st = m.get("state", "idle")
                det = {**m, "failures": 2 if st == "blocked" else 0,
                       "can_cancel": st in ("scheduled", "draining", "watchdog_wait"),
                       "can_finish": st == "executing",
                       "can_reset": st == "blocked"}
                if st == "draining":
                    det.update(source="pause_expiry", action="install_and_reboot", pause_until=snap.get("generated", 0) + 2 * 86400)
                elif st == "blocked":
                    det.update(source="pause_expiry", action="install_and_reboot", result="failed", last_error="pause_unverified", completed_at=snap.get("generated", 0) - 3600)
                elif st == "scheduled":
                    det.update(source="manual", action="manual")
                hm_map[h["id"]] = det
            (out / "api" / "host").mkdir(parents=True, exist_ok=True)
            (out / "api" / "host" / "maint_details.json").write_text(json.dumps(hm_map, ensure_ascii=False), encoding="utf-8")
    (out / "login.html").write_text(C.render_page("login.html", {"empty": False, "entry": entry, "entry_name": U.ENTRIES[entry], "next": "",
                                                                 "pw_min": U.PW_MIN, "lock_min": U.LOCK_S // 60, "fails": U.FAIL_MAX}), encoding="utf-8")
    return snap, me, acc, (raw_snap, hosts, pm_mock)


def _write_fleet_people(out: Path, snap: dict) -> None:
    """为管理员或未鉴权预览写出组内人员详情 /fleet/person/*.json。"""
    from labmon import fleetview as FV
    from labmon.platform import NAME_RE

    fleet = snap.get("fleet") or {}
    people = set(fleet.get("ops", {}).get("people", {})) | {h["holder"] for h in fleet.get("holders", [])}
    if not people:
        return
    details = out / "fleet" / "person"
    details.mkdir(parents=True, exist_ok=True)
    for n in people:
        if NAME_RE.fullmatch(n):
            (details / f"{n}.json").write_text(json.dumps(FV.person(n, t=snap["generated"]), ensure_ascii=False), encoding="utf-8")


def _write_project_pages(out: Path, snap: dict, pj, ev, fill, C, *, own_projs: set[str] | None = None, who=None, ev_ctx=None) -> list[str]:
    """渲染各项目页 HTML、snapshot.json 与 events.json，返回本人项目 id 列表（管理员预览另写出 proj_meta 中的成员项目页供调度表点击验收，#1142）。"""
    import re
    from unittest.mock import patch
    from labmon import config as CF, users as U

    ids = []
    written: set[str] = set()
    colors = snap.get("colors") or {}

    def _emit(pid: str, title: str, totals) -> None:
        d = out / "p" / pid
        d.mkdir(parents=True, exist_ok=True)
        ps = {**pj(), "id": pid, "title": title or pid}
        if totals is not None:
            ps["totals"] = totals
        if colors.get(pid):
            ps["project_color"] = colors[pid]
        if "announcements" in snap:
            ps["announcements"] = [{k: v for k, v in r.items() if k != "by"} for r in (snap.get("announcements") or [])]
        C.project_revisions(ps)
        from labmon import serve as SV
        C.write_page("page.html", SV.project_lite_projection(ps), d / "index.html", title=ps["title"])
        fill(d / "index.html")
        (d / "snapshot.json").write_text(json.dumps(ps, ensure_ascii=False), encoding="utf-8")
        ev_data = ev()
        if who is not None and ev_ctx is not None:
            raw_snap, hosts, pm_mock = ev_ctx
            with patch.object(U, "user_hosts", return_value=hosts), patch.object(CF, "pools", return_value=pm_mock):
                ev_data = U.project_events_view(who[0], ev_data, raw_snap, ps.get("hosts", []), project_id=pid)
        else:
            vis_people: set[str] = set()
            U._collect_occ_people(ev_data.get("occ"), vis_people)
            ev_data = {**ev_data, "person_colors": U._build_person_colors(snap, vis_people)}
        (d / "events.json").write_text(json.dumps(ev_data, ensure_ascii=False), encoding="utf-8")
        written.add(pid)

    for p in snap.get("projects") or []:
        _emit(p["id"], p.get("title") or p["id"], p.get("totals"))
        ids.append(p["id"])
    if own_projs is None:
        sched_tot = {
            str(x["id"]): x.get("totals")
            for x in (snap.get("sched") or {}).get("projects") or []
            if isinstance(x, dict) and x.get("id")
        }
        for pid, meta in (snap.get("proj_meta") or {}).items():
            if pid in written or not isinstance(meta, dict) or not re.fullmatch(r"[A-Za-z0-9._-]+", str(pid)):
                continue
            _emit(str(pid), str(meta.get("title") or pid), sched_tot.get(str(pid)))
    return ids


def _write_disk_assets(out: Path, snap: dict, *, is_adm: bool) -> None:
    """用服务端唯一构树实现 labmon.disk.storage_tree 写出多域离线投影，供 /api/disk/* 路由零 404 预览。"""
    import copy as _cp
    from labmon import disk as DK

    dk = snap.get("disk")
    if not isinstance(dk, dict):
        return
    now = float(snap.get("generated") or 0.0)
    def_id = str(dk.get("domain_id") or DK.LEGACY_DOMAIN)
    raw_domains = [dm for dm in (dk.get("domains") or []) if isinstance(dm, dict) and dm.get("domain_id")]
    if not raw_domains and (dk.get("df") or dk.get("owners")):
        raw_domains = [{"domain_id": def_id, "kind": "shared", "df": dk.get("df"), "at": dk.get("at"), "pending": dk.get("pending") or 0}]
    ref_by_rel = {
        str(r["relative_path"]): {
            k: r[k] for k in ("active_refs", "recent_refs", "last_ref_at", "ref_projects", "ref_users", "coverage_note", "cleanup")
            if k in r
        }
        for r in (dk.get("public_resources") or [])
        if isinstance(r, dict) and r.get("relative_path")
    }

    def _enrich_pub(res_list: list[dict]) -> list[dict]:
        out_r = []
        for r in res_list:
            rel = str(r.get("relative_path") or "")
            extra = ref_by_rel.get(rel) or {
                "active_refs": 0, "recent_refs": 0, "last_ref_at": None,
                "ref_projects": [], "ref_users": [], "coverage_note": DK.COVERAGE_NOTE, "cleanup": None,
            }
            out_r.append({**r, **extra})
        return out_r

    domains_map: dict[str, dict] = {}
    for dm in raw_domains:
        dom_id = str(dm["domain_id"])
        kind = str(dm.get("kind") or ("local" if dom_id.startswith("local:") else "shared"))
        if dom_id == def_id:
            det = _cp.deepcopy(dk)
            det.pop("tree", None)
            det.pop("public_resources", None)
            tree = DK.storage_tree(det, now)
            pub_res = _enrich_pub(tree["resources"])
            domains_map[dom_id] = {"summary": dm, "detail": det, "tree": tree, "public_resources": pub_res}
        elif kind == "shared":
            # 非默认共享域使用独立合成数据，验证切域时绝不回退默认域 @shared。
            bay_units = [
                {"u": "datasets/bay-corpus", "b": 4.2e11, "n": 96, "m": now - 86400 * 6, "cold": 0, "d24": 0, "d7": 2e10, "t": now - 90, "s": 3, "due": now + 3600, "top": [["shards.tar", 3e11]]},
                {"u": "weights/bay-vit", "b": 1.8e11, "n": 14, "m": now - 86400 * 110, "cold": 1.8e11, "d24": 0, "d7": 0, "t": now - 90, "s": 2, "due": now + 3600, "top": [["model.pt", 1.5e11]]},
            ]
            bay_owners = [
                {"name": "公共", "person": False, "public": True, "dirs": ["datasets", "weights"], "b": 6.0e11, "n": 110,
                 "m": now - 86400 * 6, "cold": 1.8e11, "d24": 0, "d7": 2e10, "t0": now - 90, "pending": 0, "limit": None, "over": False,
                 "units": bay_units, "spark": []},
            ]
            if is_adm:
                bay_owners.append(
                    {"name": "BAY_USER", "person": True, "public": False, "dirs": ["bay_user"], "b": 5.0e11, "n": 240,
                     "m": now - 3600, "cold": 1.0e11, "d24": 1e10, "d7": 3e10, "t0": now - 90, "pending": 0, "limit": None, "over": False,
                     "units": [{"u": "bay_user/runs", "b": 5.0e11, "n": 240, "m": now - 3600, "cold": 1.0e11, "d24": 1e10, "d7": 3e10, "t": now - 90, "s": 4, "due": now + 3600, "top": [["ckpt.pt", 2e11]]}],
                     "spark": []}
                )
            det = {
                "domain_id": dom_id, "root": f"/data/{dom_id}", "scanner": "srv-bay", "at": dm.get("at") or now - 90,
                "df": dm.get("df") or {"total": 2.0e12, "free": 9.0e11, "used": 1.1e12, "t": now - 90},
                "worker_home_dirs": ["labmon"], "owners": bay_owners, "owners_set": {}, "public_dirs": ["datasets", "weights"],
                "names": ["BAY_USER"] if is_adm else [], "eta": None, "eta7": None, "units": 3, "pending": 0, "unscanned": 0,
                "d24": 1e10, "d7": 5e10, "cold": 2.8e11, "hist": [], "warn_gb": 30, "soon_days": 3, "burst_gb": 30,
                "colors": {"BAY_USER": "#1D9E75"} if is_adm else {}, "alerts": [], "domains": raw_domains,
            }
            tree = DK.storage_tree(det, now)
            pub_res = _enrich_pub(tree["resources"])
            domains_map[dom_id] = {"summary": dm, "detail": det, "tree": tree, "public_resources": pub_res}
        else:
            from pages import snapshots as S
            host = S.local_disk_host(dm["host"])
            local_src = DK.local_view(dm, host, host, None if is_adm else set())
            tree = DK.storage_tree(local_src, now)
            pub_res = _enrich_pub(tree["resources"])
            domains_map[dom_id] = {"summary": dm, "detail": None, "tree": tree, "public_resources": pub_res}

    d_dir = out / "api" / "disk"
    d_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "default_domain": def_id,
        "generated": now,
        "policy": DK.COOPERATION,
        "coverage_note": DK.COVERAGE_NOTE,
        "domains": raw_domains,
        "map": domains_map,
    }
    (d_dir / "domains_data.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def build(out: Path, kind: str = "normal", who=None) -> list[str]:
    """渲染到 out，返回项目 id。who：(Ident, 入口)，有身份时按 users.view 裁剪快照，另写账号接口与登录页。"""
    from labmon import collect as C
    from pages import snapshots as S

    ov, pj, rec, ev = (getattr(S, n) for n in KINDS[kind])
    snap = ov()
    out.mkdir(parents=True, exist_ok=True)
    me, acc, ev_ctx = None, None, None
    if who:
        snap, me, acc, ev_ctx = _write_who_assets(out, kind, snap, who, C, S)
    if not who or who[0].role == "admin":
        _write_fleet_people(out, snap)
        gv = ((snap.get("fleet") or {}).get("ops") or {}).get("grab_view")
        if gv is None:
            gv = {"schema": 1, "rev": 0, "server_time": snap.get("generated"),
                  "settings": {"min_min": 1, "max_min": 5, "default_wait_h": 48},
                  "summary": {"waiting": 0, "running": 0, "paused": 0, "attention": 0},
                  "tasks": [], "history": [], "pools": {}}
        fdir = out / "fleet"
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "grab.json").write_text(json.dumps(gv, ensure_ascii=False), encoding="utf-8")
        rv = ((snap.get("fleet") or {}).get("ops") or {}).get("recover_view")
        if rv is None:
            ar = ((snap.get("fleet") or {}).get("ops") or {}).get("auto_recover") or {}
            rv = {"enabled": bool(ar.get("enabled")), "fault_recheck_s": int(ar.get("fault_recheck_s") or 15),
                  "server_time": snap.get("generated") or S.NOW, "progress": dict(ar.get("progress") or {}), "policies": {}}
        (fdir / "recover.json").write_text(json.dumps(rv, ensure_ascii=False), encoding="utf-8")
    fill = (lambda f: f.write_text(C.fill(f.read_text(encoding="utf-8"), "ME", me), encoding="utf-8")) if me else (lambda f: None)
    # 无指定身份的冒烟夹具沿用合成管理员视角，无需初始化账号库。
    viewer = me or {"name": "boss", "role": "admin", "admin": True, "entry": "lan", "ops": True, "write": True,
                    "scopes": ["read", "project", "admin"], "resolved_lang": "zh-CN"}
    (out / "me.json").write_text(json.dumps(viewer, ensure_ascii=False), encoding="utf-8")
    assets = C.asset_snapshot()
    shell = C.render_page_raw("overview.html", asset_prefix="assets/", snapshot=assets, lang=viewer["resolved_lang"])
    (out / "index.html").write_text(shell, encoding="utf-8")
    (out / "assets").mkdir(exist_ok=True)
    for name, (raw, _, _) in assets.bundle.assets.items():
        (out / "assets" / name).write_bytes(raw)
    (out / "manifest.webmanifest").write_bytes(C.pwa_manifest())
    (out / "apple-touch-icon.png").write_bytes(C.pwa_icon_png())
    if kind == "auth_scope" and isinstance(snap.get("_auth_scope_all"), dict):
        import copy as _cp
        ext_all = _cp.deepcopy(snap.pop("_auth_scope_all"))
        ov_all = _cp.deepcopy(snap)
        ov_all["scope"] = "all"
        ov_all.setdefault("hosts", []).extend(ext_all["hosts"])
        ov_all.setdefault("pool", {"pools": []}).setdefault("pools", []).extend(ext_all["pools"])
        ov_all.setdefault("colab_pools", []).extend(ext_all["colab_pools"])
        active_other = [p for p in ext_all["projects"] if not p.get("archived")]
        arch_other = [p for p in ext_all["projects"] if p.get("archived")]
        ov_all.setdefault("projects", []).extend(active_other)
        ov_all.setdefault("archived", []).extend(arch_other)
        (out / "overview_all.json").write_text(json.dumps(ov_all, ensure_ascii=False), encoding="utf-8")
        proj_rows = [
            {"id": p["id"], "title": p.get("title") or p["id"], "owner": p.get("owner") or "boss",
             "state": "运行中", "can_manage": True, "readonly": False, "archived": False}
            for p in snap.get("projects") or []
        ] + [
            {"id": p["id"], "title": p["title"], "owner": p["owner"], "state": p["state"],
             "can_manage": False, "readonly": True, "archived": bool(p.get("archived")),
             **({"revision": p["revision"]} if p.get("revision") else {})}
            for p in ext_all["projects"]
        ]
        (out / "api").mkdir(parents=True, exist_ok=True)
        (out / "api" / "projects_all.json").write_text(json.dumps({"data": proj_rows}, ensure_ascii=False), encoding="utf-8")
        (out / "api" / "hosts_all.json").write_text(json.dumps({"hosts": ov_all["hosts"], "pools": ov_all["pool"]["pools"], "colab_pools": ov_all["colab_pools"]}, ensure_ascii=False), encoding="utf-8")
        cb_dir = out / "api" / "colab"
        cb_dir.mkdir(parents=True, exist_ok=True)
        (cb_dir / "pools_all.json").write_text(json.dumps({"pools": ov_all["colab_pools"], "invitations": []}, ensure_ascii=False), encoding="utf-8")
        all_recs = list(S.events_maintenance()["global_events"]) + list(rec()) + list(ext_all.get("records") or [])
        _write_records(out / "records_all.json", all_recs)
        pdir = out / "p" / "proj-amy"
        pdir.mkdir(parents=True, exist_ok=True)
        amy_ps = S.project_maintenance_ro()
        C.write_page("page.html", amy_ps, pdir / "index.html", title=amy_ps["title"])
        fill(pdir / "index.html")
        (pdir / "snapshot.json").write_text(json.dumps(amy_ps, ensure_ascii=False), encoding="utf-8")
        amy_ev = S.events_maintenance()
        (pdir / "events.json").write_text(json.dumps({**amy_ev, "owner": "amy", "can_manage": False, "readonly": True}, ensure_ascii=False), encoding="utf-8")
    (out / "overview.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    rows = rec()
    if who:
        from labmon import users as U
        if see := U.visible(who[0], acc):
            rows = [r for r in rows if see(r)]
    _write_records(out / "records.json", rows)
    own_projs = (set(acc.projects) if acc is not None else {q["id"] for q in snap.get("projects") or []}) if (who and who[0].role != "admin") else None
    # 为所有可见算力池与共享独立机写出 24h / 7d / 30d 双视角离线合成历史曲线（供 series.json 零 404 预览，#1153 / #1660）
    from labmon.pool import POOL_SERIES_RANGES
    is_adm = (not who) or (who[0].role == "admin")
    disk_snap = ev_ctx[0] if (is_adm and ev_ctx and isinstance(ev_ctx[0].get("disk"), dict)) else snap
    _write_disk_assets(out, disk_snap, is_adm=is_adm)
    def _write_range_series(target_dir: Path, sid: str, ng: int, nh: int) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        for rk in POOL_SERIES_RANGES:
            ser = S.pool_series(sid, rk, admin=is_adm, now=snap.get("generated") or S.NOW, gpus=ng, hosts_total=nh)
            if isinstance(snap.get("person_colors"), dict):
                ser_vis = {
                    str(m.get("label") or m.get("key") or "").strip()
                    for m in ((ser.get("usage") or {}).get("members") or ())
                    if isinstance(m, dict) and not m.get("other")
                }
                ser["person_colors"] = {k: v for k, v in snap["person_colors"].items() if k in ser_vis}
            (target_dir / f"series_{rk}.json").write_text(json.dumps(ser, ensure_ascii=False), encoding="utf-8")
    for p in (snap.get("pool") or {}).get("pools") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        ng = max(1, int(p.get("gpus") or 4))
        nh = max(1, int(p.get("total") or len(p.get("hosts") or ()) or 2))
        _write_range_series(out / "api" / "pool" / str(p["id"]), str(p["id"]), ng, nh)
    for h in snap.get("hosts") or []:
        sb = h.get("shared_board") if isinstance(h, dict) else None
        if not isinstance(sb, dict) or not h.get("id") or h.get("pool_id"):
            continue
        ng = max(1, int(sb.get("gpus") or 1))
        _write_range_series(out / "api" / "host" / str(h["id"]), str(h["id"]), ng, 1)
    # 为所有可见 Colab 池写出 24h / 7d / 30d 趋势、供给端视图、成员管理、邀请与账号邮箱（#1173 / #1216 离线零 404 预览）
    cser_map = snap.get("_colab_series") or {}
    chost_map = snap.get("_colab_host") or {}
    cmem_map = snap.get("_colab_members") or {}
    cinv_list = snap.get("_colab_invitations") if isinstance(snap.get("_colab_invitations"), list) else []
    (out / "api" / "account").mkdir(parents=True, exist_ok=True)
    (out / "api" / "account" / "google-email.json").write_text(
        json.dumps({"ok": True, "google_email": snap.get("_google_email")}, ensure_ascii=False), encoding="utf-8"
    )
    (out / "api" / "colab").mkdir(parents=True, exist_ok=True)
    (out / "api" / "colab" / "invitations.json").write_text(
        json.dumps({"ok": True, "invitations": cinv_list}, ensure_ascii=False), encoding="utf-8"
    )
    if who or snap.get("colab_pools"):
        can_mng_oauth = bool(not who or (who[0].role == "admin" and who[1] == "lan"))
        oauth_preview = (
            {"configured": True, "client_id_masked": "104517…nt.com", "app_name": "LabMon Drive", "can_manage": can_mng_oauth}
            if (snap.get("colab_pools") and kind != "sparse")
            else {"configured": False, "can_manage": can_mng_oauth}
        )
        (out / "api" / "colab" / "drive-oauth-client.json").write_text(
            json.dumps(oauth_preview, ensure_ascii=False), encoding="utf-8"
        )
    (out / "api" / "colab" / "pools.json").write_text(
        json.dumps({"ok": True, "pools": snap.get("colab_pools") or [], "invitations": cinv_list}, ensure_ascii=False),
        encoding="utf-8",
    )
    for cp in snap.get("colab_pools") or []:
        if not isinstance(cp, dict) or not cp.get("pool_id"):
            continue
        cpid = str(cp["pool_id"])
        cpdir = out / "api" / "colab" / "pools" / cpid
        cpdir.mkdir(parents=True, exist_ok=True)
        for rk in ("24h", "7d", "30d"):
            ser = (cser_map.get(cpid) or {}).get(rk) or S.colab_pool_series(cpid, rk, members=tuple(cp.get("members") or (cp.get("owner") or "boss",)), now=snap.get("generated") or S.NOW)
            (cpdir / f"series_{rk}.json").write_text(json.dumps(ser, ensure_ascii=False), encoding="utf-8")
        hview = chost_map.get(cpid) or {"ok": True, "pool_id": cpid, "is_owner": bool(cp.get("is_owner")), "provider": cp.get("provider_info") or {"online": False}, "grab": {"tasks": []}}
        (cpdir / "host.json").write_text(json.dumps(hview, ensure_ascii=False), encoding="utf-8")
        if cpid in cmem_map:
            (cpdir / "members.json").write_text(json.dumps(cmem_map[cpid], ensure_ascii=False), encoding="utf-8")
    qlogs = snap.get("_queue_logs") or {}
    if qlogs:
        qdir = out / "api" / "queue"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "logs.json").write_text(json.dumps(qlogs, ensure_ascii=False), encoding="utf-8")
    return _write_project_pages(out, snap, pj, ev, fill, C, own_projs=own_projs, who=who, ev_ctx=ev_ctx)


def _write_records(path: Path, rows: list[dict]) -> None:
    """静态冒烟输入保留全部合成行，预览服务再按请求筛选。"""
    from labmon.http_contract import parse_records_query
    data = _records_payload(rows, parse_records_query("/records.json?view=all&cats_only=1", 0))
    data.update(rows=rows, more=False)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _record_text(e: dict) -> str:
    from labmon import records as R

    kind = e.get("kind")
    tr = e.get("triage") or {}
    detail = "" if kind in R.RAW_DETAIL_KINDS else e.get("detail") or ""
    hay = f"{e.get('msg') or ''} {detail} {e.get('project') or ''} {e.get('target') or ''} {tr.get('note') or ''}"
    if tr.get("issue") is not None:
        hay += f" #{tr['issue']}"
    if kind in R.NOTIFY_KINDS:
        from labmon.push import CAT_LABELS
        nc = R.notify_category(e)
        hay += f" {nc} {CAT_LABELS.get(nc, '')} " + " ".join(e.get(k) or "" for k in ("to", "channel", "reason", "error"))
    return hay.lower()


def _records_payload(rows: list[dict], q) -> dict:
    """仅查询已按预览账号裁剪的合成行。视图和分类计数先于子筛选与分页。"""
    from labmon import records as R, users as U

    words = (q.q or "").lower().split()
    who = re.compile(rf"(?<![0-9A-Za-z]){re.escape(q.who)}(?![0-9A-Za-z])") if q.who else None
    target = (q.to or "").strip().lower()
    ncat, nres = (q.ncat or "").strip(), (q.nres or "").strip()
    cats, views = Counter(), Counter()
    result = {"view": q.view, "cats": None, "views": None}
    if q.since > 0:
        result["since"] = q.since
    if q.cats or q.cats_only:
        result.update(cats=cats, views=views)
    page = []
    # 同秒记录按写入序号倒序，与 events 表的排序一致。
    for e in sorted(reversed(rows), key=lambda row: row["t"], reverse=True):
        if not e["t"] or e["t"] < q.since or (q.host and q.host not in U._event_hosts(e)):
            continue
        if q.project and q.project not in U._event_projects(e):
            continue
        if who and e.get("who") != q.who and (e.get("who") or not who.search(e.get("msg") or "")):
            continue
        kind = e.get("kind")
        if words:
            hay = _record_text(e)
            if not all(word in hay for word in words):
                continue
        if q.cats or q.cats_only:
            views.update(v for v in R.RECORD_VIEWS if R.view_matches(kind, v))
        if not R.view_matches(kind, q.view):
            continue
        cat = R.cat_of(kind)
        cats[cat] += 1
        if q.cats_only or (q.before is not None and e["t"] >= q.before) or (q.cat and cat != q.cat):
            continue
        if q.pending and (kind != "report" or not R.report_is_pending(e)):
            continue
        if target and (e.get("to") or "").lower() != target:
            continue
        if ncat and (kind not in R.NOTIFY_KINDS or R.notify_category(e) != ncat):
            continue
        if nres and (kind not in R.NOTIFY_KINDS or R.notify_result(e) != nres):
            continue
        page.append(e)
    if not q.cats_only:
        result.update(rows=page[:q.limit], more=len(page) > q.limit)
    return result


class Handler(SimpleHTTPRequestHandler):
    """静态目录，另把看板服务的几个无扩展名的路由对到文件上（/login、/api/me、/api/users）。"""
    ALIAS = {"/login": "/login.html", "/api/users": "/api/users.json",
             "/api/announcements": "/api/announcements.json",
             "/api/account/google-email": "/api/account/google-email.json",
             "/api/colab/pools": "/api/colab/pools.json",
             "/api/colab/invitations": "/api/colab/invitations.json",
             "/api/colab/drive-oauth-client": "/api/colab/drive-oauth-client.json",
             "/api/hosts": "/api/hosts.json",
             "/api/hosts/external/candidates": "/api/hosts/external/candidates.json",
             "/api/pools/options": "/api/pools/options.json",
             "/api/pools/expand/preview": "/api/pools/expand/preview.json",
             "/api/ephemeral/usage": "/api/ephemeral/usage.json"}
    prefix = ""                                     # --prefix：上面几条也挂在前缀下

    def _send_json(self, status: int, obj: dict, *, etag_prefix: str = "", no_store: bool = False) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        etag = f'"{etag_prefix}-{hashlib.sha256(body).hexdigest()[:12]}"' if etag_prefix else ""
        if etag and status == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        elif etag:
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_disk_api(self, rel_path: str, query: str) -> bool:
        from labmon import api as A, users as U


        if rel_path not in ("/api/disk/tree", "/api/disk/public", "/api/disk/detail.json"):
            return False
        fp = Path(self.translate_path(self.prefix + "/api/disk/domains_data.json"))
        if not fp.is_file():
            self._send_json(404, {"error": "存储项不可见或不存在"})
            return True
        store = json.loads(fp.read_text(encoding="utf-8"))
        dmap = store.get("map") or {}
        qs = A.disk_query_params(query)
        if rel_path == "/api/disk/detail.json":
            dom_id = (qs.get("domain") or store.get("default_domain") or "").strip()
            entry = dmap.get(dom_id)
            if not entry or not isinstance(entry.get("detail"), dict):
                self._send_json(404, {"error": "存储项不可见或不存在"})
                return True
            self._send_json(200, {"disk": entry["detail"], "generated": store.get("generated")}, etag_prefix=f"preview-dkdet-{dom_id}")
            return True

        is_pub = rel_path == "/api/disk/public"

        def load() -> list[dict]:
            domain = qs.get("domain")
            if not domain:
                default = store.get("default_domain")
                return sorted(dmap.values(), key=lambda e: e["summary"]["domain_id"] != default)
            entry = dmap.get(domain or store.get("default_domain"))
            if not entry:
                raise U.Denied(404, "存储项不可见或不存在")
            return [entry]

        try:
            result = A.disk_query_result(qs, is_pub, load)
        except U.Denied as exc:
            self._send_json(exc.code, {"error": exc.msg})
        else:
            self._send_json(200, result, etag_prefix="preview-dkpub" if is_pub else "preview-dktree")
        return True

    def _serve_project_api(self, rel_path: str, query: str) -> bool:
        import re
        from labmon import collect as C, serve as SV

        m = re.fullmatch(r"/p/([^/]+)/(snapshot\.json|jobs\.json|resources\.json)", rel_path)
        if not m:
            return False
        pid, name = m.group(1), m.group(2)
        qs = parse_qs(query, keep_blank_values=True)
        if name == "snapshot.json" and qs.get("lite") != ["1"]:
            return False
        fp = Path(self.translate_path(f"{self.prefix}/p/{pid}/snapshot.json"))
        if not fp.is_file():
            self._send_json(503, {})
            return True
        full = json.loads(fp.read_text(encoding="utf-8"))
        if not full.get("revisions") or not full.get("content_rev"):
            C.project_revisions(full)
        if name == "snapshot.json":
            self._send_json(200, SV.project_lite_projection(full), etag_prefix=f"preview-plite-{pid}")
            return True
        if name == "resources.json":
            payload = {"id": full.get("id") or pid, "generated": full.get("generated"), "content_rev": full["content_rev"], **SV._project_resources(full)}
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            etag = f'W/"preview-pres-{pid}-{full["revisions"]["resources"]}"'
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and (inm == "*" or any(part.strip().removeprefix("W/") == etag.removeprefix("W/") for part in inm.split(","))):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return True
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return True
        try:
            pq = SV._project_jobs_query(qs)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return True
        payload = {"id": full.get("id") or pid, "generated": full.get("generated"), "content_rev": full["content_rev"], **SV._project_jobs(full, pq)}
        self._send_json(200, payload, etag_prefix=f"preview-pjobs-{pid}")
        return True

    def _serve_records(self) -> None:
        from labmon.http_contract import parse_records_query
        from labmon.util import now
        try:
            query = parse_records_query(self.path, now())
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        path = Path(self.translate_path(self.prefix + "/records.json"))
        expanded = path.with_name("records_all.json")
        if (query.scope == "all" or query.host or query.project) and expanded.is_file():
            path = expanded
        if not path.is_file():
            return self._send_json(404, {"error": "预览记录不存在"})
        rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
        return self._send_json(200, _records_payload(rows, query), etag_prefix="records")

    def do_GET(self):
        u = urlsplit(self.path)
        rel_p = u.path[len(self.prefix):] if self.prefix and u.path.startswith(self.prefix + "/") else (u.path if not self.prefix else "")
        if rel_p == "/api/me":
            me = Path(self.translate_path(self.prefix + "/me.json"))
            if not me.is_file():
                return self._send_json(404, {"error": "预览账号不存在"}, no_store=True)
            return self._send_json(200, json.loads(me.read_text(encoding="utf-8")), no_store=True)
        if rel_p == "/records.json":
            return self._serve_records()
        if rel_p.startswith("/p/") and self._serve_project_api(rel_p, u.query):
            return
        if self.prefix and u.path.startswith(self.prefix + "/api/disk/"):
            if self._serve_disk_api(u.path[len(self.prefix):], u.query):
                return
        elif not self.prefix and u.path.startswith("/api/disk/"):
            if self._serve_disk_api(u.path, u.query):
                return
        colab_pfx = self.prefix + "/api/colab/pools/"
        if u.path.startswith(colab_pfx):
            rest = u.path[len(colab_pfx):]
            if rest.endswith("/series") or rest.endswith("/host") or rest.endswith("/members"):
                import re
                from urllib.parse import unquote
                suffix = "/series" if rest.endswith("/series") else ("/host" if rest.endswith("/host") else "/members")
                raw_pid = rest[:-len(suffix)]
                # 严格复刻 serve.py 路由正则：必须带字面 "colab:" 前缀（若前端误编码成 colab%3A 应 404 暴露）
                if re.fullmatch(r"colab:[^/]+", raw_pid):
                    cpid = unquote(raw_pid)
                    if suffix == "/series":
                        qs = parse_qs(u.query, keep_blank_values=True)
                        rk = (qs.get("range") or qs.get("win") or ["24h"])[0].strip()
                        if rk not in ("24h", "7d", "30d"):
                            body = json.dumps({"error": "range 参数仅支持 24h、7d 或 30d"}, ensure_ascii=False).encode("utf-8")
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        fp = Path(self.translate_path(f"{colab_pfx}{cpid}/series_{rk}.json"))
                    elif suffix == "/host":
                        fp = Path(self.translate_path(f"{colab_pfx}{cpid}/host.json"))
                    else:
                        fp = Path(self.translate_path(f"{colab_pfx}{cpid}/members.json"))
                    if fp.is_file():
                        body = fp.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
        if u.path == self.prefix + "/api/host/maint":
            fp = Path(self.translate_path(self.prefix + "/api/host/maint_details.json"))
            if fp.is_file():
                hid = (parse_qs(u.query).get("id") or [""])[0]
                data = json.loads(fp.read_text(encoding="utf-8"))
                det = data.get(hid) or {"state": "idle", "reason": "没有维护", "running": 0, "reboot_risk": False, "blocked": False, "failures": 0, "can_cancel": False, "can_finish": False, "can_reset": False}
                body = json.dumps({"maintenance": det}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)
            return
        if u.path == self.prefix + "/api/queue/log":
            fp = Path(self.translate_path(self.prefix + "/api/queue/logs.json"))
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            key_r = "|".join([qs.get("project", ""), qs.get("host", ""), qs.get("jobs", ""), qs.get("job", ""), qs.get("attempt_id", ""), qs.get("root", "")])
            key_nr = "|".join([qs.get("project", ""), qs.get("host", ""), qs.get("jobs", ""), qs.get("job", ""), qs.get("attempt_id", "")])
            data = json.loads(fp.read_text(encoding="utf-8")) if fp.is_file() else {}
            hit = data.get(key_r) or data.get(key_nr) or data.get("|".join([qs.get("project", ""), qs.get("host", ""), qs.get("jobs", ""), qs.get("job", ""), ""]))
            body = json.dumps({"ok": True, **(hit if isinstance(hit, dict) else {"text": "[离线预览合成日志]\n任务运行中…", "lines": 2, "online": True, "source": "live"})}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == self.prefix + "/api/overview/occ.json":
            fp = Path(self.translate_path(self.prefix + "/api/overview/occ_full.json"))
            if fp.is_file():
                import math as _math
                data = json.loads(fp.read_text(encoding="utf-8"))
                qs = {k: v[0] for k, v in parse_qs(u.query).items()}
                plan_only = (qs.get("plan_only") or "").strip().lower() in ("1", "true", "yes")
                gen = float(data.get("generated") or 0)
                from labmon.users import occ_days
                days = occ_days(qs.get("days"))
                project = qs.get("project")
                fh = None
                if "plan_from_h" in qs:
                    try:
                        fh = max(0, min(720, int(_math.floor(float(qs["plan_from_h"])))))
                    except (ValueError, TypeError):
                        pass
                uh = None
                if "plan_until_h" in qs:
                    try:
                        uv = float(qs["plan_until_h"])
                        if 0 < uv <= 720:
                            uh = int(_math.ceil(uv))
                    except (ValueError, TypeError):
                        pass
                eff_from = (gen + fh * 3600.0) if fh is not None else None
                eff_until = (gen + uh * 3600.0) if uh is not None else None
                since = None if plan_only else (gen - days * 86400.0)
                out_occ: dict = {}
                plan_more = False
                plan_end = None
                for hid, rows in (data.get("occ") or {}).items():
                    kept = []
                    for r in rows or []:
                        st = r.get("st")
                        is_plan = (st == "plan")
                        if project and (r.get("p") != project or is_plan):
                            continue
                        if plan_only and not is_plan:
                            continue
                        if is_plan:
                            t1 = r.get("t1")
                            if isinstance(t1, (int, float)) and (plan_end is None or t1 > plan_end):
                                plan_end = float(t1)
                            t0 = r.get("t0")
                            if eff_from is not None and isinstance(t0, (int, float)) and t0 < eff_from:
                                continue
                            if eff_until is not None and isinstance(t0, (int, float)) and t0 >= eff_until:
                                plan_more = True
                                continue
                        elif since is not None and st not in ("run", "plan"):
                            t1 = r.get("t1")
                            if isinstance(t1, (int, float)) and t1 < since:
                                continue
                        kept.append(r)
                    if kept or not (plan_only or project):
                        out_occ[hid] = kept
                resp: dict = {"occ": out_occ, "generated": data.get("generated"), "plan_more": plan_more, "plan_end": plan_end}
                if plan_only:
                    resp["plan_only"] = True
                else:
                    resp["days"] = int(days) if days == int(days) else round(days, 3)
                if eff_from is not None:
                    resp["plan_from"] = eff_from
                if eff_until is not None:
                    resp["plan_until"] = eff_until
                body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                etag = f'"preview-occ-{hashlib.sha256(body).hexdigest()[:12]}"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "private, no-cache")
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        pool_pfx = self.prefix + "/api/pool/"
        if u.path.startswith(pool_pfx) and u.path.endswith("/queue.json"):
            pid = u.path[len(pool_pfx):-len("/queue.json")]
            if pid and "/" not in pid:
                f_path = Path(self.translate_path(f"{pool_pfx}{pid}/queue_all.json"))
                if f_path.is_file():
                    data = json.loads(f_path.read_text(encoding="utf-8"))
                    qs = {k: v[0] for k, v in parse_qs(u.query).items()}
                    try:
                        off = max(0, int(qs.get("offset") or 0))
                        lim = max(1, min(500, int(qs.get("limit") or 120)))
                    except ValueError:
                        body = json.dumps({"error": "分页参数不合法"}, ensure_ascii=False).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    all_items = list(data.get("items") or [])
                    pf = (qs.get("project") or "").strip()
                    if pf:
                        all_items = [w for w in all_items if not w.get("other") and str(w.get("project") or "") == pf]
                    page = all_items[off:off + lim]
                    resp = {
                        "pool_id": pid, "items": page, "total": len(all_items),
                        "offset": off, "limit": lim, "has_more": (off + len(page)) < len(all_items),
                        "generated": data.get("generated"),
                    }
                    if "colors" in data:
                        resp["colors"] = data["colors"]
                    if "proj_meta" in data:
                        resp["proj_meta"] = data["proj_meta"]
                    body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    etag = f'"preview-pq-{pid}-{off}-{lim}-{hashlib.sha256(body).hexdigest()[:12]}"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "private, no-cache")
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps({"error": "没有这个算力池或无权查看"}, ensure_ascii=False).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        host_pfx = self.prefix + "/api/host/"
        if (u.path.startswith(pool_pfx) or u.path.startswith(host_pfx)) and u.path.endswith("/series.json"):
            is_host_ser = u.path.startswith(host_pfx)
            pfx = host_pfx if is_host_ser else pool_pfx
            tid = u.path[len(pfx):-len("/series.json")]
            qs = parse_qs(u.query, keep_blank_values=True)
            raw_r = qs.get("range")
            if tid and "/" not in tid and (not is_host_ser or raw_r is not None):
                from labmon.pool import POOL_SERIES_RANGES
                rk = "24h" if raw_r is None else (raw_r[0].strip() if len(raw_r) == 1 else "")
                if rk not in POOL_SERIES_RANGES:
                    body = json.dumps({"error": "range 参数仅支持 24h、7d 或 30d"}, ensure_ascii=False).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                f_path = Path(self.translate_path(f"{pfx}{tid}/series_{rk}.json"))
                if f_path.is_file():
                    body = f_path.read_bytes()
                    etag_kind = "host" if is_host_ser else "pool"
                    etag = f'"preview-{etag_kind}-{tid}-{rk}-{hashlib.sha256(body).hexdigest()[:12]}"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "private, no-cache")
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                msg = "没有这台共享主机或无权查看" if is_host_ser else "没有这个算力池或无权查看"
                body = json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        qs_all = parse_qs(u.query)
        want_all = (qs_all.get("scope") or [""])[0] == "all"
        if u.path == self.prefix + "/overview.json" and want_all:
            fp_all = Path(self.translate_path(self.prefix + "/overview_all.json"))
            if fp_all.is_file():
                return self._send_json(200, json.loads(fp_all.read_text(encoding="utf-8")), etag_prefix="ov-all")
        if u.path == self.prefix + "/api/projects" and want_all:
            fp_pa = Path(self.translate_path(self.prefix + "/api/projects_all.json"))
            if fp_pa.is_file():
                return self._send_json(200, json.loads(fp_pa.read_text(encoding="utf-8")))
        maint_pfx = self.prefix + "/api/maintenance/operations/"
        if u.path.startswith(maint_pfx):
            oid = u.path[len(maint_pfx):]
            if oid and "/" not in oid:
                return self._get_maint_op(oid)
        if u.path == self.prefix + "/api/hosts" and want_all:
            fp_ha = Path(self.translate_path(self.prefix + "/api/hosts_all.json"))
            if fp_ha.is_file():
                return self._send_json(200, json.loads(fp_ha.read_text(encoding="utf-8")))
        if u.path == self.prefix + "/api/colab/pools" and want_all:
            fp_ca = Path(self.translate_path(self.prefix + "/api/colab/pools_all.json"))
            if fp_ca.is_file():
                return self._send_json(200, json.loads(fp_ca.read_text(encoding="utf-8")))
        super().do_GET()

    def _post_recover_settings(self, req: dict) -> None:
        rec_path = Path(self.translate_path(self.prefix + "/fleet/recover.json"))
        if not rec_path.is_file():
            return self._send_json(404, {"error": "离线预览未初始化故障恢复策略"})
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        sid = str(req.get("sid") or "").strip()
        enabled = req.get("enabled")
        if not sid or not isinstance(enabled, bool):
            return self._send_json(400, {"error": "sid 与布尔 enabled 必填"})
        policies = data.setdefault("policies", {})
        cur = policies.get(sid)
        if not isinstance(cur, dict):
            return self._send_json(404, {"error": f"未找到主机 {sid} 的策略"})
        t1 = (cur.get("targets") or [{}])[0]
        primary_pool = str(t1.get("pool") or "")
        if not enabled:
            policies[sid] = {"enabled": False, "wait_s": int(cur.get("wait_s") if cur.get("wait_s") is not None else 180),
                             "force_ack": False, "targets": [t1]}
        else:
            raw_fb = req.get("fallback_targets")
            if not isinstance(raw_fb, list) or not (1 <= len(raw_fb) <= 4):
                return self._send_json(400, {"error": "启用回退时须传 1–4 档备选池"})
            seen = {primary_pool} if primary_pool else set()
            fb = []
            for item in raw_fb:
                if not isinstance(item, dict):
                    return self._send_json(400, {"error": "备选档位格式无效"})
                pool = str(item.get("pool") or "").strip()
                spec = str(item.get("spec") or "").strip()
                if not pool or pool in seen:
                    return self._send_json(400, {"error": f"备选池无效或重复：{pool}"})
                seen.add(pool)
                fb.append({"pool": pool, "spec": spec})
            wait_s = req.get("wait_s", 180)
            if isinstance(wait_s, bool) or not isinstance(wait_s, int) or not (0 <= wait_s <= 1800):
                return self._send_json(400, {"error": "wait_s 须为 0–1800 的整数"})
            force_ack = req.get("force_ack", False)
            if not isinstance(force_ack, bool):
                return self._send_json(400, {"error": "force_ack 须为布尔值"})
            policies[sid] = {"enabled": True, "wait_s": wait_s, "force_ack": force_ack, "targets": [t1, *fb]}
        rec_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self._send_json(200, data)

    def _read_json_body(self) -> dict | None:
        n = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            req = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return None
        return req if isinstance(req, dict) else None

    def _sync_preview_overview_quiet(self, hid: str, quiet: bool) -> None:
        ov_path = Path(self.translate_path(self.prefix + "/overview.json"))
        if not ov_path.is_file():
            return
        snap = json.loads(ov_path.read_text(encoding="utf-8"))
        changed = False
        for h in snap.get("hosts") or []:
            if isinstance(h, dict) and h.get("id") == hid:
                h["quiet_offline"] = quiet
                changed = True
        if changed:
            ov_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")

    def _preview_save_host(self, req: dict, *, hid: str | None = None) -> None:
        hosts_path = Path(self.translate_path(self.prefix + "/api/hosts.json"))
        if not hosts_path.is_file():
            return self._send_json(404, {"error": "离线预览未初始化独立主机清单"})
        data = json.loads(hosts_path.read_text(encoding="utf-8"))
        rows = data.setdefault("hosts", [])
        if "quiet_offline" in req and not isinstance(req.get("quiet_offline"), bool):
            return self._send_json(400, {"error": "quiet_offline 须为布尔值"})
        if hid is None:
            new_id = str(req.get("id") or "").strip().lower()
            if not new_id:
                return self._send_json(400, {"error": "缺少主机 id"})
            if any(isinstance(r, dict) and r.get("id") == new_id for r in rows):
                return self._send_json(409, {"error": f"主机 {new_id} 已存在"})
            host = {
                "id": new_id,
                "label": str(req.get("label") or new_id).strip() or new_id,
                "standalone": True,
                "transport": "agent" if req.get("transport") == "agent" else "ssh",
                "platform_kind": str(req.get("platform_kind") or "none"),
                "share": "private",
                "owner": str(req.get("owner") or ""),
                "host_kind": "personal" if req.get("owner") else "public",
                "quiet_offline": bool(req.get("quiet_offline", False)),
                "users": list(req.get("users") or []),
                "data_root": str(req.get("data_root") or "~/.local/share/labmon/work"),
                "ssh": str(req.get("ssh") or "") if req.get("transport") != "agent" else None,
                "port": req.get("port") if req.get("transport") != "agent" else None,
            }
            rows.append(host)
        else:
            host = next((r for r in rows if isinstance(r, dict) and r.get("id") == hid), None)
            if host is None:
                return self._send_json(404, {"error": f"未找到主机 {hid}"})
            for k in ("label", "transport", "platform_kind", "owner", "data_root", "ssh", "port", "users",
                      "lease_until", "python", "disk_warn_gb", "disk_stop_gb", "disk_quota_gb",
                      "cpu_quota", "mem_quota_gb", "vram_quota_gb", "mps_vram_gb", "allow_shared_gpu", "allow_outside_root"):
                if k in req:
                    host[k] = req[k]
            if "quiet_offline" in req:
                host["quiet_offline"] = req["quiet_offline"]
        hosts_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self._sync_preview_overview_quiet(host["id"], bool(host.get("quiet_offline")))
        return self._send_json(200, {"ok": True, "host": host, "msg": "已保存（离线预览模拟）"})

    def do_PATCH(self):
        u = urlsplit(self.path)
        m = re.fullmatch(re.escape(self.prefix) + r"/api/hosts/(?:external/)?([^/]+)", u.path)
        if not m:
            self.send_response(501)
            self.end_headers()
            return
        req = self._read_json_body()
        if req is None:
            return self._send_json(400, {"error": "无效 JSON"})
        return self._preview_save_host(req, hid=unquote(m[1]))

    def _post_push_prefs(self, req: dict) -> None:
        me_path = Path(self.translate_path(self.prefix + "/me.json"))
        if not me_path.is_file():
            return self._send_json(404, {"error": "离线预览未初始化账号信息"})
        from labmon import push as P
        me = json.loads(me_path.read_text(encoding="utf-8"))
        cur = me.get("push") if isinstance(me.get("push"), dict) else {}
        if not cur.get("set"):
            return self._send_json(400, {"error": "还没填推送：先填写推送方式与密钥"})
        if "push" in req or not ({"mute", *P.PREFERENCES} & req.keys()):
            return self._send_json(501, {"error": "离线预览仅支持切换推送偏好"})
        try:
            prefs = P.preferences({**cur, **req})
            mute = P.parse_mute(req["mute"], "推送") if "mute" in req else list(cur.get("mute") or [])
        except P.ConfError as e:
            return self._send_json(400, {"error": str(e)})
        fake_conf = {"push": cur.get("kind") or "bark", "server": cur.get("server") or "https://api.day.app",
                     "key": "demo", "encrypt_key": None, "mute": mute, **prefs}
        nxt = {**cur, "mute": mute, **prefs, "dnd_active": P.dnd_active(fake_conf)}
        me["push"] = nxt
        me_path.write_text(json.dumps(me, ensure_ascii=False), encoding="utf-8")
        return self._send_json(200, {"msg": "已更新推送偏好（离线预览）", "push": nxt})

    def _post_pool_expand(self, req: dict, *, cancel: bool = False) -> None:
        fp = Path(self.translate_path(self.prefix + "/api/pools/expand/preview.json"))
        if not fp.is_file():
            return self._send_json(404, {"error": "当前入口不提供内网管理操作"})
        items = req.get("items")
        drain_running = req.get("drain_running", False)
        if not isinstance(items, list) or not 1 <= len(items) <= 20 or type(drain_running) is not bool:
            return self._send_json(400, {"error": "每批须选 1 至 20 份，drain_running 须为布尔值"})
        seen: set[tuple] = set()
        for it in items:
            if (not isinstance(it, dict)
                    or not all(isinstance(it.get(k), str) and it[k] for k in ("project", "pool", "root", "jobs", "revision"))
                    or not isinstance(it.get("target_pools"), list) or not it["target_pools"]
                    or not all(isinstance(pid, str) and pid for pid in it["target_pools"])):
                return self._send_json(400, {"error": "请提交不重复的完整预览身份"})
            key = (it["project"], it["pool"], it["root"], it["jobs"])
            if key in seen:
                return self._send_json(400, {"error": "请提交不重复的完整预览身份"})
            seen.add(key)
        data = json.loads(fp.read_text(encoding="utf-8"))
        cur_items = data.get("items") or []
        by_key = {(x["project"], x["pool"], x["root"], x["jobs"]): x for x in cur_items}
        results, remove_keys = [], set()
        for it in items:
            key = (it["project"], it["pool"], it["root"], it["jobs"])
            cur = by_key.get(key)
            if not cur or cur.get("revision") != it["revision"] or cur.get("target_pools") != it["target_pools"]:
                results.append({**it, "auto_expand": False, "status": "skipped", "reason": "登记或资格已变化，请重新预览"})
                continue
            if cancel:
                if cur.get("status") == "draining":
                    cur["status"] = "running"
                    cur["reason"] = "在跑任务结束后可扩池"
                    results.append({**cur, "status": "cancelled", "reason": "已取消排空"})
                else:
                    results.append({**cur, "status": "skipped", "reason": "登记或资格已变化，请重新预览"})
            elif cur.get("status") == "ready":
                remove_keys.add(key)
                results.append({**cur, "status": "expanded", "reason": "已扩池"})
            elif cur.get("status") == "running":
                if drain_running:
                    cur["status"] = "draining"
                    cur["reason"] = "停止补位，等待在跑任务结束"
                    results.append({**cur})
                else:
                    results.append({**cur})
            else:
                results.append({**cur})
        data["items"] = [x for x in cur_items if (x["project"], x["pool"], x["root"], x["jobs"]) not in remove_keys]
        fp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self._send_json(200, {"items": results})

    def _maint_preview_store(self) -> Path:
        return Path(self.translate_path(self.prefix + "/api/maintenance_ops.json"))

    def _get_maint_op(self, oid: str) -> None:
        fp = self._maint_preview_store()
        ops = json.loads(fp.read_text(encoding="utf-8")) if fp.is_file() else {}
        if oid not in ops:
            return self._send_json(404, {"error": "没有这条操作记录"})
        return self._send_json(200, ops[oid])

    def _post_maint_preview(self, req: dict) -> None:
        if req.get("action") != "retry":
            return self._send_json(400, {"error": "请明确指定一个项目、入口、目录、清单和失败任务"})
        return self._send_json(200, {
            "ok": True, "eligible": True, "preview_id": "pv-preview-0001", "expires_in": 120,
            "actor": "boss", "owner": "amy", "action": "retry",
            "project": str(req.get("project") or ""), "host": str(req.get("host") or ""),
            "root": str(req.get("root") or ""), "queue": str(req.get("jobs") or ""),
            "job": str(req.get("job") or ""), "status": "failed",
            "effect": "重新排队，不修改实验命令。将通知原主人与实验会话。",
            "joint_state": "reduced", "active_pools": ["pool-east"],
            "joint_hint": "当前仅在剩余有效池运行",
        })

    def _post_maint_retry(self, req: dict) -> None:
        from pages import snapshots as S
        oid = str(req.get("operation_id") or "")
        reason = str(req.get("reason") or "").strip()
        if not oid or len(reason) < 4 or req.get("confirmed") is not True:
            return self._send_json(400, {"error": "请提供预览编号、操作编号、原因并明确确认"})
        receipt = {
            "operation_id": oid, "t": S.NOW, "actor": "boss", "owner": "amy",
            "project": "proj-amy", "host": "srv-a", "action": "retry",
            "queue": "jobs/q1.txt", "job": "amy_failed_s1", "reason": reason,
            "before": "failed", "after": "queued", "result": "succeeded",
            "ok": True, "maybe": False, "notification": "sent", "wake": "sent",
            "retried": ["amy_failed_s1"], "retry_seq": 2, "state_id": "st-preview-2",
        }
        fp = self._maint_preview_store()
        ops = json.loads(fp.read_text(encoding="utf-8")) if fp.is_file() else {}
        ops[oid] = receipt
        fp.write_text(json.dumps(ops, ensure_ascii=False), encoding="utf-8")
        return self._send_json(200, receipt)

    def do_POST(self):
        u = urlsplit(self.path)
        if u.path in (self.prefix + "/api/maintenance/preview", self.prefix + "/api/maintenance/retry"):
            req = self._read_json_body()
            if req is None:
                return self._send_json(400, {"error": "无效 JSON"})
            return self._post_maint_preview(req) if u.path.endswith("/preview") else self._post_maint_retry(req)
        if u.path in (self.prefix + "/api/pools/expand/apply", self.prefix + "/api/pools/expand/cancel"):
            req = self._read_json_body()
            if req is None:
                return self._send_json(400, {"error": "无效 JSON"})
            return self._post_pool_expand(req, cancel=u.path.endswith("/cancel"))
        if u.path == self.prefix + "/api/push":
            req = self._read_json_body()
            if req is None:
                return self._send_json(400, {"error": "无效 JSON"})
            return self._post_push_prefs(req)
        if u.path in (self.prefix + "/api/hosts", self.prefix + "/api/hosts/external"):
            req = self._read_json_body()
            if req is None:
                return self._send_json(400, {"error": "无效 JSON"})
            return self._preview_save_host(req)
        if u.path == self.prefix + "/fleet/recover/settings":
            n = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(n) if n > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                req = {}
            return self._post_recover_settings(req if isinstance(req, dict) else {})
        if u.path != self.prefix + "/fleet/merge/preview":
            self.send_response(501)
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            req = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            req = {}
        ov_path = Path(self.translate_path(self.prefix + "/overview.json"))
        snap = json.loads(ov_path.read_text(encoding="utf-8")) if ov_path.is_file() else {}
        fl = snap.get("fleet") or {}
        srvs = {s["id"]: s for s in [*(fl.get("servers") or []), *(fl.get("mine") or [])]}
        ids = [str(x) for x in (req.get("ids") or []) if str(x) in srvs]
        ack = {str(x) for x in (req.get("ack") or [])}
        fb = bool(req.get("fallback_single", True))
        if len(ids) < 2:
            body = json.dumps({"error": "合并多卡至少需要选择 2 台服务器"}, ensure_ascii=False).encode("utf-8")
            self.send_response(409)
        else:
            sel = [srvs[i] for i in ids]
            holder = str(req.get("person") or sel[0]["holder"])
            gpus = sum(max(1, int(s.get("gpus") or 1)) for s in sel)
            sources = []
            need_ack_ids, unacked_ids = [], []
            for s in sel:
                need = s.get("state") in ("job", "unknown") or bool((s.get("lw") or {}).get("risk"))
                acked = (not need) or (s["id"] in ack)
                if need:
                    need_ack_ids.append(s["id"])
                    if not acked:
                        unacked_ids.append(s["id"])
                sources.append({"id": s["id"], "holder": s["holder"], "label": s.get("label") or s["holder"],
                                "job": s.get("job") or s["holder"], "port": int(s.get("port") or 22), "mine": bool(s.get("mine")),
                                "gpus": max(1, int(s.get("gpus") or 1)), "state": s.get("state"), "work": "",
                                "lw": s.get("lw"), "blocked": False, "need_ack": need, "acked": acked,
                                "risk": ("在跑实验或本地盘有写入，合并将停止并清空" if need else None)})
            items = [
                {"code": "scope", "item": "合并范围", "ok": True, "note": f"{len(sel)} 台同节点单机（Node-A）→ {gpus} 卡"},
                {"code": "job", "item": "作业名", "ok": True, "note": holder},
                {"code": "port", "item": "端口", "ok": True, "note": f"{sel[0].get('port', 15151)}（沿用原端口）"},
                {"code": "quota", "item": "配额", "ok": True, "note": "净增 0 卡（预览合成数据）"},
                {"code": "spec", "item": "规格", "ok": gpus <= 4, "note": "Node-A 单节点上限 4 卡"},
            ]
            if unacked_ids:
                items.append({"code": "ack", "item": "运行态确认", "ok": False, "note": f"{'、'.join(unacked_ids)} 需要勾选确认"})
            elif need_ack_ids:
                items.append({"code": "ack", "item": "运行态确认", "ok": True, "note": f"已确认 {'、'.join(need_ack_ids)}"})
            bad = [x for x in items if x["ok"] is False]
            out = {
                "ok": True, "ids": ids, "pool": sel[0].get("pool"), "private": False, "spec": "s2a", "spec_name": "Node-A",
                "spec_max_gpus": 4, "gpus": gpus, "holder": holder, "person": holder, "job": holder, "to_me": False, "mine": False,
                "port": int(sel[0].get("port") or 15151), "port_why": "沿用原端口", "nodes": ["root@192.0.2.9"],
                "image": "registry.local/lab/ubuntu:base", "image_src": "这人的设置", "run_cmd": "sleep infinity",
                "fallback_single": fb, "sources": sources, "need_ack_ids": need_ack_ids, "unacked_ids": unacked_ids,
                "need_ack": bool(need_ack_ids), "items": items,
                "warnings": ["离线预览合成结果：停旧后 0 休眠直发多卡，实际执行需连接看板与内网平台。"],
                "can_merge": not bad, "block_reason": (f"{bad[0]['item']}：{bad[0]['note']}" if bad else None),
                "after": f"合并完成后保留 1 台 {gpus} 卡组内服务器（归属 {holder}）", "checked_at": snap.get("generated"),
            }
            body = json.dumps(out, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def translate_path(self, path):
        p = urlsplit(path).path
        al = {self.prefix + k: self.prefix + v for k, v in self.ALIAS.items()}
        if p in al:
            return super().translate_path(al[p])
        av_pfx = self.prefix + "/api/avatar/"
        if p.startswith(av_pfx) and "." not in p[len(av_pfx):]:
            return super().translate_path(p + ".png")
        return super().translate_path(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--kind", choices=KINDS, default="normal", help="快照：正常、恶意字符串、字段大量缺省、高并行短任务、大量小规模并行（项目页的紧凑视图）、借来的主机过了约定时间、车道的清单名长、清单搬走后原主机在跑完一格、依赖多且跨两台主机、算力池开了共享队列（#581）、时间线性能基准（#650）、多卡主机与模型并行（#889）")
    ap.add_argument("--as", dest="who", choices=AS, default="admin", help="我是谁：内网管理员、公网管理员、普通用户、刚加入的普通用户")
    ap.add_argument("--prefix", default="", help="照反代挂在这个路径前缀下（如 /pfx，#165）")
    a = ap.parse_args()
    pfx = "/" + a.prefix.strip("/") if a.prefix.strip("/") else ""
    if a.port == 8765:
        sys.exit("8765 是看板服务的端口，换一个")
    for s in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):     # 被 kill、关掉终端也走 finally（kill -9 接不住）
        if s is not None:
            signal.signal(s, lambda *_: sys.exit(0))
    tmp = tempfile.mkdtemp(prefix="labmon-preview-")
    os.environ.update(LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1", LABMON_LAN="off",
                      LABMON_STATE=str(Path(tmp, "state")), LABMON_HOSTS=str(ROOT / "tests" / "_no_user_hosts.toml"))
    try:     # 退出（Ctrl-C、端口被占、渲染出错）都删掉临时目录
        top = Path(tmp, "site")
        out = top / pfx.lstrip("/") if pfx else top
        ids = build(out, a.kind, accounts(a.who, kind=a.kind))
        hosts = [h["id"] for h in json.loads((out / "overview.json").read_text(encoding="utf-8")).get("hosts") or []]
        try:
            Handler.prefix = pfx
            srv = ThreadingHTTPServer(("127.0.0.1", a.port), functools.partial(Handler, directory=str(top)))
        except OSError as e:
            sys.exit(f"端口 {a.port} 用不了（{e.strerror or e}），换一个 --port")
        print(f"预览：http://127.0.0.1:{a.port}{pfx}/  （目录 {out}，退出时删除）")
        print(f"路由：#/  #/hosts  #/hosts/scm  #/hosts/custom  #/colab  #/disk  #/people  #/host/{hosts[0] if hosts else '<id>'}  {'  '.join('#/p/' + i for i in ids) or '（这身份没有可见项目）'}  #/me  /login（--as {a.who}）", flush=True)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            from labmon import store as _store
            _store.close_all()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
