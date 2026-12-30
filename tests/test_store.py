"""内置 SQLite（WAL）混合存储专项测试（#511）：
覆盖 Schema/WAL/复合索引查询计划、历史 JSONL 一次性无损迁移与崩溃幂等、
高并发读写与唯一键去重、流式 2 路归并/多用户双序防串缓存、
sqlite3.backup() 在线一致冷备与恢复（含坏库拦截与旧纯 JSONL 冷备自动迁移）、
Windows 句柄释放及 Python 3.8 worker 兼容红线。
"""
from __future__ import annotations

import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import io
import json
import multiprocessing
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import sys

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures  # noqa: E402

from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402
from labmon import lease as LS, util  # noqa: E402
from labmon import backup as BK  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as Q  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows: list[dict], *, trailing_garbage: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + trailing_garbage
    path.write_text(text, encoding="utf-8")


def _explain(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


class _IsolatedStoreCase:
    def setUp(self):
        # 保留严格的目录清理，Windows 上 SQLite 句柄泄漏应直接报错。
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hosts_file = self.d / "hosts.toml"
        self.hosts_file.write_text(
            '[[hosts]]\nid = "h1"\nlabel = "主机一"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
            '[[hosts]]\nid = "h2"\nlabel = "主机二"\nssh = "u@203.0.113.11"\nworker_home = "/data/labmon"\n',
            encoding="utf-8",
        )
        self.enterContext(mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        }))
        self.addCleanup(DB.close_all)


