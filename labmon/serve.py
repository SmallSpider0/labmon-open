"""本地看板服务：一个进程里定时采集（每个项目一个线程），并用 HTTP 提供页面。

    labmon serve [--port 8765] [--public-port P]

- 项目从登记加载（<状态根>/projects/<id>/，projects.py，#161）：labmon project push 登记、archive 收起；运行中每轮全局采集前对齐（Server.sync），
  经接口推上来的当场加上。

- 两个入口（#160），都只绑 127.0.0.1：内网入口（--port，Server，持有项目、采集线程与组内服务器这些状态）；
  给了 --public-port 另起公网入口（Listener，给隧道接，共用内网入口的状态）。平台操作按账号许可，部署等纯内网路由用 ROUTES 的 lan，公网入口回 404。
- 一律要登录（users.py）：浏览器用账号口令换会话（Cookie labmon_s），命令行与脚本用令牌（Authorization: Bearer）；没有“来自本机就放行”。
  鉴权只经 Handler._allow：按路由表要的作用域、是否只给管理员调 users.check。没登录的页面 302 到 login?next=…，JSON 回 401。
- 普通用户（本单元只读）看不到组内服务器：/fleet/* 一律 403；/、/overview.json、/records.json 去掉组内相关的部分（users.view、users.visible）。
- 离线页面由后台线程写到各项目输出目录（projects.out_dir）的 index.html，file:// 打开作为后备（只读）；看板服务发页面时把 ME（users.me）填进去。
- 配置文件改动后，下一轮采集自动重读（不用重启服务）。
- 防跨站（Handler._gate，#158）：Host 只认 127.0.0.1、localhost 加这个入口的端口，不认的 403；
  POST、PUT 都要 Content-Type: application/json（没请求体的也带，写 {}），否则 415；带了 Sec-Fetch-Site 的只认 same-origin、none，否则 403。

账号（JSON 进出，都过 _gate；详见 docs/api.md）：
    GET  /login             登录页（不要登录；已登录的直接回 next）
    GET  /healthz           探活（不要登录，#165）：只回 {ok, primary, last_collect, maint_until}，给 TX 的看门狗
    POST /api/login {"name", "password"}、/api/setup {"name", "code", "password"}（用设置码设口令）、/api/logout：成功种、清会话 Cookie
    GET  /api/announcements 当前可见公告，管理员另有全部手工公告
    POST /api/announcements 发布；/update 修改、/remove 撤下（内网管理员，主节点）
    GET  /api/me            我是谁：名字、角色、作用域、入口、能不能做平台操作（ops）与写操作（write）；浏览器会话另有自己的会话与令牌
    POST /api/password {"old", "new"}、/api/tokens/add {"name", "scopes", "never_expire"?}（回原文，只这一次）、/api/revoke {"id"}（自己的会话或令牌）：只认浏览器会话
    GET  /api/users、POST /api/users/add {"name", "person", "admin", "ssh_setup"?}（person 是已登记的组内人员；回设置码）、role {"name", "admin"}、
                            ssh-setup {"name", "enabled"}、public-ops {"name", "enabled"}、
                            reset {"name"}（回设置码；这人的会话与令牌一并失效，#18）、revoke {"name", "id"?}、remove {"name"}：管理员，只在内网入口（#17）

部署（#164，deploy.py；管理员的 deploy 作用域）：
    GET  /api/admin/deploy[?diag=1]  只在内网入口：在跑的提交（commit）、checkout 现在的（head）、启动时刻、正在做的平台操作（busy）、这次启动以来日志里的 Traceback；带 diag=1 另附轻量只读进程自诊 diag（#536）
    POST /api/admin/deploy {"bundle": git bundle 的 base64}  只在内网入口：快进 checkout 的 main（不是快进、平台操作在做时 409），改了代码的等平台操作做完后重启
    POST /api/admin/deploy/restart {"action", "request_id"}  只在内网入口：本机部署准备或撤销重启
    POST /api/deploy/tell {"commit", "commits"?, "files"?, "restart"?, "worker"?, "projects"?}  只在内网入口（仅主服务，#275）：部署验收通过后经 records.tell 通知未归档活跃实验会话
    POST /api/admin/tell {"project", "msg"}  管理员（admin 作用域，仅主服务，#1196）：经 records.tell 向指定活跃项目实验会话发送定向提醒并立即唤醒采集与 wait
    POST /api/report/deployed {"before"}  只在内网入口（仅主服务，#657）：服务核对通过后把 before 之前标为已修复的问题报告推进为已部署、静默通知项目会话，回待处理条数与未分诊摘要
    POST /api/worker/start {"host"}  双路径鉴权（#483）：管理员限内网入口 + deploy/admin 作用域，普通用户限本人名下独立外部主机（不限入口），回 {"rc", "out"}
    GET  /api/me 另带 commit、started：在跑的代码是哪个提交、何时启动

项目配置（#161，projects.py；docs/api.md）：
    GET  /api/project/<id>/config   看板上的配置 {id, ver, text, files, archived}，头里 ETag: "<ver>"（read）；没登记 404
    PUT  /api/project/<id>/config {"text", "files": {done_when 的路径: 内容或 null}}，头 If-Match: "<上次同步的版本>"（project）：
                            第一次推就是登记（不用 If-Match）；已登记的没带 428、对不上 412（回 {"error", "ver"}）、已归档 409、校验不过 400；
                            改了 [[hosts]]、[[queues]]（projects.GUARDED）要平台操作的权限（admin 作用域、入口获准），不然 403；成功回 {id, ver, created, changed, msg}
    GET  /api/project/<id>/status|disk|records[?host=&cat=&q=&limit=]   实验会话的只读命令（#52，api.status、api.disk、api.records；read，普通用户只看自己的项目）：
                            回 {rc, out, err, data}，命令行打 out，--json 打 data（status 是项目快照原样、disk 是 disk.project_storage、records 是记录行）；没登记 404

路由：
    /                       全局调度页：各主机现读的容量与各任务用量（读 worker 的状态，只读），并列出全部项目
    /intro.html             按需读取的图文版架构与算法介绍（复用仓库 docs/intro.html，须登录）
    /overview.json          全局页的数据，页面每 15 秒取一次
    POST /collect[?fresh]   立即重读一次各主机（project 或 deploy 作用域），返回全局快照；离上一轮不到 MIN_GAP 秒时不采，返回现有快照并带 "cached": true；
                            带 fresh（页面刚改了配置或状态）不受 MIN_GAP 限制，且等请求之后才开始的那一轮
    /p/<id>/                看板（id 是登记的项目 id）
    /p/<id>/snapshot.json   默认完整快照，?lite=1 只读首屏
    /p/<id>/jobs.json       任务明细分页与定位
    /p/<id>/resources.json  资源采样与小时曲线
    /p/<id>/events.json     项目所用主机 30 天内的事件（时间线解释空档）与本项目的存储用量
    /records.json?view=&cat=&host=&who=&q=&days=&since=&before=&limit=&cats=&cats_only=   记录（overview.records）：新的在前，无 view/cat 时默认 view=key 过滤高频 wait 噪音，view=all 查全部原始记录，before 往前翻页；cats_only=1 仅返回 {"view", "cats", "views", "since"?}；否则返回 {"rows", "more", "view", "cats", "views"}
                                                       （带 cats 时 cats 是不分类、同样筛选下各分类的条数，记录页的选项卡用）
    POST /p/<id>/collect    立即采集一次，返回新快照；离上一轮不到 MIN_GAP 秒时不采，返回现有快照并带 "cached": true
    两种 POST 加 async=1 均回 202，页面按返回的 generation 与 target_run 在对应 collect/status.json 查这一轮
    POST /renew/<主机>/<动作>  预备续租（见 renew.py；管理员，公网须获许可）：reserve、cancel（取消预备）、release（按 t 恢复放行）。
                            续租本身与组内服务器一样走 POST /fleet/op/renew（ids 里放自用主机），「继续」走 ka
    /fleet/<id>.json        组内服务器一台（/fleet/* 只给管理员）近 7 天的探测曲线（打开这台的详情时取）
    /fleet/person/<名字>.json  人员详情：近 30 天逐日各状态的小时数、实验时利用率，按服务器的统计（打开这人的详情时取）
    POST /fleet/probe/<id>  立即探一次这一台（管理员、内网入口），返回新的组内服务器数据
    /fleet/op.json          组内服务器的平台操作：开机参数、上次核对结果、当前操作进度、人与池（操作时页面每 2 秒取一次）
    /fleet/plan.json?kind=&sid=&person=&pool=&spec=&gpus= 开机/换人/换节点向导的预览：要提交的参数、挑出的端口、规格、GPU 卡数与本地能核对的各项（不连平台）
    POST /fleet/op/<动作>   平台操作（见 fleetops.py；管理员、入口获准；全链路无感自动登录，不再收验证码）：
                            reconnect（清熔断/退避/冷却/手动退出标记并单次自动重连平台，在线态亦可用于主动刷新令牌）、sync {}、renew {"ids", "ack"}、
                            ka {"ids"}（开保活，不碰平台）、off {"ids", "ack"}（关机，可选自用主机）、
                            swap {"ids", "person", "ack"}（换人，可选自用主机，也可换给自己）、
                            move {"ids", "spec", "ack"}（换节点，同人同池按新规格重开）、
                            open {"pool", "person", "spec", "gpus"}（开机：在池里开新的，可选规格与 GPU 卡数；关了机的服务器已删掉登记，不收 ids，#632、#890）、
                            person {"name", "image", "run_cmd", "note", "remove"}（存人的设置；镜像与启动命令都不给就是加入，不碰平台）、
                            defaults {"image", "run_cmd"}（新的人默认）、guard {"id", "on"} 或 {"idle_min", "watch_min"}（保活守护的开关与时间）、
                            disk {"dir", "owner"}（共享盘一级目录归给谁，owner 为空回到缺省）或 {"name", "limit"}（某人的提醒线，GiB；空去掉）、
                            keepalive {"id", "pid"}（把这台上这组负载认作保活：脚本写进主机清单，随后再探一次）、
                            borrow {"id", "until"（epoch 秒，可省）, "for"（项目列表，可省）, "ok"（已和对方说好）, "light"（对方在轻用也借）, "away"（对方说好约定时间前不用）, "from"}（借来用在后台跑、回操作进度，改约定直接回 {"msg"}，见 borrow.py；
                            id 是换给自己的自用主机时只记约定时间）、borrow_return {"id", "now", "cancel"}（要还：跑完就还，now 是正在跑的按停法停下；cancel 是撤销跑完就还）、
                            dismiss、logout
    POST /sched/<动作>      调度卡（project 作用域；改权重只给管理员）：weight {"project", "weight"（null 回到 1）}（写主机清单的 [sched.weight]）、
                            focus / pause {"project", "until"（epoch 秒，可省）}、unfocus / resume {"project"}（写主机清单的 [sched.focus] / [sched.pause]，
                            所有主机生效，同不带 --host 的 labmon focus / pause；暂停、恢复给那个项目的实验会话一条消息 records.tell）。成功回 {"msg"}；失败回 409 {"error"}
    POST /project/<动作>    项目的归档、恢复与配置（project 作用域，见 projects.py）：archive {"project"}（要求暂时没实验；移除登记、撤权重与指令、停止采集）、
                            restore {"project"}（加回采集，登记不恢复；告诉那个项目的实验会话）、
                            delete {"project", "revision"}（管理员，永久删除已确认的归档项目与看板缓存）、
                            config {"project", "set": {…}}（改项目的 monitor.toml 里页面能改的那几项，config.set_project；记一条配置改动、告诉实验会话，#122）、
                            compute {"project", "compute": null | [主机或 pool:<id>, …]}（设置项目级可用算力范围，projects.set_compute；写 meta.json 并经 records.tell 通知实验会话，#357）。
                            成功回 {"msg"}；不能做、没做完、校验不过回 409 {"error"}
    POST /reg/<动作>        队列登记（project 作用域，#95，#121 按主机成批）：move {"to", "items": [{"host", "root", "jobs", "project", "stop"}]}（逐条在 to 上 worker add：
                            别的主机上同一条清单的登记搬过来；--gpus 不带；尊重项目 compute_scope 硬约束）、rm {"host", "home", "project", "items": [{"root", "jobs"}]}（逐条 worker rm，已归还或 SSH 失联的共享盘主机可经同盘在用主机代办；
                            有一条在这台上有任务在跑就整批拒绝）。成功回 {"msg"}；失败回 409 {"error"}（做了几条后失败的，error 里带已做的）。
                            做成的按项目给实验会话一条消息（records.tell → 全局快照的 wake）
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import re
import secrets
import signal
import ssl
import sys
import threading
import time
import traceback
import zlib
from collections import Counter, OrderedDict
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import ExitStack, nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Literal, NamedTuple, Protocol, Sequence, TypeVar, TypedDict, cast, overload
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import host_series as HS
from . import agent as AG
from . import backup as BK
from . import borrow as B
from . import caps as CP
from . import collect as C
from . import deploy as DP
from . import disk as DK
from . import ephemeral as EP
from . import exthost as EH
from . import fleet as F
from . import fleetboot as FB
from . import fleetgrab as FG
from . import fleetops as FO
from . import fleetview as FV
from . import hostcheck as HC
from .health import CollectionSample, active_host_projects, status_active_projects
from . import hostmaint as HM
from . import lan as L
from . import lease as LS
from . import link as LK
from . import announcements as AN
from . import maint as MT
from . import colabpool as CLP
from . import drive_oauth as DO
from . import overview as O
from . import platform as PF
from . import pool as PO
from . import projects as PJ
from . import joint as JT
from . import queuectl as QCTL
from . import maintenance as MA
from . import renew as R
from . import users as U
from . import wait_hint, waits as WT
from . import workerctl as W
from .collect import project_lite_projection
from .worker import DOMAIN, queue_stop_path  # pyright: ignore[reportGeneralTypeIssues]  worker 门面按 _EXPORTS 动态导出
from . import api as A
from . import i18n
from . import client as CL
from .config import CLIENT_HEADER, COMMIT_HEADER, SKILL_CHANGED_HEADER, UI_VERSION_HEADER, server as server_conf
from . import dist as DI
from . import service as S
from . import escalate as ES, push as PS
from .config import STALE_S, normalize_max_job_min, ALERT_KEYS, HOSTS_LOCK, ConfigError, active_hosts, all_hosts, cfg_spec, check_future, effective_group_color, effective_project_color, group_count, home_key, host_owner, host_pair, hosts_file, is_entry, is_other_private_host, is_personal_host, is_pool_id, pool_home, pool_id_of, pools as list_pools, remove_pool, resolve_pool, save_pool, set_pool_member_weight, sched_ovr_text, set_fleet_auto, set_host_users, set_sched_ovr, set_weight, sources, \
    stale_limit, user_hosts, STALE_PAD_S, STALE_RUNS
from .records import (RECORD_VIEWS, REPORT_BATCH, REPORT_FIXED_LIMIT, REPORT_KINDS, REPORT_TRIAGE_STATUSES, ReportQuota, advance_reports,
                      events_sig, log_events, project_events_sig, project_timeline_events, records, records_sig, report, report_headers, report_summary, tell, triage_report)
from .service import log, notify, rotate_log
from .state import _lock as _state_lock, cache_flight, cached_json, file_sig, load_json, save_json, snapshot, state_dir, write_atomic
from . import store as DB
from .util import monotonic, now as _now, remaining

if TYPE_CHECKING:
    from _socket import _RetAddress
    from socketserver import _RequestType
    from types import FrameType

    _K = TypeVar("_K")
    _V = TypeVar("_V")
    _Scope = str | tuple[str, ...]

    class _Guard(Protocol):
        def __call__(self, host: str | None = None) -> None: ...

    class _Filters(TypedDict):
        host: str | None
        who: str | None
        q: str | None
        since: float
        view: str | None
        to: str | None
        ncat: str | None
        nres: str | None
        pending: bool
        see: Callable[[dict], bool]

OFFLINE = "本机不在内网：平台与各服务器都连不上，回到内网再操作"
MIN_GAP = 10                   # 两次“立即采集”至少相隔这么多秒，更频繁的请求直接返回现有快照（页面改了配置后的那次除外）
PUSH_AGAIN_S = 6 * 3600        # 推给项目主人的同一条告警，消失这么久以内又出现的不重推（#167）
GZIP_MIN_BYTES = 1024          # 小于此字节数不做 gzip 压缩（#460）
KEEP_ALIVE_TIMEOUT = 15        # HTTP/1.1 Keep-Alive 空闲连接读超时（秒，防闲置连接长期占死线程，#518）
COLLECT_HTTP_TIMEOUT = 45      # POST /collect 与 /p/<id>/collect 默认等待采集上限（秒，小于公网反代 60s 超时，#518）
COLLECT_FRESH_LAN_TIMEOUT = 90  # 内网入口 fresh=1 等待采集上限（秒，覆盖“当前轮 + 下一全新轮”，#524）
HTML_WRITE_EVERY_S = 1800      # 看板后台写离线页面的最小间隔（秒）
_COMPRESSIBLE_TYPES = {"application/json", "application/javascript", "image/svg+xml"}
_ASSET_HASH_RE = re.compile(r"\.([0-9a-f]{12})\.(?:js|css)$")
_RESP_CACHE_LOCK = threading.Lock()
_OVERVIEW_CACHE_MAX = 24
_PROJ_SNAP_CACHE_MAX = 32
_PROJ_VIEW_CACHE_MAX = 16
_HTML_CACHE_MAX = 24
_RECORDS_CACHE_MAX = 24
_EVENTS_RESP_CACHE_MAX = 32
_HOST_SERIES_CACHE_MAX = 48
_POOL_SERIES_CACHE_MAX = 32
_POOL_QUEUE_CACHE_MAX = 32
_OVERVIEW_OCC_CACHE_MAX = 24
_DISK_DETAIL_CACHE_MAX = 16
# 预打包响应：(raw_or_none, gz_or_none, etag_raw, etag_gz_or_none)；>= GZIP_MIN_BYTES 时仅常驻 gz 省 ~88% 内存（#530）
_Packed = tuple[bytes | None, bytes | None, str, str | None]
# 全部响应缓存均按稳定逻辑键存储 (ver_sig, packed)，易变文件签名放进 ver_sig 原地覆写，杜绝过期快照堆积（#530）
_OVERVIEW_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
# 项目页标题与打包后的 JSON 同代，拼页时无需再次读盘。
_PROJ_SNAP_CACHE: OrderedDict[tuple, tuple[tuple, tuple[_Packed, str | None]]] = OrderedDict()
# 同一查看者的 snapshot / lite / jobs / resources 共享已投影视图，避免跨接口重复计算分区哈希。
_PROJ_VIEW_CACHE: OrderedDict[tuple, tuple[tuple, dict]] = OrderedDict()
_HTML_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_RECORDS_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_EVENTS_RESP_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
# 按需总览重字段只读响应缓存（#528/#530/#1153）：单机 24h 曲线、算力池 24h/7d/30d 曲线、时间线 30 天 occ、共享盘明细与趋势
_HOST_SERIES_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_POOL_SERIES_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_POOL_QUEUE_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_OVERVIEW_OCC_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_DISK_DETAIL_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_INTRO_HTML_PATH = Path(__file__).resolve().parent.parent / "docs" / "intro.html"


def _intro_html_packed() -> _Packed | None:
    """按需读取并缓存仓库 docs/intro.html（单一来源，绝不内联进主看板，#757）。"""
    path = _INTRO_HTML_PATH
    if not path.is_file():
        return None
    sig = file_sig(path)
    if sig is None:
        return None
    key = ("intro_html", str(path))
    hit = _ver_cache_get(_HTML_CACHE, key, sig)
    if hit is not None:
        return hit
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    packed = _pack_response(raw)
    if file_sig(path) == sig:
        _ver_cache_put(_HTML_CACHE, key, sig, packed, _HTML_CACHE_MAX)
    return packed


def _ver_cache_get(cache: OrderedDict[_K, tuple[tuple, _V]], key: _K, ver_sig: tuple) -> _V | None:
    """按稳定逻辑键与版本签名读取响应缓存（唯一实现，#530）：仅当版本签名一致时命中，避免易变签名进入 dict key。"""
    with _RESP_CACHE_LOCK:
        hit = cache.get(key)
        if hit is not None and hit[0] == ver_sig:
            cache.move_to_end(key)
            return hit[1]
        return None


def _ver_cache_put(cache: OrderedDict[_K, tuple[tuple, _V]], key: _K, ver_sig: tuple, val: _V, limit: int) -> None:
    """按稳定逻辑键原地覆写 (ver_sig, val) 并维护 LRU 上限（唯一实现，#530）。"""
    with _RESP_CACHE_LOCK:
        cache[key] = (ver_sig, val)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _pack_response(raw: bytes, *, etag_base: str | None = None, weak: bool = False) -> _Packed:
    """预计算 ETag 与 gzip 字节。按分区条件读取时用弱标签，其他响应按字节区分编码。"""
    base = etag_base or hashlib.sha256(raw).hexdigest()[:16]
    etag_raw = f'W/"{base}"' if weak else f'"{base}"'
    if len(raw) >= GZIP_MIN_BYTES:
        return None, gzip.compress(raw, compresslevel=5), etag_raw, etag_raw if weak else f'"{base}-gzip"'
    return raw, None, etag_raw, None


def _storage_response(who: U.Ident, raw: bytes) -> _Packed:
    """内容未变但查看者、归属或权限代次变化时，旧 ETag 同样失效。"""
    scope = repr((who.name, who.role, who.lang, who.view_scope, _perm_sig(who=who, for_etag=True))).encode()
    return _pack_response(raw, etag_base=hashlib.sha256(scope + raw).hexdigest()[:24])


def _packed_raw(packed: _Packed) -> bytes:
    """唯一解包辅助（#530）：小响应直接返回 raw，大响应按需解压 gz，供非 gzip 客户端 200 及未命中 HTML 缓存拼页使用。"""
    raw, gz = packed[0], packed[1]
    if raw is not None:
        return raw
    return gzip.decompress(gz) if gz is not None else b""


def _overview_cache_parts(who: U.Ident, snap_sig: tuple[int, int, int]) -> tuple[tuple, tuple]:
    """构造 /overview.json 响应缓存的 (稳定逻辑键, 易变版本签名)：覆盖所有影响 users.view(who, live_snapshot()) 的状态文件与权限维度。"""
    sd = state_dir()
    hf = hosts_file()
    lkey = (str(sd), str(hf), who.name, who.role, who.lang, who.view_scope)
    pools = CLP.viewer_pools_sig(who)
    ver = (
        who.lang,
        snap_sig,
        AN.cache_sig(snap_sig=snap_sig),
        *_perm_sig(hf, who=who, include_queue=True, pools=pools),
        EP.colab_sig(who.name, pools=pools),
        file_sig(LS._file()),
        events_sig(),
    )
    return lkey, ver


def _vis_cache_parts(who: U.Ident, snap_sig: tuple[int, int, int] | None = None) -> tuple[tuple, tuple]:
    """构造用户可见性的 (稳定逻辑键, 易变版本签名)（供 /records.json、/p/<id>/events.json 与总览按需只读接口共用，#524/#528/#530/#938）。"""
    sd = state_dir()
    hf = hosts_file()
    ss = file_sig(sd / "snapshot.json") if snap_sig is None else snap_sig
    lkey = (str(sd), str(hf), who.name, who.role, who.view_scope, who.lang, who.scopes, U.current_uid(who.name))
    ver = (
        ss,
        *_perm_sig(hf, who=who),
    )
    return lkey, ver


def _clear_disk_view_caches() -> None:
    """共享盘归属或提醒线变更后同步清空总览/明细/页面响应缓存（配合 DK.owners_sig() 双重防陈旧，#938）。"""
    with _RESP_CACHE_LOCK:
        _OVERVIEW_CACHE.clear()
        _DISK_DETAIL_CACHE.clear()
        _HTML_CACHE.clear()


def _perm_sig(hf: Path | None = None, *, who: U.Ident | None = None, for_etag: bool = False, include_queue: bool = False, pools: tuple | None = None) -> tuple:
    """所有影响身份、角色与主机/项目/共享盘可见边界的状态签名（唯一实现，#968）。"""
    hfile = hosts_file() if hf is None else hf
    if pools is None:
        pools = CLP.viewer_pools_sig(who) if who is not None else ()
    return (
        file_sig(hfile),
        # 鉴权续期只改 seen/client_seen/滑动 until，不影响 perm_sig；ETag 只绑定查看者、角色与实际投影及配置。
        None if for_etag else U.perm_sig(who),
        file_sig(PJ._file()),
        PJ.registry_sig(),
        JT.cache_sig(),
        DK.owners_sig(),
        pools if include_queue else pools[1:],
    )


def _recheck_viewer(cur: U.Ident, need: _Scope | None, admin: bool) -> U.Ident:
    fresh = U.recheck(cur, need=need, admin=admin)
    fresh.lang = cur.lang
    return U.read_viewer(fresh, cur.view_scope)


def _ver_cache_load(
    cache: OrderedDict[tuple, tuple[tuple, _V]], limit: int, who: U.Ident,
    parts_fn: Callable[[U.Ident], tuple[tuple, tuple] | None], build_fn: Callable[[U.Ident], _V | None],
    *, need: _Scope | None = None, admin: bool = False,
) -> tuple[_V | None, U.Ident]:
    """同身份同键只构建一份，等待不计重试。写回前核对完整版本，凭据变化立即复核。
    第三次仍有变化时不写缓存，仅权限或可见性变化拒绝返回。"""
    cur = who
    attempt = 0
    while True:
        identity = U.perm_sig(cur)
        parts = parts_fn(cur)
        if parts is None:
            return None, cur
        key, ver = parts
        lkey = (*key, cur.name, cur.role, cur.lang, cur.view_scope, cur.scopes)
        packed = _ver_cache_get(cache, lkey, ver)
        if packed is not None:
            return packed, cur
        with cache_flight((id(cache), lkey)) as leader:
            if not leader:
                if U.perm_sig(cur) != identity:
                    cur = _recheck_viewer(cur, need, admin)
                continue
            packed = _ver_cache_get(cache, lkey, ver)
            if packed is not None:
                return packed, cur
            perm_before = _perm_sig(who=cur)
            packed = build_fn(cur)
            if packed is None:
                return None, cur
            if parts_fn(cur) == parts:
                _ver_cache_put(cache, lkey, ver, packed, limit)
                return packed, cur
            perm_after = _perm_sig(who=cur)
            if perm_after[1] != perm_before[1]:
                cur = _recheck_viewer(cur, need, admin)
            attempt += 1
            if attempt == 3:
                if perm_after != perm_before:
                    raise U.Denied(503, "权限或配置正在并发变更，请稍后重试")
                return packed, cur


def _overview_packed_with_ident(who: U.Ident, overview: Overview | None = None, *, need: _Scope = "read", admin: bool = False) -> tuple[_Packed | None, U.Ident]:
    """获取 /overview.json 轻量化预计算响应缓存及复核后的最新身份（供 _overview_packed 与首屏 / 复用，#968）。"""
    f = state_dir() / "snapshot.json"

    def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
        snap_sig = file_sig(f)
        if snap_sig is None:
            return None
        key, ver = _overview_cache_parts(u, snap_sig)
        # 归档文件先落盘，sync 随后才更新采集列表。两者之间生成的响应不能在恢复后继续命中。
        ids = tuple(p.id for p in overview.projects) if overview is not None else None
        return key, (*ver, ids, overview.deleted if overview is not None else None)

    def _build(u: U.Ident) -> _Packed:
        raw = json.dumps(U.view(u, live_snapshot(overview), lite=True), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return _storage_response(u, raw)

    return _ver_cache_load(_OVERVIEW_CACHE, _OVERVIEW_CACHE_MAX, who, _parts, _build, need=need, admin=admin)


def _overview_packed(who: U.Ident, overview: Overview | None = None, *, need: _Scope = "read", admin: bool = False) -> _Packed | None:
    """获取 /overview.json 轻量化预计算响应缓存（供 /overview.json、首屏 /、POST /collect 复用，#524/#528/#530/#968）。"""
    return _overview_packed_with_ident(who, overview, need=need, admin=admin)[0]


def _project_scope(viewer: U.Ident, pid: str) -> tuple:
    """展示版本不包含凭据、全局队列代次或其他账号的变化。"""
    return viewer.name, viewer.role, viewer.lang, sorted(viewer.scopes), U.owner_of(pid), CLP.viewer_pools_sig(viewer)[1:]


def _project_projection(snap: dict, viewer: U.Ident, pid: str) -> dict:
    """在线项目页与 JSON 共用的查看者视图，基础快照只读。"""
    view = CLP.filter_project_snapshot_for_viewer(snap, U.read_viewer(viewer, "all"))
    view.update(U.project_permissions(viewer, pid))
    if isinstance(view.get("alerts"), list):
        view["alerts"] = [C.localize_alert(a, viewer.lang) if isinstance(a, dict) else a for a in view["alerts"]]
    view.pop("announcements_all", None)
    view.update(AN.announcements_view(viewer, _now()))
    view = U.observation(view)
    C.project_revisions(view, base=snap, scope=_project_scope(viewer, pid))
    return view


def _project_jobs(view: dict, query: dict) -> dict:
    """先筛选再定位。定位与分页共用明细表顺序，等序项沿用快照次序。"""
    lane, group, status = query.get("lane"), query.get("group"), query.get("status")
    term = query.get("q", "").casefold()
    offset, limit = query["offset"], query["limit"]
    rows = []
    for j in view["jobs"]:
        if (lane and j.get("lane") != lane) or (group and j.get("group") != group):
            continue
        if status == "active":
            if j.get("status") == "done":
                continue
        elif status and status != "all" and j.get("status") != status:
            continue
        if term and not any(term in str(j.get(k) or "").casefold() for k in
                            ("id", "cmd", "command", "reason", "fail_reason", "last_line", "artifact_dir")):
            continue
        rows.append(j)
    order = {"running": 0, "failed": 1, "queued": 2, "done": 4}
    rows.sort(key=lambda j: (order.get(j.get("status"), 3), -(j.get("end_ts") or 0) if j.get("status") == "done" else 0))
    index = None
    if "focus_id" in query:
        focus = query["focus_lane"], query["focus_id"]
        index = next((i for i, j in enumerate(rows) if (j.get("lane"), j.get("id")) == focus), None)
        if index is not None:
            offset = index // limit * limit
    rev = view["revisions"]["jobs"]
    return dict(jobs_rev=rev, total=len(rows), offset=offset, limit=limit, has_more=offset + limit < len(rows),
                items=rows[offset:offset + limit], focus_index=index, rev_mismatch="rev" in query and query["rev"] != rev)


def _project_resources(view: dict) -> dict:
    """曲线只附主机标识与显示名，瞬时读数仍从首屏读取。"""
    hosts = [{k: h[k] for k in ("id", "label") if k in h} for h in view.get("hosts") or []]
    return dict(resources_rev=view["revisions"]["resources"], hosts=hosts, history=view.get("history") or [],
                history_step=view.get("history_step"), util_hourly=view.get("util_hourly") or {}, cpu_hourly=view.get("cpu_hourly") or {})


def _proj_snap_entry(proj: "Project", viewer: U.Ident, *, kind: str = "snapshot.json",
                     query: dict | None = None) -> tuple[U.Ident, _Packed | None, str | None]:
    """按当前项目归属、权限、池、公告和语言复核，返回最新身份及同一投影的响应和标题。"""
    path = proj.out / "snapshot.json"
    pending: list[dict] = []
    pending_sig: tuple = ()

    def _view_version(u: U.Ident) -> tuple:
        return (file_sig(path), u.lang, _perm_sig(who=u, include_queue=True), U.owner_of(proj.id),
                u.scopes, AN.cache_sig(u), pending_sig)

    def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
        nonlocal pending, pending_sig
        U.need_project_read(u, proj.id)
        pending = ES.rows(proj.out, only_open=True)
        # 待办字段均为标量，补推只改投递结果也要刷新快照。
        pending_sig = tuple(tuple(item.items()) for item in pending)
        version = _view_version(u)
        if version[0] is None:
            return None
        # 分页条件放入版本，同一查看者翻页只覆盖上一页。
        key = (str(path), u.name, u.role, u.lang, u.view_scope, kind)
        return key, (*version, tuple(query.items()) if query else None)

    def _build(u: U.Ident) -> tuple[_Packed, str | None] | None:
        vkey = (str(path), u.name, u.role, u.lang, u.view_scope)
        vver = _view_version(u)
        if vver[0] is None:
            return None
        view = _ver_cache_get(_PROJ_VIEW_CACHE, vkey, vver)
        if view is None:
            snap = proj.snapshot()
            if not snap:
                return None
            try:
                view = _project_projection(dict(snap, escalations=pending), u, proj.id)
            except ValueError:
                # 已解析但无法投影的快照同样不可用，绝不将基础数据打包下发。
                return None
            if _view_version(u) == vver:
                _ver_cache_put(_PROJ_VIEW_CACHE, vkey, vver, view, _PROJ_VIEW_CACHE_MAX)
        payload = view
        tag = None
        if kind == "lite":
            payload = project_lite_projection(view)
        elif kind in ("jobs.json", "resources.json"):
            payload = dict(id=proj.id, generated=view.get("generated"), content_rev=view["content_rev"], **U.project_permissions(u, proj.id))
            if kind == "jobs.json":
                assert query is not None
                payload.update(_project_jobs(view, query))
            else:
                payload.update(_project_resources(view))
                # 资源条件请求只验证曲线，心跳及其他分区的变化不触发重传。
                tag = PJ.ver_of(repr((proj.id, _project_scope(u, proj.id), payload["resources_rev"])))
        raw = json.dumps(U.observation(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return _pack_response(raw, etag_base=tag, weak=tag is not None), view.get("title") or None

    result, fresh = _ver_cache_load(_PROJ_SNAP_CACHE, _PROJ_SNAP_CACHE_MAX, viewer, _parts, _build, need="read")
    return (fresh, *result) if result is not None else (fresh, None, None)


def _compressible(ctype: str) -> bool:
    """只对文本、HTML、JS、CSS、JSON、SVG 启用 gzip，不对已压缩或二进制流重复压缩（#460）。"""
    mt = (ctype or "").split(";", 1)[0].strip().lower()
    return mt.startswith("text/") or mt in _COMPRESSIBLE_TYPES


def _accepts_gzip(header: str | None) -> bool:
    """解析请求头 Accept-Encoding 是否接受 gzip（尊重 q=0，#460）。"""
    if not header:
        return False
    for part in header.split(","):
        tok, *params = [x.strip().lower() for x in part.split(";")]
        if tok != "gzip":
            continue
        q = 1.0
        for p in params:
            if p.startswith("q="):
                try:
                    q = float(p[2:])
                except ValueError:
                    q = 0.0
        if q > 0:
            return True
    return False


def _make_etag(body: bytes, *, encoded: str = "") -> str:
    """按原始响应体生成强 ETag；gzip 编码附 -gzip 后缀区分表示，严格符合 RFC 9110（#460）。"""
    digest = hashlib.sha256(body).hexdigest()[:16]
    return f'"{digest}-{encoded}"' if encoded else f'"{digest}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2 弱比较：支持 *、多值逗号分隔、引号与 W/ 弱前缀（#460）。"""
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    target = etag[2:].strip() if etag.startswith("W/") else etag.strip()
    for part in raw.split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def _add_vary(headers: dict[str, str], token: str) -> None:
    """在不覆盖已有 Vary 头的前提下幂等追加 token（如 Accept-Encoding）。"""
    for k in list(headers):
        if k.lower() == "vary":
            vals = [x.strip() for x in headers[k].split(",") if x.strip()]
            if not any(v.lower() == token.lower() for v in vals):
                vals.append(token)
            headers[k] = ", ".join(vals)
            return
    headers["Vary"] = token


_FAIL: dict[str, str] = {}


def trouble(who: str, err: str | None) -> None:
    """采集出错与恢复：traceback 每轮照旧进 labmon.log，记录里只在状态变了时记一条（err 取最后一行）。"""
    was = _FAIL.pop(who, None)
    if err:
        _FAIL[who] = err
        if not was:
            log_events([{"kind": "collect", "msg": f"{who}采集出错：{err.strip().splitlines()[-1][:200]}"}])
    elif was:
        log_events([{"kind": "collect", "msg": f"{who}采集恢复"}])


class _CollectionProgress:
    """采集线程只发布成功和失败的完成时刻。独立巡检也能发现首轮或后续轮卡死。"""

    def __init__(self) -> None:
        self.start = _now()
        self.completed = (0.0, 0.0)

    def finish(self, t: float, ok: bool) -> None:
        success, failure = self.completed
        self.completed = (t, failure) if ok else (success, t)

    def sample(self, t: float, limit: float, online: bool) -> CollectionSample:
        success, failure = self.completed
        stamp = max(success, failure)
        if not online:
            self.start = t
            return CollectionSample(None, stamp)
        stale_at = max(self.start, success) + limit
        if t > stale_at:
            return CollectionSample(True, stamp, stale_at, failure)
        good = success > failure and success >= self.start
        return CollectionSample(False if good else None, stamp, last_error=failure)


class _OfflineHTML:
    """每个看板一个串行导出线程。队列只借用已发布的快照，渲染和写盘期间不持队列锁。"""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.pending: OrderedDict[Project | Overview, tuple[dict, tuple[str, str]]] = OrderedDict()
        self.active: Project | Overview | None = None
        self.closed = False
        self.thread: threading.Thread | None = None

    def submit(self, source: Project | Overview, snap: dict) -> None:
        try:
            exists = source.html_path.is_file()
            with self.cond:
                if self.closed or self.active is source:
                    return
                last = source.html_written
                if exists and last and time.monotonic() - last[0] < HTML_WRITE_EVERY_S:
                    return
            # 间隔内连资源签名也不查。版本计算不占队列锁。
            key = ("", "")
            if isinstance(source, Project):
                if not snap.get("content_rev"):
                    snap = snap.copy()
                    C.project_revisions(snap)
                key = (snap["content_rev"], C.ui_version())
            with self.cond:
                # 查版本期间若刚写成一份，从那次写入重新计时。
                if self.closed or source.stop or self.active is source or source.html_written is not last:
                    return
                if exists and last and key[0] and key == last[1]:
                    self.pending.pop(source, None)
                    return
                if self.thread is None:
                    thread = threading.Thread(target=self._run, name="offline-html", daemon=True)
                    thread.start()
                    self.thread = thread
                self.pending[source] = (snap, key)
                self.cond.notify()
        except Exception as exc:
            log(f"离线页面排队失败：{type(exc).__name__}")

    def _run(self) -> None:
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.closed or bool(self.pending))
                if self.closed:
                    return
                source, (snap, key) = self.pending.popitem(last=False)
                self.active = source
            try:
                if self._write(source, snap):
                    with self.cond:
                        source.html_written = time.monotonic(), key
            except Exception as exc:
                log(f"离线页面写入失败：{type(exc).__name__}")
            finally:
                with self.cond:
                    self.active = None
                    self.cond.notify_all()

    def _write(self, source: Project | Overview, snap: dict) -> bool:
        if source.stop or not LS.primary():
            return False
        project = isinstance(source, Project)
        html = C.render_page("page.html" if project else "overview.html", snap, snap["title"] if project else None)
        # 与归档、永久删除互斥，防止 write_atomic 重建已删除目录。
        with PJ._reg_locked() if project else nullcontext():
            if self.closed or source.stop or not LS.primary():
                return False
            if isinstance(source, Project) and source.id not in PJ.project_ids():
                return False
            write_atomic(source.html_path, html)
        return True

    def close(self, *, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = monotonic() + LS.RELEASE_S
        if not self.cond.acquire(timeout=remaining(deadline, LS.RELEASE_S)):
            self.closed = True  # 即使队列锁未归还，导出线程写盘前也会检查此标记
            return
        try:
            if self.closed:  # shutdown 和 server_close 不重复等导出线程
                return
            self.closed = True
            self.pending.clear()
            self.cond.notify_all()
        finally:
            self.cond.release()
        if self.thread and (left := remaining(deadline, LS.RELEASE_S)) > 0:
            self.thread.join(timeout=left)


class _Collector:
    """定时采集的线程骨架：每轮 once()，轮与轮之间等 interval 秒；collect_now 叫醒它并等这一轮做完。"""
    TIMEOUT = COLLECT_HTTP_TIMEOUT

    interval: int

    def __init__(self) -> None:
        self.wake = threading.Event()
        self.cond = threading.Condition()
        self.progress = _CollectionProgress()
        self.woken = False
        self.started = 0             # 已开始的采集轮数
        self.runs = 0                # 已完成的采集轮数
        self.offline: _OfflineHTML | None = None
        self.html_written: tuple[float, tuple[str, str]] | None = None
        self.last_elapsed: float | None = None
        self.last_end = 0.0
        self.generation = secrets.token_hex(8)  # 服务重启或同名项目重建后，旧页面不能认错轮次
        self._last_target = 0        # 异步已受理的最大轮号，排队中的下一轮也算
        self._results: OrderedDict[int, tuple[float, str | None]] = OrderedDict()
        self._dirty_after = -1       # 最近一次配置/状态变更发生时的 started 轮次（需至少完成一轮在此之后开始的采集）
        self.stop = False            # 项目归档了：这一轮做完就退出线程（Server.sync）
        self.alive = False           # 采集线程起了、还没退出（start 置上，loop 退出时在 cond 里清掉）
        self.round = threading.Lock()  # 一轮采集在做时持着：停服务时等这一轮做完再释放服务租约（halt）

    def once(self) -> str | None:
        """成功返回 None，失败只返回可公开的中文摘要，异常详情留在服务日志里。"""
        raise NotImplementedError

    def after_round(self) -> None:
        """一轮采集完成、释放 round 锁并唤醒等待方之后的空闲钩子（子类按需覆盖，不阻塞 /collect）。"""

    def request_stop(self) -> None:
        with self.cond:
            self.stop = True
            self.wake.set()
            self.cond.notify_all()

    def halt(self, timeout: float = LS.RELEASE_S, *, deadline: float | None = None) -> bool:
        """不再开始新的一轮，等正在做的这一轮做完（最多 timeout 秒）：停服务时先这样，再释放服务租约，免得刚释放又被这一轮续上（#163）。"""
        end = monotonic() + timeout
        if deadline is not None:
            end = min(end, deadline)
        if not self.cond.acquire(timeout=remaining(end, timeout)):
            self.stop = True
            self.wake.set()
            return False
        try:
            self.stop = True
            self.wake.set()
            self.cond.notify_all()
        finally:
            self.cond.release()
        return self.round.acquire(timeout=remaining(end, timeout))

    def start(self, name: str) -> None:
        self.alive = True
        threading.Thread(target=self.loop, name=name, daemon=True).start()

    def resume(self) -> bool:
        """撤销 stop（归档后又恢复）：线程还没退出就接着用它采、返回 True；已退出返回 False，由调用方另起。
        同一个输出目录不能有两个采集线程：collect.build 读改写 state.json 与 SQLite history 表，旧的一轮晚做完会覆盖新的。"""
        with self.cond:
            self.stop = False
            self.progress = _CollectionProgress()
            return self.alive

    def loop(self) -> None:
        while True:
            with self.cond:
                if self.stop:
                    self.alive = False
                    return
                self.started += 1
                self.woken = self.wake.is_set()
                if self.woken:
                    self.wake.clear()
            with self.round:
                start = time.monotonic()
                try:
                    error = self.once()
                except Exception as exc:  # 读租约、重载配置或记录故障本身也可能失败，仍须结算这一轮
                    error = "采集出错，请稍后重试"
                    with suppress(Exception):
                        log(f"采集轮次异常：{type(exc).__name__}")
            with self.cond:
                self.runs += 1
                self.last_elapsed = round(time.monotonic() - start, 3)
                self.last_end = time.time()
                self.progress.finish(self.last_end, error is None)
                self._results[self.runs] = self.last_end, error
                if len(self._results) > 64:  # 只保留最近的轮次，晚到的查询仍能分清哪轮失败
                    self._results.popitem(last=False)
                stopping = self.stop
                self.cond.notify_all()
                if stopping:
                    self.alive = False
                    return
            self.after_round()
            self.wake.wait(self.interval)

    def wake_dirty(self) -> None:
        """配置或状态已变更：记下变更发生时的轮次并唤醒后台立即采一轮，供前端非 fresh /collect 复用该轮而不再触发第二轮。"""
        with self.cond:
            self._dirty_after = self.started
            self.wake.set()

    def _target_run(self, fresh: bool) -> int:
        """持 cond 选轮并唤醒。返回已完成轮号表示命中缓存，配置变更后至少等变更之后开始的一轮。"""
        if not fresh and self._dirty_after < self.runs and time.time() - self.last_end < MIN_GAP:
            return self.runs
        target = (self.started if fresh else max(self.runs, self._dirty_after)) + 1
        if self.started < target:
            self.wake.set()
        return target

    def collect_now(self, timeout: float | None = None, fresh: bool = False) -> str | None:
        """请求立即采集并等它完成：返回 "done"（这一轮做完了）、"cached"（离上一轮不到 MIN_GAP 秒，没采，拿现有快照）或 None（超时）。
        fresh：页面刚改了配置或状态，不受 MIN_GAP 限制，且要等请求之后才开始的那一轮（正在进行的那轮读的是改之前的）。"""
        with self.cond:
            if self.stop:
                return None
            target = self._target_run(fresh)
            if target == self.runs:
                return "cached"
            self.cond.wait_for(lambda: self.stop or self.runs >= target, timeout if timeout is not None else self.TIMEOUT)
            return "done" if self.runs >= target else None

    @staticmethod
    def removed() -> dict:
        return {"state": "removed", "error": "采集实例已更换，请重新采集"}

    def collect_async(self, fresh: bool) -> dict:
        with self.cond:
            if self.stop:
                return self.removed()
            target = self._target_run(fresh)
            self._last_target = max(self._last_target, target)
            return {"accepted": True, "cached": target == self.runs, **self._run_status(target)}

    def _run_status(self, target: int) -> dict:
        """持 cond 读取目标轮自己的完成时刻与结果，不读取快照或后一轮的错误。"""
        data = {"generation": self.generation, "target_run": target, "done_run": self.runs, "collecting": target > self.runs}
        if target > self.runs:
            return {**data, "state": "collecting"}
        ended, error = self._results[target]
        result = {"state": "error", "error": error} if error else {"state": "done"}
        return {**data, "finished_at": ended, **result}

    def collect_status(self, generation: str, target: int) -> dict:
        with self.cond:
            if self.stop or generation != self.generation:
                return self.removed()
            if target > self._last_target or (target <= self.runs and target not in self._results):
                return {"state": "error", "collecting": False, "error": "采集轮次不存在或已过期，请重新采集"}
            return self._run_status(target)


class Project(_Collector):
    """一个登记了的项目（projects.py）：自己的采集线程，配置与输出目录都在登记目录里。"""
    TIMEOUT = COLLECT_HTTP_TIMEOUT

    def __init__(self, pid: str, interval: int | None = None) -> None:
        super().__init__()
        self.id = pid
        self.cfg_path = str(PJ.cfg_file(pid))
        self.cfg = PJ.load_cfg(pid)
        self.mtime = self._mtimes()
        self.out = PJ.out_dir(pid)
        self.out.mkdir(parents=True, exist_ok=True)
        self.interval_arg = interval
        self.alerts: list[str] = []
        self._session_since: dict[str, float] = {}
        self.html_path = self.out / "index.html"
        self._drain_next = 0.0
        self._drain_pending: int | None = None

    def _initial_delay(self) -> float:
        """已有快照的项目按固定相位错峰。无快照时先让项目页可用。"""
        if not (self.out / "snapshot.json").is_file():
            return 0
        phase = int.from_bytes(hashlib.sha256(self.id.encode()).digest()[:4], "big")
        return self.interval * phase / (1 << 32)

    def loop(self) -> None:
        # 与轮间等待共用事件，显式采集、配置变更和归档都能打断。只在锁内开轮时消费一次。
        if not self.stop and (delay := self._initial_delay()):
            self.wake.wait(delay)
        super().loop()

    def wake_drained(self) -> None:
        """首台跑空立即采，冷却内其他主机的收尾合并到期末，避免漏掉最后一台。"""
        with self.cond:
            pending, self._drain_pending = self._drain_pending, self.started
            if pending is not None:
                return
            delay = self._drain_next - time.monotonic()
            if delay > 0:
                timer = threading.Timer(delay, self._wake_after_drain)
                timer.daemon = True
                timer.start()
            else:
                self._wake_after_drain()

    def _wake_after_drain(self) -> None:
        with self.cond:
            pending, self._drain_pending = self._drain_pending, None
            if self.stop or self.started != pending or not LS.primary():
                return
            self._drain_next = time.monotonic() + 5
            self.wake.set()

    @property
    def interval(self) -> int:
        return self.interval_arg or self.cfg["interval"]

    def _mtimes(self) -> tuple:
        # 项目配置、用户级主机清单与项目主人（meta.json / users.owner_of，#244）任一改动都重读；主机清单是后来才建的也算
        return tuple(file_sig(p) for p in sources(self.cfg)) + (hosts_file().exists(), U.owner_of(self.id))

    def _reload(self) -> None:
        try:
            m = self._mtimes()
            if m != self.mtime:
                cfg = PJ.load_cfg(self.id)
                if cfg["id"] != self.id:                         # 推、页面都改不了 id（projects.check_config）；有人直接改了登记里的文件才会这样
                    raise ConfigError(f"登记目录里的配置 id 改成了 {cfg['id']}")
                self.cfg, self.mtime = cfg, m
                log(f"{self.id}：配置已改，重新读取")
        except Exception as e:  # noqa: BLE001 — 配置里的任何错（写错类型、缺字段）都只记日志、沿用旧配置，项目线程不退出
            log(f"{self.id}：配置读取失败，沿用旧配置：{e!r}")

    def once(self) -> str | None:
        if not LS.primary():                         # 备用（服务租约在别的看板服务手里，#163）：不采集，也不记“采集失败”（collect.collect 自己也挡）
            return "采集时已切换到备用看板"
        self._reload()
        try:
            ES.rows(self.out, retry=True)
            snap = C.collect(self.cfg, self.out, write_html=False, force=self.woken, interval=self.interval,
                             stopped=lambda: self.stop)
            if self.offline:
                self.offline.submit(self, snap)
            trouble(f"项目 {self.id} ", None)
            al = [a["msg"] for a in snap["alerts"]]
            if al != self.alerts:                     # 告警只在变了时记一行
                log(f"{self.id}：告警 {len(al)} 条" + ("：" + "；".join(al) if al else "，都已消失"))
                self.alerts = al
            self.push_owner(snap["alerts"])
        except CancelledError:
            return "项目已停止采集"
        except Exception:  # noqa: BLE001 — 服务不因一次采集出错退出
            err = traceback.format_exc()
            trouble(f"项目 {self.id} ", err)
            log(f"{self.id}：采集出错\n{err}")
            return "项目采集出错，请稍后重试"

    def push_owner(self, alerts: list[dict], t: float | None = None) -> list[str]:
        """项目的给用户告警（collect.user_alerts，连不上主机的不算：掉线另推给相关成员）推给项目主人（#167/#489/#1146）。
        - 有明确主人的项目（含普通用户与管理员本人名下项目）推给主人本人，遵循其个人推送 mute 开关；
        - 无主项目（历史遗留或原主人账号已删）推给管理员（多管理员按各自 mute 与推送端点去重）；
        - 常规告警：同一条（按 key）一直在、或消失不到 PUSH_AGAIN_S 又出现的不重推；仅无推送账本的首次采集只记不推；
        - 任务租期告警直接推送，按任务持久化通知处置记录，重启首轮也推新风险；
        - 未挂 wait 升级告警（wait_escalated=True）：发通知前锁外原子复核最新活跃与领取态防竞态误推，
          推送记录持久化于 wait_state.json.escalated_pushed（按 PUSH_AGAIN_S 清理），跨重启防重推且首轮晚于宽限不永久吞推送。"""
        t = time.time() if t is None else t
        raw = [x for x in alerts if x.get("to") != "agent" and x["key"].startswith(C.OWNER_PUSH_PREFIXES)
               and not C.is_host_link_down(x)]
        # 原生池的归属可能在采集后变化。无主项目的管理员兜底也不能收到私人池明细。
        private = any(CLP.is_colab_pool_id(x.get("pool_id")) for x in raw)
        account = U.account(U.owner_of(self.id)) if private else None
        if private:
            allowed = CLP.user_pool_ids(account["name"]) if account else set()
            raw = [x for x in raw if CLP.target_allowed(x.get("pool_id"), allowed)]
        self._session_since = {x["key"]: self._session_since.get(x["key"], t) for x in raw if C.session_first(x)}
        st, active = WT.read_wait_snapshot(self.id, self.out)
        first = "escalated_pushed" not in st and not st.get("push_initialized")
        seen = WT.load_escalated_pushed(st, t, PUSH_AGAIN_S)
        versions = WT.blocked_versions(st)
        absent: set[str] = set()
        if versions:
            present = {WT.F.canonical(st, key) for a in alerts for key in a.get("task_keys") or [a["key"]]}
            absent = versions.keys() - present
        if not raw:
            if first or absent:
                WT.record_escalated_pushed(self.id, self.out, [], t, PUSH_AGAIN_S, absent=absent, initialize=first)
            return []
        if not private:
            account = U.account(U.owner_of(self.id))
        to = [account["name"]] if account else U.admins()
        version = S.push_version(to, now=t) if versions and to else None
        blocked = {k for k, v in versions.items() if v == version and k in seen and k not in absent}
        for key in versions.keys() - blocked:
            seen.pop(key, None)
        # 只考虑本轮仍在场且可推送或已记账的失败，不用历史同名任务压掉新提醒。
        failed = {x["job"] for x in raw if x["key"].startswith(WT.F.PREFIX) and x.get("job")}
        if any(x.get("failed_after") for x in raw):
            for x in alerts:
                key = x["key"]
                if x.get("job") and key.startswith(WT.F.PREFIX) and WT.F.canonical(st, key) in seen:
                    failed.add(x["job"])
        new_msgs: list[str] = []
        receipt_keys: list[str] = []
        ongoing: list[str] = []
        snap_for_cycle: dict | None = None
        for raw_a in raw:
            if raw_a.get("failed_after") and failed.issuperset(raw_a["failed_after"]):
                continue
            k, m = raw_a["key"], raw_a.get("page") or raw_a["msg"]
            if k.startswith("task_lease:"):
                # 双端各自记账。会话先领取也不挡主人首推，持续在场刷新回执以跨重启去重。
                keys = raw_a.get("task_keys") or [k]
                fresh = [key for key in keys if key not in seen]
                ongoing.extend(key for key in keys if key not in blocked and key in seen)
                if fresh:
                    new_msgs.append(WT.batch_notice(m, keys, fresh))
                    receipt_keys.extend(fresh)
            elif k in self._session_since:
                if k in seen:
                    if k not in blocked:
                        ongoing.append(k)
                elif not active or t - self._session_since[k] >= WT.WAIT_ALERT_GRACE_S:
                    new_msgs.append(m)
                    receipt_keys.append(k)
            elif raw_a.get("wait_escalated"):
                if active or WT.unattached_since(self.out, t, pid=self.id, st=st, active=active) is None:
                    continue
                if k.startswith("dep:") and k.endswith(":cycle"):
                    if snap_for_cycle is None:
                        snap_for_cycle = self.snapshot()
                    wkey = WT.alert_wait_key(raw_a, snap_for_cycle)
                else:
                    wkey = k
                if WT.alert_delivered(st, wkey, t):
                    continue
                canonical = WT.F.canonical(st, k)
                if canonical in blocked:
                    continue
                if canonical in seen:
                    ongoing.append(k)
                    continue
                new_msgs.append(m)
                receipt_keys.append(k)
            elif k not in blocked:
                if first or k in seen:
                    ongoing.append(k)
                else:
                    new_msgs.append(m)
                    receipt_keys.append(k)
        if ongoing or absent or first:
            WT.record_escalated_pushed(self.id, self.out, ongoing, t, PUSH_AGAIN_S, absent=absent, initialize=first)
        if not new_msgs or not to:
            return []
        version = version or S.push_version(to, now=t)
        handled: list[str] = []
        title = {"project": self.cfg.get("title") or self.id}
        messages: list[str] = [i18n.notice("project", title="project_title", title_params=title, message=m) for m in new_msgs]
        delivery = notify(messages, to=to, cat="project_alert", handled=handled.extend, now=t)
        if delivery is None and not handled:
            return []
        WT.record_escalated_pushed(self.id, self.out, receipt_keys, t, PUSH_AGAIN_S,
                                   blocked=version if delivery is None else None)
        return new_msgs

    def snapshot(self) -> dict | None:
        return cached_json(self.out / "snapshot.json", None)


_MIGRATE_LOCK = threading.Lock()
_MIGRATE: dict = {"started": False}


def _migrate_all() -> None:
    """后台线程体：store.migrate_all 一次迁完，出错只记日志（下次启动再迁），不影响服务。"""
    try:
        n = DB.migrate_all()
    except Exception as e:  # noqa: BLE001 — 迁移出错只记下，服务照常跑，下次启动再迁
        log(f"旧 JSONL 这次没迁完（#511，下次启动再迁；读写时仍会按需迁）：{e!r}")
        return
    if any(n.values()):
        log("旧 JSONL 迁进 labmon.db：" + "，".join(f"{k} {v} 行" for k, v in n.items()))


def start_migrate() -> threading.Thread | None:
    """可删（#511 迁移，2027-01-15 后可删，连同 Overview.once 里调它的那行）：本进程第一次持服务租约时，
    后台起一个线程跑 store.migrate_all，把各项目的 history.jsonl（含已归档、不再采集的）也一次迁完（#641）。
    只由持租约之后调用：备用看板不迁，接管租约那一轮再迁。每个进程最多起一次；返回起的线程，已起过返回 None。"""
    with _MIGRATE_LOCK:
        if _MIGRATE["started"]:
            return None
        _MIGRATE["started"] = True
    th = threading.Thread(target=_migrate_all, name="migrate", daemon=True)
    th.start()
    return th


def _alert_meta(item: dict) -> dict | None:
    raw = item.get("_i18n")
    if not isinstance(raw, dict):
        return None
    return raw.get("page") if item.get("page") else raw.get("msg")


def _project_alert_summary(alerts: list[dict]) -> dict:
    """池告警按池单列，等查看者权限确定后再合入摘要，避免撤权后从纯文本泄露。"""
    public, private = [], {}
    for item in alerts:
        if item.get("to") == "agent":
            continue
        if CLP.is_colab_pool_id(item.get("pool_id")):
            private.setdefault(item["pool_id"], []).append(item)
        else:
            public.append(item)
    visible = [a for a in public if not C.is_host_link_down(a)]
    visible.sort(key=lambda a: not a["key"].startswith("no_work:"))
    top = visible[:8]
    summary: dict = {"alerts": len(public), "alert_msgs": C.user_alerts(top)}
    if any(_alert_meta(a) for a in top):
        summary["alert_msgs_i18n"] = [_alert_meta(a) for a in top]
    if any(str(a.get("key") or "").startswith("no_work:") and a.get("wait_escalated") is True for a in visible):
        summary["alert_items"] = [
            {
                "key": str(a.get("key") or ""),
                "msg": a.get("page") or a["msg"],
                **({"wait_escalated": True} if a.get("wait_escalated") is True else {}),
            }
            for a in top
        ]
    if private:
        summary["pool_alerts"] = {pool: (len(items), C.user_alerts(items)[:8]) for pool, items in private.items()}
        pool_i18n = {pool: [_alert_meta(a) for a in items[:8]] for pool, items in private.items()}
        pool_i18n = {pool: ms for pool, ms in pool_i18n.items() if any(ms)}
        if pool_i18n:
            summary["pool_alerts_i18n"] = pool_i18n
    return summary


class Overview(_Collector):
    """全局调度页：一个线程定时读各在用主机的 worker 状态。"""

    def __init__(self, projects: list[Project], interval: int = 60) -> None:
        super().__init__()
        self.projects = projects
        self.interval = interval
        self.sync: Callable[[], list[str]] | None = None             # 每轮采集前按 projects.json 对齐项目（Server.sync，摘下归档的、加回恢复的）
        self.deleted: frozenset[str] = frozenset()  # 永久删除已撤掉归档记录，下一次采集前仍须屏蔽旧快照行
        self.regs_seen: dict | None = None   # 上一轮各项目的登记在哪（collect.reg_sig）：变了的项目当场叫醒（wake_moved）
        self._active_seen: dict[str, set[str]] = {}
        self.html_path = state_dir() / "index.html"

    def proj_info(self, only: set[str] | None = None) -> list[dict]:
        """各项目的摘要：给 overview.collect，除 running 外原样进全局快照的 projects（页面要的字段只在这里定，#139）。"""
        out, glob = [], snapshot()
        for p in self.projects:
            if only is not None and p.id not in only:
                continue
            s = p.snapshot() or {}
            running = []
            run_by_lane: Counter[str | None] = Counter()
            ungrouped = 0
            for j in s.get("jobs", []):
                if not j.get("hold") and not j.get("group"):
                    ungrouped += 1
                if j.get("status") == "running":
                    run_by_lane[j.get("lane")] += 1
                    running.append({k: j.get(k) for k in ("id", "progress", "eta_ts", "eta_source", "rate_per_min", "dur_min", "eta_verified", "overrun_min")})
            out.append({"id": p.id, "title": s.get("title") or p.cfg.get("title") or p.id,
                        "color": p.cfg.get("color"),
                        "owner": U.owner_of(p.id),       # 项目主人（#167；为空、账号已删的归管理员）：「管理」抽屉的「主人」一行
                        **_project_alert_summary(s.get("alerts", [])),
                        "generated": s.get("generated"),
                        "no_work_since": s.get("no_work_since"),
                        "wait_gone_since": s.get("wait_gone_since"),
                        "running": running,
                        # 车道名（项目看板定的）与里程碑：工作台的时间线按主机、目录、清单认出 worker 推演里的任务属于哪条车道
                        # 项目「管理」抽屉按 主机 + root + 清单 对上登记（全局快照的 regs），另取未完成几个（unfinished）、在跑几个（run）、主机已归还（returned）；
                        # 探针没读到时两个数写空值；失联缓存保留 stale，供移除登记时区分实时运行状态。
                        "lanes": [{**{k: ln.get(k) for k in ("host", "root", "queue", "label", "returned")},
                                   **({k: ln[k] for k in ("joint", "par", "per_host", "shared", "plan_version", "no_consumer_confirmed") if k in ln} if ln.get("joint") else {}),
                                   **({"stale": True} if ln.get("stale") else {}),
                                   **({"unfinished": None, "run": None} if ln.get("missing") else
                                      {"unfinished": ln.get("unfinished"),
                                       "run": run_by_lane[ln.get("id")]})}
                                  for ln in s.get("lanes", []) if ln.get("root")],
                        "markers": [{"label": m.get("label"), "ts": m.get("ts")} for m in s.get("markers", []) if m.get("ts")],
                        # 计划项（写明的与自动归出来的）各有几个任务、跑完几个，没归进任何组的几个（占位任务不算）：「管理」抽屉看归组对不对（#133）
                        "groups": [{k: g.get(k) for k in ("id", "label", "color", "auto", "total", "done", "failed", "running", "queued")} for g in s.get("groups", [])],
                        "ungrouped": ungrouped,
                        # 项目页收起的只在登记里有的车道（跑完/休眠/已归还/已摘登记/空清单，collect._quiet）：管理抽屉的逐条清单不列（#121、#164）
                        "quiet": s.get("quiet") or [],
                        "cfg": self.cfg_info(p, snap=s, glob=glob),
                        # 项目可用算力范围（#357）：唯一三层求值摘要，项目抽屉「主机与队列」上半区展示与校验用
                        "compute": PJ.compute_view(p.id),
                        # 能不能归档（null 能，否则一句原因）：项目「管理」抽屉的「归档」节照它置灰与写原因（#97）
                        "archive_block": PJ.archive_block(p.id, s, glob, p.interval)})
        return out

    @staticmethod
    def cfg_info(p: Project, snap: dict | None = None, glob: dict | None = None) -> dict:
        """项目配置的摘要（项目「管理」抽屉的「项目配置」节）：看板上那份配置的路径（登记目录里，#161）、输出目录、标题、采集与刷新间隔、车道收起时长、计划项、里程碑、告警阈值。
        页面上能改的那几项经 POST /project/config 写回看板上的 monitor.toml（#122，projects.set_config）；推上来的下一轮自动重读（Project._reload），实验会话的 labmon wait 拉回项目目录。
        interval_fixed：服务启动参数定了采集间隔，monitor.toml 里的不生效。spec：能改的项的说法、单位、范围、缺省（config.cfg_spec，页面按它画档位、当场校验，#133）。
        stale：数据过期的实际门槛（config.stale_limit）：s 按已保存的配置算好的秒数，runs、pad 是它的系数（草稿改了采集间隔或这项时页面拿它们当场套），iv 是它用的采集间隔（monitor.toml 的，#141）。"""
        c = p.cfg
        s = (p.snapshot() or {}) if snap is None else snap
        g_snap = snapshot() if glob is None else glob
        pcol = effective_project_color(c, (g_snap or {}).get("colors"), snap=s)
        total_groups = group_count(c, s)
        groups = [{"id": g.get("id"), "label": g.get("label"), "color": effective_group_color(g, total_groups, pcol)[0]} for g in c.get("groups", [])]
        return {"path": p.cfg_path, "out_dir": str(p.out), "title": c.get("title"), "interval": p.interval, "interval_fixed": bool(p.interval_arg), "spec": cfg_spec(),
                "refresh": c.get("refresh"), "hide_done_hours": c.get("hide_done_hours"),
                "groups": groups, "auto_groups": c.get("auto_groups"),
                "markers": [{"date": m.get("date"), "label": m.get("label"), "ts": m.get("ts")} for m in c.get("markers", [])],   # ts：load 解析好的时刻，页面换成日期框的值（#136）
                "alerts": {k: (c.get("alerts") or {}).get(k) for k in ALERT_KEYS},
                "stale": {"s": stale_limit(c["interval"], c["alerts"]["stale_min"]), "runs": STALE_RUNS, "pad": STALE_PAD_S, "iv": c["interval"]}}

    def once(self) -> str | None:
        try:
            if self.sync:
                self.sync()
            if not LS.primary():                # 备用（#163）：只读一次租约、能拿就拿；拿到了接着采这一轮
                O.reset_sent()
                if LS.tick() != "primary":
                    trouble("工作台", None)
                    return "采集时已切换到备用看板"
            start_migrate()                     # 可删（#511 迁移，2027-01-15 后可删）：持租约后后台一次迁完旧 JSONL（#641）
            MA.recover()
            deleted = self.deleted
            snap = O.collect(self.proj_info(), write_html=False)
            if snap is None:                    # 这一轮读出租约在别人手里：已转为备用，什么都不做
                trouble("工作台", None)
                return "采集时已切换到备用看板"
            if deleted:
                with self.cond:
                    if self.deleted is deleted:  # 采集期间又有删除，留到下一轮一起清
                        self.deleted = frozenset()
            if self.offline:
                self.offline.submit(self, snap)
            self.wake_moved(snap)
            auto_msgs = FO.auto_tick(snap)      # 平台登录态低频探活、自动续登、节制告警、自动续租与异常拉起（#319/#917，仅主节点）
            groups = snap.get("notice_groups")
            if isinstance(groups, dict):
                for cat, msgs in groups.items():
                    if msgs:
                        _notify_group(msgs, cat)
            elif snap.get("notices"):
                notify(snap["notices"], cat="host_lease")
            if auto_msgs:
                notify(auto_msgs, cat="fleet_ops")
            push_host_users(snap.get("host_notices") or {}, snap.get("user_notices") or {},
                            snap=snap, user_groups=snap.get("user_notice_groups") or {})
            for msg in snap["notices"] + auto_msgs + O.relaunch(snap):   # 容器重启后自动拉起 worker（主机清单 worker = "auto"）
                log("全局页：" + msg)
            try:
                AN.push_due()
            except (ConfigError, OSError):
                log("定时公告推送未完成，请检查公告文件和主备状态")
            trouble("工作台", None)
        except Exception:  # noqa: BLE001 — 服务不因一次采集出错退出
            trouble("工作台", traceback.format_exc())
            log(f"全局页：采集出错\n{traceback.format_exc()}")
            return "工作台采集出错，请稍后重试"

    def after_round(self) -> None:
        """全局采集收尾后的空闲间隔低频归还 glibc 空闲堆页（Linux 下按 300s 节流，零热路径延迟，#884）。"""
        try:
            DP.maybe_trim_memory()
        except Exception:  # noqa: BLE001 — 内存整理异常绝不影响采集线程存活
            pass


    def wake_moved(self, snap: dict) -> list[str]:
        """登记变了的项目（collect.reg_sig 比上一轮：搬、登记、撤，算力池放到某台，#78）当场叫醒它的采集线程：车道按全局快照的 regs 拼，
        不叫醒要再等一个项目采集间隔（缺省 2 分钟）才跟过去，这期间会话已收到「放到某台」、项目页与 wait --job 还停在原处。
        首轮只记基线。单机跑空另按项目节流，返回值只列登记发生变化的项目。"""
        # 全局快照落盘后再叫醒项目，确保 _no_work 能读到最新的各机状态。失联不算跑空。
        drained: set[str] = set()
        active: dict[str, set[str]] = {}
        for h in snap.get("hosts") or ():
            prev = self._active_seen.get(h["id"], set())
            st = h.get("status")
            current = status_active_projects(st, for_wake=True) if isinstance(st, dict) else prev
            active[h["id"]] = current
            drained.update(prev - current)
        self._active_seen = active
        sig, seen = C.reg_sig(snap.get("regs")), self.regs_seen
        self.regs_seen = sig
        if seen is None:
            return []
        woke = [p.id for p in self.projects if sig.get(p.id) != seen.get(p.id)]
        for p in self.projects:
            if p.id in woke:
                p.wake.set()
            elif p.id in drained:
                p.wake_drained()
        return woke


def _notify_group(msgs: list[str], cat: str, to: list[str] | None = None) -> None:
    """有独立收件人或回执的消息单独发送，普通通知按类别整批发送。"""
    plain = []
    for msg in msgs:
        if isinstance(msg, i18n.Notice) and (msg.only is not None or msg.sent is not None):
            notify([msg], cat=cat, to=to, sent=msg.sent, only=msg.only)
        else:
            plain.append(msg)
    if plain:
        notify(plain, cat=cat, to=to)


def push_host_users(per_host: dict[str, list[str]], per_user: dict[str, list[str]] | None = None,
                    snap: dict | None = None, user_groups: dict[str, dict[str, list[str]]] | None = None) -> None:
    """一台主机的掉线、恢复、租期提醒（overview.health 的 per_host）与定向用户告警（per_user / user_groups）另推给相关用户（#167/#479/#489）：
    - 个人私有主机（member_auto 与私人独立机）精准推给机主本人（不论其角色为 user 还是 admin，因不再进全局 notices）；
    - 公共主机与共有算力池物理机：不再按静态 users 全员广播，改为仅推给当前在该主机有活跃任务或未完成队列的非管理员成员（管理员照旧经全局 notices 收到）；
    - 公共主机上属于普通用户项目的缺文件任务告警（per_user）与共享盘个人超线/暴涨提醒（user_groups）按对应类别定向推给本人。"""
    hs = {str(h.get("id")): h for h in user_hosts()}
    cur_snap = snap
    for hid, msgs in (per_host or {}).items():
        if not msgs:
            continue
        h = hs.get(hid)
        if cur_snap is None:
            cur_snap = snapshot()
        _, who = U.host_project_users(h, active_host_projects(str(hid), cur_snap), lease_notice=True)
        if who:
            notify(msgs, to=who, cat="host_lease")
    for uname, msgs in (per_user or {}).items():
        if not msgs:
            continue
        acc = U.account(uname)
        if acc:
            notify(msgs, to=[acc["name"]], cat="host_lease")
    for cat, by_user in (user_groups or {}).items():
        for uname, msgs in (by_user or {}).items():
            if not msgs:
                continue
            acc = U.account(uname)
            if acc:
                # 采集后可能刚换持有人。旧机主不能收到交接后的消息，旧摘要也不转交新机主。
                current = [m for m in msgs if not isinstance(m, O.AlertNotice)
                           or all(host_owner(hs.get(hid)) == uname and not hs[hid].get("returned") for hid in m.hosts)]
                _notify_group(current, cat, to=[acc["name"]])


class Fleet:
    """组内服务器：一个线程每分钟最多只读探一台（见 fleet.py），与全局页的采集分开，免得 ssh 慢拖住全局页。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.progress = _CollectionProgress()

    def loop(self) -> None:
        while True:
            try:
                self.tick()
                self.progress.finish(_now(), True)
                trouble("组内服务器", None)
            except Exception:  # noqa: BLE001 — 服务不因一次探测出错退出
                self.progress.finish(_now(), False)
                trouble("组内服务器", traceback.format_exc())
                log(f"组内服务器：探测出错\n{traceback.format_exc()}")
            time.sleep(F.TICK)

    def tick(self, force: str | None = None) -> None:
        groups: dict[str, list[str]] = {}
        per_user: dict[str, list[str]] = {}
        with self.lock:                              # 备用（#163）时 fleet.tick 什么都不做
            if LS.primary():                         # 关了机、登记还没删成的再删（#632）
                try:
                    FO.migrate_off()                 # 可删（#632 迁移）：部署后主看板跑过一轮就删这一行，最晚 2026-12-18
                    for m in FO.finish_drops():
                        log("组内服务器：" + m)
                except Exception as e:  # noqa: BLE001 — 删不成只记下，探测照常，下一轮再删
                    log(f"组内服务器：已关机的这轮没删成登记（下一轮再试）：{e!r}")
                try:
                    CLP.colab_grab_tick()
                except Exception as e:  # noqa: BLE001 — Colab 池抢卡节拍异常不阻断组内探测
                    log(f"Colab 池自动抢卡节拍异常：{e!r}")
            msgs = F.tick(force=force, busy=FO.busy(), groups=groups, per_user=per_user)
        F.notify_tick(groups, per_user)              # 掉线/恢复/租期归 host_lease、保活守护归 fleet_ops，未入池机另推非管理员持有人
        for m in msgs:
            log("组内服务器：" + m)


def collection_tick(overview: Overview, fleet: Fleet, t: float) -> None:
    """不取采集锁，不读项目内容。按最后成功时刻判过期，连续两次新成功才报恢复。"""
    primary = LS.primary()
    online = primary and not MT.until(t) and L.check(t)["ok"]
    default_min = ALERT_KEYS["stale_min"][-1]
    samples = {}
    if not overview.stop:
        limit = stale_limit(overview.interval, default_min)
        samples["工作台"] = overview.progress.sample(t, limit, online)
    for p in overview.projects:
        if not p.stop:
            limit = stale_limit(p.interval, p.cfg["alerts"]["stale_min"])
            samples[f"项目 {p.id}"] = p.progress.sample(t, limit, online)
    try:
        enabled = bool((F.conf() or {}).get("servers"))
    except ConfigError:
        enabled = True  # 配置持续读不出也会导致组内采集失败。
    if enabled:
        samples["组内服务器"] = fleet.progress.sample(t, stale_limit(F.TICK, default_min), online)
    if primary:
        msgs = O.collection_notices("collect", samples, t)
        if online and msgs:
            _notify_group(list(msgs), "service")


def _watch_collections(srv: Server) -> None:
    while not srv.shutdown_ev.wait(60):
        try:
            collection_tick(srv.overview, srv.fleet, _now())
        except Exception as exc:  # noqa: BLE001 — 单次巡检出错不停止后续巡检
            log(f"采集巡检出错：{type(exc).__name__}")


class _GrabScheduler:
    """全站唯一独立抢卡到期唤醒器（SCM 目标池 + Colab 池共用，#1254）：
    仅在主租约节点且存在活跃待抢任务时按最早 next_check_at 精确 Event.wait 到期唤醒，
    直接触发 FO.auto_grab_tick() / CLP.colab_grab_tick()，不拉频全站主机 SSH 采集；
    无待抢任务或非主节点时零平台请求、零额外采集，停机时立即唤醒退出。"""

    IDLE_WAIT_S = 30.0
    MIN_RETRY_S = 5.0
    MIN_WAIT_S = 0.02

    def __init__(
        self,
        shutdown_ev: threading.Event,
        *,
        now_fn: Callable[[], float] | None = None,
        scm_due_fn: Callable[[float], float | None] | None = None,
        scm_tick_fn: Callable[[float], list[str]] | None = None,
        colab_due_fn: Callable[[float], float | None] | None = None,
        colab_tick_fn: Callable[[float], Any] | None = None,
        idle_wait_s: float = IDLE_WAIT_S,
        min_retry_s: float = MIN_RETRY_S,
    ) -> None:
        self.shutdown_ev = shutdown_ev
        self.wake = threading.Event()
        self._lock = threading.Lock()
        self._now = now_fn or _now
        self._scm_due_fn = scm_due_fn or FG.next_due_at
        self._scm_tick_fn = scm_tick_fn or self._run_scm_tick
        self._colab_due_fn = colab_due_fn or CLP.next_colab_grab_due_at
        # 只在显式注入时钟时固定节拍时间，平时由 Colab 逐池取时。
        self._colab_tick_fn = colab_tick_fn or (lambda now: CLP.colab_grab_tick(t=now if now_fn is not None else None))
        self._idle_wait_s = max(0.05, float(idle_wait_s))
        self._min_retry_s = max(0.05, float(min_retry_s))

    @staticmethod
    def _run_scm_tick(now: float) -> list[str]:
        snap = snapshot()
        if snap and not (snap.get("lan") or {}).get("ok", True):
            return []
        hosts = (snap or {}).get("hosts")
        return FO.auto_grab_tick(hosts=hosts, t=now)

    @staticmethod
    def _run_recover_tick(now: float) -> None:
        snap = snapshot() or {}
        if (snap.get("lan") or {}).get("ok", True):
            messages = FO.auto_recover_tick(hosts=snap.get("hosts"), t=now, fast_only=True)
            if messages:
                notify(messages, cat="fleet_ops")

    def step(self) -> float:
        """执行单步判定与到期调度，返回下次建议等待秒数（无活跃任务返回 IDLE_WAIT_S）。"""
        if not LS.primary():
            return self._idle_wait_s
        deadlines: list[float] = []
        with self._lock:
            for label, due_fn, tick_fn in (
                (i18n.notice("recover_policy"), FO.next_recover_due_at, self._run_recover_tick),
                ("SCM 目标池抢卡", self._scm_due_fn, self._scm_tick_fn),
                ("Colab 池抢卡", self._colab_due_fn, self._colab_tick_fn),
            ):
                now = self._now()
                try:
                    due_at = due_fn(now)
                except Exception as exc:  # noqa: BLE001 — 单侧查到期异常不阻断另一侧
                    log(f"{label}到期检查失败：{exc!r}")
                    continue
                if due_at is None:
                    continue
                if due_at <= now:
                    try:
                        tick_fn(now)
                    except Exception as exc:  # noqa: BLE001 — 单次节拍异常不终止调度线程
                        log(f"{label}到期调度异常：{exc!r}")
                    after = self._now()
                    try:
                        due_at = due_fn(after)
                    except Exception:  # noqa: BLE001
                        continue
                    if due_at is None:
                        continue
                    if due_at <= after:
                        due_at = after + self._min_retry_s
                deadlines.append(due_at)
        if not deadlines:
            return self._idle_wait_s
        # 两侧串行执行，后端耗时也计入另一侧的等待或退避。
        end_now = self._now()
        return max(self.MIN_WAIT_S, min(deadlines) - end_now)

    def loop(self) -> None:
        while not self.shutdown_ev.is_set():
            self.wake.clear()
            wait_s = self.step()
            if self.shutdown_ev.is_set():
                break
            self.wake.wait(timeout=wait_s)


def _proj_event_hosts(ps: dict[str, Any], owner: str | None = None, cfg_by_id: dict[str, dict] | None = None, *, admin=False) -> list[str]:
    """项目页时间线关联的主机列表（唯一实现）：快照 hosts 加各车道 consumers（排除他人 member_auto 私有机）。"""
    hosts = [str(h["id"]) for h in (ps.get("hosts") or ()) if isinstance(h, dict) and h.get("id")]
    seen = set(hosts)
    extra = [
        str(cid)
        for ln in ps.get("lanes") or ()
        if isinstance(ln, dict)
        for cid in ln.get("consumers") or ()
        if cid and str(cid) not in seen
    ]
    if not extra:
        return hosts
    cfg_map = cfg_by_id if cfg_by_id is not None else {str(h["id"]): h for h in user_hosts() if h.get("id")}
    for cid_s in extra:
        if cid_s not in seen and (admin or not is_other_private_host(cfg_map.get(cid_s, {"id": cid_s}), owner)):
            seen.add(cid_s)
            hosts.append(cid_s)
    return hosts


def proj_events(proj: Project, days: int | float = 30, *, who: U.Ident | None = None) -> dict:
    """项目页时间线要的主机事件（30 天）、同机别的项目的占用（occupancy，已跑的、在跑的与推演的排队，含 GPU 与纯 CPU 任务，#244）与配色（本项目的存储在项目快照的 storage，#53）：
    主机按项目快照里的主机（monitor.toml 写的加上登记所在的，collect.lanes_cfg；他人 member_auto 主机不带入实时占用）。同机别的项目的事件（它的任务作废、被挤掉，对它的暂停、优先）不给：会画进本项目的事件带、被当成本项目空档的原因；
    它们占卡与纯 CPU 任务的情况画在“同机别的项目”一行。本项目的项目级暂停、优先（所有主机的，记录里没有 host）经顶层 global_events 单份下发，不再按主机 N 倍复制（#1589）。
    days <= 7 且全局快照已有完整 ov["occ"] 覆盖目标主机与时间窗时直接切片复用，跳过重算 O.occupancy()；外层 /p/<id>/events.json 由 _EVENTS_RESP_CACHE 保 304 零重算短路，此处不另存大字典树（#530）。"""
    now = time.time()
    since = now - days * 86400
    carry_since = now - 30 * 86400 if days < 30 else None
    ps = proj.snapshot() or {}
    hosts = [h["id"] for h in ps.get("hosts", [])]
    owner = U.owner_of(proj.id)
    ov = snapshot()
    cfg_by_id = {str(h["id"]): h for h in user_hosts() if h.get("id")}
    admin = who is not None and who.role == "admin"
    ev_hosts = _proj_event_hosts(ps, owner, cfg_by_id, admin=admin)
    vis_hosts = [h for h in ov.get("hosts", []) if h["id"] in hosts and (admin or not is_other_private_host(cfg_by_id.get(str(h["id"]), h), owner))]
    ov_occ = ov.get("occ")
    ov_gen = ov.get("generated")
    if (
        days <= 7
        and isinstance(ov_occ, dict)
        and isinstance(ov_gen, (int, float))
        and since >= ov_gen - O.KEEP_S
        and all(isinstance(ov_occ.get(h["id"]), list) for h in vis_hosts)
    ):
        occ = {
            h["id"]: [
                r for r in ov_occ[h["id"]]
                if isinstance(r, dict) and not r.get("pool_plan") and r.get("p") != proj.id and (r.get("st") in ("run", "plan") or (r.get("t1") or 0) >= since)
            ]
            for h in vis_hosts
        }
    else:
        occ = O.occupancy(vis_hosts, ov.get("projects", []), since, skip=proj.id, cpu=True, now=now)
    ev_by_host, glob_evs = project_timeline_events(proj.id, ev_hosts, since, carry_since=carry_since)
    ev: dict[str, Any] = {"events": ev_by_host, "occ": occ, "colors": ov.get("colors") or {}}
    if who is None:
        # 离线导出没有可复核的查看者身份。
        glob_evs = [row for row in glob_evs if row.get("kind") != "project_maintenance"]
    if glob_evs:
        ev["global_events"] = glob_evs
    if who is not None:
        return U.project_events_view(who, ev, ov, ps.get("hosts", []), project_id=proj.id)
    vis_people: set[str] = set()
    U._collect_occ_people(occ, vis_people)
    ev["person_colors"] = U._build_person_colors(ov, vis_people)
    return ev


def board_urls(conf: dict | None, *, lan_secure: bool = False) -> dict:
    """看板内网/公网双入口根地址与 CA 状态（唯一实现，#822、#852、#867）：
    供 GET /api/me、POST /api/wait、GET /api/users 与离线安装脚本（_client_dist）共用，只含公开入口地址与布尔标志，绝不含凭据或私钥路径。"""
    conf = conf or {}
    lan_hosts = conf.get("lan_hosts") or []
    pub_hosts = conf.get("public_hosts") or []
    lan_url = None
    if lan_hosts:
        cand = f"{'https' if lan_secure else 'http'}://{lan_hosts[0]}"
        if DI.parse_base(cand):
            lan_url = cand.rstrip("/")
    pub_url = None
    pub_exact = False
    raw_pub = conf.get("public_url")
    if isinstance(raw_pub, str) and raw_pub.startswith("https://") and DI.parse_base(raw_pub):
        pub_url = raw_pub.rstrip("/")
        pub_exact = True
    elif pub_hosts:
        cand = f"https://{pub_hosts[0]}"
        if DI.parse_base(cand):
            pub_url = cand.rstrip("/")
    return {"lan": lan_url, "public": pub_url, "public_exact": pub_exact, "has_ca": bool(conf.get("ca_cert"))}


class _BoardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request: _RequestType, client_address: _RetAddress) -> None:
        """浏览器关页面、刷新时断开连接不算出错，不往日志里写 traceback；TLS 入口上用 http 打来的、握手失败与超时的同样不写（#165）；别的照常写。"""
        if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, ssl.SSLError, TimeoutError)):
            super().handle_error(request, client_address)


class Server(_BoardHTTPServer):
    """内网入口（#160）：持有项目、采集线程与组内服务器这些状态（board 是自己），平台操作由账号和入口许可控制。
    conf：主机清单的 [server]（config.server，#165）：配了证书就只说 HTTPS（tls_wrap），lan_hosts 是另认的 Host；绑哪由调用方按 lan_bind 给 addr。"""
    entry = "lan"
    offline: _OfflineHTML | None = None

    def __init__(self, addr: tuple[str, int], projects: Sequence[Project] = (), interval: int | None = None, conf: dict | None = None) -> None:
        super().__init__(addr, Handler)
        conf = conf or {}
        self.board = self
        self.min_client_commit = conf.get("min_client_commit")
        self.ephemeral_urls = list(conf.get("ephemeral_urls") or [])
        self.secure = tls_wrap(self, conf.get("tls_cert"), conf.get("tls_key"))    # 有 TLS：会话 Cookie 加 Secure，Host 不带端口的按 443
        self.dport = 443 if self.secure else 80
        port, bind = self.server_address[1], conf.get("lan_bind") or "127.0.0.1"
        own = [] if bind == "0.0.0.0" else [f"{bind}:{port}"]           # 绑的那个地址本身（config.lan_url 经它连）
        self.hosts = allowed_hosts(port, [*(conf.get("lan_hosts") or []), *own], self.dport)   # Host 头认哪些（Handler._gate）
        self.projects = {p.id: p for p in projects}
        self.offline = _OfflineHTML()
        for p in projects:
            p.offline = self.offline
        self.overview = Overview(list(projects))
        self.overview.offline = self.offline
        self.overview.sync = self.sync
        FO.set_wake_hook(self.overview.wake.set)
        self.fleet = Fleet()
        self.held: set[str] = set()          # 登记了、因归档没在采集的项目（启动时跳过的、运行中摘下的）；恢复后 sync 加回
        self.leaving: dict[str, Project] = {}   # 运行中摘下的：id → 那个 Project（它的线程也许还在做最后一轮；恢复时先看它退出没有）
        self.bad: dict[str, tuple[int, int, int] | None] = {}      # 配置加载不了的项目：id → 当时配置文件的签名（文件改了再试，没改不重复报）
        self.interval = interval             # serve --interval（加上的项目同样按它）
        self.lock = threading.Lock()
        self.shutdown_ev = threading.Event() # 停机/重启信号：置位后立即唤醒在途长轮询并关闭 Keep-Alive（#526）
        self.grab_sched = _GrabScheduler(self.shutdown_ev)
        FG.set_grab_wake_hook(self.grab_sched.wake.set)
        C.ui_version()                       # 预热前端资源与版本指纹缓存（与 HTML meta 共用 collect._asset_bundle，#559）

    def begin_shutdown(self, *, deadline: float | None = None) -> None:
        """标记服务开始停机，立即唤醒所有在途长轮询与抢卡调度线程（/api/wait、/api/agent/poll、_GrabScheduler，#526/#1228/#1254）。"""
        if self.shutdown_ev.is_set():
            return
        self.shutdown_ev.set()
        for project in getattr(self, "projects", {}).values():
            stop = getattr(project, "request_stop", None)
            if stop is not None:
                stop()
        grab_sched = getattr(self, "grab_sched", None)
        if grab_sched is not None:
            grab_sched.wake.set()
        WT.wake_commit_waiters()
        AG.wake_pollers()
        offline = getattr(self, "offline", None)
        if offline is not None:
            offline.close(deadline=deadline)

    def server_close(self) -> None:
        offline = getattr(self, "offline", None)
        if offline is not None:
            offline.close()
        super().server_close()

    def shutdown(self) -> None:
        self.begin_shutdown()
        FO.clear_wake_hook(self.overview.wake.set)
        grab_sched = getattr(self, "grab_sched", None)
        if grab_sched is not None:
            FG.clear_grab_wake_hook(grab_sched.wake.set)
        super().shutdown()

    def sync(self) -> list[str]:
        """按登记与 projects.json 对齐看板服务里的项目（#97、#161）：启动时调一次加载全部，之后每轮全局采集前调（命令行推的、恢复的最迟一轮加上），
        页面上点的、经接口推上来的当场调。已归档的停掉采集线程、从项目表与工作台的列表拿掉（记在 held）；登记了、没归档、还没在采集的建 Project、起线程
        （摘下时那一轮没做完的接着用原来的线程）。配置加载不了的只跳过它、记一条，配置文件改了再试。返回做了什么（也记进服务日志）。"""
        with self.lock:
            for lid, old_p in list(self.leaving.items()):
                with old_p.cond:
                    if not old_p.alive:
                        self.leaving.pop(lid, None)
            gone, msgs = PJ.archived(), []
            for p in [p for p in self.projects.values() if p.id in gone]:
                p.request_stop()
                AG.unregister_project(p.id)
                self.held.add(p.id)
                self.leaving[p.id] = p
                self.projects = {k: v for k, v in self.projects.items() if k != p.id}
                msgs.append(f"{p.id}：已归档，停止采集")
            for pid in PJ.registered():
                if pid in self.projects:
                    continue
                if pid in gone:
                    if pid not in self.held:
                        self.held.add(pid)
                        msgs.append(f"项目 {pid} 已归档，不采集（labmon project restore {pid} 加回）")
                    continue
                back = pid in self.held
                self.held.discard(pid)
                old = self.leaving.pop(pid, None)
                if old and old.resume():                # 摘下时那一轮还没做完：接着用原来的线程，不另起（免得两个线程写同一个输出目录）
                    self.projects = {**self.projects, pid: old}
                    msgs.append(f"{pid}：已恢复，接着采集")
                    continue
                m = file_sig(PJ.cfg_file(pid))
                if self.bad.get(pid) == m:
                    continue
                try:
                    p = Project(pid, interval=self.interval)
                except Exception as e:  # noqa: BLE001 — 配置里写错类型、缺字段这类不是 ConfigError 的错同样只跳过这个项目，别的项目照常采集
                    self.bad[pid] = m
                    msg = f"项目 {pid} 的配置没加载，这个项目不采集：{e!r}"
                    msgs.append(msg)
                    log_events([{"kind": "collect", "msg": msg}])
                    continue
                self.bad.pop(pid, None)
                self.projects = {**self.projects, pid: p}
                p.offline = self.offline
                if back:
                    p.wake.set()
                p.start(f"collect-{pid}")
                msgs.append(f"{pid}：已恢复，接着采集" if back else f"{pid}：开始采集")
            if msgs:
                self.overview.projects = list(self.projects.values())
            for m in msgs:
                log(m)
            return msgs

    def delete_project(self, pid: str, revision: str, who: str) -> str:
        """同 sync 互斥；已经摘下的线程也要等它退出，避免最后一轮重建目录。"""
        def check_collector() -> None:
            if pid in self.projects:
                raise ConfigError("项目采集正在停止，请稍后重试")
            if old := self.leaving.get(pid):
                with old.cond:
                    if old.alive:
                        raise ConfigError("项目最后一轮采集正在收尾，请稍后重试")

        with self.lock:
            msg = PJ.delete(pid, revision, who, check_collector)
            with self.overview.cond:
                self.overview.deleted |= {pid}
            AG.unregister_project(pid)
            self.held.discard(pid)
            self.leaving.pop(pid, None)
            self.bad.pop(pid, None)
        self.overview.wake.set()
        return msg


class Listener(_BoardHTTPServer):
    """公网入口（#160）：只绑 127.0.0.1，给隧道接；状态与内网入口共用（board）。路由表里只在内网入口的（平台操作）在这里回 404，
    会话 Cookie 加 Secure（它只经 HTTPS 反代用）。hosts：另认的 Host（[server] 的 public_hosts，#165：nginx 用 Host $host 传进来的，
    不带端口的按 443）；127.0.0.1、localhost 加这个端口照旧认（TX 上的看门狗经隧道直接探 /healthz）。"""
    entry = "public"
    secure = True
    dport = 443

    def __init__(self, addr: tuple[str, int], board: Server, hosts: list[str] | None = None) -> None:
        super().__init__(addr, Handler)
        self.board = board
        self.hosts = allowed_hosts(self.server_address[1], hosts, self.dport)


_GZIP_MAX_MEMBERS = 4


class _PayloadTooLarge(Exception):
    """请求体在流式解压过程中超过服务端字节上限（防 zip bomb）。"""


def _gunzip_limited(raw: bytes, limit: int) -> bytes:
    """流式安全解压 gzip 请求体：严格限制输出不超过 limit 字节（防 zip bomb），
    仅按块推进偏移（O(N) 零剩余切片拷贝，最多允许 4 个串联成员），损坏/截断/超成员数抛 ValueError。"""
    if not raw:
        raise ValueError("空的 gzip 请求体")
    out = bytearray()
    mv = memoryview(raw)
    total = len(mv)
    pos = 0
    chunk_in = 64 * 1024
    members = 0
    while pos < total:
        members += 1
        if members > _GZIP_MAX_MEMBERS:
            raise ValueError("gzip 串联成员过多")
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        while pos < total:
            end = min(total, pos + chunk_in)
            piece = mv[pos:end]
            rem = limit + 1 - len(out)
            if rem <= 0:
                raise _PayloadTooLarge()
            data = dec.decompress(piece, rem)
            out.extend(data)
            if len(out) > limit or dec.unconsumed_tail:
                raise _PayloadTooLarge()
            if dec.eof:
                # 精确回退到本成员结束后的下一个字节，不拷贝剩余切片
                pos = end - len(dec.unused_data)
                break
            pos = end
        if not dec.eof:
            tail = dec.flush()
            out.extend(tail)
            if len(out) > limit:
                raise _PayloadTooLarge()
            if not dec.eof:
                raise ValueError("gzip 数据不完整")
    return bytes(out)


def _queue_page(qs: dict[str, list[str]], default: int, maximum: int, *, clamp: bool = False, strict: bool = False) -> tuple[int, int]:
    """项目明细严格校验，两个池沿用原来的上下限处理。"""
    def number(name: str, fallback: int, minimum: int) -> int:
        values = qs.get(name)
        if values is None:
            return fallback
        if len(values) != 1 or (strict and not re.fullmatch(r"[0-9]+", values[0])):
            raise ValueError(f"{name} 参数不合法")
        if not values[0].strip():
            return fallback
        try:
            value = int(values[0])
        except ValueError:
            raise ValueError(f"{name} 必须为整数") from None
        if value < minimum and not clamp:
            raise ValueError(f"{name} 不能小于 {minimum}")
        return max(value, minimum)

    offset, limit = number("offset", 0, 0), number("limit", default, 1)
    if strict and limit > maximum:
        raise ValueError(f"limit 不能大于 {maximum}")
    return offset, min(limit, maximum)


def _project_jobs_query(qs: dict[str, list[str]]) -> dict:
    offset, limit = _queue_page(qs, 12, 200, strict=True)
    query: dict = {"offset": offset, "limit": limit}
    for name in ("lane", "group", "status", "q", "focus_lane", "focus_id", "rev"):
        if name in qs:
            if len(qs[name]) != 1:
                raise ValueError(f"{name} 参数不合法")
            query[name] = qs[name][0]
    if query.get("status") and query["status"] not in (*C.PROJECT_JOB_STATES, "active", "all"):
        raise ValueError("status 参数不合法")
    if ("focus_lane" in query or "focus_id" in query) and not (query.get("focus_lane") and query.get("focus_id")):
        raise ValueError("focus_lane 和 focus_id 须同时提供")
    return query


class Handler(BaseHTTPRequestHandler):
    server: Server | Listener
    server_version = "labmon"
    protocol_version = "HTTP/1.1"
    timeout = KEEP_ALIVE_TIMEOUT

    @property
    def board(self) -> Server:
        """看板的状态（项目、采集线程、组内服务器）：两个入口共用内网入口那一份。"""
        return self.server.board

    @property
    def _live_overview(self) -> Overview | None:
        """离线只读入口可只有落盘快照。"""
        overview = getattr(self.board, "overview", None)
        return overview if isinstance(overview, Overview) else None

    @property
    def entry(self) -> str:
        return self.server.entry

    def setup(self) -> None:
        """有 TLS 的入口（#165）：握手在这个处理线程里做、限时 HANDSHAKE_S（tls_wrap 不让 accept 握手：一个不说话的连接会挡住所有请求）。
        握手失败抛出去，Server.handle_error 不记；握手完成后 super().setup() 会设置 KEEP_ALIVE_TIMEOUT。"""
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(HANDSHAKE_S)
            self.request.do_handshake()
            self.request.settimeout(None)
        super().setup()

    def handle_one_request(self) -> None:
        """每轮 Keep-Alive 读新请求前恢复空闲超时（上一轮长轮询或采集可能放宽了超时，#518）。"""
        if self.timeout is not None:
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                pass
        super().handle_one_request()

    def log_message(self, fmt: str, *args: object) -> None:  # 只记出错的请求，带上回给页面的原因（请求行里没有口令与令牌：令牌只走 Authorization 头，登录走请求体）
        if len(args) >= 2 and str(args[1])[:1] in "45":
            log(f"{self.entry} {self.client_address[0]} {fmt % args}" + (f"：{self.why}" if getattr(self, "why", None) else ""))

    def _send(
        self,
        code: int,
        body: bytes | str,
        ctype: str = "text/html; charset=utf-8",
        extra: dict | None = None,
        *,
        cache: str = "no-store",
        etag: bool = False,
        gz_body: bytes | None = None,
        etag_val: str | None = None,
    ) -> None:
        if isinstance(body, str):
            body = body.encode()
        self.why = None
        if code >= 400 and ctype == "application/json":
            try:
                self.why = json.loads(body).get("error")
            except (ValueError, AttributeError):
                pass
        extra_out = dict(extra or {})
        existing = {k.lower() for k in extra_out}
        if self.board.shutdown_ev.is_set():
            self.close_connection = True
            if "connection" not in existing:
                extra_out["Connection"] = "close"
                existing.add("connection")
        # 写请求若在 _gate/_allow 提前拒绝且未读完请求体，关闭 Keep-Alive 连接防止未消费请求体错位为下个请求（#518）
        if self.command in ("POST", "PUT", "PATCH", "DELETE") and not getattr(self, "_got", False):
            cl = (self.headers.get("Content-Length") or "").strip() if self.headers else ""
            te = (self.headers.get("Transfer-Encoding") or "").strip() if self.headers else ""
            if te or (cl and cl != "0"):
                self.close_connection = True
                if "connection" not in existing:
                    extra_out["Connection"] = "close"
                    existing.add("connection")
        can_gz = code == 200 and "content-encoding" not in existing and _compressible(ctype) and (gz_body is not None or len(body) >= GZIP_MIN_BYTES)
        use_gz = can_gz and _accepts_gzip(self.headers.get("Accept-Encoding"))
        if can_gz or (etag and code == 200 and _compressible(ctype)):
            _add_vary(extra_out, "Accept-Encoding")
            existing.add("vary")
        not_modified = False
        if etag and code == 200:
            tag = etag_val or extra_out.get("ETag") or _make_etag(body, encoded="gzip" if use_gz else "")
            extra_out["ETag"] = tag
            existing.add("etag")
            if self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), tag):
                not_modified = True
        if not_modified:
            self.send_response(304)
        else:
            if use_gz:
                body = gz_body if gz_body is not None else gzip.compress(body, compresslevel=5)
                extra_out["Content-Encoding"] = "gzip"
                existing.add("content-encoding")
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")         # 工作台把项目页嵌在 iframe 里；别的网站不能嵌（点击劫持）
        if getattr(self, "_authed", False):
            ui_ver = self._page_version or C.ui_version()
            if ui_ver and UI_VERSION_HEADER.lower() not in existing:
                extra_out[UI_VERSION_HEADER] = ui_ver
            if self.headers.get(CLIENT_HEADER):
                running = DP.RUNNING.get("commit")
                if running:
                    if COMMIT_HEADER.lower() not in existing:
                        extra_out[COMMIT_HEADER] = running
                    if SKILL_CHANGED_HEADER.lower() not in existing:
                        if changed := DI.encode_skill_header(self._client_skill_changes(running)):
                            extra_out[SKILL_CHANGED_HEADER] = changed
        for k, v in extra_out.items():
            self.send_header(k, v)
        for c in self.cookies:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        if not not_modified and code != 204 and self.command != "HEAD":
            self.wfile.write(body)

    def _send_packed(
        self,
        packed: _Packed,
        ctype: str,
        *,
        cache: str = "private, no-cache",
        extra: dict | None = None,
        etag: bool = True,
    ) -> None:
        """发送预计算好的 (raw_or_none, gz_or_none, etag_raw, etag_gz)：
        命中 If-None-Match 零解压/零压缩/零哈希秒回 304；gzip 客户端 200 零解压直发 gz；非 gzip 客户端 200 按需解压（#518/#530）。"""
        _, gz, etag_raw, etag_gz = packed
        use_gz = gz is not None and _compressible(ctype) and _accepts_gzip(self.headers.get("Accept-Encoding"))
        tag = (etag_gz if (use_gz and etag_gz) else etag_raw) if etag else None
        if use_gz or (etag and self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), cast(str, tag))):
            raw_body = b""
        else:
            raw_body = _packed_raw(packed)
        return self._send(200, raw_body, ctype, extra=extra, cache=cache, etag=etag, gz_body=gz, etag_val=tag)

    _lang = "zh-CN"

    def _request_lang(self, pref: str = "auto") -> str:
        override = self.headers.get("X-Labmon-Lang")
        return override if override in i18n.SUPPORTED_LANGS else i18n.resolve_lang(pref, self._accept_lang())

    def _json(self, code: int, obj: object, *, cache: str = "no-store", etag: bool = False) -> None:
        if code != 200 or self.command in ("POST", "PUT", "PATCH", "DELETE"):
            obj = i18n.localize_response(code, obj, self._lang)
        pool_path = self.path.partition("?")[0]
        if pool_path.startswith("/api/maintenance/"):
            cache = "private, no-store"
        if pool_path.startswith("/api/colab/pools") and not pool_path.endswith("/provider/token"):
            obj = U.observation(obj)
        elif code >= 400 or (self.command == "GET" and not pool_path.startswith(("/api/agent/", "/api/colab/provider/"))) or pool_path.startswith(("/api/worker/", "/api/queue/")):
            cleaned = U.observation(obj)
            # 仅团队桌面客户端的 CLI 响应含换令牌所需的应用密钥，其他字段仍按观测规则清理。
            if code == 200 and pool_path == "/api/colab/drive-oauth-client" and isinstance(obj, dict) and "client_secret" in obj:
                cleaned = {**cast(dict, cleaned), "client_secret": obj["client_secret"]}
            obj = cleaned
        return self._send(code, json.dumps(obj, ensure_ascii=False, separators=(",", ":")), "application/json", cache=cache, etag=etag)

    def _gate(self) -> bool:
        """看板服务接受哪些请求（#158）；不接受时回了错、返回 False，请求不进路由。所有请求：
        - Host 只认 127.0.0.1、localhost 加这个入口的端口，与 [server] 里这个入口另认的（allowed_hosts，#165）：DNS 重绑定时浏览器带的是攻击者的域名，挡住它就读不到页面数据。
        POST 另要：
        - Content-Type 是 application/json：别的网站能用表单跨站 POST（text/plain 能拼出 JSON 请求体），而表单发不出 JSON 类型；
          网页用 fetch 带上这个类型跨站发，要先过预检（OPTIONS），本服务不答。页面上的写请求都经 common.js 的 postJSON。
        - 带了 Sec-Fetch-Site 的只认 same-origin 与 none（命令行不带）。不看 Origin：页面带 Referrer-Policy: no-referrer，同源 POST 的 Origin 是 null。
        登录、改口令也是 JSON POST，一样过这道。"""
        self._page_version = ""  # 仅当前响应绑定页面或静态资源版本
        self._lang = self._request_lang()
        self.cookies: list[str] = []         # 这次回话要带的 Set-Cookie（登录、退出、会话续期）
        self._b, self._got = None, False     # 请求体只读一遍（_body）：_own 核对象时先读，路由里再用同一份
        self._authed = False                 # 仅 _allow 鉴权与对象校验通过后置 True，防连接复用串态与未鉴权泄露提交号（#432）
        self._matched_route: Route | None = None   # 鉴权阶段命中的 Route，供分派复用同一次匹配结果（#897 7a）
        h = self.headers.get("Host") or ""
        if not host_ok(h, self.server.dport, self.server.hosts):
            ok = "、".join(sorted(_host_text(x, self.server.dport) for x in self.server.hosts))
            self._json(403, {"error": f"不认这个 Host：{h or '（没带）'}；看板只认 {ok}（另认的写在主机清单 [server] 的 lan_hosts、public_hosts）"})
            return False
        if self.command not in ("POST", "PUT", "PATCH", "DELETE"):
            return True
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "写请求要带 Content-Type: application/json（防别的网站用表单跨站提交）"})
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "none").lower()
        if site not in ("same-origin", "none"):
            self._json(403, {"error": f"不接受跨站请求（Sec-Fetch-Site: {site}）：只认看板自己页面上的操作与命令行"})
            return False
        return True

    def _send_denied(self, x: U.Denied, path: str, method: str) -> None:
        """统一输出鉴权/中途撤权拒绝响应（_allow 与 handler 异常出口共用，#968）。"""
        if x.code == 401 and method == "GET" and not path.endswith(".json") and not path.startswith(("/api/", "/assets/")):
            self._redirect(login_url(path))
        else:
            self._json(x.code, {"error": x.msg})

    # ---------- 鉴权（#160） ----------
    def _allow(self, path: str) -> U.Ident | AG.AgentIdent | AG.ProviderIdent | None | Literal[False]:
        """按路由表 ROUTES 鉴权：返回 Ident（登录了、有权限）、None（不要登录的路由）或 False（已回了错，请求不进路由）。
        只在内网入口的路由在公网入口上回 404（视同没注册）；没登录的页面 302 到登录页，别的回 401；没权限 403。"""
        m = "GET" if self.command == "HEAD" else self.command
        r = route_of(m, path)
        self._matched_route = r
        self.guard = _NO_GUARD                           # 这个请求的对象检查（_own 定）；同一连接上的上一个请求留下的不算
        if r.lan and self.entry != "lan":
            self._json(404, {"error": "这项操作要在内网入口做"})
            return False
        if r.scope == OPEN:
            return None
        if r.scope == AGENT:
            if self._standby(path):
                return False
            if path in ("/api/agent/sync", "/api/agent/ack") and self.command == "POST":
                limit = AG.SYNC_MAX_BYTES if path == "/api/agent/sync" else AG.ACK_MAX_BYTES
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    size = -1
                if size < 0 or size > limit:
                    self._json(400 if size < 0 else 413, {"error": f"Agent 请求体长度无效或超过 {limit // 1024} KiB 上限"})
                    return False
                enc = (self.headers.get("Content-Encoding") or "").strip().lower()
                if enc and enc not in ("gzip", "identity"):
                    self._json(415, {"error": f"不支持的 Content-Encoding：{enc}"})
                    return False
            try:
                return AG.auth(self.headers, sync_only=path == "/api/agent/sync")
            except U.Denied as x:
                self._json(x.code, {"error": x.msg})
                return False
        # 供给端仅可额外下载 wheel。普通用户仍按原 read 权限鉴权。
        provider_wheel = (self.command == "GET" and path == "/api/client/wheel"
                          and self.headers.get("Authorization", "").strip().partition(" ")[2].strip().startswith(AG.PROVIDER_TOKEN_PREFIX))
        if r.scope == PROVIDER or provider_wheel:
            if self._standby(path):
                return False
            if path in ("/api/colab/provider/heartbeat", "/api/colab/provider/ack", "/api/colab/provider/public") and self.command == "POST":
                limit = AG.PROVIDER_HEARTBEAT_MAX_BYTES if path.endswith("/heartbeat") else AG.PROVIDER_ACK_MAX_BYTES
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    size = -1
                if size < 0 or size > limit:
                    self._json(400 if size < 0 else 413, {"error": f"Colab 供给侧请求体长度无效或超过 {limit // 1024} KiB 上限"})
                    return False
            try:
                return AG.auth_provider(self.headers)
            except U.Denied as x:
                self._json(x.code, {"error": x.msg})
                return False
        try:
            who = U.check(self.headers, r.scope, admin=r.admin)
        except U.Denied as x:
            self._lang = self._request_lang(x.lang)
            self._send_denied(x, path, m)
            return False
        query = parse_qs(urlsplit(getattr(self, "path", path)).query) if m == "GET" else {}
        if m == "GET":
            scope = query.get("scope", ["default"])[0]
            if r.own == "path" or (r.own == "queue" and query.get("project")):
                scope = "all"
            who = U.read_viewer(who, scope)
        self._lang = who.lang = self._request_lang(who.lang)
        if r.ops and not U.can_ops(who, self.entry):
            self._json(403, {"error": "此账号尚未开启公网平台操作，请从内网入口设置"})
            return False
        if who.cookie:                                   # 会话续了期：重发 Cookie，浏览器里的过期时刻跟着往后挪
            self.cookies.append(self._cookie(who.cookie))
        # 备用的项目与主机权限可能落后于主看板，先让客户端切换入口。
        me_primary = (m == "GET" and path == "/api/me" and query.get("primary") == ["1"])
        needs_primary = (m in ("POST", "PUT", "PATCH", "DELETE") or (m == "GET" and CLI_READS.fullmatch(path)) or me_primary
                         or r.handler == "_get_collect_status" or r.own == "maintenance")
        if needs_primary and self._standby(path):
            return False
        minimum = self.board.min_client_commit
        commit = self.headers.get(CLIENT_HEADER, "")
        recovery = path in ("/api/client/wheel", "/api/me", "/api/users", "/api/reports", "/api/report/fixed", "/collect", "/collect/status.json", "/api/worker/start") or path.startswith("/api/admin/")
        # 只拦确认低于最低版本的；比不出先后的（比看板新、分支上跑、冷备回退后：unknown）放行，账号详情与 wait 只提示（#17）
        if minimum and who.via == "token" and commit and not recovery:
            if DI.client_status(commit, DP.RUNNING["commit"], minimum) == "below_minimum":
                self._json(CL.CLIENT_OUTDATED, {"error": f"客户端低于最低版本 {minimum[:7]}：跑 labmon update",
                                               "reason": CL.CLIENT_OUTDATED_REASON, "minimum": minimum, "commit": DP.RUNNING["commit"]})
                return False
        if path == "/api/report":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > 160 * 1024:
                self._json(400 if size < 0 else 413, {"error": "报告请求体长度无效或太大"})
                return False
        if path in ("/api/ephemeral/push", "/api/ephemeral/register"):
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.PUSH_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "临时主机上报请求体长度无效或超过 128 KiB 上限"})
                return False
        if path == "/api/ephemeral/colab" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.COLAB_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "个人 Colab 状态请求体长度无效或超过 8 KiB 上限"})
                return False
        if path == "/api/ephemeral/cleanup" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.CLEANUP_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "临时主机清理请求体长度无效或超过 8 KiB 上限"})
                return False
        if path == "/api/account/avatar" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > AVATAR_BODY_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": f"头像上传请求体长度无效或超过 {AVATAR_BODY_MAX_BYTES // 1024} KiB 上限"})
                return False
        if path in ("/api/queue/add", "/api/queue/rm", "/api/queue/move", "/api/queue/par", "/api/queue/new", "/api/queue/kill", "/api/queue/retry") and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > QCTL.QUEUE_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "队列操作请求体长度无效或超过 256 KiB 上限"})
                return False
        try:
            ok = self._own(r, path, who)
        except U.Denied as x:
            self._json(x.code, {"error": x.msg})
            return False
        if ok:
            self._authed = True
        return who if ok else False

    def _own(self, r: Route, path: str, who: U.Ident) -> bool:
        """对象级鉴权单源表驱动分派（#167、#19、#897 7c）：按路由表的 own 列查 OWN_HANDLERS 分派至对应 _own_* 方法。
        不行抛 users.Denied(403)；请求体不是 JSON 对象时已回 400、返回 False。有策略的路由对所有角色执行。无策略的写路由只允许管理员进入业务检查。
        项目的主人、登记新项目的名额（need_room）、暂停是不是本人所下（need_pause）当场核一次，同一份记成 self.guard(主机)，
        要在锁里再核的业务函数（推配置、改配置、归档、恢复的 check_owner，调度卡与命令行的暂停）都调它，不各自另写。"""
        if r.own is None:
            if who.role == "admin" or r.method == "GET":
                return True
            raise U.Denied(403, "这件事只有管理员能做：普通用户只能动自己的项目、用开给自己的主机")
        fn = OWN_HANDLERS.get(r.own)
        if fn is None:
            raise U.Denied(403, "这件事只有管理员能做：普通用户只能动自己的项目、用开给自己的主机")
        return getattr(self, fn)(r, path, who)

    def _own_self(self, r: Route, path: str, who: U.Ident) -> bool:
        return True

    def _own_ext_host(self, r: Route, path: str, who: U.Ident) -> bool:
        # 外部主机双入口（#114/#479）：管理员走 can_ops，且与普通用户一样经 need_external_host 拦截他人私有机
        if who.role == "admin" and not U.can_ops(who, self.entry):
            raise U.Denied(403, "管理员操作外部主机需在内网入口或开启公网平台操作（命令行需 admin 令牌）")
        # 新增路由没有捕获组，其余外部主机路由的第一组均为主机 id。
        m = r.path.fullmatch(path)
        if m and m.lastindex:
            U.need_external_host(who, unquote(m[1]))
        return True

    def _own_worker_ctrl(self, r: Route, path: str, who: U.Ident) -> bool:
        # worker start/stop/limit 双路径鉴权（#483/#481）：个人主机严格仅机主本人可管（被共享管理员一律 403）
        sub = path.rsplit("/", 1)[-1]
        body = self._body()
        if body is None:
            return False
        hid = _str_field(body, "host").strip()
        if who.role == "admin":
            if sub == "start":
                if self.entry != "lan":
                    raise U.Denied(404, "这项操作要在内网入口做")
                if "deploy" not in who.scopes:
                    raise U.Denied(403, "这个令牌没有「部署」或「管理员」权限：请在内网入口使用管理员令牌（labmon login --admin）")
            elif "admin" not in who.scopes:
                raise U.Denied(403, "这个令牌没有「管理员」权限：请使用管理员令牌（labmon login --admin）")
            if hid:
                U.need_host_manage(who, hid)
            return True
        if sub in ("stop", "limit") and hid:
            eph = EP.active_agent_host(hid)
            if eph is not None and U.can_manage_host(who, eph):
                return True
        U.need_external_host(who, hid)
        return True

    def _own_drain(self, r: Route, path: str, who: U.Ident) -> bool:
        # drain/undrain 双路径鉴权（#739）：管理员要求 admin 作用域+need_host_manage，普通用户仅限本人项目的活跃临时 Agent 主机
        body = self._body()
        if body is None:
            return False
        hid = _str_field(body, "target").strip()
        if who.role == "admin":
            if "admin" not in who.scopes:
                raise U.Denied(403, "这个令牌没有「管理员」权限：请使用管理员令牌（labmon login --admin）")
            if hid:
                U.need_host_manage(who, hid)
            return True
        eph = EP.active_agent_host(hid) if hid else None
        if eph is not None and U.can_manage_host(who, eph):
            return True
        raise U.Denied(403, "这件事只有管理员能做（普通用户仅可 drain 本人项目的临时 Agent 主机）")

    def _own_fleet_manage(self, r: Route, path: str, who: U.Ident) -> bool:
        # 组员服务器切换接入调度 / 仅监控（#224）：仅持有人本人，管理员另核平台操作许可
        if who.role == "admin":
            if not U.can_ops(who, self.entry):
                raise U.Denied(403, "管理员切换本人服务器接入需在内网入口或开启公网平台操作（命令行需 admin 令牌）")
        body = self._body()
        if body is None:
            return False
        # 仅监控时主机已退出调度清单，两种状态都按 fleet 持有人核对。
        U.need_holder(who, _str_field(body, "id"))
        return True

    def _own_ephemeral_stop(self, r: Route, path: str, who: U.Ident) -> bool:
        # 临时主机单向远程停止（#288、#444）：管理员或该实例所属项目的主人；不存在或非本人统一 403 防枚举
        m = EPHEMERAL_STOP_PATH.fullmatch(path)
        hid = unquote(m[1]) if m else ""
        eph = EP.active_agent_host(hid)
        if eph is not None:
            if not U.can_manage_host(who, eph):
                raise U.Denied(403, "只能停止自己项目的临时主机")
            return True
        pid = EP.owner_project(hid)
        if pid is None and who.role == "admin":
            return True
        if pid is None or not U.can_write_project(who, pid):
            raise U.Denied(403, "只能停止自己项目的临时主机")
        return True

    def _own_ephemeral_cleanup(self, r: Route, path: str, who: U.Ident) -> bool:
        # 清理已结束临时主机记录（#366）：管理员或所属项目主人
        body = self._body()
        if body is None:
            return False
        hid = body.get("host_id")
        if isinstance(hid, str) and hid.strip():
            pid = EP.owner_project(hid.strip())
            if pid is not None:
                U.need_project(who, pid)
        proj = body.get("project")
        if isinstance(proj, str) and proj.strip():
            U.need_project(who, proj.strip())
        return True

    def _own_path(self, r: Route, path: str, who: U.Ident) -> bool:
        if r.method == "GET" and who.role == "admin":
            return True
        m = PATH_PID.fullmatch(path)
        pid, new = unquote(m[1]) if m else "", r.own == "new"

        # 只读路径先核登记，避免把不存在的项目误报为他人所有，也不放行尚未摘下的旧页面。
        if r.method == "GET" and not new and PJ.ID_RE.fullmatch(pid):
            try:
                PJ.require(pid)
            except PJ.Refused as x:
                if r.handler == "_get_project_page":
                    self._get_not_found(path)
                elif r.handler == "_get_collect_status":
                    self._json(x.code, {**_Collector.removed(), "error": x.msg})
                else:
                    self._json(x.code, {"error": x.msg})
                return False

        def guard(host: str | None = None) -> None:
            if r.method == "GET":
                return U.need_project_read(who, pid, new_ok=new)
            U.need_project(who, pid, new_ok=new)
            if new and r.method == "PUT":                # 第一次推就登记（#161）：名下项目的名额（#18）
                U.need_room(who, pid)
        self._guard(guard)
        return True

    def _own_fleet_srv(self, r: Route, path: str, who: U.Ident) -> bool:
        # 本人持有服务器的曲线（#211）：非本人持有或不存在一律 403（防 ID 枚举）
        if who.role == "admin":
            return True
        sid = unquote(path[len("/fleet/"):-len(".json")])
        try:
            cfg = F.conf()
            U.need_holder(who, sid, cfg)
            if not FV.known(sid, cfg):
                raise U.Denied(403, "只有持有人本人和管理员能看这台服务器的曲线")
        except (U.Denied, ConfigError):
            raise U.Denied(403, "只有持有人本人和管理员能看这台服务器的曲线")
        return True

    def _own_colab_pool(self, r: Route, path: str, who: U.Ident) -> bool:
        m = (
            COLAB_POOL_LEDGER_PATH.fullmatch(path)
            or COLAB_POOL_SERIES_PATH.fullmatch(path)
            or COLAB_POOL_TIMELINE_PATH.fullmatch(path)
            or COLAB_POOL_QUEUE_PATH.fullmatch(path)
            or COLAB_POOL_HOST_PATH.fullmatch(path)
            or COLAB_POOL_PUBLIC_PATH.fullmatch(path)
            or COLAB_POOL_ADOPT_PATH.fullmatch(path)
            or COLAB_POOL_PATH.fullmatch(path)
        )
        if not m:
            raise U.Denied(403, CLP._DENIED_MSG)
        try:
            if r.method == "GET":
                CLP.need_pool_read(unquote(m[1]), who)
            elif COLAB_POOL_ADOPT_PATH.fullmatch(path):
                CLP.need_pool_owner(unquote(m[1]), who)
            else:
                CLP.need_pool_member(unquote(m[1]), who)
        except CLP.ColabPoolError as e:
            raise U.Denied(e.code, e.msg) from e
        return True

    def _own_colab_pool_owner(self, r: Route, path: str, who: U.Ident) -> bool:
        m = (
            COLAB_POOL_CONFIG_PATH.fullmatch(path)
            or COLAB_POOL_POLICY_PATH.fullmatch(path)
            or COLAB_POOL_DRIVE_PATH.fullmatch(path)
            or COLAB_POOL_MEMBER_ADMIN.fullmatch(path)
            or COLAB_POOL_MEMBER_ADD_PATH.fullmatch(path)
            or COLAB_POOL_MEMBER_RM_PATH.fullmatch(path)
            or COLAB_POOL_PROVIDER_TOKEN_PATH.fullmatch(path)
            or COLAB_POOL_GRAB_PATH.fullmatch(path)
            or COLAB_POOL_RELEASE_CARD_PATH.fullmatch(path)
            or COLAB_POOL_MANUAL_STOP_PATH.fullmatch(path)
            or COLAB_POOL_SYNC_PATH.fullmatch(path)
        )
        if not m:
            raise U.Denied(403, CLP._DENIED_MSG)
        try:
            check = CLP.need_card_release if COLAB_POOL_RELEASE_CARD_PATH.fullmatch(path) else CLP.need_pool_owner
            check(unquote(m[1]), who)
        except CLP.ColabPoolError as e:
            raise U.Denied(e.code, e.msg) from e
        return True

    def _own_maintenance(self, r: Route, path: str, who: U.Ident) -> bool:
        if urlsplit(self.path).query:
            raise U.Denied(400, "运维代操作不接受查询参数")
        def check(host: str | None = None) -> None:
            U.recheck(who, "admin", admin=True)
        self._guard(check)
        return True

    def _get_maintenance_status(self, who: U.Ident, path: str) -> None:
        self._json(200, MA.status(who, path.rsplit("/", 1)[1]))

    def _api_maintenance_preview(self, act: str, body: dict, who: U.Ident) -> None:
        self._json(200, MA.preview(who, body))

    def _api_maintenance_retry(self, act: str, body: dict, who: U.Ident) -> None:
        def wake(pid: str) -> None:
            if p := self.board.projects.get(pid):
                p.wake.set()
            self.board.overview.wake.set()
        self._json(*MA.execute(who, body, wake))

    def _own_queue(self, r: Route, path: str, who: U.Ident) -> bool:
        query = urlsplit(getattr(self, "path", None) or path).query
        path = path.partition("?")[0]
        fields = parse_qs(query, keep_blank_values=True).keys()
        # 指定项目只读排障不会赋予成员资格，也不改变任何写入检查。
        def _need_target_host(hid: str, *, allow_orphan_running: bool = False, allow_orphan_reg: bool = False,
                              root: str | None = None, jobs: str | None = None, release: bool = False) -> None:
            if not hid:
                return
            if r.method != "GET" and who.role == "admin" and hid != DOMAIN and not release:
                U.need_host_manage(who, hid)
            if hid == DOMAIN:
                U.need_host(who, hid)
                return
            if CLP.is_colab_pool_entry(hid):
                try:
                    cp_pool, _cp_jobs = CLP.split_colab_target(hid)
                    check = CLP.need_card_release if release else CLP.need_pool_member
                    check(cp_pool, who)
                except CLP.ColabPoolError as e:
                    raise U.Denied(e.code, e.msg) from e
                return
            if is_entry(hid):
                try:
                    pt = QCTL.resolve_pool_target(
                        who, pid, hid, allow_orphan_running=allow_orphan_running,
                        allow_orphan_reg=allow_orphan_reg, root=root, jobs=jobs,
                    )
                except QCTL.QueueError as e:
                    raise U.Denied(e.code, e.msg) from e
                if not pt["orphan"]:
                    U.need_host(who, pt["host_id"])
            else:
                U.need_host(who, hid)
        body = self._body() if r.method == "POST" else None
        hid = _str_field(body or {}, "host").strip()
        colab_kill = path == "/api/queue/kill" and CLP.is_colab_pool_entry(hid)
        if colab_kill:
            _need_target_host(hid, release=(body or {}).get("release") is True)
        if MA.RESERVED.intersection(fields) or MA.RESERVED.intersection(body or {}):
            raise U.Denied(400, "普通队列接口不接受运维代操作字段")
        if r.method == "GET":
            qs = {k: v[0] for k, v in parse_qs(query).items()}
            pid = (qs.get("project") or "").strip()
            if not pid:
                raise U.Denied(400, "缺少 project 参数")
            U.need_project_read(who, pid)
            if U.full_view(who):
                return True
            _need_target_host(
                (qs.get("host") or "").strip(),
                allow_orphan_reg=path in ("/api/queue/ls", "/api/queue/log"),
                root=(qs.get("root") or "").strip() or None,
                jobs=(qs.get("jobs") or "").strip() or None,
            )
            return True
        if body is None:
            return False
        pid = _str_field(body, "project").strip()
        if not pid:
            raise U.Denied(400, "缺少 project 参数")
        U.need_project(who, pid)
        if "per_host" in body and path not in ("/api/queue/new", "/api/queue/par"):
            raise U.Denied(400, "--per-host 只用于 queue new 或 queue par")
        if "auto_expand" in body:
            raise U.Denied(400, "auto_expand 由登记入口决定")
        if "pools" in body and (path != "/api/queue/new" or body["pools"] is None):
            raise U.Denied(400, "--pools 仅用于 queue new domain 或 worker add domain")
        if path == "/api/queue/new" and is_pool_id(_str_field(body, "host").strip()):
            # 业务入口按项目主人和操作人共同鉴权，不能提前按单池解析。
            return True
        if path == "/api/queue/move":
            _need_target_host(
                _str_field(body, "from_host").strip(),
                allow_orphan_reg=True,
                root=_str_field(body, "from_root").strip() or None,
                jobs=_str_field(body, "from_jobs").strip() or None,
            )
            _need_target_host(_str_field(body, "to_host").strip())
        elif not colab_kill:
            _need_target_host(
                hid, allow_orphan_running=(path == "/api/queue/kill"),
                allow_orphan_reg=(path == "/api/queue/rm"),
                root=_str_field(body, "root").strip() or None,
                jobs=_str_field(body, "jobs").strip() or None,
            )
        return True

    def _own_report(self, r: Route, path: str, who: U.Ident) -> bool:
        if who.role == "admin":
            return True
        body = self._body()
        if body is None:
            return False
        pid = _report_text(body, "project", "项目", 128)
        hid = _report_text(body, "host", "主机", 128)
        if pid:
            U.need_project(who, pid)
        if hid:
            if CLP.is_colab_pool_entry(hid):
                try:
                    cp_pool, _cp_jobs = CLP.split_colab_target(hid)
                except CLP.ColabPoolError as e:
                    raise U.Denied(e.code, e.msg) from e
                if not CLP.is_member(cp_pool, who):
                    raise U.Denied(403, "只能报告你可见的主机")
            elif is_entry(hid):
                try:
                    p = resolve_pool(hid, who=who)
                except ConfigError as e:
                    raise U.Denied(400, str(e)) from e
                if p is None:
                    raise U.Denied(403, "只能报告你可见的主机")
            elif hid not in U.access(who).hosts:
                raise U.Denied(403, "只能报告你可见的主机")
        return True

    def _own_body(self, r: Route, path: str, who: U.Ident) -> bool:
        # 调度卡、项目「管理」：暂停与恢复另核是不是本人所下（项目级的，#16）
        body = self._body()
        if body is None:
            return False
        pid, pause = _str_field(body, "project").strip(), path in ("/sched/pause", "/sched/resume")

        def guard(host: str | None = None) -> None:
            if path in ("/project/owner", "/project/delete"):
                if not U.can_manage_project_lifecycle(who, pid, path.split("/")[-1]):
                    raise U.Denied(403, "仅管理员能更改归属或清理已归档项目")
                return
            U.need_project(who, pid)
            if pause:
                U.need_pause(who, pid)
        self._guard(guard)
        return True

    def _own_init(self, r: Route, path: str, who: U.Ident) -> bool:
        body = self._body()
        if body is None:
            return False
        hid = _str_field(body, "host")
        if who.role == "admin":
            if hid:
                U.need_host_manage(who, hid)
            return True
        if is_entry(hid):
            try:
                p = resolve_pool(hid, who=who)
            except ConfigError as e:
                raise U.Denied(400, str(e)) from e
            U.need_host(who, p["host_id"] if p else hid)
        else:
            U.need_host(who, hid)
        return True

    def _own_wait(self, r: Route, path: str, who: U.Ident) -> bool:
        # 等的任务（项目/任务）也只许本人自己项目的
        body = self._body()
        if body is None:
            return False
        pid = _str_field(body, "project")
        U.need_project(who, pid)
        for j in _strings(body, "jobs"):
            U.need_project(who, WT.job_key(j, pid)[0])
        return True

    def _own_override(self, r: Route, path: str, who: U.Ident) -> bool:
        # 暂停与优先（#16、#27、#535、#902）：项目归这人所有，--host 只许用有权主机（pause/resume 支持退池与孤儿池收尾展开）；暂停与恢复另核是否由这人所下（users.need_pause）
        body = self._body()
        if body is None:
            return False
        verb = path.rsplit("/", 1)[-1]
        pid, pause, hosts = _str_field(body, "target"), verb in ("pause", "resume"), _strings(body, "hosts")
        U.need_project(who, pid)
        draining_hosts: set[str] = set()
        if hosts:
            try:
                hosts, draining_hosts, _ = QCTL.expand_override_hosts(who, pid, hosts, verb=verb)
            except QCTL.QueueError as e:
                raise U.Denied(e.code, e.msg) from e
        for h in hosts:
            if h not in draining_hosts:
                U.need_host(who, h, write=True)

        def guard(host: str | None = None) -> None:
            U.need_project(who, pid)
            if pause:
                U.need_pause(who, pid, host)
        self._guard(guard, hosts)
        return True

    def _own_worker(self, r: Route, path: str, who: U.Ident) -> bool:
        body = self._body()
        if body is None:
            return False
        sub = path.rsplit("/", 1)[-1]
        # _worker_args 已保证 add、rm、fit --list 恰有 ROOT、JOBS 两个位置参数。
        args = _worker_args(sub, body)
        hid = _str_field(body, "host")
        if sub == "add" and is_pool_id(hid):
            U.need_project(who, _str_field(body, "project"))
            # 选盘后再按实际盘核对清单，纯池成员不要求个人主机。
            return True
        p, rm_checked = None, False
        if who.role == "admin" and sub in ("add", "rm", "clean", "reset-hist") and hid and hid != "all":
            U.need_host_manage(who, hid)
        if sub == "reset-hist" and hid == "all":
            pass
        elif hid == DOMAIN:                             # 域（#671 B4）不是主机：add 核项目与清单，rm 核这条域登记归本人项目（下面）
            pass
        elif is_entry(hid):
            res_err = None
            try:
                p = resolve_pool(hid, who=who)
            except ConfigError as e:
                res_err = e
            if sub == "rm" and p is None and len(args) == 2:
                # 命名池已被强制删除时，允许普通用户经 need_reg 撤回自己项目在该池的残留登记
                target_h = PO.locate(*cast(tuple[str, str], args), pid=pool_id_of(hid))
                if PO.reg_home(target_h, *cast(tuple[str, str], args)) or not is_pool_id(target_h):
                    body["project"] = U.need_reg(who, target_h, *cast(tuple[str, str], args))
                    rm_checked = True
                elif res_err is not None:
                    raise U.Denied(400, str(res_err)) from res_err
                else:
                    U.need_host(who, hid)
            else:
                if res_err is not None:
                    raise U.Denied(400, str(res_err)) from res_err
                U.need_host(who, p["host_id"] if p else hid)
        else:
            U.need_host(who, hid)
        if sub == "add":
            pid_a = _str_field(body, "project")
            U.need_project(who, pid_a)
            if "pools" not in body:
                U.need_list(who, *cast(tuple[str, str], args), pid_a, host=hid)
        elif sub == "rm":                              # 共有池（#24、#212）：按清单此刻登记在哪核（池的共享队列或池入口；api.worker 同经 pool.locate）
            if not rm_checked:
                target_h = PO.locate(*cast(tuple[str, str], args), pid=p["id"] if p else None) if (is_pool_id(hid) and len(args) == 2) else hid
                pid_rm = _str_field(body, "project").strip() if hid == DOMAIN else None
                body["project"] = U.need_reg(who, target_h, *cast(tuple[str, str], args), pid=pid_rm)
        elif sub == "clean":
            pid_c = _str_field(body, "project").strip()
            if not pid_c and who.role == "admin":
                return True
            if not pid_c:
                raise U.Denied(403, "普通用户运行 worker clean 必须通过 --project 指定自己的项目")
            U.need_project(who, pid_c)
        elif sub == "fit":
            if who.role == "admin" and not body.get("project") and not body.get("list"):
                return True
            pid_f = _str_field(body, "project").strip()
            if not pid_f:
                raise U.Denied(403, "普通用户运行 worker fit 必须通过 --project 指定自己的项目")
            U.need_project(who, pid_f)
            if body.get("list") and hid != DOMAIN:         # fit --list 读这条清单：别的项目名下的清单不给看
                U.need_list(who, *cast(tuple[str, str], args), pid_f, host=hid)
        elif sub == "reset-hist":
            U.need_project(who, _str_field(body, "project"))
        elif body.get("project"):
            U.need_project(who, _str_field(body, "project"))
        return True

    def _own_reg(self, r: Route, path: str, who: U.Ident) -> bool:
        # 页面上搬、移除登记：逐条核
        body = self._body()
        if body is None:
            return False
        snap = snapshot()
        items = _reg_items(body, move=path.endswith("/move"))
        if path.endswith("/move"):
            to_h = _str_field(body, "to")
            if is_entry(to_h):
                try:
                    p = resolve_pool(to_h, who=who)
                except ConfigError as e:
                    raise U.Denied(400, str(e)) from e
                U.need_host(who, p["host_id"] if p else to_h, write=True)
            else:
                U.need_host(who, to_h, write=True)
            for it in items:
                pid, root, jobs, host = (it[k] for k in ("project", "root", "jobs", "host"))
                U.need_project(who, pid)
                U.need_host(who, host, write=True)
                U.need_list(who, root, jobs, pid, snap, host=to_h)
                U.need_reg(who, host, root, jobs, pid, snap)
        else:
            pid_r, hid_r = _str_field(body, "project"), _str_field(body, "host")
            U.need_project(who, pid_r)
            U.need_host(who, hid_r, write=True)
            for it in items:
                U.need_reg(who, hid_r, it["root"], it["jobs"], pid_r, snap)
            body["home"] = None   # 代办目录由这台主机的现行清单决定（域按项目的域盘，reg_rm 里定）
        return True

    def _guard(self, fn: _Guard, hosts: Iterable[str] = ()) -> None:
        """_own 定下的对象检查：当场核一次（给了 hosts 就逐台核，否则按项目级核），记成 self.guard 交给要在锁里再核的业务函数。"""
        for h in hosts or (None,):
            fn(h)
        self.guard = fn

    def _cookie(self, raw: str | None) -> str:
        """会话 Cookie：HttpOnly、SameSite=Strict；经 HTTPS 的入口另加 Secure：公网入口（只经 HTTPS 反代用）、配了证书的内网入口（#165）。
        没 TLS 的内网入口不加：Safari 不在 http://127.0.0.1 上存带 Secure 的 Cookie，加了就登录不上。Path 写 /：反代加了前缀时由 nginx 的
        proxy_cookie_path 改成前缀（服务不用知道前缀）。raw 为 None 是清掉。"""
        return (f"{U.COOKIE}={raw or ''}; Path=/; Max-Age={U.SESSION_S if raw else 0}; HttpOnly; SameSite=Strict"
                + ("; Secure" if self.server.secure else ""))

    def _body(self) -> dict | None:
        """POST 的 JSON 请求体；不是 JSON 对象时回 400、返回 None。只读一遍（_own 先读了的，路由里拿同一份）。"""
        if self._got:
            return self._b
        self._got = True
        length = self.headers.get("Content-Length", "0")
        try:
            n = int(length) if re.fullmatch(r"[0-9]+", length) else -1
        except ValueError:
            n = -1
        if n < 0:
            self._json(400, {"error": "Content-Length 要是非负整数"})
            return None
        path = urlsplit(self.path).path
        enc = (self.headers.get("Content-Encoding") or "").strip().lower()
        if path.startswith("/api/maintenance/") and n > MA.MAX_BYTES:
            self._json(413, {"error": "运维代操作请求体不能超过 8 KiB"})
            return None
        hook = LK.unique_reply_fields if path == "/api/agent/ack" or path.startswith(("/api/maintenance/", "/api/queue/")) else None
        if path in ("/api/agent/sync", "/api/agent/ack") and enc == "gzip":
            limit = AG.SYNC_MAX_BYTES if path == "/api/agent/sync" else AG.ACK_MAX_BYTES
            if n > limit:
                self._json(413, {"error": f"Agent 请求体长度超过 {limit // 1024} KiB 上限"})
                return None
            raw = self.rfile.read(n) if n else b""
            if len(raw) != n:
                self._json(400, {"error": "请求体未读取完整"})
                return None
            try:
                raw = _gunzip_limited(raw, limit)
            except _PayloadTooLarge:
                self._json(413, {"error": f"Agent 请求体解压后超过 {limit // 1024} KiB 上限"})
                return None
            except (zlib.error, ValueError, EOFError):
                self._json(400, {"error": "gzip 请求体损坏或格式无效"})
                return None
            try:
                body = json.loads(raw, object_pairs_hook=hook)
            except (ValueError, OverflowError, RecursionError):
                body = None
        else:
            try:
                raw = self.rfile.read(n) if n else b"{}"
                body = json.loads(raw, object_pairs_hook=hook) if not n or len(raw) == n else None
            except (ValueError, OverflowError, RecursionError):
                body = None
        if not isinstance(body, dict):
            self._json(400, {"error": "请求体不是 JSON 对象"})
            return None
        self._b = body
        return body

    def _redirect(self, to: str) -> None:
        self._send(302, "", extra={"Location": to})

    def _route(self) -> tuple[str, Project | None, str]:
        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if parts[:1] == ["p"] and len(parts) >= 2:
            return path, self.board.projects.get(parts[1]), "/".join(parts[2:])
        return path, None, ""

    def _client_tokens(self, tokens: list[dict]) -> None:
        now = time.time()
        for token in tokens:
            seen = token.get("client_seen")
            token["client_status"] = ("inactive" if seen and now - seen > U.CLIENT_RECENT_S else
                                      DI.client_status(token.get("client_commit"), DP.RUNNING["commit"], self.board.min_client_commit))

    def _client_skill_changes(self, running: str | None) -> list[str]:
        cli = self.headers.get(CLIENT_HEADER)
        if not cli or not running or cli == running:
            return []
        st = DI.client_status(cli, running, self.board.min_client_commit)
        return DI.skill_diff_commits(cli, running) if st in ("outdated", "below_minimum") else []

    def _board_urls_info(self) -> dict:
        """读取当前看板双入口与 CA 状态（复用唯一 serve.board_urls，配置异常时安全降级）。"""
        try:
            return board_urls(server_conf(), lan_secure=self.board.secure)
        except ConfigError:
            return {"lan": None, "public": None, "public_exact": False, "has_ca": False}

    def _accept_lang(self) -> str:
        """读取请求 Accept-Language；兼容直接构造 Handler.__new__ 的单测。"""
        hdrs = getattr(self, "headers", None)
        return hdrs.get("Accept-Language", "") if hdrs is not None else ""

    def _me(self, who: U.Ident) -> dict:
        """GET /api/me 与页面上的 ME：users.me 加上在跑的代码是哪个提交、何时启动（deploy.RUNNING；部署脚本等它换成新提交，#164）。"""
        out = U.me(who, self.entry, self._accept_lang()) | {"commit": DP.RUNNING["commit"], "started": DP.RUNNING["started"]}
        if changes := self._client_skill_changes(DP.RUNNING["commit"]):
            out["skill_changes"] = changes
        person, perr = U.person_of(who.name)
        out["fleet_person"] = person                   # 本人绑定的组内人员名（#19、#211）；错误详情含冲突账号名，仅给管理员
        if out["admin"]:
            out["fleet_person_error"] = perr
        if out["account"]:                             # 浏览器会话（「我的账号」）：自己的推送（只有打码的目标，#167）
            self._client_tokens(out["tokens"])
            out["push"] = S.push_view(who.name, admin=out["admin"], lang=who.lang)
            out["push_configured"] = bool(out["push"].get("set"))
        else:                                          # 非浏览器会话仅透出只读布尔值，绝不暴露推送密钥或地址（#1213）
            out["push_configured"] = bool(S.push_view(who.name).get("set"))
        out["colab"] = EP.get_colab(who.name)          # 个人 Colab 额度状态（#281，仅本人可见）
        out["ephemeral_urls"] = list(self.board.ephemeral_urls)   # 可选海外推模式边缘入口（#435，不含凭据）
        b_urls = self._board_urls_info()
        out["has_ca"] = b_urls["has_ca"]                          # 是否配置了内网自签 CA 公钥（#477，不含路径）
        out["board_urls"] = {"lan": b_urls["lan"], "public": b_urls["public"], "public_exact": b_urls["public_exact"]}   # 内网/公网双入口根地址（#822、#852，不含凭据）
        return out

    def _me_packed(self, who: U.Ident) -> tuple[str, tuple]:
        """序列化当前请求的 ME 对象并生成精确缓存签名（覆盖账号、角色、内公网入口与全部 ME 字段，#524）。"""
        me_json = json.dumps(self._me(who), ensure_ascii=False)
        me_sig = (who.name, who.role, self.entry, hashlib.sha256(me_json.encode("utf-8")).hexdigest())
        return me_json, me_sig

    def _send_page(self, packed: _Packed) -> None:
        bust = self._is_ui_bust()
        return self._send_packed(packed, "text/html; charset=utf-8", cache="no-store" if bust else "private, no-cache",
                                 etag=not bust, extra={"Vary": "Cookie, Accept-Language, X-Labmon-Lang"})

    def _is_ui_bust(self) -> bool:
        """前端版本更新强制刷新（#823）：带 _ui 查询参数时强制 200 + no-store，跳过 304 与代理/浏览器缓存。"""
        q = urlsplit(self.path).query
        return bool(q) and "_ui" in parse_qs(q, keep_blank_values=True)

    def _waiting_page(self, who: U.Ident) -> None:
        """快照暂不可用时只发送当前账号信息和自动重试提示。"""
        html = ("<meta charset=utf-8><meta http-equiv=refresh content=5>"
                "<script>let ME = /*__ME__*/null;</script><p>快照暂不可用，稍候自动刷新。")
        return self._send(503, C.fill(html, "ME", self._me(who)))

    def _login_page(self) -> None:
        """登录页：已登录的直接回 next；还没有任何账号时页面上写怎么在本机建第一个管理员。"""
        nxt = safe_next(parse_qs(urlsplit(self.path).query).get("next", [""])[0])
        try:
            U.ident(self.headers)
            return self._redirect("./" + nxt)
        except U.Denied:
            pass
        return self._send(200, C.render_page("login.html", {"empty": not U.any_user(), "entry": self.entry, "entry_name": U.ENTRIES[self.entry], "next": nxt,
                                                            "resolved_lang": i18n.resolve_lang(accept_language=self._accept_lang()),
                                                            "pw_min": U.PW_MIN, "lock_min": U.LOCK_S // 60, "fails": U.FAIL_MAX}))

    # ---------- 请求 ----------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        r = self._matched_route
        if r is not None and r.handler:
            try:
                return getattr(self, r.handler)(who, path)
            except U.Denied as x:
                return self._send_denied(x, path, "GET")
        return self._get_not_found(path)

    def _get_not_found(self, path: str) -> None:
        return self._send(404, f"<meta charset=utf-8><p>没有这个项目。<a href='{root_rel(path)}'>返回</a>")

    def _get_login(self, who: U.Ident | None, path: str) -> None:
        return self._login_page()

    def _get_favicon(self, who: U.Ident | None, path: str) -> None:
        # 页面自带图标；浏览器照样来要，回个空的，不进日志
        return self._send(204, b"", "image/x-icon")

    def _get_manifest(self, who: U.Ident | None, path: str) -> None:
        return self._send(200, C.pwa_manifest(), "application/manifest+json; charset=utf-8", cache="public, max-age=3600")

    def _get_apple_touch_icon(self, who: U.Ident | None, path: str) -> None:
        return self._send(200, C.pwa_icon_png(), "image/png", cache="public, max-age=86400")

    def _get_healthz(self, who: U.Ident | None, path: str) -> None:
        return self._json(200, health())

    def _get_asset(self, who: U.Ident, path: str) -> None:
        # 带内容哈希的静态资源（#460/#518）：只查内存白名单，直接复用文件名 12 位哈希作 ETag 免重算 sha256
        name = path[len("/assets/"):]
        if "/" in name:
            asset = None
        else:
            snapshot = C.asset_snapshot()
            self._page_version = snapshot.bundle.ui_version
            asset = snapshot.bundle.assets.get(name)
        if asset is None:
            return self._send(404, "not found", "text/plain; charset=utf-8")
        raw, gz, ctype = asset
        hm = _ASSET_HASH_RE.search(name)
        if hm:
            h12 = hm.group(1)
            packed = (raw, gz if len(raw) >= GZIP_MIN_BYTES else None, f'"{h12}"', f'"{h12}-gzip"' if len(raw) >= GZIP_MIN_BYTES else None)
            return self._send_packed(packed, ctype, cache="private, max-age=31536000, immutable")
        return self._send(200, raw, ctype, cache="private, max-age=31536000, immutable", etag=True, gz_body=gz)

    def _get_api_reports(self, who: U.Ident, path: str) -> None:
        return self._json(200, {"reports": report_headers()})

    def _get_api_me(self, who: U.Ident, path: str) -> None:
        return self._json(200, self._me(who))

    def _get_avatar(self, who: U.Ident, path: str) -> None:
        am = AVATAR_PATH.fullmatch(path)
        if not am:
            return self._get_not_found(path)
        # 先按内存 users._read() 的 avatar_v 判 304，未命中再 read_bytes() 避免多余读盘（#518）
        meta = U.avatar_meta(unquote(am[1]))
        if not meta:
            return self._json(404, {"error": "头像不存在"})
        _, mime, ver, fpath = meta
        tag = f'"{ver}"'
        av_extra = {"Content-Security-Policy": "default-src 'none'; sandbox", "ETag": tag}
        if self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), tag) and fpath.is_file():
            return self._send(200, b"", mime, cache="private, max-age=86400", extra=av_extra, etag=True, etag_val=tag)
        try:
            data = fpath.read_bytes()
        except OSError:
            return self._json(404, {"error": "头像不存在"})
        return self._send(200, data, mime, cache="private, max-age=86400", extra=av_extra, etag=True, etag_val=tag)

    def _get_ephemeral_colab(self, who: U.Ident, path: str) -> None:
        return self._json(200, EP.get_colab(who.name))

    def _get_google_email(self, who, path):
        return self._json(200, U.get_google_email(who.name), cache="private, no-store")

    def _api_google_email(self, act, body, who):
        if set(body) != {"google_email"}:
            return self._json(400, {"error": "请仅提交本人 Google 邮箱"})
        result = U.set_google_email(who, body["google_email"])
        self.board.overview.wake.set()
        return self._json(200, result, cache="private, no-store")

    def _api_drive_auth(self, act: str, body: dict, who: U.Ident) -> None:
        if set(body) != {"authorized"} or not isinstance(body["authorized"], bool):
            return self._json(400, {"error": "请仅提交 authorized 布尔值"})
        try:
            result = U.set_drive_auth(who, body["authorized"])
        except ConfigError as x:
            return self._json(409, {"error": str(x), "standby": True})
        return self._json(200, result, cache="private, no-store")

    def _get_invitations(self, who, path):
        return self._json(200, {"invitations": CLP.invitations(who)}, cache="private, no-store")

    def _get_pool_members(self, who, path):
        try:
            result = CLP.member_management(unquote(path.split("/")[-2]), who=who)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._json(200, result, cache="private, no-store")

    def _api_member_action(self, act, body, who):
        pid, action = unquote(act.split("/")[-3]), act.split("/")[-1]
        if action == "retry-share":
            result = CLP.retry_share(pid, _str_field(body, "user"), who=who)
        elif action == "leave":
            if body:
                return self._json(400, {"error": "只能本人退出"})
            result = CLP.leave_pool(pid, who=who)
        else:
            allowed = {"invite_id", "google_email"} if action == "accept" else {"invite_id"}
            if set(body) - allowed:
                return self._json(400, {"error": "邀请参数不合法"})
            iid = _str_field(body, "invite_id")
            if action == "accept":
                result = CLP.accept_invite(pid, iid, who=who, google_email=body.get("google_email"))
            elif action == "decline":
                result = CLP.decline_invite(pid, iid, who=who)
            else:
                result = CLP.withdraw_invite(pid, iid, who=who)
        self.board.overview.wake.set()
        return self._json(200, result)

    def _get_colab_pools(self, who: U.Ident, path: str) -> None:
        pools = CLP.list_pools_for_user(who, include_ledger=True)
        CLP.attach_pool_waiting(pools, who)
        CLP.attach_my_drive(pools, who)
        return self._json(200, {"pools": pools, "invitations": CLP.invitations(who)}, cache="private, no-store")

    def _get_colab_drive_oauth_client(self, who: U.Ident, path: str) -> None:
        qs = parse_qs(urlsplit(self.path).query)
        for_cli = (qs.get("for") or [""])[0] == "cli"
        can_manage = (who.role == "admin" and self.entry != "public")
        data = DO.get_board_client(include_secret=for_cli, can_manage=can_manage)
        return self._json(200, data, cache="private, no-store")

    def _get_colab_pool(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        try:
            pid = CLP.need_pool_read(unquote(m[1]), who)
            pool = CLP.get_pool(pid, include_ledger=True, default_if_missing=CLP.is_owner(pid, who), for_viewer=who)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        if pool is None:
            return self._json(403, {"error": CLP._DENIED_MSG})
        if U.full_view(who):
            pool.update(U.management_fields(pool["owner"], U.can_manage_pool(who, pid)))
        CLP.attach_my_drive([pool], who)
        CLP.attach_pool_waiting([pool], who)
        return self._json(200, {"pool": pool})

    def _get_colab_result(self, who, path):
        from .colab_pool.drive_plan import results
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        project = qs.get("project", "")
        U.need_project_read(who, project)
        try:
            pid = CLP.need_pool_member(unquote(path.split("/")[-2]), who)
            jid = int(qs.get("job_id", ""))
            if not 0 < jid < 2**63:
                raise ValueError
            data = results(project, who, pool=pid, job_id=jid, attempt_id=qs.get("attempt_id"))
        except CLP.ColabPoolError as exc:
            return self._json(exc.code, {"error": exc.msg})
        except ValueError:
            return self._json(400, {"error": "请指定有效任务编号"})
        row = next(iter(data.values()), None)
        if not row or row["drive_result"]["state"] == "confirmed" and "folder_id" not in row["drive_result"]:
            return self._json(404, {"error": "没有可访问的本次交付记录"})
        return self._json(200, row, cache="private, no-store")

    def _get_colab_pool_ledger(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_LEDGER_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            since = float(qs["since"]) if qs.get("since") else None
            until = float(qs["until"]) if qs.get("until") else None
            limit = int(qs.get("limit") or "200")
        except ValueError:
            return self._json(400, {"error": "查询参数 since/until/limit 须为数字"})
        try:
            data = CLP.cu_ledger(unquote(m[1]), who=who, since=since, until=until, limit=limit)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._json(200, data)

    def _get_colab_pool_queue(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_QUEUE_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        try:
            offset, limit = _queue_page(qs, 50, 200, clamp=True)
        except ValueError as x:
            return self._json(400, {"error": str(x)})
        try:
            data = CLP.views.pool_queue(unquote(m[1]), who, offset, limit)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._json(200, data)

    def _get_colab_pool_series(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_SERIES_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        raw_r = qs.get("range")
        raw_w = qs.get("win")
        if raw_r is not None and (len(raw_r) != 1 or not raw_r[0].strip()):
            return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
        if raw_w is not None and (len(raw_w) != 1 or not raw_w[0].strip()):
            return self._json(400, {"error": "win 参数仅支持 24h、7d 或 30d"})
        r_val = raw_r[0].strip() if raw_r is not None else None
        w_val = raw_w[0].strip() if raw_w is not None else None
        if r_val and w_val and r_val != w_val:
            return self._json(400, {"error": "range 与 win 参数不一致"})
        range_key = r_val or w_val or "24h"
        if range_key not in CLP.COLAB_SERIES_RANGES:
            return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
        try:
            data = CLP.colab_pool_series(unquote(m[1]), who=who, range_key=range_key, t=int(_now() // 10) * 10)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._send_colab_history(who, data)

    def _get_colab_pool_timeline(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_TIMELINE_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        values = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("days", ["1"])
        raw = values[0].lstrip("0") if len(values) == 1 else ""
        days = int(raw) if re.fullmatch(r"[0-9]{1,2}", raw) else 0
        if not 1 <= days <= 60:
            return self._json(400, {"error": "days 须为 1 到 60 的整数"})
        try:
            data = CLP.views.pool_timeline(unquote(m[1]), who, snapshot(), days=days)
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._send_colab_history(who, data)

    def _send_colab_history(self, who: U.Ident, data: dict) -> None:
        packed = _storage_response(who, json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode())
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_colab_pool_host(self, who: U.Ident, path: str) -> None:
        m = COLAB_POOL_HOST_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "池不存在"})
        try:
            pid = unquote(m[1])
            data = CLP.get_pool_host_view(pid, who=who)
            if U.full_view(who):
                data.update(U.management_fields(CLP.colab_pool_owner(pid), U.can_manage_pool(who, pid)))
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        return self._json(200, data)

    def _get_colab_provider_poll(self, who: AG.ProviderIdent, path: str) -> None:
        if self.board.shutdown_ev.is_set():
            return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            timeout = float(qs.get("timeout") or AG.POLL_MAX_S)
        except ValueError:
            timeout = float(AG.POLL_MAX_S)
        prov_boot = str(qs.get("boot_id") or "").strip()[:40] or None
        try:
            prov_sseq = int(qs["sample_seq"]) if qs.get("sample_seq") else None
        except ValueError:
            prov_sseq = None
        try:
            prov_obs = float(qs["observed_at"]) if qs.get("observed_at") else None
        except ValueError:
            prov_obs = None
        try:
            out = AG.provider_poll(
                who.pool_id,
                timeout=timeout,
                stop_ev=self.board.shutdown_ev,
                provider_boot_id=prov_boot,
                provider_sample_seq=prov_sseq,
                provider_observed_at=prov_obs,
            )
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg})
        except ConfigError as x:
            return self._json(409, {"error": str(x), "standby": True})
        if out.get("shutting_down") or self.board.shutdown_ev.is_set():
            return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
        return self._json(200, out)

    def _get_ephemeral_usage(self, who: U.Ident, path: str) -> None:
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        raw_days = (qs.get("days") or "7").strip()
        try:
            days = int(raw_days)
        except ValueError:
            return self._json(400, {"error": "days 只接受 7 或 30"})
        try:
            return self._json(200, EP.usage_summary(who, days=days))
        except EP.EphemeralError as x:
            return self._json(x.code, {"error": x.msg})
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})

    def _get_api_users(self, who: U.Ident, path: str) -> None:
        got = U.listing(directory=True)
        for u in got["users"]:                     # 各人填没填推送（#167；目标不给管理员看）
            self._client_tokens(u["tokens"])
            u["push"] = S.push_view(u["name"]).get("set", False)
        try:
            got["board"] = board_urls(server_conf(), lan_secure=self.board.secure)
        except ConfigError:
            got["board"] = {"lan": None, "public": None, "public_exact": False, "has_ca": False}
        return self._json(200, got)

    def _get_expand(self, who: U.Ident, path: str) -> None:
        from . import expand
        try:
            return self._json(200, expand.preview(who))
        except ConfigError as exc:
            return self._json(409, {"error": str(exc)})

    def _api_expand(self, act: str, body: dict, who: U.Ident) -> None:
        from . import expand
        result = expand.apply(body, who=who, cancel=act.endswith("/cancel"))
        self.board.overview.wake.set()
        return self._json(200, result)

    def _get_pools_options(self, who: U.Ident, path: str) -> None:
        try:
            return self._json(200, PO.manage_data(snapshot(), who=who))
        except ConfigError as x:
            return self._json(409, {"error": str(x)})

    def _get_admin_diag(self, who: U.Ident, path: str) -> None:
        from . import diag

        def current_snapshot():
            # 在诊断的 without_imports 范围内读取，避免触发旧数据迁移。
            return live_snapshot(self._live_overview)

        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            projection = path == "/api/admin/diag/projection"
            if any(q[k] not in ("0", "1", "false", "true") for k in ("redact", "lite", "only_abnormal") if k in q):
                raise ValueError
            redact = q.get("redact") in ("1", "true")
            limit = int(q.get("limit", "10" if projection else "20"))
            if "/host/" in path:
                out = diag.host_diag(unquote(path.rsplit("/", 1)[1]), redact, limit)
            elif projection:
                out = diag.projection_diag(q.get("target", ""), q.get("as_user", who.name),
                                           q.get("lite") in ("1", "true"), limit, redact, live_snapshot=current_snapshot)
            else:
                out = diag.system_diag(q.get("sections", ""), q.get("only_abnormal") not in ("0", "false"),
                                       limit, int(q.get("since_s", "3600")), redact, board=self.board, live_snapshot=current_snapshot)
        except ValueError:
            return self._json(400, {"error": "诊断参数无效"})
        except LookupError:
            return self._json(404, {"error": "诊断对象不存在"})
        return self._json(200, out)

    def _get_admin_deploy(self, who: U.Ident, path: str) -> None:
        qs = parse_qs(urlsplit(self.path).query)
        out = DP.status()
        if (qs.get("diag") or [""])[0].strip() == "1":
            out = {**out, "diag": DP.diag()}
        return self._json(200, out)

    def _get_admin_backup(self, who: U.Ident, path: str) -> None:
        # 冷备（#163）：状态根与主机清单打一个包，不含秘密（backup.make）
        name, data = BK.make_bytes()
        log(f"备份由 {who.name} 取走：{name}，{len(data) // 1024} KiB")
        return self._send(200, data, "application/gzip", extra={"Content-Disposition": f'attachment; filename="{name}"'})

    def _get_agent_poll(self, who: AG.AgentIdent, path: str) -> None:
        if self.board.shutdown_ev.is_set():
            return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
        try:
            self.connection.settimeout(None)       # 长轮询期间取消空闲连接读超时，防止误杀（#518）
        except OSError:
            pass
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            timeout = float(qs.get("timeout") or AG.POLL_MAX_S)
        except ValueError:
            timeout = float(AG.POLL_MAX_S)
        try:
            out = AG.poll(
                who.host_id,
                timeout=timeout,
                since_put_sig=(qs.get("put_sig") or "").strip(),
                stop_ev=self.board.shutdown_ev,
                instance_id=who.instance_id,
            )
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg})
        except ConfigError as x:
            return self._json(409, {"error": str(x), "standby": True})
        if out.get("shutting_down") or self.board.shutdown_ev.is_set():
            return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
        return self._json(200, out)

    def _get_agent_bundle(self, who: AG.AgentIdent, path: str) -> None:
        try:
            out = AG.bundle()
        except Exception as x:  # noqa: BLE001
            return self._json(503, {"error": f"打包 worker 代码失败：{x}"})
        return self._json(200, out)

    def _get_client(self, who: U.Ident | AG.ProviderIdent, path: str) -> None:
        return self._client(path.rsplit("/", 1)[-1])

    def _get_external_candidates(self, who: U.Ident, path: str) -> None:
        return self._json(200, U.share_candidates())

    def _get_escalations(self, who: U.Ident, path: str) -> None:
        pid = unquote(path.split("/")[3])
        try:
            PJ.require(pid)
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg})
        only_open = parse_qs(urlsplit(self.path).query).get("open") == ["1"]
        rows = ES.rows(PJ.out_dir(pid), only_open=only_open)
        return self._json(200, dict(ok=True, project=pid, escalations=rows, open_count=sum(i["status"] == "open" for i in rows)))

    def _api_escalations(self, act: str, body: dict, who: U.Ident) -> None:
        pid = unquote(act.split("/")[1])
        PJ.require(pid)
        return self._json(200, ES.change(pid, PJ.out_dir(pid), body, who.name, self.guard, resolve=act.endswith("/resolve")))

    def _get_notify_prefs(self, who: U.Ident, path: str) -> None:
        view = S.push_view(who.name)
        return self._json(200, {"ok": True, **{k: view[k] for k in PS.PREFERENCES}, "dnd_active": view["dnd_active"]})

    def _api_notify_prefs(self, act: str, body: dict, who: U.Ident) -> None:
        if not body or body.keys() - PS.PREFERENCES.keys():
            raise U.Denied(400, "请提供个人推送偏好字段")
        S.set_user_push(who.name, body)
        return self._get_notify_prefs(who, act)

    def _get_api_projects(self, who: U.Ident, path: str) -> None:
        self._json(200, A.project_list(who))

    def _get_api_hosts(self, who: U.Ident, path: str) -> None:
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        pid = (qs.get("project") or "").strip() or None
        if pid:
            try:
                PJ.require(pid)
                U.need_project_read(who, pid)
            except (U.Denied, PJ.Refused) as x:
                return self._json(x.code, {"error": x.msg})
            if bad := A.unknown_project(pid, require=True):
                return self._json(409, {"error": bad})
        got = A.hosts(who=who, project=pid)
        return self._json(200, got, cache="private, no-cache", etag=True)

    def _get_api_disk(self, who: U.Ident, path: str) -> None:
        return self._json(200, A.my_disk(who, snapshot()))

    def _get_disk_query(self, who: U.Ident, path: str) -> None:
        query = A.disk_query_params(urlsplit(self.path).query)
        public = path == "/api/disk/public"

        def parts(u: U.Ident) -> tuple[tuple, tuple]:
            key, ver = _vis_cache_parts(u)
            return (*key, path, tuple(sorted(query.items()))), (*ver, file_sig(DK._f("cleanup.json")), int(_now()))

        def build(u: U.Ident) -> _Packed:
            data = A.disk_query(u, snapshot(), query, public=public)
            return _storage_response(u, json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode())

        try:
            packed, _ = _ver_cache_load(_DISK_DETAIL_CACHE, _DISK_DETAIL_CACHE_MAX, who, parts, build, need="read")
        except (ConfigError, OSError, ValueError):
            return self._json(503, {"error": "存储数据暂不可用"})
        if packed is None:
            return self._json(503, {"error": "存储数据暂不可用"})
        return self._send_packed(packed, "application/json")

    def _api_disk_cleanup(self, act: str, body: dict, who: U.Ident) -> None:
        try:
            result = DK.mark_cleanup(who, body)
        except ConfigError:
            return self._json(409, {"error": "请在主节点核对存储配置后重试"})
        except ValueError:
            return self._json(400, {"error": "请检查资源、原因和缓冲天数（7–30 天）"})
        return self._json(200, result)

    def _get_disk_detail(self, who: U.Ident, path: str) -> None:
        f = state_dir() / "snapshot.json"
        r = self._matched_route
        domain = parse_qs(urlsplit(self.path).query).get("domain", [None])[0]

        def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
            snap_sig = file_sig(f)
            if snap_sig is None:
                return None
            key, ver = _vis_cache_parts(u, snap_sig)
            return (*key, domain), ver

        def _build(u: U.Ident) -> _Packed:
            snap = snapshot()
            data = {"disk": U.view_disk(u, snap, lite=False, domain=domain), "generated": (snap or {}).get("generated")}
            raw = json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _storage_response(u, raw)

        packed, _ = _ver_cache_load(
            _DISK_DETAIL_CACHE, _DISK_DETAIL_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        if packed is None:
            return self._send(503, "{}", "application/json")
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_overview_occ(self, who: U.Ident, path: str) -> None:
        f = state_dir() / "snapshot.json"
        r = self._matched_route
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        plan_only = (q.get("plan_only") or "").strip().lower() in ("1", "true", "yes")
        project = q.get("project")
        days = U.occ_days(q.get("days"))
        days_key = 0 if plan_only else days

        def _parse_float(key: str) -> float | None:
            raw_v = q.get(key)
            if raw_v is None:
                return None
            try:
                fv = float(raw_v)
                return fv if math.isfinite(fv) else None
            except (ValueError, TypeError):
                return None

        raw_fh = _parse_float("plan_from_h")
        raw_uh = _parse_float("plan_until_h")
        raw_ft = _parse_float("plan_from")
        raw_ut = _parse_float("plan_until")

        def _plan_bucket(snap_obj: dict | None) -> tuple[int | None, int | None, float | None, float | None]:
            now_t = U._occ_now(snap_obj)
            fh: int | None = None
            if raw_fh is not None:
                fh = max(0, min(720, int(math.floor(raw_fh))))
            elif raw_ft is not None:
                fh = max(0, min(720, int(math.floor((raw_ft - now_t) / 3600.0))))
            uh: int | None = None
            if raw_uh is not None:
                if 0 < raw_uh <= 720:
                    uh = int(math.ceil(raw_uh))
            elif raw_ut is not None:
                dh = (raw_ut - now_t) / 3600.0
                if dh <= 720:
                    uh = max((fh or 0) + 1, int(math.ceil(dh)))
            if fh is not None and uh is not None and uh <= fh:
                uh = fh + 1
            eff_from = (now_t + fh * 3600.0) if fh is not None else None
            eff_until = (now_t + uh * 3600.0) if uh is not None else None
            return fh, uh, eff_from, eff_until

        def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
            snap_sig = file_sig(f)
            if snap_sig is None:
                return None
            vis_lkey, ver = _vis_cache_parts(u, snap_sig)
            snap_obj = snapshot() if (raw_ft is not None or raw_ut is not None) else None
            fh, uh, _, _ = _plan_bucket(snap_obj)
            if U.occ_needs_usage(days_key, project):
                ver = (*ver, DB.usage_rev())
            return (vis_lkey, project, days_key, plan_only, fh, uh), ver

        def _build(u: U.Ident) -> _Packed:
            snap_obj = snapshot()
            _, _, eff_from, eff_until = _plan_bucket(snap_obj)
            raw = json.dumps(
                U.observation(U.view_occ(u, snap_obj, days=days, project=project, plan_only=plan_only, plan_from=eff_from, plan_until=eff_until)),
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            return _pack_response(raw)

        packed, _ = _ver_cache_load(
            _OVERVIEW_OCC_CACHE, _OVERVIEW_OCC_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        if packed is None:
            return self._send(503, "{}", "application/json")
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _series_range(self, default: str | None) -> str | None:
        raw = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("range")
        if raw is None:
            return default
        return raw[0].strip() if len(raw) == 1 and raw[0].strip() in PO.POOL_SERIES_RANGES else ""

    def _get_host_series(self, who: U.Ident, path: str) -> None:
        hm = HOST_SERIES_PATH.fullmatch(path)
        if not hm:
            return self._get_not_found(path)
        f = state_dir() / "snapshot.json"
        if file_sig(f) is None:
            return self._send(503, "{}", "application/json")
        r = self._matched_route
        hid = unquote(hm[1])
        range_key = self._series_range(None)
        if range_key == "":
            return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
        missing_snap = False

        def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
            nonlocal missing_snap
            snap_sig = file_sig(f)
            if snap_sig is None:
                missing_snap = True
                return None
            vis_lkey, ver = _vis_cache_parts(u, snap_sig)
            if range_key is not None and Path(hid).name == hid:
                ver = (ver, HS.series_signature(f.parent / "series", hid), DB.usage_rev())
            return (vis_lkey, hid, range_key), ver

        def _build(u: U.Ident) -> _Packed | None:
            data = U.view_host_series(u, snapshot(), hid, range_key=range_key)
            if data is None:
                return None
            raw = json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _storage_response(u, raw) if range_key is not None else _pack_response(raw)

        packed, _ = _ver_cache_load(
            _HOST_SERIES_CACHE, _HOST_SERIES_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        if packed is None:
            if missing_snap:
                return self._send(503, "{}", "application/json")
            return self._json(404, {"error": "没有这台主机或无权查看"})
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_pool_series(self, who: U.Ident, path: str) -> None:
        pm_m = POOL_SERIES_PATH.fullmatch(path)
        if not pm_m:
            return self._get_not_found(path)
        range_key = self._series_range("24h")
        if not range_key:
            return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
        f = state_dir() / "snapshot.json"
        if file_sig(f) is None:
            return self._send(503, "{}", "application/json")
        r = self._matched_route
        pid = unquote(pm_m[1])
        missing_snap = False

        def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
            nonlocal missing_snap
            snap_sig = file_sig(f)
            if snap_sig is None:
                missing_snap = True
                return None
            vis_lkey, vis_ver = _vis_cache_parts(u, snap_sig)
            ser_sigs: tuple = ()
            try:
                pm_cfg = list_pools()
                pcfg = pm_cfg.get(pid) if (u.role == "admin" or pid in PO.user_pools(u, pm_cfg)) else None
                if pcfg:
                    sdir = state_dir() / "series"
                    cfg_hs = pcfg["active_hosts"] if "active_hosts" in pcfg else (pcfg.get("hosts") or ())
                    ser_sigs = tuple((hid, HS.series_signature(sdir, hid)) for hid in cfg_hs)
            except ConfigError:
                ser_sigs = ()
            return (vis_lkey, pid, range_key), (vis_ver, ser_sigs, DB.usage_rev())

        def _build(u: U.Ident) -> _Packed | None:
            data = U.view_pool_series(u, snapshot(), pid, range_key=range_key)
            if data is None:
                return None
            raw = json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _storage_response(u, raw)

        packed, _ = _ver_cache_load(
            _POOL_SERIES_CACHE, _POOL_SERIES_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        if packed is None:
            if missing_snap:
                return self._send(503, "{}", "application/json")
            return self._json(404, {"error": "没有这个算力池或无权查看"})
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_pool_queue(self, who: U.Ident, path: str) -> None:
        pm_m = POOL_QUEUE_PATH.fullmatch(path)
        if not pm_m:
            return self._get_not_found(path)
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)

        try:
            offset, limit = _queue_page(qs, PO.POOL_QUEUE_ITEMS_MAX, PO.POOL_QUEUE_PAGE_LIMIT_MAX)
        except ValueError as x:
            return self._json(400, {"error": str(x)})
        proj_flt = ((qs.get("project") or [""])[0]).strip()[:128] or None
        mem_flt = ((qs.get("member") or [""])[0]).strip()[:128] or None

        f = state_dir() / "snapshot.json"
        if file_sig(f) is None:
            return self._send(503, "{}", "application/json")
        r = self._matched_route
        pid = unquote(pm_m[1])
        missing_snap = False

        def _parts(u: U.Ident) -> tuple[tuple, tuple] | None:
            nonlocal missing_snap
            snap_sig = file_sig(f)
            if snap_sig is None:
                missing_snap = True
                return None
            vis_lkey, vis_ver = _vis_cache_parts(u, snap_sig)
            return (vis_lkey, u.lang, pid, offset, limit, proj_flt or "", (mem_flt or "").lower()), vis_ver

        def _build(u: U.Ident) -> _Packed | None:
            data = U.view_pool_queue(
                u, snapshot(), pid, offset=offset, limit=limit,
                project=proj_flt, member=mem_flt,
            )
            if data is None:
                return None
            raw = json.dumps(U.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _pack_response(raw)

        packed, _ = _ver_cache_load(
            _POOL_QUEUE_CACHE, _POOL_QUEUE_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        if packed is None:
            if missing_snap:
                return self._send(503, "{}", "application/json")
            return self._json(404, {"error": "没有这个算力池或无权查看"})
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_queue_ls(self, who: U.Ident, path: str) -> None:
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            out = QCTL.ls_queues(
                who, (qs.get("project") or "").strip(),
                host=(qs.get("host") or "").strip() or None,
                jobs=(qs.get("jobs") or "").strip() or None,
                root=(qs.get("root") or "").strip() or None,
                snap=snapshot(), show_all=qs.get("all") == "1", full=qs.get("full") == "1",
            )
        except QCTL.QueueError as x:
            return self._json(x.code, {"error": x.msg, **({"maybe": True} if x.maybe else {})})
        return self._json(200, out)

    def _get_queue_log(self, who: U.Ident, path: str) -> None:
        qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        raw_lines = (qs.get("lines") or "200").strip()
        try:
            lines_n = int(raw_lines)
        except ValueError:
            return self._json(400, {"error": "lines 必须是整数"})
        try:
            out = QCTL.read_job_log(
                who, (qs.get("project") or "").strip(),
                (qs.get("host") or "").strip(),
                (qs.get("jobs") or "").strip(),
                (qs.get("job") or "").strip(),
                root=(qs.get("root") or "").strip() or None,
                lines=lines_n,
                attempt_id=(qs.get("attempt_id") or "").strip() or None,
                snap=snapshot(),
            )
        except QCTL.QueueError as x:
            return self._json(x.code, {"error": x.msg, **({"maybe": True} if x.maybe else {})})
        return self._json(200, out)

    def _get_project_config(self, who: U.Ident, path: str) -> None:
        m = PROJECT_CONFIG_PATH.fullmatch(path)
        if not m:
            return self._get_not_found(path)
        try:
            pid = unquote(m[1])
            # 与换主人互斥。全景只读权限不含配置下载，同步原文必须与版本一致。
            with PJ._reg_locked():
                U.need_project(who, pid, new_ok=True)
                got = PJ.get_config(pid)
        except (PJ.Refused, U.Denied) as x:
            return self._json(x.code, {"error": x.msg})
        return self._send(200, json.dumps(got, ensure_ascii=False, separators=(",", ":")), "application/json", extra={"ETag": f'"{got["ver"]}"'})

    def _get_project_read(self, who: U.Ident, path: str) -> None:
        m = PROJECT_READ_PATH.fullmatch(path)
        if not m:
            return self._get_not_found(path)
        return self._project_read(unquote(m[1]), m[2], who)

    def _get_intro_html(self, who: U.Ident, path: str) -> None:
        packed = _intro_html_packed()
        if packed is None:
            return self._send(404, "not found", "text/plain; charset=utf-8")
        return self._send_packed(packed, "text/html; charset=utf-8", cache="private, no-cache")

    def _get_overview_page(self, who: U.Ident, path: str) -> None:
        r = self._matched_route
        packed, who = _overview_packed_with_ident(who, self._live_overview, need=r.scope if r else "read", admin=bool(r and r.admin))
        if packed is None or (packed[0] is not None and packed[0] in (b"{}", b"null", b"")):
            return self._send(503, "<meta charset=utf-8><meta http-equiv=refresh content=5><p>第一次采集还没完成，稍候自动刷新。")
        me_json, me_sig = self._me_packed(who)
        snapshot = C.asset_snapshot()
        self._page_version = snapshot.bundle.ui_version
        shell_sig = C.asset_sig(snapshot)
        hkey = ("overview", str(state_dir()), str(hosts_file()), who.name, who.role, self.entry, self._lang)
        hver = (self._lang, packed[2], me_sig, shell_sig)
        hpacked = _ver_cache_get(_HTML_CACHE, hkey, hver)
        if hpacked is None:
            html = C.fill_raw(C.render_page_raw("overview.html", _packed_raw(packed).decode("utf-8"), asset_prefix="assets/", snapshot=snapshot, lang=self._lang), "ME", me_json)
            hpacked = _pack_response(html.encode("utf-8"))
            _ver_cache_put(_HTML_CACHE, hkey, hver, hpacked, _HTML_CACHE_MAX)
        return self._send_page(hpacked)

    def _get_records_json(self, who: U.Ident, path: str) -> None:
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            n, before = min(int(q.get("limit") or 200), 1000), float(q["before"]) if q.get("before") else None
            since_q = float(q["since"]) if q.get("since") else None
            days_q = float(q["days"]) if q.get("days") else None
        except ValueError:
            return self._json(400, {"error": "limit、before、since、days 要写数字"})
        if since_q is not None and since_q < 0:
            return self._json(400, {"error": "since 不能为负数"})
        if days_q is not None and not (0 < days_q <= 365):
            return self._json(400, {"error": "days 要在 0 到 365 之间"})
        raw_view = q.get("view") or None
        if raw_view and raw_view not in RECORD_VIEWS:
            return self._json(400, {"error": f"view 只能是 {'、'.join(RECORD_VIEWS)}"})
        host_q, who_q, q_str, cat, has_cats = q.get("host") or None, q.get("who") or None, q.get("q") or None, q.get("cat") or None, "cats" in q
        project_q = (q.get("project") or "").strip() or None
        to_q, ncat_q, nres_q = q.get("to") or None, q.get("ncat") or None, q.get("nres") or None
        pending_raw = (q.get("pending") or "").strip().lower()
        if pending_raw not in ("", "0", "1", "true", "false"):
            return self._json(400, {"error": "pending 只能是 1 或 0"})
        pending_q = pending_raw in ("1", "true")
        cats_only_raw = (q.get("cats_only") or "").strip().lower()
        if cats_only_raw not in ("", "0", "1", "true", "false"):
            return self._json(400, {"error": "cats_only 只能是 1 或 0"})
        cats_only = cats_only_raw in ("1", "true")
        eff_view = raw_view or ("report" if cat == "report" else "all" if cat else "key")
        if since_q is not None:
            since_ts = since_q
            since_key: tuple = ("s", since_q)
        elif days_q is not None:
            now_min = (int(_now()) // 60) * 60
            since_ts = max(0.0, now_min - days_q * 86400)
            since_key = ("d", days_q, now_min)
        else:
            since_ts = 0.0
            since_key = ("all",)
        r = self._matched_route

        def _parts(u: U.Ident) -> tuple[tuple, tuple]:
            vis_lkey, vis_ver = _vis_cache_parts(u)
            n_key = 0 if cats_only else n
            before_key = None if cats_only else before
            cats_key = "only" if cats_only else ("1" if has_cats else "0")
            to_key = None if cats_only else to_q
            ncat_key = None if cats_only else ncat_q
            nres_key = None if cats_only else nres_q
            pending_key = False if cats_only else pending_q
            rkey = (vis_lkey, n_key, before_key, project_q, host_q, who_q, q_str, cat, eff_view, since_key, cats_key, to_key, ncat_key, nres_key, pending_key)
            return rkey, (records_sig(), vis_ver)

        def _build(u: U.Ident) -> _Packed:
            f = cast("_Filters", dict(host=host_q, who=who_q, q=q_str, since=since_ts, view=eff_view,
                     to=to_q, ncat=ncat_q, nres=nres_q, pending=pending_q, see=U.record_filter(u, host_q, project_q)))
            if cats_only:
                cats = Counter()
                views = Counter()
                records(**f, cat=cat, before=None, limit=None, out_cats=cats, out_views=views, cats_only=True)
                payload: dict = {
                    "view": eff_view,
                    "cats": cats,
                    "views": views,
                }
            else:
                cats = Counter() if has_cats else None
                views = Counter() if has_cats else None
                rows = records(**f, cat=cat, before=before, limit=n + 1, out_cats=cats, out_views=views)
                ev_v = U.event_view(u)
                payload = {
                    "rows": [ev_v(e) for e in rows[:n]],
                    "more": len(rows) > n,
                    "view": eff_view,
                    "cats": cats,
                    "views": views,
                }
            if since_ts > 0:
                payload["since"] = since_ts
            raw = json.dumps(U.observation(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _pack_response(raw)

        packed, _ = _ver_cache_load(
            _RECORDS_CACHE, _RECORDS_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        assert packed is not None
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_overview_json(self, who: U.Ident, path: str) -> None:
        r = self._matched_route
        packed = _overview_packed(who, self._live_overview, need=r.scope if r else "read", admin=bool(r and r.admin))
        if packed is None:
            return self._send(503, "{}", "application/json")
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_fleet_op(self, who: U.Ident, path: str) -> None:
        return self._json(200, FO.view(lang=self._lang))

    def _get_fleet_recover(self, who: U.Ident, path: str) -> None:
        return self._json(200, FO.recover_view(F.conf()), cache="private, no-cache")

    def _post_fleet_recover(self, path: str, who: U.Ident) -> None:
        return self._fleet_grab_call(who, lambda cfg, body: FO.set_recover_policy(cfg, body, who.name), wake=True)

    def _get_fleet_grab(self, who: U.Ident, path: str) -> None:
        return self._json(200, FG.view(), cache="private, no-cache", etag=True)

    def _get_fleet_pools(self, who: U.Ident, path: str) -> None:
        return self._json(200, FO.pools_view())

    def _get_fleet_plan(self, who: U.Ident, path: str) -> None:
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            cfg = F.conf()
            if not cfg:
                return self._send(404, "{}", "application/json")
            out = FB.preview(cfg, q.get("kind", "open"), q.get("sid") or None, q.get("person"), q.get("pool"),
                             account=who.name, spec=q.get("spec") or None, gpus=q.get("gpus") or None, lang=self._lang)
        except (ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})
        return self._json(200, out)

    def _get_fleet_person(self, who: U.Ident, path: str) -> None:
        name = unquote(path[len("/fleet/person/"):-len(".json")])
        if not PF.NAME_RE.match(name):
            return self._send(404, "{}", "application/json")
        return self._json(200, FV.person(name), cache="private, no-cache", etag=True)

    def _get_fleet_detail(self, who: U.Ident, path: str) -> None:
        sid = unquote(path[len("/fleet/"):-len(".json")])
        try:
            ok = FV.known(sid, F.conf())
        except ConfigError:
            ok = False
        if not ok:
            return self._send(404, "{}", "application/json")
        return self._json(200, FV.detail(sid), cache="private, no-cache", etag=True)

    def _get_fleet_fallback(self, who: U.Ident, path: str) -> None:
        if path.endswith(".json"):
            return self._get_fleet_detail(who, path)
        return self._get_not_found(path)

    def _get_project_events(self, who: U.Ident, proj: Project) -> None:
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        days: int | float = 30
        if "days" in q:
            try:
                d = float(q["days"])
                if math.isfinite(d):
                    days = max(1, min(30, d))
            except (ValueError, TypeError):
                pass
        sd = state_dir()
        proj_snap_path = proj.out / "snapshot.json"
        days_key = round(float(days), 3)
        r = self._matched_route

        def _parts(u: U.Ident) -> tuple[tuple, tuple]:
            ps_sig = file_sig(proj_snap_path)
            ov_sig = file_sig(sd / "snapshot.json")
            ps = proj.snapshot() or {}
            ev_hosts = _proj_event_hosts(ps, U.owner_of(proj.id), admin=u.role == "admin")
            rec_sig = project_events_sig(proj.id, ev_hosts, include_usage=(days > 7))
            vis_lkey, vis_ver = _vis_cache_parts(u, ov_sig)
            ekey = (vis_lkey, proj.id, str(proj_snap_path), days_key)
            return ekey, (u.lang, ps_sig, rec_sig, vis_ver)

        def _build(u: U.Ident) -> _Packed:
            U.need_project_read(u, proj.id)
            out_ev = proj_events(proj, days=days, who=u)
            out_ev.update(U.project_permissions(u, proj.id))
            raw = json.dumps(U.observation(out_ev), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _storage_response(u, raw)

        packed, _ = _ver_cache_load(
            _EVENTS_RESP_CACHE, _EVENTS_RESP_CACHE_MAX, who, _parts, _build,
            need=r.scope if r else "read", admin=bool(r and r.admin),
        )
        assert packed is not None
        return self._send_packed(packed, "application/json", cache="private, no-cache")

    def _get_project_page(self, who: U.Ident, path: str) -> None:
        _, proj, rest = self._route()
        if proj is None:
            return self._get_not_found(path)
        if not path.endswith("/") and rest == "":
            return self._redirect(path.rsplit("/", 1)[-1] + "/")        # /p/<id> → <id>/：相对地址，反代加了前缀也对（#165）
        if rest == "events.json":
            return self._get_project_events(who, proj)
        if rest not in ("", "index.html", "snapshot.json", "jobs.json", "resources.json"):
            return self._send(404, "not found", "text/plain; charset=utf-8")
        if rest.endswith(".json"):
            qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            kind = "lite" if rest == "snapshot.json" and qs.get("lite") == ["1"] else rest
            try:
                query = _project_jobs_query(qs) if kind == "jobs.json" else None
            except ValueError as x:
                return self._json(400, {"error": str(x)})
            _, packed, _ = _proj_snap_entry(proj, who, kind=kind, query=query)
            if packed is None:
                return self._send(503, "{}", "application/json")
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        who, packed, snap_title = _proj_snap_entry(proj, viewer=who, kind="lite")
        if packed is None:
            return self._waiting_page(who)
        title = snap_title or proj.cfg.get("title") or proj.id
        me_json, me_sig = self._me_packed(who)
        snapshot = C.asset_snapshot()
        self._page_version = snapshot.bundle.ui_version
        shell_sig = C.asset_sig(snapshot)
        hkey = ("page", str(proj.out / "snapshot.json"), who.name, who.role, self.entry, self._lang)
        hver = (self._lang, packed[2], title, me_sig, shell_sig)
        hpacked = _ver_cache_get(_HTML_CACHE, hkey, hver)
        if hpacked is None:
            html = C.fill_raw(C.render_page_raw("page.html", _packed_raw(packed).decode("utf-8"), title=title, asset_prefix="../../assets/", snapshot=snapshot, lang=self._lang), "ME", me_json)
            hpacked = _pack_response(html.encode("utf-8"))
            _ver_cache_put(_HTML_CACHE, hkey, hver, hpacked, _HTML_CACHE_MAX)
        return self._send_page(hpacked)

    def _project_read(self, pid: str, what: str, who: U.Ident) -> None:
        """GET /api/project/<id>/(status|disk|records)（#52，api.status、api.disk、api.records）：回 {rc, out, err, data}；没登记 404。
        项目主人已由 _own 核过；status 的 CPU 取看的人能看的全局快照（users.view），records 按 users.visible 筛。"""
        try:
            PJ.require(pid)
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg})
        if what == "status":
            raw_snap = snapshot()
            view = U.view(who, raw_snap)
            result = A.status(pid, view, viewer=who, raw_glob=raw_snap)
            return self._json(200, {**i18n.cli_response(result, self._lang), **A.announcement_fields(who, view or None)})
        if what == "disk":
            return self._json(200, A.disk(pid))
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            n = max(1, min(int(q.get("limit") or 30), 1000))
        except ValueError:
            return self._json(400, {"error": "limit 要写数字"})
        return self._json(200, A.records(pid, q.get("host") or None, q.get("cat") or None, q.get("q") or None, n, U.visible(who, project_id=pid), who=who, full=q.get("full") == "1"))

    def _standby(self, path: str) -> bool:
        """备用（#163）：写请求（POST、PUT）到主那台做，回 409；登录、账号、部署照收（standby_ok）。回了就是 True。
        命令行的接口（#162：wait、check、worker、pause 等，与读的 CLI_READS：主机列表、项目配置）同样过这道：client.toml 里几个地址时客户端认 standby 接着试下一个。"""
        if LS.primary() or standby_ok(path):
            return False
        handler = cast(Route, self._matched_route).handler
        if handler == "_get_collect_status" or (handler == "_post_collect" and self._collect_options()[0]):
            msg = "当前为备用看板，暂不可采集"
        else:
            msg = LS.text() or "这台看板服务是备用：要动东西到主那台做"
        self._json(409, {"error": msg, "standby": True})
        return True

    def do_POST(self) -> None:
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        # 通过入口、权限与主备检查后统一读完 POST 请求体，避免关连接时截断响应（#206、#209）。
        if self._body() is None:
            return
        r = self._matched_route
        if r is not None and r.handler:
            try:
                if r.handler.startswith("_api_"):
                    return self._api(path[len("/api/"):], who)
                return getattr(self, r.handler)(path, who)
            except U.Denied as x:
                return self._send_denied(x, path, "POST")
        if path.startswith("/api/"):
            return self._json(404, {"error": f"不认识的动作 {path[len('/api/'):]}"})
        return self._send(404, "{}", "application/json")

    def _collect_source(self, path: str) -> _Collector | None:
        return self._route()[1] if path.startswith("/p/") else self.board.overview

    def _collect_options(self) -> tuple[bool, bool]:
        """只有单个 async=1 才异步；部署使用的裸 fresh 也算强制采集。"""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        return query.get("async") == ["1"], "fresh" in query

    def _async_collect(self, path: str, who: U.Ident, collector: _Collector | None, *, status: dict | None = None, fresh: bool = False) -> None:
        """查询先取轮次结果，再与提交共用最后一次鉴权。锁序同删除项目，回包前释放锁。"""
        with ExitStack() as locks:
            if isinstance(collector, Project):
                locks.enter_context(self.board.lock)
                locks.enter_context(PJ._reg_locked())
                if self.board.projects.get(collector.id) is not collector or A.unknown_project(collector.id, require=True):
                    collector = None
            r = cast(Route, self._matched_route)
            current = U.recheck(who, need=r.scope, admin=r.admin)
            if not self._own(r, path, current):
                return
            if collector is None:
                data = _Collector.removed()
            else:
                data = status if status is not None else collector.collect_async(fresh)
        code = 200 if status is not None else 202
        return self._json(404 if data["state"] == "removed" else code, data)  # pyright: ignore[reportUnboundVariable]  锁与登记上下文均不抑制异常，正常返回的两条路径均已赋值

    def _get_collect_status(self, who: U.Ident, path: str) -> None:
        collector = self._collect_source(path)
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        runs, generations = query.get("target_run", []), query.get("generation", [])
        if (len(runs) != 1 or not re.fullmatch(r"[1-9][0-9]{0,15}", runs[0])
                or len(generations) != 1 or not re.fullmatch(r"[0-9a-f]{16}", generations[0])):
            return self._json(400, {"error": "请提供采集返回的 target_run 和 generation"})
        status = collector.collect_status(generations[0], int(runs[0])) if collector else _Collector.removed()
        return self._async_collect(path, who, collector, status=status)

    def _post_collect(self, path: str, who: U.Ident) -> None:
        collector = self._collect_source(path)
        is_async, is_fresh = self._collect_options()
        if is_async:
            return self._async_collect(path, who, collector, fresh=is_fresh)
        if collector is None:
            return self._send(404, "{}", "application/json")
        try:
            self.connection.settimeout(None)           # 立即采集等待期间取消 15s 空闲读超时，避免写回时误杀（#518）
        except OSError:
            pass
        wait_s = COLLECT_FRESH_LAN_TIMEOUT if (is_fresh and self.entry == "lan") else COLLECT_HTTP_TIMEOUT
        done = collector.collect_now(timeout=wait_s, fresh=is_fresh)
        if not done:
            return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
        if isinstance(collector, Project):
            snap = collector.snapshot()
            if snap is None:
                return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
            return self._json(200, {**snap, "cached": True} if done == "cached" else snap)
        if done == "cached":                               # 离上一轮不到 MIN_GAP 秒：没采，回的是现有快照，页面据此提示
            snap = live_snapshot(self._live_overview) or None
            if snap is None:
                return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
            return self._json(200, {**U.view(who, snap, lite=True), "cached": True})
        r = self._matched_route
        packed = _overview_packed(who, self._live_overview, need=r.scope if r else ("project", "deploy"), admin=bool(r and r.admin))
        if packed is None:
            return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
        use_gz = packed[1] is not None and _accepts_gzip(self.headers.get("Accept-Encoding"))
        return self._send(200, b"" if use_gz else _packed_raw(packed), "application/json", cache="no-store", gz_body=packed[1])

    def _post_renew(self, path: str, who: U.Ident) -> None:
        parts = [x for x in path.split("/") if x]
        if len(parts) == 3:
            U.need_host_manage(who, parts[1])
        return self._renew(path)

    def _post_fleet_probe(self, path: str, who: U.Ident) -> None:
        sid = path[len("/fleet/probe/"):]
        U.need_host_manage(who, sid)
        return self._probe(sid)

    def _post_fleet_pools_refresh(self, path: str, who: U.Ident) -> None:
        return self._fleet_pools_refresh(who)

    def _post_fleet_op(self, path: str, who: U.Ident) -> None:
        return self._fleet_op(path[len("/fleet/op/"):], who)

    def _merge_options(self, body: dict) -> dict[str, bool] | None:
        options = {}
        for key in ("fallback_single", "fallback_grab"):
            value = body.get(key, True)
            if not isinstance(value, bool):
                self._json(400, {"error": f"{key} 须为布尔值 true/false"})
                return None
            options[key] = value
        return options

    def _post_fleet_merge_preview(self, path: str, who: U.Ident) -> None:
        body = self._body()
        if body is None:
            return
        ids = body.get("ids")
        if not isinstance(ids, list):
            return self._json(400, {"error": "ids 要是字符串列表"})
        ack = body.get("ack")
        if ack is not None and not isinstance(ack, list):
            return self._json(400, {"error": "ack 要是字符串列表"})
        options = self._merge_options(body)
        if options is None:
            return
        try:
            cfg = F.conf()
            if not cfg:
                return self._json(404, {"error": "主机清单里没有 [fleet] 段"})
            out = FO.merge_preview(
                cfg, [str(x) for x in ids],
                person=body.get("person"),
                fallback_single=options["fallback_single"], fallback_grab=options["fallback_grab"],
                ack=[str(x) for x in (ack or [])],
                account=who.name,
            )
        except (ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})
        return self._json(200, out)

    def _fleet_grab_call(self, who: U.Ident, fn: Callable[[dict, dict], dict], *, wake: bool = False) -> None:
        body = self._body()
        if body is None:
            return
        try:
            cfg = F.conf()
            if not cfg:
                return self._json(404, {"error": "主机清单里没有 [fleet] 段"})
            out = fn(cfg, body)
        except FG.GrabError as x:
            return self._json(x.code, {"error": x.args[0] if isinstance(x.args[0], i18n.Notice) else str(x)})
        except (ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})
        if wake:
            self.board.overview.wake.set()
        return self._json(200, out)

    def _post_fleet_grab_preview(self, path: str, who: U.Ident) -> None:
        return self._fleet_grab_call(who, lambda cfg, body: FG.preview_task(cfg, body, account=who.name, lang=self._lang))

    def _post_fleet_grab_create(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            task, created = FG.create_task(cfg, body, account=who.name)
            return {"task": task, "created": created, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do, wake=True)

    def _post_fleet_grab_settings(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            saved = FG.update_settings(body, account=who.name)
            return {"settings": saved, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do, wake=True)

    def _post_fleet_grab_priority(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            updated = FG.update_priority(body, account=who.name)
            return {"updated": updated, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do)

    def _post_fleet_grab_edit(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            res = FG.edit_task(cfg, body, account=who.name)
            return {**res, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do, wake=True)

    def _post_fleet_grab_pause(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            tid = str(body.get("id") or body.get("task_id") or "")
            task = FG.pause_task(tid, rev=body.get("rev"), account=who.name, reason=body.get("reason"))
            return {"task": task, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do)

    def _post_fleet_grab_resume(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            tid = str(body.get("id") or body.get("task_id") or "")
            task = FG.resume_task(cfg, tid, rev=body.get("rev"), account=who.name)
            return {"task": task, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do, wake=True)

    def _post_fleet_grab_cancel(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            tid = str(body.get("id") or body.get("task_id") or "")
            task = FG.cancel_task(tid, rev=body.get("rev"), account=who.name)
            return {"task": task, "grab": FG.view(cfg)}
        return self._fleet_grab_call(who, _do)

    def _post_fleet_grab_reconcile(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            if not L.check(force=True)["ok"]:
                raise FG.GrabError(OFFLINE, code=409)
            tid = str(body.get("id") or body.get("task_id") or "")
            return {"grab": FO.start_grab_reconcile(cfg, tid, rev=body.get("rev"), account=who.name), "ops": FO.view(cfg, lang=self._lang)}
        return self._fleet_grab_call(who, _do)

    def _post_fleet_grab_resolve(self, path: str, who: U.Ident) -> None:
        def _do(cfg: dict, body: dict) -> dict:
            act = str(body.get("action") or "").strip()
            if act == "retry_stop_old" and not L.check(force=True)["ok"]:
                raise FG.GrabError(OFFLINE, code=409)
            tid = str(body.get("id") or body.get("task_id") or "")
            return {"grab": FO.start_grab_resolve(cfg, tid, act, rev=body.get("rev"), account=who.name), "ops": FO.view(cfg, lang=self._lang)}
        return self._fleet_grab_call(who, _do, wake=True)

    def _post_sched(self, path: str, who: U.Ident) -> None:
        return self._sched(path[len("/sched/"):], who)

    def _post_project(self, path: str, who: U.Ident) -> None:
        return self._project(path[len("/project/"):], who)

    def _post_reg(self, path: str, who: U.Ident) -> None:
        return self._reg(path[len("/reg/"):], who)

    def _req_base_url(self) -> str | None:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return None
        scheme = "https" if (self.entry == "public" or self.server.secure) else "http"
        return f"{scheme}://{host}"

    def _edit_external_req(self, path: str, who: U.Ident) -> bool:
        """外部主机修改唯一入口（PUT / PATCH /api/hosts/external/<id> 共用，#481）。"""
        em = EXT_HOST_EDIT.fullmatch(path)
        if not em:
            return False
        body = self._body()
        if body is None:
            return True
        hid = unquote(em[1])
        try:
            out = EH.edit_external(hid, body, who, entry_kind=self.entry, base_url=self._req_base_url())
        except U.Denied as x:
            self._json(x.code, {"error": x.msg})
            return True
        except ConfigError as x:
            self._json(409, {"error": str(x)})
            return True
        self.board.overview.wake_dirty()
        log(f"外部主机：{who.name} 修改了 {hid}")
        self._json(200, out)
        return True

    def _dispatch_matched(self) -> None:
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        r = self._matched_route
        if r is not None and r.handler:
            return getattr(self, r.handler)(path, who)
        return self._json(404, {"error": "没有这个接口"})

    def do_PATCH(self) -> None:
        """局部修改外部主机配置与共享成员（PATCH /api/hosts/external/<id>）。"""
        return self._dispatch_matched()

    def do_PUT(self) -> None:
        """推项目配置（PUT /api/project/<id>/config）与修改外部主机（PUT /api/hosts/external/<id>）。"""
        return self._dispatch_matched()

    def do_DELETE(self) -> None:
        """删除外部主机（DELETE /api/hosts/external/<id>）或清除本人自定义头像（DELETE /api/account/avatar）。"""
        return self._dispatch_matched()

    def _put_external_host(self, path: str, who: U.Ident) -> None:
        self._edit_external_req(path, who)

    def _patch_external_host(self, path: str, who: U.Ident) -> None:
        self._edit_external_req(path, who)

    def _put_project_config(self, path: str, who: U.Ident) -> None:
        m = PROJECT_CONFIG_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "没有这个接口"})
        body = self._body()
        if body is None:
            return
        pid, files = unquote(m[1]), body.get("files") or {}
        if not isinstance(body.get("text"), str) or not isinstance(files, dict):
            return self._json(400, {"error": "请求体要有 text（monitor.toml 的全文）与 files（{done_when 的路径: 内容或 null}）"})
        base = (self.headers.get("If-Match") or "").strip().strip('"') or None
        try:
            r = PJ.put_config(pid, body["text"], files, base, owner=who.name, by=f"经看板接口（{who.name}）",
                              ops=U.can_ops(who, self.entry), check_owner=self.guard)
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg, **({"ver": x.ver} if x.ver else {})})
        self.board.sync()
        p = self.board.projects.get(pid)
        if p and r["changed"]:
            p.wake.set()                                  # 下一轮就按新配置采（once 开头按修改时间重读）
        sep = ", " if self._lang == "en" else "、"
        msg = (f"登记了项目 {pid}" if r["created"] else f"推上来了 {pid}：" + (sep.join(r["changed"]) or "没有改动"))
        if r["created"] or r["changed"]:
            log(f"项目：{msg}（{who.name}）")
        return self._send(200, json.dumps(i18n.localize_response(200, {**r, "msg": msg}, self._lang), ensure_ascii=False, separators=(",", ":")), "application/json", extra={"ETag": f'"{r["ver"]}"'})

    def _delete_account_avatar(self, path: str, who: U.Ident) -> None:
        if self._body() is None:
            return
        try:
            out = U.clear_avatar(who.name)
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        return self._json(200, out)

    def _delete_colab_drive_oauth_client(self, path: str, who: U.Ident) -> None:
        if self._body() is None:
            return
        try:
            summary = DO.clear_board_client()
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        log(f"团队 Google Drive OAuth 客户端配置已清除（{who.name}）")
        return self._json(200, {"ok": True, **summary}, cache="private, no-store")

    def _delete_external_host(self, path: str, who: U.Ident) -> None:
        em = EXT_HOST_PATH.fullmatch(path)
        if not em:
            return self._json(404, {"error": "没有这个接口"})
        body = self._body()
        if body is None:
            return
        hid = unquote(em[1])
        try:
            out = EH.remove_external(hid, who, force=bool(body.get("force")))
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        self.board.overview.wake.set()
        log(f"外部主机：{who.name} 删除了 {hid}")
        return self._json(200, out)

    def _api(self, act: str, who: U.Ident | AG.AgentIdent | AG.ProviderIdent | None) -> None:
        """POST /api/* 单源表驱动分派（#160、#897 7b）：权限与目标方法均由 ROUTES 声明，复用 _allow 阶段命中的 _matched_route。
        口令、设置码、令牌原文只在请求体与这一次回话里，不进日志。"""
        body = self._body()
        if body is None:
            return
        r = self._matched_route
        if r is None or not r.handler:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        try:
            return getattr(self, r.handler)(act, body, who)
        except L.SshBusyError as x:
            return self._json(429, {"error": str(x)})
        except QCTL.QueueError as x:
            return self._json(x.code, {"error": x.msg, **({"maybe": True} if x.maybe else {})})
        except EP.EphemeralError as x:
            return self._json(x.code, {"error": x.msg})
        except CLP.ColabPoolError as x:
            return self._json(x.code, {"error": x.msg})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg})
        except (DP.Refused, ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})

    def _cli_done(self, who: U.Ident, what: str, res: dict, *, silent: bool = False) -> None:
        if not silent:
            log(f"命令行（{who.name}）：{what.strip()}：退出码 {res['rc']}")
        return self._json(200, i18n.cli_response(res, self._lang))

    def _api_login(self, act: str, body: dict, who: U.Ident | None) -> None:
        ua = (self.headers.get("User-Agent") or "")[:160]
        raw, name = U.login(_str_field(body, "name"), _str_field(body, "password"), self.entry, ua)
        self.cookies.append(self._cookie(raw))
        return self._json(200, {"name": name, "msg": "已登录"})

    def _api_setup(self, act: str, body: dict, who: U.Ident | None) -> None:
        ua = (self.headers.get("User-Agent") or "")[:160]
        raw, name = U.setup(_str_field(body, "name"), _str_field(body, "code"), _str_field(body, "password"), self.entry, ua)
        self.cookies.append(self._cookie(raw))
        return self._json(200, {"name": name, "msg": "口令设好了，已登录"})

    def _api_logout(self, act: str, body: dict, who: U.Ident | None) -> None:
        U.logout(self.headers)
        self.cookies.append(self._cookie(None))
        return self._json(200, {"msg": "已退出"})

    def _api_me_lang(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, A.set_me_lang(who, body, self._accept_lang()))

    def _api_password(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.change_pw(who, _str_field(body, "old"), _str_field(body, "new"))})

    def _api_account_avatar(self, act: str, body: dict, who: U.Ident) -> None:
        raw_data = body.get("data")
        if not isinstance(raw_data, str) or not raw_data.strip():
            return self._json(400, {"error": "请提供头像图片数据"})
        b64 = raw_data.strip()
        if b64.startswith("data:"):
            if "," not in b64:
                return self._json(400, {"error": "头像数据格式无效"})
            b64 = b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64, validate=True)
        except ValueError:
            return self._json(400, {"error": "头像数据不是有效的 Base64 编码"})
        return self._json(200, U.set_avatar(who.name, raw))

    def _api_tokens_add(self, act: str, body: dict, who: U.Ident) -> None:
        never_expire = body.get("never_expire", False)
        if not isinstance(never_expire, bool):
            return self._json(400, {"error": "never_expire 必须为布尔值"})
        raw, tok = U.token_add(
            who.name,
            _str_field(body, "name"),
            cast(list, body.get("scopes")) if isinstance(body.get("scopes"), list) else [],
            never_expire=never_expire,
            lan=(self.entry == "lan"),
        )
        return self._json(200, {"token": raw, **tok, "commit": DP.RUNNING["commit"], "msg": f"建好了令牌「{tok['name']}」：原文只显示这一次，现在复制"})

    def _api_revoke(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.revoke(who.name, who.name, ids=[_str_field(body, "id")])})

    def _api_push(self, act: str, body: dict, who: U.Ident) -> None:
        # 自己的推送（#167、#352）：{"push": "bark"|"ntfy"|null, "bark"|"ntfy": {...}, "mute": [...]}，null 是删掉；仅传偏好保留原密钥，未传偏好保持原值
        msg = S.set_user_push(who.name, body)
        removed = not body or ("push" in body and body.get("push") in (None, ""))
        log(f"账号：{who.name} {'删了' if removed else '改了'}自己的推送")
        return self._json(200, {"msg": msg, "push": S.push_view(who.name, admin=who.role == "admin", lang=who.lang)})

    def _api_push_test(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": S.user_push_test(who.name, lang=who.lang)})

    def _api_users_add(self, act: str, body: dict, who: U.Ident) -> None:
        role = "admin" if body.get("admin") else "user"
        name = _str_field(body, "name")
        code = U.add(name, role, who.name, person=body.get("person"), ssh_setup=body.get("ssh_setup", False))  # pyright: ignore[reportGeneralTypeIssues]  缺少 person 时由 users.add 统一拒绝
        self.board.overview.wake.set()
        return self._json(200, {"code": code,
                                "msg": f"加了 {name}：把设置码交给这人，24 小时内在登录页「用设置码激活」设口令"})

    def _api_users_public_ops(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.set_public_ops(_str_field(body, "name"), body.get("enabled"), who.name)})  # pyright: ignore[reportGeneralTypeIssues]  缺少 enabled 时由 set_public_ops 校验

    def _api_users_ssh_setup(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.set_ssh_setup(_str_field(body, "name"), body.get("enabled"), who.name)})  # pyright: ignore[reportGeneralTypeIssues]  缺少 enabled 时由 set_ssh_setup 校验

    def _api_users_role(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.set_role(_str_field(body, "name"), "admin" if body.get("admin") else "user", who.name)})

    def _api_users_reset(self, act: str, body: dict, who: U.Ident) -> None:
        name = _str_field(body, "name")
        return self._json(200, {"code": U.reset(name, who.name),
                                "msg": f"重置了 {name} 的口令：这人已登录的浏览器都要重新登录，令牌一并吊销（命令行与实验会话要重新 labmon login）"})

    def _api_users_revoke(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, {"msg": U.revoke(_str_field(body, "name"), who.name, ids=[_str_field(body, "id")] if body.get("id") else None)})

    def _api_users_remove(self, act: str, body: dict, who: U.Ident) -> None:
        msg = U.remove(_str_field(body, "name"), who.name)
        self.board.overview.wake.set()
        return self._json(200, {"msg": msg})

    def _api_fleet_manage(self, act: str, body: dict, who: U.Ident) -> None:
        # 组员名下服务器一键切换接入本人调度 / 仅监控（#224）
        out = F.set_member_manage(_str_field(body, "id"), body.get("on"), who.name)  # pyright: ignore[reportGeneralTypeIssues]  缺少 on 时由 set_member_manage 校验
        self.board.overview.wake.set()
        log(f"组内服务器：{out['msg']}（{who.name}）")
        return self._json(200, out)

    def _api_users_hosts(self, act: str, body: dict, who: U.Ident) -> None:
        # 给普通用户开主机（#167）：改主机清单各主机项的 users
        name = _str_field(body, "name")
        keep = body.get("keep_standalone", False)
        if not isinstance(keep, bool):
            raise U.Denied(400, "keep_standalone 要是布尔值")
        hosts = _strings(body, "hosts")
        for hid in hosts:
            U.need_host_manage(who, hid)
        msg = set_host_users(name, hosts, who.name, keep_standalone=keep)
        self.board.overview.wake.set()
        log(f"账号：{msg}（{who.name}）")
        return self._json(200, {"msg": msg})

    def _api_pools_save(self, act: str, body: dict, who: U.Ident) -> None:
        # 新建/编辑共有型算力池（#240）：仅内网管理员，严格 admin=True, lan=True
        LS.need("修改共有算力池配置")
        pid = _str_field(body, "id").strip()
        label = body.get("label")
        if label is not None and not isinstance(label, str):
            raise U.Denied(400, "显示名称要是字符串")
        hosts_in = _strings(body, "hosts")
        for hid in hosts_in:
            U.need_host_manage(who, hid)
        members_in = _strings(body, "members")
        exclusive = body.get("exclusive", True)
        if not isinstance(exclusive, bool):
            raise U.Denied(400, "exclusive 要是布尔值")
        create = body.get("create", False)
        if not isinstance(create, bool):
            raise U.Denied(400, "create 要是布尔值")
        extra_kw = {}
        if "user_root_prefix" in body:
            urp = body.get("user_root_prefix")
            if urp is not None and not isinstance(urp, str):
                raise U.Denied(400, "user_root_prefix 要是字符串")
            extra_kw["user_root_prefix"] = urp
        if "share_group" in body:
            extra_kw["share_group"] = body["share_group"]
        if "admin_priority" in body:
            if not isinstance(body["admin_priority"], bool):
                raise U.Denied(400, "admin_priority 要是布尔值")
            extra_kw["admin_priority"] = body["admin_priority"]
        if "member_weights" in body:
            mw = body.get("member_weights")
            if mw is not None and not isinstance(mw, dict):
                raise U.Denied(400, "member_weights 要是对象映射")
            extra_kw["member_weights"] = mw
        if "auto_renew" in body:
            ar = body.get("auto_renew")
            if ar is not None and not isinstance(ar, bool):
                raise U.Denied(400, "auto_renew 要是布尔值或留空")
            extra_kw["auto_renew"] = ar
        snap = snapshot()
        with HOSTS_LOCK:
            old_pm = list_pools()
            old = old_pm.get(pid, {})
            U.need_pool_manage(who, old)
            if "max_job_min" in body:
                try:
                    extra_kw["max_job_min"] = normalize_max_job_min(body["max_job_min"], old.get("owner"))
                except ConfigError as exc:
                    raise U.Denied(400, str(exc)) from exc
            prev = old.get("max_job_min")
            limit = extra_kw.get("max_job_min", prev)
            if limit and (not prev or limit < prev or set(hosts_in) - set(old.get("hosts", ()))):
                entries = {e["id"]: e for e in (snap or {}).get("hosts", ())}
                affected = set(hosts_in) | {h for h, e in entries.items()
                                            if pid in ((e.get("status") or {}).get("shared_pools") or ())}
                if (any(not PO.limit_capable(entries.get(h, {})) for h in affected)
                        or (affected and snap.get("t") and _now() - snap["t"] >= STALE_S)):
                    raise U.Denied(409, "请先升级相关 worker 并等待在线确认")
            out = save_pool(pid, label=label, hosts=hosts_in, members=members_in, exclusive=exclusive,
                            create=create, by=who.name, snap=snap, **extra_kw)
            if limit or prev:
                out.update(max_job_min=limit, job_limit_status="pending" if out.get("changed") else "unchanged")
        pm = list_pools()
        previous = ((snap or {}).get("pool") or {}).get("pools") or ()
        out["share_state"] = next((p.get("share_state", "pending") for p in previous if p.get("id") == pid), "pending")
        if out.get("changed"):
            _invalidate_pool_scope(pid, old_pm, pm)
            out["share_state"] = "pending"
            PO.tell_saved(out["pool"], create=create, old_pool=old_pm.get(pid), old_pools=old_pm, snap=snap)
            old_mw = (old_pm.get(pid) or {}).get("member_weights") or {}
            new_mw = (out.get("pool") or {}).get("member_weights") or {}
            if old_mw != new_mw:
                anchored = O.anchored_standalone_hosts(pid)
                if anchored:
                    snap_up = {str(e.get("id")): bool(e.get("worker_up")) for e in (snap or {}).get("hosts") or [] if e.get("id")}
                    for ah in anchored:
                        O.clear_sent(str(ah["id"]))
                    online_anchored = [ah for ah in anchored if snap_up.get(str(ah["id"]), True)]
                    if online_anchored:
                        O.sync_sched_now(online_anchored)
        self.board.overview.wake_dirty()
        log(f"算力池：{out['msg']}（{who.name}）")
        return self._json(200, out)

    def _api_pools_weight(self, act: str, body: dict, who: U.Ident) -> None:
        LS.need("调整算力池成员权重")
        if not L.check(force=True)["ok"]:
            raise U.Denied(403, "调整算力池成员权重需要内网连接")
        if "weight" not in body or not all(isinstance(body.get(k), str) for k in ("id", "user")):
            raise U.Denied(400, "请提供算力池 ID、成员账号和权重")
        pid = body["id"].strip()
        with HOSTS_LOCK:
            cfg = list_pools().get(pid, {})
            U.need_pool_manage(who, cfg)
            try:
                out = set_pool_member_weight(pid, body["user"], body["weight"], by=who.name)
            except ConfigError as exc:
                raise U.Denied(400, str(exc)) from exc
            targets = [h for h in active_hosts() if h["id"] in cfg["active_hosts"]]
        if out["changed"]:
            if cfg.get("share_group"):
                _invalidate_pool_scope(pid, list_pools())
                out["share_state"] = "pending"
            self.board.overview.wake_dirty()
            if not cfg.get("share_group"):
                results = O.sync_sched_now(targets)
                failed = sum(not ok for ok, _ in results.values())
                if failed:
                    out["msg"] += f"；配置已保存，{failed} 台主机待同步"
        log(f"算力池：{out['msg']}（{who.name}）")
        return self._json(200, out)

    def _api_pools_remove(self, act: str, body: dict, who: U.Ident) -> None:
        # 删除共有型算力池（#240）：仅内网管理员，严格 admin=True, lan=True
        LS.need("删除共有算力池")
        pid = _str_field(body, "id").strip()
        force = body.get("force", False)
        if not isinstance(force, bool):
            raise U.Denied(400, "force 要是布尔值")
        snap = snapshot()
        old_pm = list_pools()
        old_pool = old_pm.get(pid)
        U.need_pool_manage(who, old_pool or {})
        anchored_before = O.anchored_standalone_hosts(pid)
        msg = remove_pool(pid, force=force, by=who.name, snap=snap)
        _invalidate_pool_scope(pid, old_pm, list_pools())
        for ah in anchored_before:
            O.clear_sent(str(ah["id"]))
        if old_pool:
            PO.tell_removed(old_pool, old_pools=old_pm)
        self.board.overview.wake_dirty()
        log(f"算力池：{msg}（{who.name}）")
        return self._json(200, {"msg": msg})

    def _api_fleet_promote(self, act: str, body: dict, who: U.Ident) -> None:
        # 组内服务器一键登记为常驻主机（#434）：仅内网管理员，严格 admin=True, lan=True
        sid = _str_field(body, "id").strip()
        U.need_host_manage(who, sid)
        confirmed = body.get("confirmed", False)
        if not isinstance(confirmed, bool):
            raise U.Denied(400, "confirmed 要是布尔值")
        out = PO.promote_fleet_server(sid, confirmed=confirmed, by=who.name, snap=snapshot())
        self.board.overview.wake_dirty()
        log(f"算力池：{out['msg']}（{who.name}）")
        return self._json(200, out)

    def _api_fleet_demote(self, act: str, body: dict, who: U.Ident) -> None:
        # 撤回源自组内服务器的常驻主机登记（#434）：仅内网管理员，严格 admin=True, lan=True
        sid = _str_field(body, "id").strip()
        U.need_host_manage(who, sid)
        out = PO.demote_fleet_server(sid, by=who.name, snap=snapshot())
        self.board.overview.wake_dirty()
        log(f"算力池：{out['msg']}（{who.name}）")
        return self._json(200, out)

    @staticmethod
    def _guard_new_host_id(body: dict, who: U.Ident) -> None:
        """管理员显式指定已有主机标识时，先核归属再进入登记流程。"""
        hid = _str_field(body, "id").strip()
        if hid and who.role == "admin":
            U.need_host_manage(who, hid)

    def _api_fleet_register(self, act: str, body: dict, who: U.Ident) -> None:
        # 一键登记未登记运行中 SCM 作业为组内服务器（#1100）：仅内网管理员，严格 admin=True, lan=True
        raw_jid = body.get("job_id")
        if raw_jid is None or isinstance(raw_jid, bool) or not isinstance(raw_jid, (str, int)):
            raise U.Denied(400, "job_id 须为非空字符串或整数")
        for k in ("holder", "id"):
            v = body.get(k)
            if v is not None and not isinstance(v, str):
                raise U.Denied(400, f"{k} 要是字符串")
        self._guard_new_host_id(body, who)
        out = FO.register_unlisted_server(
            str(raw_jid).strip(),
            who.name,
            holder=_str_field(body, "holder").strip() or None,
            server_id=_str_field(body, "id").strip() or None,
        )
        self.board.overview.wake_dirty()
        log(f"平台登记：{out['id']}（持有人 {out['holder']}，作业 {out['job']}，{out['ssh']}:{out['port']}，操作人 {who.name}）")
        return self._json(200, out)

    def _api_fleet_adopt(self, act: str, body: dict, who: U.Ident) -> None:
        # 一键纳管未登记运行中 SCM 作业为自用主机（#890/#1100）：仅内网管理员，严格 admin=True, lan=True
        raw_jid = body.get("job_id")
        if raw_jid is None or isinstance(raw_jid, bool) or not isinstance(raw_jid, (str, int)):
            raise U.Denied(400, "job_id 须为非空字符串或整数")
        for k in ("id", "label"):
            v = body.get(k)
            if v is not None and not isinstance(v, str):
                raise U.Denied(400, f"{k} 要是字符串")
        self._guard_new_host_id(body, who)
        out = FO.adopt_unlisted(
            str(raw_jid).strip(),
            who.name,
            host_id=_str_field(body, "id").strip() or None,
            label=_str_field(body, "label").strip() or None,
        )
        self.board.overview.wake_dirty()
        log(f"平台纳管：{out['id']}（作业 {out['job']}，{out['ssh']}:{out['port']}，操作人 {who.name}）")
        return self._json(200, out)

    def _api_agent_sync(self, act: str, body: dict, who: AG.AgentIdent) -> None:
        res, wake_ov, wake_ps = AG.sync(
            who.host_id,
            body,
            instance_id=who.instance_id,
            token_hash=who.token_hash,
        )
        if wake_ov:
            self.board.overview.wake.set()
        for pid in wake_ps:
            if p := self.board.projects.get(pid):
                p.wake.set()
        return self._json(200, res)

    def _api_agent_ack(self, act: str, body: dict, who: AG.AgentIdent) -> None:
        return self._json(200, AG.ack(who.host_id, body, instance_id=who.instance_id))

    def _api_hosts_external_add(self, act: str, body: dict, who: U.Ident) -> None:
        self._guard_new_host_id(body, who)
        out = EH.add_external(body, who, entry_kind=self.entry, base_url=self._req_base_url())
        self.board.overview.wake_dirty()
        log(f"外部主机：{who.name} 添加了 {out['host']['id']}")
        return self._json(201, out)

    def _api_hosts_external_act(self, act: str, body: dict, who: U.Ident) -> None:
        em = EXT_HOST_ACT.fullmatch("/api/" + act)
        if not em:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        hid, what = unquote(em[1]), em[2]
        if what == "test":
            return self._json(200, EH.test_external(hid, who))
        if what == "token":
            out = EH.token_external(hid, who, rotate=bool(body.get("rotate")), base_url=self._req_base_url())
            if out.get("rotated"):
                log(f"外部主机：{who.name} 轮换了 {hid} 的 Agent 令牌")
            return self._json(200, out)
        out = EH.key_external(hid, who, rotate=bool(body.get("rotate")))
        if body.get("rotate"):
            log(f"外部主机：{who.name} 轮换了 {hid} 的专用密钥")
        return self._json(200, out)

    def _api_admin_deploy(self, act: str, body: dict, who: U.Ident) -> None:
        out = DP.apply(body.get("bundle"))  # pyright: ignore[reportGeneralTypeIssues]  缺少 bundle 时由 deploy.apply 拒绝
        log(f"部署由 {who.name} 发起：{out['msg']}")
        return self._json(200, out)

    def _api_deploy_restart(self, act: str, body: dict, who: U.Ident) -> None:
        DP.local_restart(body.get("action", ""), body.get("request_id", ""))
        return self._json(200, {"ok": True})

    def _api_deploy_tell(self, act: str, body: dict, who: U.Ident) -> None:
        commit = body.get("commit")
        if not isinstance(commit, str) or not commit.strip() or len(commit.strip()) > 64 or "\x00" in commit:
            raise U.Denied(400, "commit 要是 1 到 64 字的非空字符串")
        commits = _strings(body, "commits")
        files = _strings(body, "files")
        restart = body.get("restart")
        worker = body.get("worker")
        if restart not in (None, False, True) or worker not in (None, False, True):
            raise U.Denied(400, "restart 与 worker 要是布尔值")
        projects = None if body.get("projects") is None else _strings(body, "projects")
        out = DP.tell_sessions(commit.strip(), commits, files, restart=restart, worker=worker, projects=projects)
        if out["notified"]:
            self.board.overview.wake.set()
        log(f"部署通知（{who.name}）：{out['msg']}")
        return self._json(200, out)

    def _get_announcements(self, who: U.Ident, path: str) -> None:
        data = AN.announcements_view(who, _now())
        if "announcements_all" in data:
            data["all"] = data.pop("announcements_all")
        return self._json(200, data)

    def _api_announcements(self, act: str, body: dict, who: U.Ident) -> None:
        return self._json(200, AN.change(who, act.partition("/")[2] or "add", body))

    def _api_admin_tell(self, act: str, body: dict, who: U.Ident) -> None:
        LS.need("向实验会话发送提醒")
        project = body.get("project")
        if not isinstance(project, str) or not project.strip() or "\x00" in project:
            raise U.Denied(400, "project 要是非空字符串")
        project = project.strip()
        if err := A.unknown_project(project, require=True):
            raise U.Denied(404, err)
        raw_msg = body.get("msg")
        if not isinstance(raw_msg, str) or "\x00" in raw_msg:
            raise U.Denied(400, "msg 要是 1 到 1000 字的非空字符串")
        text = raw_msg.strip()
        if not text or len(text) > 1000:
            raise U.Denied(400, "msg 要是 1 到 1000 字的非空字符串")
        sent = tell(project, "admin", text, src=f"管理员（{who.name}）")
        if p := self.board.projects.get(project):
            p.wake.set()
        self.board.overview.wake.set()
        log_events([{"kind": "admin_tell", "project": project, "by": who.name,
                     "msg": f"管理员（{who.name}）向项目 {project} 发送定向提醒", "detail": sent}])
        log(f"定向提醒（{who.name} → {project}）：{text[:80]}")
        return self._json(200, {"ok": True, "project": project, "msg": sent})

    def _api_ephemeral_push(self, act: str, body: dict, who: U.Ident) -> None:
        res, wake = EP.push(body, who=who.name, who_role=who.role, viewer=who)
        pid = res.pop("project", None)
        if wake:
            if pid and (p := self.board.projects.get(pid)):
                p.wake.set()
            self.board.overview.wake.set()
        return self._json(200, res)

    def _api_ephemeral_register(self, act: str, body: dict, who: U.Ident) -> None:
        # 旧 CLI 预注册和远端旧 Agent 都不发 kind。托管池由 provider 在校验卡槽后直接注册，
        # 公开请求中的 colab_pool 不能作为托管凭据。
        kind = body.get("kind")
        if not isinstance(kind, str) or kind.strip().lower() in ("", "colab") or body.get("colab_pool") is not None:
            return self._json(410, {"error": EP.COLAB_LAUNCH_RETIRED, "code": "colab_launch_retired"})
        res, wake = EP.register_agent(body, who=who.name, who_role=who.role, viewer=who)
        pid = res.get("project")
        if wake:
            if pid and (p := self.board.projects.get(pid)):
                p.wake.set()
            self.board.overview.wake.set()
        return self._json(200, res)

    def _api_ephemeral_colab(self, act: str, body: dict, who: U.Ident) -> None:
        wake: list[str] = []
        colab = EP.save_colab(who.name, body, wake=wake)
        if wake:
            for pid in dict.fromkeys(wake):
                if p := self.board.projects.get(pid):
                    p.wake.set()
            self.board.overview.wake.set()
        return self._json(200, {"ok": True, "colab": colab, "online_count": colab["online_count"]})

    def _api_colab_public(self, act, body, who):
        from .colab_pool import contributions
        if act == "colab/provider/public":
            result = contributions.run(who.pool_id, body, provider_id=who.provider_id)
        else:
            result = contributions.run(unquote(act.split("/")[-2]), body, who=who)
        self.board.overview.wake.set()
        return self._json(200, result, cache="private, no-store")

    def _api_colab_pool_config(self, act: str, body: dict, who: U.Ident) -> None:
        path = "/api/" + act
        m = COLAB_POOL_POLICY_PATH.fullmatch(path)
        if m and set(body) != {"public_policy"}:
            return self._json(400, {"error": "请只提供 public_policy"})
        m = m or COLAB_POOL_CONFIG_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        pool = CLP.update_pool_config(unquote(m[1]), body, who=who)
        self.board.overview.wake.set()
        return self._json(200, {"ok": True, "pool": pool})

    def _api_colab_drive_oauth_client(self, act: str, body: dict, who: U.Ident) -> None:
        try:
            summary = DO.save_board_client(body, updated_by=who.name)
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        except ValueError as x:
            return self._json(400, {"error": str(x)})
        log(f"团队 Google Drive OAuth 客户端配置已更新（{who.name}，{summary['client_id_masked']}）")
        return self._json(200, {"ok": True, **summary}, cache="private, no-store")

    def _api_colab_pool_member_add(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_MEMBER_ADD_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        member = _str_field(body, "user") or _str_field(body, "member")
        invite = CLP.add_member(unquote(m[1]), member, who=who)
        self.board.overview.wake.set()
        return self._json(200, {"ok": True, **invite})

    def _api_colab_pool_member_remove(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_MEMBER_RM_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        member = _str_field(body, "user") or _str_field(body, "member")
        pool = CLP.remove_member(unquote(m[1]), member, who=who)
        self.board.overview.wake.set()
        return self._json(200, {"ok": True, "pool": pool})

    def _api_colab_pool_drive(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_DRIVE_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        if "drive_summary" in body:
            raw_sum = body["drive_summary"]
            if not isinstance(raw_sum, dict):
                return self._json(400, {"error": "drive_summary 须为 JSON 对象"})
            summary = raw_sum
        else:
            summary = body
        saved = CLP.save_drive_summary(unquote(m[1]), summary, who=who)
        self.board.overview.wake.set()
        return self._json(200, {"ok": True, "drive_summary": saved})

    def _api_colab_pool_provider_token(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_PROVIDER_TOKEN_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        pid = CLP.need_pool_owner(unquote(m[1]), who)
        action = str(body.get("action") or "issue").strip().lower()
        if action == "revoke":
            revoked = AG.revoke_provider_token(pid, by=who.name)
            self.board.overview.wake.set()
            return self._json(200, {"ok": True, "pool_id": pid, "revoked": revoked})
        if action not in ("issue", "rotate"):
            return self._json(400, {"error": f"不支持的令牌动作：{action!r}"})
        CLP.ensure_pool(CLP.colab_pool_owner(pid) or who.name)
        raw, summary = AG.issue_provider_token(
            pid, who.name, label=_str_field(body, "label"), rotate=(action == "rotate" or bool(body.get("rotate"))),
        )
        self.board.overview.wake.set()
        return self._json(200, {"ok": True, "pool_id": pid, "token": raw, "info": summary})

    def _api_colab_pool_adopt(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_ADOPT_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        sname = _str_field(body, "session_name") or _str_field(body, "session")
        res = CLP.adopt_manual_session(
            unquote(m[1]), sname, who=who, endpoint=body.get("endpoint"),
            host_id=_str_field(body, "host_id") or None,
            instance_id=_str_field(body, "instance_id") or None,
        )
        self.board.overview.wake.set()
        return self._json(200, res)

    def _api_colab_pool_grab(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_GRAB_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        pid, sub = unquote(m[1]), m[2]
        if sub == "settings":
            res = CLP.update_colab_grab_settings(pid, body, who=who)
        else:
            tid = _str_field(body, "id") or _str_field(body, "task_id")
            res = CLP.control_colab_grab_task(pid, sub, tid, who=who, reason=_str_field(body, "reason") or None)
        self.board.overview.wake.set()
        return self._json(200, res)

    def _api_colab_pool_manual_stop(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_MANUAL_STOP_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        res = CLP.stop_manual_session(unquote(m[1]), body.get("session_name", ""), endpoint=body.get("endpoint"), who=who)
        self.board.overview.wake.set()
        return self._json(200, res)

    def _api_colab_pool_release_card(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_RELEASE_CARD_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        res = CLP.release_warm_card(
            unquote(m[1]),
            session_name=_str_field(body, "session_name") or _str_field(body, "session") or None,
            host_id=_str_field(body, "host_id") or None,
            who=who,
        )
        self.board.overview.wake.set()
        return self._json(200, res)

    def _api_colab_pool_sync(self, act: str, body: dict, who: U.Ident) -> None:
        m = COLAB_POOL_SYNC_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        res = CLP.request_provider_sync(unquote(m[1]), who=who)
        self.board.overview.wake.set()
        return self._json(200, res)

    def _client_version(self) -> tuple[str | None, str | None]:
        running = DP.RUNNING["commit"]
        return running, DI.client_status(self.headers.get(CLIENT_HEADER), running, self.board.min_client_commit)

    def _api_colab_provider_heartbeat(self, act: str, body: dict, who: AG.ProviderIdent) -> None:
        res = CLP.handle_provider_heartbeat(who.pool_id, body, provider_id=who.provider_id)
        self.board.overview.wake.set()
        running, status = self._client_version()
        return self._json(200, {**res, "commit": running, "client_status": status})

    def _api_colab_provider_ack(self, act: str, body: dict, who: AG.ProviderIdent) -> None:
        res = CLP.handle_provider_ack(who.pool_id, body, provider_id=who.provider_id)
        self.board.overview.wake.set()
        return self._json(200, res)

    def _api_ephemeral_cleanup(self, act: str, body: dict, who: U.Ident) -> None:
        owned = U.admin_projects(who) if who.role == "admin" else U.access(who).projects
        res = EP.cleanup(
            host_id=body.get("host_id"),
            project=body.get("project"),
            who=who.name,
            who_role=who.role,
            owned_projects=owned, viewer=who,
            confirm_released=bool(body.get("confirm_released")),
            instance_id=body.get("instance_id"),
        )
        if res.get("removed"):
            for pid in res.get("projects") or []:
                if p := self.board.projects.get(pid):
                    p.wake.set()
            self.board.overview.wake.set()
            log(f"临时主机：{who.name} 清理已结束记录 {','.join(res['removed'])}")
        return self._json(200, res)

    def _api_ephemeral_stop(self, act: str, body: dict, who: U.Ident) -> None:
        esm = EPHEMERAL_STOP_PATH.fullmatch("/api/" + act)
        if not esm:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        hid = unquote(esm[1])
        res = EP.request_stop(hid, who=who.name, viewer=who, instance_id=_str_field(body, "instance_id") or None)
        pid = res.get("project")
        if pid and (p := self.board.projects.get(pid)):
            p.wake.set()
        self.board.overview.wake.set()
        log(f"临时主机：{who.name} 下发远程停止 {hid}")
        return self._json(200, res)

    def _api_queue_add(self, act: str, body: dict, who: U.Ident) -> None:
        lines = body.get("lines")
        if isinstance(body.get("line"), str) and lines is None:
            lines = [body["line"]]
        proj, host, jobs = _str_field(body, "project"), _str_field(body, "host"), _str_field(body, "jobs")
        res = QCTL.add_jobs(
            who, proj.strip(), host.strip(), jobs.strip(),
            lines, root=_str_field(body, "root").strip() or None, before=_str_field(body, "before").strip() or None, snap=snapshot(),  # pyright: ignore[reportGeneralTypeIssues]  缺少任务行时由 add_jobs 校验
        )
        self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：add {proj} {host}:{jobs} +{len(res.get('added') or [])}")
        return self._json(200, res)

    def _api_queue_rm(self, act: str, body: dict, who: U.Ident) -> None:
        jnames = _queue_job_names(body)
        force = _queue_bool(body, "force")
        cascade_after = _queue_bool(body, "cascade_after")
        dry_run = _queue_bool(body, "dry_run")
        proj, host, jobs = _str_field(body, "project"), _str_field(body, "host"), _str_field(body, "jobs")
        job_id = body.get("job_id")
        if job_id is not None and type(job_id) is not int:
            raise U.Denied(400, "job_id 须为整数")
        res = QCTL.rm_jobs(
            who, proj.strip(), host.strip(), jobs.strip(),
            jnames, job_id=job_id, cascade_after=cascade_after, dry_run=dry_run, force=force,  # pyright: ignore[reportGeneralTypeIssues]  未传任务名时由 rm_jobs 校验
            root=_str_field(body, "root").strip() or None, snap=snapshot(),
        )
        if not dry_run:
            self.board.overview.wake.set()
        tag = "rm(dry-run)" if dry_run else "rm"
        log(f"队列 API（{who.name}）：{tag} {proj} {host}:{jobs} -{len(res.get('removed') or [])}")
        return self._json(200, res)

    def _api_queue_move(self, act: str, body: dict, who: U.Ident) -> None:
        jnames = _queue_job_names(body)
        proj = _str_field(body, "project")
        fh, fj = _str_field(body, "from_host"), _str_field(body, "from_jobs")
        th, tj = _str_field(body, "to_host"), _str_field(body, "to_jobs")
        res = QCTL.move_jobs(
            who, proj.strip(), fh.strip(), fj.strip(), th.strip(), tj.strip(), jnames,  # pyright: ignore[reportGeneralTypeIssues]  未传任务名时由 move_jobs 校验
            from_root=_str_field(body, "from_root").strip() or None,
            to_root=_str_field(body, "to_root").strip() or None,
            before=_str_field(body, "before").strip() or None,
            snap=snapshot(),
        )
        self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：move {proj} {fh}:{fj} -> {th}:{tj} ({len(res.get('moved') or [])})")
        return self._json(200, res)

    def _api_queue_par(self, act: str, body: dict, who: U.Ident) -> None:
        proj, host, jobs = _str_field(body, "project"), _str_field(body, "host"), _str_field(body, "jobs")
        res = QCTL.set_par(
            who, proj.strip(), host.strip(), jobs.strip(),
            body.get("par"), per_host=_queue_per_host(body), root=_str_field(body, "root").strip() or None, snap=snapshot(),
        )
        self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：par {proj} {host}:{jobs} {res.get('old_par')}->{res.get('par')}")
        return self._json(200, res)

    def _api_queue_new(self, act: str, body: dict, who: U.Ident) -> None:
        raw_par = body.get("par")
        proj = _str_field(body, "project")
        env_from = _str_field(body, "env_from")
        res = QCTL.new_queue(
            who, proj.strip(), _str_field(body, "host").strip(), _str_field(body, "jobs").strip(),
            root=_str_field(body, "root").strip() or None,
            par=1 if raw_par is None else raw_par, per_host=_queue_per_host(body), pools=body.get("pools"),
            env_from=(env_from if env_from.strip() else None), gpu=body.get("gpu"),
            stop=_str_field(body, "stop").strip() or None,
            snap=snapshot(),
        )
        self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：new {proj} {res.get('host')}:{res.get('jobs')} par={res.get('par')}")
        return self._json(200, res)

    def _api_queue_kill(self, act: str, body: dict, who: U.Ident) -> None:
        proj = _str_field(body, "project")
        res = QCTL.kill_job(
            who, proj.strip(), _str_field(body, "host").strip(), _str_field(body, "job").strip(),
            requeue=_queue_bool(body, "requeue"),
            release=_queue_bool(body, "release"),
            attempt_id=_str_field(body, "attempt_id") or None,
            root=_str_field(body, "root").strip() or None,
            snap=snapshot(),
        )
        self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：kill {proj} {res.get('host')}:{res.get('job')} pid={res.get('pid')} requeue={bool(res.get('requeue'))} release={bool(res.get('release'))}")
        return self._json(200, res)

    def _api_queue_retry(self, act: str, body: dict, who: U.Ident) -> None:
        jnames = _queue_job_names(body)
        proj, host, jobs = _str_field(body, "project"), _str_field(body, "host"), _str_field(body, "jobs")
        p = self.board.projects.get(proj.strip())
        try:
            res = QCTL.retry_jobs(
                who, proj.strip(), host.strip(), jobs.strip(),
                jnames, all_failed=_queue_bool(body, "all_failed"), force=_queue_bool(body, "force"),
                root=_str_field(body, "root").strip() or None, snap=snapshot(),
            )
        except QCTL.QueueError as e:
            # 远端可能已放行部分任务。没有确切回执时只能唤醒采集，由探针确认。
            if e.maybe or e.code == 503:
                if p:
                    p.wake.set()
                self.board.overview.wake.set()
            raise
        try:
            if p and res.get("retried"):
                WT.reset_retried(p.out, res)
        except (OSError, ValueError):
            # 重跑已经提交。保留成功回执和旧账本，采集恢复后再按真实尝试对账。
            res["state_warning"] = "重跑已生效，告警记录未能更新，请检查项目状态文件，勿重复提交"
        finally:
            if p and res.get("retried"):
                p.wake.set()
            self.board.overview.wake.set()
        log(f"队列 API（{who.name}）：retry {proj} {host}:{jobs} {len(res.get('retried') or [])} all_failed={bool(res.get('all_failed'))}"
            + (f" force={len(res.get('forced') or [])}" if res.get("forced") else ""))
        return self._json(200, res)

    def _api_report(self, act: str, body: dict, who: U.Ident) -> None:
        title = _report_text(body, "title", "现象", 200, required=True)
        evidence = _report_text(body, "evidence", "证据", 12000, required=True)
        pid = _report_text(body, "project", "项目", 128)
        hid = _report_text(body, "host", "主机", 128)
        rkind = body.get("kind")
        if rkind in (None, ""):
            rkind = None
        elif not isinstance(rkind, str) or rkind not in REPORT_KINDS:
            raise U.Denied(400, f"问题分类只能是 {'、'.join(REPORT_KINDS)}")
        occurred = body.get("occurred")
        if occurred is not None and (type(occurred) not in (int, float) or not 0 <= occurred <= time.time() + 300):
            raise U.Denied(400, "发生时刻要是已过去的时刻")
        try:
            rid = report(who.name, title, evidence, pid, hid, occurred, capped=who.role != "admin", report_kind=rkind)
        except ReportQuota as x:
            raise U.Denied(429, str(x)) from x
        return self._json(201, {"rc": 0, "out": i18n.t("cli.report", self._lang, id=rid), "report_id": rid})

    def _api_report_triage(self, act: str, body: dict, who: U.Ident) -> None:
        LS.need("标记问题报告处置状态")
        if body.get("report_ids") is not None:              # 一次标多份（#657：labmon report triage 给多个编号）
            rids = [x.strip() for x in _strings(body, "report_ids")]
            if not 1 <= len(rids) <= REPORT_BATCH or any(not x or len(x) > 80 for x in rids):
                raise U.Denied(400, f"report_ids 要是 1 到 {REPORT_BATCH} 个报告编号")
        else:
            rids = [(_report_text(body, "report_id", "报告编号", 80, required=True) or "").strip()]
        status = body.get("status")
        if not isinstance(status, str) or status not in REPORT_TRIAGE_STATUSES:
            raise U.Denied(400, f"处置状态只能是 {'、'.join(REPORT_TRIAGE_STATUSES)}")
        raw_note = body.get("note")
        note = None if raw_note in (None, "") else _report_text(body, "note", "说明", 200)
        issue = body.get("issue")
        if issue is not None and (type(issue) is not int or not 1 <= issue <= 10**7):
            raise U.Denied(400, "关联单号要是正整数")
        try:
            tr = triage_report(rids, status, by=who.name, note=note, issue=issue)
        except LookupError as x:
            raise U.Denied(404, str(x)) from x
        rids = list(dict.fromkeys(rids))
        what = rids[0] if len(rids) == 1 else f"{len(rids)} 份"
        log(f"问题报告处置：{what} -> {status}（{who.name}）")
        return self._json(200, {"rc": 0, "out": i18n.t("cli.triage", self._lang, id=what if self._lang == "zh-CN" or len(rids) == 1 else len(rids),
                                                  status=i18n.t("cli." + status, self._lang)),
                                "report_id": rids[0], "report_ids": rids, "triage": tr,
                                "reports_summary": report_summary(see=lambda e: U.can_see_report(who, e))})

    def _api_report_advance(self, act: str, body: dict, who: U.Ident) -> None:
        # 回执自动推进（#657，records.advance_reports）：fixed 由总控等待按已关闭的公开单号调（reports 作用域），
        # deployed 由部署脚本在服务核对通过后调（deploy 作用域、只在内网入口）；仅 deployed 回未分诊摘要
        to = act.split("/")[1]
        if to == "fixed":
            issues = body.get("issues")
            if (not isinstance(issues, list) or len(issues) > REPORT_FIXED_LIMIT
                    or any(type(n) is not int or not 1 <= n <= 10**7 for n in issues)):
                raise U.Denied(400, "issues 要是正整数列表")
            res = advance_reports("fixed", by=who.name, issues=issues)
        else:
            before = body.get("before")
            if type(before) not in (int, float) or not 0 < cast(float, before) <= time.time() + 300:
                raise U.Denied(400, "before 要是已过去的时刻（epoch 秒）")
            res = advance_reports("deployed", by=who.name, before=before)
        n = len(res["advanced"])
        if n:
            log(f"问题报告自动推进：{n} 份 -> {to}（{who.name}）")
        reply = {"rc": 0, "advanced": n, "pending": res["pending"], "stale": res["stale"],
                 "out": i18n.t("cli.advance", self._lang, n=n, status=i18n.t("cli." + to, self._lang))}
        if to == "deployed":
            reply["unhandled"] = [{"report_id": h["report_id"], "reporter": h["reporter"], "t": h["t"]} for h in res["unhandled"]]
        return self._json(200, reply)

    def _api_wait(self, act: str, body: dict, who: U.Ident) -> None:
        try:
            self.connection.settimeout(None)       # labmon wait 长轮询期间取消空闲读超时，防止误杀（#518）
        except OSError:
            pass
        delivered = False

        def send_resp(res: WT.WaitResult) -> None:
            nonlocal delivered
            delivered = True
            running, status = self._client_version()
            cli = self.headers.get(CLIENT_HEADER)
            extra_skill = {"skill_changes": changes} if (status in ("outdated", "below_minimum") and (changes := DI.skill_diff_commits(cli, running))) else {}
            b_urls = self._board_urls_info()
            pub_urls = {"lan": b_urls["lan"], "public": b_urls["public"], "public_exact": b_urls["public_exact"]}
            try:
                hint = wait_hint.poll(proj, who)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                hint = None  # 可选提示不能打断告警投递
            self._json(200, {**res, **({"alt_hint": hint} if hint else {}), **A.announcement_fields(who), "commit": running, "client_status": status, "board_urls": pub_urls, **extra_skill})
            self.wfile.flush()

        try:
            jobs = _strings(body, "jobs")
            extra = body.get("extra")
            if extra is not None and not isinstance(extra, dict):
                raise U.Denied(400, "extra 要是对象")
            proj = _str_field(body, "project")
            rid_s = _str_field(body, "rid")
            rid = json.dumps([who.key, proj, jobs, rid_s]) if rid_s else None
            r = WT.wait(proj, jobs, body.get("watch") if isinstance(body.get("watch"), dict) else None,
                        _number(body, "hold") or 0, {str(k): str(v) for k, v in (extra or {}).items()}, rid,
                        account=None if who.role == "admin" else who.name,
                        session=_str_field(body, "session")[:64] or None, take=body.get("take") is True, who=who.name,
                        wid=_str_field(body, "wid")[:64] or None, stop_ev=self.board.shutdown_ev,
                        on_deliver=send_resp)
        except WT.AccountBusy as x:
            return self._json(429, {"error": str(x)})
        except WT.Busy as x:
            return self._json(503, {"error": str(x)})
        if not delivered:
            send_resp(r)

    def _sync_acked_no_work_overview(self, pid: str, out_dir: Path) -> None:
        """确认收起 no_work:* 提醒后即时同步全局快照中对应项目的告警摘要并失效响应缓存。"""
        proj_snap = load_json(out_dir / "snapshot.json", None)
        glob_path = state_dir() / "snapshot.json"
        if isinstance(proj_snap, dict) and isinstance(proj_snap.get("alerts"), list) and glob_path.is_file():
            summary = _project_alert_summary(proj_snap["alerts"])
            with _state_lock(glob_path):
                glob_snap = load_json(glob_path, None)
                projs = glob_snap.get("projects") if isinstance(glob_snap, dict) else None
                if isinstance(glob_snap, dict) and isinstance(projs, list):
                    changed = False
                    for entry in projs:
                        if isinstance(entry, dict) and entry.get("id") == pid:
                            entry.pop("alert_items", None)
                            entry.pop("pool_alerts", None)
                            entry.update(summary)
                            changed = True
                    if changed:
                        save_json(glob_path, glob_snap)
        with _RESP_CACHE_LOCK:
            _OVERVIEW_CACHE.clear()
            _HTML_CACHE.clear()
            _PROJ_SNAP_CACHE.clear()
            _PROJ_VIEW_CACHE.clear()

    def _api_project_ack_no_work(self, act: str, body: dict, who: U.Ident) -> None:
        LS.need("确认完工提醒")
        m = PROJECT_ACK_NO_WORK_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        pid = unquote(m[1])
        PJ.require(pid)
        self.guard()
        raw_key = body.get("key")
        if raw_key is not None and not isinstance(raw_key, str):
            raise U.Denied(400, "key 必须是字符串")
        proj = self.board.projects.get(pid)
        out_dir = proj.out if proj is not None else PJ.out_dir(pid)
        try:
            acked_key = WT.ack_pending_no_work(pid, out_dir, raw_key or "", who=who.name)
        except ValueError as x:
            raise U.Denied(400, str(x)) from x
        if acked_key:
            self._sync_acked_no_work_overview(pid, out_dir)
            self.board.overview.wake.set()
            if proj is not None:
                proj.wake.set()
            log(f"项目：{who.name} 确认了 {pid} 的完工提醒（{acked_key}）")
        return self._json(200, {"ok": True, "key": acked_key})

    def _api_project_check(self, act: str, body: dict, who: U.Ident) -> None:
        m = PROJECT_CHECK_PATH.fullmatch("/api/" + act)
        if not m:
            return self._json(404, {"error": f"不认识的动作 {act}"})
        may = lambda hid: U.may_host(who, hid)
        running = DP.RUNNING["commit"]
        extra_skill = {"skill_changes": changes} if (changes := self._client_skill_changes(running)) else {}
        result = A.check(unquote(m[1]), _str_field(body, "text"), may, probe=bool(body.get("probe")))
        return self._json(200, {**A.announcement_fields(who), **i18n.cli_response(result, self._lang), "commit": running, **extra_skill})

    def _api_worker(self, act: str, body: dict, who: U.Ident) -> None:
        sub = act[len("worker/"):]
        args = _worker_args(sub, body)
        host = _str_field(body, "host")
        if sub in ("start", "stop", "limit") and host:
            U.need_host_manage(who, host)
        may = lambda hid: U.may_host(who, hid)
        if sub == "reset-hist":
            all_tags, dur = bool(body.get("all_tags")), body.get("dur", False)
            r = A.reset_hist(host, body.get("project") or None, body.get("tag") or None, body.get("name") or None,
                             all_tags=all_tags, dur=dur, may=may, who=who)
            what = f"worker reset-hist {host} project={_str_field(body, 'project')} tag={_str_field(body, 'tag')} name={_str_field(body, 'name')} all_tags={all_tags} dur={dur}"
        else:
            op_ctx = DP.track_worker_op(host, sub) if sub in ("start", "stop") else nullcontext()
            with op_ctx:
                r = A.worker(sub, host, args, body.get("gpus") or None, project=body.get("project") or None,
                             stop=body.get("stop") or None, own=who.role != "admin" or sub in ("add", "rm"), lst=bool(body.get("list")),
                             may=may, who=who, par=body.get("par"), per_host=_queue_per_host(body), pools=body.get("pools"),
                             cache=bool(body.get("cache")), scratch=bool(body.get("scratch")),
                             dry_run=bool(body.get("dry_run")), yes=bool(body.get("yes")))
            what = f"worker {sub} {host} {' '.join(args)}"
            if sub in ("add", "rm", "start", "stop", "limit") and r.get("rc") == 0:
                self.board.overview.wake_dirty()
        return self._cli_done(who, what, r, silent=act in ("worker/status", "worker/fit"))

    def _api_crash_hold(self, act: str, body: dict, who: U.Ident) -> None:
        target = _str_field(body, "target")
        result = A.crash_hold(who, target, _strings(body, "hosts"), _str_field(body, "id"), act.endswith("/extend"))
        self._cli_done(who, f"{act} {target}", result)

    def _api_target_override(self, act: str, body: dict, who: U.Ident) -> None:
        target = body.get("target")
        pause = act == "override/target-pause"
        fields = {"target", "until", "allow_projects", "reason"} if pause else {"target"}
        if not isinstance(target, str) or not target or set(body) - fields:
            raise U.Denied(400, "请指定目标，只可附带到期时间、放行项目和原因")
        reason = _report_text(body, "reason", "暂停原因", 200) if body.get("reason") != "" else ""
        result = A.target_override(who, target, pause, _number(body, "until"),
                                   _strings(body, "allow_projects"), reason or "")
        self.board.overview.wake.set()
        self._cli_done(who, f"{act} {target}", result)

    def _api_override(self, act: str, body: dict, who: U.Ident) -> None:
        verb = act[len("override/"):]
        now = body.get("now", False)
        if not isinstance(now, bool):
            raise U.Denied(400, "now 要是布尔值")
        hosts = _strings(body, "hosts")
        target = _str_field(body, "target")
        if verb in ("drain", "undrain") and target:
            U.need_host_manage(who, target)
        elif hosts:
            try:
                exp_hosts, draining_hosts, _ = QCTL.expand_override_hosts(who, target, hosts, verb=verb)
            except QCTL.QueueError:
                exp_hosts, draining_hosts = None, set()
            if exp_hosts is not None:
                for h in exp_hosts:
                    if h not in draining_hosts:
                        U.need_host(who, h)
        allowed = None
        if verb == "pause" and now and not hosts:
            allowed = [str(h["id"]) for h in A.controllable_hosts_for_project(who, target)]
        r = A.override(verb, target, hosts or None, _number(body, "until"), now, immediate_hosts=allowed,
                       by=who.name, check=self.guard, own=who.role != "admin", who=who)
        return self._cli_done(who, f"{verb} {target}", r)

    def _api_project_init(self, act: str, body: dict, who: U.Ident) -> None:
        name = body.get("name") or None
        if name is not None and not isinstance(name, str):
            raise U.Denied(400, "项目目录名称要是单个目录名")
        host = _str_field(body, "host")
        r = A.project_init(host, name, who=who)
        return self._cli_done(who, f"project init {host} {_str_field(body, 'name')}", r)

    def _api_borrow(self, act: str, body: dict, who: U.Ident) -> None:
        sid = _str_field(body, "id")
        U.need_host_manage(who, sid)
        r = A.borrow(sid, _number(body, "until"), body.get("for") or None, body.get("from") or None, bool(body.get("away")), account=who.name)
        return self._cli_done(who, f"borrow {sid}", r)

    def _get_host_maint(self, who: U.Ident, path: str) -> None:
        hid = parse_qs(urlsplit(self.path).query).get("id", [""])[0].strip()
        if not hid:
            raise U.Denied(400, "需要主机 id")
        with HOSTS_LOCK:
            U.need_host_manage(who, hid)
            h = next((x for x in active_hosts() if x["id"] == hid), None)
            if not h:
                raise U.Denied(404, "没有这台在用主机")
            now = _now()
            host = next((x for x in snapshot().get("hosts", []) if x["id"] == hid), {})
            return self._json(200, {"maintenance": HM.detail(h, host, now)})

    def _api_host_maint(self, act: str, body: dict, who: U.Ident) -> None:
        sub = act.rsplit("/", 1)[-1]
        hid = body.get("id")
        allowed = {"id"}
        if sub in ("schedule", "start"):
            allowed.add("action")
        if sub == "schedule":
            allowed.update(("at", "until"))
        if not isinstance(hid, str) or not hid.strip() or body.keys() - allowed:
            raise U.Denied(400, "需要主机 id 且只能传维护参数")
        hid = hid.strip()
        self._guard(lambda host=None: U.need_host_manage(who, hid), [hid])
        action = body.get("action", "manual")
        if action not in HM.ACTIONS:
            raise U.Denied(400, "维护动作无效")
        try:
            if sub == "schedule":
                if any(type(body.get(k)) not in (float, int) for k in ("at", "until")):
                    raise U.Denied(400, "需填预约起止时间")
                start, end = _number(body, "at"), _number(body, "until")
                if not start or not end or not _now() < start < end <= start + 86400:
                    raise U.Denied(400, "预约须从未来开始且不超过一天")
                result = HM.schedule(hid, start=start, end=end, by=who.name, action=action, guard=self.guard)
            elif sub == "start":
                result = HM.begin(hid, by=who.name, action=action, guard=self.guard)
            else:
                fn = {"cancel": HM.cancel, "finish": HM.finish, "reset": HM.reset_breaker}[sub]
                result = fn(hid, by=who.name, guard=self.guard)
        except KeyError:
            raise U.Denied(404, "没有这台在用主机")
        self.board.overview.wake.set()
        return self._json(202, {"maintenance": result})

    def _api_host(self, act: str, body: dict, who: U.Ident) -> None:
        sub = act[len("host/"):]
        hid = _str_field(body, "id")
        if hid:
            U.need_host_manage(who, hid)
        r = A.host(sub, hid, _number(body, "at"), bool(body.get("now")), who=who)
        return self._cli_done(who, f"host {sub} {hid}", r)

    def _client(self, what: str) -> None:
        """由看板发客户端（#167，dist.py）：install.sh?base=<看板根地址> 一个装好命令行的 sh 脚本（嵌着 wheel、填好地址的 client.toml、[server] ca_cert 的 CA），
        wheel 只要包（labmon update）。base 是页面自己的地址（含反代的路径前缀）：要是 http(s) 地址、主机在这个入口认的 Host 里，才写进 client.toml。"""
        try:
            if what == "ephemeral.py":
                src = (C.HERE / "labmon_ephemeral.py").read_text(encoding="utf-8")
                pure_z = base64.b64encode(zlib.compress((C.HERE / "worker" / "pure.py").read_bytes(), 9)).decode("ascii")
                marker = "_EMBEDDED_PURE_Z: Optional[str] = None"
                if marker not in src:
                    raise RuntimeError("labmon_ephemeral.py 缺少 _EMBEDDED_PURE_Z 注入点")
                data = src.replace(marker, "_EMBEDDED_PURE_Z: Optional[str] = {!r}".format(pure_z), 1).encode("utf-8")
                return self._send(200, data, "text/x-python; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="labmon_ephemeral.py"'})
            if what == "agent.py":
                from .probe_source import standalone
                data = standalone("labmon_agent.py").encode("utf-8")
                return self._send(200, data, "text/x-python; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="labmon_agent.py"'})
            if what == "ca.crt":
                ca = server_conf()["ca_cert"]
                if not ca:
                    return self._json(404, {"error": "看板未配置内网 CA 证书（[server] ca_cert）"})
                try:
                    with open(ca, "rb") as f:
                        pem = f.read()
                except OSError as e:
                    return self._json(503, {"error": f"主机清单 [server] ca_cert 读不了：{e}"})
                data = DI.ca_cert(pem)
                return self._send(200, data, "application/x-pem-file", extra={"Content-Disposition": 'attachment; filename="labmon-ca.crt"'})
            if what == "wheel":
                name, data, commit = DI.wheel(DP.RUNNING["commit"])
                return self._send(200, data, "application/zip", extra={"Content-Disposition": f'attachment; filename="{name}"', COMMIT_HEADER: commit})
            base = parse_qs(urlsplit(self.path).query).get("base", [""])[0].strip()
            m = DI.parse_base(base)
            scheme = "https" if self.server.secure else "http"
            if not m or m[0] != scheme or not host_ok(m[1], 443 if scheme == "https" else 80, self.server.hosts):
                return self._json(400, {"error": "base 要是这个看板的根地址（http(s)://主机[:端口]/前缀/，主机在这个入口认的 Host 里）"})
            conf = server_conf()
            b_urls = board_urls(conf, lan_secure=self.board.secure)
            peer_base = b_urls["public"] if self.entry == "lan" else b_urls["lan"]
            need_ca = (self.entry == "lan" and scheme == "https") or (
                self.entry == "public" and bool(peer_base) and peer_base.startswith("https://")
            )
            ca = conf["ca_cert"] if need_ca else None
            pem = None
            if ca:
                try:
                    with open(ca, "rb") as f:
                        pem = f.read()
                except OSError as e:
                    return self._json(503, {"error": f"主机清单 [server] ca_cert 读不了：{e}"})
            kw = {"peer_base": peer_base} if peer_base else {}
            name, sh = DI.install_sh(base, pem, self.entry == "public", DP.RUNNING["commit"], **kw)
        except (DI.Unavailable, ConfigError) as e:
            return self._json(503, {"error": f"发不了客户端：{e}"})
        return self._send(200, sh, "text/plain; charset=utf-8", extra={"Content-Disposition": f'attachment; filename="{name}"'})

    def _probe(self, sid: str) -> None:
        try:
            cfg = F.conf()
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        if not cfg or sid not in {s["id"] for s in cfg["servers"]}:
            return self._json(404, {"error": f"组内服务器里没有 {sid}"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        self.board.fleet.tick(force=sid)
        snap = snapshot()
        return self._json(200, FV.view(snap.get("hosts") or [], cfg=cfg))

    def _fleet_pools_refresh(self, who: U.Ident) -> None:
        if self.entry != "lan" and not U.can_ops(who, self.entry):
            return self._json(403, {"error": "公网刷新平台资源池余量需开启账号的公网平台操作许可（命令行需 admin 令牌）"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        try:
            out = FO.refresh_pools()
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        return self._json(200, out)

    def _fleet_op(self, act: str, who: U.Ident) -> None:
        body = self._body()
        if body is None:
            return
        for hid in [body.get("id"), *(body["ids"] if isinstance(body.get("ids"), list) else [])]:
            if isinstance(hid, str) and hid.strip():
                U.need_host_manage(who, hid.strip())
        try:
            if act == "auto_config":                       # 看板 GUI 配置自动续租与异常停机自动拉起（#323）
                LS.need("修改自动运维设置")
                try:
                    saved = set_fleet_auto(body, by=who.name)
                except ConfigError as x:
                    return self._json(400, {"error": str(x)})
                self.board.overview.wake.set()
                log(f"自动运维设置（{who.name}）：auto_relogin={saved['auto_relogin']}({saved['auto_relogin_lead_h']}h/{saved['auto_relogin_cool_min']}m), "
                    f"auto_renew={saved['auto_renew']}({saved['auto_renew_h']}h/{saved['force_warn_min']}m/{saved['force_renew_min']}m, ignore_mine_lw={saved['auto_renew_ignore_mine_lw']}), "
                    f"auto_recover={saved['auto_recover']}({saved['auto_recover_min']}m/{saved['auto_recover_cool_min']}m)")
                return self._json(200, {**FO.view(lang=self._lang), "config": saved})
            cfg = F.conf()
            if not cfg:
                return self._json(404, {"error": "主机清单里没有 [fleet] 段"})
            if act == "reconnect" or act in FO.KINDS:
                if not L.check(force=True)["ok"]:
                    return self._json(409, {"error": OFFLINE})
            if act == "reconnect":                         # 无验证码一键恢复/重连平台（#917/#934）：在线态、退避态与熔断态均可重置并单次自动登录
                return self._json(200, FO.reconnect(cfg, account=who.name))
            if act == "skip_renew":                        # 单台按期切换「本期不续」豁免（#319）
                return self._json(200, FO.set_skip_renew(str(body.get("id") or ""), bool(body.get("skip")),
                                                         cfg=cfg, account=who.name))
            if act == "platform_fault":
                if not isinstance(body.get("marked"), bool):
                    return self._json(400, {"error": "marked 须为布尔值"})
                FO.set_host_fault(str(body.get("id") or ""), body["marked"], cfg=cfg)
                self.board.overview.wake.set()
                return self._json(200, {"ok": True})
            if act == "skip_recover":                      # 单台切换「不自动拉起」豁免（#321/#1096）
                if not isinstance(body.get("skip"), bool):
                    return self._json(400, {"error": "skip 须为布尔值"})
                res = FO.set_skip_recover(str(body.get("id") or ""), body["skip"], cfg=cfg, account=who.name)
                if not body["skip"]:
                    self.board.overview.wake.set()
                return self._json(200, res)
            if act == "remove":                            # 一键移除已确认平台停机的组内服务器登记（#1102）
                res = FO.remove_stopped_server(str(body.get("id") or ""), cfg=cfg, account=who.name)
                self.board.overview.wake.set()
                log(f"组内服务器移除已停机登记：{body.get('id')}（{who.name}）")
                return self._json(200, res)
            if act in FO.KINDS:
                kw = {}
                if act != "sync":
                    kw["ids"] = [str(x) for x in body.get("ids") or []]
                if act in ("renew", "off", "swap", "move", "merge"):  # 页面上确认过“会中断在跑的实验”的服务器
                    kw["ack"] = [str(x) for x in body.get("ack") or []]
                if act in ("swap", "open", "merge"):       # 新的使用人（合并多卡可省，默认主选机/本人自用机持有人）
                    kw["person"] = body.get("person")
                if act == "merge":
                    options = self._merge_options(body)
                    if options is None:
                        return
                    kw.update(options)
                if act in ("swap", "move", "open"):        # 规格（物理节点）：换人、开机可省（沿用原规格），换节点必选
                    kw["spec"] = body.get("spec")
                if act == "open":
                    kw["pool"] = body.get("pool")
                    if "gpus" in body:
                        kw["gpus"] = body.get("gpus")
                FO.start(act, cfg, account=who.name, **kw)
            elif act == "person":
                FB.set_person(str(body.get("name") or ""), *(None if body.get(k) is None else str(body[k]) for k in ("image", "run_cmd", "note")),
                              remove=bool(body.get("remove")), cfg=cfg, create=bool(body.get("create")))
            elif act == "defaults":
                FB.set_defaults(str(body.get("image") or ""), str(body.get("run_cmd") or ""))
            elif act == "disk":                            # 共享盘：一级目录归给谁、某人的提醒线
                try:
                    if "dir" in body:
                        DK.set_owner(str(body["dir"]), body.get("owner"), domain_id=body.get("domain"))
                    else:
                        DK.set_limit(str(body.get("name") or ""), body.get("limit"), domain_id=body.get("domain"))
                    _clear_disk_view_caches()
                except ValueError as x:
                    return self._json(409, {"error": str(x)})
            elif act == "guard":                           # 保活守护：一台的开关，或空闲多久开、开后盯多久
                F.set_guard(**({"sid": str(body["id"]), "on": bool(body.get("on"))} if body.get("id") else
                               {"idle_min": body.get("idle_min"), "watch_min": body.get("watch_min")}))
            elif act == "keepalive":                       # 把一组负载认作保活：它的脚本写进主机清单，页面随后再探一次
                F.mark_keepalive(str(body.get("id") or ""), int(body.get("pid") or 0))
            elif act in ("borrow", "borrow_return"):         # 借用：会 ssh 到这台（借来时拉起 worker、还时停 worker 开保活）
                sid = str(body.get("id") or "")
                srv = next((x for x in cfg["servers"] if x["id"] == sid), None)
                if srv and not L.check(force=True)["ok"]:
                    return self._json(409, {"error": OFFLINE})
                until = float(body["until"]) if body.get("until") else None
                if act == "borrow":
                    check_future(until, "约定时间")          # 已经过去的约定当场报回表单（借来用在后台跑，不等它报错）
                if act == "borrow_return" and body.get("cancel"):
                    msg = B.cancel_return(sid)
                elif act == "borrow_return":
                    snap = snapshot()
                    e = next((x for x in snap.get("hosts", []) if x["id"] == sid), {})
                    msg = B.request_return(sid, bool(body.get("now")), (e.get("status") or {}).get("running"))
                elif srv and not F.borrowed(srv):              # 借来用：后台跑，进度在 op.json（和别的组内操作一样）
                    if not body.get("ok"):
                        return self._json(409, {"error": f"先和 {srv['holder']} 说好再借"})
                    FO.start("borrow", cfg, ids=[sid], until=until, projects=body.get("for") or None, light=bool(body.get("light")),
                             away=bool(body.get("away")), account=who.name)
                    log(f"借用：开始借 {sid}")
                    return self._json(200, FO.view(lang=self._lang))
                elif srv:                                    # 改约定：只改主机清单、补指令，很快
                    msg = B.begin(sid, until, body.get("for") or None, away=bool(body.get("away")), account=who.name)
                else:
                    msg = B.set_swap(sid, until, body.get("from") or None)
                log(f"借用：{msg}")
                return self._json(200, {"msg": msg})
            elif act == "dismiss":
                FO.dismiss()
            elif act == "logout":
                FO.logout(manual=True, account=who.name)
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except (ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})
        what = body.get("ids") or [str(body[k]) for k in ("id", "name", "dir") if body.get(k)]
        log(f"组内服务器平台操作：{act}" + (f" {'、'.join(what)}" if what else ""))
        return self._json(200, FO.view(lang=self._lang))

    def _renew(self, path: str) -> None:
        parts = [x for x in path.split("/") if x]
        if len(parts) != 3:
            return self._json(404, {"error": "not found"})
        hid, act = parts[1], parts[2]
        h = next((x for x in active_hosts() if x["id"] == hid), None)
        if h is None:
            return self._json(404, {"error": f"没有主机 {hid}"})
        if not LK.ensure_lan(h, force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        snap = snapshot()
        e = next((x for x in snap.get("hosts", []) if x["id"] == hid), {})
        try:
            if act == "reserve":
                msg = R.reserve(hid, e.get("lease_end"))
            elif act == "cancel":
                msg = R.cancel(hid, e.get("lease_end"))
            elif act == "release":
                body = self._body()
                if body is None:
                    return
                msg = R.release(hid, body.get("t"), e.get("lease_end"))
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except PF.PlatformError as x:
            return self._json(409, {"error": str(x)})
        log(f"续租 {hid} {act}：{msg}")
        return self._json(200, {"msg": msg})


    def _sched(self, act: str, who: U.Ident) -> None:
        """调度卡：改项目的权重（主机清单的 [sched.weight]）、加撤优先与暂停（[sched.focus]、[sched.pause]，所有主机，含之后加入的，#96）；
        都只改主机清单，看板下一轮随 sched.json 写给各 worker。权重只给管理员（路由表）；优先与暂停给项目主人和管理员（#535），暂停记谁下的，普通用户只动自己下的（users.need_pause，#16）。"""
        body = self._body()
        if body is None:
            return
        pid = str(body.get("project") or "")
        if not pid:
            return self._json(400, {"error": "没说是哪个项目"})
        try:
            with HOSTS_LOCK:
                adding = act in ("pause", "focus") or (act == "weight" and body.get("weight") not in (None, 1))
                if adding and (reason := A.unknown_project(pid, require=True)):
                    raise ConfigError(reason)
                if act == "weight":
                    self.guard()
                    msg = set_weight(pid, body.get("weight"))
                elif act in SCHED_ACTS:
                    kind, on = SCHED_ACTS[act]
                    until = _number(body, "until") if on else None
                    self.guard()                       # 暂停是不是他下的：在写主机清单的同一把锁里再核（_own 定，#16）
                    msg = set_sched_ovr(kind, pid, on, until, by=who.name)
                    if kind == "pause" and "本来就没有" not in msg:   # 暂停、恢复会让会话以为卡住或要接着加任务：告诉它（权重、优先只改排序，不叫醒）
                        tell(pid, act, f"{sched_ovr_text(kind, pid, until)}（所有主机）：不再放行它的新任务，正在跑的跑完，排着的等恢复" if on
                             else f"恢复 {pid}（所有主机）：照常放行它的任务")
                else:
                    return self._json(404, {"error": f"不认识的动作 {act}"})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        self.board.overview.wake_dirty()
        log(f"调度：{msg}")
        return self._json(200, {"msg": msg})


    def _project(self, act: str, who: U.Ident) -> None:
        """项目的归档与恢复（#97，projects.archive / restore，命令行 labmon project archive|restore 同一处）：做完当场对齐看板服务里的项目（Server.sync）。
        归档后 labmon wait 每次都报“已归档”（记着是页面上还是命令行归档的）；页面上恢复的告诉实验会话一次（records.tell，#121；命令行做的是会话自己，不用告诉）。
        config：改看板上这个项目的 monitor.toml（#122，projects.set_config），当场重读这个项目的配置、叫它的采集线程下一轮就采，告诉实验会话一次
        （它的 labmon wait 每轮把看板上改的拉回项目目录，#161）。"""
        body = self._body()
        if body is None:
            return
        pid = str(body.get("project") or "")
        if not pid:
            return self._json(400, {"error": "没说是哪个项目"})
        try:
            if act == "archive":
                p = self.board.projects.get(pid)
                if p is None:
                    return self._json(404, {"error": f"看板服务里没有项目 {pid}"})
                msg = PJ.archive(pid, p.snapshot(), snapshot(), p.interval, by="看板页面上" if who.via == "session" else f"经命令行（{who.name}）",
                                 check_owner=self.guard, own=True, who=who)
            elif act == "config":
                p = self.board.projects.get(pid)
                if p is None:
                    return self._json(404, {"error": f"看板服务里没有项目 {pid}"})
                if not isinstance(body.get("set"), dict):
                    return self._json(400, {"error": "没说要改什么"})
                s = p.snapshot() or {}
                glob = snapshot()
                pcol = effective_project_color(p.cfg, (glob or {}).get("colors"), snap=s)
                said = PJ.set_config(pid, body["set"], check_owner=self.guard, project_color=pcol, total_groups=group_count(p.cfg, s))
                if not said:
                    return self._json(200, {"msg": "没有改动"})
                p._reload()
                p.wake.set()                               # 项目页按新配置早点重画（不等，页面随后自己 POST /collect）
                msg = f"改了 {pid} 的 monitor.toml：" + "；".join(said)
                tell(pid, "config", f"{msg}。改的是看板上的那份；labmon wait 下一轮把它拉回项目目录（没挂 wait 的 labmon project pull），随项目一起提交，别当成误改回滚", quiet=True)
                log(f"项目：{msg}")
                return self._json(200, {"msg": msg})
            elif act == "owner":                       # 换项目主人（#167，只给管理员，路由表定）；owner 为空是归回管理员
                o = str(body.get("owner") or "")
                msg = PJ.set_owner(pid, o or None, who.name)
                self.board.overview.wake.set()
                if pid in self.board.projects:
                    self.board.projects[pid].wake.set()
            elif act == "compute":                     # 项目级可用算力范围（#357）：None 为不限，list[str] 为静态主机与 pool:<id>
                if "compute" not in body:
                    return self._json(400, {"error": "缺少 compute 字段（null 为不限，或主机/算力池 ID 列表）"})
                raw_c = body.get("compute")
                if raw_c is not None and (not isinstance(raw_c, list) or any(not isinstance(x, str) or "\x00" in x for x in raw_c)):
                    return self._json(400, {"error": "compute 要是 null 或主机/算力池 ID 字符串列表"})
                msg = PJ.set_compute(pid, raw_c, who.name, who=who, check_owner=self.guard)
                self.board.overview.wake.set()
                if pid in self.board.projects:
                    self.board.projects[pid].wake.set()
                log(f"项目：{msg}")
                return self._json(200, {"msg": msg, "compute": PJ.compute_view(pid, who=who)})
            elif act == "delete":
                revision = body.get("revision")
                if not isinstance(revision, str) or not revision:
                    return self._json(400, {"error": "请刷新归档列表并确认永久删除"})
                msg = self.board.delete_project(pid, revision, who.name)
            elif act == "restore":
                msg = PJ.restore(pid, check_owner=self.guard)
                if who.via == "session":
                    tell(pid, "restore", f"恢复了项目 {pid}：看板接着采集它；登记没恢复，要跑先 labmon worker add <主机> ROOT JOBS --project {pid}")
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except (U.Denied, PJ.Refused) as x:
            return self._json(x.code, {"error": x.msg})
        except ConfigError as x:
            return self._json(409, {"error": str(x), **({"field": x.field} if x.field else {})})   # 改配置出错的那一项：页面标到那一行
        self.board.sync()
        if act == "restore" and pid not in self.board.projects:
            msg += "；看板上它的配置这次没加载上，看服务日志"
        log(f"项目：{msg}")
        return self._json(200, {"msg": msg})

    def _reg(self, act: str, who: U.Ident) -> None:
        """搬、移除队列登记（#95；#121 起页面上按主机成批）：搬是在目标主机上 worker add（把别的主机上同一条清单的登记删掉、写到这台），移除是 worker rm
        （已归还、主机清单里没有或 SSH 失联的共享盘主机可经同盘在用主机代办）。每条记一条配置改动，按项目告诉实验会话一次（records.tell）；页面随后立即采集。"""
        body = self._body()
        if body is None:
            return
        if act not in ("move", "rm"):
            return self._json(404, {"error": f"不认识的动作 {act}"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        try:
            items = _reg_items(body, move=act == "move")
            # 管理员同样绑定预期项目，避免快照之后登记已易主。
            msg = reg_move(str(body.get("to") or ""), items, own=True, who=who) if act == "move" else \
                reg_rm(str(body.get("host") or ""), items, body.get("home") or None, body.get("project") or None, own=True, who=who)
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        log(f"队列登记：{msg}")
        return self._json(200, {"msg": msg})


def _strings(body: dict, key: str) -> list[str]:
    xs = body.get(key)
    if xs is None:
        return []
    if not isinstance(xs, list) or any(not isinstance(x, str) or "\x00" in x for x in xs):
        raise U.Denied(400, f"{key} 要是字符串列表")
    return xs


@overload
def _report_text(body: dict, key: str, label: str, limit: int, *, required: Literal[True]) -> str: ...


@overload
def _report_text(body: dict, key: str, label: str, limit: int, *, required: Literal[False] = False) -> str | None: ...


def _report_text(body: dict, key: str, label: str, limit: int, *, required: bool = False) -> str | None:
    raw = body.get(key)
    if raw is None and not required:
        return None
    if (not isinstance(raw, str) or len(raw) > limit or not raw.strip()
            or any(ord(c) < 32 and (key != "evidence" or c not in "\n\t\r") for c in raw)
            or any(0xD800 <= ord(c) <= 0xDFFF for c in raw)):
        raise U.Denied(400, f"{label}要是 1 到 {limit} 字的文本")
    return raw.strip() if key in ("project", "host") else raw


def _number(body: dict, key: str) -> float | None:
    n = body.get(key)
    if n is None:
        return None
    try:
        n = float(n)
    except (TypeError, ValueError, OverflowError):
        n = math.nan
    if not math.isfinite(n):
        raise U.Denied(400, f"{key} 要是有限数字")
    return n


def _worker_args(sub: str, body: dict) -> list[str]:
    """授权与 worker 必须对同一组位置参数达成一致；命令行选项单独从 JSON 字段取。"""
    args = _strings(body, "args")
    if "per_host" in body and sub != "add":
        raise U.Denied(400, "--per-host 只用于 worker add")
    if "auto_expand" in body:
        raise U.Denied(400, "auto_expand 由登记入口决定")
    if "pools" in body and (sub != "add" or body.get("host") != DOMAIN or body["pools"] is None):
        raise U.Denied(400, "--pools 仅用于 queue new domain 或 worker add domain")
    if any(not x or x.startswith("-") for x in args):
        raise U.Denied(400, "args 只接受位置参数，选项请单独传")
    if body.get("list") not in (None, False, True) or (body.get("list") and (sub != "fit" or len(args) != 2 or not body.get("project"))):
        raise U.Denied(400, "list 只用于 worker fit：位置参数是 ROOT JOBS，要写 project")
    if (sub in ("add", "rm") and len(args) != 2) or (sub in ("start", "stop", "status", "clean", "reset-hist") and args) or (sub == "fit" and not args):
        raise U.Denied(400, f"worker {sub} 的位置参数数量不对")
    if sub == "clean":
        for flag in ("cache", "scratch", "dry_run", "yes"):
            if body.get(flag) not in (None, False, True):
                raise U.Denied(400, f"worker clean 的 {flag} 要是布尔值")
    if "dur" in body and (sub != "reset-hist" or not isinstance(body["dur"], bool)):
        raise U.Denied(400, "dur 只用于 worker reset-hist，必须是布尔值")
    if sub == "reset-hist":
        if body.get("all_tags") not in (None, False, True):
            raise U.Denied(400, "worker reset-hist 的 all_tags 要是布尔值")
        for key in ("project", "tag", "name"):
            v = body.get(key)
            if v is not None and (not isinstance(v, str) or "\x00" in v or v.strip().startswith("-")):
                raise U.Denied(400, f"worker reset-hist 的 {key} 要是有效的字符串")
        if not (body.get("project") or "").strip():
            raise U.Denied(400, "worker reset-hist 必须指定 project")
        all_tags = bool(body.get("all_tags"))
        has_scope = bool((body.get("tag") or "").strip() or (body.get("name") or "").strip())
        if all_tags and has_scope:
            raise U.Denied(400, "worker reset-hist 的 all_tags 与 tag / name 互斥")
        if not (all_tags or has_scope):
            raise U.Denied(400, "worker reset-hist 必须指定 tag、name 或 all_tags")
    for key in ("project", "gpus") if sub == "add" else ("project", "gpus", "stop"):
        if body.get(key) is not None and (not isinstance(body[key], str) or "\x00" in body[key] or body[key].startswith("-")):
            raise U.Denied(400, f"worker 的 {key} 要是有效的字符串")
    if body.get("gpus") and not re.fullmatch(r"\d+(?:,\d+)*", body["gpus"]):
        raise U.Denied(400, "gpus 要是用逗号分开的 GPU 序号")
    if sub == "add":
        _stop_method(body.get("stop"))
    return args


def _stop_method(stop: str | None) -> None:
    try:
        queue_stop_path(stop)
    except ValueError as e:
        raise U.Denied(400, str(e)) from e


def _reg_items(body: dict, move: bool) -> list[dict]:
    items = body.get("items")
    keys = ("root", "jobs", "project", "host") if move else ("root", "jobs")
    if not isinstance(items, list) or not items or any(
        not isinstance(it, dict) or any(not isinstance(it.get(k), str) or not it[k] or it[k].startswith("-") or "\x00" in it[k] for k in keys)
        for it in items
    ):
        raise U.Denied(400, "items 要列出每条登记的目录、清单" + ("、项目和原主机" if move else ""))
    if move:
        for it in items:
            _stop_method(it.get("stop"))
    return items


def _qname(root: str, jobs: str) -> str:
    return U.list_path(root, jobs)


def _running(hid: str, root: str, jobs: str) -> list[str]:
    """全局快照里这台主机上这条清单正在跑的任务名（移除登记前查：在跑的不让移除）。"""
    e = next((x for x in (snapshot().get("hosts") or []) if x["id"] == hid), {})
    return [j.get("name") or "?" for j in ((e.get("status") or {}).get("running") or [])
            if U.same_list({"root": j.get("root"), "jobs": j.get("queue")}, root, jobs)]


def _qlist(qs: list[str]) -> str:
    return "、".join(qs[:3]) + (f" 等 {len(qs)} 条" if len(qs) > 3 else "")


def reg_move(to: str, items: list, own: bool = False, *, who: U.Ident | None = None) -> str:
    """把几条登记搬到在用主机 to（项目抽屉的「整台搬到…」、主机页的接上卡）：逐条 workerctl.run_out("add")，带登记的 project 与 stop，不带 --gpus（原主机的卡号）。
    原主机上的那份由 worker add 删掉（原主机手上在跑的跑完后 to 接着放；别处刚登记了更晚的退出码 2，原样报错）。一条失败就停，前面搬成的照样记；
    搬成的按项目各告诉一次实验会话（records.tell，中途失败也告诉已搬的）。返回给页面的一句话。
    to 是池入口（pool / pool:<id>）时登记进这个池的共享队列（#671 PR4a，worker add 写 hosts/<池>/shared）；to 是域 domain 时登记进各项目的域盘上的
    hosts/domain/shared（#671 B4，pool.domain_home）；不能搬往独占共有池内的单台常驻主机（exclusive=true，引导改用池入口）。"""
    if not to or not items:
        raise ConfigError("没说搬到哪台、搬哪几条")
    if to == DOMAIN:
        pass
    elif is_entry(to):
        pcfg = resolve_pool(str(to), who=who)
        if pcfg:
            to = pcfg["host_id"]
        else:
            if who is not None and who.role != "admin":
                raise ConfigError(f"你没有使用算力池 {to} 的权限或未配置该算力池")
            raise ConfigError(f"未配置算力池 {to}（先在 hosts.toml 里定义 [pools.<id>]）")
    else:
        if ep := PO.exclusive_pool(to):
            raise ConfigError(f"主机 {to} 属于独占共有算力池「{ep['label']}」（{ep['host_id']}），不能手动搬到单台；请改用 {ep['host_id']}")
    known = {str(h["id"]): h for h in all_hosts()}
    def _domain(hid: str, it: dict) -> tuple | None:
        if hid == DOMAIN:
            # 一个项目的域只在一块盘上（pool.domain_home）：搬进域的新登记落在那块盘，从域搬出的按登记所在的那块盘，不信请求里的 home
            dh = PO.domain_home(str(it.get("project") or ""), new=hid == to, root=str(it.get("root") or ""), jobs=str(it.get("jobs") or ""))
            return ("shared", dh.rstrip("/"))
        if is_pool_id(hid):
            ph = pool_home(hid)
            return ("shared", ph.rstrip("/")) if ph else None
        h = known.get(hid)
        return home_key(h) if h else None
    to_h = known.get(to)
    to_ma_allowed = None
    if to_h:
        if is_other_private_host(to_h, who):
            holder = to_h.get("member_holder") or host_owner(to_h) or "他人"
            raise ConfigError(f"{to} 是 {holder} 的个人私有主机，不能把他人项目的登记搬过去")
        if is_personal_host(to_h):
            to_ma_allowed = U.host_allowed_projects(to_h)
    done, moved = [], {}
    try:
        for it in items:
            root, jobs, pid, frm = str(it.get("root") or ""), str(it.get("jobs") or ""), str(it.get("project") or ""), str(it.get("host") or "")
            if not (root and jobs and pid):
                raise ConfigError("登记缺目录、清单或项目")
            if who is not None and frm and is_other_private_host(known.get(frm), who):
                raise ConfigError(f"{frm} 是他人的个人私有主机，不能操作其队列登记")
            if to_ma_allowed is not None and pid not in to_ma_allowed:
                raise ConfigError(f"{to} 仅限机主及已授权成员名下的项目使用，不能把项目 {pid} 搬过去")
            if err := PJ.check_compute_target(pid, to, who=who):
                raise ConfigError(err)
            to_dom = _domain(to, it)
            try:
                root, jobs = QCTL.check_queue_path(root, jobs)
                prefix, child = QCTL.check_user_root_fence(
                    who, root, QCTL.pool_for_target(to, who=who) if to != DOMAIN else None,
                    host_cfg=to_h, hid=to, project=pid, jobs=jobs, require_child=True,
                    registered_source=frm,
                    home=to_dom[1] if to == DOMAIN and to_dom else None,
                )
            except QCTL.QueueError as e:
                raise ConfigError(str(e)) from e
            if frm and frm != to:
                frm_h = known.get(frm)
                frm_dom = _domain(frm, it)
                if (to_h and CP.host_caps(to_h).home[0] != "shared") or (frm_h and CP.host_caps(frm_h).home[0] != "shared"):
                    raise ConfigError(f"不能跨独立或临时主机搬登记（{frm} 与 {to} 不共享 worker 目录）")
                if frm_dom and to_dom and frm_dom != to_dom:
                    raise ConfigError(f"不能跨不同 worker 目录搬登记（{frm} 与 {to} 不在同一块共享盘）")
            non_owner_mv = bool(
                who is not None
                and (U.is_non_owner_personal(who, to_h) or (frm and U.is_non_owner_personal(who, known.get(frm))))
            )
            if non_owner_mv:
                U.need_host_project(who, to, pid, host_cfg=to_h if U.is_non_owner_personal(who, to_h) else known.get(frm))
            with PJ._reg_locked():
                if reason := A.unknown_project(pid, require=True):
                    raise ConfigError(reason)
                rc, out = W.run_out("add", to, [root, jobs], project=pid, stop=it.get("stop") or None,
                                    **({"who": who} if who else {}),
                                    **({"user_fence": prefix, "user_fence_child": child} if prefix else {}),
                                    **({"home": to_dom[1]} if to == DOMAIN and to_dom else {}),
                                    **({"expect_project": pid} if (own or non_owner_mv) else {}))
            text = " ".join(out.strip().splitlines()[-2:])
            if rc != 0:
                raise ConfigError(f"{_qname(root, jobs)} 没搬到 {to}：{text}" + (f"（已搬 {len(done)} 条）" if done else ""))
            what = f"{_qname(root, jobs)}" + (f" 从 {frm}" if frm and frm != to else "") + f" 搬到 {to}"
            log_events([{"kind": "config", "hosts": sorted({to, frm} - {""}), "project": pid, "msg": f"看板把队列登记 {what}", "detail": text}])
            done.append(text)
            m = moved.setdefault(pid, {"from": [], "qs": []})
            if frm and frm != to and frm not in m["from"]:
                m["from"].append(frm)
            m["qs"].append(jobs)
    finally:
        for pid, m in moved.items():
            tell(pid, "move", f"把 {pid}" + (f" 在 {'、'.join(m['from'])} 上" if m["from"] else "") + f"的 {len(m['qs'])} 条清单登记搬到 {to}（{_qlist(m['qs'])}）："
                 f"之后由 {to} 放行，原主机上在跑的跑完为止；再登记新清单写 {to}（labmon worker add {to} ROOT JOBS --project {pid}）")
    return "；".join(done)


def reg_rm(hid: str, items: list, home: str | None = None, project: str | None = None, own: bool = False, *, who: U.Ident | None = None) -> str:
    """移除一台主机上的几条登记（项目抽屉的「从这台移除」：这个项目在这台的全部登记）：先查一遍，有一条在这台上有任务在跑就整批拒绝（先暂停或等跑完）；
    再逐条 workerctl.run_out("rm")（已归还或 SSH 失联的共享盘主机可经同盘在用主机代办），一条失败就停、报已移除几条。移除成的告诉一次实验会话（records.tell）。"""
    qs = [(str(it.get("root") or ""), str(it.get("jobs") or "")) for it in items or []]
    if not hid or not qs or not all(r and j for r, j in qs):
        raise ConfigError("没说是哪台主机的哪几条登记")
    if hid == DOMAIN:   # 域没有主机配置可依（#671 B4）：一个项目的域只在一块盘上，在 pool.domain_home 定的那块盘代办，不信请求里的 home
        if not project:
            raise ConfigError(f"撤回{DOMAIN}的登记要说是哪个项目的")
        hs = {PO.domain_home(project, root=r, jobs=j) for r, j in qs}
        if len(hs) > 1:
            raise ConfigError(f"这几条清单分在几块共享盘上（{'、'.join(sorted(hs))}）：一次只撤一块盘上的")
        home = next(iter(hs))
    non_owner_rm = False
    if who is not None:
        th = next((h for h in all_hosts() if str(h.get("id")) == str(hid)), None)
        if is_other_private_host(th, who):
            raise ConfigError(f"{hid} 是他人的个人私有主机，不能操作其队列登记")
        non_owner_rm = U.is_non_owner_personal(who, th)
        if non_owner_rm:
            U.need_host_project(who, hid, str(project or ""), host_cfg=th)
            snap_cur = snapshot()
            for root, jobs in qs:
                ps = U.reg_projects(snap_cur, root, jobs, hid)
                if not ps or ps != {project}:
                    raise U.Denied(403, f"在他人共享的个人主机 {hid} 上只能移除你自己项目的真实登记")
    reg_row = next((x for x in (snapshot().get("regs") or []) if x.get("host") == hid), None)
    if reg_row and reg_row.get("standalone") and reg_row.get("state") != "active":
        raise ConfigError(f"{hid} 是独立主机且已不在用，没有共享盘代办主机：它的登记现在动不了")
    run = [n for r, j in qs for n in _running(hid, r, j)]
    if run:
        raise ConfigError(f"{hid} 上 {'、'.join(run)} 正在跑：先暂停或等跑完再移除")
    done = []
    try:
        for root, jobs in qs:
            with HOSTS_LOCK, PJ._reg_locked():
                if hid == DOMAIN and project and home and JT.remove_locked(project, root, jobs, home, who):
                    rc, out = 0, i18n.t("cli.joint_removed", who.lang if who else "zh-CN")
                else:
                    rc, out = W.run_out("rm", hid, [root, jobs], home=home, who=who, **({"expect_project": project} if (own or non_owner_rm) else {}))
            text = " ".join(out.strip().splitlines()[-2:])
            if rc != 0 or "没登记过" in text:              # 已被别的页面、会话搬走或移除了：不记一条“移除了”
                raise ConfigError(f"{_qname(root, jobs)} 没从 {hid} 上移除：{text}" + (f"（已移除 {len(done)} 条）" if done else ""))
            log_events([{"kind": "config", "host": hid, "project": project, "msg": f"看板移除了 {hid} 上的队列登记 {_qname(root, jobs)}", "detail": text}])
            done.append(jobs)
    finally:
        if done and project:
            tell(project, "rm", f"移除了 {project} 在 {hid} 上的 {len(done)} 条清单登记（{_qlist(done)}）：worker 不再放行它们，清单文件与结果没动；"
                 f"要再跑先 labmon worker add <主机> ROOT JOBS --project {project}")
    return f"移除了 {hid} 上的 {len(done)} 条登记（{_qlist(done)}）"


LOCAL_NAMES = ("127.0.0.1", "localhost")
HANDSHAKE_S = 10                    # TLS 握手限时（秒）


def allowed_hosts(port: int, extra: list[str] | None, dport: int) -> set[tuple[str, int]]:
    """一个入口认的 Host（#158、#165）：127.0.0.1、localhost 加这个入口自己的端口，加上 [server] 里这个入口另认的（config.server 已校验过写法）；
    都换成 (主机, 端口)，没写端口的按 dport（有 TLS 的与公网入口 443，没 TLS 的 80）。"""
    return {(n, port) for n in LOCAL_NAMES} | {cast(tuple[str, int], host_pair(x, dport)) for x in extra or []}


def host_ok(h: str, dport: int, allowed: set[tuple[str, int]]) -> bool:
    """Host 头认不认（Handler._gate）：换成 (主机, 端口) 在 allowed 里；没写端口的按 dport（浏览器访问缺省端口时不带）。"""
    return host_pair(h, dport) in allowed


def _host_text(x: tuple[str, int], dport: int) -> str:
    return x[0] if x[1] == dport else f"{x[0]}:{x[1]}"


def tls_wrap(srv: ThreadingHTTPServer, cert: str | None, key: str | None) -> bool:
    """给入口的监听套上 TLS（#165，[server] 的 tls_cert、tls_key）：TLS 1.2 起；不在 accept 里握手（do_handshake_on_connect=False），
    由 Handler.setup 在处理线程里做。没配证书返回 False（明文）；证书读不了抛 OSError、ssl.SSLError，serve 报错退出，不退回明文。"""
    if not cert:
        return False
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    return True


def health(t: float | None = None) -> dict:
    """GET /healthz（不要登录，#165）：给 TX 的看门狗探活，只回这四项，不出主机、项目、人员。
    ok：服务在答；primary：是不是主（服务租约 lease.flag，#163：还没跑过租约的是 None，看门狗只把 False 当异常）；
    last_collect：工作台最后一次采集成功的时刻（全局快照文件的修改时刻，只有 overview.collect 写它：重启不清零，采集一直失败就一直变旧；只 stat、不读快照）；
    maint_until：计划维护到何时（maint.until，不在维护为 None）。"""
    try:
        last = round((state_dir() / "snapshot.json").stat().st_mtime)
    except OSError:
        last = None
    return {"ok": True, "primary": LS.flag(), "last_collect": last, "maint_until": MT.until(t)}


def live_snapshot(overview: Overview | None = None) -> dict:
    """全局快照，备用时把 server 换成此刻的主备（lease.view）：备用不采集、快照停在当主时的那一轮，横幅要按此刻的说。
    主服务只摘掉已归档或永久删除的旧行，按采集列表补齐缺项；不回写快照文件：/healthz 的 last_collect 是它的修改时刻（#163）。"""
    snap = snapshot()
    if snap and LS.primary():
        snap["archived"] = DB.attach_archived_totals(PJ.archived_rows())
        gone = {r["id"] for r in snap["archived"]}
        # 采集列表可能为空或只加载了部分项目，不能据此判定旧行已失效。
        deleted = overview.deleted if overview is not None else frozenset()
        removed = gone | deleted
        rows = [p for p in snap.get("projects") or [] if p["id"] not in removed]
        if overview is not None:
            active = {p.id for p in overview.projects} - gone
            missing = active - {p["id"] for p in rows}
            if missing:
                totals = DB.project_usage_totals(projects=missing, hosts=snap.get("hosts"))
                rows.extend(O.project_rows(overview.proj_info(missing), totals))
        snap["projects"] = rows
    elif snap:
        snap["server"] = LS.view()
    return snap


# 备用时照收的写请求（#163）：登录与账号（只动本机的账号库）、部署（换代码、重启，主备都要能部署）。别的写请求回 409。
PROJECT_CONFIG_PATH = re.compile(r"/api/project/([^/]+)/config")
PROJECT_READ_PATH = re.compile(r"/api/project/([^/]+)/(status|disk|records)")   # 实验会话的只读命令（#52）：labmon status、disk、records
PROJECT_CHECK_PATH = re.compile(r"/api/project/([^/]+)/check")                  # 项目配置体检（#162）：POST
PROJECT_ACK_NO_WORK_PATH = re.compile(r"/api/project/([^/]+)/ack-no-work")      # 确认收起已升级的 no_work:* 完工提醒：POST
EXT_HOST_EDIT = re.compile(r"/api/hosts/(?:external/)?([^/]+)")  # PATCH 两种路径共用鉴权与写入
EXT_HOST_PATH = re.compile(r"/api/hosts/external/([^/]+)")                      # 外部主机改/删（#114）：PUT / DELETE
EXT_HOST_ACT = re.compile(r"/api/hosts/external/([^/]+)/(test|key|token)")      # 外部主机测试/密钥/Agent令牌（#114、#402）：POST
EPHEMERAL_STOP_PATH = re.compile(r"/api/ephemeral/([^/]+)/stop")                # 临时主机心跳单向远程安全停止（#288）：POST
COLAB_POOL_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)")                 # 统一 Colab 池详情（#1169）：GET
COLAB_POOL_LEDGER_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/ledger")   # Colab 池按人 CU 拆账明细（#1169）：GET
COLAB_POOL_QUEUE_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/queue")
COLAB_POOL_TIMELINE_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/timeline")
COLAB_POOL_SERIES_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/series")   # Colab 池 24h/7d/30d 历史趋势（#1173）：GET
COLAB_POOL_HOST_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/host")       # Colab 池供给侧与自动抢卡视图（#1170）：GET
COLAB_POOL_POLICY_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/public-policy")
COLAB_POOL_PUBLIC_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/public")
COLAB_POOL_CONFIG_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/config")   # Colab 池配置更新（#1169）：POST
COLAB_POOL_MEMBER_ADMIN = re.compile(r"/api/colab/pools/(colab:[^/]+)/members/(withdraw|retry-share)")
COLAB_POOL_MEMBER_ADD_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/members/add")      # Colab 池加成员（#1169）：POST
COLAB_POOL_MEMBER_RM_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/members/remove")    # Colab 池删成员（#1169）：POST
COLAB_POOL_DRIVE_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/drive")     # Colab 池 Drive 按人摘要上报（#1169/#1172）：POST
COLAB_POOL_PROVIDER_TOKEN_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/provider/token")  # 颁发/轮换/撤销供给侧受限令牌（#1170）：POST
COLAB_POOL_ADOPT_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/adopt")     # 手工热卡一键收编入池（#1170）：POST
COLAB_POOL_GRAB_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/grab/(settings|pause|resume|cancel|reconcile|try_now)")  # Colab 池自动抢卡控制（#1170/#1190）：POST
COLAB_POOL_MANUAL_STOP_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/manual/stop")
COLAB_POOL_RELEASE_CARD_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/cards/release")          # Colab 池池主一键释放空闲热卡（#1190）：POST
COLAB_POOL_SYNC_PATH = re.compile(r"/api/colab/pools/(colab:[^/]+)/sync")                           # Colab 池池主一键同步余额与会话（#1190）：POST
AVATAR_PATH = re.compile(r"/api/avatar/([^/]+)")                                # 自定义头像读取（#458）：GET，必须已登录


def _invalidate_pool_scope(pid, *maps):
    """换组时旧组和新组都由下一轮批量采集同步，保存不串行等待远端。"""
    from .config import pool_share_scope
    for h in {h for pm in maps if pid in pm for p in pool_share_scope(pid, pm) for h in pm[p]["active_hosts"]}:
        O.clear_sent(h)


def _str_field(body: dict, key: str) -> str:
    return str(body.get(key) or "")


def _queue_per_host(body: dict) -> int | None:
    if "par" in body and body["par"] is None:
        raise U.Denied(400, "par 不能为 null")
    return QCTL.validate_per_host(body["per_host"]) if "per_host" in body else None


def _queue_bool(body: dict, key: str) -> bool:
    value = body.get(key)
    if value is not None and not isinstance(value, bool):
        raise U.Denied(400, f"{key} 必须是布尔值")
    return value is True


def _queue_job_names(body: dict) -> list[str] | None:
    jnames = body.get("jobs_names") if body.get("jobs_names") is not None else body.get("names")
    if jnames is None and body.get("job") is not None:
        jnames = [body["job"]] if isinstance(body["job"], str) else body["job"]
    return jnames
HOST_SERIES_PATH = re.compile(r"/api/host/([^/]+)/series\.json")                # 单机 24h 原始曲线与共享主机历史曲线（#528）：GET，复用 users._view_scope 权限隔离
POOL_SERIES_PATH = re.compile(r"/api/pool/([^/]+)/series\.json")                # 算力池 24h/7d/30d 历史曲线与成员用量按需只读接口（#1153）：GET，复用 pool.user_pools 权限隔离与脱敏
POOL_QUEUE_PATH = re.compile(r"/api/pool/([^/]+)/queue\.json")                  # 算力池等待表分页按需只读接口（#1253）：GET，复用 pool.user_pools 与 users._waiting_rows 权限脱敏
AVATAR_BODY_MAX_BYTES = 200 * 1024                                              # 头像上传 JSON 请求体上限（128 KiB 原图 Base64 约 171 KiB）
CLI_READS = re.compile(r"/api/(pools/expand/preview|hosts|projects|disk|disk/public|account/google-email|colab/invitations|colab/drive-oauth-client|colab/pools(?:/colab:[^/]+(?:/members)?)?|queue/(ls|log)|project/[^/]+/(config|status|disk|records)|client/(wheel|agent\.py)|reports)")     # 命令行读的接口：备用上同样回 409 standby（_standby），命令行接着找主那台
STANDBY_OK = re.compile(r"/api/(login|setup|logout|password|tokens/add|revoke|users/.*|admin/deploy(?:/restart)?)")


def standby_ok(path: str) -> bool:
    return bool(STANDBY_OK.fullmatch(path))


class Route(NamedTuple):
    """路由表的一行：方法、路径（整段匹配）、要的作用域（users.SCOPES 里的一个，几个里有一个就行的元组；OPEN 不要登录）、
    只给管理员、只在内网入口（公网入口上回 404，视同没注册）、平台操作许可 ops、普通用户按什么核对象（own，#167，OWN_HANDLERS 的键，由 Handler._own 查表核；
    普通用户走到没写 own 的写路由一律 403：新写路由忘了写时从严）、以及分派方法名 handler（Handler 上的方法名，#897 7a/7b/7c）。"""
    method: str
    path: re.Pattern
    scope: _Scope
    admin: bool = False
    lan: bool = False
    own: str | None = None
    ops: bool = False
    handler: str | None = None


OPEN = ""
AGENT = "__agent__"   # 出站 HTTPS Agent 专用鉴权（#402）：走 agent.auth，绑定单台 host_id，与用户会话/令牌彻底隔离
PROVIDER = "__colab_provider__"  # Colab 池供给侧本机守护专用鉴权（#1170）：走 agent.auth_provider，绑定单个 pool_id，与用户及主机 Agent 彻底隔离
# own（#167、#897 7c，Handler._own）：对象鉴权单源分派表（键即 Route.own 的合法值，值即 Handler._own_* 方法名）。
# path 地址里的项目归本人名下；new 同 path，还没登记的也放（第一次推就登记）；body 请求体的 project；
# worker、override、init、wait、reg 见对应 _own_*；self 只动自己的账号；fleet_srv 本人持有服务器的曲线（#211）；
# fleet_manage 切换本人服务器接入（#224）；ext_host 外部主机（#114）。
OWN_HANDLERS: dict[str, str] = {
    "maintenance": "_own_maintenance",
    "path": "_own_path",
    "new": "_own_path",
    "body": "_own_body",
    "report": "_own_report",
    "worker": "_own_worker",
    "worker_ctrl": "_own_worker_ctrl",
    "drain": "_own_drain",
    "override": "_own_override",
    "init": "_own_init",
    "wait": "_own_wait",
    "reg": "_own_reg",
    "self": "_own_self",
    "fleet_srv": "_own_fleet_srv",
    "fleet_manage": "_own_fleet_manage",
    "ext_host": "_own_ext_host",
    "ephemeral_stop": "_own_ephemeral_stop",
    "ephemeral_cleanup": "_own_ephemeral_cleanup",
    "queue": "_own_queue",
    "colab_pool": "_own_colab_pool",
    "colab_pool_owner": "_own_colab_pool_owner",
}
OWN = tuple(OWN_HANDLERS)
_R = lambda m, p, scope, admin=False, lan=False, own=None, ops=False, handler=None: Route(m, re.compile(p), scope, admin, lan, own, ops, handler)   # noqa: E731
# 看板服务的路由表（#160、#897 7a/7b/7c）：每条路由的权限、对象鉴权策略（own -> OWN_HANDLERS）与分派方法（handler）全量单源声明；
# Handler._allow 按它调 users.check 与 _own，do_GET/do_POST/_api/do_PUT/do_PATCH/do_DELETE 统一复用同一次匹配结果的 handler。
# 没登记的路径 GET 按 read、POST 与 PUT 按管理员的 admin（新写路由忘了登记时从严）。平台操作由 ops 核对账号入口许可；部署等纯内网路由用 lan。
ROUTES = [
    _R("GET", r"/login", OPEN, handler="_get_login"),
    _R("GET", r"/favicon\.ico", OPEN, handler="_get_favicon"),
    _R("GET", r"/manifest\.webmanifest", OPEN, handler="_get_manifest"),
    _R("GET", r"/apple-touch-icon\.png", OPEN, handler="_get_apple_touch_icon"),
    _R("GET", r"/healthz", OPEN, handler="_get_healthz"),               # /healthz：TX 的看门狗探活，只回四项（health，#165）
    _R("POST", r"/api/login", OPEN, handler="_api_login"),
    _R("POST", r"/api/setup", OPEN, handler="_api_setup"),
    _R("POST", r"/api/logout", OPEN, handler="_api_logout"),
    _R("GET", r"/api/me", "read", handler="_get_api_me"),
    _R("POST", r"/api/users/public-ops", "admin", admin=True, lan=True, handler="_api_users_public_ops"),
    _R("GET", r"/api/reports", "reports", admin=True, handler="_get_api_reports"),
    _R("POST", r"/api/report", "project", own="report", handler="_api_report"),
    _R("POST", r"/api/report/triage", "reports", admin=True, handler="_api_report_triage"),            # 问题报告分诊回执：管理员的 reports 作用域（admin 令牌与页面会话兼容，#782）
    _R("POST", r"/api/report/fixed", "reports", admin=True, handler="_api_report_advance"),             # 总控等待按已关闭的公开单号把回执推进为已修复（#657）
    _R("POST", r"/api/report/deployed", "deploy", admin=True, lan=True, handler="_api_report_advance"),   # 部署脚本在服务核对通过后推进为已部署并静默通知项目会话（#657）
    _R("POST", r"/api/ephemeral/push", "project", own="body", handler="_api_ephemeral_push"),          # 推模式临时主机心跳上报（#213，ephemeral.py）
    _R("POST", r"/api/ephemeral/register", ("project", U.ACCOUNT), own="body", handler="_api_ephemeral_register"),  # 临时 Agent 统一 worker 实例注册与受限令牌颁发（#690 C4 / #739）
    _R("GET", r"/api/ephemeral/colab", "read", handler="_get_ephemeral_colab"),                         # 个人 Colab 额度摘要读取（#281，仅本人）
    _R("GET", r"/api/ephemeral/usage", "read", handler="_get_ephemeral_usage"),                         # 临时主机近期用量汇总（#395，严格按项目权限过滤）
    _R("POST", r"/api/ephemeral/colab", ("project", U.ACCOUNT), own="self", handler="_api_ephemeral_colab"),   # 个人 Colab 额度开关/到期日/CLI 上报（#281）
    _R("POST", r"/api/ephemeral/cleanup", ("project", U.ACCOUNT), own="ephemeral_cleanup", handler="_api_ephemeral_cleanup"),  # 清理已结束临时主机记录（#366）
    _R("POST", EPHEMERAL_STOP_PATH.pattern, ("project", U.ACCOUNT), own="ephemeral_stop", handler="_api_ephemeral_stop"),  # 临时主机单向远程停机（#288）
    _R("GET", r"/api/account/google-email", U.ACCOUNT, own="self", handler="_get_google_email"),
    _R("POST", r"/api/account/google-email", U.ACCOUNT, own="self", handler="_api_google_email"),
    _R("POST", r"/api/account/drive-auth", ("project", U.ACCOUNT), own="self", handler="_api_drive_auth"),
    _R("GET", r"/api/colab/invitations", "read", own="self", handler="_get_invitations"),
    _R("GET", r"/api/colab/drive-oauth-client", "read", handler="_get_colab_drive_oauth_client"),                             # 团队桌面 Google Drive OAuth 客户端（#1239，默认脱敏，?for=cli 仅登录态按需返给 CLI）
    _R("POST", r"/api/colab/drive-oauth-client", "admin", admin=True, lan=True, handler="_api_colab_drive_oauth_client"),     # 管理员设置团队桌面 OAuth 客户端（#1239，仅内网管理员）
    _R("DELETE", r"/api/colab/drive-oauth-client", "admin", admin=True, lan=True, handler="_delete_colab_drive_oauth_client"),# 管理员清除团队桌面 OAuth 客户端（#1239，仅内网管理员）
    _R("GET", r"/api/colab/pools/(colab:[^/]+)/result", "read", handler="_get_colab_result"),
    _R("GET", r"/api/colab/pools/(colab:[^/]+)/members", U.ACCOUNT, own="self", handler="_get_pool_members"),
    _R("POST", r"/api/colab/pools/(colab:[^/]+)/members/(accept|decline|leave)", U.ACCOUNT, own="self", handler="_api_member_action"),
    _R("POST", COLAB_POOL_MEMBER_ADMIN.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_member_action"),
    _R("GET", r"/api/colab/pools", "read", handler="_get_colab_pools"),                                                        # 本人所属 Colab 池列表（#1169，仅本人所属池）
    _R("GET", COLAB_POOL_LEDGER_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool_ledger"),                     # Colab 池按人 CU 拆账明细（#1169，仅池成员）
    _R("GET", COLAB_POOL_QUEUE_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool_queue"),
    _R("GET", COLAB_POOL_TIMELINE_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool_timeline"),
    _R("GET", COLAB_POOL_SERIES_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool_series"),                     # Colab 池历史趋势曲线（#1173，仅池成员）
    _R("GET", COLAB_POOL_HOST_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool_host"),                         # Colab 池供给侧与自动抢卡视图（#1170，仅池主）
    _R("GET", COLAB_POOL_PATH.pattern, "read", own="colab_pool", handler="_get_colab_pool"),                                   # Colab 池详情（#1169，仅池成员）
    _R("POST", COLAB_POOL_POLICY_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_config"),
    _R("POST", COLAB_POOL_PUBLIC_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool", handler="_api_colab_public"),
    _R("POST", r"/api/colab/provider/public", PROVIDER, handler="_api_colab_public"),
    _R("POST", COLAB_POOL_CONFIG_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_config"),         # Colab 池配置更新（仅池主）
    _R("POST", COLAB_POOL_MEMBER_ADD_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_member_add"), # Colab 池加成员（#1169，仅池主，无人数上限）
    _R("POST", COLAB_POOL_MEMBER_RM_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_member_remove"),  # Colab 池删成员（#1169，仅池主，撤权即时失效）
    _R("POST", COLAB_POOL_DRIVE_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_drive"),      # 仅池主上报 Drive 摘要
    _R("POST", COLAB_POOL_PROVIDER_TOKEN_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_provider_token"),  # Colab 供给侧令牌颁发/轮换/撤销（#1170，仅池主）
    _R("POST", COLAB_POOL_ADOPT_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool", handler="_api_colab_pool_adopt"),      # 手工热卡一键收编入池（#1170，仅池主）
    _R("POST", COLAB_POOL_GRAB_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_grab"),  # Colab 池自动抢卡控制（#1170/#1190，仅池主）
    _R("POST", COLAB_POOL_MANUAL_STOP_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_manual_stop"),
    _R("POST", COLAB_POOL_RELEASE_CARD_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_release_card"),  # Colab 池主或池内管理员释放空闲热卡
    _R("POST", COLAB_POOL_SYNC_PATH.pattern, ("project", U.ACCOUNT), own="colab_pool_owner", handler="_api_colab_pool_sync"),  # Colab 池一键同步余额与会话（#1190，仅池主）
    _R("GET", r"/api/colab/provider/poll", PROVIDER, handler="_get_colab_provider_poll"),                                      # Colab 供给侧出站 HTTPS 长轮询（#1170，专用 Provider 令牌）
    _R("POST", r"/api/colab/provider/heartbeat", PROVIDER, handler="_api_colab_provider_heartbeat"),                           # Colab 供给侧周期心跳与会话快照（#1170，专用 Provider 令牌）
    _R("POST", r"/api/colab/provider/ack", PROVIDER, handler="_api_colab_provider_ack"),                                       # Colab 供给侧白名单指令回执（#1170，专用 Provider 令牌）
    _R("GET", r"/api/admin/diag", "admin", admin=True, lan=True, handler="_get_admin_diag"),
    _R("GET", r"/api/admin/diag/projection", "admin", admin=True, lan=True, handler="_get_admin_diag"),
    _R("GET", r"/api/admin/diag/host/([^/]+)", "admin", admin=True, lan=True, handler="_get_admin_diag"),
    _R("GET", r"/api/admin/deploy", "deploy", admin=True, lan=True, handler="_get_admin_deploy"),   # 部署与按需只读自诊（#164、#536）：只在内网入口
    _R("GET", r"/api/admin/backup", "backup", admin=True, lan=True, handler="_get_admin_backup"),   # 冷备（#163）：笔记本每天经内网入口来取一份（backup pull），不含秘密；公网入口不给（#17）
    _R("POST", r"/api/admin/deploy", "deploy", admin=True, lan=True, handler="_api_admin_deploy"),  # 收 git bundle 快进、重启：等于在这台上跑新代码，只在内网入口
    _R("POST", r"/api/admin/deploy/restart", "deploy", admin=True, lan=True, handler="_api_deploy_restart"),
    _R("POST", r"/api/deploy/tell", "deploy", admin=True, lan=True, handler="_api_deploy_tell"),   # 部署验收通过后经 records.tell 通知活跃实验会话（#275）
    _R("GET", r"/api/announcements", "read", handler="_get_announcements"),
    _R("POST", r"/api/announcements(?:/update|/remove)?", "admin", admin=True, lan=True, handler="_api_announcements"),
    _R("POST", r"/api/admin/tell", "admin", admin=True, handler="_api_admin_tell"),                # 管理员定向提醒指定项目的实验会话（#1196）
    _R("POST", r"/api/worker/start", ("deploy", "project", U.ACCOUNT), own="worker_ctrl", handler="_api_worker"),  # 拉起 worker（#483）：管理员限内网+deploy，普通用户限本人名下外部主机（不限入口）
    # 命令行（#162，api.py）：会改整台主机、借卡、改主机清单在用不在用的要 admin 令牌（实验会话的 project 令牌做不了，交给用户）；本人外部主机可自助启停限流（#483）
    _R("POST", r"/api/worker/(stop|limit)", ("admin", "project", U.ACCOUNT), own="worker_ctrl", handler="_api_worker"),
    _R("POST", r"/api/worker/(add|rm|status|fit|clean|reset-hist)", "project", own="worker", handler="_api_worker"),
    _R("POST", r"/api/agent/sync", AGENT, handler="_api_agent_sync"),  # 出站 HTTPS Agent 周期同步（#402，绑定单台 host_id）
    _R("POST", r"/api/agent/ack", AGENT, handler="_api_agent_ack"),    # 出站 HTTPS Agent 指令回执（#402，绑定单台 host_id）
    _R("GET", r"/api/agent/poll", AGENT, handler="_get_agent_poll"),   # 出站 HTTPS Agent 长轮询（#402）
    _R("GET", r"/api/agent/bundle", AGENT, handler="_get_agent_bundle"),  # 出站 HTTPS Agent worker 代码包拉取（#402）
    _R("POST", r"/api/maintenance/preview", "admin", admin=True, lan=True, own="maintenance", handler="_api_maintenance_preview"),
    _R("POST", r"/api/maintenance/retry", "admin", admin=True, lan=True, own="maintenance", handler="_api_maintenance_retry"),
    _R("GET", r"/api/maintenance/operations/" + MA.ID, "admin", admin=True, lan=True, own="maintenance", handler="_get_maintenance_status"),
    _R("GET", r"/api/queue/ls", "read", own="queue", handler="_get_queue_ls"),            # 受控队列查询（#304、#402）：普通用户仅看本人项目与可用主机/池
    _R("GET", r"/api/queue/log", "read", own="queue", handler="_get_queue_log"),          # 受限任务日志读取（#304、#402）
    # 受控队列增删挪行、调并行度、新建登记、终止与重跑失败任务（#304、#336、#340、#409）：严格权限隔离、路径围栏与 flock 原子写
    _R("POST", r"/api/queue/add", "project", own="queue", handler="_api_queue_add"),
    _R("POST", r"/api/queue/rm", "project", own="queue", handler="_api_queue_rm"),
    _R("POST", r"/api/queue/move", "project", own="queue", handler="_api_queue_move"),
    _R("POST", r"/api/queue/par", "project", own="queue", handler="_api_queue_par"),
    _R("POST", r"/api/queue/new", "project", own="queue", handler="_api_queue_new"),
    _R("POST", r"/api/queue/kill", "project", own="queue", handler="_api_queue_kill"),
    _R("POST", r"/api/queue/retry", "project", own="queue", handler="_api_queue_retry"),
    _R("GET", r"/api/hosts/external/candidates", "read", handler="_get_external_candidates"),              # 外部主机共享/授权候选账号只读脱敏列表（#481，普通用户与管理员共用）
    _R("POST", r"/api/hosts(?:/external)?", "project", own="ext_host", handler="_api_hosts_external_add"),     # 外部主机双入口（#114）：管理员走 can_ops，普通用户限本人私有（上限 3 台）
    _R("PUT", EXT_HOST_PATH.pattern, "project", own="ext_host", handler="_put_external_host"),
    _R("PATCH", EXT_HOST_EDIT.pattern, "project", own="ext_host", handler="_patch_external_host"),
    _R("DELETE", EXT_HOST_PATH.pattern, "project", own="ext_host", handler="_delete_external_host"),
    _R("POST", EXT_HOST_ACT.pattern, "project", own="ext_host", handler="_api_hosts_external_act"),
    _R("POST", r"/api/override/target-(pause|resume)", "admin", admin=True, lan=True, handler="_api_target_override"),
    _R("POST", r"/api/override/crash-hold/(extend|release)", "project", own="override", handler="_api_crash_hold"),
    _R("POST", r"/api/override/(pause|resume|focus|unfocus)", "project", own="override", handler="_api_override"),   # 暂停与优先（#16、#535）：项目主人可操作自己项目（focus 仅同人名下排前）
    _R("POST", r"/api/override/(drain|undrain)", ("admin", "project", U.ACCOUNT), own="drain", handler="_api_override"),
    _R("POST", r"/api/borrow", "admin", admin=True, ops=True, handler="_api_borrow"),                     # 借用：会 ssh 到组内服务器
    _R("GET", r"/api/host/maint", "admin", admin=True, lan=True, handler="_get_host_maint"),
    _R("POST", r"/api/host/maint/(start|schedule|cancel|finish|reset)", "admin", admin=True, lan=True, handler="_api_host_maint"),
    _R("POST", r"/api/host/(return|restore)", "admin", admin=True, ops=True, handler="_api_host"),        # 借来的还与归还恢复
    _R("POST", r"/api/wait", "project", own="wait", handler="_api_wait"),                                 # labmon wait 的长轮询（waits.wait）
    _R("POST", r"/api/project/init", "project", own="init", handler="_api_project_init"),
    _R("POST", PROJECT_CHECK_PATH.pattern, "project", own="new", handler="_api_project_check"),
    _R("POST", PROJECT_ACK_NO_WORK_PATH.pattern, "project", own="path", handler="_api_project_ack_no_work"),
    _R("GET", r"/api/projects/[^/]+/escalations", "read", own="path", handler="_get_escalations"),
    _R("POST", r"/api/projects/[^/]+/escalations", "project", own="path", handler="_api_escalations"),
    _R("POST", r"/api/projects/[^/]+/escalations/resolve", "project", own="path", handler="_api_escalations"),
    _R("GET", r"/api/notify/prefs", U.ACCOUNT, own="self", handler="_get_notify_prefs"),
    _R("POST", r"/api/notify/prefs", U.ACCOUNT, own="self", handler="_api_notify_prefs"),
    _R("GET", r"/api/projects", "read", handler="_get_api_projects"),
    _R("GET", r"/api/hosts", "read", handler="_get_api_hosts"),                                  # 普通用户只列这人能用的（Handler._get_api_hosts）
    _R("POST", r"/api/fleet/manage", "project", own="fleet_manage", handler="_api_fleet_manage"),   # 组员服务器一键切换接入调度 / 仅监控（#224）
    _R("GET", r"/api/disk/(public|tree)", "read", handler="_get_disk_query"),
    _R("POST", r"/api/disk/cleanup", "admin", admin=True, handler="_api_disk_cleanup"),
    _R("GET", r"/api/disk", "read", handler="_get_api_disk"),                                   # 本人共享盘用量汇总与总盘余量（#211，api.my_disk）
    _R("GET", r"/api/disk/detail\.json", "read", handler="_get_disk_detail"),                      # 共享盘目录明细与 30 天趋势按需只读接口（#528，复走 users.view_disk）
    _R("GET", r"/api/overview/occ\.json", "read", handler="_get_overview_occ"),                     # 两页时间线 1..30 天占用按需只读接口（#528，复走 users.view_occ）
    _R("GET", HOST_SERIES_PATH.pattern, "read", handler="_get_host_series"),                       # 单机 24h 原始曲线与共享主机历史曲线（#528，复走 users.view_host_series）
    _R("GET", POOL_SERIES_PATH.pattern, "read", handler="_get_pool_series"),                       # 算力池 24h/7d/30d 历史曲线与成员占用按需只读接口（#1153，复走 users.view_pool_series）
    _R("GET", POOL_QUEUE_PATH.pattern, "read", handler="_get_pool_queue"),                         # 算力池等待表按需分页只读接口（#1253，复走 users.view_pool_queue）
    _R("GET", PROJECT_CONFIG_PATH.pattern, "read", own="new", handler="_get_project_config"),         # 取项目配置（#161、#819）：未登记新项目放行到 handler 回 404，他人已登记含管理员只读排障均 403
    _R("GET", PROJECT_READ_PATH.pattern, "read", own="path", handler="_get_project_read"),         # labmon status|disk|records（#52）：只读，普通用户只看自己的项目
    _R("PUT", PROJECT_CONFIG_PATH.pattern, "project", own="new", handler="_put_project_config"),     # 推项目配置（#161）：第一次推的人是主人（#167）
    # 自己的语言、口令、令牌、推送、头像（#167、#458）：只认浏览器会话
    _R("POST", r"/api/me/lang", U.ACCOUNT, own="self", handler="_api_me_lang"),
    _R("POST", r"/api/password", U.ACCOUNT, own="self", handler="_api_password"),
    _R("POST", r"/api/tokens/add", U.ACCOUNT, own="self", handler="_api_tokens_add"),
    _R("POST", r"/api/revoke", U.ACCOUNT, own="self", handler="_api_revoke"),
    _R("POST", r"/api/push", U.ACCOUNT, own="self", handler="_api_push"),
    _R("POST", r"/api/push/test", U.ACCOUNT, own="self", handler="_api_push_test"),
    _R("POST", r"/api/account/avatar", U.ACCOUNT, own="self", handler="_api_account_avatar"),
    _R("DELETE", r"/api/account/avatar", U.ACCOUNT, own="self", handler="_delete_account_avatar"),       # 清除本人自定义头像（#458）：只认浏览器会话
    _R("GET", AVATAR_PATH.pattern, "read", handler="_get_avatar"),                            # 读取自定义头像（#458、#487）：必须已登录，所有已登录用户共享，未设或不存在统一 404
    _R("GET", r"/api/client/(install\.sh|ca\.crt|wheel|ephemeral\.py|agent\.py)", "read", handler="_get_client"),   # 由看板发客户端（#167、#477，dist.py）、临时主机上报脚本（#213）与出站 Agent 客户端（#402）
    _R("GET", r"/api/users", "admin", admin=True, lan=True, handler="_get_api_users"),          # 账号管理只在内网入口（#17）；自己的口令、令牌照常
    _R("POST", r"/api/users/add", "admin", admin=True, lan=True, handler="_api_users_add"),
    _R("POST", r"/api/users/role", "admin", admin=True, lan=True, handler="_api_users_role"),
    _R("POST", r"/api/users/reset", "admin", admin=True, lan=True, handler="_api_users_reset"),
    _R("POST", r"/api/users/revoke", "admin", admin=True, lan=True, handler="_api_users_revoke"),
    _R("POST", r"/api/users/remove", "admin", admin=True, lan=True, handler="_api_users_remove"),
    _R("POST", r"/api/users/hosts", "admin", admin=True, lan=True, handler="_api_users_hosts"),
    _R("POST", r"/api/users/ssh-setup", "admin", admin=True, lan=True, handler="_api_users_ssh_setup"),
    _R("GET", r"/api/pools/expand/preview", "admin", admin=True, lan=True, handler="_get_expand"),
    _R("POST", r"/api/pools/expand/(apply|cancel)", "admin", admin=True, lan=True, handler="_api_expand"),
    _R("GET", r"/api/pools/options", "admin", admin=True, lan=True, handler="_get_pools_options"),  # 共有算力池管理只在内网入口（#240），不随公网平台许可开放
    _R("POST", r"/api/pools/save", "admin", admin=True, lan=True, handler="_api_pools_save"),
    _R("POST", r"/api/pools/weight", "admin", admin=True, lan=True, handler="_api_pools_weight"),
    _R("POST", r"/api/pools/remove", "admin", admin=True, lan=True, handler="_api_pools_remove"),
    _R("POST", r"/api/fleet/promote", "admin", admin=True, lan=True, handler="_api_fleet_promote"),  # 组内服务器一键登记常驻主机（#434），仅内网管理员
    _R("POST", r"/api/fleet/demote", "admin", admin=True, lan=True, handler="_api_fleet_demote"),    # 组内服务器撤回常驻主机（#434），仅内网管理员
    _R("POST", r"/api/fleet/register", "admin", admin=True, lan=True, handler="_api_fleet_register"),  # 一键登记未登记运行中 SCM 作业为组内服务器（#1100），仅内网管理员
    _R("POST", r"/api/fleet/adopt", "admin", admin=True, lan=True, handler="_api_fleet_adopt"),      # 一键纳管未登记运行中 SCM 作业为自用主机（#890/#1100），仅内网管理员
    _R("GET", r"/assets/.*", "read", handler="_get_asset"),                     # 静态 JS/CSS 白名单资源（#460）：须登录，不匿名暴露；非法或未知路径由 _get_asset 回 404
    _R("GET", r"/intro\.html", "read", handler="_get_intro_html"),                                 # 按需图文版架构与算法介绍（#757，复用 docs/intro.html，须登录）
    _R("GET", r"/|/index\.html", "read", handler="_get_overview_page"),        # 工作台首页：普通用户只看到自己的（users.view）
    _R("GET", r"/overview\.json", "read", handler="_get_overview_json"),       # 工作台快照：普通用户只看到自己的（users.view）
    _R("GET", r"/records\.json", "read", handler="_get_records_json"),         # 记录流：普通用户只看到自己的（users.visible）
    _R("GET", r"/collect/status\.json", ("project", "deploy"), admin=True, handler="_get_collect_status"),
    _R("GET", r"/p/[^/]+/collect/status\.json", "project", own="path", handler="_get_collect_status"),
    _R("GET", r"/p/[^/]+/jobs\.json", "read", own="path", handler="_get_project_page"),
    _R("GET", r"/p/[^/]+/resources\.json", "read", own="path", handler="_get_project_page"),
    _R("GET", r"/p/.*", "read", own="path", handler="_get_project_page"),                           # 项目页：普通用户只看自己的项目（#167）
    _R("GET", r"/fleet/op\.json", "read", admin=True, handler="_get_fleet_op"),   # 平台操作进度只给管理员
    _R("GET", r"/fleet/recover\.json", "admin", admin=True, ops=True, handler="_get_fleet_recover"),
    _R("GET", r"/fleet/grab\.json", "read", admin=True, handler="_get_fleet_grab"),  # 目标池自动抢卡队列与状态（#1098），只给管理员
    _R("GET", r"/fleet/pools\.json", "read", admin=True, handler="_get_fleet_pools"),   # 平台资源池余量只给管理员
    _R("GET", r"/fleet/plan\.json", "read", admin=True, handler="_get_fleet_plan"),   # 开机/换人/换节点向导预览只给管理员
    _R("GET", r"/fleet/person/.*\.json", "read", admin=True, handler="_get_fleet_person"),         # 人员详情只给管理员
    _R("GET", r"/fleet/[^/]+\.json", "read", own="fleet_srv", handler="_get_fleet_detail"),        # 服务器曲线：管理员全看，普通用户只看本人持有（#211）
    _R("GET", r"/fleet/.*", "read", admin=True, handler="_get_fleet_fallback"),                       # 兜底：其余组内路由只给管理员
    _R("POST", r"/fleet/recover/settings", "admin", admin=True, ops=True, handler="_post_fleet_recover"),
    _R("POST", r"/fleet/grab/preview", "admin", admin=True, ops=True, handler="_post_fleet_grab_preview"),
    _R("POST", r"/fleet/grab/create", "admin", admin=True, ops=True, handler="_post_fleet_grab_create"),
    _R("POST", r"/fleet/grab/settings", "admin", admin=True, ops=True, handler="_post_fleet_grab_settings"),
    _R("POST", r"/fleet/grab/priority", "admin", admin=True, ops=True, handler="_post_fleet_grab_priority"),
    _R("POST", r"/fleet/grab/edit", "admin", admin=True, ops=True, handler="_post_fleet_grab_edit"),
    _R("POST", r"/fleet/grab/pause", "admin", admin=True, ops=True, handler="_post_fleet_grab_pause"),
    _R("POST", r"/fleet/grab/resume", "admin", admin=True, ops=True, handler="_post_fleet_grab_resume"),
    _R("POST", r"/fleet/grab/cancel", "admin", admin=True, ops=True, handler="_post_fleet_grab_cancel"),
    _R("POST", r"/fleet/grab/reconcile", "admin", admin=True, ops=True, handler="_post_fleet_grab_reconcile"),
    _R("POST", r"/fleet/grab/resolve", "admin", admin=True, ops=True, handler="_post_fleet_grab_resolve"),
    _R("POST", r"/fleet/pools/refresh", "read", admin=True, handler="_post_fleet_pools_refresh"),     # 只读刷新平台资源池余量（#328）：内网管理员含 read 令牌可调，公网另核 can_ops
    _R("POST", r"/fleet/merge/preview", "admin", admin=True, ops=True, handler="_post_fleet_merge_preview"),
    _R("POST", r"/fleet/op/merge", "admin", admin=True, ops=True, handler="_post_fleet_op"),
    _R("POST", r"/fleet/op/platform_fault", "admin", admin=True, lan=True, ops=True, handler="_post_fleet_op"),
    _R("POST", r"/fleet/op/remove", "admin", admin=True, ops=True, handler="_post_fleet_op"),
    _R("POST", r"/fleet/op/.*", "admin", admin=True, ops=True, handler="_post_fleet_op"),
    _R("POST", r"/fleet/probe/.*", "admin", admin=True, ops=True, handler="_post_fleet_probe"),
    _R("POST", r"/renew/.*", "admin", admin=True, ops=True, handler="_post_renew"),
    _R("POST", r"/sched/weight", "project", admin=True, own="body", handler="_post_sched"),   # 调度权重（#157 E 节的表）只给管理员；focus/unfocus/pause/resume 归 own="body"（#535）
    _R("POST", r"/project/(owner|delete)", "admin", admin=True, own="body", handler="_post_project"),          # 换项目主人（#167）：只给管理员
    _R("POST", r"/sched/[^/]+", "project", own="body", handler="_post_sched"),
    _R("POST", r"/project/[^/]+", "project", own="body", handler="_post_project"),
    _R("POST", r"/reg/(move|rm)", "project", own="reg", handler="_post_reg"),
    _R("POST", r"/p/[^/]+/collect", "project", own="path", handler="_post_collect"),
    _R("POST", r"/collect", ("project", "deploy"), admin=True, handler="_post_collect"),         # 部署核对也要立即采集（tools/deploy.py 用 deploy 令牌）
]


def route_of(method: str, path: str) -> Route:
    r = next((r for r in ROUTES if r.method == method and r.path.fullmatch(path)), None)
    return r or Route(method, re.compile(re.escape(path)), "read" if method == "GET" else "admin", method != "GET")


PATH_PID = re.compile(r"/(?:p|api/projects?)/([^/]+)(?:/.*)?")      # own="path"、"new"：地址里的项目 id


def _NO_GUARD(host: str | None = None) -> None:
    """管理员、不用按对象核的请求：Handler.guard 什么都不核（#19）。"""


def root_rel(path: str) -> str:
    """从 path 回看板根的相对地址（../ 几层，在根下是 ./）：服务端写的跳转与链接都用它，反代在前面加了路径前缀也不用改（#165）。"""
    return "../" * max(0, path.count("/") - 1) or "./"


def login_url(path: str) -> str:
    """没登录时跳去的登录页：相对地址（root_rel；在根下省掉 ./），next 是相对看板根的原路径（浏览器跳转时带着 #/… 的视图）。"""
    return root_rel(path).removeprefix("./") + "login?next=" + quote(path.lstrip("/"), safe="/")


def safe_next(nxt: str) -> str:
    """登录后回哪：只认看板里的相对路径（不带协议、不以 / 开头、没有 ..），别的回看板根，不当跳转器用。"""
    return nxt if re.fullmatch(r"[A-Za-z0-9_.~%/-]*", nxt or "") and not nxt.startswith("/") and ".." not in nxt else ""


SCHED_ACTS = {"focus": ("focus", True), "unfocus": ("focus", False), "pause": ("pause", True), "resume": ("pause", False)}    # POST /sched/<动作>


def _halt_overview(overview: Overview, signum: int, *, deadline: float | None = None, started: float | None = None) -> None:
    """在途采集仍可能续租或写 worker 输入，未停稳时禁止提前交接。"""
    begin = monotonic()
    if deadline is None:
        deadline = begin + LS.RELEASE_S
    halted = overview.halt(deadline=deadline)
    stopped = checked = monotonic()
    result = "采集未停，跳过租约交接与释放" if not halted else "预算耗尽，未释放租约"
    if halted and stopped < deadline:
        try:
            # 读盘期间意图可能过期或被撤销，保留前再核对一次。
            keep = (signum == signal.SIGTERM and DP.planned_restart() and LS.holds_lease(deadline=deadline)
                    and not JT.revoking() and DP.planned_restart())
        except (ConfigError, OSError):
            keep = False
        checked = monotonic()
        if checked < deadline and keep:
            result = "部署重启保留租约"
        elif checked < deadline:
            try:
                released = LS.release(deadline=deadline)
                unknown = any(not r or r.get("bad") or r.get("lock_failed") for r in released.values())
                result = "部分租约释放未确认" if unknown else "完成租约释放检查"
            except (ConfigError, OSError):
                result = "无法确认租约释放结果"
    end = monotonic()
    prepare = begin - started if started is not None else 0
    log(f"停机：唤醒与离线导出 {prepare:.2f}s，采集 {stopped - begin:.2f}s，复核 {checked - stopped:.2f}s，释放 {end - checked:.2f}s，{result}")


def serve(port: int, interval: int | None = None, public_port: int | None = None) -> int:
    """起看板服务：内网入口绑 [server] 的 lan_bind（缺省 127.0.0.1）:port，配了证书就是 HTTPS；给了 public_port 另起公网入口，只绑 127.0.0.1（给隧道接）。
    两个端口都只由命令行给（labmon service 写进托管配置），哪台机器用哪个端口按那台的情况定（#165：dashboard-host 上 8765 被别的程序占着）。
    都要登录（users.py）。项目按登记加载（Server.sync，#161）。[server] 写错、证书读不了、端口占着：记一行日志、退出码 2，不退回明文、不只开一半。"""
    try:
        conf = server_conf()
        DP.mark_start()
        minimum = conf["min_client_commit"]
        if minimum and minimum not in DI.history(DP.RUNNING["commit"] or ""):
            raise ConfigError("[server] min_client_commit 要是看板当前运行提交或其祖先")
    except (ConfigError, DI.Unavailable) as e:
        log(f"看板服务没起来：{e}")
        return 2
    try:
        srv = Server((conf["lan_bind"], port), interval=interval, conf=conf)
        pub = Listener(("127.0.0.1", public_port), srv, conf["public_hosts"]) if public_port else None
    except (OSError, ssl.SSLError) as e:
        log(f"看板服务没起来：内网入口 {conf['lan_bind']}:{port}{f' 或公网入口 127.0.0.1:{public_port}' if public_port else ''} 用不了（端口占着，或证书读不了）：{e}")
        return 2
    role = LS.tick()                                  # 先定一次主备再起各线程（#163）：本机标记是主、租约其实在别的看板服务手里时，不先动组内服务器与项目
    srv.sync()
    projects = list(srv.projects.values())
    srv.overview.start("overview")
    def supervise_supply() -> None:
        while not srv.shutdown_ev.wait(5):
            try:
                CLP.colab_provider_health_tick()
            except Exception as exc:
                log(f"Colab 供给端巡检失败：{type(exc).__name__}")

    threading.Thread(target=supervise_supply, name="colab-supply", daemon=True).start()
    threading.Thread(target=srv.fleet.loop, name="fleet", daemon=True).start()
    threading.Thread(target=_watch_collections, args=(srv,), name="collection-watch", daemon=True).start()
    threading.Thread(target=srv.grab_sched.loop, name="grab-sched", daemon=True).start()
    if HC.enabled():                                  # 看板服务跑在 WSL 里：体检所在的 Windows 机（#166），计划维护期间不推（maint，#165）
        threading.Thread(target=HC.loop, name="hostcheck", daemon=True).start()
    if pub:
        threading.Thread(target=pub.serve_forever, name="public", daemon=True).start()
    rotate_log()
    stopping = threading.Event()

    def bye(signum: int, _frame: FrameType | None, *, deadline: float | None = None) -> None:
        """先停采集，避免释放后又被本轮续上。"""
        if stopping.is_set():
            return
        stopping.set()
        started = monotonic()
        if deadline is None:
            deadline = started + LS.RELEASE_S
        srv.begin_shutdown(deadline=deadline)
        threading.Thread(target=srv.shutdown, daemon=True).start()
        if pub:
            threading.Thread(target=pub.shutdown, daemon=True).start()
        _halt_overview(srv.overview, signum, deadline=deadline, started=started)
    for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, bye)
    log(f"服务启动：内网入口 {'https' if srv.secure else 'http'}://{conf['lan_bind']}:{port}/" + (f"，公网入口 127.0.0.1:{public_port}（给隧道接）" if pub else "")
        + f" ；项目 {', '.join(p.id for p in projects)}；{'主' if role == 'primary' else '备用（' + LS.text() + '）'}" + ("" if U.any_user() else "；还没有账号：labmon user person <人员名>，再 labmon user add <账号> --person <人员名> --admin"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        bye(signal.SIGINT, None)
    return 0
