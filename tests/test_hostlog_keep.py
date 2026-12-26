"""hostlog 落 SQLite 后的去重与保留期（#610 的口径搬到 store.keep_hostlog，#511）：2 万行的旧 hostlog 首轮一次性迁入，
之后连续 10 轮各来 1 条新事件，每轮不整份重写、不解析存量行；去重与 30 天修剪的结果与逐行全读的做法一致。断言的是写入次数与解析行数（计数不计时）。"""
from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import fixtures
from tests.sizes import LargeTest  # noqa: E402
from labmon import overview as O
from labmon import state as ST
from labmon import store as DB
from labmon.worker import pure as P

NOW = 1.79e9
NR = 20000


def canon(r: dict) -> str:
    return json.dumps(r, ensure_ascii=False, sort_keys=True)


def hostlog_rows(hid: str) -> list[dict]:
    """直接读库里这台的 hostlog 行（不经被测代码）。"""
    conn = sqlite3.connect(str(DB.db_path()))
    try:
        return [json.loads(p) for (p,) in conn.execute("SELECT payload FROM hostlog WHERE host = ? ORDER BY id", (hid,))]
    finally:
        conn.close()


class Count:
    """数解析了多少行 JSON（state、worker.pure、store 里的 json.loads 与 parse_rows 都算）与整份覆盖写了几次。"""

    def __init__(self):
        self.n, self.writes = 0, 0
        real, me = json, self

        class J:
            def __getattr__(_, k):
                return getattr(real, k)

            @staticmethod
            def loads(*a, **k):
                me.n += 1
                return real.loads(*a, **k)

        pr, wa = ST.parse_rows, ST.write_atomic

        def parse_rows(text):
            out = pr(text)
            me.n += len(out)
            return out

        def write_atomic(*a, **k):
            me.writes += 1
            return wa(*a, **k)

        self._p = [mock.patch.object(ST, "json", J()), mock.patch.object(P, "json", J()), mock.patch.object(DB, "json", J()),
                   mock.patch.object(ST, "parse_rows", parse_rows),
                   mock.patch.object(ST, "write_atomic", write_atomic), mock.patch.object(O, "write_atomic", write_atomic)]

    def __enter__(self):
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


class HostlogKeepTest(LargeTest):
    def setUp(self):
        fixtures.isolated(self)
        self.sd = ST.state_dir()
        self.f = self.sd / "hostlog" / "h1.jsonl"
        self.f.parent.mkdir(parents=True)

    def _write_legacy(self, kind="dep"):
        # 首行在保留期线前 5 轮多一点：第 5 轮起最早的几条过了保留期
        t0 = NOW - O.LOG_KEEP_S + 5 * 60 - 30
        self.ev = [{"t": round(t0 + k * (NOW - t0) / NR, 3), "kind": kind, "msg": f"等待 j{k % 50}"} for k in range(NR)]
        self.f.write_text("".join(canon(e) + "\n" for e in self.ev))     # 升级前的旧文件

    def test_append_only_and_trim(self):
        self._write_legacy()
        O._keep_log(self.sd, "h1", self.ev[-100:], NOW)          # 升级后第一轮：旧文件一次性迁入
        self.assertFalse(self.f.exists())
        self.assertTrue(Path(str(self.f) + DB.MIGRATED_SUFFIX).is_file())
        self.assertEqual(len(hostlog_rows("h1")), NR)
        per_round = []
        for r in range(1, 11):
            t = NOW + 60 * r
            self.ev.append({"t": t - 5, "kind": "dep", "msg": f"新事件 {r}"})
            self.ev.append({"t": t - 4, "kind": "start", "msg": "起止不存"})
            with Count() as c:
                O._keep_log(self.sd, "h1", self.ev[-100:], t)
            per_round.append((c.writes, c.n))
        # 每轮不整份重写、不解析存量行（改前 3000 行以上每轮整份解析并重写）
        self.assertEqual(per_round, [(0, 0)] * 10, per_round)
        rows = hostlog_rows("h1")
        self.assertEqual(len(rows), len({canon(r) for r in rows}))
        t_last = NOW + 60 * 10
        want = [canon(e) for e in self.ev if e["kind"] not in O.LOG_SKIP and e["t"] >= t_last - O.LOG_KEEP_S]
        self.assertEqual(sorted(canon(r) for r in rows), sorted(want))

    def test_migrated_wait_intervals_survive_replay(self):
        self._write_legacy("wait")
        O._keep_log(self.sd, "h1", self.ev[-100:], NOW)
        rows = hostlog_rows("h1")
        # 24 小时前按整小时压缩，近期明细原样保留。
        before = (NOW - 86400) // 3600 * 3600
        recent = [e for e in self.ev if e["t"] >= before]
        self.assertEqual([r for r in rows if r["t"] >= before], recent)
        intervals = [r for r in rows if r["t"] < before]
        self.assertEqual(len(intervals), len({e["t"] // 3600 for e in self.ev if e["t"] < before}))
        self.assertEqual(sum(r["n"] for r in intervals) + len(recent), NR)
        DB.close_all()
        O._keep_log(self.sd, "h1", self.ev[NR // 2: NR // 2 + 50] + self.ev[-100:], NOW + 1)
        self.assertEqual(hostlog_rows("h1"), rows)

    def test_replayed_old_events_not_duplicated(self):
        """Agent 重放、worker 重启后带回的旧事件（库里中段的、与写入顺序不一致的）照样认得出；库里没有的旧事件补上。"""
        self._write_legacy()
        O._keep_log(self.sd, "h1", self.ev[-100:], NOW)
        mid = self.ev[NR // 2: NR // 2 + 50]
        gap = {"t": self.ev[NR // 3]["t"] + 0.5, "kind": "dep", "msg": "中间漏掉的一条"}
        O._keep_log(self.sd, "h1", self.ev[-100:] + mid + [gap] + self.ev[-103:-100], NOW + 1)
        rows = hostlog_rows("h1")
        self.assertEqual(len(rows), NR + 1)
        self.assertEqual(len(rows), len({canon(r) for r in rows}))
        DB.close_all()                                            # 看板重启：进程内缓存没了也一样
        O._keep_log(self.sd, "h1", self.ev[-100:] + mid + [gap], NOW + 2)
        self.assertEqual(len(hostlog_rows("h1")), NR + 1)


if __name__ == "__main__":
    unittest.main()