class StoreSchemaAndIndexPlanTest(_IsolatedStoreCase, MediumTest):
    """Schema、WAL 模式、复合索引命中（EXPLAIN QUERY PLAN）与空目录零建库。"""

    def test_usage_rev_is_readonly_and_tracks_external_writes(self):
        empty = DB.usage_rev()
        self.assertFalse(DB.db_path().exists())
        DB.keep_usage("h1", [{"s": 1, "t": 60, "n": "j", "p": "task"}], t=60)
        initial = DB.usage_rev()
        self.assertNotEqual(initial, empty)
        with sqlite3.connect(DB.db_path()) as conn:
            conn.execute("INSERT INTO usage(host,s,t,n,payload) VALUES ('h1',2,61,'j2','{}')")
            plan = _explain(conn, "SELECT host,payload FROM usage WHERE host IN (?,?) AND t >= ?", ("h1", "h2", 0))
            self.assertIn("idx_usage_host_t", plan)
            self.assertNotIn("TEMP B-TREE", plan)
        conn.close()
        changed = DB.usage_rev()
        self.assertNotEqual(changed, initial)
        with mock.patch.object(DB, "_read_conn", side_effect=sqlite3.OperationalError()):
            self.assertEqual(DB.usage_rev(), empty)
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "other")}):
            self.assertNotEqual(DB.usage_rev(), empty)
        self.assertEqual(DB.usage_rev(), changed)
        DB.close_all()
        DB.db_path().rename(self.d / "old.db")
        DB.keep_usage("h1", [{"s": 1, "t": 60, "n": "j", "p": "task"}], t=60)
        self.assertNotEqual(DB.usage_rev(), initial)

    def test_empty_state_does_not_create_db_and_stats_clean(self):
        self.assertFalse(DB.db_path().exists())
        st = DB.stats()
        self.assertFalse(st["exists"])
        self.assertEqual(st["rows"], {"events": 0, "hostlog": 0, "usage": 0, "history": 0})
        self.assertEqual(RC.records(), [])
        self.assertEqual(DB.query_usage(), [])
        self.assertEqual(DB.read_history("proj-none"), [])
        self.assertFalse(DB.db_path().exists(), "只读空库不得凭空创建 labmon.db")

    def test_wal_mode_foreign_keys_and_composite_index_plans(self):
        now = 1_750_000_000.0
        RC.log_events([
            {"kind": "report", "report_id": "R-1", "reporter": "amy", "msg": "报告1"},
            {"kind": "report_triage", "report_id": "R-1", "status": "accepted", "by": "boss", "msg": "已采纳"},
            {"kind": "config", "hosts": ["h1", "h2"], "who": "boss", "msg": "改配置"},
            {"kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "全局暂停"},
            {"kind": "session_notify", "to": "amy", "project": "p1", "sent": True, "msg": "已通知"},
        ], t=now)
        DB.keep_hostlog("h1", [{"t": now - 10, "kind": "wait", "project": "p1", "msg": "等卡"}], t=now, keep_s=86400)
        DB.keep_usage("h1", [
            {"s": now - 300, "t": now - 60, "n": "j1", "p": "p1", "root": "/r", "queue": "q.txt", "g": ["G0"], "gi": [0], "st": "done", "u": 85.0},
            {"s": now - 200, "t": now - 30, "n": "c1", "p": "p2", "root": "ephemeral/c1", "queue": "__ephemeral__", "g": ["G0"], "gi": [0], "st": "done"},
        ], keep_s=86400 * 30, t=now)
        DB.append_history("p1", [{"t": now - 120, "host": "h1", "ok": True, "util": [60.0]}], keep_s=86400, t=now)

        st = DB.stats()
        self.assertTrue(st["exists"])
        self.assertEqual(st["journal_mode"], "wal")
        core = {"events": 5, "hostlog": 1, "usage": 2, "history": 1}
        self.assertEqual({table: st["rows"][table] for table in core}, core)
        for table in ("store_meta", "event_hosts", "project_totals"):
            self.assertIn(table, st["rows"])
        self.assertEqual(st["event_kinds"], {"report": 1, "report_triage": 1, "config": 1, "override": 1, "session_notify": 1})
        self.assertEqual(st["event_kinds_total"], 5)

        # 验证关键查询全部命中复合索引，无全表 SCAN；且 events / hostlog 不含固化派生列 cat
        conn = sqlite3.connect(str(DB.db_path()))
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
            hl_cols = {r[1] for r in conn.execute("PRAGMA table_info(hostlog)").fetchall()}
            self.assertNotIn("cat", ev_cols, "events 表不得写入固化派生列 cat")
            self.assertNotIn("cat", hl_cols, "hostlog 表不得写入固化派生列 cat")
            checks = [
                ("SELECT payload FROM events WHERE t >= ? ORDER BY t DESC, id DESC LIMIT 10", (now - 3600,), "idx_events_t"),
                ("SELECT payload FROM events WHERE kind IN ('report') AND t >= ? ORDER BY t DESC, id DESC", (now - 3600,), "idx_events_kind_t"),
                ("SELECT payload FROM events WHERE kind = 'report' AND report_id = ? ORDER BY id DESC LIMIT 1", ("R-1",), "idx_events_report_id"),
                ("SELECT payload FROM events WHERE kind = 'notify' AND to_user = ? AND t >= ?", ("amy", now - 86400), "idx_events_to_user"),
                ("SELECT e.payload FROM event_hosts eh JOIN events e ON e.id = eh.event_id WHERE eh.host = ? AND eh.t >= ? ORDER BY eh.t DESC", ("h1", now - 3600), "idx_event_hosts_host_t"),
                ("SELECT payload FROM hostlog WHERE host = ? AND t >= ? ORDER BY t DESC, id DESC", ("h1", now - 3600), "idx_hostlog_host_t"),
                ("SELECT payload FROM hostlog WHERE kind IN ('wait') AND t >= ? ORDER BY t DESC, host DESC, id DESC", (now - 3600,), "idx_hostlog_kind_t"),
                ("SELECT host, payload FROM usage WHERE host = ? AND t >= ? ORDER BY t ASC", ("h1", now - 3600), "idx_usage_host_t"),
                ("SELECT host, payload FROM usage WHERE p = ? AND t >= ?", ("p1", now - 3600), "idx_usage_project_t"),
                ("SELECT DISTINCT p FROM usage WHERE queue = ? AND p IS NOT NULL", ("__ephemeral__",), "idx_usage_queue_t"),
                ("SELECT payload FROM history WHERE project = ? AND t >= ? ORDER BY t ASC, id ASC", ("p1", now - 3600), "idx_history_project_t"),
            ]
            for sql, params, expected_idx in checks:
                plan = _explain(conn, sql, params)
                self.assertIn(expected_idx, plan, f"查询未命中预期索引 {expected_idx}：{plan}\nSQL: {sql}")
        finally:
            conn.close()

    def test_dynamic_event_kinds_cat_filter_for_events_and_hostlog(self):
        """P2-1 回归：先写入未知 kind 到 events 与 hostlog，后续 EVENT_KINDS 新增映射归为 disk 时，
        cat='disk'（含与不含 out_cats）必须同时查出两条且与 out_cats 计数一致，cat='queue' 返回 0 条。"""
        now = 1_750_005_000.0
        RC.log_events([{"kind": "future_disk_ev", "host": "h1", "msg": "未来事件-events"}], t=now)
        DB.keep_hostlog("h1", [{"t": now - 5, "kind": "future_disk_ev", "msg": "未来事件-hostlog"}], t=now, keep_s=86400)

        # 未登记前：默认归入 queue
        self.assertEqual(len(RC.records(cat="queue")), 2)
        self.assertEqual(len(RC.records(cat="disk")), 0)

        # 后续版本 EVENT_KINDS 新增该 kind 映射为 disk
        with mock.patch.dict(RC.EVENT_KINDS, {"future_disk_ev": ("未来盘事件", "warn", "disk")}):
            cats: Counter = Counter()
            rows_with_cats = RC.records(cat="disk", out_cats=cats)
            rows_fast = RC.records(cat="disk")
            self.assertEqual(len(rows_with_cats), 2)
            self.assertEqual(cats["disk"], 2)
            self.assertEqual(len(rows_fast), 2, "不带 out_cats 的 SQLite 索引路径也必须命中动态新增的 disk 分类")
            self.assertEqual([r["msg"] for r in rows_fast], [r["msg"] for r in rows_with_cats])
            self.assertEqual(RC.records(cat="queue"), [], "重分类为 disk 后不得在 queue 分类残留")
            self.assertEqual(RC.records(cat="no_such_cat"), [])


def _create_v1(path):
    """沿用升级前的完整建表语句，构造带有原表数据和代号的旧库。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        for stmt in DB._DDL:
            conn.execute(stmt)
        conn.execute("INSERT INTO store_meta VALUES ('schema_version', '1')")
        conn.executemany("INSERT INTO store_meta VALUES (?, '7')", [(f"gen_{table}",) for table in DB._TABLES])
        DB._insert_event_row(conn, {"t": 1, "host": "h1", "msg": "原记录"})
        conn.execute(DB._HOSTLOG_INSERT, DB._hostlog_params("h1", {"t": 2, "msg": "原日志"}))
        conn.execute(DB._USAGE_INSERT, DB._usage_params("h1", {"s": 1, "t": 2, "n": "任务"}))
        conn.execute(DB._HISTORY_INSERT, DB._history_params("p1", {"t": 2, "host": "h1"}))


def _schema_state(path):
    with closing(sqlite3.connect(path)) as conn:
        version = conn.execute("SELECT val FROM store_meta WHERE key='schema_version'").fetchone()
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='host_cursors'").fetchone()
        return version[0] if version else None, bool(table)


class SchemaUpgradeTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        self.path = DB.db_path()

    def test_new_upgrade_missing_version_and_reopen(self):
        with mock.patch.object(DB, "backup_to", side_effect=AssertionError("初始化不得递归冷备")):
            for case in ("新库", "旧库", "缺版本行"):
                with self.subTest(case=case):
                    path = self.tmp / case
                    if case != "新库":
                        _create_v1(path)
                        if case == "缺版本行":
                            with closing(sqlite3.connect(path)) as c, c:
                                c.execute("DELETE FROM store_meta WHERE key='schema_version'")
                    for _ in range(2):
                        DB._ensure_db(path)
                        DB.close_all(path)
                        self.assertEqual(_schema_state(path), (str(DB.SCHEMA_VERSION), True))
                    with closing(sqlite3.connect(path)) as c:
                        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        self.assertTrue(set(DB._TABLES) | {"event_hosts", "store_meta"} <= tables)
                        self.assertEqual(DB._get_gens(c, DB._TABLES), (0 if case == "新库" else 7,) * 4)
                        c.execute("INSERT INTO host_cursors(host,stream) VALUES ('h1','events')")
                        self.assertEqual(c.execute("SELECT * FROM host_cursors").fetchone(), ("h1", "events", "", 0, 0., "{}"))

    def test_v5_members_remain_active_and_backup_contains_invites(self):
        from labmon import colabpool as pools
        with mock.patch.object(DB, "SCHEMA_VERSION", 5):
            with DB.colab_write_tx("构造旧库") as db:
                db.execute("INSERT INTO colab_pools(pool_id,owner) VALUES('colab:alpha','alpha')")
                db.execute("INSERT INTO colab_pool_members VALUES('colab:alpha','beta','member',10,'alpha')")
        DB.close_all()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertTrue(pools.is_member("colab:alpha", "beta"))
            self.assertEqual(pools.invitations("beta"), [])
            self.assertEqual(_schema_state(self.path)[0], "5")
        with DB.colab_write_tx("升级") as db:
            db.execute("INSERT INTO colab_pool_invites VALUES('i','colab:alpha','gamma','alpha',11)")
        self.assertTrue(pools.is_member("colab:alpha", "beta"))
        self.assertFalse(pools.is_member("colab:alpha", "gamma"))
        DB.close_all()
        DB._ensure_db(self.path)
        self.assertEqual(_schema_state(self.path)[0], str(DB.SCHEMA_VERSION))
        dest = Path(self.tmp) / "upgraded.db"
        self.assertTrue(DB.backup_to(dest))
        with closing(sqlite3.connect(dest)) as db:
            self.assertEqual(db.execute("SELECT invite_id FROM colab_pool_invites").fetchall(), [("i",)])
            self.assertEqual(db.execute("SELECT user FROM account_google").fetchall(), [])

    def test_v12_maintenance_on_primary_only(self):
        with mock.patch.object(DB, "SCHEMA_VERSION", 12):
            DB.append_events([dict(t=1, kind="config", msg="原记录")])
        DB.close_all()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertEqual(DB.maintenance_rows(operation_id="operation-a"), [])
            self.assertEqual(_schema_state(self.path)[0], "12")
        item = dict(operation_id="operation-a", result="in_progress", notification="pending", wake="pending")
        self.assertTrue(DB.save_maintenance(item, reserve=True))
        self.assertFalse(DB.save_maintenance(item, reserve=True))
        self.assertEqual(_schema_state(self.path)[0], str(DB.SCHEMA_VERSION))
        self.assertEqual(DB.maintenance_rows(operation_id="operation-a"), [item])

    def test_v11_wait_rollup_on_primary_only(self):
        rows = [dict(kind="wait", t=100 + i, name=f"j{i}", root="/r", queue="q", why="等卡") for i in range(3)]
        with mock.patch.object(DB, "SCHEMA_VERSION", 11):
            DB.keep_hostlog("h1", rows, t=103)
        DB.close_all()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertEqual(len(RC.records(host="h1")), 3)
            self.assertEqual(_schema_state(self.path)[0], "11")
        DB.keep_hostlog("h1", [], t=2 * 86400, keep_s=30 * 86400)
        self.assertEqual(_schema_state(self.path)[0], str(DB.SCHEMA_VERSION))
        row, = RC.records(host="h1")
        self.assertEqual((row["first_t"], row["t"], row["n"], row["sample_name"]), (100, 102, 3, "j2"))
        DB.close_all()
        self.assertEqual(DB.keep_hostlog("h1", rows, t=2 * 86400, keep_s=30 * 86400), 0)

    def test_v10_account_google_upgrades_drive_auth_at(self):
        with mock.patch.object(DB, "SCHEMA_VERSION", 10):
            with DB.colab_write_tx("构造 v10 账号邮箱表") as db:
                db.execute("INSERT INTO account_google(user, google_email, revision, updated_at) VALUES ('alice', 'alice@example.test', 2, 100.0)")
                self.assertFalse(DB.has_account_drive_auth(db))
        DB.close_all()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertIsNone(U.get_drive_auth_at("alice"))
            self.assertEqual(_schema_state(self.path)[0], "10")
        with DB.colab_write_tx("升级至 v11") as db:
            self.assertTrue(DB.has_account_drive_auth(db))
            self.assertEqual(db.execute("SELECT google_email, revision, drive_auth_at FROM account_google WHERE user='alice'").fetchone(),
                             ("alice@example.test", 2, None))
            db.execute("UPDATE account_google SET drive_auth_at=1234.5 WHERE user='alice'")
        self.assertEqual(U.get_drive_auth_at("alice"), 1234.5)

    def test_v6_colab_queue_readonly_then_upgrade(self):
        from labmon import colabpool as pools
        with mock.patch.object(DB, "SCHEMA_VERSION", 6):
            with DB.colab_write_tx("构造旧队列") as db:
                db.execute("INSERT INTO colab_pools(pool_id,owner) VALUES('colab:alpha','alpha')")
                db.execute("INSERT INTO colab_queues(pool_id,project,jobs_name) VALUES('colab:alpha','demo','jobs.txt')")
                self.assertFalse(DB.has_queue_gpu(db))
        DB.close_all()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertIsNone(pools.queue_ls(None, "demo")[0]["gpu"])
            self.assertEqual(_schema_state(self.path)[0], "6")
        with DB.colab_write_tx("队列升级") as db:
            self.assertTrue(DB.has_queue_gpu(db))
            self.assertEqual(db.execute("SELECT jobs_name,default_gpu FROM colab_queues").fetchall(), [("jobs.txt", None)])

    def test_v6_reparse_only_unreserved_queued_jobs(self):
        import json
        from labmon.colab_pool.model import job_targets
        state = {"grab": {"tasks": [{"id": "t", "job_id": 4, "status": "submitting",
                                    "attempt": {"op_id": "new", "first_delivered_at": 1}}],
                          "warm_cards": {"demo": {"state": "launching", "job_id": 5}}}}
        with mock.patch.object(DB, "SCHEMA_VERSION", 6):
            with DB.colab_write_tx("构造旧任务与在途申请") as db:
                db.execute("INSERT INTO colab_pools(pool_id,owner,provider_state) VALUES('colab:a','a',?)", (json.dumps(state),))
                db.execute("INSERT INTO colab_queues(pool_id,project,jobs_name) VALUES('colab:a','demo','jobs.txt')")
                for idx, status in enumerate(("queued", "queued", "running", "queued", "queued", "failed", "queued", "queued", "queued"), 1):
                    hint = {1: "gpu=L4,A100", 7: "vram=bad", 8: "gpu=l4,A100,L4", 9: "gpu=L4,CPU"}.get(idx, "ngpu=0")
                    cmd = f"echo 'gpus=2' # {hint}"
                    db.execute("""INSERT INTO colab_jobs(queue_id,pool_id,project,name,line,cmd,status,hints_json,gpu_n)
                                VALUES(1,'colab:a','demo',?,?,?,?,?,2)""",
                               (str(idx), f"{idx}|{cmd}", cmd, status, '{"ngpu":2}'))
                db.execute("""INSERT INTO colab_attempts(attempt_id,job_id,pool_id,project,job_name,status,start_ts)
                            VALUES('old',6,'colab:a','demo','6','failed',10)""")
        DB.close_all()
        with DB.colab_write_tx("核对升级结果") as db:
            rows = db.execute("SELECT gpu_n,hints_json FROM colab_jobs ORDER BY job_id").fetchall()
            self.assertEqual([r[0] for r in rows[:6]], [1, 0, 2, 2, 2, 2])
            self.assertEqual(json.loads(rows[0][1])["gpu"], "L4,A100")
            self.assertIn("invalid_resources", json.loads(rows[6][1]))
            allowed = [dict(accel=a, high_mem=False) for a in ("A100", "L4")]
            self.assertEqual(job_targets(json.loads(rows[7][1]), allowed)[0], allowed[::-1])
            self.assertEqual(job_targets(json.loads(rows[8][1]), allowed)[0], [])
            self.assertEqual(json.loads(db.execute("SELECT provider_state FROM colab_pools").fetchone()[0]), state)
            self.assertEqual(tuple(db.execute("SELECT status,start_ts FROM colab_attempts").fetchone()), ("failed", 10))

    def test_v6_release_launch_reservation_reparses_queue_default(self):
        import json
        from labmon.colab_pool import model, pools
        state = {"grab": {"warm_cards": {"demo": {"state": "launching", "pending_job": {"job_id": 1}}}}}
        with mock.patch.object(DB, "SCHEMA_VERSION", 6):
            with DB.colab_write_tx("构造旧预约") as db:
                db.execute("INSERT INTO colab_pools(pool_id,owner,provider_state) VALUES('colab:a','a',?)", (json.dumps(state),))
                db.execute("INSERT INTO colab_queues(pool_id,project,jobs_name) VALUES('colab:a','demo','jobs.txt')")
                db.execute("""INSERT INTO colab_jobs(queue_id,pool_id,project,name,line,cmd,status,hints_json,gpu_n)
                            VALUES(1,'colab:a','demo','a','a|true','true','queued','{}',2)""")
        DB.close_all()
        with DB.colab_write_tx("解除启动预约") as db:
            self.assertEqual(db.execute("SELECT gpu_n FROM colab_jobs").fetchone()[0], 2)
            db.execute("UPDATE colab_queues SET default_gpu='CPU'")
            ps, grab = pools._pool_grab(db.execute(pools._POOL_SELECT).fetchone())
            grab["warm_cards"].clear()
            model._save_grab_in_tx(db, "colab:a", ps, grab, 10)
            n, raw = db.execute("SELECT gpu_n,hints_json FROM colab_jobs").fetchone()
            self.assertEqual((n, json.loads(raw)["gpu"]), (0, "CPU"))

    def test_v1_reader_keeps_all_audits_after_code_rollback(self):
        _create_v1(self.path)
        schema = (
            "SELECT name,sql,rootpage FROM sqlite_master WHERE tbl_name NOT IN ("
            "'host_cursors', 'project_totals', 'project_host_totals', 'usage', "
            "'account_google', 'colab_pool_invites', 'colab_drive_shares', 'colab_retired_owner_dirs', "
            "'colab_public_shares', 'colab_public_roots', 'colab_all_shares', 'colab_public_refs', 'colab_public_submissions', "
            "'colab_pools', 'colab_pool_members', 'colab_queues', 'colab_jobs', "
            "'colab_attempts', 'colab_leases', 'colab_cu_ledger') ORDER BY name"
        )
        with closing(sqlite3.connect(self.path)) as c:
            before = c.execute(schema).fetchall()
        events = [{"t": 10 + i, "kind": "config", "hosts": ["h1", "h2"], "msg": f"审计{i}"} for i in range(20)]
        logs = [{"t": 40 + i, "kind": "wait", "msg": f"日志{i}"} for i in range(20)]
        DB.append_events(events)
        DB.keep_hostlog("h1", logs, t=60)
        DB.close_all()
        self.assertEqual(_schema_state(self.path), (str(DB.SCHEMA_VERSION), True))
        # 模拟切回旧程序，只按原表和倒排索引查，既不恢复快照也不清游标表。
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as c:
            added = {"maintenance_ops": "table", "idx_maintenance_pending": "index", "idx_events_maintenance": "index",
                     "wait_seen": "table", "idx_hostlog_wait_raw": "index", "skip_compacted_wait": "trigger"}
            after = c.execute(schema).fetchall()
            self.assertEqual([r for r in after if r[0] not in added], before)
            self.assertEqual({name: kind for name, kind in c.execute("SELECT name,type FROM sqlite_master")
                              if name in added}, added)
            for table, expected in (("events", [{"t": 1, "host": "h1", "msg": "原记录"}, *events]),
                                    ("hostlog", [{"t": 2, "msg": "原日志"}, *logs])):
                self.assertEqual([json.loads(r[0]) for r in c.execute(f"SELECT payload FROM {table} ORDER BY id")], expected)
            self.assertEqual(c.execute("SELECT count(*) FROM event_hosts WHERE host='h2'").fetchone(), (len(events),))
            self.assertEqual(c.execute("SELECT host,n FROM usage").fetchall(), [("h1", "任务")])
            self.assertEqual(c.execute("SELECT project,host FROM history").fetchall(), [("p1", "h1")])

    def test_readonly_v1_and_future_version_never_initialize(self):
        _create_v1(self.path)
        for version in ("1", str(DB.SCHEMA_VERSION + 1)):
            with closing(sqlite3.connect(self.path)) as c, c:
                c.execute("UPDATE store_meta SET val=? WHERE key='schema_version'", (version,))
            with mock.patch.object(DB, "_ensure_db", side_effect=AssertionError("只读不能初始化")):
                with DB._read_conn(self.path) as c:
                    self.assertEqual(c.execute("PRAGMA query_only").fetchone(), (1,))
                    with self.assertRaises(sqlite3.OperationalError):
                        c.execute("PRAGMA query_only=OFF")
                        c.execute("DELETE FROM events")
                    c.execute("PRAGMA query_only=ON")
                self.assertEqual(len(RC.records()), 2)
                self.assertTrue(DB.has_usage("h1"))
                self.assertEqual(len(DB.read_history("p1")), 1)
                self.assertIsNone(DB.get_cursor("h1", "events"))
                self.assertTrue(DB.backup_to(self.tmp / f"copy-{version}.db"))
            DB.close_all()
            self.assertEqual(_schema_state(self.path), (version, False))
        DB._ensure_db(self.path)
        self.assertEqual(_schema_state(self.path), (str(DB.SCHEMA_VERSION + 1), False))

    def test_readonly_database_with_pending_legacy_file(self):
        _create_v1(self.path)
        pending = ST.state_dir() / "events.jsonl"
        _write_jsonl(pending, [{"t": 10, "msg": "待迁入"}])
        self.path.chmod(0o400)
        try:
            # 特权 CI 进程可写 0400 文件，显式模拟其余进程看到的访问权限。
            with mock.patch.object(os, "access", return_value=False), \
                    mock.patch.object(DB, "_ensure_db", side_effect=AssertionError("只读文件不得升级")):
                self.assertEqual(len(RC.records()), 2)
                self.assertTrue(pending.exists())
                self.assertTrue(DB.backup_to(self.tmp / "copy.db"))
        finally:
            self.path.chmod(0o600)
        self.assertEqual(_schema_state(self.path), ("1", False))

    @unittest.skipIf(os.name == "nt", "Windows 的 chmod 无法设置只读目录")
    def test_readonly_directory_without_wal_sidecars(self):
        _create_v1(self.path)
        root = self.path.parent
        before = self.path.read_bytes()
        self.assertEqual(list(root.iterdir()), [self.path])
        self.path.chmod(0o400)
        root.chmod(0o500)
        try:
            if os.access(root, os.W_OK):
                self.skipTest("当前用户仍有目录写权限")
            with self.assertRaisesRegex(sqlite3.OperationalError, "只读.*WAL"):
                DB.records_sig()
            self.assertEqual(list(root.iterdir()), [self.path])
            self.assertEqual(self.path.read_bytes(), before)
        finally:
            root.chmod(0o700)
            self.path.chmod(0o600)
        self.assertEqual(len(RC.records()), 2)

    def test_standby_audit_then_takeover(self):
        _create_v1(self.path)
        LS.set_marker(False, "备用")
        self.assertTrue(any(r["kind"] == "server" for r in RC.records()))
        with self.assertRaises(CF.ConfigError):
            DB.set_cursor("h1", "events", offset=10)
        self.assertEqual(_schema_state(self.path), ("1", False))
        LS.set_marker(True, "接管")
        self.assertEqual(_schema_state(self.path), (str(DB.SCHEMA_VERSION), True))
        LS.set_marker(False, "再次转备")
        with self.assertRaises(CF.ConfigError):
            DB.delete_host_cursors("h1")

    def test_standby_restores_v1_and_defers_legacy_import_until_takeover(self):
        src = self.tmp / "archive.db"
        _create_v1(src)
        DB.restore_from(src)
        self.assertEqual(_schema_state(self.path), ("1", False))
        LS.set_marker(False, "恢复")
        old = ST.state_dir() / "usage" / "h2.jsonl"
        _write_jsonl(old, [{"s": 1, "t": 2, "n": "待迁入"}])
        with mock.patch.object(DB, "_write_tx", side_effect=AssertionError("备用查询不得写库")):
            self.assertTrue(DB.has_usage("h1"))
            self.assertFalse(DB.has_usage("h2"))
        self.assertTrue(old.exists())
        self.assertEqual(_schema_state(self.path), ("1", False))
        LS.set_marker(True, "接管")
        self.assertTrue(DB.has_usage("h2"))
        self.assertFalse(old.exists())
        self.assertEqual(_schema_state(self.path), (str(DB.SCHEMA_VERSION), True))

    def test_empty_file_left_by_failed_creation_does_not_break_queries(self):
        self.path.touch()
        self.assertEqual(RC.records(), [])
        self.assertEqual(DB.query_usage(), [])
        self.assertEqual(DB.read_history("p1"), [])
        self.assertIsNone(DB.get_cursor("h1", "events"))
        self.assertEqual(self.path.stat().st_size, 0)
        DB.append_events([{"t": 1, "kind": "config", "msg": "重试"}])
        self.assertEqual(len(RC.records()), 1)

    def test_full_disk_rolls_back_ddl_and_allows_retry(self):
        _create_v1(self.path)
        real = DB._open_conn

        def full(path, **kwargs):
            conn = real(path, **kwargs)
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count={pages}")
            return conn

        with mock.patch.object(DB, "_open_conn", full), self.assertRaises(sqlite3.OperationalError) as cm:
            DB._ensure_db(self.path)
        self.assertEqual(cm.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(_schema_state(self.path), ("1", False))
        DB._ensure_db(self.path)
        self.assertEqual(_schema_state(self.path), (str(DB.SCHEMA_VERSION), True))

    def test_ignored_version_write_rolls_back_new_table(self):
        _create_v1(self.path)
        with closing(sqlite3.connect(self.path)) as c:
            c.execute("CREATE TRIGGER skip_version BEFORE UPDATE ON store_meta WHEN old.key='schema_version' "
                      "BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(RuntimeError):
            DB._ensure_db(self.path)
        self.assertEqual(_schema_state(self.path), ("1", False))

    def test_cursor_key_update_and_delete(self):
        self.assertIsNone(DB.get_cursor("h1", "events"))
        self.assertFalse(self.path.exists())
        with util.freeze_clock(123.5):
            DB.set_cursor("h1", "events", inode="3:8", offset=11, meta={"轮次": 2})
        self.assertEqual(DB.get_cursor("h1", "events"),
                         {"inode": "3:8", "offset": 11, "updated_at": 123.5, "meta": {"轮次": 2}})
        DB.set_cursor("h1", "events", inode="4", offset=1)
        DB.set_cursor("h1", "usage", offset=5)
        DB.set_cursor("h2", "events", offset=6)
        self.assertEqual(DB.get_cursor("h1", "events")["offset"], 1)
        self.assertEqual(DB.delete_host_cursors("h1"), 2)
        self.assertIsNone(DB.get_cursor("h1", "usage"))
        self.assertEqual(DB.delete_host_cursors("h1"), 0)
        self.assertEqual(DB.get_cursor("h2", "events")["offset"], 6)

    def test_external_connection_must_have_an_active_transaction(self):
        DB._ensure_db(self.path)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            with self.assertRaises(ValueError):
                DB.set_cursor("h1", "events", offset=1, conn=conn)
            conn.execute("BEGIN IMMEDIATE")
            DB.set_cursor("h1", "events", offset=2, conn=conn)
            self.assertTrue(conn.in_transaction)
            conn.execute("ROLLBACK")
        self.assertIsNone(DB.get_cursor("h1", "events"))

    def test_transaction_commits_and_rolls_back_events_and_cursor_together(self):
        row = {"t": 1, "kind": "wait", "host": "h1", "msg": "同一批"}
        DB.set_cursor("h1", "events", offset=1)
        sig = DB.records_sig()

        def write_batch(conn):
            self.assertEqual(DB.append_events([row], conn=conn), 1)
            self.assertEqual(DB.keep_hostlog("h1", [row], t=1, conn=conn), 1)
            DB.set_cursor("h1", "events", offset=2, conn=conn)
            self.assertEqual(DB.get_cursor("h1", "events", conn=conn)["offset"], 2)
            self.assertEqual(DB.get_cursor("h1", "events")["offset"], 1)
            self.assertEqual(RC.records(), [])

        with self.assertRaisesRegex(ValueError, "中断"), DB.write_transaction() as conn:
            write_batch(conn)
            self.assertEqual(DB.delete_host_cursors("h1", conn=conn), 1)
            raise ValueError("中断")
        self.assertEqual(DB.records_sig(), sig)
        self.assertEqual(DB.get_cursor("h1", "events")["offset"], 1)
        self.assertEqual(RC.records(), [])
        with DB.write_transaction() as conn:
            write_batch(conn)
        self.assertEqual(DB.get_cursor("h1", "events")["offset"], 2)
        self.assertEqual(len(RC.records(host="h1")), 2)
        self.assertEqual(DB.records_sig()[-2:], (1, 1))


class WriteTransactionTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.path = DB.db_path()
        DB.set_cursor("h1", "events", offset=1)
        self.row = {"t": 1, "kind": "wait", "host": "h1"}

    def test_caught_batch_error_forces_rollback_including_cursor(self):
        sig = DB.records_sig()
        with self.assertRaisesRegex(RuntimeError, "回滚"), DB.write_transaction() as conn:
            with self.assertRaises(TypeError):
                DB.append_events([self.row, {"msg": object()}], conn=conn)
            DB.set_cursor("h1", "events", offset=2, conn=conn)
        self.assertEqual(DB.records_sig(), sig)
        self.assertEqual(DB.get_cursor("h1", "events")["offset"], 1)
        self.assertEqual(RC.records(), [])
        with DB.write_transaction() as conn:
            DB.append_events([self.row], conn=conn)
        self.assertEqual(DB.records_sig()[-2:], (1, 0))

    def test_caught_log_or_cursor_encoding_error_rolls_back_previous_writes(self):
        for write in (lambda c: DB.keep_hostlog("h1", [{"msg": object()}], t=1, conn=c),
                      lambda c: DB.set_cursor("h1", "events", meta={"值": object()}, conn=c)):
            with self.assertRaisesRegex(RuntimeError, "回滚"), DB.write_transaction() as conn:
                DB.append_events([self.row], conn=conn)
                with self.assertRaises(TypeError):
                    write(conn)
            self.assertEqual(RC.records(), [])

    def test_external_failed_batches_leave_other_writes_committable(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TEMP TRIGGER stop_log BEFORE INSERT ON hostlog WHEN NEW.t=2 "
                         "BEGIN SELECT RAISE(ABORT, '中断'); END")
            conn.execute("BEGIN")
            DB.set_cursor("h2", "events", offset=3, conn=conn)
            with self.assertRaises(TypeError):
                DB.append_events([self.row, {"msg": object()}], conn=conn)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "中断"):
                DB.keep_hostlog("h1", [self.row, {"t": 2}], t=2, conn=conn)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT * FROM event_hosts").fetchall(), [])
            conn.execute("COMMIT")
        self.assertEqual(DB.get_cursor("h2", "events")["offset"], 3)
        self.assertEqual(DB.records_sig()[-2:], (0, 0))
        self.assertEqual(RC.records(), [])

    def test_external_writes_leave_closed_pool_and_initialization_cache_untouched(self):
        DB.close_all()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as ext, \
                mock.patch.object(DB, "_db_lock", side_effect=AssertionError("外部写入不能取按库写锁")):
            ext.execute("BEGIN IMMEDIATE")
            DB.keep_hostlog("h1", [self.row], t=1, conn=ext)
            DB.append_events([self.row], conn=ext)
            DB.set_cursor("h2", "events", offset=2, conn=ext)
            self.assertEqual(DB.delete_host_cursors("h1", conn=ext), 1)
            ext.execute("ROLLBACK")
        self.assertNotIn(str(self.path), DB._INITIALIZED)
        self.assertNotIn(str(self.path), DB._POOLS)
        self.assertEqual(DB.records_sig()[-2:], (0, 0))
        self.assertEqual(DB.get_cursor("h1", "events")["offset"], 1)
        self.assertIsNone(DB.get_cursor("h2", "events"))

    def test_external_sqlite_rollback_keeps_original_error(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TEMP TRIGGER stop_batch BEFORE INSERT ON events WHEN NEW.t=2 "
                         "BEGIN SELECT RAISE(ROLLBACK, '已终止整笔事务'); END")
            conn.execute("BEGIN")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "已终止整笔事务"):
                DB.append_events([self.row, {"t": 2}], conn=conn)
            self.assertFalse(conn.in_transaction)
        self.assertEqual(RC.records(), [])

    def test_external_hostlog_ignores_and_invalidates_previous_batch(self):
        self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1), 1)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM hostlog WHERE host='h1'")
            with mock.patch.object(DB, "_recent_split", side_effect=AssertionError("外部事务不能读备忘")):
                self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1, conn=conn), 1)
                self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1, conn=conn), 0)
            conn.execute("DELETE FROM hostlog WHERE host='h1'")
            conn.execute("COMMIT")
        self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1), 1)
        self.assertEqual(len(RC.records(host="h1")), 1)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM hostlog WHERE host='h1'")
            self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1, skip_kinds={"wait"}, conn=conn), 0)
        self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1), 1)

    def test_deferred_prune_invalidates_memo_created_before_first_write(self):
        # BEGIN 尚未取得写锁，外部连接执行首条写语句前，普通批次仍可提交并生成备忘。
        inserted = []
        with closing(sqlite3.connect(self.path, isolation_level=None)) as ext:
            ext.execute("BEGIN")
            ext.set_trace_callback(lambda sql: inserted.append(DB.keep_hostlog("h1", [self.row], t=1))
                                   if sql.startswith("INSERT OR IGNORE INTO hostlog") else None)
            self.assertEqual(DB.keep_hostlog("h1", [{"t": 10}], t=10, keep_s=2, conn=ext), 1)
            ext.execute("COMMIT")
        self.assertEqual(inserted, [1])
        self.assertEqual(DB.keep_hostlog("h1", [self.row], t=10), 1)
        self.assertEqual(DB.records_sig()[-1], 3)

    def test_failed_hostlog_commit_does_not_skip_retry(self):
        def deny_commit(action, arg, *unused):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        writer = DB._pool(self.path).writer
        writer.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                DB.keep_hostlog("h1", [self.row], t=1)
        finally:
            writer.set_authorizer(None)
        self.assertEqual(DB.records_sig()[-1], 0)
        self.assertEqual(DB.keep_hostlog("h1", [self.row], t=1), 1)
        self.assertEqual(DB.records_sig()[-1], 1)

    def test_external_retention_requires_foreign_keys_and_cascades(self):
        DB.append_events([self.row])
        new = {"t": 10, "host": "h2", "kind": "wait"}
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN")
            for opts in ({"keep_s": 5}, {"kind_keep_s": ((("wait",), 5),)}):
                with self.assertRaisesRegex(RuntimeError, "PRAGMA foreign_keys=ON"):
                    DB.append_events([new], t=10, conn=conn, **opts)
            self.assertEqual(conn.execute("SELECT host FROM events").fetchall(), [("h1",)])
            conn.execute("COMMIT")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN")
            DB.append_events([new], keep_s=5, t=10, conn=conn)
            conn.execute("COMMIT")
            self.assertEqual(conn.execute("SELECT host FROM event_hosts").fetchall(), [("h2",)])
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_rollback_discards_writer_and_preserves_business_error(self):
        def intercept_rollback(action, arg, *unused):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "ROLLBACK":
                return decision
            return sqlite3.SQLITE_OK

        pool = DB._pool(self.path)
        # 拒绝会抛异常，忽略则让 ROLLBACK 看似成功但事务仍在。
        for decision in (sqlite3.SQLITE_DENY, sqlite3.SQLITE_IGNORE):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(ValueError, "业务中断"), DB.write_transaction() as conn:
                    DB.append_events([self.row], conn=conn)
                    conn.set_authorizer(intercept_rollback)
                    raise ValueError("业务中断")
                self.assertIsNone(pool.writer)
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
        DB.append_events([{"t": 2, "host": "h2"}])
        self.assertIsNot(pool.writer, conn)
        self.assertEqual([r["host"] for r in RC.records()], ["h2"])

    def test_nested_begin_failure_does_not_close_outer_writer(self):
        with DB.write_transaction() as outer:
            with self.assertRaises(sqlite3.OperationalError), DB.write_transaction():
                self.fail("不允许嵌套开启事务")
            self.assertTrue(outer.in_transaction)
            DB.append_events([self.row], conn=outer)
        self.assertEqual(len(RC.records()), 1)


class ExternalWriterLockTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        DB.set_cursor("old", "events", offset=1)
        self.path = DB.db_path()

    @contextmanager
    def _waiting_writer(self, write, *args, **kwargs):
        # 主线程先拿 SQLite 写锁。常驻连接开始执行 BEGIN 时，工作线程已持有按库写锁。
        started = threading.Event()
        writer = DB._pool(self.path).writer
        writer.set_trace_callback(lambda sql: started.set() if sql == "BEGIN IMMEDIATE" else None)
        self.addCleanup(writer.set_trace_callback, None)
        with ThreadPoolExecutor(max_workers=1) as executor, closing(sqlite3.connect(self.path, isolation_level=None)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            task = executor.submit(write, *args, **kwargs)
            self.assertTrue(started.wait(2), "普通写入未进入 BEGIN IMMEDIATE")
            lock = DB._db_lock(self.path)
            if lock.acquire(blocking=False):
                lock.release()
                self.fail("普通写入未持有按库写锁")
            start = time.monotonic()
            yield ext
            ext.execute("COMMIT")
            self.assertEqual(task.result(timeout=2), 1)
            self.assertLess(time.monotonic() - start, 2)

    def test_external_transaction_does_not_wait_for_pool_writer(self):
        event = {"host": "h1", "kind": "wait", "t": 1}
        other = {"host": "h2", "kind": "config", "t": 2}
        with self._waiting_writer(DB.append_events, [other]) as ext:
            self.assertEqual(DB.keep_hostlog("h1", [event], t=1, conn=ext), 1)
            self.assertEqual(DB.append_events([event], conn=ext), 1)
            DB.set_cursor("h1", "events", inode="a", offset=42, updated_at=1, conn=ext)
            self.assertEqual(DB.delete_host_cursors("old", conn=ext), 1)
        self.assertEqual(DB.records_sig()[-2:], (2, 1))
        self.assertEqual(DB.get_cursor("h1", "events"), {"inode": "a", "offset": 42, "updated_at": 1, "meta": {}})
        self.assertIsNone(DB.get_cursor("old", "events"))
        with closing(sqlite3.connect(self.path)) as reader:
            self.assertEqual([json.loads(r[0]) for r in reader.execute("SELECT payload FROM events ORDER BY id")], [event, other])
            self.assertEqual(reader.execute("SELECT host FROM event_hosts ORDER BY event_id").fetchall(), [("h1",), ("h2",)])
            self.assertEqual([json.loads(r[0]) for r in reader.execute("SELECT payload FROM hostlog")], [event])

    def test_waiting_hostlog_rechecks_memo_after_external_prune(self):
        old = {"kind": "wait", "t": 1}
        DB.keep_hostlog("h1", [old], t=1)
        with self._waiting_writer(DB.keep_hostlog, "h1", [old], t=10) as ext:
            self.assertEqual(DB.keep_hostlog("h1", [{"kind": "wait", "t": 10}], t=10, keep_s=2, conn=ext), 1)
        self.assertEqual(DB.records_sig()[-1], 3)
        self.assertEqual(sorted(row["t"] for row in RC.records(host="h1")), [1, 10])


class SchemaLockTest(MediumTest):
    def test_busy_timeout_does_not_advance_or_cache_version(self):
        fixtures.isolated(self)
        path = DB.db_path()
        _create_v1(path)
        with closing(sqlite3.connect(path)) as holder, mock.patch.object(DB, "_BUSY_TIMEOUT_MS", 30):
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError) as cm:
                DB._ensure_db(path)
            self.assertEqual(cm.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            self.assertEqual(_schema_state(path), ("1", False))
            self.assertTrue(DB.has_usage("h1"))
        DB._ensure_db(path)
        self.assertEqual(_schema_state(path), (str(DB.SCHEMA_VERSION), True))


def _crash_before_commit():
    real = DB._open_conn

    def interrupted(path, **kwargs):
        conn = real(path, **kwargs)
        conn.set_trace_callback(lambda sql: os._exit(23) if sql == "COMMIT" else None)
        return conn

    with mock.patch.object(DB, "_open_conn", interrupted):
        DB._ensure_db(DB.db_path())


def _race_upgrade(barrier, number):
    real = DB._open_conn

    def open_together(*args, **kwargs):
        conn = real(*args, **kwargs)
        barrier.wait(timeout=10)
        return conn

    with mock.patch.object(DB, "_open_conn", open_together):
        DB._ensure_db(DB.db_path())
    DB.append_events([{"t": 3, "kind": "config", "msg": str(number)}])
    DB.close_all()


class SchemaProcessTest(LargeTest):
    def test_crash_before_commit_leaves_exact_v1(self):
        fixtures.isolated(self)
        path = DB.db_path()
        _create_v1(path)
        worker = multiprocessing.get_context("spawn").Process(target=_crash_before_commit)
        worker.start()
        worker.join(15)
        if worker.is_alive():
            worker.terminate()
            worker.join()
        self.assertEqual(worker.exitcode, 23)
        self.assertEqual(_schema_state(path), ("1", False))
        self.assertEqual(len(RC.records()), 2)
        DB._ensure_db(path)
        self.assertEqual(_schema_state(path), (str(DB.SCHEMA_VERSION), True))

    def test_two_processes_upgrade_same_v1(self):
        for mode in ("wal", "delete"):
            with self.subTest(mode=mode):
                fixtures.isolated(self)
                path = DB.db_path()
                _create_v1(path)
                with closing(sqlite3.connect(path)) as c:
                    self.assertEqual(c.execute(f"PRAGMA journal_mode={mode}").fetchone(), (mode,))
                self._race()
                self.assertEqual(_schema_state(path), (str(DB.SCHEMA_VERSION), True))
                self.assertEqual(DB.stats()["journal_mode"], "wal")
                self.assertCountEqual([r["msg"] for r in RC.records()], ["原记录", "原日志", "0", "1"])

    def _race(self):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        workers = [ctx.Process(target=_race_upgrade, args=(barrier, n)) for n in range(2)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(15)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()


class StoreMigrationTest(_IsolatedStoreCase, MediumTest):
    """一次性历史 JSONL 自动无损迁移、坏行容忍、崩溃幂等与 .migrated 回退副本。"""

    def test_migrate_all_four_tables_lossless_with_broken_lines_and_idempotency(self):
        now = 1_750_010_000.0
        ov = ST.state_dir()
        ev_file = ov / "events.jsonl"
        hl_h1 = ov / "hostlog" / "h1.jsonl"
        hl_h2 = ov / "hostlog" / "h2.jsonl"
        us_h1 = ov / "usage" / "h1.jsonl"
        hist_p1 = PJ.out_dir("p1") / ".labmon" / "history.jsonl"

        _write_jsonl(ev_file, [
            {"t": now - 100, "kind": "config", "hosts": ["h1", "h2"], "who": "boss", "msg": "双机改配置"},
            {"t": now - 90, "kind": "report", "report_id": "R-511", "reporter": "amy", "msg": "旧报告"},
            {"t": now - 80, "kind": "report_triage", "report_id": "R-511", "status": "accepted", "by": "boss", "msg": "已处理"},
        ], trailing_garbage='{"t": 1, "kind": "half_broken')
        _write_jsonl(hl_h1, [
            {"t": now - 70, "kind": "wait", "project": "p1", "msg": "h1等显存"},
            {"t": now - 70, "kind": "wait", "project": "p1", "msg": "h1等显存"},  # 重复行自动去重
        ], trailing_garbage="{bad json\n")
        _write_jsonl(hl_h2, [
            {"t": now - 60, "kind": "override", "project": "p2", "msg": "h2临时指令"},
        ])
        _write_jsonl(us_h1, [
            {"s": now - 500, "t": now - 400, "n": "j1", "p": "p1", "root": "/r", "queue": "q.txt", "g": ["G0"], "gi": [0], "st": "done", "u": 72.5},
            {"s": now - 300, "t": now - 200, "n": "slot1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "gi": [0], "st": "done"},
            {"s": now - 300, "t": now - 200, "n": "slot1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "gi": [0], "st": "done"},  # NULL 唯一键防重
        ], trailing_garbage='{"s": 1, "broken')
        _write_jsonl(hist_p1, [
            {"t": now - 180, "host": "__local__", "ok": True},
            {"t": now - 120, "host": "h1", "ok": True, "util": [55.0]},
            {"t": now - 60, "host": "h1", "ok": True, "util": [66.0]},
        ], trailing_garbage="{truncated")

        # 触发迁移：先测带 drop_host="__local__" 的 history 迁移，再测 migrate_all
        n_hist = DB.migrate_history("p1", legacy_path=hist_p1, drop_host="__local__")
        self.assertEqual(n_hist, 2)
        summary = DB.migrate_all()
        self.assertEqual(summary["events"], 3)
        self.assertEqual(summary["hostlog"], 2)  # h1 去重后 1 + h2 1
        self.assertEqual(summary["usage"], 2)    # j1 + slot1 去重后 1

        # 旧文件均已原地改名 *.migrated（保留回退备份）
        for p in (ev_file, hl_h1, hl_h2, us_h1, hist_p1):
            self.assertFalse(p.exists(), f"迁移后原文件应改名：{p}")
            self.assertTrue(Path(str(p) + ".migrated").is_file(), f"应保留 .migrated 回退副本：{p}")

        # 核对四表数据无损
        recs = RC.records()
        rep = next(e for e in recs if e.get("kind") == "report")
        self.assertEqual(rep["triage"]["status"], "accepted")
        self.assertEqual([e["msg"] for e in RC.records(host="h1")], ["h1等显存", "双机改配置"])
        us = DB.query_usage(hosts=["h1"])
        self.assertEqual([r["n"] for _, r in us], ["j1", "slot1"])
        self.assertEqual([r["host"] for r in DB.read_history("p1")], ["h1", "h1"])

        # 幂等复跑：再次调用返回 0
        self.assertEqual(DB.migrate_all(), {"events": 0, "hostlog": 0, "usage": 0, "history": 0})

        self._assert_resume_before_rename(ev_file)

    def _assert_resume_before_rename(self, ev_file):
        # 崩溃恢复幂等模拟：假设事务已 COMMIT 但进程在 rename 前崩溃（原文件仍留在原位、同 sig）
        mig_ev = Path(str(ev_file) + ".migrated")
        ev_file.write_bytes(mig_ev.read_bytes())
        # 复原相同 mtime_ns 与 size（模拟同一文件未被改名；即便 inode 变了，新 sig 仅在未写入 meta 时才迁移，先用真实同 stat 验证）
        st_m = mig_ev.stat()
        os.utime(ev_file, ns=(st_m.st_atime_ns, st_m.st_mtime_ns))
        # 直接模拟 meta 已记录当前 ev_file 的 sig（精确复现原文件未 rename 的崩溃现场）
        sig_cur = ST.file_sig(ev_file)
        with DB._write_tx(DB.db_path()) as conn:
            DB._save_migrated_meta(conn, "migrated:overview/events.jsonl", sig_cur, 3)
        self.assertEqual(DB.migrate_events(), 0)
        self.assertFalse(ev_file.exists(), "已记录 sig 的遗留文件应被补完成改名且绝不重复插入")
        self.assertEqual(DB.stats()["rows"]["events"], 3)


class StoreConcurrencyAndDedupTest(_IsolatedStoreCase, MediumTest):
    """WAL 多线程高并发读写无 SQLITE_BUSY、无丢写、唯一键防重与原子 replace_keys。"""

    def test_concurrent_wal_reads_and_writes_no_busy_no_loss(self):
        now = 1_750_020_000.0
        errors: list[Exception] = []
        stop_read = threading.Event()

        def writer(tid: int):
            try:
                for i in range(20):
                    ts = now + tid * 100 + i
                    RC.log_events([{"kind": "lease", "host": f"h{tid % 2 + 1}", "msg": f"w{tid}-{i}"}], t=ts)
                    DB.keep_hostlog(f"h{tid % 2 + 1}", [{"t": ts, "kind": "wait", "msg": f"hl{tid}-{i}"}], t=ts, keep_s=86400)
                    DB.keep_usage(f"h{tid % 2 + 1}", [
                        {"s": ts - 10, "t": ts, "n": f"job_{tid}_{i}", "p": f"p{tid % 2}", "root": "/r", "queue": "q.txt", "st": "done"},
                    ], keep_s=86400 * 30, t=ts)
                    DB.append_history(f"p{tid % 2}", [{"t": ts, "host": "h1", "ok": True, "util": [float(i)]}], keep_s=86400, t=ts)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def reader():
            try:
                while not stop_read.is_set():
                    RC.records(limit=10)
                    DB.query_usage(since_t=now - 1000)
                    DB.read_history("p0", since=now - 1000)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        r_threads = [threading.Thread(target=reader) for _ in range(3)]
        w_threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for th in r_threads + w_threads:
            th.start()
        for th in w_threads:
            th.join()
        stop_read.set()
        for th in r_threads:
            th.join()

        self.assertEqual(errors, [], f"WAL 并发读写出现异常：{errors}")
        st = DB.stats()["rows"]
        self.assertEqual(st["events"], 120)
        self.assertEqual(st["hostlog"], 120)
        self.assertEqual(st["usage"], 120)
        self.assertEqual(st["history"], 120)

    def test_usage_null_root_queue_dedup_and_atomic_replace_keys(self):
        now = 1_750_030_000.0
        # 1) 无 root / queue 的单元申请重复写入必须命中 UNIQUE(host, s, n, root, queue) 去重
        slot = {"s": now - 600, "t": now - 300, "n": "hold-1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "st": "done"}
        DB.keep_usage("h1", [slot, dict(slot)], keep_s=86400, t=now)
        DB.keep_usage("h1", [dict(slot)], keep_s=86400, t=now)
        self.assertEqual(len(DB.query_usage(hosts=["h1"])), 1)

        # 2) 银行家舍入边界（.5 秒）：replace_keys 与 Python round(float(s)) 一致，原子替换 failed -> done
        s_half = 1_750_029_002.5
        DB.keep_usage("h1", [
            {"s": s_half, "t": now - 100, "n": "j_rec", "p": "p1", "root": "ephemeral/h1", "queue": "__ephemeral__", "st": "failed", "rc": "-1"},
        ], keep_s=86400, t=now)
        self.assertEqual(DB.query_usage(hosts=["h1"], project="p1")[-1][1]["rc"], "-1")
        DB.keep_usage(
            "h1",
            [{"s": s_half, "t": now, "n": "j_rec", "p": "p1", "root": "ephemeral/h1", "queue": "__ephemeral__", "st": "done", "rc": "0"}],
            keep_s=86400, t=now,
            replace_keys={(round(s_half), "j_rec", "ephemeral/h1", "__ephemeral__")},
        )
        rows = [r for _, r in DB.query_usage(hosts=["h1"], project="p1") if r["n"] == "j_rec"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["st"], rows[0]["rc"]), ("done", "0"))


class StoreQueryAndMultiUserCacheTest(_IsolatedStoreCase, MediumTest):
    """流式 2 路归并、occupancy 批量索引查询与多用户双序（admin->user / user->admin）防串缓存真实集成。"""

    def test_streaming_merge_tiebreak_and_early_stop(self):
        t0 = 1_750_040_000.0
        # 构造多条同秒 events 与 hostlog，验证同秒 hostlog(host DESC, id DESC) 优先于 events(id DESC)
        RC.log_events([
            {"kind": "config", "host": "h1", "msg": "ev-A"},
            {"kind": "config", "host": "h1", "msg": "ev-B"},
        ], t=t0)
        DB.keep_hostlog("h1", [
            {"t": t0, "kind": "wait", "msg": "h1-A"},
            {"t": t0, "kind": "wait", "msg": "h1-B"},
        ], t=t0, keep_s=86400)
        DB.keep_hostlog("h2", [
            {"t": t0, "kind": "wait", "msg": "h2-A"},
        ], t=t0, keep_s=86400)
        # 较早的 100 条垫底数据，检验 limit 早停结果与全量切片逐条一致
        RC.log_events([{"kind": "lease", "host": "h1", "msg": f"old-{i}"} for i in range(50)], t=t0 - 100)
        full = RC.records()
        self.assertEqual([e["msg"] for e in full[:5]], ["h2-A", "h1-B", "h1-A", "ev-B", "ev-A"])
        for lim in (1, 2, 3, 5, 10):
            self.assertEqual(RC.records(limit=lim), full[:lim], f"limit={lim} 排序必须与全量一致")

    def test_multi_user_records_and_events_cache_both_orders_no_leak(self):
        """真实经 HTTP 路由测试 /records.json 在先 admin 后 user 与先 user 后 admin 两种顺序下零串缓存。"""
        fixtures.add_account("boss", "admin", "test", t=1_750_000_000, person="BOSS")
        fixtures.add_account("amy", "user", "boss", t=1_750_000_000, person="AMY")
        tok_boss, _ = U.token_add("boss", "t", ["read", "project", "admin"])
        tok_amy, _ = U.token_add("amy", "t", ["read", "project"])
        PJ.put_config("proj-amy", 'id = "proj-amy"\ntitle = "Amy项目"\n[[hosts]]\nid = "h1"\n', owner="amy", by="amy")
        PJ.put_config("proj-secret", 'id = "proj-secret"\ntitle = "私密项目"\n[[hosts]]\nid = "h2"\n', owner="boss", by="boss")

        now = time.time()
        RC.log_events([
            {"kind": "project", "project": "proj-amy", "host": "h1", "msg": "AMY可见事件"},
            {"kind": "project", "project": "proj-secret", "host": "h2", "msg": "BOSS私密事件"},
        ], t=now - 30)
        ST.save_json(ST.state_dir() / "snapshot.json", {"generated": now, "hosts": [], "projects": []})

        srv = S.Server(("127.0.0.1", 0), [])
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def get_json(path: str, tok: str) -> dict:
            req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            # 顺序 1：先 boss 后 amy（互不串缓存、双向严格隐私隔离）
            with S._RESP_CACHE_LOCK:
                S._RECORDS_CACHE.clear()
            d_boss1 = get_json("/records.json?cats", tok_boss)
            d_amy1 = get_json("/records.json?cats", tok_amy)
            msgs_boss1 = [e["msg"] for e in d_boss1["rows"]]
            msgs_amy1 = [e["msg"] for e in d_amy1["rows"]]
            self.assertIn("BOSS私密事件", msgs_boss1)
            self.assertNotIn("AMY可见事件", msgs_boss1)
            self.assertIn("AMY可见事件", msgs_amy1)
            self.assertNotIn("BOSS私密事件", msgs_amy1, "先 admin 后 user 不得串缓存泄漏私密记录")

            # 顺序 2：清缓存后先 amy 后 boss
            with S._RESP_CACHE_LOCK:
                S._RECORDS_CACHE.clear()
            d_amy2 = get_json("/records.json?cats", tok_amy)
            d_boss2 = get_json("/records.json?cats", tok_boss)
            msgs_amy2 = [e["msg"] for e in d_amy2["rows"]]
            msgs_boss2 = [e["msg"] for e in d_boss2["rows"]]
            self.assertIn("AMY可见事件", msgs_amy2)
            self.assertNotIn("BOSS私密事件", msgs_amy2)
            self.assertIn("BOSS私密事件", msgs_boss2, "先 user 后 admin 不得把裁剪结果串给管理员")
            self.assertNotIn("AMY可见事件", msgs_boss2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_queuectl_dep_status_context_reads_usage_p_n_and_allows_before_move(self):
        """P2-3 回归：queuectl._dep_status_context 正确读取 usage 短键 p/n（而非错读 project/name），
        支持按 projects 参数走 (p, t) 索引仅查相关项目，并在跨清单 move_jobs(--before) 中放行已完成依赖、拦截未完成依赖。"""
        now = 1_750_050_000.0
        PJ.put_config("pa", 'id = "pa"\ntitle = "项目A"\n[[hosts]]\nid = "h1"\n[[hosts]]\nid = "h2"\n', owner="boss", by="boss")
        DB.keep_usage("h1", [
            {"s": now - 400, "t": now - 100, "n": "dep_done", "p": "pa", "root": "/data/labmon/projects/pa", "queue": "jobs/q1.txt", "st": "done"},
            {"s": now - 350, "t": now - 90, "n": "other_done", "p": "pb", "root": "/data/labmon/projects/pb", "queue": "jobs/q9.txt", "st": "done"},
        ], keep_s=86400 * 30, t=now)

        src = {"host": "h1", "root": "/data/labmon/projects/pa", "jobs": "jobs/q1.txt", "home": "/data/labmon", "standalone": False}
        snap = {
            "hosts": [
                {"id": "h1", "status": {"running": [], "external": []}},
                {"id": "h2", "status": {"running": [], "external": []}},
            ],
            "regs": [
                {
                    "host": "h1", "state": "active", "home": "/data/labmon", "standalone": False,
                    "queues": [{"project": "pa", "root": "/data/labmon/projects/pa", "jobs": "jobs/q1.txt"}],
                },
                {
                    "host": "h2", "state": "active", "home": "/data/labmon", "standalone": False,
                    "queues": [{"project": "pa", "root": "/data/labmon/projects/pa", "jobs": "jobs/q2.txt"}],
                },
            ],
        }

        ctx_pa = Q._dep_status_context(src, snap, projects={"pa"})
        self.assertIn(["pa", "dep_done"], ctx_pa["board_done"])
        self.assertNotIn(["pb", "other_done"], ctx_pa["board_done"], "传入 projects 过滤时不得扫描无关项目")

        # 端到端走通跨清单 move_jobs(..., before="j_target")：已完成依赖放行，且仅按依赖项目精准查询 usage
        calls: list[tuple[str, bool]] = []

        def fake_remote(hid, home, op, spec, *, ssh_fn=None, who=None):
            calls.append((str(op), bool(spec.get("cut"))))
            if op == "queue_extract":
                return {
                    "lines": ["j_child | python run.py # gpus=1 after=dep_done"],
                    "disk_done": [], "disk_failed": [], "disk_pending": [],
                }
            if op == "queue_ls":                 # 动源之前只读预检目标清单：插前锚点在
                return {"items": [{"rows": [{"name": "j_target", "line": "j_target | python t.py", "status": "pending"}]}]}
            return {"ok": True}

        with mock.patch.object(Q.LS, "need"), \
             mock.patch.object(Q, "_run_remote", side_effect=fake_remote), \
             mock.patch.object(DB, "query_usage", wraps=DB.query_usage) as spy_qu:
            res = Q.move_jobs(
                None, "pa", "h1", "jobs/q1.txt", "h2", "jobs/q2.txt", ["j_child"],
                before="j_target", snap=snap,
            )
            self.assertTrue(res["ok"])
            self.assertEqual([c for c in calls if c[0] != "queue_ls"], [("queue_extract", False), ("queue_extract", True), ("queue_add", False)])
            spy_qu.assert_called_once()
            self.assertEqual(spy_qu.call_args.kwargs.get("projects"), ["pa"])

        self._assert_move_blocked(snap)

    def _assert_move_blocked(self, snap):
        # 未完成依赖必须仍被 --before 护栏 400 拦截
        def fake_remote_blocked(hid, home, op, spec, *, ssh_fn=None, who=None):
            if op == "queue_extract":
                return {
                    "lines": ["j_child | python run.py # gpus=1 after=dep_not_done"],
                    "disk_done": [], "disk_failed": [], "disk_pending": [],
                }
            raise AssertionError(f"依赖未满足不应执行 {op}")

        with mock.patch.object(Q.LS, "need"), \
             mock.patch.object(Q, "_run_remote", side_effect=fake_remote_blocked):
            with self.assertRaises(Q.QueueError) as cm:
                Q.move_jobs(
                    None, "pa", "h1", "jobs/q1.txt", "h2", "jobs/q2.txt", ["j_child"],
                    before="j_target", snap=snap,
                )
            self.assertEqual(cm.exception.code, 400)
            self.assertIn("未完成", cm.exception.msg)

    def test_gpu_mine_no_u_overrides_running(self):
        """P3-1 回归：gpu_mine 中无 u 字段的已落盘用量行仍须盖过同运行 running 项（恢复 #54 语义）。"""
        now = 1_750_055_000.0
        # P3-1：running 带 util_mean=90，但同一次运行已落盘无 u 字段的 usage 行
        glob_snap = {
            "hosts": [{
                "id": "h1",
                "worker_up": True,
                "status": {
                    "t": now,
                    "running": [{
                        "project": "p1", "name": "j_run", "root": "/r", "queue": "q.txt",
                        "t0": now - 120, "gpus": ["G0"], "use": {"util_mean": 90.0},
                    }],
                },
            }],
        }
        DB.keep_usage("h1", [{
            "s": now - 120, "t": now - 10, "n": "j_run", "p": "p1",
            "root": "/r", "queue": "q.txt", "g": ["G0"], "st": "done",
        }], keep_s=86400 * 30, t=now)
        self.assertIsNone(
            C.gpu_mine("p1", ["h1"], glob_snap, now),
            "无 u 字段的用量行应盖过同运行的 running 项而非被 require_util 漏掉导致重复计入 running",
        )

    def test_sqlite_min_version_check_and_restore_refuses_existing_target(self):
        """P3-3 与 P3-5 回归：SQLite < 3.24 明确报错；restore_from 拒绝覆盖已存在活库。"""
        with mock.patch.object(sqlite3, "sqlite_version_info", (3, 23, 0)):
            with self.assertRaisesRegex(RuntimeError, "3\\.24\\.0"):
                DB._require_sqlite_version()
            with self.assertRaisesRegex(RuntimeError, "3\\.24\\.0"):
                DB._ensure_db(self.d / "too_old.db")

        now = 1_750_058_000.0
        RC.log_events([{"kind": "config", "msg": "活库原数据"}], t=now)
        live_db = DB.db_path()
        snap_db = self.d / "snap.db"
        self.assertTrue(DB.backup_to(snap_db))
        with self.assertRaises(FileExistsError):
            DB.restore_from(snap_db, live_db)
        # 活库数据毫发无损
        self.assertEqual([e["msg"] for e in RC.records()], ["活库原数据"])


class StoreOnlineBackupRestoreTest(_IsolatedStoreCase, LargeTest):
    """sqlite3.backup() 在线一致性冷备、坏库拦截与旧版纯 JSONL 冷备恢复自动迁移。"""

    def test_online_backup_during_concurrent_wal_writes_and_restore(self):
        now = time.time() - 60.0
        # 写入初始四表数据并留一份 .migrated 遗留文件验证不进冷备包
        RC.log_events([{"kind": "config", "host": "h1", "msg": "初始事件"}], t=now - 100)
        DB.keep_hostlog("h1", [{"t": now - 90, "kind": "wait", "msg": "初始hostlog"}], t=now - 90, keep_s=86400)
        DB.keep_usage("h1", [{"s": now - 200, "t": now - 80, "n": "j0", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], keep_s=86400 * 30, t=now)
        DB.append_history("p1", [{"t": now - 70, "host": "h1", "ok": True, "util": [42.0]}], keep_s=86400, t=now)
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        (ST.state_dir() / "events.jsonl.migrated").write_text('{"t": 1}\n', encoding="utf-8")

        arc = self._backup_while_writing(now)
        self._assert_backup_contents(arc)
        self._assert_restored(arc)

    def _backup_while_writing(self, now):
        # 首条写入提交后才开始备份，写线程持续运行到打包完成。
        committed = threading.Event()
        stop_w = threading.Event()
        write_errs: list[Exception] = []

        def spam_writer():
            i = 0
            try:
                while not stop_w.is_set():
                    RC.log_events([{"kind": "lease", "host": "h1", "msg": f"并发写-{i}"}], t=now + i)
                    i += 1
                    if i == 1:
                        committed.set()
            except Exception as exc:  # noqa: BLE001
                write_errs.append(exc)

        wt = threading.Thread(target=spam_writer)
        wt.start()
        try:
            self.assertTrue(committed.wait(5), f"未完成首次并发写入：{write_errs}")
            arc = self.d / "online_backup.tar.gz"
            BK.make(arc)
        finally:
            stop_w.set()
            wt.join()
        self.assertEqual(write_errs, [])

        return arc

    def _assert_backup_contents(self, arc):
        # 检查 tar 内容：含 state/labmon.db，绝不含 -wal/-shm/*.migrated；manifest 带 storage="sqlite-wal"
        with tarfile.open(arc, "r:gz") as tf:
            names = tf.getnames()
            self.assertIn("state/labmon.db", names)
            self.assertFalse(any(n.endswith(("-wal", "-shm", "-journal", ".migrated")) for n in names), names)
            mf = json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))
            self.assertEqual(mf.get("storage"), "sqlite-wal")
            # 解出包内 db 验证单文件自包含且通过 integrity_check
            check_db = self.d / "extracted.db"
            check_db.write_bytes(tf.extractfile("state/labmon.db").read())
            DB.check_db_file(check_db)
            conn = sqlite3.connect(str(check_db))
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                conn.close()

    def _assert_restored(self, arc):
        # 恢复到全新目录，验证四表完整恢复且恢复后为 WAL 模式
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d2 / "state"), "LABMON_HOSTS": str(d2 / "hosts.toml")}):
                try:
                    info = BK.restore(arc)
                    self.assertIn("恢复了", info)
                    self.assertTrue(DB.db_path().is_file())
                    self.assertEqual(DB.stats()["journal_mode"], "wal")
                    self.assertTrue(any(e["msg"] == "初始事件" for e in RC.records()))
                    self.assertTrue(any(e["msg"] == "并发写-0" for e in RC.records()))
                    self.assertTrue(any(e["msg"] == "初始hostlog" for e in RC.records(host="h1")))
                    self.assertEqual([r["n"] for _, r in DB.query_usage(hosts=["h1"])], ["j0"])
                    self.assertEqual(DB.read_history("p1")[0]["util"], [42.0])
                finally:
                    DB.close_all()

    def test_backup_overlapping_first_migration_keeps_one_copy(self):
        """升级后首次迁移与在线冷备撞在一起（别的线程在打包途中迁了旧 JSONL）：包里每份历史只有一种表示，恢复后不成双份（#625 Codex 意见）。"""
        now = time.time() - 60.0
        RC.log_events([{"kind": "config", "host": "h1", "msg": "库里原有"}], t=now - 100)
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        (ST.state_dir() / "events.jsonl").write_text(json.dumps({"t": now - 50, "kind": "config", "host": "h1", "msg": "旧文件事件"}, ensure_ascii=False) + "\n", encoding="utf-8")
        hp = ST.state_root() / "projects" / "p1" / "out" / ".labmon" / "history.jsonl"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps({"t": now - 40, "host": "h1", "ok": True, "util": [7.0]}) + "\n", encoding="utf-8")
        real = DB.backup_to

        def migrate_then_backup(*a, **k):        # 打包途中别的线程读库，顺手把旧文件迁了
            DB.migrate_all()
            return real(*a, **k)
        arc = self.d / "overlap.tar.gz"
        with mock.patch.object(DB, "backup_to", migrate_then_backup):
            BK.make(arc)
        with tarfile.open(arc, "r:gz") as tf:
            names = tf.getnames()
        self.assertNotIn("state/overview/events.jsonl", names)
        self.assertNotIn("state/projects/p1/out/.labmon/history.jsonl", names)
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d2 / "state"), "LABMON_HOSTS": str(d2 / "hosts.toml")}):
                try:
                    BK.restore(arc)
                    self.assertEqual(sorted(e["msg"] for e in RC.records() if e.get("host") == "h1"), ["库里原有", "旧文件事件"])
                    self.assertEqual([r["util"] for r in DB.read_history("p1")], [[7.0]])
                finally:
                    DB.close_all()

    def test_restore_rejects_corrupt_db_without_touching_existing_state(self):
        now = 1_750_060_000.0
        RC.log_events([{"kind": "config", "msg": "原库完好数据"}], t=now)
        good_arc = self.d / "good.tar.gz"
        BK.make(good_arc)

        # 构造损坏的 state/labmon.db 冷备包
        bad_arc = self.d / "bad.tar.gz"
        with tarfile.open(good_arc, "r:gz") as src_tf, tarfile.open(bad_arc, "w:gz") as dst_tf:
            for m in src_tf.getmembers():
                if m.name == "state/labmon.db":
                    corrupt = b"not a valid sqlite database file at all" * 16
                    ti = tarfile.TarInfo("state/labmon.db")
                    ti.size = len(corrupt)
                    ti.mode = 0o600
                    dst_tf.addfile(ti, io.BytesIO(corrupt))
                elif m.isfile():
                    dst_tf.addfile(m, src_tf.extractfile(m))

        with self.assertRaisesRegex(CF.ConfigError, "损坏"):
            BK.restore(bad_arc)
        # 原状态目录与数据丝毫未动
        self.assertEqual([e["msg"] for e in RC.records()], ["原库完好数据"])

    def test_restore_legacy_jsonl_backup_auto_migrates_to_sqlite(self):
        """恢复升级前的纯 JSONL 冷备包（无 labmon.db）时，自动无损迁入 SQLite 并立即生效。"""
        now = time.time() - 60.0
        legacy_arc = self.d / "legacy.tar.gz"
        with tarfile.open(legacy_arc, "w:gz") as tf:
            items = {
                "manifest.json": json.dumps({"schema": 1, "created": now, "host": "old-srv", "files": []}).encode("utf-8"),
                "hosts.toml": b'[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\n',
                "state/overview/events.jsonl": (json.dumps({"t": now, "kind": "config", "host": "h1", "msg": "旧冷备事件"}, ensure_ascii=False) + "\n").encode("utf-8"),
                "state/overview/hostlog/h1.jsonl": (json.dumps({"t": now - 10, "kind": "wait", "msg": "旧冷备hostlog"}, ensure_ascii=False) + "\n").encode("utf-8"),
                "state/overview/usage/h1.jsonl": (json.dumps({"s": now - 100, "t": now - 20, "n": "old_j", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}) + "\n").encode("utf-8"),
            }
            for name, raw in items.items():
                ti = tarfile.TarInfo(name)
                ti.size = len(raw)
                ti.mode = 0o600
                tf.addfile(ti, io.BytesIO(raw))

        with tempfile.TemporaryDirectory() as td3:
            d3 = Path(td3)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d3 / "state"), "LABMON_HOSTS": str(d3 / "hosts.toml")}):
                try:
                    me = LS.ident()
                    BK.restore(legacy_arc)
                    self.assertEqual((LS.ident(), LS.primary()), (me, False))
                    self.assertEqual(_schema_state(DB.db_path()), ("1", False))
                    self.assertTrue(DB.db_path().is_file())
                    msgs = [e["msg"] for e in RC.records()]
                    self.assertIn("旧冷备事件", msgs)
                    self.assertIn("旧冷备hostlog", msgs)
                    self.assertEqual([r["n"] for _, r in DB.query_usage(hosts=["h1"])], ["old_j"])
                    LS.set_marker(True, "接管")
                    self.assertEqual(_schema_state(DB.db_path()), (str(DB.SCHEMA_VERSION), True))
                finally:
                    DB.close_all()


