"""内置 SQLite（WAL）混合存储层（#511 唯一实现，零第三方依赖，仅用 Python 标准库 sqlite3）。

统一承接服务端 4 张高频追加 / 多维检索热表，其余配置、远端 worker 文件与物化快照保持纯文件：
- events   （原 overview/events.jsonl，保留 365 天）+ event_hosts 多主机倒排表
- hostlog  （原 overview/hostlog/<host>.jsonl，保留 30 天）
- usage    （原 overview/usage/<host>.jsonl，保留 30 天）
- history  （原 projects/<id>/out/.labmon/history.jsonl，保留 history_hours）

数据库路径：<state_root>/labmon.db（权限 0o600，WAL 模式）。
连接策略（#639）：
- 按库常驻连接（_Pool）：一条写连接在进程内按库写锁（RLock）下独占使用，BEGIN IMMEDIATE 串行化写入，busy_timeout = 5000ms；
  另留至多 _READERS_IDLE 条空闲只读连接（mode=ro 与 PRAGMA query_only = ON，WAL 下与写入并发不阻塞），并发读更多时临时多开、用完即关。
  进程里一直开着连接，WAL 不会在每次关连接时被 checkpoint 加 fsync（SQLite 只在最后一个连接关闭时这样做），
  提交只写 WAL（synchronous = NORMAL），满 1000 页由 SQLite 自动 checkpoint，checkpoint 后 WAL 截到 journal_size_limit；
- 连接池只认当前这一个库文件（路径 + inode）：换了状态目录、恢复或删库重建都把旧库的连接全关掉；close_all 关掉全部连接
  （backup.restore 挪目录前、测试清理临时目录前调用，Windows 下文件不被占用），进程退出时 atexit 关闭；
- 主节点有写权限时，存量旧 JSONL 在首次读写对应表时自动一次性无损导入，事务 COMMIT 成功后改名为 *.migrated（标明「可删」，登记于 docs/concepts.md）；
- 主节点首次写入在显式事务内按版本加表。v2 的 host_cursors 只记每台主机各流的位置，原表结构保持不变；
- 在线一致冷备与恢复统一走 sqlite3.backup()（backup_to / restore_from）。
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
import contextlib
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
import math
import re
import os
from pathlib import Path
import sqlite3
import threading
import time
import typing
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Tuple, TypedDict, TypeVar, Union, cast, overload

from . import util
from .state import file_sig, iter_rows, state_dir, state_root
from .worker.pure import gpu_model, host_cards, is_hold, job_gpu_model_counts, wait_reason_code

# issue_watch 经 records 在 Python 3.8 导入本模块，运行期别名也须兼容。
# payload 保留各事件、用量与历史记录的原始 JSON，索引列和查询结果另行约束。
JsonRow = Dict[str, Any]
DbIdent = Union[Tuple[str, int, int], Tuple[str, int, int, str]]
CacheSignature = Tuple[Union[str, int], ...]
RecordVersions = Dict[str, Tuple[int, int, int]]  # 写入代次、删除代次、最大 id
_RecordDays = Dict[str, Tuple[int, Dict[int, int]]]
_RecordQuery = Tuple[str, List[Union[str, float]]]
_EventRow = Tuple[float, int, str]
_HostRow = Tuple[float, str, int, str]
_MergeItem = Tuple[float, int, str, int, JsonRow]
_Recent = Dict[Tuple[object, ...], List[JsonRow]]
_TotalsRow = Tuple[str, str, float, float, int, Union[float, None], Union[float, None]]
_TotalsBucket = List[Any]   # [gpu_h, cpu_h, jobs, gpu_since, cpu_since]
_TotalsDeltas = Dict[Tuple[str, str, str], _TotalsBucket]   # (project, host, gpu) -> bucket
_Index = TypeVar("_Index")
_WriteFunc = TypeVar("_WriteFunc", bound=Callable[..., object])


class ProjectGpuTotal(TypedDict):
    gpu: str
    gpu_h: float


class _ProjectTotalsBase(TypedDict):
    gpu_h: float
    cpu_h: float
    jobs: int


class ProjectTotals(_ProjectTotalsBase, total=False):
    gpu_since: int
    cpu_since: int
    by_gpu: List[ProjectGpuTotal]


class HostCursor(TypedDict):
    inode: str
    offset: int
    updated_at: float
    meta: JsonRow


class StoreStats(TypedDict):
    exists: bool
    db_bytes: int
    wal_bytes: int
    journal_mode: str | None
    rows: dict[str, int]
    event_kinds: dict[str, int]
    event_kinds_total: int


SCHEMA_VERSION = 13
COLAB_FINISHED = "status IN ('done', 'failed', 'killed', 'unknown') AND end_ts IS NOT NULL"
# 只索引需清暂估的终态。旧库建索引时一次回填，迟到回执和重放写回时自动维护。
COLAB_PENDING_CU = (
    f"{COLAB_FINISHED} AND CASE WHEN json_valid(meta_json) THEN "
    "json_type(meta_json,'$.cu_estimated')='true' OR CAST(json_extract(meta_json,'$.provisional_cu') AS REAL)>0 END"
)
# 未结束的尝试与所有后续窗口重叠，按正无穷排在索引末尾。
COLAB_CU_END = "ifnull(end_ts,1e999)"
_CU_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_colab_pending_cu ON colab_attempts(pool_id,start_ts) WHERE {COLAB_PENDING_CU}",
    f"CREATE INDEX IF NOT EXISTS idx_colab_cu_end ON colab_attempts(pool_id,{COLAB_CU_END},start_ts)",
)
_ACTIVE_VM_INDEX = "CREATE INDEX IF NOT EXISTS idx_colab_attempts_vm_active ON colab_attempts(host_id, instance_id) WHERE status IN ('running', 'stopping')"
UNKNOWN_GPU_LABEL = "未知型号"
_TOTALS_EPS = 1e-12              # 微量副卡型与归零判定阈值，防吞掉微量混卡贡献（#1131）
DB_NAME = "labmon.db"
MIGRATED_SUFFIX = ".migrated"
USAGE_KEEP_S = 30 * 86400        # usage 表保留期（30 天，overview / waits 共用）
_BUSY_TIMEOUT_MS = 5000
_CACHE_KB = 8192                 # 单连接 SQLite 页缓存上限 8 MiB，防长驻 RSS 爬坡
_READERS_IDLE = 2                # 每个库常驻的空闲只读连接条数上限（加上写连接，页缓存最多约 24 MiB）
_WAL_LIMIT = 8 * 1024 * 1024     # checkpoint 后 WAL 文件截到 8 MiB 以内（一次性迁移等大事务撑大的 WAL 不长期占盘）
_MIGRATE_BATCH = 1000
_INIT_CACHE_MAX = 32
_CLEAN_DIR_CACHE_MAX = 64
_TABLES = ("events", "hostlog", "usage", "history")
DIAG_MAX_ITEMS = 100
_MIN_SQLITE_VERSION = (3, 24, 0)  # WAL + UPSERT（ON CONFLICT ... DO UPDATE）最低 SQLite 版本


def _require_sqlite_version() -> None:
    """校验运行期 SQLite 版本是否满足 WAL 与 UPSERT 语法最低要求（>= 3.24.0）。"""
    if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
        need = ".".join(str(x) for x in _MIN_SQLITE_VERSION)
        raise RuntimeError(
            f"内置 SQLite 存储需要 SQLite >= {need}（支持 WAL 与 UPSERT），当前环境为 {sqlite3.sqlite_version}"
        )

_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
# db_path_str -> st_ino（确认库已建表且未删换；只用于跳过重复 DDL/WAL 初始化）
_INITIALIZED: OrderedDict[str, int] = OrderedDict()
# dir_path_str -> file_sig(dir)（确认 legacy hostlog/ 或 usage/ 目录下无待迁 *.jsonl，目录 mtime 变了即重扫）
_CLEAN_LEGACY_DIRS: OrderedDict[str, tuple[int, int, int]] = OrderedDict()


def db_path(root: Path | None = None) -> Path:
    """SQLite 数据库文件路径：<state_root>/labmon.db。"""
    return (root or state_root()) / DB_NAME


def is_db_file(name: str) -> bool:
    """按根目录文件名识别主库、附属文件、暂存文件和升级快照。业务文件可以与暂存文件同前缀。"""
    if name.endswith((".json", ".jsonl")):
        return False
    return (name == DB_NAME or name.startswith((DB_NAME + ".tmp", DB_NAME + ".stage", DB_NAME + ".copy"))
            or name.endswith((".db-wal", ".db-shm", ".db-journal"))
            or (".db." in name and name.endswith(".bak")))


_MIGRATED_TS_RE = re.compile(r"\.migrated(?:\.\d+(?:\.\d+)?)?$")


def is_migrated_file(name: str) -> bool:
    """判断文件名是否为一次性历史 JSON/JSONL 迁移后保留的回退备份（精确后缀 *.migrated 或 *.migrated.<数字时间戳>）。"""
    return bool(_MIGRATED_TS_RE.search(name))


def is_legacy_file(root: Path, p: Path) -> bool:
    """可删（#511 迁移，2027-01-15 后可删）：p 是否是 migrate_all 会迁进 SQLite 的旧 JSONL（root 是状态根）：
    overview/events.jsonl、overview/hostlog/*.jsonl、overview/usage/*.jsonl、projects/<项目>/out/.labmon/history.jsonl（项目目录不是软链接）。
    backup._write 在主节点先迁再打包，在备用节点遇到待迁文件就报错，避免漏备或重复导入。"""
    try:
        parts = p.relative_to(root).parts
    except ValueError:
        return False
    if parts == ("overview", "events.jsonl"):
        return True
    if len(parts) == 3 and parts[0] == "overview" and parts[1] in ("hostlog", "usage") and parts[2].endswith(".jsonl"):
        return True
    return (len(parts) == 5 and parts[0] == "projects" and parts[2:] == ("out", ".labmon", "history.jsonl")
            and not (root / "projects" / parts[1]).is_symlink())


def _db_lock(path: Path) -> threading.RLock:
    key = str(path)
    with _LOCKS_GUARD:
        lk = _DB_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _DB_LOCKS[key] = lk
        return lk


def close_all(path: Path | None = None) -> None:
    """关掉常驻连接（path 给了只关这个库的）并清理进程内初始化与目录扫描缓存：backup.restore 挪状态目录前、
    测试清理临时目录前调用（Windows 下文件不被占用），进程退出时经 atexit 调用。"""
    with USAGE_INDEX_LOCK:
        _UIDX.clear()
    with _LOCKS_GUARD:
        if path is None:
            pools = list(_POOLS.values())
            _POOLS.clear()
            _INITIALIZED.clear()
            _CLEAN_LEGACY_DIRS.clear()
        else:
            key = str(path)
            pools = [p for p in (_POOLS.pop(key, None),) if p is not None]
            _INITIALIZED.pop(key, None)
            _CLEAN_LEGACY_DIRS.clear()
    for p in pools:
        _retire(p)


atexit.register(close_all)


def _cat_kind_filter(cat: str, col: str) -> tuple[str | None, list[str], bool]:
    """按当前 records.EVENT_KINDS 动态将分类 cat 翻译为 kind 的 SQL 过滤条件（唯一口径，避免写盘固化派生 cat 列）。
    返回 (sql_clause_or_none, params, possible)：possible=False 表示当前无任何 kind 归入该分类，可直接短路返回空。"""
    from .records import EVENT_KINDS
    if cat == "queue":
        non_queue = sorted(k for k, meta in EVENT_KINDS.items() if meta[2] != "queue")
        if not non_queue:
            return None, [], True
        qs = ",".join("?" for _ in non_queue)
        return f"{col} NOT IN ({qs})", non_queue, True
    kinds = sorted(k for k, meta in EVENT_KINDS.items() if meta[2] == cat)
    if not kinds:
        return None, [], False
    qs = ",".join("?" for _ in kinds)
    return f"{col} IN ({qs})", kinds, True


def _view_kind_filter(view: str, col: str) -> tuple[str | None, list[str], bool]:
    """按当前 records.view_matches / NOISE_KINDS 动态将主视图 view 翻译为 kind 的 SQL 过滤条件（#939，与 view_matches 严格等价）。"""
    from .records import EVENT_KINDS, NOISE_KINDS, view_matches
    if not view or view == "all":
        return None, [], True
    if view == "key":
        noise = sorted(NOISE_KINDS)
        if not noise:
            return None, [], True
        qs = ",".join("?" for _ in noise)
        return f"({col} IS NULL OR {col} NOT IN ({qs}))", noise, True
    kinds = sorted(k for k in EVENT_KINDS if view_matches(k, view))
    if not kinds:
        return None, [], False
    qs = ",".join("?" for _ in kinds)
    return f"{col} IN ({qs})", kinds, True


def _num_ts(val: object, default: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return default


def _json_dumps(obj: JsonRow, *, sort_keys: bool = False) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys)


def _chmod_private(path: Path) -> None:
    """收紧数据库文件权限为 0o600（POSIX 生效，Windows 无 chmod 语义时忽略）。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _create_private_file(path: Path) -> None:
    """若文件不存在，先以 0o600 原子建空文件，避免 SQLite 默认 umask 落盘过宽权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except FileExistsError:
        pass


class _Reader(sqlite3.Connection):
    """只读连接随池换库一起关闭。用主库结构版本感知 WAL 中的建删表，普通数据提交不失效。"""
    _schema: int | None = None
    _tables: frozenset[str]

    def tables(self) -> frozenset[str]:
        version = self.execute("PRAGMA main.schema_version").fetchone()[0]
        if version != self._schema:
            self._tables = frozenset(row[0] for row in self.execute("SELECT name FROM sqlite_master WHERE type='table'"))
            self._schema = version
        return self._tables


class _Writer(sqlite3.Connection):
    """仅在 write_transaction 借出期间记录本轮是否必须回滚。"""
    rollback_only: bool | None = None


def _managed(conn: sqlite3.Connection | None) -> typing.TypeGuard[_Writer]:
    return isinstance(conn, _Writer) and conn.rollback_only is not None


def _cu_index_json_fallback(conn: sqlite3.Connection) -> None:
    """未编入 JSON1 的 SQLite 也能维护同一索引。只补索引所用的顶层标量操作。"""
    def fields(raw):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else {}

    def scalar(raw, path):
        value = (fields(raw) or {}).get(path[2:])
        return value if isinstance(value, (str, int, float)) else None

    conn.create_function("json_valid", 1, lambda raw: fields(raw) is not None, deterministic=True)
    conn.create_function("json_type", 2, lambda raw, path: "true" if scalar(raw, path) is True else None, deterministic=True)
    conn.create_function("json_extract", 2, scalar, deterministic=True)


def _open_conn(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    _require_sqlite_version()
    # check_same_thread=False：常驻连接会在线程间传递，同一时刻只由一个线程使用（写连接靠按库写锁，只读连接靠借还）
    target = path.absolute().as_uri() + "?mode=ro" if readonly else str(path)
    conn = None
    try:
        conn = sqlite3.connect(target, uri=readonly, timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None,
                               check_same_thread=False, factory=_Reader if readonly else _Writer)
        try:
            conn.execute("SELECT json_valid('{}')")
        except sqlite3.OperationalError as exc:
            if "no such function" not in str(exc):
                raise
            _cu_index_json_fallback(conn)
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA cache_size = -{_CACHE_KB}")
        conn.execute("PRAGMA foreign_keys = ON")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(f"PRAGMA journal_size_limit = {_WAL_LIMIT}")
    except Exception as exc:
        if conn is not None:
            conn.close()
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if readonly and code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN) and not os.access(path.parent, os.W_OK):
            # 活库可能还有未合并的提交，不能用 immutable 绕开 WAL。
            raise sqlite3.OperationalError(f"只读目录无法打开 SQLite 库，请检查 WAL 附属文件 -wal、-shm 是否存在且可读：{exc}") from exc
        raise
    return conn


# v1 原表与索引，后续版本只追加独立的建表语句。
_DDL = (
    """
    CREATE TABLE IF NOT EXISTS store_meta (
        key TEXT PRIMARY KEY,
        val TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        t REAL NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        host TEXT,
        has_hosts INTEGER NOT NULL DEFAULT 0,
        project TEXT,
        target TEXT,
        who TEXT,
        report_id TEXT,
        to_user TEXT,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_hosts (
        host TEXT NOT NULL,
        t REAL NOT NULL,
        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        PRIMARY KEY (host, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_t ON events(t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_kind_t ON events(kind, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_project_t ON events(project, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_host_t ON events(host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_who_t ON events(who, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_report_id ON events(report_id, id DESC) WHERE report_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_events_to_user ON events(kind, to_user, t DESC) WHERE to_user IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_events_global_ovr ON events(kind, target, t DESC) WHERE host IS NULL AND has_hosts = 0",
    "CREATE INDEX IF NOT EXISTS idx_event_hosts_host_t ON event_hosts(host, t DESC, event_id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_event_hosts_eid ON event_hosts(event_id)",
    """
    CREATE TABLE IF NOT EXISTS hostlog (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        host TEXT NOT NULL,
        t REAL NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        project TEXT,
        target TEXT,
        who TEXT,
        dedup TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (host, dedup)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hostlog_t ON hostlog(t DESC, host DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_host_t ON hostlog(host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_kind_t ON hostlog(kind, t DESC, host DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_project_t ON hostlog(project, t DESC, id DESC)",
    """
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        host TEXT NOT NULL,
        s REAL NOT NULL,
        t REAL NOT NULL,
        n TEXT NOT NULL,
        p TEXT NOT NULL DEFAULT '',
        root TEXT NOT NULL DEFAULT '',
        queue TEXT NOT NULL DEFAULT '',
        st TEXT NOT NULL DEFAULT '',
        wait REAL,
        u REAL,
        ngpu INTEGER NOT NULL DEFAULT 0,
        accel TEXT NOT NULL DEFAULT '',
        timeout_inst TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL,
        UNIQUE (host, s, n, root, queue)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_usage_t ON usage(t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_host_t ON usage(host, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_host_s ON usage(host, s DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_project_t ON usage(p, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_project_host_t ON usage(p, host, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_queue_t ON usage(queue, t DESC)",
    """
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project TEXT NOT NULL,
        host TEXT NOT NULL DEFAULT '',
        t REAL NOT NULL,
        ok INTEGER NOT NULL DEFAULT 1,
        payload TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_history_project_t ON history(project, t ASC, id ASC)",
    "CREATE INDEX IF NOT EXISTS idx_history_project_host_t ON history(project, host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_history_t ON history(t DESC)",
)


# 两类授权使用相同列和索引。旧版只读个人表，不能把公共目录误当个人根。
_SHARE_SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS colab_drive_shares (
            pool_id TEXT NOT NULL,
            user TEXT NOT NULL COLLATE NOCASE,

            binding_id TEXT NOT NULL,
            accepted_invite TEXT,
            retired INTEGER NOT NULL DEFAULT 0,
            op_generation INTEGER,
            op_email TEXT,
            uncertain_email TEXT,
            last_op TEXT,
            generation INTEGER NOT NULL DEFAULT 1,

            desired_email TEXT,
            granted_email TEXT,

            folder_id TEXT,
            web_view_link TEXT,
            permission_id TEXT,

            managed_permission INTEGER NOT NULL DEFAULT 0,

            state TEXT NOT NULL,
            op_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_at REAL,
            error_code TEXT,

            updated_at REAL NOT NULL,

            PRIMARY KEY(pool_id, user)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_colab_drive_shares_due
            ON colab_drive_shares(pool_id, state, next_retry_at)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_colab_drive_shares_op
            ON colab_drive_shares(op_id)
            WHERE op_id IS NOT NULL
        """,
)

_SCHEMA_STEPS = {
    1: _DDL,
    2: ("""
        CREATE TABLE IF NOT EXISTS host_cursors (
            host TEXT NOT NULL,
            stream TEXT NOT NULL,
            inode TEXT NOT NULL DEFAULT '',
            offset INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            meta TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (host, stream)
        )
    """,),
    3: ("""
        CREATE TABLE IF NOT EXISTS project_totals (
            project TEXT NOT NULL,
            gpu TEXT NOT NULL DEFAULT '',
            gpu_h REAL NOT NULL DEFAULT 0.0,
            cpu_h REAL NOT NULL DEFAULT 0.0,
            jobs INTEGER NOT NULL DEFAULT 0,
            gpu_since REAL,
            cpu_since REAL,
            PRIMARY KEY (project, gpu)
        )
    """,),
    4: (
        """
        CREATE TABLE IF NOT EXISTS project_host_totals (
            project TEXT NOT NULL,
            host TEXT NOT NULL,
            gpu TEXT NOT NULL DEFAULT '',
            gpu_h REAL NOT NULL DEFAULT 0.0,
            cpu_h REAL NOT NULL DEFAULT 0.0,
            jobs INTEGER NOT NULL DEFAULT 0,
            gpu_since REAL,
            cpu_since REAL,
            PRIMARY KEY (project, host, gpu)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_project_host_totals_proj ON project_host_totals(project)",
    ),
    5: (
        """
        CREATE TABLE IF NOT EXISTS colab_pools (
            pool_id TEXT PRIMARY KEY,
            owner TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL DEFAULT '',
            max_concurrent INTEGER NOT NULL DEFAULT 1,
            gpu_order TEXT NOT NULL DEFAULT '[]',
            high_mem INTEGER NOT NULL DEFAULT 0,
            default_timeout_min INTEGER NOT NULL DEFAULT 360,
            default_max_cu REAL,
            idle_release_s INTEGER NOT NULL DEFAULT 3600,
            provider_state TEXT NOT NULL DEFAULT '{}',
            members_ver INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS colab_pool_members (
            pool_id TEXT NOT NULL REFERENCES colab_pools(pool_id) ON DELETE CASCADE,
            user TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            added_at REAL NOT NULL DEFAULT 0,
            added_by TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (pool_id, user)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_pool_members_user ON colab_pool_members(user)",
        "CREATE INDEX IF NOT EXISTS idx_colab_pool_members_user_lower ON colab_pool_members(LOWER(user))",
        """
        CREATE TABLE IF NOT EXISTS colab_queues (
            queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
            pool_id TEXT NOT NULL REFERENCES colab_pools(pool_id) ON DELETE CASCADE,
            project TEXT NOT NULL,
            jobs_name TEXT NOT NULL,
            root TEXT NOT NULL DEFAULT '',
            par INTEGER NOT NULL DEFAULT 1,
            stop_policy TEXT,
            created_by TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            UNIQUE (pool_id, project, jobs_name)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_queues_proj ON colab_queues(project)",
        """
        CREATE TABLE IF NOT EXISTS colab_jobs (
            job_id INTEGER PRIMARY KEY AUTOINCREMENT,
            queue_id INTEGER NOT NULL REFERENCES colab_queues(queue_id) ON DELETE CASCADE,
            pool_id TEXT NOT NULL,
            project TEXT NOT NULL,
            name TEXT NOT NULL,
            line TEXT NOT NULL,
            cmd TEXT NOT NULL DEFAULT '',
            pos INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'queued',
            requeue_on_stop INTEGER NOT NULL DEFAULT 0,
            submitted_by TEXT NOT NULL DEFAULT '',
            current_attempt_id TEXT,
            last_host TEXT,
            rc INTEGER,
            start_ts REAL,
            end_ts REAL,
            est_min REAL,
            gpu_n INTEGER,
            hints_json TEXT NOT NULL DEFAULT '{}',
            log_tail TEXT,
            last_line TEXT,
            log_mtime REAL,
            artifact_dir TEXT,
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            UNIQUE (queue_id, name)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_jobs_pool_st ON colab_jobs(pool_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_colab_jobs_proj ON colab_jobs(project, name)",
        """
        CREATE TABLE IF NOT EXISTS colab_attempts (
            attempt_id TEXT PRIMARY KEY,
            job_id INTEGER REFERENCES colab_jobs(job_id) ON DELETE SET NULL,
            pool_id TEXT NOT NULL,
            project TEXT NOT NULL,
            jobs_name TEXT NOT NULL DEFAULT '',
            job_name TEXT NOT NULL,
            host_id TEXT,
            instance_id TEXT,
            submitted_by TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            rc INTEGER,
            start_ts REAL NOT NULL,
            end_ts REAL,
            log_text TEXT,
            last_line TEXT,
            log_mtime REAL,
            artifact_dir TEXT,
            cu_est REAL,
            meta_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_attempts_job ON colab_attempts(job_id, start_ts DESC)",
        "CREATE INDEX IF NOT EXISTS idx_colab_attempts_proj_name ON colab_attempts(project, job_name, start_ts DESC)",
        "CREATE INDEX IF NOT EXISTS idx_colab_attempts_pool_time ON colab_attempts(pool_id, start_ts, end_ts)",
        _ACTIVE_VM_INDEX,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_colab_attempts_job_active ON colab_attempts(job_id) WHERE job_id IS NOT NULL AND status IN ('running', 'stopping')",
        """
        CREATE TABLE IF NOT EXISTS colab_leases (
            lease_id TEXT PRIMARY KEY,
            pool_id TEXT NOT NULL,
            project TEXT NOT NULL,
            job_id INTEGER REFERENCES colab_jobs(job_id) ON DELETE SET NULL,
            attempt_id TEXT,
            host_id TEXT NOT NULL,
            instance_id TEXT,
            holder TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'active',
            acquired_at REAL NOT NULL DEFAULT 0,
            heartbeat_at REAL NOT NULL DEFAULT 0,
            expires_at REAL,
            released_at REAL,
            meta_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_leases_pool_state ON colab_leases(pool_id, state)",
        "CREATE INDEX IF NOT EXISTS idx_colab_leases_proj_state ON colab_leases(project, state)",
        "CREATE INDEX IF NOT EXISTS idx_colab_leases_pool_time ON colab_leases(pool_id, acquired_at, released_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_colab_leases_host_active ON colab_leases(host_id) WHERE state IN ('active', 'releasing')",
        """
        CREATE TABLE IF NOT EXISTS colab_cu_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pool_id TEXT NOT NULL,
            t0 REAL NOT NULL,
            t1 REAL NOT NULL,
            kind TEXT NOT NULL,
            user TEXT NOT NULL DEFAULT '',
            project TEXT,
            job_name TEXT,
            attempt_id TEXT,
            host_id TEXT,
            cu REAL NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            rate_est REAL,
            estimated INTEGER NOT NULL DEFAULT 1,
            meta_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_colab_cu_ledger_pool_t ON colab_cu_ledger(pool_id, t1 DESC)",
        "CREATE INDEX IF NOT EXISTS idx_colab_cu_ledger_user_t ON colab_cu_ledger(pool_id, user, t1 DESC)",
        "CREATE INDEX IF NOT EXISTS idx_colab_cu_ledger_attempt ON colab_cu_ledger(attempt_id)",
    ),
    6: (
        """
        CREATE TABLE IF NOT EXISTS account_google (
            user TEXT PRIMARY KEY COLLATE NOCASE,
            google_email TEXT,
            revision INTEGER NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS colab_pool_invites (
            invite_id TEXT PRIMARY KEY,
            pool_id TEXT NOT NULL
                REFERENCES colab_pools(pool_id)
                ON DELETE CASCADE,
            user TEXT NOT NULL COLLATE NOCASE,
            invited_by TEXT NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(pool_id, user)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_colab_invites_user
            ON colab_pool_invites(user, created_at)
        """,
        *_SHARE_SCHEMA,
    ),
    7: (),
    8: (
        # 多次同名重建后仍要拒绝最早的旧目录。仅保留隔离所需的目录身份。
        """CREATE TABLE IF NOT EXISTS colab_retired_owner_dirs (
            pool_id TEXT NOT NULL, folder_id TEXT NOT NULL, PRIMARY KEY(pool_id, folder_id)
        )""",
    ),
    9: (
        *(stmt.replace("colab_drive_shares", "colab_public_shares") for stmt in _SHARE_SCHEMA),
        """CREATE VIEW IF NOT EXISTS colab_all_shares AS
           SELECT 'personal' AS scope,* FROM colab_drive_shares
           UNION ALL SELECT 'public',* FROM colab_public_shares""",
        """CREATE TABLE IF NOT EXISTS colab_public_roots (
            pool_id TEXT PRIMARY KEY REFERENCES colab_pools(pool_id) ON DELETE CASCADE,
            binding TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS colab_public_refs (
            pool_id TEXT NOT NULL, shared_id TEXT NOT NULL, resource TEXT NOT NULL,
            job_id INTEGER NOT NULL, attempt_id TEXT NOT NULL, lease_id TEXT NOT NULL,
            lease_gen INTEGER NOT NULL, last_used_at REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(pool_id, shared_id, resource, attempt_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_public_active ON colab_public_refs(pool_id,attempt_id) WHERE active=1",
    ),
    10: (
        """CREATE TABLE IF NOT EXISTS colab_public_submissions (
            pool_id TEXT NOT NULL REFERENCES colab_pools(pool_id) ON DELETE CASCADE,
            user TEXT NOT NULL COLLATE NOCASE, resource TEXT NOT NULL,
            binding TEXT NOT NULL, source_id TEXT, state TEXT NOT NULL, updated_at REAL NOT NULL,
            claim TEXT, publisher TEXT, target_id TEXT, error TEXT,
            PRIMARY KEY(pool_id,user,resource)
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_public_publisher ON colab_public_submissions(pool_id)
            WHERE state IN ('copying','finalizing')""",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_public_name ON colab_public_submissions(pool_id,resource)
            WHERE state IN ('finalizing','uncertain','published')""",
    ),
    11: (),
    12: (
        """CREATE TABLE IF NOT EXISTS wait_seen (
            host TEXT NOT NULL, t REAL NOT NULL, dedup TEXT NOT NULL,
            PRIMARY KEY(host,t,dedup)
        ) WITHOUT ROWID""",
        """CREATE INDEX IF NOT EXISTS idx_hostlog_wait_raw ON hostlog(host,t)
           WHERE kind='wait' AND dedup<'wait:'""",
        """CREATE TRIGGER IF NOT EXISTS skip_compacted_wait BEFORE INSERT ON hostlog
           WHEN NEW.kind='wait' AND EXISTS (
               SELECT 1 FROM wait_seen WHERE host=NEW.host AND t=NEW.t AND dedup=NEW.dedup
           ) BEGIN SELECT RAISE(IGNORE); END""",
    ),
    13: (
        """CREATE TABLE IF NOT EXISTS maintenance_ops (
            operation_id TEXT PRIMARY KEY, updated REAL NOT NULL, pending INTEGER NOT NULL,
            version INTEGER NOT NULL DEFAULT 1, payload TEXT NOT NULL
        ) WITHOUT ROWID""",
        "CREATE INDEX IF NOT EXISTS idx_maintenance_pending ON maintenance_ops(pending,updated)",
        "CREATE INDEX IF NOT EXISTS idx_events_maintenance ON events(project,t) WHERE kind='project_maintenance'",
    ),
}


def _has_table(conn: sqlite3.Connection, name: str, *others: str) -> bool:
    if isinstance(conn, _Reader):
        return conn.tables().issuperset((name, *others))
    # 写事务回滚后结构版本号可复用，写连接与外部连接始终直接查。
    return all(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None
               for table in (name, *others))


def has_queue_gpu(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "default_gpu" for r in conn.execute("PRAGMA table_info(colab_queues)"))


def has_account_drive_auth(conn: sqlite3.Connection) -> bool:
    return any(str(r[1]) == "drive_auth_at" for r in conn.execute("PRAGMA table_info(account_google)"))


def _has_usage_settled(conn: sqlite3.Connection) -> bool:
    return any(str(r[1]) == "settled" for r in conn.execute("PRAGMA table_info(usage)").fetchall())


def _as_num(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if math.isfinite(f):
            return f
    return None


def empty_project_totals() -> ProjectTotals:
    """无用量记录时的空累计结构（唯一默认形态）。"""
    return {"gpu_h": 0.0, "cpu_h": 0.0, "jobs": 0}


def clone_project_totals(tot: object, *, keep_precision: bool = False) -> dict[str, Any] | None:
    """校验并深拷贝 ProjectTotals（唯一归一化复制入口，#1131）：
    - 仅接受含合法数值字段（gpu_h / cpu_h / jobs 至少一项有效）的 Mapping，无效或空 dict 返回 None；
    - 空桶（gpu_h <= 0 且 cpu_h <= 0 且 jobs <= 0）净化为干净空结构，绝不保留脏 gpu_since/cpu_since/by_gpu；
    - gpu_h <= 0 时不保留脏 gpu_since 与 by_gpu；by_gpu 仅保留 gpu 为字符串且 gpu_h > 0 的条目并深拷；
    - keep_precision=True 供内部按主机拆桶与合并透传，保留原始浮点精度防提前舍入漂移。"""
    if not isinstance(tot, Mapping):
        return None
    gh_raw = _as_num(tot.get("gpu_h"))
    ch_raw = _as_num(tot.get("cpu_h"))
    jobs_raw = _as_num(tot.get("jobs"))
    if gh_raw is None and ch_raw is None and jobs_raw is None:
        return None
    gh = max(0.0, gh_raw or 0.0)
    ch = max(0.0, ch_raw or 0.0)
    jobs = max(0, int(round(jobs_raw or 0.0)))
    if gh <= 0.0 and ch <= 0.0 and jobs <= 0:
        return cast(dict[str, Any], empty_project_totals())
    out: dict[str, Any] = {
        "gpu_h": gh if keep_precision else round(gh, 3),
        "cpu_h": ch if keep_precision else round(ch, 3),
        "jobs": jobs,
    }
    if gh > 0.0:
        gs = _as_num(tot.get("gpu_since"))
        if gs is not None and gs > 0:
            out["gpu_since"] = int(gs)
        raw_bg = tot.get("by_gpu")
        if isinstance(raw_bg, list):
            by_gpu: list[dict[str, Any]] = []
            for item in raw_bg:
                if not isinstance(item, Mapping):
                    continue
                gname = item.get("gpu")
                gval = _as_num(item.get("gpu_h"))
                if isinstance(gname, str) and gval is not None and gval > 0.0:
                    by_gpu.append({"gpu": gname, "gpu_h": gval if keep_precision else round(gval, 3)})
            if by_gpu:
                out["by_gpu"] = by_gpu
    cs = _as_num(tot.get("cpu_since"))
    if cs is not None and cs > 0 and (ch > 0.0 or jobs > 0):
        out["cpu_since"] = int(cs)
    return out


def merge_project_totals(items: Iterable[Mapping[str, Any]]) -> ProjectTotals:
    """将多个 ProjectTotals（如多台可见主机的原始精度分桶）精确合并并统一在终态舍入（唯一实现，#1131）。
    自动跳过无有效贡献的空桶，防止空桶携带脏 gpu_since / cpu_since / by_gpu 污染结果。"""
    gpu_h = 0.0
    cpu_h = 0.0
    jobs = 0
    gpu_since: int | None = None
    cpu_since: int | None = None
    by_gpu: dict[str, float] = {}
    for raw in items:
        c = clone_project_totals(raw, keep_precision=True)
        if c is None or (c["gpu_h"] <= 0.0 and c["cpu_h"] <= 0.0 and c["jobs"] <= 0):
            continue
        gpu_h += float(c["gpu_h"])
        cpu_h += float(c["cpu_h"])
        jobs += int(c["jobs"])
        gs = c.get("gpu_since")
        if isinstance(gs, int) and (gpu_since is None or gs < gpu_since):
            gpu_since = gs
        cs = c.get("cpu_since")
        if isinstance(cs, int) and (cpu_since is None or cs < cpu_since):
            cpu_since = cs
        for bg in c.get("by_gpu") or []:
            g = str(bg["gpu"])
            by_gpu[g] = by_gpu.get(g, 0.0) + float(bg["gpu_h"])
    out: ProjectTotals = {
        "gpu_h": round(gpu_h, 3),
        "cpu_h": round(cpu_h, 3),
        "jobs": jobs,
    }
    if gpu_since is not None:
        out["gpu_since"] = gpu_since
    if cpu_since is not None:
        out["cpu_since"] = cpu_since
    bg_list = [
        cast(ProjectGpuTotal, {"gpu": g, "gpu_h": round(v, 3)})
        for g, v in sorted(by_gpu.items(), key=lambda kv: (-kv[1], kv[0]))
        if v > 0.0
    ]
    if bg_list:
        out["by_gpu"] = bg_list
    return out


def _gpu_model_shares(gpu_models: object, fallback_gpu: str) -> list[tuple[str, float]]:
    """将 {model: count} 归一化为 [(model, ratio), ...]；无有效多卡型映射时回退单桶 [(fallback_gpu, 1.0)]。"""
    if isinstance(gpu_models, Mapping):
        pairs: list[tuple[str, float]] = []
        for k, v in gpu_models.items():
            nm = str(k).strip() if k is not None else ""
            cnt = _as_num(v)
            if nm and cnt is not None and cnt > 0.0:
                pairs.append((nm, cnt))
        if pairs:
            total = sum(w for _, w in pairs)
            if total > 0.0:
                return [(nm, w / total) for nm, w in pairs]
    return [(fallback_gpu, 1.0)]


def _make_totals_buckets(
    project: str,
    gpu_h: float,
    cpu_h: float,
    has_cpu: bool,
    ts_since: float | None,
    shares: Sequence[tuple[str, float]],
) -> list[_TotalsRow]:
    """按卡型占比构造单条任务的累计分桶：jobs=1 与 cpu_h/cpu_since 仅归主卡型桶，副卡型桶仅承接各自 gpu_h 与 gpu_since。"""
    cs = ts_since if has_cpu else None
    if gpu_h <= 0.0:
        return [(project, "", 0.0, cpu_h, 1, None, cs)]
    out: list[_TotalsRow] = []
    for idx, (gpu, frac) in enumerate(shares):
        part_gh = gpu_h * frac
        if part_gh <= 0.0:
            continue
        if idx == 0:
            out.append((project, gpu, part_gh, cpu_h, 1, ts_since, cs))
        else:
            out.append((project, gpu, part_gh, 0.0, 0, ts_since, None))
    return out


def measured_gpu_seconds(row: Mapping[str, Any]) -> float | None:
    """新状态和用量行中的累计卡秒。零也是实测值，不能用整卡回填。"""
    use = row.get("use")
    seconds = _as_num(row.get("gpu_s"))
    if seconds is None and isinstance(use, Mapping):
        seconds = _as_num(use.get("gpu_s"))
    return seconds if seconds is not None and seconds >= 0 else None


def usage_row_totals(row: Mapping[str, Any]) -> list[_TotalsRow]:
    """计算单条已完成用量记录的累计分桶列表 [(project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since), ...]（唯一口径，#1128）。

    - 跳过占位保活（is_hold）与 proxy=True 代收记录，返回空列表；
    - 有效时长：若显式提供非负 min（含 0.0），直接取 min / 60.0（0.0 即跳过，不回退未扣挂起的墙钟）；
      仅缺 min 时回退 max(0, (t1 - t0) - sus) / 3600.0；极短任务 min 舍入为零仍保留正卡秒；
    - 卡·时优先取 gpu_s / 3600，旧行回退 cards × 有效小时，无 cards 时若有 ngpu > 0，
      conc > 1 按 ngpu / conc 兜底，否则按 ngpu；
    - CPU 核·时优先取 cpu_s / 3600.0，其次 cores_mean * hours；老历史行缺两者记 0.0 且 cpu_since=None（绝不拿 cores_peak 伪造）；
    - 有卡任务若带多卡型映射 gpu_models 按各型号张数占比拆分 gpu_h，jobs=1 与 cpu_h/cpu_since 仅记入主型号桶；
      单型号按 gpu（或临时主机 accel）归桶，缺失记「未知型号」；纯 CPU 任务 gpu='' 不计入 by_gpu 但计入 cpu_h 与 jobs。
    """
    if not isinstance(row, Mapping) or row.get("proxy"):
        return []
    proj_raw = row.get("p") if row.get("p") is not None else row.get("project")
    project = str(proj_raw).strip() if proj_raw is not None else ""
    if not project:
        return []
    name_raw = row.get("n") if row.get("n") is not None else row.get("name")
    if name_raw is not None and is_hold(str(name_raw)):
        return []
    s_val = _as_num(row.get("s") if row.get("s") is not None else row.get("t0"))
    t_val = _as_num(row.get("t") if row.get("t") is not None else row.get("t1"))
    seconds = measured_gpu_seconds(row)
    min_val = _as_num(row.get("min"))
    if min_val is not None and min_val >= 0.0:
        hours = min_val / 60.0
    elif s_val is not None and t_val is not None:
        sus_val = _as_num(row.get("sus"))
        sus_s = max(0.0, sus_val) if sus_val is not None else 0.0
        hours = max(0.0, (t_val - s_val) - sus_s) / 3600.0
    else:
        hours = 0.0
    if hours <= 0.0 and not seconds:
        return []
    cards_val = _as_num(row.get("cards"))
    if seconds is not None:
        gpu_h = seconds / 3600.0
    elif cards_val is not None and cards_val >= 0.0:
        gpu_h = cards_val * hours
    else:
        ngpu_val = _as_num(row.get("ngpu"))
        gpus_raw = row.get("gpus")
        g_raw = row.get("g")
        gi_raw = row.get("gi")
        if ngpu_val is not None and ngpu_val > 0.0:
            ngpu = ngpu_val
        elif isinstance(gpus_raw, (list, tuple)) and gpus_raw:
            ngpu = float(len(gpus_raw))
        elif isinstance(g_raw, (list, tuple)) and g_raw:
            ngpu = float(len(g_raw))
        elif isinstance(gi_raw, (list, tuple)) and gi_raw:
            ngpu = float(len(gi_raw))
        else:
            ngpu = 0.0
        conc_val = _as_num(row.get("conc"))
        if ngpu > 0.0 and conc_val is not None and conc_val > 1.0:
            eff_cards = ngpu / conc_val
        else:
            eff_cards = ngpu
        gpu_h = eff_cards * hours
    cpu_s_val = _as_num(row.get("cpu_s"))
    cm_val = _as_num(row.get("cores_mean"))
    if cpu_s_val is not None and cpu_s_val >= 0.0:
        cpu_h, has_cpu = cpu_s_val / 3600.0, True
    elif cm_val is not None and cm_val >= 0.0:
        cpu_h, has_cpu = cm_val * hours, True
    else:
        cpu_h, has_cpu = 0.0, False
    ts_since = s_val if (s_val is not None and s_val > 0.0) else (t_val if (t_val is not None and t_val > 0.0) else None)
    raw_gpu = row.get("gpu") or row.get("accel")
    fallback_gpu = raw_gpu.strip() if isinstance(raw_gpu, str) and raw_gpu.strip() else UNKNOWN_GPU_LABEL
    shares = _gpu_model_shares(row.get("gpu_models"), fallback_gpu) if gpu_h > 0.0 else []
    return _make_totals_buckets(project, gpu_h, cpu_h, has_cpu, ts_since, shares)


def _running_gpu_shares(job: Mapping[str, Any], info: Mapping[str, Any], accel: str | None) -> list[tuple[str, float]]:
    """复用 worker.pure.job_gpu_model_counts 按任务所用 GPU（含 excl='host'）计算各卡型占比，与 usage_rec 保持一致。"""
    gpus_info = info.get("gpus")
    raw_gpus = job.get("gpus")
    counts = job_gpu_model_counts(gpus_info if isinstance(gpus_info, list) else (), raw_gpus if isinstance(raw_gpus, list) else (), job.get("excl"))
    gm = gpu_model(info) if info else None
    raw = job.get("gpu") or accel
    fallback = (gm.strip() if isinstance(gm, str) and gm.strip()
                else raw.strip() if isinstance(raw, str) and raw.strip()
                else UNKNOWN_GPU_LABEL)
    return _gpu_model_shares(counts, fallback)


def running_job_totals(
    job: Mapping[str, Any],
    host_info: Mapping[str, Any] | None,
    now: float,
    *,
    accel: str | None = None,
) -> list[_TotalsRow]:
    """计算运行中任务的实时用量增量分桶列表（与 usage_row_totals 同口径，唯一实现，#1128）。"""
    if not isinstance(job, Mapping) or job.get("hold") or job.get("other"):
        return []
    name_raw = job.get("name")
    if name_raw is not None and is_hold(str(name_raw)):
        return []
    proj_raw = job.get("project")
    project = str(proj_raw).strip() if proj_raw is not None else ""
    if not project:
        return []
    t0 = _as_num(job.get("t0"))
    if t0 is None:
        return []
    wall = max(0.0, float(now) - t0)
    use_raw = job.get("use")
    use: Mapping[str, Any] = use_raw if isinstance(use_raw, Mapping) else {}
    sus_val = _as_num(job.get("sus_s") if job.get("sus_s") is not None else use.get("sus_s"))
    sus_s = min(wall, max(0.0, sus_val)) if sus_val is not None else 0.0
    hours = max(0.0, wall - sus_s) / 3600.0
    seconds = measured_gpu_seconds(job)
    if hours <= 0.0 and not seconds:
        return []
    info: Mapping[str, Any] = host_info if isinstance(host_info, Mapping) else {}
    cards_val = _as_num(job.get("cards"))
    if seconds is not None:
        gpu_h = seconds / 3600.0
    elif cards_val is not None and cards_val >= 0.0:
        gpu_h = cards_val * hours
    else:
        gpus_raw = job.get("gpus")
        gpu_n_val = _as_num(job.get("gpu_n"))
        if isinstance(gpus_raw, (list, tuple)):
            ngpu = len(gpus_raw)
        elif gpu_n_val is not None and gpu_n_val > 0.0:
            ngpu = int(gpu_n_val)
        else:
            ngpu = 0
        est_raw = job.get("est")
        est: Mapping[str, Any] = est_raw if isinstance(est_raw, Mapping) else {}
        vram_val = _as_num(est.get("vram") if est.get("vram") is not None else job.get("vram"))
        vram_gib = vram_val if vram_val is not None else 0.0
        gpu_h = host_cards(info, ngpu, vram_gib, job.get("excl")) * hours
    cpu_s_val = _as_num(job.get("cpu_s") if job.get("cpu_s") is not None else use.get("cpu_s"))
    cm_val = _as_num(job.get("cores_mean") if job.get("cores_mean") is not None else use.get("cores_mean"))
    if cpu_s_val is not None and cpu_s_val >= 0.0:
        cpu_h, has_cpu = cpu_s_val / 3600.0, True
    elif cm_val is not None and cm_val >= 0.0:
        cpu_h, has_cpu = cm_val * hours, True
    else:
        cpu_h, has_cpu = 0.0, False
    shares = _running_gpu_shares(job, info, accel) if gpu_h > 0.0 else []
    ts_since = t0 if t0 > 0.0 else None
    return _make_totals_buckets(project, gpu_h, cpu_h, has_cpu, ts_since, shares)


def _min_ts(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a <= b else b


def _add_totals_item(deltas: _TotalsDeltas, item: _TotalsRow | None, *, host: str = "") -> None:
    if item is None:
        return
    project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since = item
    key = (project, str(host or ""), gpu)
    acc = deltas.get(key)
    if acc is None:
        deltas[key] = [gpu_h, cpu_h, jobs, gpu_since, cpu_since]
    else:
        acc[0] += gpu_h
        acc[1] += cpu_h
        acc[2] += jobs
        acc[3] = _min_ts(acc[3], gpu_since)
        acc[4] = _min_ts(acc[4], cpu_since)


def _add_totals_items(deltas: _TotalsDeltas, items: Iterable[_TotalsRow], *, host: str = "") -> None:
    for item in items:
        _add_totals_item(deltas, item, host=host)


def _apply_project_host_totals_deltas(conn: sqlite3.Connection, deltas: _TotalsDeltas, *, sign: int) -> None:
    """独立维护 project_host_totals(project, host, gpu)（仅写入 host != '' 的记录，#1131）。"""
    if not deltas or not _has_table(conn, "project_host_totals"):
        return
    host_items = [((p, h, g), b) for (p, h, g), b in deltas.items() if h]
    if not host_items:
        return
    if sign > 0:
        conn.executemany(
            "INSERT INTO project_host_totals(project, host, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project, host, gpu) DO UPDATE SET "
            "gpu_h = project_host_totals.gpu_h + excluded.gpu_h, "
            "cpu_h = project_host_totals.cpu_h + excluded.cpu_h, "
            "jobs = project_host_totals.jobs + excluded.jobs, "
            "gpu_since = CASE WHEN project_host_totals.gpu_since IS NULL THEN excluded.gpu_since "
            "WHEN excluded.gpu_since IS NULL THEN project_host_totals.gpu_since "
            "ELSE MIN(project_host_totals.gpu_since, excluded.gpu_since) END, "
            "cpu_since = CASE WHEN project_host_totals.cpu_since IS NULL THEN excluded.cpu_since "
            "WHEN excluded.cpu_since IS NULL THEN project_host_totals.cpu_since "
            "ELSE MIN(project_host_totals.cpu_since, excluded.cpu_since) END",
            [(p, h, g, b[0], b[1], b[2], b[3], b[4]) for (p, h, g), b in host_items],
        )
        return
    conn.executemany(
        "UPDATE project_host_totals SET "
        "gpu_h = MAX(0.0, gpu_h - ?), "
        "cpu_h = MAX(0.0, cpu_h - ?), "
        "jobs = MAX(0, jobs - ?) "
        "WHERE project = ? AND host = ? AND gpu = ?",
        [(b[0], b[1], b[2], p, h, g) for (p, h, g), b in host_items],
    )
    conn.executemany(
        "DELETE FROM project_host_totals WHERE project = ? AND host = ? AND gpu = ? "
        "AND jobs <= 0 AND gpu_h <= ? AND cpu_h <= ?",
        [(p, h, g, _TOTALS_EPS, _TOTALS_EPS) for (p, h, g), _ in host_items],
    )


def _apply_project_totals_deltas(conn: sqlite3.Connection, deltas: _TotalsDeltas, *, sign: int) -> None:
    """双写原表 project_totals(project, gpu) 与独立表 project_host_totals(project, host, gpu)（#1128/#1131）。"""
    if not deltas:
        return
    if _has_table(conn, "project_totals"):
        by_pg: dict[tuple[str, str], _TotalsBucket] = {}
        for (p, _, g), b in deltas.items():
            acc = by_pg.get((p, g))
            if acc is None:
                by_pg[(p, g)] = [b[0], b[1], b[2], b[3], b[4]]
            else:
                acc[0] += b[0]
                acc[1] += b[1]
                acc[2] += b[2]
                acc[3] = _min_ts(acc[3], b[3])
                acc[4] = _min_ts(acc[4], b[4])
        if sign > 0:
            conn.executemany(
                "INSERT INTO project_totals(project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project, gpu) DO UPDATE SET "
                "gpu_h = project_totals.gpu_h + excluded.gpu_h, "
                "cpu_h = project_totals.cpu_h + excluded.cpu_h, "
                "jobs = project_totals.jobs + excluded.jobs, "
                "gpu_since = CASE WHEN project_totals.gpu_since IS NULL THEN excluded.gpu_since "
                "WHEN excluded.gpu_since IS NULL THEN project_totals.gpu_since "
                "ELSE MIN(project_totals.gpu_since, excluded.gpu_since) END, "
                "cpu_since = CASE WHEN project_totals.cpu_since IS NULL THEN excluded.cpu_since "
                "WHEN excluded.cpu_since IS NULL THEN project_totals.cpu_since "
                "ELSE MIN(project_totals.cpu_since, excluded.cpu_since) END",
                [(p, g, b[0], b[1], b[2], b[3], b[4]) for (p, g), b in by_pg.items()],
            )
        else:
            conn.executemany(
                "UPDATE project_totals SET "
                "gpu_h = MAX(0.0, gpu_h - ?), "
                "cpu_h = MAX(0.0, cpu_h - ?), "
                "jobs = MAX(0, jobs - ?) "
                "WHERE project = ? AND gpu = ?",
                [(b[0], b[1], b[2], p, g) for (p, g), b in by_pg.items()],
            )
            conn.executemany(
                "DELETE FROM project_totals WHERE project = ? AND gpu = ? "
                "AND jobs <= 0 AND gpu_h <= ? AND cpu_h <= ?",
                [(p, g, _TOTALS_EPS, _TOTALS_EPS) for p, g in by_pg],
            )
    _apply_project_host_totals_deltas(conn, deltas, sign=sign)


def _recalibrate_totals_table_since(
    conn: sqlite3.Connection,
    table: str,
    removed_by_scope: Mapping[tuple[str, str | None], dict[str, tuple[float | None, float | None]]],
) -> None:
    """按指定表维度（project_totals 按 (project, None)；project_host_totals 按 (project, host)）重校准 gpu_since / cpu_since。"""
    has_settled = _has_usage_settled(conn)
    for (project, scope_host), rem_map in removed_by_scope.items():
        targets: dict[str, tuple[float, float, int, float | None, float | None, bool, bool]] = {}
        for gpu, (rem_gs, rem_cs) in rem_map.items():
            if scope_host is None:
                row = conn.execute(
                    f"SELECT gpu_h, cpu_h, jobs, gpu_since, cpu_since FROM {table} WHERE project = ? AND gpu = ?",
                    (project, gpu),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT gpu_h, cpu_h, jobs, gpu_since, cpu_since FROM {table} WHERE project = ? AND host = ? AND gpu = ?",
                    (project, scope_host, gpu),
                ).fetchone()
            if row is None:
                continue
            cur_gh, cur_ch, cur_jobs = float(row[0] or 0.0), float(row[1] or 0.0), int(row[2] or 0)
            cur_gs = float(row[3]) if row[3] is not None else None
            cur_cs = float(row[4]) if row[4] is not None else None
            need_gs = (cur_gs is not None and rem_gs is not None and rem_gs <= cur_gs + 1e-6) or (cur_gh <= _TOTALS_EPS and cur_gs is not None)
            need_cs = (cur_cs is not None and rem_cs is not None and rem_cs <= cur_cs + 1e-6) or (cur_ch <= _TOTALS_EPS and cur_cs is not None)
            if need_gs or need_cs:
                targets[gpu] = (cur_gh, cur_ch, cur_jobs, cur_gs, cur_cs, need_gs, need_cs)
        if not targets:
            continue
        if scope_host is None:
            sql = "SELECT payload FROM usage WHERE p = ? AND settled = 1" if has_settled else "SELECT payload FROM usage WHERE p = ?"
            q_params: tuple[Any, ...] = (project,)
        else:
            sql = "SELECT payload FROM usage WHERE p = ? AND host = ? AND settled = 1" if has_settled else "SELECT payload FROM usage WHERE p = ? AND host = ?"
            q_params = (project, scope_host)
        live_jobs: dict[str, int] = {}
        live_gh: dict[str, float] = {}
        live_ch: dict[str, float] = {}
        found_gs: dict[str, float | None] = {}
        found_cs: dict[str, float | None] = {}
        for (raw,) in conn.execute(sql, q_params).fetchall():
            try:
                u = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(u, dict):
                continue
            for item in usage_row_totals(u):
                g = item[1]
                if g not in targets:
                    continue
                live_jobs[g] = live_jobs.get(g, 0) + item[4]
                live_gh[g] = live_gh.get(g, 0.0) + item[2]
                live_ch[g] = live_ch.get(g, 0.0) + item[3]
                if item[5] is not None:
                    found_gs[g] = _min_ts(found_gs.get(g), item[5])
                if item[6] is not None:
                    found_cs[g] = _min_ts(found_cs.get(g), item[6])
        for gpu, (cur_gh, cur_ch, cur_jobs, cur_gs, cur_cs, need_gs, need_cs) in targets.items():
            # 副卡型桶 jobs=0 但 gpu_h>0：同时核对 live_jobs、live_gh 与 live_ch，使用 _TOTALS_EPS 防止误判微量副桶
            all_live = (
                live_jobs.get(gpu, 0) >= cur_jobs
                and live_gh.get(gpu, 0.0) >= cur_gh - _TOTALS_EPS
                and live_ch.get(gpu, 0.0) >= cur_ch - _TOTALS_EPS
            )
            new_gs = cur_gs
            if need_gs:
                if cur_gh <= _TOTALS_EPS:
                    new_gs = None
                elif all_live:
                    new_gs = found_gs.get(gpu)
                else:
                    new_gs = cur_gs if cur_gs is not None else found_gs.get(gpu)
            new_cs = cur_cs
            if need_cs:
                if cur_ch <= _TOTALS_EPS:
                    new_cs = None
                elif all_live:
                    new_cs = found_cs.get(gpu)
                else:
                    new_cs = cur_cs if cur_cs is not None else found_cs.get(gpu)
            if scope_host is None:
                conn.execute(
                    f"UPDATE {table} SET gpu_since = ?, cpu_since = ? WHERE project = ? AND gpu = ?",
                    (new_gs, new_cs, project, gpu),
                )
            else:
                conn.execute(
                    f"UPDATE {table} SET gpu_since = ?, cpu_since = ? WHERE project = ? AND host = ? AND gpu = ?",
                    (new_gs, new_cs, project, scope_host, gpu),
                )


def _recalibrate_project_totals_since(conn: sqlite3.Connection, removed: _TotalsDeltas) -> None:
    """删除/替换行命中当前最早起点或把 cpu_h 扣零后，同步重校准 project_totals 与 project_host_totals（#1128/#1131）。"""
    if not removed:
        return
    if _has_table(conn, "project_totals"):
        by_proj: dict[tuple[str, str | None], dict[str, tuple[float | None, float | None]]] = {}
        for (project, _host, gpu), b in removed.items():
            pm = by_proj.setdefault((project, None), {})
            prev = pm.get(gpu)
            pm[gpu] = (_min_ts(prev[0], b[3]), _min_ts(prev[1], b[4])) if prev else (b[3], b[4])
        _recalibrate_totals_table_since(conn, "project_totals", by_proj)
    if _has_table(conn, "project_host_totals"):
        by_ph: dict[tuple[str, str | None], dict[str, tuple[float | None, float | None]]] = {}
        for (project, host, gpu), b in removed.items():
            if not host:
                continue
            pm = by_ph.setdefault((project, host), {})
            prev = pm.get(gpu)
            pm[gpu] = (_min_ts(prev[0], b[3]), _min_ts(prev[1], b[4])) if prev else (b[3], b[4])
        if by_ph:
            _recalibrate_totals_table_since(conn, "project_host_totals", by_ph)


def _migrate_project_host_totals_v4_in_tx(conn: sqlite3.Connection) -> None:
    """v3 → v4 原子幂等迁移：绝不修改旧表 project_totals，仅按 usage WHERE settled = 1 AND host != '' 填充独立表 project_host_totals（#1131）。"""
    if not _has_table(conn, "project_host_totals"):
        return
    if conn.execute("SELECT 1 FROM project_host_totals LIMIT 1").fetchone() is not None:
        return
    sel_sql = (
        "SELECT host, payload FROM usage WHERE settled = 1 AND host != ''"
        if _has_usage_settled(conn)
        else "SELECT host, payload FROM usage WHERE host != ''"
    )
    deltas: _TotalsDeltas = {}
    for hid, raw in conn.execute(sel_sql).fetchall():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            _add_totals_items(deltas, usage_row_totals(row), host=str(hid or ""))
    if deltas:
        _apply_project_host_totals_deltas(conn, deltas, sign=1)


def _get_pruned_t(conn: sqlite3.Connection, hid: str) -> float | None:
    row = conn.execute("SELECT val FROM store_meta WHERE key = ?", (f"usage_pruned_t:{hid}",)).fetchone()
    if not row:
        return None
    try:
        v = float(row[0])
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _load_pruned_map(conn: sqlite3.Connection) -> dict[str, float]:
    out: dict[str, float] = {}
    prefix = "usage_pruned_t:"
    for k, v in conn.execute("SELECT key, val FROM store_meta WHERE key LIKE 'usage_pruned_t:%'").fetchall():
        if isinstance(k, str) and k.startswith(prefix):
            try:
                fv = float(v)
                if math.isfinite(fv):
                    out[k[len(prefix):]] = fv
            except ValueError:
                continue
    return out


def _advance_pruned_t(conn: sqlite3.Connection, hid: str, cutoff: float) -> None:
    """单调推进主机 usage 裁剪水位，防止系统时钟回拨后老记录被重新结算进 project_totals。"""
    if not math.isfinite(cutoff) or cutoff <= 0.0:
        return
    old = _get_pruned_t(conn, hid)
    new_v = cutoff if old is None else max(old, cutoff)
    conn.execute(
        "INSERT INTO store_meta(key, val) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
        (f"usage_pruned_t:{hid}", repr(float(new_v))),
    )


def _settle_pending_usage_in_tx(conn: sqlite3.Connection) -> int:
    """将 usage 表中尚未结算（settled = 0）的行在事务内统一结算进 project_totals：
    正常结算置 settled = 1，早于主机裁剪水位的跳过并置 settled = 2（删除时不反向扣减）。
    v2→v3 首次迁移与旧版代码回退写入再升回 v3 共用同一幂等路径，绝不漏算也不双算。"""
    if not _has_table(conn, "project_totals") or not _has_usage_settled(conn):
        return 0
    rows = conn.execute("SELECT id, host, t, payload FROM usage WHERE settled = 0").fetchall()
    if not rows:
        return 0
    pruned_map = _load_pruned_map(conn)
    deltas: _TotalsDeltas = {}
    mark_settled: list[int] = []
    mark_skipped: list[int] = []
    for rid, hid, t_val, raw in rows:
        pt = pruned_map.get(str(hid))
        if pt is not None and float(t_val) < pt:
            mark_skipped.append(int(rid))
            continue
        mark_settled.append(int(rid))
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            _add_totals_items(deltas, usage_row_totals(row), host=str(hid or ""))
    if deltas:
        _apply_project_totals_deltas(conn, deltas, sign=1)
    for status, ids in ((1, mark_settled), (2, mark_skipped)):
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            qs = ",".join("?" for _ in part)
            conn.execute(f"UPDATE usage SET settled = ? WHERE id IN ({qs})", [status, *part])
    return len(mark_settled) + len(mark_skipped)


INFLIGHT_GRAB_STATES = frozenset({"submitting", "running", "handoff", "needs_reconcile"})


def launch_reserved(card):
    """启动结果未明的冻结卡仍占用原任务和队列名额。"""
    return card.get("state") == "launching" or (card.get("state") == "reconcile_hold" and card.get("pending_job") is not None)


def launching_job_ids(grab: Mapping[str, Any]) -> set[int]:
    """返回当前所有处于 launching 启动中热卡预占的 job_id 集合。"""
    out: set[int] = set()
    for card in (grab.get("warm_cards") or {}).values():
        if isinstance(card, Mapping) and launch_reserved(card):
            pj = card.get("pending_job")
            if isinstance(pj, Mapping) and isinstance(pj.get("job_id"), int):
                out.add(int(pj["job_id"]))
            elif isinstance(card.get("job_id"), int):
                out.add(int(card["job_id"]))
    return out


def reserved_colab_job_ids(grab: Mapping[str, Any]) -> set[int]:
    reserved = launching_job_ids(grab)
    reserved.update(t["job_id"] for t in grab.get("tasks", ()) if t.get("status") in INFLIGHT_GRAB_STATES and t.get("job_id"))
    return reserved


def colab_public_root(conn, pid):
    if _has_table(conn, "colab_public_roots"):
        row = conn.execute("SELECT binding FROM colab_public_roots WHERE pool_id=?", (pid,)).fetchone()
        if row:
            return json.loads(row[0])


def colab_job_hints(job: JsonRow) -> JsonRow:
    """从 worker 解析结果提取入库字段。旧行不合法时保留阻塞原因，避免整库升级失败。"""
    from .worker import pure as WP
    cmd = job["cmd"]
    tail = cmd[len(WP.job_body(cmd)):]
    if not tail:
        # Colab 只认真实尾注释，命令参数不参与选卡。
        job = WP.normalize_hold(job["name"], WP.job_hints(""))
    for value in re.findall(r"(?<![\w-])vram=([^\s,;]*)", tail):
        if not re.fullmatch(r"\d+(?:\.\d+)?(?:G|GiB)?", value, re.I):
            return {"invalid_resources": "vram 须为非负数，可带 G 或 GiB", "ngpu": 1}
    if re.search(r"(?<![\w-])gpu=[^\s;]*?(?:\s+,|,\s+)(?!\s*[\w-]+=)", tail):
        return {"invalid_resources": "gpu 候选机型之间不能有空格", "ngpu": 1}
    if job.get("gang"):
        return {"invalid_resources": "Colab 池队列不支持成组起跑（gang=）", "ngpu": 1}
    hints = {
        k: job.get(k) for k in (
            "ngpu", "vram", "ram", "tag", "excl", "share_gpu",
            "est_min", "cpus", "io", "gpu", "high_mem", "timeout_min", "max_cu", "needs", "deps", "deps_any",
        ) if job.get(k) is not None
    }
    if job.get("gpu_conflict"):
        return {"invalid_resources": "gpu= 重复或与卡数冲突", "ngpu": 1}
    return hints


def update_colab_hints(conn: sqlite3.Connection, job_id: int, hints: JsonRow) -> None:
    conn.execute("UPDATE colab_jobs SET hints_json=?, gpu_n=?, est_min=? WHERE job_id=?",
                 (_json_dumps(hints), hints["ngpu"], hints.get("est_min"), job_id))


def _migrate_colab_hints_v7(conn: sqlite3.Connection) -> None:
    """旧队列没有默认机型，仅重算无预约、无在途申请的排队行，保留同步参数。"""
    from .worker.queue import job_of, parse_jobs
    pools = conn.execute("SELECT pool_id,provider_state FROM colab_pools WHERE pool_id IN "
                         "(SELECT pool_id FROM colab_jobs WHERE status='queued')").fetchall()
    for pid, state in pools:
        grab = json.loads(state or "{}").get("grab") or {}
        reserved = reserved_colab_job_ids(grab)
        rows = conn.execute("SELECT job_id,line,hints_json FROM colab_jobs WHERE pool_id=? AND status='queued'", (pid,)).fetchall()
        for jid, line, raw in rows:
            if jid in reserved:
                continue
            parsed = parse_jobs(line)
            if len(parsed) != 1:
                continue
            hints = colab_job_hints(job_of(*parsed[0]))
            old = json.loads(raw or "{}")
            hints.update({k: old[k] for k in ("drive", "pull") if k in old})
            update_colab_hints(conn, jid, hints)


def _ensure_attempt_indexes(conn: sqlite3.Connection) -> None:
    if _has_table(conn, "colab_attempts"):
        conn.execute(_ACTIVE_VM_INDEX)
        for stmt in _CU_INDEXES:
            conn.execute(stmt)


def _upgrade_schema(conn: sqlite3.Connection) -> bool:
    """持 BEGIN IMMEDIATE 后再认版本。返回能否缓存初始化成功，备用的 v1 库接管后还要重试。"""
    from . import lease

    read_version = "SELECT val FROM store_meta WHERE key='schema_version'"
    try:
        row = conn.execute(read_version).fetchone()
    except sqlite3.OperationalError:
        if _has_table(conn, "store_meta"):
            raise
        row = None
    version = int(row[0]) if row else 0
    if version >= SCHEMA_VERSION:
        # 存量 v5 库幂等补建 colab_cu_ledger(attempt_id) 索引（P2-D），不破坏旧 schema 兼容性
        if lease.primary() and _has_table(conn, "colab_cu_ledger"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_colab_cu_ledger_attempt ON colab_cu_ledger(attempt_id)")
        if lease.primary():
            _ensure_attempt_indexes(conn)
        return True

    # lease.set_marker / decide 在转备后仍要写本机审计。空目录仅建审计所需的 v1 基线，既有库不升级。
    target = SCHEMA_VERSION if lease.primary() else 1
    if version >= target:
        return False
    for step in range(version + 1, target + 1):
        for stmt in _SCHEMA_STEPS[step]:
            conn.execute(stmt)
    if version < 7 <= target:
        if not has_queue_gpu(conn):
            conn.execute("ALTER TABLE colab_queues ADD COLUMN default_gpu TEXT")
        _migrate_colab_hints_v7(conn)
    if version < 11 <= target and _has_table(conn, "account_google") and not has_account_drive_auth(conn):
        conn.execute("ALTER TABLE account_google ADD COLUMN drive_auth_at REAL")
    if target >= 5:
        _ensure_attempt_indexes(conn)
    if version < 3 <= target:
        if not _has_usage_settled(conn):
            conn.execute("ALTER TABLE usage ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_unsettled ON usage(id) WHERE settled = 0")
    if version < 4 <= target:
        _migrate_project_host_totals_v4_in_tx(conn)
    if version < 4 <= target or version < 3 <= target:
        _settle_pending_usage_in_tx(conn)
    if version == 0:
        conn.executemany("INSERT OR IGNORE INTO store_meta(key, val) VALUES (?, '0')",
                         [(f"gen_{tb}",) for tb in _TABLES])
        conn.execute("INSERT OR IGNORE INTO store_meta(key, val) VALUES ('db_id', ?)", (uuid.uuid4().hex,))
    if not row:
        conn.execute("INSERT OR IGNORE INTO store_meta(key, val) VALUES ('schema_version', ?)", (str(target),))
    else:
        conn.execute("UPDATE store_meta SET val=? WHERE key='schema_version' AND CAST(val AS INT) < ?",
                     (str(target), target))
    if conn.execute(read_version).fetchone() != (str(target),):
        raise RuntimeError(f"SQLite 版本未推进到 {target}，回滚本次迁移")
    return target == SCHEMA_VERSION


def _is_initialized(path: Path) -> bool:
    key = str(path)
    with _LOCKS_GUARD:
        ino = _INITIALIZED.get(key)
    if ino is None:
        return False
    try:
        st = os.stat(path)
    except OSError:
        with _LOCKS_GUARD:
            _INITIALIZED.pop(key, None)
        return False
    return st.st_ino == ino and st.st_size > 0


@contextlib.contextmanager
def _immediate(conn: sqlite3.Connection, *, pool: _Pool | None = None) -> Iterator[sqlite3.Connection]:
    """迁移与普通写入共用。BEGIN 失败不能回滚调用方事务，磁盘满时 SQLite 可能已自行回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if pool is not None:
            # hostlog 在释放 SQLite 写锁前更新备忘，提交失败时须在放开按库写锁前撤销。
            pool.recent.clear()
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            dirty = conn.in_transaction
        except sqlite3.Error:
            dirty = True
        if dirty and pool is not None:
            pool.writer = None
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        raise


def _enable_wal(conn: sqlite3.Connection) -> None:
    """两个进程同时从 DELETE 切到 WAL 时，SQLite 升锁可能跳过 busy_timeout 直接报忙。"""
    deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))


def _ensure_db(path: Path) -> None:
    _require_sqlite_version()
    if _is_initialized(path):
        return
    with _db_lock(path):
        if _is_initialized(path):
            return
        _create_private_file(path)
        with contextlib.closing(_open_conn(path)) as conn:
            _enable_wal(conn)
            with _immediate(conn):
                ready = _upgrade_schema(conn)
        if not ready:
            return
        _chmod_private(path)
        try:
            ino = os.stat(path).st_ino
        except OSError:
            return
        with _LOCKS_GUARD:
            key = str(path)
            _INITIALIZED[key] = ino
            _INITIALIZED.move_to_end(key)
            while len(_INITIALIZED) > _INIT_CACHE_MAX:
                _INITIALIZED.popitem(last=False)


class _Pool:
    """一个库文件（按 (st_dev, st_ino) 认）的常驻连接（#639）：writer 只在持 _db_lock(path) 时使用；idle 是空闲只读连接。
    closed 之后借出去的只读连接还回来时直接关掉。"""
    __slots__ = ("path", "ino", "writer", "idle", "closed", "recent", "readable")

    def __init__(self, path: Path, ino: tuple[int, int]) -> None:
        self.path = path
        self.ino = ino
        self.writer: sqlite3.Connection | None = None
        self.idle: list[sqlite3.Connection] = []
        self.closed = False
        self.readable = False  # 只缓存读侧已见到的原表，不能据此跳过写侧升级
        # (表, 主机) -> (保留期界, {预键: [上一批已落库的行的拷贝]})：keep_hostlog / keep_usage 跳过上一批已写过的行，见 _recent_split
        self.recent: dict[tuple[str, str], tuple[float, _Recent]] = {}


_POOLS: dict[str, _Pool] = {}


def _retire(pool: _Pool) -> None:
    """关掉一个连接池：空闲只读连接马上关；写连接没在用（拿得到按库写锁）就马上关，正在写的等这次事务做完由 _write_tx 关；
    借出去的只读连接还回来时关。不等别的线程的写锁：两个线程各持一个库的写锁又互相关对方的池时不会卡死。"""
    with _LOCKS_GUARD:
        pool.closed = True
        idle, pool.idle = pool.idle, []
    for c in idle:
        c.close()
    lk = _db_lock(pool.path)
    if lk.acquire(blocking=False):
        try:
            if pool.writer is not None:
                pool.writer.close()
                pool.writer = None
        finally:
            lk.release()


def _pool(path: Path) -> _Pool:
    """当前库的连接池；库文件换了（恢复、删库重建）或换了状态目录，旧的池整个关掉，连接池只留这一个库的。"""
    st = os.stat(path)
    ino = (st.st_dev, st.st_ino)
    key = str(path)
    with _LOCKS_GUARD:
        p = _POOLS.get(key)
        if p is not None and p.ino == ino:
            return p
        stale = list(_POOLS.values())
        _POOLS.clear()
        p = _POOLS[key] = _Pool(path, ino)
    for old in stale:
        _retire(old)
    return p


@contextlib.contextmanager
def _write_tx(path: Path, *, conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    """受管事务已先取按库写锁，由外层统一回滚。外部连接可能已持 SQLite 写锁，
    只能用保存点撤销本批，不能反向申请按库写锁或初始化连接池。"""
    if conn is not None:
        if not conn.in_transaction:
            raise ValueError("外部连接须先开启写事务")
        if _managed(conn):
            yield conn
            return
        conn.execute("SAVEPOINT labmon_batch")
        try:
            yield conn
            conn.execute("RELEASE labmon_batch")
        except BaseException:
            if conn.in_transaction:  # SQLite 可能已因磁盘满或触发器撤销整个事务
                conn.execute("ROLLBACK TO labmon_batch")
                conn.execute("RELEASE labmon_batch")
            raise
        return
    _ensure_db(path)
    with _db_lock(path):
        pool = _pool(path)
        if pool.writer is None:
            pool.writer = _open_conn(path, readonly=False)
        conn = pool.writer
        try:
            with _immediate(conn, pool=pool):
                yield conn
        finally:
            if pool.closed:                    # 事务途中池被关了（换库、close_all）：写连接用完就关
                conn.close()
                pool.writer = None


@contextlib.contextmanager
def _read_conn(path: Path) -> Iterator[sqlite3.Connection]:
    pool = _pool(path)
    with _LOCKS_GUARD:
        conn = pool.idle.pop() if pool.idle else None
    if conn is None:
        conn = _open_conn(path, readonly=True)
    try:
        yield conn
    finally:
        with _LOCKS_GUARD:
            keep = not pool.closed and len(pool.idle) < _READERS_IDLE
            if keep:
                pool.idle.append(conn)
        if not keep:
            conn.close()


def _readable_db(path: Path) -> bool:
    """首次建库提交前已有空文件，读方沿用无库语义，不抢写锁。只读检查不填写初始化缓存。"""
    try:
        pool = _pool(path)
    except FileNotFoundError:
        return False
    if not pool.readable:
        with _read_conn(path) as conn:
            pool.readable = _has_table(conn, "store_meta")
    return pool.readable


def _bump_gen(conn: sqlite3.Connection, table: str) -> None:
    key = f"gen_{table}"
    conn.execute(
        "INSERT INTO store_meta(key, val) VALUES (?, '1') "
        "ON CONFLICT(key) DO UPDATE SET val = CAST(CAST(val AS INTEGER) + 1 AS TEXT)",
        (key,),
    )


def _get_gens(conn: sqlite3.Connection, tables: tuple[str, ...]) -> tuple[int, ...]:
    keys = [f"gen_{t}" for t in tables]
    qs = ",".join("?" for _ in keys)
    rows = dict(conn.execute(f"SELECT key, val FROM store_meta WHERE key IN ({qs})", keys).fetchall())
    out = []
    for k in keys:
        try:
            out.append(int(rows.get(k, "0")))
        except ValueError:
            out.append(0)
    return tuple(out)


# ==============================================================================
# 可删（#511 一次性历史 JSONL 自动无损导入，2026-12-03 引入；确认全部生产节点已迁完并过冷备保留期 2027-01-15 后可删）
# ==============================================================================

def _rename_migrated(path: Path) -> None:
    """事务 COMMIT 成功后将旧 JSONL 原地改名为 *.migrated（保留回退副本，若已存在则附时间戳防覆盖首份备份）。"""
    dst = path.with_name(path.name + MIGRATED_SUFFIX)
    if dst.exists():
        dst = path.with_name(f"{path.name}{MIGRATED_SUFFIX}.{int(time.time())}")
    try:
        os.replace(path, dst)
    except OSError:
        pass


def _legacy_dir_has_jsonl(d: Path) -> list[Path]:
    """快速探测目录内是否存在未迁移的 *.jsonl；无待迁文件时按目录 file_sig 缓存跳过 scandir。"""
    sig = file_sig(d)
    if sig is None:
        return []
    key = str(d)
    with _LOCKS_GUARD:
        if _CLEAN_LEGACY_DIRS.get(key) == sig:
            return []
    try:
        files = sorted(p for p in d.glob("*.jsonl") if p.is_file())
    except OSError:
        return []
    if not files:
        with _LOCKS_GUARD:
            _CLEAN_LEGACY_DIRS[key] = sig
            _CLEAN_LEGACY_DIRS.move_to_end(key)
            while len(_CLEAN_LEGACY_DIRS) > _CLEAN_DIR_CACHE_MAX:
                _CLEAN_LEGACY_DIRS.popitem(last=False)
    return files


def _mark_clean_dir(d: Path) -> None:
    sig = file_sig(d)
    key = str(d)
    with _LOCKS_GUARD:
        if sig is None:
            _CLEAN_LEGACY_DIRS.pop(key, None)
        else:
            _CLEAN_LEGACY_DIRS[key] = sig
            _CLEAN_LEGACY_DIRS.move_to_end(key)
            while len(_CLEAN_LEGACY_DIRS) > _CLEAN_DIR_CACHE_MAX:
                _CLEAN_LEGACY_DIRS.popitem(last=False)


def _already_migrated_sig(conn: sqlite3.Connection, meta_key: str, sig: tuple[int, int, int]) -> bool:
    row = conn.execute("SELECT val FROM store_meta WHERE key = ?", (meta_key,)).fetchone()
    if not row:
        return False
    try:
        info = json.loads(row[0])
        return isinstance(info, dict) and info.get("sig") == list(sig)
    except ValueError:
        return False


def _save_migrated_meta(conn: sqlite3.Connection, meta_key: str, sig: tuple[int, int, int], count: int) -> None:
    conn.execute(
        "INSERT INTO store_meta(key, val) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
        (meta_key, _json_dumps({"t": round(time.time()), "rows": count, "sig": list(sig)})),
    )


def _insert_event_row(conn: sqlite3.Connection, ev: JsonRow, *, bump_scopes: bool = True) -> None:
    t_val = _num_ts(ev.get("t"))
    kind = str(ev.get("kind") or "")
    eh = ev.get("host")
    host = str(eh) if eh is not None and eh != "" else None
    ehs = ev.get("hosts")
    host_list = [str(x) for x in ehs if x is not None and x != ""] if isinstance(ehs, list) else []
    has_hosts = 1 if host_list else 0
    proj = ev.get("project")
    project = str(proj) if proj is not None and proj != "" else None
    tgt = ev.get("target")
    target = str(tgt) if tgt is not None and tgt != "" else None
    w = ev.get("who")
    who = str(w) if w is not None and w != "" else None
    rid = ev.get("report_id")
    report_id = str(rid) if rid is not None and rid != "" else None
    tu = ev.get("to") if kind in ("notify", "session_notify") else None
    to_user = str(tu).lower() if tu is not None and tu != "" else None
    payload = _json_dumps(ev)
    cur = conn.execute(
        "INSERT INTO events(t, kind, host, has_hosts, project, target, who, report_id, to_user, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (t_val, kind, host, has_hosts, project, target, who, report_id, to_user, payload),
    )
    eid = cur.lastrowid
    all_hosts = set(host_list)
    if host is not None:
        all_hosts.add(host)
    if all_hosts:
        conn.executemany(
            "INSERT OR IGNORE INTO event_hosts(host, t, event_id) VALUES (?, ?, ?)",
            [(h, t_val, eid) for h in all_hosts],
        )
    if bump_scopes:
        for h in sorted(all_hosts):
            _bump_gen(conn, f"events_h:{h}")
        if not all_hosts:
            for pid in {project, target if kind == "override" else None} - {None}:
                _bump_gen(conn, f"events_p:{pid}")


def _hostlog_params(hid: str, ev: JsonRow) -> tuple[str, float, str, str | None, str | None, str | None, str, str]:
    canon = _json_dumps(ev, sort_keys=True)
    dedup = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    t_val = _num_ts(ev.get("t"))
    kind = str(ev.get("kind") or "")
    proj = ev.get("project")
    project = str(proj) if proj is not None and proj != "" else None
    tgt = ev.get("target")
    target = str(tgt) if tgt is not None and tgt != "" else None
    w = ev.get("who")
    who = str(w) if w is not None and w != "" else None
    return (hid, t_val, kind, project, target, who, dedup, canon)


_HOSTLOG_INSERT = ("INSERT OR IGNORE INTO hostlog(host, t, kind, project, target, who, dedup, payload) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?)")              # 参数由 _hostlog_params 生成
_USAGE_INSERT = ("INSERT OR IGNORE INTO usage(host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")   # 参数由 _usage_params 生成
_USAGE_INSERT_SETTLED = ("INSERT OR IGNORE INTO usage(host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload, settled) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")   # v3 写入三态 settled（1=已结算，2=早于裁剪水位已跳过，#1128）
_HISTORY_INSERT = "INSERT INTO history(project, host, t, ok, payload) VALUES (?, ?, ?, ?, ?)"   # 参数由 _history_params 生成


def _history_params(project: str, row: JsonRow) -> tuple[str, str, float, int, str]:
    """history 表一行的参数（唯一实现：迁移、追加与压实替换共用）。"""
    return (project, "" if row.get("host") is None else str(row.get("host")), _num_ts(row.get("t")), 1 if row.get("ok") else 0, _json_dumps(row))


def _usage_params(hid: str, row: JsonRow) -> tuple[str, float, float, str, str, str, str, str, float | None, float | None, int, str, str, str] | None:
    s_raw = row.get("s") if row.get("s") is not None else row.get("t0")
    t_raw = row.get("t") if row.get("t") is not None else row.get("t1")
    if isinstance(s_raw, bool) or isinstance(t_raw, bool):
        return None
    if not isinstance(s_raw, (int, float)) or not isinstance(t_raw, (int, float)):
        return None
    if not (math.isfinite(float(s_raw)) and math.isfinite(float(t_raw))):
        return None
    n_raw = row.get("n") if row.get("n") is not None else row.get("name")
    n_val = "" if n_raw is None else str(n_raw)
    p_raw = row.get("p") if row.get("p") is not None else row.get("project")
    p_val = "" if p_raw is None else str(p_raw)
    root_raw = row.get("root")
    root_val = "" if root_raw is None else str(root_raw)
    queue_raw = row.get("queue")
    queue_val = "" if queue_raw is None else str(queue_raw)
    st_val = "" if row.get("st") is None else str(row.get("st"))
    w_raw = row.get("wait")
    wait_val = float(w_raw) if isinstance(w_raw, (int, float)) and not isinstance(w_raw, bool) else None
    u_raw = row.get("u")
    u_val = float(u_raw) if isinstance(u_raw, (int, float)) and not isinstance(u_raw, bool) else None
    ngpu_raw = row.get("ngpu")
    if isinstance(ngpu_raw, int) and not isinstance(ngpu_raw, bool) and ngpu_raw >= 0:
        ngpu_val = ngpu_raw
    else:
        g_raw = row.get("g")
        ngpu_val = len(g_raw) if isinstance(g_raw, list) else 0
    accel_val = str(row.get("accel") or "").strip()
    tinst_val = str(row.get("timeout_inst") or "")
    payload = _json_dumps(row)
    return (
        hid, float(s_raw), float(t_raw), n_val, p_val, root_val, queue_val,
        st_val, wait_val, u_val, ngpu_val, accel_val, tinst_val, payload,
    )


_NO_IMPORT = ContextVar("no_import", default=False)


@contextlib.contextmanager
def without_imports() -> Iterator[None]:
    """诊断复用页面投影时只看已落库数据，不迁移旧文件，不影响并发采集。"""
    token = _NO_IMPORT.set(True)
    try:
        yield
    finally:
        _NO_IMPORT.reset(token)


def _can_auto_import() -> bool:
    """发现旧文件才检查。备用或只读目录延后导入，显式冷备仍须保证历史全部进包。"""
    from . import lease
    path = db_path()
    return (not _NO_IMPORT.get() and lease.primary() and (not path.parent.exists() or os.access(path.parent, os.W_OK))
            and (not path.exists() or os.access(path, os.W_OK)))


def migrate_events(*, explicit: bool = False) -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/events.jsonl。"""
    ev_path = state_dir() / "events.jsonl"
    sig = file_sig(ev_path)
    if sig is None or (not explicit and not _can_auto_import()):
        return 0
    path = db_path()
    meta_key = "migrated:overview/events.jsonl"
    imported = 0
    with _write_tx(path) as conn:
        sig = file_sig(ev_path)
        if sig is None:
            return 0
        if not _already_migrated_sig(conn, meta_key, sig):
            for row in iter_rows(ev_path):
                if not isinstance(row, dict):
                    continue
                _insert_event_row(conn, row, bump_scopes=False)
                imported += 1
            _save_migrated_meta(conn, meta_key, sig, imported)
            _bump_gen(conn, "events")
            _bump_gen(conn, "events_del")
    _rename_migrated(ev_path)
    return imported


def migrate_hostlogs(*, explicit: bool = False) -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/hostlog/*.jsonl。"""
    hl_dir = state_dir() / "hostlog"
    files = _legacy_dir_has_jsonl(hl_dir)
    if not files or (not explicit and not _can_auto_import()):
        return 0
    path = db_path()
    total = 0
    done_files: list[Path] = []
    with _write_tx(path) as conn:
        for f in files:
            sig = file_sig(f)
            if sig is None:
                continue
            hid = f.stem
            meta_key = f"migrated:overview/hostlog/{f.name}"
            if not _already_migrated_sig(conn, meta_key, sig):
                batch: list[tuple] = []
                cnt = 0
                for row in iter_rows(f):
                    if not isinstance(row, dict):
                        continue
                    batch.append(_hostlog_params(hid, row))
                    if len(batch) >= _MIGRATE_BATCH:
                        before_c = conn.total_changes
                        conn.executemany(
                            _HOSTLOG_INSERT,
                            batch,
                        )
                        cnt += conn.total_changes - before_c
                        batch.clear()
                if batch:
                    before_c = conn.total_changes
                    conn.executemany(
                        _HOSTLOG_INSERT,
                        batch,
                    )
                    cnt += conn.total_changes - before_c
                _save_migrated_meta(conn, meta_key, sig, cnt)
                if cnt > 0:
                    _bump_gen(conn, f"hostlog:{hid}")
                total += cnt
            done_files.append(f)
        if done_files:
            _bump_gen(conn, "hostlog")
            if total:
                _bump_gen(conn, "hostlog_del")
    for f in done_files:
        _rename_migrated(f)
    _mark_clean_dir(hl_dir)
    return total


def migrate_usage(*, explicit: bool = False) -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/usage/*.jsonl。"""
    us_dir = state_dir() / "usage"
    files = _legacy_dir_has_jsonl(us_dir)
    if not files or (not explicit and not _can_auto_import()):
        return 0
    path = db_path()
    total = 0
    done_files: list[Path] = []
    with _write_tx(path) as conn:
        _settle_pending_usage_in_tx(conn)
        for f in files:
            sig = file_sig(f)
            if sig is None:
                continue
            hid = f.stem
            meta_key = f"migrated:overview/usage/{f.name}"
            if not _already_migrated_sig(conn, meta_key, sig):
                pruned_t = _get_pruned_t(conn, hid)
                batch: list[tuple[tuple, JsonRow]] = []
                cnt = 0
                for row in iter_rows(f):
                    if not isinstance(row, dict):
                        continue
                    params = _usage_params(hid, row)
                    if params is None:
                        continue
                    batch.append((params, row))
                    if len(batch) >= _MIGRATE_BATCH:
                        cnt += sum(_insert_usage_rows_in_tx(conn, batch, pruned_t=pruned_t))
                        batch.clear()
                if batch:
                    cnt += sum(_insert_usage_rows_in_tx(conn, batch, pruned_t=pruned_t))
                _save_migrated_meta(conn, meta_key, sig, cnt)
                if cnt > 0:
                    _bump_gen(conn, f"usage:{hid}")
                total += cnt
            done_files.append(f)
        if done_files:
            _bump_gen(conn, "usage")
    for f in done_files:
        _rename_migrated(f)
    _mark_clean_dir(us_dir)
    return total


def migrate_history(project: str, *, legacy_path: Path | None = None, drop_host: str | None = None, explicit: bool = False) -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧项目 .labmon/history.jsonl。"""
    hp = legacy_path if legacy_path is not None else (state_root() / "projects" / project / "out" / ".labmon" / "history.jsonl")
    sig = file_sig(hp)
    if sig is None or (not explicit and not _can_auto_import()):
        return 0
    path = db_path()
    meta_key = f"migrated:history:{project}:{hp.resolve()}"
    imported = 0
    with _write_tx(path) as conn:
        sig = file_sig(hp)
        if sig is None:
            return 0
        if not _already_migrated_sig(conn, meta_key, sig):
            batch: list[tuple] = []
            for row in iter_rows(hp):
                if not isinstance(row, dict):
                    continue
                if drop_host is not None and row.get("host") == drop_host:
                    continue
                batch.append(_history_params(project, row))
                if len(batch) >= _MIGRATE_BATCH:
                    conn.executemany(
                        _HISTORY_INSERT,
                        batch,
                    )
                    imported += len(batch)
                    batch.clear()
            if batch:
                conn.executemany(
                    _HISTORY_INSERT,
                    batch,
                )
                imported += len(batch)
            _save_migrated_meta(conn, meta_key, sig, imported)
            _bump_gen(conn, "history")
    _rename_migrated(hp)
    return imported


def migrate_all() -> dict[str, int]:
    """可删（#511 迁移，2027-01-15 后可删）：扫描状态根目录，一次性无损导入全部旧 JSONL。"""
    out = {
        "events": migrate_events(explicit=True),
        "hostlog": migrate_hostlogs(explicit=True),
        "usage": migrate_usage(explicit=True),
        "history": 0,
    }
    p_root = state_root() / "projects"
    if p_root.is_dir():
        for d in sorted(p_root.iterdir()):
            if not d.is_dir() or d.is_symlink():
                continue
            hp = d / "out" / ".labmon" / "history.jsonl"
            if hp.is_file():
                out["history"] += migrate_history(d.name, legacy_path=hp, explicit=True)
    return out


# 版本签名（供 HTTP 响应和展示缓存失效使用）

def _table_gen(*tables: str, include_path: bool = True) -> CacheSignature:
    path = db_path()
    prefix = (str(path),) if include_path else ()
    if not _readable_db(path):
        return prefix + (0,) * len(tables)
    with _read_conn(path) as conn:
        return prefix + _get_gens(conn, tables)


def records_sig() -> CacheSignature:
    """events 与 hostlog 的轻量单调版本签名（唯一实现），供 /records.json 与 /p/<id>/events.json 缓存失效。"""
    migrate_events()
    migrate_hostlogs()
    return (str(state_dir()),) + _table_gen("events", "hostlog")


def events_sig(*, reports: bool = False) -> CacheSignature:
    """events 表的轻量单调版本签名（不含高频 hostlog，唯一实现，#1186），供 /overview.json 报告摘要缓存失效。"""
    migrate_events()
    return (str(state_dir()),) + (_table_gen("reports", "events_del") if reports else _table_gen("events"))


def usage_rev() -> CacheSignature:
    """曲线只读复核。用量代次覆盖修订和裁剪，主键末行也能感知独立连接直接追加。"""
    path = db_path()
    ident = db_ident()
    if ident is not None:
        try:
            with _read_conn(path) as conn:
                gen = _get_gens(conn, ("usage",))
                top = conn.execute("SELECT MAX(id) FROM usage").fetchone()[0]
                return (*ident, *gen, top or 0)
        except (OSError, sqlite3.Error):
            pass
    return (str(path),)


def usage_sig() -> CacheSignature:
    """usage 的轻量单调版本签名（唯一实现），供 disk._view_sig 与 ephemeral.colab_sig 缓存失效。"""
    migrate_usage()
    path = db_path()
    if not _readable_db(path):
        return (str(state_dir()), str(path), 0)
    with _read_conn(path) as conn:
        return (str(state_dir()), *(db_ident(conn) or (str(path),)), *_get_gens(conn, ("usage",)))


def project_events_sig(pid: str, hosts: Sequence[str], *, include_usage: bool = False) -> tuple[Any, ...]:
    """本项目关联主机集合、无主机项目事件与全局指令的轻量单调版本签名（唯一实现，#1589）：
    仅读 store_meta 中本项目及关联主机的代次，隔离无关主机高频写入 hostlog/usage 导致的缓存击穿。"""
    migrate_events()
    migrate_hostlogs()
    if include_usage:
        migrate_usage()
    uniq_hosts = sorted(dict.fromkeys(h for h in hosts if Path(h).name == h))
    keys = ["events_del", f"events_p:{pid}"]
    for h in uniq_hosts:
        keys.extend((f"events_h:{h}", f"hostlog:{h}"))
        if include_usage:
            keys.append(f"usage:{h}")
    head = (str(state_dir()), str(db_path()), pid, tuple(uniq_hosts), include_usage)
    return head + _table_gen(*keys, include_path=False)


# ==============================================================================
# events 读写与检索
# ==============================================================================

@contextlib.contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """主节点将事件和游标放入同一写事务，用 conn= 传递连接。旧文件先独立导入，避免嵌套事务。"""
    from . import lease
    lease.need("写入主机事件与游标")
    migrate_events()
    migrate_hostlogs()
    with _write_tx(db_path()) as conn:
        if TYPE_CHECKING:
            # 未传外部连接时，_write_tx 从连接池借出的总是 _Writer。
            assert isinstance(conn, _Writer)
        conn.rollback_only = False
        try:
            yield conn
            if conn.rollback_only:
                raise RuntimeError("事务内写入失败，必须回滚整笔事务")
        finally:
            conn.rollback_only = None


@contextlib.contextmanager
def colab_write_tx(action: str = "更新 Colab 池状态") -> Iterator[sqlite3.Connection]:
    """主节点写入 Colab 池与原生队列表的唯一事务入口（持锁前后双复核 lease.need，确保 v5 表已建，#1169）。"""
    from . import lease
    lease.need(action)
    with _write_tx(db_path()) as conn:
        lease.need(action)
        yield conn


@contextlib.contextmanager
def colab_read_conn() -> Iterator[sqlite3.Connection | None]:
    """严格只读打开 Colab 池表连接（未建库或旧备机尚未升到 v5 时返回 None，绝不触发 schema 写入，#1169）。"""
    path = db_path()
    with contextlib.ExitStack() as stack:
        try:
            conn = stack.enter_context(_read_conn(path))
        except FileNotFoundError:
            conn = None
        yield conn if conn is not None and _has_table(conn, "colab_pools", "store_meta") else None


def colab_bump_gen(conn: sqlite3.Connection, *, kind: str = "queue", pool_id: str | None = None) -> None:
    """按变更类别递增 Colab 版本号：queue（队列/成员/租约）与 balance（余额/Drive）分开失效（#1169）。"""
    domain = "colab_balance" if kind == "balance" else "colab_pools"
    _bump_gen(conn, domain)
    if pool_id:
        _bump_gen(conn, domain + ":scoped")
        _bump_gen(conn, f"{domain}:{pool_id}")


def colab_queue_sig() -> CacheSignature:
    """Colab 池队列/成员/租约变更签名（供 JobWatch 与项目视图精确失效，不被余额同步惊群唤醒）。"""
    return _table_gen("colab_pools", include_path=False)


def colab_sig() -> CacheSignature:
    """Colab 池全量版本签名（队列/成员/租约 + 余额/Drive，零写锁、备机旧库安全返回空签名，#1169）。"""
    return _table_gen("colab_pools", "colab_balance", include_path=False)


def _guard_write(func: _WriteFunc) -> _WriteFunc:
    """覆盖写接口的整个调用，包括进入 SQL 前的租约检查、筛选和编码。"""
    @wraps(func)
    def guarded(*args: object, conn: sqlite3.Connection | None = None, **kwargs: object) -> object:
        try:
            return func(*args, conn=conn, **kwargs)
        except BaseException:
            if _managed(conn):
                conn.rollback_only = True
            raise

    return cast(_WriteFunc, guarded)


def get_cursor(host: str, stream: str, *, conn: sqlite3.Connection | None = None) -> HostCursor | None:
    """读主机指定流的游标。未建库、尚未升级或从未采集均返回 None。"""
    if conn is None:
        path = db_path()
        if not path.is_file():
            return None
        with _read_conn(path) as reader:
            return get_cursor(host, stream, conn=reader)
    if not _has_table(conn, "host_cursors"):
        return None
    row = conn.execute("SELECT inode, offset, updated_at, meta FROM host_cursors WHERE host=? AND stream=?",
                       (host, stream)).fetchone()
    if row is None:
        return None
    return {"inode": row[0], "offset": row[1], "updated_at": row[2], "meta": json.loads(row[3])}


@_guard_write
def set_cursor(host: str, stream: str, *, inode: str = "", offset: int = 0, updated_at: float | None = None,
               meta: JsonRow | None = None, conn: sqlite3.Connection | None = None) -> None:
    """按主机和流替换整条游标。偏移按字节计，文件轮转时允许回到零。"""
    from . import lease
    lease.need("写入主机游标")
    with _write_tx(db_path(), conn=conn) as tx:
        tx.execute(
            "INSERT INTO host_cursors(host, stream, inode, offset, updated_at, meta) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(host, stream) DO UPDATE SET inode=excluded.inode, offset=excluded.offset, "
            "updated_at=excluded.updated_at, meta=excluded.meta",
            (host, stream, inode, offset, util.now() if updated_at is None else updated_at, _json_dumps(meta or {})),
        )


@_guard_write
def delete_host_cursors(host: str, *, conn: sqlite3.Connection | None = None) -> int:
    """清除该主机各流的游标，保留已入库的事件。"""
    from . import lease
    lease.need("清除主机游标")
    path = db_path()
    if conn is None and not path.is_file():
        return 0
    with _write_tx(path, conn=conn) as tx:
        return tx.execute("DELETE FROM host_cursors WHERE host=?", (host,)).rowcount


@_guard_write
def append_events(rows: list[JsonRow], *, keep_s: float | None = None, t: float | None = None,
                  kind_keep_s: tuple[tuple[tuple[str, ...], float], ...] | None = None,
                  conn: sqlite3.Connection | None = None) -> int:
    """批量写入看板事件（events + event_hosts），并按全局保留期与可选按 kind 保留期（如推送审计 30 天）索引裁剪过期行。"""
    if not rows:
        return 0
    if conn is None:
        migrate_events()
    elif keep_s is not None or kind_keep_s:
        fk = conn.execute("PRAGMA foreign_keys").fetchone()
        if not fk or fk[0] != 1:
            raise RuntimeError("裁剪事件依赖级联删除，请在开启事务前执行 PRAGMA foreign_keys=ON")
    now = time.time() if t is None else float(t)
    with _write_tx(db_path(), conn=conn) as conn:
        for ev in rows:
            _insert_event_row(conn, ev)
        if keep_s is not None:
            del_cur = conn.execute("DELETE FROM events WHERE t < ?", (now - keep_s,))
            if del_cur.rowcount > 0:
                _bump_gen(conn, "events_del")
        if kind_keep_s:
            for ks, k_keep in kind_keep_s:
                if ks:
                    qs = ",".join("?" for _ in ks)
                    del_cur = conn.execute(f"DELETE FROM events WHERE kind IN ({qs}) AND t < ?", (*ks, now - k_keep))
                    if del_cur.rowcount > 0:
                        _bump_gen(conn, "events_del")
        if any(e.get("kind") in ("report", "report_triage") for e in rows):
            _bump_gen(conn, "reports")
        _bump_gen(conn, "events")
    return len(rows)


def maintenance_rows(*, operation_id: str | None = None, before: float = 0) -> list[dict]:
    """旧备机只读时不建表。未完成记录只用于恢复回执和通知。"""
    path = db_path()
    if not _readable_db(path):
        return []
    with _read_conn(path) as conn:
        if not _has_table(conn, "maintenance_ops"):
            return []
        if operation_id is not None:
            rows = conn.execute("SELECT payload FROM maintenance_ops WHERE operation_id=?", (operation_id,))
        else:
            rows = conn.execute("SELECT payload FROM maintenance_ops WHERE pending=1 AND updated<? ORDER BY updated LIMIT 1", (before,))
        return [json.loads(r[0]) for r in rows]


def save_maintenance(row: dict, *, reserve: bool = False, events: list[dict] | None = None) -> bool:
    """意图单独提交。终态与项目事件同一事务，版本条件防止恢复线程覆盖已确认结果。"""
    from . import util
    with write_transaction() as conn:
        oid = row["operation_id"]
        version = row.get("version", 0)
        new = dict(row, version=version + 1)
        pending = row["result"] == "in_progress" or (row["notification"] in ("pending", "failed") or row["wake"] == "failed") and row.get("attempts", 0) < 3
        args = (util.now(), int(pending), json.dumps(new), oid)
        if reserve:
            conn.execute("DELETE FROM maintenance_ops WHERE pending=0 AND updated<?", (util.now() - 365 * 86400,))
            cur = conn.execute("INSERT INTO maintenance_ops(updated,pending,payload,operation_id) VALUES(?,?,?,?) "
                               "ON CONFLICT(operation_id) DO NOTHING", args)
        else:
            cur = conn.execute("UPDATE maintenance_ops SET updated=?,pending=?,payload=?,version=version+1 "
                               "WHERE operation_id=? AND version=?", (*args, version))
        if not cur.rowcount:
            return False
        if events:
            append_events(events, conn=conn)
    row.update(new)
    return True


def find_report(report_id: str) -> JsonRow | None:
    """按 report_id 索引定位最新一条 kind='report' 记录（triage_report 专用）。"""
    migrate_events()
    path = db_path()
    if not _readable_db(path):
        return None
    with _read_conn(path) as conn:
        row = conn.execute(
            "SELECT payload FROM events WHERE kind = 'report' AND report_id = ? ORDER BY id DESC LIMIT 1",
            (report_id,),
        ).fetchone()
    if not row:
        return None
    try:
        got = json.loads(row[0])
        return got if isinstance(got, dict) else None
    except ValueError:
        return None


def latest_report_triage() -> dict[str, JsonRow]:
    """经 idx_events_kind_t 索引读取 report_triage，复用 records._collect_triage 唯一聚合每条 report_id 的最新回执。"""
    migrate_events()
    path = db_path()
    if not _readable_db(path):
        return {}
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE kind = 'report_triage' AND report_id IS NOT NULL ORDER BY id ASC"
        ).fetchall()
    evs: list[JsonRow] = []
    for (raw,) in rows:
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if isinstance(e, dict):
            evs.append(e)
    from .records import _collect_triage
    return _collect_triage(evs)


# 不指定分类、视图时不会命中“不可能匹配”的分支，按日统计可直接解包。
@overload
def _rec_from(table: str, *, since: float, by_id: bool = False, before: float | None = None, host: str | None = None,
              cat: None = None, view: None = None, who: str | None = None, to: str | None = None) -> _RecordQuery: ...


@overload
def _rec_from(table: str, *, since: float, by_id: bool = False, before: float | None = None, host: str | None = None,
              cat: str | None = None, view: str | None = None, who: str | None = None, to: str | None = None) -> _RecordQuery | None: ...


def _rec_from(table: str, *, since: float, by_id: bool = False, before: float | None = None, host: str | None = None,
              cat: str | None = None, view: str | None = None, who: str | None = None,
              to: str | None = None) -> _RecordQuery | None:
    """记录两张表（events、hostlog，别名 e）按条件取行的 FROM … WHERE … 与参数（iter_records_merged 与分类计数 record_days / record_rows 共用）：
    时刻 > 0 且 >= since、< before；host 对 events 经 event_hosts 认 host 与 hosts（并用 eh.t 对齐覆盖索引）；cat / view 按当前 EVENT_KINDS 译成 kind 条件；
    who 只预筛（带 who 的只留这个人，不带的留给调用方按正文认）；to 对 events 按 to_user 索引预筛。events 上当前无匹配 kind 时返回 None。"""
    t_col = "eh.t" if (table == "events" and host) else "e.t"
    clauses = [f"{t_col} > 0", f"{t_col} >= ?"]
    params: list[str | float] = [since]
    if before is not None:
        clauses.append(f"{t_col} < ?")
        params.append(before)
    if cat:
        cat_sql, cat_params, possible = _cat_kind_filter(cat, "e.kind")
        if not possible and table == "events":
            return None
        if cat_sql:
            clauses.append(cat_sql)
            params.extend(cat_params)
    if view and view != "all":
        view_sql, view_params, possible = _view_kind_filter(view, "e.kind")
        if not possible:
            return None
        if view_sql:
            clauses.append(view_sql)
            params.extend(view_params)
    if who:
        clauses.append("(e.who = ? OR e.who IS NULL OR e.who = '')")
        params.append(who)
    if to and table == "events":
        clauses.append("e.to_user = ?")
        params.append(to.strip().lower())
    # 增量按主键区间驱动，避免按主机时间索引扫过全部旧行。
    src = "FROM events e" if table == "events" else "FROM hostlog e"
    if by_id:
        src += " NOT INDEXED"
    if table == "events":
        if host:
            src = (src + " CROSS JOIN event_hosts eh" if by_id else "FROM event_hosts eh JOIN events e") + " ON e.id = eh.event_id"
            clauses.insert(0, "eh.host = ?")
            params.insert(0, host)
    elif host:
        clauses.append("e.host = ?")
        params.append(host)
    return f"{src} WHERE {' AND '.join(clauses)}", params


def iter_records_merged(
    *,
    since: float = 0.0,
    before: float | None = None,
    host: str | None = None,
    cat: str | None = None,
    view: str | None = None,
    who: str | None = None,
    to: str | None = None,
    include_hostlog: bool = True,
    chunk_size: int = 256,
) -> Generator[tuple[float, str | None, JsonRow], None, None]:
    """按严格倒序流式归并 hostlog 与 events（唯一实现，O(chunk) 内存，支持调用方命中 limit 后立即早停并关闭游标）。
    产出 (t, host_stem_or_none, event_dict)（hostlog 行第 2 项为非 None 主机名，events 行第 2 项为 None）：
    同秒排序与原实现逐条等价：hostlog（按 host DESC, id DESC）优先于 events（按 id DESC）。"""
    if not _NO_IMPORT.get():
        migrate_events()
        if include_hostlog:
            migrate_hostlogs()
    path = db_path()
    if not _readable_db(path):
        return

    ev = _rec_from("events", since=since, before=before, host=host, cat=cat, view=view, who=who, to=to)
    if ev is None:
        return
    ev_sql = (
        f"SELECT eh.t, eh.event_id, e.payload {ev[0]} ORDER BY eh.t DESC, eh.event_id DESC"
        if host else
        f"SELECT e.t, e.id, e.payload {ev[0]} ORDER BY e.t DESC, e.id DESC"
    )
    ev_params = ev[1]
    hl_sql = ""
    hl_params: list[str | float] = []
    if include_hostlog:
        hl = _rec_from("hostlog", since=since, before=before, host=host, cat=cat, view=view, who=who)
        if hl is None:
            include_hostlog = False
        else:
            hl_sql = f"SELECT e.t, e.host, e.id, e.payload {hl[0]} ORDER BY e.t DESC, e.host DESC, e.id DESC"
            hl_params = hl[1]

    def _chunk_iter(cur: sqlite3.Cursor) -> Iterator[_EventRow | _HostRow]:
        while True:
            batch = cur.fetchmany(chunk_size)
            if not batch:
                return
            for item in batch:
                yield item

    with _read_conn(path) as conn:
        ev_cur = conn.execute(ev_sql, ev_params)
        ev_it = cast(Iterator[_EventRow], _chunk_iter(ev_cur))
        hl_cur = conn.execute(hl_sql, hl_params) if include_hostlog else None
        hl_it = cast(Iterator[_HostRow], _chunk_iter(hl_cur)) if hl_cur is not None else iter(())

        def _next_ev() -> _MergeItem | None:
            for et, eid, raw in ev_it:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    return (float(et), 0, "", int(eid), e)
            return None

        def _next_hl() -> _MergeItem | None:
            for et, h, eid, raw in hl_it:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    return (float(et), 1, str(h), int(eid), e)
            return None

        cur_ev = _next_ev()
        cur_hl = _next_hl()
        try:
            while cur_ev is not None or cur_hl is not None:
                if cur_hl is not None and (cur_ev is None or cur_hl[:4] >= cur_ev[:4]):
                    yield cur_hl[0], cur_hl[2], cur_hl[4]
                    cur_hl = _next_hl()
                else:
                    if TYPE_CHECKING:
                        assert cur_ev is not None  # 归并循环至少还有一行，且未选中主机行
                    yield cur_ev[0], None, cur_ev[4]
                    cur_ev = _next_ev()
        finally:
            ev_cur.close()
            if hl_cur is not None:
                hl_cur.close()


_DAY_SQL = "CAST(e.t / 86400 AS INTEGER)"     # 记录按 UTC 日分桶（record_days 与 record_rows 用同一个式子，桶边界两边一致）
REC_TABLES = ("events", "hostlog")


def db_ident(conn: sqlite3.Connection | None = None) -> DbIdent | None:
    """当前库的身份（路径、设备号、inode；传入连接时附 store_meta.db_id），换库或 Linux 复用 inode 后身份仍会变化。"""
    path = db_path()
    try:
        st = os.stat(path)
    except OSError:
        return None
    if conn is None:
        return (str(path), st.st_dev, st.st_ino)
    row = conn.execute("SELECT val FROM store_meta WHERE key='db_id'").fetchone()
    return (str(path), st.st_dev, st.st_ino, str(row[0]) if row else "")


def _record_ver(conn: sqlite3.Connection, table: str) -> tuple[int, int, int]:
    gen, deleted = _get_gens(conn, (table, table + "_del"))
    return gen, deleted, conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0] or 0


def record_days(*, since: float = 0.0, host: str | None = None, who: str | None = None,
                known_ident: DbIdent | None = None, known: RecordVersions | None = None,
                out_vers: RecordVersions | None = None) -> tuple[DbIdent | None, _RecordDays]:
    """同一快照取库身份、版本与预筛后的日行数。传入同一筛选的版本时，省略未变或仅追加的表，版本仍全部返回。"""
    migrate_events()
    migrate_hostlogs()
    path = db_path()
    if not _readable_db(path):
        return None, {}
    out: _RecordDays = {}
    with _read_conn(path) as conn, conn:
        conn.execute("BEGIN")
        ident = db_ident(conn)
        for table in REC_TABLES:
            gen, deleted, top = ver = _record_ver(conn, table)
            if out_vers is not None:
                prev = known.get(table) if known and known_ident == ident else None
                out_vers[table] = ver
                if prev == ver or (prev and deleted == prev[1] and gen != prev[0] and top > prev[2]):
                    continue
            fw, params = _rec_from(table, since=since, host=host, who=who)
            rows = conn.execute(f"SELECT {_DAY_SQL}, COUNT(*) {fw} AND e.id <= ? GROUP BY 1", [*params, top]).fetchall()
            out[table] = (top, dict(rows))
    return ident, out


def record_rows(table: str, *, since: float = 0.0, host: str | None = None, who: str | None = None,
                after: int = 0, upto: int, day: int | None = None, out_vers: RecordVersions | None = None,
                out_times: list[float] | None = None,
                out_ident: list[DbIdent | None] | None = None) -> list[tuple[int, str | None, JsonRow | None]]:
    """record_days 那几类行里 id 在 (after, upto] 的（给了 day 只取这一 UTC 日）：[(日, hostlog 的主机或 None, 行)]，
    解析不了的行给 None。可同时取同一快照的表版本、库身份、与返回行一一对应的时间戳。"""
    path = db_path()
    if not _readable_db(path):
        return []
    fw, params = _rec_from(table, since=since, host=host, who=who, by_id=day is None and after > 0)
    if day is not None:
        t_col = "eh.t" if (table == "events" and host) else "e.t"
        # 一元 + 禁选 rowid 主键区间扫，确保按单日扫描命中时间索引（idx_events_t / idx_hostlog_t / idx_hostlog_host_t / idx_event_hosts_host_t）
        fw += f" AND +e.id > ? AND +e.id <= ? AND {t_col} >= ? AND {t_col} < ? AND {_DAY_SQL} = ?"
        params = [*params, after, upto, day * 86400 - 1, (day + 1) * 86400 + 1, day]
    else:
        fw += " AND e.id > ? AND e.id <= ?"
        params = [*params, after, upto]
    stem = "e.host" if table == "hostlog" else "NULL"
    with _read_conn(path) as conn, (conn if out_vers is not None or out_ident is not None else contextlib.nullcontext()):
        if out_vers is not None or out_ident is not None:
            conn.execute("BEGIN")
            if out_vers is not None:
                out_vers[table] = _record_ver(conn, table)
            if out_ident is not None:
                out_ident.append(db_ident(conn))
        rows = conn.execute(f"SELECT {_DAY_SQL}, {stem}, e.payload, e.t {fw}", params).fetchall()
    out: list[tuple[int, str | None, JsonRow | None]] = []
    for d, h, raw, ts in rows:
        if out_times is not None:
            out_times.append(ts)
        try:
            e = json.loads(raw)
        except ValueError:
            e = None
        out.append((d, h, e if isinstance(e, dict) else None))
    return out


# records.project_mine 前两条的 SQL 形式（问题报告与处置审计不算、带了别的项目的不算），{p} 是表别名前缀，参数是项目 id；
# project 前的一元 + 让它不走 project 索引，仍按 (host, t) 索引只扫这几台（项目没归属的行多时走 project 索引会扫到别的主机）
_MINE_SQL = "{p}kind NOT IN ('report', 'report_triage') AND (+{p}project IS NULL OR +{p}project = ?)"


def query_project_events(
    pid: str,
    hosts: list[str],
    since: float,
    *,
    carry_since: float | None = None,
    carry_kinds: frozenset[str] | set[str] = frozenset(),
    kinds: frozenset[str] | set[str] | None = None,
) -> tuple[dict[str, list[JsonRow]], list[JsonRow], dict[str, list[JsonRow]]]:
    """按复合索引定向读取项目页时间线所需的 (events_by_host, global_overrides, hostlog_by_host)，绝不扫无关主机。
    各主机上的行在 SQL 里先按 records.project_mine 的前两条筛（不是问题报告与处置审计、没带别的项目），只解析可能算本项目的行（#639）；
    传入 kinds 白名单时在 SQL 层按 +kind IN (...) 提前裁剪无关事件类型，保持主窗口走 (host, t) 复合索引。
    carry_since < since 时另取 [carry_since, since) 内 carry_kinds 这几类（调用方只从中找没闭合的掉线与临时指令）：
    hostlog 这一段按 (kind, t) 索引取，不把这几台 30 天的行都扫一遍。"""
    migrate_events()
    migrate_hostlogs()
    uniq_hosts = list(dict.fromkeys(h for h in hosts if Path(h).name == h))
    ev_by_host: dict[str, list[JsonRow]] = {h: [] for h in uniq_hosts}
    glob_rows: list[JsonRow] = []
    hl_by_host: dict[str, list[JsonRow]] = {h: [] for h in uniq_hosts}
    if kinds is not None and not kinds:
        return ev_by_host, glob_rows, hl_by_host
    path = db_path()
    if not _readable_db(path):
        return ev_by_host, glob_rows, hl_by_host
    lo = carry_since if carry_since is not None and carry_since < since else since
    allow_ks = sorted(kinds) if kinds is not None else None
    ev_kind_sql = f" AND +e.kind IN ({','.join('?' for _ in allow_ks)})" if allow_ks else ""
    hl_kind_sql = f" AND +kind IN ({','.join('?' for _ in allow_ks)})" if allow_ks else ""
    eff_carry = (carry_kinds & kinds) if kinds is not None else carry_kinds
    with _read_conn(path) as conn:
        if uniq_hosts:
            qs = ",".join("?" for _ in uniq_hosts)
            ev_params: list[str | float] = [*uniq_hosts, lo, pid, *(allow_ks or ())]
            for h, raw in conn.execute(
                f"SELECT eh.host, e.payload FROM event_hosts eh JOIN events e ON e.id = eh.event_id "
                f"WHERE eh.host IN ({qs}) AND eh.t >= ? AND {_MINE_SQL.format(p='e.')}{ev_kind_sql} ORDER BY e.id ASC",
                ev_params,
            ).fetchall():
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and h in ev_by_host:
                    ev_by_host[h].append(e)
            hl_sql = f"SELECT id, host, payload FROM hostlog WHERE host IN ({qs}) AND t >= ? AND {_MINE_SQL.format(p='')}{hl_kind_sql}"
            hl_params: list[str | float] = [*uniq_hosts, since, pid, *(allow_ks or ())]
            if lo < since and eff_carry:
                ks = sorted(eff_carry)
                hl_sql += (f" UNION ALL SELECT id, host, payload FROM hostlog WHERE +host IN ({qs}) AND t >= ? AND t < ? "
                           f"AND kind IN ({','.join('?' for _ in ks)}) AND {_MINE_SQL.format(p='')}")
                hl_params += [*uniq_hosts, lo, since, *ks, pid]
            for _, h, raw in conn.execute(hl_sql + " ORDER BY id ASC", hl_params).fetchall():
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and h in hl_by_host:
                    hl_by_host[h].append(e)
        if allow_ks is None or "project_maintenance" in allow_ks:
            glob_rows.extend(json.loads(raw) for (raw,) in conn.execute(
                "SELECT payload FROM events WHERE kind='project_maintenance' AND project=? AND t>=? ORDER BY id", (pid, since)))
        if allow_ks is None or "override" in allow_ks:
            for (raw,) in conn.execute(
                "SELECT payload FROM events "
                "WHERE host IS NULL AND has_hosts = 0 AND kind = 'override' AND target = ? AND t >= ? "
                "ORDER BY id ASC",
                (pid, lo),
            ).fetchall():
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    glob_rows.append(e)
    return ev_by_host, glob_rows, hl_by_host


# ==============================================================================
# hostlog 读写与检索
# ==============================================================================

def _recent_split(pool: _Pool, table: str, hid: str, items: Sequence[tuple[tuple[object, ...], JsonRow, float]]) -> tuple[list[JsonRow], _Recent]:
    """worker 每轮带回最后 100 条事件、60 条用量，绝大多数上一轮已写过（#639，同 #609 旧版的「上一批」）：
    items 是 [(预键, 行, t)]，返回 (要写的行, 本批的备忘)。和上一批里同预键的一行内容相同、且 t 不早于上一批那次保留期界的，
    写上一批时已插入或已有同键行，此刻仍在表里（hostlog 压缩后由 wait_seen 去重；usage 按键删行时备忘作废；换库时连接池连同备忘一起换掉），
    不再编码、不再插入，结果与再插一遍（INSERT OR IGNORE）相同。持按库写锁调用。"""
    floor, prev = pool.recent.get((table, hid), (float("inf"), {}))
    todo: list[JsonRow] = []
    memo: _Recent = {}
    for pk, row, t in items:
        memo.setdefault(pk, []).append(dict(row))
        if t >= floor and row in prev.get(pk, ()):
            continue
        todo.append(row)
    return todo, memo


def _recent_save(pool: _Pool, table: str, hid: str, memo: _Recent, cutoff: float | None) -> None:
    """持按库写锁记下本批，下一批只跳过不早于这次保留期界的行。"""
    pool.recent[(table, hid)] = (float("-inf") if cutoff is None else cutoff, memo)


WAIT_RAW_S = 86400
# 等待聚合与用户可见性筛选共用同一组记录字段。
SEE_FIELDS = ("owner", "owner_uid", "kind", "host", "hosts", "project", "projects", "okind", "target", "reporter", "who", "to", "pool_id", "colab_pool")
WAIT_GAP_S = 600  # 与项目页 GAP_S 一致，超过空档门槛就另起一段。


def _wait_parts(e: JsonRow) -> Iterator[tuple[float, float, int]]:
    t = _num_ts(e.get("t"))
    # 旧 dt 数据及可恢复备份滚出 30 天窗口后可删。
    offsets = e.get("dt")
    if isinstance(offsets, list) and offsets:
        valid = [d for d in offsets if type(d) in (int, float) and math.isfinite(d) and d >= 0]
        if valid:
            for d in valid:
                yield t - d, t - d, 1
            return
    n = e.get("n")
    yield min(t, _num_ts(e.get("first_t"), t)), t, n if type(n) is int and n > 0 else 1


def aggregate_wait_events(items: Iterable[JsonRow]) -> list[JsonRow]:
    """明细与已压缩区间共用。按起点归并重叠或连续段，展示末条样本，权限投影必须相同。"""
    parts: list[tuple[float, float, int, int, JsonRow]] = []
    out: list[tuple[int, JsonRow]] = []
    for i, e in enumerate(items):
        if e.get("kind") != "wait":
            out.append((i, e))
            continue
        parts.extend((a, b, i, n, e) for a, b, n in _wait_parts(e))
    active: dict[tuple, tuple[int, JsonRow]] = {}
    for a, b, i, n, e in sorted(parts, key=lambda p: p[:3]):
        code = e.get("reason_code") or e.get("code")
        why = e.get("why") or e.get("msg") or ""
        scope = tuple(tuple(v) if isinstance(v, list) else v for v in (e.get(k) for k in SEE_FIELDS))
        key = (scope, e.get("root"), e.get("queue"), wait_reason_code(code, why))
        prev = active.get(key)
        if prev:
            _, row = prev
            if a > row["t"] + WAIT_GAP_S:
                out.append(prev)
            elif b < row["t"]:
                row["n"] += n
                continue
            else:
                a, n = row["first_t"], row["n"] + n
        row = dict(e, first_t=a, t=b, n=n, sample_name=e.get("sample_name") or e.get("name") or "")
        row.pop("dt", None)
        row.pop("name", None)
        if code:
            row["reason_code"] = key[-1]
        active[key] = (i, row)
    out.extend(active.values())
    return [row for _, row in sorted(out, key=lambda p: p[0])]


def _compact_waits(tx: sqlite3.Connection, hid: str, before: float, cutoff: float) -> bool:
    """按整小时压缩过期明细。仅留去重摘要防旧批重放，压缩行用独立前缀避开明细索引。"""
    tx.execute("DELETE FROM wait_seen WHERE host=? AND t<?", (hid, cutoff))
    changed = False
    while True:
        first = tx.execute("SELECT t,id FROM hostlog WHERE host=? AND kind='wait' AND dedup<'wait:' AND t<? ORDER BY t LIMIT 1",
                           (hid, before)).fetchone()
        if not first:
            return changed
        end = min(before, (first[0] // 3600 + 1) * 3600)
        args = (hid, end)
        where = "host=? AND kind='wait' AND dedup<'wait:' AND t<?"
        rows = tx.execute(f"SELECT payload FROM hostlog WHERE {where} ORDER BY t,id", args)
        intervals = aggregate_wait_events(json.loads(raw) for (raw,) in rows)
        tx.execute(f"INSERT OR IGNORE INTO wait_seen SELECT host,t,dedup FROM hostlog WHERE {where}", args)
        tx.execute(f"DELETE FROM hostlog WHERE {where}", args)
        for i, row in enumerate(intervals):
            row.pop("detail", None)
            params = _hostlog_params(hid, row)
            tx.execute(_HOSTLOG_INSERT, (*params[:6], f"wait:{first[1]}:{i}", params[7]))
        changed = True


def _write_hostlog_batch(tx: sqlite3.Connection, hid: str, todo: list[JsonRow], cutoff: float | None, now: float) -> int:
    """在当前事务内按去重键合批，插入和裁剪共用一次版本推进。"""
    batch: list[tuple] = []
    seen_dedup: set[str] = set()
    for e in todo:
        params = _hostlog_params(hid, e)
        dk = params[6]
        if dk in seen_dedup:
            continue
        seen_dedup.add(dk)
        batch.append(params)
    inserted = 0
    if batch:
        before_changes = tx.total_changes
        tx.executemany(_HOSTLOG_INSERT, batch)
        inserted = tx.total_changes - before_changes
    deleted = 0
    compacted = False
    if cutoff is not None:
        del_cur = tx.execute("DELETE FROM hostlog WHERE host = ? AND t < ?", (hid, cutoff))
        deleted = max(0, del_cur.rowcount)
        if _has_table(tx, "wait_seen"):
            compacted = _compact_waits(tx, hid, (now - WAIT_RAW_S) // 3600 * 3600, cutoff)
    if deleted > 0 or compacted:
        _bump_gen(tx, "hostlog_del")
    if inserted > 0 or deleted > 0 or compacted:
        _bump_gen(tx, "hostlog")
        _bump_gen(tx, f"hostlog:{hid}")
    return inserted


@_guard_write
def keep_hostlog(
    hid: str,
    events: list[JsonRow],
    *,
    t: float,
    keep_s: float | None = None,
    skip_kinds: set[str] | frozenset[str] = frozenset(),
    conn: sqlite3.Connection | None = None,
) -> int:
    """将 worker 事件去重写入 hostlog（UNIQUE(host, dedup)）并按保留期索引裁剪旧行（keep_s=None 时不裁剪）。
    自管单批写入复用上一批备忘。传入连接时以该事务内的实际数据为准。"""
    if not events and conn is None and keep_s is None:
        return 0
    if conn is None:
        migrate_hostlogs()
    cutoff = None if keep_s is None else (t - keep_s)
    items = [((_num_ts(e.get("t")), e.get("kind")), e, _num_ts(e.get("t"))) for e in events
             if isinstance(e, dict) and e.get("kind") not in skip_kinds and (cutoff is None or _num_ts(e.get("t")) >= cutoff)]
    if not items and conn is None and keep_s is None:
        return 0
    path = db_path()
    with _write_tx(path, conn=conn) as tx:
        if conn is not None:
            try:
                # 游标空闲时也按保留期裁剪，删除仍由同一批写入口推进版本。
                return _write_hostlog_batch(tx, hid, [row for _, row, _ in items], cutoff, t)
            finally:
                # 延迟事务在首条写语句前仍可能有普通批次提交，须在写后作废备忘。
                # 调用方也可能已自行删行，空批次同样作废。只查现有池，避免换池反抢按库写锁。
                with _LOCKS_GUARD:
                    pool = _POOLS.get(str(path))
                    if pool is not None:
                        pool.recent.pop(("hostlog", hid), None)
        # 等到 BEGIN IMMEDIATE 成功才读备忘，排队期间外部事务可能裁剪了旧行。
        # 只用本次写连接所属的池，事务中途换池时不能把旧库的备忘写入新池。
        with _LOCKS_GUARD:
            pool = _POOLS.get(str(path))
        if pool is None or pool.writer is not tx:
            return _write_hostlog_batch(tx, hid, [row for _, row, _ in items], cutoff, t)
        todo, memo = _recent_split(pool, "hostlog", hid, items)
        inserted = _write_hostlog_batch(tx, hid, todo, cutoff, t)
        # 提交后外部事务就能删行，不能在它作废备忘后再写回。提交失败由 _immediate 清理。
        _recent_save(pool, "hostlog", hid, memo, cutoff)
        return inserted


# ==============================================================================
# usage 读写、删除与复合索引检索
# ==============================================================================

if TYPE_CHECKING:
    _UsageDelKey = tuple[int, str, str, str] | tuple[int, str, str, str, str | None]


def _fold_usage_params_batch(
    batch: Sequence[tuple[tuple, JsonRow]],
) -> list[tuple[tuple, JsonRow]]:
    """在事务入口统一折叠批内同尝试/同键记录（供 keep_usage 与 migrate_usage 共享）：同批内 unknown -> done/failed 折叠为最终一条，避免重复记账。"""
    folded: list[tuple[tuple, JsonRow]] = []
    pos: dict[tuple, int] = {}
    for item in batch:
        params, r = item
        if params is None:
            continue
        aid = row_attempt_id(r)
        if aid:
            k: tuple = ("aid", params[0], params[3], params[5], params[6], aid)
        else:
            k = ("raw", params[0], params[1], params[3], params[5], params[6])
        idx = pos.get(k)
        if idx is None:
            pos[k] = len(folded)
            folded.append(item)
            continue
        prev_params, prev = folded[idx]
        prev_st, cur_st = prev.get("st"), r.get("st")
        if prev_st == "unknown" and cur_st in ("done", "failed"):
            folded[idx] = item
        elif prev_st in ("done", "failed") and cur_st == "unknown":
            continue
        elif aid and prev_st == cur_st and float(params[2]) > float(prev_params[2]):
            folded[idx] = item
    return folded


def _insert_usage_rows_in_tx(
    conn: sqlite3.Connection,
    batch: Sequence[tuple[tuple, JsonRow]],
    *,
    pruned_t: float | None = None,
) -> tuple[int, int]:
    """在当前事务内去重插入 usage（v3 写入三态 settled：1 已结算 / 2 早于裁剪水位已跳过），仅对实际新增且未跳过的行累加 project_totals。
    保持 Schema v4：
    - 事务入口先按尝试身份/旧键折叠同批记录，消除空库同批 unknown -> done 重复记账；
    - 带 attempt_id 的行先按 (host, n, root, queue, attempt_id) 查同尝试已有记录：若已有且为 unknown 则原地受控升级，否则忽略；
    - 不同 attempt_id 或带身份/无身份混写撞到旧唯一键 (host, s, n, root, queue) 时，无上限步进 +1e-6 避让，确保全部不同尝试及混写两种顺序 100% 对称落盘。"""
    inserted = 0
    updated = 0
    deltas: _TotalsDeltas = {}
    removed: _TotalsDeltas = {}
    has_settled = _has_usage_settled(conn)
    sel_cols = "id, st, payload, settled" if has_settled else "id, st, payload, 1"

    def _upgrade_existing(existing: tuple, params: tuple, row: JsonRow, skip_pruned: bool) -> bool:
        nonlocal updated
        if existing[1] != "unknown" or row.get("st") not in ("done", "failed"):
            return False
        try:
            old_row = json.loads(existing[2])
        except ValueError:
            old_row = None
        if not isinstance(old_row, dict) or row_attempt_id(old_row) != row_attempt_id(row):
            return False
        new_settled = 2 if skip_pruned else 1
        if has_settled:
            conn.execute(
                "UPDATE usage SET t = ?, p = ?, st = ?, wait = ?, u = ?, ngpu = ?, accel = ?, timeout_inst = ?, payload = ?, settled = ? WHERE id = ?",
                (params[2], params[4], params[7], params[8], params[9], params[10], params[11], params[12], params[13], new_settled, existing[0]),
            )
        else:
            conn.execute(
                "UPDATE usage SET t = ?, p = ?, st = ?, wait = ?, u = ?, ngpu = ?, accel = ?, timeout_inst = ?, payload = ? WHERE id = ?",
                (params[2], params[4], params[7], params[8], params[9], params[10], params[11], params[12], params[13], existing[0]),
            )
        updated += 1
        if int(existing[3] or 0) == 1:
            _add_totals_items(removed, usage_row_totals(old_row), host=str(params[0] or ""))
        if not skip_pruned:
            _add_totals_items(deltas, usage_row_totals(row), host=str(params[0] or ""))
        return True

    def _free_s(host: str, base_s: float, n_val: str, root_val: str, queue_val: str) -> float:
        used_s = {
            float(r[0]) for r in conn.execute(
                "SELECT s FROM usage WHERE host = ? AND n = ? AND root = ? AND queue = ?",
                (host, n_val, root_val, queue_val),
            ).fetchall()
        }
        step = 1
        while True:
            cand_s = base_s + step * 1e-6
            if cand_s not in used_s:
                return cand_s
            step += 1

    for params, row in _fold_usage_params_batch(batch):
        if not (math.isfinite(float(params[1])) and math.isfinite(float(params[2]))):
            continue
        skip_pruned = pruned_t is not None and float(params[2]) < pruned_t
        aid = row_attempt_id(row)
        if aid:
            cands = conn.execute(
                f"SELECT {sel_cols} FROM usage WHERE host = ? AND n = ? AND root = ? AND queue = ?",
                (params[0], params[3], params[5], params[6]),
            ).fetchall()
            same_aid = None
            for cand in cands:
                try:
                    parsed = json.loads(cand[2])
                except ValueError:
                    continue
                if isinstance(parsed, dict) and row_attempt_id(parsed) == aid:
                    same_aid = cand
                    break
            if same_aid is not None:
                _upgrade_existing(same_aid, params, row, skip_pruned)
                continue
        cur_params = params
        for _guard in range(10000):
            if has_settled:
                cur = conn.execute(_USAGE_INSERT_SETTLED, (*cur_params, 2 if skip_pruned else 1))
            else:
                cur = conn.execute(_USAGE_INSERT, cur_params)
            if cur.rowcount > 0:
                inserted += cur.rowcount
                if not skip_pruned:
                    _add_totals_items(deltas, usage_row_totals(row), host=str(params[0] or ""))
                break
            existing = conn.execute(
                f"SELECT {sel_cols} FROM usage WHERE host = ? AND s = ? AND n = ? AND root = ? AND queue = ?",
                (cur_params[0], cur_params[1], cur_params[3], cur_params[5], cur_params[6]),
            ).fetchone()
            if existing is None:
                # 非唯一键冲突（如约束失败），立即断路防死循环
                break
            if aid:
                new_s = _free_s(params[0], float(params[1]), params[3], params[5], params[6])
                if not math.isfinite(new_s) or new_s == float(cur_params[1]):
                    break
                cur_params = (params[0], new_s, *params[2:])
                continue
            try:
                ex_row = json.loads(existing[2])
            except ValueError:
                ex_row = None
            if isinstance(ex_row, dict) and row_attempt_id(ex_row):
                # 无身份行撞到带 attempt_id 行：先将带身份行原位微偏到空位，再插入无身份行，保持两种写入顺序对称落盘 2 条
                moved_s = _free_s(params[0], float(params[1]), params[3], params[5], params[6])
                if not math.isfinite(moved_s):
                    break
                conn.execute("UPDATE usage SET s = ? WHERE id = ?", (moved_s, existing[0]))
                continue
            _upgrade_existing(existing, params, row, skip_pruned)
            break
    if removed:
        _apply_project_totals_deltas(conn, removed, sign=-1)
        _recalibrate_project_totals_since(conn, removed)
    if deltas:
        _apply_project_totals_deltas(conn, deltas, sign=1)
    return inserted, updated


def keep_usage(
    hid: str,
    rows: list[JsonRow],
    *,
    t: float,
    keep_s: float | None = None,
    replace_keys: Collection[_UsageDelKey] | None = None,
) -> int:
    """将已格式化的用量行去重写入 usage（UNIQUE(host, s, n, root, queue)）并裁剪保留期前旧行（keep_s=None 时不裁剪）。
    replace_keys 非空时在同一事务内先删同 (round(s), n, root, queue) 旧行再写入，保证原子替换，并同步维护 project_totals 差量。
    按保留期裁剪旧行时只删 usage 并单调推进主机裁剪水位，绝不扣减 project_totals；过期行经 replace_keys 传入也不扣减。
    上一批已写过的行不再编码与插入（_recent_split）；按键删过行（replace_keys、drop_usage_rows）后备忘作废。"""
    if not rows and not replace_keys:
        return 0
    migrate_usage()
    cutoff = None if keep_s is None else (t - keep_s)
    items = [((r.get("s"), r.get("n"), r.get("root"), r.get("queue"), row_attempt_id(r)), r, _num_ts(r.get("t"))) for r in rows if isinstance(r, dict)]
    path = db_path()
    _ensure_db(path)
    with _db_lock(path):
        pool = _pool(path)
        if replace_keys:
            pool.recent.pop(("usage", hid), None)
        todo, memo = _recent_split(pool, "usage", hid, items)
        batch: list[tuple[tuple, JsonRow]] = []
        for r in todo:
            params = _usage_params(hid, r)
            if params is None or (cutoff is not None and params[2] < cutoff):
                continue
            batch.append((params, r))
        if not batch and not replace_keys and len(todo) == len(items):
            return 0
        pool.recent.pop(("usage", hid), None)            # 写失败时不留半截备忘
        changed = 0
        with _write_tx(path) as conn:
            _settle_pending_usage_in_tx(conn)
            pruned_t = _get_pruned_t(conn, hid)
            if replace_keys:
                changed += _delete_usage_keys_in_tx(conn, hid, replace_keys, cutoff=cutoff)
            if batch:
                ins_n, upd_n = _insert_usage_rows_in_tx(conn, batch, pruned_t=pruned_t)
                changed += ins_n + upd_n
                if upd_n > 0:
                    _bump_gen(conn, "usage_del")
            if cutoff is not None:
                del_cur = conn.execute("DELETE FROM usage WHERE host = ? AND t < ?", (hid, cutoff))
                changed += max(0, del_cur.rowcount)
                _advance_pruned_t(conn, hid, cutoff)
            if changed > 0:
                _bump_gen(conn, "usage")
                _bump_gen(conn, f"usage:{hid}")
        _recent_save(pool, "usage", hid, memo, cutoff)
    return changed


def _delete_usage_keys_in_tx(
    conn: sqlite3.Connection,
    hid: str,
    keys: Collection[_UsageDelKey],
    *,
    cutoff: float | None = None,
) -> int:
    deleted = 0
    removed: _TotalsDeltas = {}
    has_settled = _has_usage_settled(conn)
    sel = "SELECT id, s, t, payload, settled FROM usage" if has_settled else "SELECT id, s, t, payload, 1 FROM usage"
    for key in keys:
        s_i, name, root, queue = key[0], key[1], key[2], key[3]
        has_aid_filter = len(key) >= 5
        want_aid = key[4] if has_aid_filter else None
        cands = conn.execute(
            f"{sel} WHERE host = ? AND n = ? AND root = ? AND queue = ?",
            (hid, str(name or ""), str(root or ""), str(queue or "")),
        ).fetchall()
        matched = []
        for row in cands:
            if has_aid_filter and want_aid:
                try:
                    parsed = json.loads(row[3])
                except ValueError:
                    parsed = None
                if not (isinstance(parsed, dict) and row_attempt_id(parsed) == want_aid):
                    continue
            else:
                if round(float(row[1])) != int(s_i):
                    continue
                if has_aid_filter:
                    try:
                        parsed = json.loads(row[3])
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict) and row_attempt_id(parsed) is not None:
                        continue
            matched.append(row)
        if matched:
            ids = [row[0] for row in matched]
            for _, _, row_t, raw, row_settled in matched:
                if int(row_settled or 0) != 1 or (cutoff is not None and float(row_t) < cutoff):
                    continue
                try:
                    old_row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(old_row, dict):
                    _add_totals_items(removed, usage_row_totals(old_row), host=str(hid or ""))
            qs = ",".join("?" for _ in ids)
            cur = conn.execute(f"DELETE FROM usage WHERE id IN ({qs})", ids)
            deleted += max(0, cur.rowcount)
    if removed:
        _apply_project_totals_deltas(conn, removed, sign=-1)
        _recalibrate_project_totals_since(conn, removed)
    if deleted:
        _bump_gen(conn, "usage_del")      # 按键删了中间的行：usage_index 的增量索引要从头建（只按保留期删最旧的不算，见 usage_index）
    return deleted


def _finalize_project_totals(buckets: _TotalsDeltas) -> dict[str, ProjectTotals]:
    """将按 (project, host, gpu) 聚合的内部桶跨主机整理为对外 ProjectTotals 映射（唯一导出结构，#1128/#1131）。"""
    per: dict[str, dict[str, Any]] = {}
    for (project, _host, gpu), (gh, ch, jobs, gs, cs) in buckets.items():
        if jobs <= 0 and gh <= 0.0 and ch <= 0.0:
            continue
        rec = per.get(project)
        if rec is None:
            rec = {"gpu_h": 0.0, "cpu_h": 0.0, "jobs": 0, "gpu_since": None, "cpu_since": None, "by_gpu": {}}
            per[project] = rec
        rec["gpu_h"] += gh
        rec["cpu_h"] += ch
        rec["jobs"] += jobs
        rec["gpu_since"] = _min_ts(rec["gpu_since"], gs)
        rec["cpu_since"] = _min_ts(rec["cpu_since"], cs)
        if gh > 0.0:
            gkey = gpu or UNKNOWN_GPU_LABEL
            rec["by_gpu"][gkey] = rec["by_gpu"].get(gkey, 0.0) + gh
    out: dict[str, ProjectTotals] = {}
    for pid, rec in per.items():
        entry: ProjectTotals = {
            "gpu_h": round(float(rec["gpu_h"]), 3),
            "cpu_h": round(float(rec["cpu_h"]), 3),
            "jobs": int(rec["jobs"]),
        }
        if rec["gpu_since"] is not None:
            entry["gpu_since"] = int(rec["gpu_since"])
        if rec["cpu_since"] is not None:
            entry["cpu_since"] = int(rec["cpu_since"])
        by_gpu = [
            cast(ProjectGpuTotal, {"gpu": g, "gpu_h": round(float(v), 3)})
            for g, v in sorted(rec["by_gpu"].items(), key=lambda kv: (-kv[1], kv[0]))
            if v > 0.0
        ]
        if by_gpu:
            entry["by_gpu"] = by_gpu
        out[pid] = entry
    return out


def _finalize_project_totals_by_host(buckets: _TotalsDeltas) -> dict[str, dict[str, ProjectTotals]]:
    """将按 (project, host, gpu) 聚合的内部桶中 host != '' 的明确主机归属桶整理为 {project: {host: ProjectTotals}}（#1131）。
    保留原始浮点精度（不提前 round(..., 3)），由 merge_project_totals 在合并后统一终态舍入，避免多机微量累加漂移。"""
    per: dict[tuple[str, str], dict[str, Any]] = {}
    for (project, host, gpu), (gh, ch, jobs, gs, cs) in buckets.items():
        if not host or (jobs <= 0 and gh <= 0.0 and ch <= 0.0):
            continue
        rec = per.get((project, host))
        if rec is None:
            rec = {"gpu_h": 0.0, "cpu_h": 0.0, "jobs": 0, "gpu_since": None, "cpu_since": None, "by_gpu": {}}
            per[(project, host)] = rec
        rec["gpu_h"] += gh
        rec["cpu_h"] += ch
        rec["jobs"] += jobs
        rec["gpu_since"] = _min_ts(rec["gpu_since"], gs)
        rec["cpu_since"] = _min_ts(rec["cpu_since"], cs)
        if gh > 0.0:
            gkey = gpu or UNKNOWN_GPU_LABEL
            rec["by_gpu"][gkey] = rec["by_gpu"].get(gkey, 0.0) + gh
    out: dict[str, dict[str, ProjectTotals]] = {}
    for (pid, hid), rec in per.items():
        entry: ProjectTotals = {
            "gpu_h": float(rec["gpu_h"]),
            "cpu_h": float(rec["cpu_h"]),
            "jobs": int(rec["jobs"]),
        }
        if rec["gpu_since"] is not None:
            entry["gpu_since"] = int(rec["gpu_since"])
        if rec["cpu_since"] is not None:
            entry["cpu_since"] = int(rec["cpu_since"])
        by_gpu = [
            cast(ProjectGpuTotal, {"gpu": g, "gpu_h": float(v)})
            for g, v in sorted(rec["by_gpu"].items(), key=lambda kv: (-kv[1], kv[0]))
            if v > 0.0
        ]
        if by_gpu:
            entry["by_gpu"] = by_gpu
        out.setdefault(pid, {})[hid] = entry
    return out


def has_unsettled_usage(pid: str) -> bool:
    """复用结算水位与裁剪规则，仍有待入账用量时不复用空闲快照。"""
    path = db_path()
    if not _readable_db(path):
        return False
    with _read_conn(path) as conn:
        return bool(_read_unsettled_usage_rows(conn, [pid]))


def _read_unsettled_usage_rows(
    conn: sqlite3.Connection,
    plist: list[str] | None,
) -> list[tuple[str, dict[str, Any]]]:
    """只读提取未结算（settled = 0）且未早于裁剪水位的 usage 行列表 [(host, row_dict), ...]。"""
    if not _has_usage_settled(conn):
        return []
    if plist is not None:
        qs = ",".join("?" for _ in plist)
        unsettled = conn.execute(
            f"SELECT host, t, payload FROM usage WHERE settled = 0 AND p IN ({qs})",
            plist,
        ).fetchall()
    else:
        unsettled = conn.execute("SELECT host, t, payload FROM usage WHERE settled = 0").fetchall()
    if not unsettled:
        return []
    pruned_map = _load_pruned_map(conn)
    out: list[tuple[str, dict[str, Any]]] = []
    for hid, t_val, raw in unsettled:
        shid = str(hid or "")
        pt = pruned_map.get(shid)
        if pt is not None and float(t_val) < pt:
            continue
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append((shid, r))
    return out


def _read_project_totals_both(
    projects: Iterable[str] | None = None,
    *,
    need_all: bool = True,
    need_by_host: bool = False,
) -> tuple[_TotalsDeltas, _TotalsDeltas, bool]:
    """单次只读连接读取全量桶（project_totals）与按主机桶（project_host_totals），未升级只读库安全降级且绝不写库。"""
    migrate_usage()
    path = db_path()
    if not _readable_db(path):
        return {}, {}, True
    plist = list(dict.fromkeys(str(p) for p in projects if p)) if projects is not None else None
    if plist is not None and not plist:
        return {}, {}, False
    all_buckets: _TotalsDeltas = {}
    host_buckets: _TotalsDeltas = {}
    has_host_table = False
    with _read_conn(path) as conn:
        has_tot_table = _has_table(conn, "project_totals")
        has_host_table = _has_table(conn, "project_host_totals")
        unsettled = _read_unsettled_usage_rows(conn, plist) if (has_tot_table or has_host_table) else []
        if need_all:
            if has_tot_table:
                if plist is not None:
                    qs = ",".join("?" for _ in plist)
                    rows = conn.execute(
                        f"SELECT project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since "
                        f"FROM project_totals WHERE project IN ({qs})",
                        plist,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since FROM project_totals"
                    ).fetchall()
                for proj, gpu, gh, ch, jobs, gs, cs in rows:
                    _add_totals_item(
                        all_buckets,
                        (str(proj), str(gpu or ""), float(gh or 0.0), float(ch or 0.0), int(jobs or 0),
                         float(gs) if gs is not None else None, float(cs) if cs is not None else None),
                        host="",
                    )
                for _hid, r in unsettled:
                    _add_totals_items(all_buckets, usage_row_totals(r), host="")
            else:
                if plist is not None:
                    qs = ",".join("?" for _ in plist)
                    urows = conn.execute(f"SELECT payload FROM usage WHERE p IN ({qs})", plist).fetchall()
                else:
                    urows = conn.execute("SELECT payload FROM usage").fetchall()
                for (raw,) in urows:
                    try:
                        r = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(r, dict):
                        _add_totals_items(all_buckets, usage_row_totals(r), host="")
        if need_by_host and has_host_table:
            if plist is not None:
                qs = ",".join("?" for _ in plist)
                hrows = conn.execute(
                    f"SELECT project, host, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since "
                    f"FROM project_host_totals WHERE host != '' AND project IN ({qs})",
                    plist,
                ).fetchall()
            else:
                hrows = conn.execute(
                    "SELECT project, host, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since "
                    "FROM project_host_totals WHERE host != ''"
                ).fetchall()
            for proj, hid, gpu, gh, ch, jobs, gs, cs in hrows:
                _add_totals_item(
                    host_buckets,
                    (str(proj), str(gpu or ""), float(gh or 0.0), float(ch or 0.0), int(jobs or 0),
                     float(gs) if gs is not None else None, float(cs) if cs is not None else None),
                    host=str(hid or ""),
                )
            for hid, r in unsettled:
                if hid:
                    _add_totals_items(host_buckets, usage_row_totals(r), host=hid)
    return all_buckets, host_buckets, has_host_table


def _read_project_totals_buckets(
    projects: Iterable[str] | None = None,
) -> _TotalsDeltas:
    """只读读取各项目持久化累计桶（兼容既有内部调用）。"""
    return _read_project_totals_both(projects, need_all=True, need_by_host=False)[0]


def project_totals(projects: Iterable[str] | None = None) -> dict[str, ProjectTotals]:
    """只读查询各项目永久累计已完成用量（不计在跑任务，供归档项目与底层统计复用，#1128）。"""
    return _finalize_project_totals(_read_project_totals_buckets(projects))


def _finished_run_index(
    host_ids: Sequence[str],
    min_s: float,
) -> dict[tuple[str, str, str, str], list[float]]:
    """查询近期已落库 usage 的 (host, root, queue, name) -> [s, ...] 索引，供 running 增量去重防双算（同 collect.gpu_mine，#1128）。"""
    path = db_path()
    if not host_ids or not _readable_db(path):
        return {}
    uniq = list(dict.fromkeys(host_ids))
    qs = ",".join("?" for _ in uniq)
    out: dict[tuple[str, str, str, str], list[float]] = {}
    with _read_conn(path) as conn:
        for h, s, n, root, queue in conn.execute(
            f"SELECT host, s, n, root, queue FROM usage WHERE host IN ({qs}) AND s >= ?",
            [*uniq, min_s],
        ).fetchall():
            out.setdefault((str(h), str(root or ""), str(queue or ""), str(n or "")), []).append(float(s))
    return out


def _is_finished_run(
    done_idx: Mapping[tuple[str, str, str, str], list[float]],
    hid: str,
    job: Mapping[str, Any],
) -> bool:
    if not done_idx or not hid:
        return False
    t0 = _as_num(job.get("t0"))
    if t0 is None:
        return False
    key = (hid, str(job.get("root") or ""), str(job.get("queue") or ""), str(job.get("name") or ""))
    starts = done_idx.get(key)
    return bool(starts and any(abs(s - t0) <= 1.5 for s in starts))


def iter_active_running_jobs(
    hosts: Iterable[Mapping[str, Any]] | None,
    now: float | None = None,
    *,
    projects: set[str] | None = None,
) -> Iterator[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, float, str | None]]:
    """遍历在线、未归还、worker 新鲜主机上尚未落库 usage 的有效在跑任务（唯一实现，#1128/#1131/#1153）：
    统一过滤 returned/error/worker_up=False，以主机 status.t 为实时截止时刻，
    并经 _finished_run_index / _is_finished_run（含 root/queue/1.5s 容差与零贡献记录）去重防双算。"""
    if hosts is None:
        return
    fallback_now = util.now() if now is None else float(now)
    cands: list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, float, str | None]] = []
    min_t0: float | None = None
    for h in hosts:
        if not isinstance(h, Mapping) or h.get("returned") or h.get("error"):
            continue
        if "worker_up" in h and not h.get("worker_up"):
            continue
        st = h.get("status")
        if not isinstance(st, Mapping):
            continue
        running = st.get("running")
        if not isinstance(running, list) or not running:
            continue
        hid = str(h.get("id") or "")
        info_raw = st.get("info")
        info: Mapping[str, Any] | None = info_raw if isinstance(info_raw, Mapping) else None
        st_t = _as_num(st.get("t"))
        host_now = st_t if st_t is not None else fallback_now
        accel_raw = h.get("accel")
        accel = accel_raw if isinstance(accel_raw, str) and accel_raw else None
        for job in running:
            if not isinstance(job, Mapping):
                continue
            jp = job.get("project")
            if projects is not None and (not jp or str(jp) not in projects):
                continue
            t0 = _as_num(job.get("t0"))
            if t0 is not None:
                min_t0 = t0 if min_t0 is None else min(min_t0, t0)
            cands.append((hid, job, info, host_now, accel))
    done_idx = _finished_run_index([c[0] for c in cands if c[0]], min_t0 - 2.0) if (cands and min_t0 is not None) else {}
    for hid, job, info, host_now, accel in cands:
        if _is_finished_run(done_idx, hid, job):
            continue
        yield hid, job, info, host_now, accel


def _collect_running_totals_buckets(
    proj_set: set[str] | None,
    hosts: Iterable[Mapping[str, Any]] | None,
    now: float | None,
) -> _TotalsDeltas:
    """采集在线主机在跑任务的去重实时增量，按 (project, host, gpu) 聚合（#1128/#1131）。"""
    out: _TotalsDeltas = {}
    for hid, job, info, host_now, accel in iter_active_running_jobs(hosts, now, projects=proj_set):
        _add_totals_items(out, running_job_totals(job, info, host_now, accel=accel), host=hid)
    return out


def _merge_deltas_into(dst: _TotalsDeltas, src: _TotalsDeltas, *, keep_host: bool) -> None:
    for (p, h, g), b in src.items():
        if keep_host and not h:
            continue
        _add_totals_item(dst, (p, g, b[0], b[1], b[2], b[3], b[4]), host=h if keep_host else "")


def project_usage_totals(
    *,
    projects: Iterable[str] | None = None,
    hosts: Iterable[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, ProjectTotals]:
    """项目累计用量唯一导出入口（永久已完成累计 + 在线主机运行中实时增量，自动按已落库 usage 去重防双算，#1128）。"""
    proj_set = {str(p) for p in projects if p} if projects is not None else None
    if proj_set is not None and not proj_set:
        return {}
    all_buckets, _, _ = _read_project_totals_both(proj_set, need_all=True, need_by_host=False)
    run_buckets = _collect_running_totals_buckets(proj_set, hosts, now)
    _merge_deltas_into(all_buckets, run_buckets, keep_host=False)
    return _finalize_project_totals(all_buckets)


def project_usage_totals_by_host(
    *,
    projects: Iterable[str] | None = None,
    hosts: Iterable[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, dict[str, ProjectTotals]]:
    """按明确主机归属（project_host_totals + 在跑实时增量）聚合各项目原始精度累计用量（#1131）。
    未升级的 v3 只读库（不存在 project_host_totals 表）安全返回 {}，绝不将无来源旧累计伪造为主机归属。"""
    proj_set = {str(p) for p in projects if p} if projects is not None else None
    if proj_set is not None and not proj_set:
        return {}
    _, host_buckets, has_host_table = _read_project_totals_both(proj_set, need_all=False, need_by_host=True)
    if not has_host_table:
        return {}
    run_buckets = _collect_running_totals_buckets(proj_set, hosts, now)
    _merge_deltas_into(host_buckets, run_buckets, keep_host=True)
    return _finalize_project_totals_by_host(host_buckets)


def project_usage_totals_pair(
    *,
    projects: Iterable[str] | None = None,
    hosts: Iterable[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> tuple[dict[str, ProjectTotals], dict[str, dict[str, ProjectTotals]]]:
    """单次只读连接同时返回 (跨主机全量 totals, 原始精度按主机拆桶 totals_by_host)，供 overview.collect 复用（#1131）。"""
    proj_set = {str(p) for p in projects if p} if projects is not None else None
    if proj_set is not None and not proj_set:
        return {}, {}
    all_buckets, host_buckets, has_host_table = _read_project_totals_both(proj_set, need_all=True, need_by_host=True)
    run_buckets = _collect_running_totals_buckets(proj_set, hosts, now)
    _merge_deltas_into(all_buckets, run_buckets, keep_host=False)
    if has_host_table:
        _merge_deltas_into(host_buckets, run_buckets, keep_host=True)
        by_host = _finalize_project_totals_by_host(host_buckets)
    else:
        by_host = {}
    return _finalize_project_totals(all_buckets), by_host


def attach_archived_totals(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """为归档项目行统一挂接永久累计用量 totals（overview.collect 与 serve.live_snapshot 共用）。"""
    pids = [str(a["id"]) for a in rows if isinstance(a, Mapping) and a.get("id")]
    totals_map = project_totals(pids) if pids else {}
    return [
        {**a, "totals": totals_map.get(str(a.get("id") or ""), empty_project_totals())}
        for a in rows
        if isinstance(a, Mapping)
    ]


def drop_usage_rows(hid: str, keys: Collection[_UsageDelKey]) -> int:
    """从 usage 表按 (round(s), n, root, queue) 原子移除指定主机的记录（供 ephemeral 超时重连修正）。"""
    if not keys:
        return 0
    migrate_usage()
    path = db_path()
    if not path.is_file():
        return 0
    with _write_tx(path) as conn:
        _settle_pending_usage_in_tx(conn)
        _pool(path).recent.pop(("usage", hid), None)    # 按键删了行：上一批的备忘不再可信
        deleted = _delete_usage_keys_in_tx(conn, hid, keys)
        if deleted > 0:
            _bump_gen(conn, "usage")
            _bump_gen(conn, f"usage:{hid}")
    return deleted


def has_usage(hid: str) -> bool:
    """该主机在 usage 表中是否已有记录（替代 overview.fetch 对 usage/<hid>.jsonl.exists() 的检查）。"""
    migrate_usage()
    path = db_path()
    if not _readable_db(path):
        return False
    with _read_conn(path) as conn:
        row = conn.execute("SELECT 1 FROM usage WHERE host = ? LIMIT 1", (hid,)).fetchone()
    return row is not None


def row_attempt_id(row: Mapping[str, Any]) -> str | None:
    """任务尝试标识保存在 usage.payload，旧库与常驻机允许缺省。"""
    value = row.get("attempt_id")
    return value if isinstance(value, str) and value else None


def query_usage(
    *,
    host: str | None = None,
    hosts: list[str] | set[str] | tuple[str, ...] | None = None,
    exclude_host: str | None = None,
    project: str | None = None,
    projects: list[str] | set[str] | tuple[str, ...] | None = None,
    exclude_project: str | None = None,
    since_t: float | None = None,
    since_s: float | None = None,
    queue: str | None = None,
    ephemeral_only: bool = False,
    ephemeral_queue: str = "ephemeral",
    name: str | None = None,
    timeout_inst: str | None = None,
    attempt_id: str | None = None,
    require_root: bool = False,
    require_wait: bool = False,
    st_in: list[str] | set[str] | tuple[str, ...] | None = None,
    order_by: str | None = "id ASC",
) -> list[tuple[str, JsonRow]]:
    """usage 表统一复合索引查询入口（occupancy / sched_view / gpu_mine / _attempts / _hist_payload / disk / waits / ephemeral / queuectl 共用）。"""
    migrate_usage()
    path = db_path()
    if not _readable_db(path):
        return []
    clauses: list[str] = []
    params: list[str | float] = []
    if host is not None:
        clauses.append("host = ?")
        params.append(host)
    if hosts is not None:
        hlist = list(dict.fromkeys(hosts))
        if not hlist:
            return []
        qs = ",".join("?" for _ in hlist)
        clauses.append(f"host IN ({qs})")
        params.extend(hlist)
    if exclude_host is not None:
        clauses.append("host != ?")
        params.append(exclude_host)
    if project is not None:
        clauses.append("p = ?")
        params.append(project)
    if projects is not None:
        plist = list(dict.fromkeys(projects))
        if not plist:
            return []
        qs = ",".join("?" for _ in plist)
        clauses.append(f"p IN ({qs})")
        params.extend(plist)
    if exclude_project is not None:
        clauses.append("p != ?")
        params.append(exclude_project)
    if since_t is not None:
        clauses.append("t >= ?")
        params.append(since_t)
    if since_s is not None:
        clauses.append("s >= ?")
        params.append(since_s)
    if queue is not None:
        clauses.append("queue = ?")
        params.append(queue)
    elif ephemeral_only:
        clauses.append("(queue = ? OR accel != '' OR payload LIKE '%\"eph\":1%' OR payload LIKE '%\"eph\": 1%')")
        params.append(ephemeral_queue)
    if name is not None:
        clauses.append("n = ?")
        params.append(name)
    if timeout_inst is not None:
        clauses.append("timeout_inst = ?")
        params.append(timeout_inst)
    if require_root:
        clauses.append("root != ''")
    if require_wait:
        clauses.append("wait IS NOT NULL")
    if st_in is not None:
        slist = sorted({str(x) for x in st_in})
        if not slist:
            return []
        clauses.append(f"st IN ({','.join('?' for _ in slist)})")
        params.extend(slist)
    allowed_orders = {"id ASC", "id DESC", "t ASC, id ASC", "t DESC, id DESC", "s ASC, id ASC", "s DESC, id DESC"}
    ob = order_by if order_by in allowed_orders else "id ASC"
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order = f" ORDER BY {ob}" if order_by is not None else ""
    sql = f"SELECT host, payload FROM usage{where}{order}"
    with _read_conn(path) as conn:
        rows = conn.execute(sql, params).fetchall()
    out: list[tuple[str, JsonRow]] = []
    for h, raw in rows:
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict):
            if attempt_id and row_attempt_id(r) != attempt_id:
                continue
            if ephemeral_only and queue is None:
                if r.get("queue") != ephemeral_queue and not r.get("eph"):
                    continue
            out.append((str(h), r))
    return out


_UIDX: dict[str, tuple[CacheSignature, int, object]] = {}          # usage_index：索引名 → ((库身份, usage_del 代号), 已读到的最大 id, 调用方的索引对象)
USAGE_INDEX_LOCK = threading.RLock()    # 读 usage_index 返回的索引对象时持着它：下一次增量会原地改同一个对象


def usage_index(name: str, new: Callable[[], _Index], add: Callable[[_Index, list[tuple[int, str, JsonRow]]], None],
                *, any_keys: tuple[str, ...] = ()) -> _Index | None:
    """usage 表的增量索引（唯一实现，#609 的按文件索引搬到 SQLite 上）：按 name 缓存调用方自己的索引对象，只存定位（行 id）不存整行。
    表只插入时只把 id 比上次大的新行 [(id, 主机, 行)] 交给 add(idx, rows)（AUTOINCREMENT 的 id 单调，写事务串行，提交次序即 id 次序）；
    换了库（恢复、测试换状态目录）或按键删过中间的行（usage_del 代号变了：替换、重连修正）就 idx = new() 从头 add。
    按保留期删最旧的行不让索引失效：调用方挑行时自己按保留期截断，挑出的 id 取回时不在了（usage_rows_by_id 少了）就 usage_index_drop 后重挑。
    同名索引固定使用同一组 any_keys。只跳过肯定不含这些字段的行，转义键仍解码交给 add 判定。
    返回 idx，库还没建返回 None。"""
    migrate_usage()
    path = db_path()
    with USAGE_INDEX_LOCK:
        if not _readable_db(path):
            _UIDX.pop(name, None)
            return None
        with _read_conn(path) as conn:
            ver = (db_ident(conn) or (str(path),)) + _get_gens(conn, ("usage_del",))
            hit = _UIDX.get(name)
            if hit is not None and hit[0] == ver:
                last, idx = hit[1], cast(_Index, hit[2])
            else:
                last, idx = 0, new()
            cur = conn.execute("SELECT id, host, payload FROM usage WHERE id > ? ORDER BY id", (last,))
            rows: list[tuple[int, str, JsonRow]] = []
            markers = tuple(f'"{k}"' for k in any_keys)
            for rid, h, raw in cur:
                last = rid
                if markers and markers[0] not in raw and r"\u" not in raw and not any(m in raw for m in markers[1:]):
                    continue
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append((rid, str(h), r))
        if rows or hit is None or hit[2] is not idx:
            add(idx, rows)
        _UIDX[name] = (ver, last, idx)
        return idx


def usage_index_drop(name: str) -> None:
    """丢掉一个 usage_index（调用方按 id 取回时发现行不在了），下次从头建。"""
    with USAGE_INDEX_LOCK:
        _UIDX.pop(name, None)


def usage_rows_by_id(ids: Iterable[int | str]) -> dict[int, tuple[str, JsonRow]]:
    """按行 id 取回用量行：{id: (主机, 行)}，已删掉的不在里面（usage_index 挑出的行只取回这几行）。"""
    ids = sorted({int(i) for i in ids})
    path = db_path()
    if not ids or not _readable_db(path):
        return {}
    out: dict[int, tuple[str, JsonRow]] = {}
    with _read_conn(path) as conn:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            qs = ",".join("?" for _ in part)
            for rid, h, raw in conn.execute(f"SELECT id, host, payload FROM usage WHERE id IN ({qs})", part):
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out[int(rid)] = (str(h), r)
    return out


def colab_usage_projects(ephemeral_queue: str) -> set[str]:
    """查出存在 Colab 临时用量历史的项目集合（兼容推模式 queue == ephemeral_queue 与临时 Agent 模式 eph=1，#739）。"""
    migrate_usage()
    path = db_path()
    if not _readable_db(path):
        return set()
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT host, p, queue, accel, payload FROM usage "
            "WHERE p != '' AND (queue = ? OR accel != '' OR payload LIKE '%\"eph\":1%' OR payload LIKE '%\"eph\": 1%')",
            (ephemeral_queue,),
        ).fetchall()
    out: set[str] = set()
    for h, p, q, accel, raw in rows:
        ps = str(p or "").strip()
        if not ps:
            continue
        is_eph_row = (q == ephemeral_queue)
        if not is_eph_row:
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(r, dict) or not r.get("eph"):
                continue
        if str(h or "").lower().startswith("colab") or bool(accel):
            out.add(ps)
    return out


# ==============================================================================
# history 读写、原子替换与清理
# ==============================================================================

def read_history(project: str, *, since: float = 0.0, legacy_path: Path | None = None) -> list[JsonRow]:
    """按 (project, t ASC, id ASC) 复合索引读取项目采样历史（若存在旧 history.jsonl 则先自动一次性无损导入）。"""
    migrate_history(project, legacy_path=legacy_path)
    path = db_path()
    if not _readable_db(path):
        return []
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT payload FROM history WHERE project = ? AND t >= ? ORDER BY t ASC, id ASC",
            (project, since),
        ).fetchall()
    out: list[JsonRow] = []
    for (raw,) in rows:
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def append_history(
    project: str,
    rows: list[JsonRow],
    *,
    keep_s: float | None = None,
    t: float = 0.0,
    legacy_path: Path | None = None,
) -> int:
    """增量追加项目采样点到 history 表，并按保留期索引裁剪过期行（零全文件重写）。"""
    migrate_history(project, legacy_path=legacy_path)
    if not rows:
        return 0
    batch: list[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        batch.append(_history_params(project, r))
    if not batch:
        return 0
    path = db_path()
    with _write_tx(path) as conn:
        conn.executemany(
            _HISTORY_INSERT,
            batch,
        )
        if keep_s is not None:
            conn.execute("DELETE FROM history WHERE project = ? AND t < ?", (project, t - keep_s))
        _bump_gen(conn, "history")
    return len(batch)


def replace_history(project: str, rows: list[JsonRow]) -> int:
    """单事务原子替换指定项目的 history 行（供 collect._maybe_compact_history 保真压实使用）。"""
    batch: list[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        batch.append(_history_params(project, r))
    path = db_path()
    with _write_tx(path) as conn:
        conn.execute("DELETE FROM history WHERE project = ?", (project,))
        if batch:
            conn.executemany(
                _HISTORY_INSERT,
                batch,
            )
        _bump_gen(conn, "history")
    return len(batch)


def delete_history(project: str, *, host: str | None = None) -> int:
    """删除指定项目（或该项目下指定主机）的 history 行（供 projects.delete 使用）。"""
    path = db_path()
    if not path.is_file():
        return 0
    with _write_tx(path) as conn:
        if host is None:
            cur = conn.execute("DELETE FROM history WHERE project = ?", (project,))
        else:
            cur = conn.execute("DELETE FROM history WHERE project = ? AND host = ?", (project, host))
        deleted = max(0, cur.rowcount)
        if deleted > 0:
            _bump_gen(conn, "history")
    return deleted


# ==============================================================================
# 在线一致冷备、校验恢复与诊断统计（sqlite3.backup）
# ==============================================================================

def backup_to(dest: Path, *, src: Path | None = None) -> bool:
    """使用 sqlite3.backup() 在线一致导出单文件冷备副本（源库在 WAL 下持续写入时仍保证事务完整一致）。
    导出副本转回 DELETE 日志模式保证单文件自包含（无需 -wal/-shm）；源库不存在或尚未建表返回 False，成功返回 True。"""
    source = src or db_path()
    if not source.is_file():
        return False
    with contextlib.ExitStack() as stack:
        src_conn = stack.enter_context(contextlib.closing(_open_conn(source, readonly=True)))
        if not src_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            return False
        _create_private_file(dest)
        dst_conn = stack.enter_context(contextlib.closing(sqlite3.connect(dest, timeout=_BUSY_TIMEOUT_MS / 1000.0)))
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode = DELETE")
        dst_conn.commit()
    _chmod_private(dest)
    return True


def check_db_file(path: Path) -> None:
    """校验 SQLite 备份文件完整性（PRAGMA quick_check），损坏时抛 ValueError。"""
    _require_sqlite_version()
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("SQLite 数据库文件为空或缺失")
    try:
        with contextlib.closing(_open_conn(path, readonly=True)) as conn:
            res = conn.execute("PRAGMA quick_check").fetchall()
        if not res or any(str(r[0]).lower() != "ok" for r in res):
            raise ValueError(f"SQLite 完整性校验失败：{res[:3]}")
    except sqlite3.Error as e:
        raise ValueError(f"SQLite 数据库无法读取：{e}") from e


def restore_from(src: Path, dest: Path | None = None) -> None:
    """先校验源备份库，再经 sqlite3.backup() 一致恢复到全新目标路径并启用 WAL 与 0o600 权限。
    恢复时本机身份尚未写回，保留源版本，等接管后首次写入再升级。
    为防误覆盖正在使用的活库，目标文件若已存在直接抛 FileExistsError（调用方须先挪走旧状态目录）。"""
    _require_sqlite_version()
    check_db_file(src)
    target = dest or db_path()
    if target.exists():
        raise FileExistsError(f"目标 SQLite 数据库已存在，禁止直接覆盖活库：{target}")
    close_all(target)
    _create_private_file(target)
    # 清理目标旁可能残留的旧附属文件
    for suffix in ("-wal", "-shm", "-journal"):
        p_side = target.with_name(target.name + suffix)
        if p_side.exists():
            p_side.unlink(missing_ok=True)
    with contextlib.closing(_open_conn(src, readonly=True)) as src_conn, \
            contextlib.closing(sqlite3.connect(target, timeout=_BUSY_TIMEOUT_MS / 1000.0)) as dst_conn:
        src_conn.backup(dst_conn)
        _enable_wal(dst_conn)
        dst_conn.execute("PRAGMA synchronous = NORMAL")
        dst_conn.commit()
    _chmod_private(target)


def stats(root: Path | None = None) -> StoreStats:
    """只读返回 SQLite 混合存储诊断摘要（供 deploy._diag_caches，绝不暴露任何业务正文或凭据）。"""
    path = db_path(root)
    if not path.is_file():
        return {"exists": False, "db_bytes": 0, "wal_bytes": 0, "journal_mode": None, "rows": {t: 0 for t in _TABLES}, "event_kinds": {}, "event_kinds_total": 0}
    try:
        db_b = path.stat().st_size
    except OSError:
        db_b = 0
    wal = path.with_name(path.name + "-wal")
    try:
        wal_b = wal.stat().st_size if wal.is_file() else 0
    except OSError:
        wal_b = 0
    mode = None
    counts = {t: 0 for t in _TABLES}
    kinds: dict[str, int] = {}
    total = 0
    try:
        conn = _open_conn(path, readonly=True)
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            mode = str(row[0]).lower() if row and row[0] else None
            for tb, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"):
                quoted = tb.replace('"', '""')
                counts[tb] = conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
            for kind, n in conn.execute("SELECT kind, COUNT(*) AS n FROM events GROUP BY kind ORDER BY n DESC, kind"):
                total += 1
                if total <= DIAG_MAX_ITEMS:
                    kinds[kind] = n
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return {"exists": True, "db_bytes": db_b, "wal_bytes": wal_b, "journal_mode": mode, "rows": counts,
            "event_kinds": kinds, "event_kinds_total": total}