class StorePoolPerf639Test(_IsolatedStoreCase, MediumTest):
    """#639：按库常驻连接（不再每次读写开关连接、最后一个连接关闭时 checkpoint + fsync），换库与 close_all 关净，多线程共用。"""

    def _wal(self) -> Path:
        return DB.db_path().with_name(DB.DB_NAME + "-wal")

    def test_colab_missing_at_checkout(self):
        path = DB.db_path()
        path.parent.mkdir()
        path.touch()
        pool = DB._pool

        def remove_before_stat(db):
            db.unlink()
            return pool(db)

        with mock.patch.object(DB, "_pool", remove_before_stat):
            with DB.colab_read_conn() as conn:
                self.assertIsNone(conn)
        self.assertFalse(path.exists())
        path.touch()
        with self.assertRaisesRegex(FileNotFoundError, "调用方"):
            with DB.colab_read_conn():
                raise FileNotFoundError("调用方")

    def test_colab_schema_cache(self):
        path = DB.db_path()
        path.parent.mkdir()
        with closing(sqlite3.connect(path, isolation_level=None)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE store_meta(val)")
            trace = []
            with DB._read_conn(path) as reader:
                reader.set_trace_callback(trace.append)
            for sql, present in [
                ("SELECT 1", False), ("CREATE TABLE colab_pools(id)", True),
                ("DROP TABLE colab_pools", False), ("CREATE TABLE colab_pools(id)", True),
                ("DROP TABLE store_meta", False),
            ]:
                writer.execute(sql)
                with DB.colab_read_conn() as conn:
                    self.assertEqual(conn is not None, present)
                trace.clear()
                writer.execute("INSERT INTO colab_pools VALUES(1)" if present else "SELECT 1")
                for _ in range(3):
                    with DB.colab_read_conn() as conn:
                        self.assertEqual(conn is not None, present)
                        if conn is not None:
                            self.assertTrue(DB._has_table(conn, "store_meta"))
                self.assertFalse([q for q in trace if "sqlite_master" in q.lower()])
            writer.execute("BEGIN")
            writer.execute("CREATE TABLE transient(id)")
            self.assertTrue(DB._has_table(writer, "transient"))
            writer.rollback()
            self.assertFalse(DB._has_table(writer, "transient"))

    def test_colab_database_identity(self):
        def create(path, table):
            path.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE store_meta(val)")
                conn.execute(f"CREATE TABLE {table}(id)")

        path = DB.db_path()
        create(path, "colab_pools")
        with DB.colab_read_conn() as conn:
            self.assertIsNotNone(conn)
        replacement = path.with_suffix(".new")
        create(replacement, "other")
        replacement.replace(path)
        with DB.colab_read_conn() as conn:
            self.assertIsNone(conn)
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "alternate")}):
            create(DB.db_path(), "colab_pools")
            with DB.colab_read_conn() as conn:
                self.assertIsNotNone(conn)
        with DB.colab_read_conn() as conn:
            self.assertIsNone(conn)

    def test_connections_reused_across_reads_and_writes(self):
        RC.log_events([{"kind": "config", "msg": "建库"}])
        RC.records(limit=1)
        opened: list[bool] = []
        real = DB._open_conn

        def spy(path, *, readonly=False):
            opened.append(readonly)
            return real(path, readonly=readonly)
        now = time.time()
        with mock.patch.object(DB, "_open_conn", side_effect=spy):
            for i in range(20):
                RC.log_events([{"kind": "config", "msg": f"e{i}"}], t=now + i)
                DB.keep_hostlog("h1", [{"t": now + i, "kind": "wait", "msg": f"w{i}"}], t=now + i, keep_s=86400)
                DB.keep_usage("h1", [{"s": now + i - 10, "t": now + i, "n": f"j{i}", "p": "p1", "root": "/r", "queue": "q", "st": "done"}],
                              t=now + i, keep_s=86400)
                DB.append_history("p1", [{"t": now + i, "host": "h1", "ok": True}], keep_s=86400, t=now + i)
                RC.records(limit=5)
                DB.query_usage(host="h1")
                DB.read_history("p1")
        self.assertEqual(opened, [])                       # 写连接与只读连接一直开着，没有再开新连接
        self.assertEqual(len(RC.records(host="h1")), 20)

    def test_wal_kept_while_open_and_close_all_releases_handles(self):
        RC.log_events([{"kind": "config", "msg": "a"}])
        self.assertTrue(self._wal().exists())              # 提交只写 WAL，没有因关连接而 checkpoint、删 WAL
        DB.close_all()
        self.assertFalse(self._wal().exists())             # close_all 关掉最后一个连接：checkpoint 后删 WAL，句柄全放掉（Windows 能删临时目录）
        self.assertEqual([e["msg"] for e in RC.records()], ["a"])

    def test_switching_state_dir_closes_old_db_connections(self):
        RC.log_events([{"kind": "config", "msg": "A"}])
        wal_a = self._wal()
        self.assertTrue(wal_a.exists())
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state2")}):
            RC.log_events([{"kind": "config", "msg": "B"}])
            self.assertFalse(wal_a.exists())               # 连接池只留当前这个库：旧库的连接都关了
            self.assertEqual([e["msg"] for e in RC.records()], ["B"])
        self.assertEqual([e["msg"] for e in RC.records()], ["A"])

    def test_replaced_db_file_reopens_new_inode(self):
        RC.log_events([{"kind": "config", "msg": "旧库"}])
        shutil.rmtree(ST.state_root())                    # 删库重建（恢复同理）：同一路径换了 inode
        RC.log_events([{"kind": "config", "msg": "新库"}])
        self.assertEqual([e["msg"] for e in RC.records()], ["新库"])

    def test_threads_share_pool_without_errors(self):
        now = time.time()
        errs: list[BaseException] = []

        def work(k: int):
            try:
                for i in range(25):
                    RC.log_events([{"kind": "config", "host": "h1", "msg": f"t{k}-{i}"}], t=now + i)
                    DB.keep_hostlog(f"h{k}", [{"t": now + i, "kind": "wait", "msg": f"w{i}"}], t=now + i, keep_s=86400)
                    RC.records(limit=3)
                    DB.query_usage(host="h1")
            except BaseException as e:                     # noqa: BLE001 — 收集给主线程断言
                errs.append(e)
        ths = [threading.Thread(target=work, args=(k,)) for k in range(8)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        self.assertEqual(errs, [])
        self.assertEqual(len(RC.records(host="h1")), 8 * 25 + 25)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 8 * 25)


class WaitHistoryTest(_IsolatedStoreCase, LargeTest):
    def test_month_query_and_payload(self):
        now, keep = 1800000000, 30 * 86400
        rows = [dict(t=t, kind="wait", project="p1", root="/r", queue="q", name=f"job{i}",
                     why=f"剩余 {i % 41 / 10:.1f} GiB", msg="等待资源")
                for i, t in enumerate(range(now - keep, now, 30))]
        DB.keep_hostlog("h1", rows, t=now)

        def query():
            start = time.process_time()
            result = RC.project_timeline_events("p1", ["h1"], now - keep)[0]["h1"]
            return time.process_time() - start, result

        raw_time, before = query()
        DB.keep_hostlog("h1", [], t=now, keep_s=keep)
        compact_time, after = query()
        self.assertEqual(before, after)
        self.assertEqual(len(after), 1)
        self.assertEqual((after[0]["n"], after[0]["first_t"], after[0]["t"]), (len(rows), now - keep, now - 30))
        self.assertEqual(after[0]["sample_name"], rows[-1]["name"])
        self.assertLess(DB.stats()["rows"]["hostlog"], len(rows) // 20)
        self.assertLess(len(json.dumps(after)) * 1000, len(json.dumps(rows)))
        self.assertLess(compact_time * 3, raw_time)


class StoreRecentBatch639Test(_IsolatedStoreCase, MediumTest):
    """#639：worker 每轮带回的事件、用量绝大多数上一轮写过，跳过不再编码与插入，结果与每次都插一遍（INSERT OR IGNORE）相同。"""

    def test_wait_ttl_replay_and_late_arrival(self):
        now = 1800000000
        rows = [dict(kind="wait", t=now + i, project="p1", name=str(i), why="余量 1.2", detail="明细") for i in range(3)]
        dep = dict(rows[0], kind="dep")
        keep = 30 * 86400
        DB.keep_hostlog("h1", rows + [dep], t=now + 3, keep_s=keep)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 4)
        later = now + 2 * 86400
        DB.keep_hostlog("h1", [], t=later, keep_s=keep)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 2)
        self.assertEqual(DB.keep_hostlog("h1", rows, t=later, keep_s=keep), 0)
        self.assertEqual(DB.keep_hostlog("h1", [dict(rows[0], t=now + 10)], t=later, keep_s=keep), 1)
        with DB._read_conn(DB.db_path()) as conn:
            events = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM hostlog")]
        self.assertIn(dep, events)
        self.assertFalse(any("detail" in e for e in events if e["kind"] == "wait"))
        interval, = RC.project_timeline_events("p1", ["h1"], now)[0]["h1"]
        self.assertEqual((interval["first_t"], interval["t"], interval["n"]), (now, now + 10, 4))
        DB.keep_hostlog("h1", [], t=now + keep + 11, keep_s=keep)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 0)
        with DB._read_conn(DB.db_path()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM wait_seen").fetchone()[0], 0)

    def test_repeat_hostlog_batch_encodes_only_new_events(self):
        now = time.time()
        evs = [{"t": now - 100 + i, "kind": "wait", "msg": f"m{i}"} for i in range(100)]
        DB.keep_hostlog("h1", evs, t=now, keep_s=30 * 86400)
        nxt = evs[1:] + [{"t": now + 1, "kind": "wait", "msg": "新的"}]
        with mock.patch.object(DB, "_hostlog_params", wraps=DB._hostlog_params) as spy:
            self.assertEqual(DB.keep_hostlog("h1", nxt, t=now + 60, keep_s=30 * 86400), 1)
        self.assertEqual(spy.call_count, 1)
        changed = [dict(e) for e in nxt]
        changed[5]["msg"] = "内容变了"                     # 同一时刻同一类、内容不同：照常算去重键并写入
        DB.keep_hostlog("h1", changed, t=now + 120, keep_s=30 * 86400)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 102)

    def test_retention_deleted_rows_come_back_when_resent_inside_window(self):
        now = time.time()
        old = {"t": now - 10 * 86400, "kind": "wait", "msg": "十天前"}
        fresh = {"t": now, "kind": "wait", "msg": "刚才"}
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=30 * 86400)
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=5 * 86400)      # 保留期缩短：十天前那条删了
        self.assertEqual(DB.stats()["rows"]["hostlog"], 1)
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=30 * 86400)     # 再放宽：它早于上一批那次的保留期界，不按备忘跳过，照常补回
        self.assertEqual(sorted(e["msg"] for e in RC.records(host="h1")), ["刚才", "十天前"])

    def test_usage_rows_dropped_by_key_are_rewritten(self):
        now = time.time()
        row = {"s": now - 100, "t": now - 10, "n": "j1", "p": "p1", "root": "/r", "queue": "q", "st": "done"}
        key = (round(row["s"]), "j1", "/r", "q")
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)
        DB.drop_usage_rows("h1", {key})
        self.assertEqual(DB.query_usage(host="h1"), [])
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)            # 按键删过：备忘作废，同一批再来要写回
        self.assertEqual([r["n"] for _, r in DB.query_usage(host="h1")], ["j1"])
        DB.keep_usage("h1", [{**row, "st": "failed"}], t=now, keep_s=30 * 86400, replace_keys={key})
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)            # 原子替换后仍按唯一键忽略旧内容
        self.assertEqual([r["st"] for _, r in DB.query_usage(host="h1")], ["failed"])
        with mock.patch.object(DB, "_usage_params", wraps=DB._usage_params) as spy:
            DB.keep_usage("h1", [row], t=now + 60, keep_s=30 * 86400)
        self.assertEqual(spy.call_count, 0)


class _Rec(dict):
    """记下筛选函数读了哪些字段；整个遍历（items、拷贝）记成 *。"""

    def __init__(self, *a, seen: set):
        super().__init__(*a)
        self.seen = seen

    def get(self, k, d=None):
        self.seen.add(k)
        return super().get(k, d)

    def __getitem__(self, k):
        self.seen.add(k)
        return super().__getitem__(k)

    def __contains__(self, k):
        self.seen.add(k)
        return super().__contains__(k)

    def __iter__(self):
        self.seen.add("*")
        return super().__iter__()

    def keys(self):
        self.seen.add("*")
        return super().keys()

    def items(self):
        self.seen.add("*")
        return super().items()

    def values(self):
        self.seen.add("*")
        return super().values()


class RecordCats639Test(_IsolatedStoreCase, MediumTest):
    """#639：记录页分类计数按投影增量累加，与逐行扫一遍逐类相同；只解析新行与行数变了的那几天。"""

    EVENTS = [
        {"kind": "host_down", "host": "h1", "msg": "h1 掉线"},
        {"kind": "config", "hosts": ["h1", "h2"], "msg": "改配置"},
        {"kind": "config", "who": "amy", "msg": "amy 改的"},
        {"kind": "config", "msg": "提到 amy 的老记录"},
        {"kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "暂停 p1"},
        {"kind": "override", "okind": "guest", "target": "p1,p2", "host": "h2", "msg": "借给 p1、p2"},
        {"kind": "pool", "hosts": ["h1"], "project": "p2", "msg": "p2 搬到 h1"},
        {"kind": "report", "reporter": "amy", "report_id": "r1", "msg": "报告"},
        {"kind": "report_triage", "report_id": "r1", "msg": "处置"},
        {"kind": "fleet_down", "host": "s1", "msg": "s1 掉线"},
        {"kind": "account", "msg": "加人"},
        {"kind": "session_notify", "project": "p1", "projects": ["p1"], "msg": "推送"},
        {"kind": "renew", "host": "h2", "msg": "续租"},
    ]

    def _seed(self, now: float) -> None:
        RC.log_events([dict(e) for e in self.EVENTS], t=now - 3 * 86400)
        for i, h in enumerate(("h1", "h2", "h3")):
            DB.keep_hostlog(h, [{"t": now - d * 86400 - i, "kind": k, "project": p, "msg": f"{h} {k} {d}"}
                                for d in range(0, 20, 3) for k, p in (("wait", "p1"), ("drain", None), ("gate", "p2"))],
                            t=now, keep_s=30 * 86400)

    def _sees(self):
        if not U.path().is_file():
            fixtures.add_account("boss", "admin", "test", t=1700000000)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        return {"boss": U.visible(boss), "amy": U.visible(amy, U.Access({"p1"}, {"h1"}, {"h1"})), "all": None}

    def _assert_same(self, sees):
        for name, see in sees.items():
            for kw in ({}, {"host": "h1"}, {"who": "amy"}, {"host": "h2", "who": "amy"}):
                fast, slow = Counter(), Counter()
                RC.records(limit=3, out_cats=fast, see=see, **kw)
                RC.records(limit=3, out_cats=slow, see=(lambda e: True) if see is None else (lambda e, f=see: f(e)), **kw)   # 没声明字段：逐行老路
                self.assertEqual(fast, slow, (name, kw))

    def test_visible_reads_only_declared_fields(self):
        sees = self._sees()
        seen: set = set()
        for see in (sees["boss"], sees["amy"]):
            self.assertEqual(see.fields, U.SEE_FIELDS)
            for e in self.EVENTS + [{"kind": "wait", "host": "h1", "project": "p1", "msg": "x"}]:
                see(_Rec(e, seen=seen))
        self.assertLessEqual(seen, set(U.SEE_FIELDS))

    def test_incremental_counts_equal_full_scan(self):
        now = time.time()
        self._seed(now)
        sees = self._sees()
        self._assert_same(sees)                            # 冷
        self._assert_same(sees)                            # 热
        RC.log_events([{"kind": "config", "host": "h1", "who": "amy", "msg": "新的"}], t=now)
        DB.keep_hostlog("h1", [{"t": now + 1, "kind": "wait", "project": "p1", "msg": "新 hostlog"}], t=now + 1, keep_s=30 * 86400)
        self._assert_same(sees)                            # 有新行
        DB.keep_hostlog("h2", [{"t": now + 2, "kind": "wait", "project": "p1", "msg": "保留期前移"}], t=now + 2, keep_s=7 * 86400)
        self._assert_same(sees)                            # 保留期删了几天的旧行
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state2")}):
            self._seed(now)
            self._assert_same(sees)                        # 换了库：行 id 从头算

    def test_warm_counts_parse_only_new_rows(self):
        now = time.time()
        self._seed(now)
        see = self._sees()["boss"]
        RC.records(limit=3, out_cats=Counter(), see=see)
        parsed: list[int] = []
        real = DB.record_rows

        def spy(*a, **k):
            got = real(*a, **k)
            parsed.append(len(got))
            return got
        with mock.patch.object(DB, "record_rows", side_effect=spy):
            RC.records(limit=3, out_cats=Counter(), see=see)
            self.assertEqual(parsed, [])                   # 什么都没变：一行都不解析
            DB.keep_hostlog("h3", [{"t": now + 5, "kind": "wait", "project": "p1", "msg": "一条新的"}], t=now + 5)
            RC.records(limit=3, out_cats=Counter(), see=see)
        self.assertEqual(sum(parsed), 1)                   # 只解析这一条新行

    def test_record_rows_day_and_host_order_index_plans(self):
        """#1577：record_rows(day=...) 走时间索引而非 INTEGER PRIMARY KEY，按 host 查 events 无临时 B-Tree。"""
        now = 1_760_000_000.0
        self._seed(now)
        day = int(now // 86400)
        plans: list[tuple[str, str]] = []
        real_read = DB._read_conn

        @contextmanager
        def spy_read(path):
            with real_read(path) as conn:
                class _Spy:
                    def execute(self, sql, params=()):
                        if sql.lstrip().startswith("SELECT") and "sqlite_master" not in sql:
                            plans.append((sql, _explain(conn, sql, tuple(params))))
                        return conn.execute(sql, params)
                yield _Spy()

        with mock.patch.object(DB, "_read_conn", side_effect=spy_read):
            DB.record_rows("events", since=0.0, after=0, upto=100, day=day)
            DB.record_rows("hostlog", since=0.0, after=0, upto=100, day=day)
            DB.record_rows("events", since=0.0, host="h1", after=0, upto=100, day=day)
            DB.record_rows("hostlog", since=0.0, host="h1", after=0, upto=100, day=day)
            ev_rows = list(DB.iter_records_merged(host="h1", since=now - 10 * 86400, before=now + 10, include_hostlog=False))
        self.assertTrue(ev_rows)
        self.assertEqual(len(plans), 5)
        self.assertIn("idx_events_t", plans[0][1])
        self.assertNotIn("INTEGER PRIMARY KEY (rowid>", plans[0][1])
        self.assertIn("idx_hostlog_t", plans[1][1])
        self.assertNotIn("INTEGER PRIMARY KEY (rowid>", plans[1][1])
        self.assertIn("idx_event_hosts_host_t", plans[2][1])
        self.assertIn("idx_hostlog_host_t", plans[3][1])
        self.assertIn("idx_event_hosts_host_t", plans[4][1])
        self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plans[4][1])
        times = [(r[2].get("t"), r[0]) for r in ev_rows]
        self.assertEqual([t[0] for t in times], sorted([t[0] for t in times], reverse=True))


class ProjectEvents639Test(_IsolatedStoreCase, MediumTest):
    """#639：项目页事件在 SQL 里先筛掉别的项目与报告；窗口前只按 (kind, t) 索引取要带过来的几类。"""

    def test_hostlog_carry_and_prefilter(self):
        now = 1700500000
        since, carry = now - 2 * 86400, now - 30 * 86400
        DB.keep_hostlog("h1", [
            {"t": now - 5 * 86400, "kind": "host_down", "msg": "五天前掉线未恢复"},
            {"t": now - 5 * 86400, "kind": "wait", "project": "p1", "msg": "五天前普通事件"},
            {"t": now - 3600, "kind": "wait", "project": "p1", "msg": "本项目"},
            {"t": now - 3600, "kind": "wait", "project": "p2", "msg": "别的项目"},
            {"t": now - 3600, "kind": "renew", "msg": "无归属"},
            {"t": now - 3600, "kind": "report", "msg": "报告不算"},
        ], t=now)
        got = RC.project_host_events("p1", ["h1"], since, carry_since=carry)
        self.assertEqual([e["msg"] for e in got["h1"]], ["五天前掉线未恢复", "本项目", "无归属"])
        conn = sqlite3.connect(str(DB.db_path()))
        try:
            ks = sorted(RC._CARRY_KINDS)
            tks = sorted(RC.PROJECT_TIMELINE_KINDS)
            plan = _explain(conn, f"SELECT id FROM hostlog WHERE +host IN (?) AND t >= ? AND t < ? AND kind IN ({','.join('?' for _ in ks)}) "
                                  f"AND {DB._MINE_SQL.format(p='')}", ("h1", carry, since, *ks, "p1"))
            self.assertIn("idx_hostlog_kind_t", plan)
            plan = _explain(conn, f"SELECT id FROM hostlog WHERE host IN (?) AND t >= ? AND {DB._MINE_SQL.format(p='')} "
                                  f"AND +kind IN ({','.join('?' for _ in tks)})", ("h1", since, "p1", *tks))
            self.assertIn("idx_hostlog_host_t", plan)
        finally:
            conn.close()

    def test_project_events_sig_isolates_unrelated_hosts(self):
        """#1589：project_events_sig 隔离无关主机写入，精确响应本项目主机与全局指令变更及 usage 开关。"""
        now = 1700500000
        sig_no_u = DB.project_events_sig("p1", ["h1"], include_usage=False)
        sig_u = DB.project_events_sig("p1", ["h1"], include_usage=True)
        # 无关主机写 hostlog / usage / events、无关项目写全局 override：签名均保持不变
        DB.keep_hostlog("other-h", [{"t": now, "kind": "wait", "project": "p2", "msg": "w"}], t=now)
        DB.keep_usage("other-h", [{"s": now - 60, "t": now, "p": "p2", "n": "j", "g": [], "st": "done"}], keep_s=None, t=now)
        DB.append_events([
            {"t": now, "kind": "host_down", "host": "other-h", "msg": "down"},
            {"t": now, "kind": "override", "okind": "pause", "target": "p2", "act": "add", "msg": "pause p2"},
        ], t=now)
        self.assertEqual(DB.project_events_sig("p1", ["h1"], include_usage=False), sig_no_u)
        self.assertEqual(DB.project_events_sig("p1", ["h1"], include_usage=True), sig_u)
        # 本项目主机写 usage：仅 include_usage=True 失效
        DB.keep_usage("h1", [{"s": now - 60, "t": now, "p": "p2", "n": "j1", "g": [], "st": "done"}], keep_s=None, t=now)
        self.assertEqual(DB.project_events_sig("p1", ["h1"], include_usage=False), sig_no_u)
        sig_u2 = DB.project_events_sig("p1", ["h1"], include_usage=True)
        self.assertNotEqual(sig_u2, sig_u)
        # 本项目主机写 hostlog 与本项目全局 override：均失效
        DB.keep_hostlog("h1", [{"t": now, "kind": "wait", "project": "p1", "msg": "w1"}], t=now)
        sig_hl = DB.project_events_sig("p1", ["h1"], include_usage=False)
        self.assertNotEqual(sig_hl, sig_no_u)
        DB.append_events([{"t": now, "kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "pause p1"}], t=now)
        self.assertNotEqual(DB.project_events_sig("p1", ["h1"], include_usage=False), sig_hl)


class StorePy38CompatTest(SmallTest):
    """Python 3.8 兼容红线：worker-py38 编译目标与 state.py 零顶层依赖 store.py。"""

    def test_worker_py38_targets_parse_and_state_does_not_import_store(self):
        for rel in ("tools/issue_watch.py", "labmon/state.py", "labmon/worker/pure.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            ast.parse(src, filename=rel, feature_version=(3, 8))
        state_src = (ROOT / "labmon" / "state.py").read_text(encoding="utf-8")
        tree = ast.parse(state_src, filename="labmon/state.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(a.name.endswith("store") for a in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "store")
                self.assertFalse(any(a.name == "store" for a in node.names))


if __name__ == "__main__":
    unittest.main()
