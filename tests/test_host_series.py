"""主机曲线的增量读取、迁移与采集契约。全部使用合成样本。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import sys
import threading
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import Clock, fake_status, isolated  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from labmon import host_series as HS, overview as O, pool as P, state as S  # noqa: E402

DAY = 86400
NOW = 1800000000 // DAY * DAY
KEEP = 30 * DAY


def _write(path, rows):
    S.write_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


class WindowTest(SmallTest):
    def setUp(self):
        self.path = isolated(self) / "rows.jsonl"
        self.addCleanup(S._WINDOWS.clear)
        S._WINDOWS.clear()

    def times(self, since=0):
        return [r["t"] for r in S.cached_rows_since(self.path, since)]

    def test_cold_bytes_hot_reads_and_append(self):
        p = self.path
        self.assertEqual(self.times(), [])
        p.touch()
        self.assertEqual(self.times(), [])
        _write(p, ({"t": t, "pad": "字" * 10} for t in range(0, KEEP, 60)))
        with p.open("rb") as src:
            reader = mock.MagicMock(wraps=src)
            reader.__enter__.return_value = reader
            with mock.patch("builtins.open", return_value=reader):
                self.assertEqual(self.times(KEEP - DAY), list(range(KEEP - DAY, KEEP, 60)))
            self.assertLess(sum(c.args[0] for c in reader.read.call_args_list), p.stat().st_size // 10)
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            with mock.patch("builtins.open", side_effect=AssertionError):
                self.assertEqual(len(self.times(KEEP - DAY)), 1440)
            self.assertEqual(loads.call_count, 0)
            for i in range(100):
                S.append_row(p, {"t": KEEP + i})
                self.assertEqual(self.times(KEEP - DAY + i)[-1], KEEP + i)
            self.assertEqual(loads.call_count, 100)
        win = next(iter(S._WINDOWS.values()))
        self.assertLess(win.raw_bytes, p.stat().st_size // 10)
        self.assertEqual(win.offset, p.stat().st_size)

    def test_change_identity_and_root(self):
        p = self.path
        _write(p, [{"t": 1}])
        self.assertEqual(self.times(), [1])
        _write(p, [{"t": 2}])
        self.assertEqual(self.times(), [2])
        before = p.stat().st_mtime_ns
        p.write_bytes(b'{"t": 3}\n')
        os.utime(p, ns=(before + 1000000000,) * 2)
        self.assertEqual(self.times(), [3])
        p.write_bytes(b'{"t": 400}\n')
        os.utime(p, ns=(before - 1000000000,) * 2)
        self.assertEqual(self.times(), [400])
        p.write_bytes(b'{"t":5}\n')
        self.assertEqual(self.times(), [5])
        p.unlink()
        self.assertEqual(self.times(), [])
        _write(p, [{"t": 6, "h": 9}])
        self.assertEqual(self.times(), [6])
        self.assertEqual(S.cached_rows_since(p, 8, ts_key="h"), [{"t": 6, "h": 9}])
        self.path = p.parent / "other" / p.name
        _write(self.path, [{"t": 7}])
        self.assertEqual(self.times(), [7])
        with mock.patch.object(S.os, "getpid", return_value=-1):
            with mock.patch.object(S, "_reverse_window", wraps=S._reverse_window) as cold:
                self.assertEqual(self.times(), [7])
                self.assertEqual(cold.call_count, 1)

    def test_utf8_tail_disorder_and_rewind(self):
        p = self.path
        self.enterContext(mock.patch.object(S, "_TAIL_CHUNK_BYTES", 5))
        data = '{"t":4,"字":"曲线"}'.encode()
        p.write_bytes(b'{"t":1}\n' + data[:-3])
        self.assertEqual(self.times(), [1])
        with p.open("ab") as out:
            out.write(data[-3:])
        self.assertEqual(self.times(), [1, 4])
        self.assertEqual(next(iter(S._WINDOWS.values())).offset, 8)
        with p.open("ab") as out:
            out.write(b'\n{"t":3}\n{"t":9}\n{"t":2}\n')
        self.assertEqual(self.times(3), [4, 3, 9])
        self.assertEqual(self.times(4), [4, 9])
        self.assertEqual(self.times(), [1, 4, 3, 9, 2])
        self.assertEqual(S.cached_rows_since(p, 0)[1]["字"], "曲线")

    def test_append_race_rebuilds_from_new_inode(self):
        p = self.path
        _write(p, [{"t": 1}])
        self.assertEqual(self.times(), [1])
        offset = p.stat().st_size
        S.append_row(p, {"t": 2})
        scan = S.scan_jsonl

        def replace(path, start, ino):
            self.assertEqual(start, offset)
            result = scan(path, start, ino)
            _write(p, [{"t": 3}])
            return result

        with mock.patch.object(S, "scan_jsonl", side_effect=replace) as hot:
            self.assertEqual(self.times(), [3])
            self.assertEqual(hot.call_count, 1)
        win = next(iter(S._WINDOWS.values()))
        self.assertEqual(win.sig, S.file_sig(p))
        self.assertEqual(win.raw_bytes, p.stat().st_size)

    def test_unstable_read_and_eviction(self):
        p = self.path
        _write(p, [{"t": 1}])
        original = S._reverse_window

        def race(*args):
            out = original(*args)
            if cold.call_count == 1:
                _write(p, [{"t": 2}])
            return out

        with mock.patch.object(S, "_reverse_window", side_effect=race) as cold:
            self.assertEqual(self.times(), [2])
            self.assertEqual(cold.call_count, 2)
        for knob, limit in (("_ROWS_CACHE_MAX", 1), ("_ROWS_CACHE_MAX_BYTES", 12)):
            with mock.patch.object(S, knob, limit):
                other = p.with_name("other")
                _write(other, [{"t": 3}])
                S.cached_rows_since(other, 0)
                self.assertEqual(len(S._WINDOWS), 1)
                with mock.patch.object(S, "_reverse_window", wraps=original) as cold:
                    self.assertEqual(self.times(), [2])
                    self.assertEqual(cold.call_count, 1)
        with mock.patch.object(S, "_ROWS_CACHE_MAX_BYTES", 1):
            self.assertEqual(self.times(), [2])
            self.assertFalse(S._WINDOWS)


def _writer(base, barrier, label):
    barrier.wait(timeout=10)
    for i in range(8):
        HS.append_sample(base, "h", {"t": NOW + 3600, "id": [label, i]}, KEEP, NOW + 3600)


class ShardTest(SmallTest):
    def setUp(self):
        self.base = isolated(self) / "series"
        self.root = self.base / "h1"
        self.old = self.base / "h1.jsonl"

    def add(self, t, now=None):
        HS.append_sample(self.base, "h1", {"t": t}, KEEP, t if now is None else now)

    def test_daily_append_boundary_and_hourly_parts(self):
        edge = NOW - KEEP
        for age in range(31, 0, -1):
            self.add(NOW - age * DAY)
        self.add(edge + 3600)
        files = {p: S.file_sig(p) for p in self.root.glob("*.jsonl")}
        self.add(NOW)
        self.assertFalse((self.root / HS._day(edge - DAY)).exists())
        active = self.root / HS._day(NOW)
        sig = S.file_sig(active)
        self.add(NOW + 1)
        self.assertEqual(sig[0], S.file_sig(active)[0])
        self.assertEqual(active.stat().st_size - sig[2], len(json.dumps({"t": NOW + 1})) + 1)
        self.add(NOW + 3599)
        self.assertEqual(HS.read_window(self.base, "h1", 0)[0]["t"], edge)
        self.add(NOW + 3600)
        self.assertEqual(HS.read_window(self.base, "h1", 0)[0]["t"], edge + 3600)
        for path, before in files.items():
            if path.name > HS._day(edge):
                self.assertEqual(S.file_sig(path), before)
        hour = self.root / (HS._day(edge)[:8] + "-02.jsonl")
        _write(hour, [{"t": edge + 7200}])
        self.assertIn({"t": edge + 7200}, list(HS.iter_window(self.base, "h1", 0)))
        self.add(NOW + 10800)
        self.assertFalse(hour.exists())

    def test_restart_before_and_after_publish(self):
        rows = [{"t": NOW - DAY}, {"t": NOW, "v": 1}, {"t": NOW, "v": 2}]
        _write(self.old, rows)
        before = HS.series_signature(self.base, "h1")
        replace = os.replace

        def stop(src, dst):
            if dst == self.root:
                raise OSError
            replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=stop), self.assertRaises(OSError):
            self.add(NOW)
        self.assertEqual(HS.read_window(self.base, "h1", 0), rows)
        self.assertEqual(HS.series_signature(self.base, "h1"), before)
        unlink = Path.unlink

        def interrupt(path):
            if path == self.old:
                raise OSError
            unlink(path)

        with mock.patch.object(Path, "unlink", interrupt), self.assertRaises(OSError):
            self.add(NOW)
        self.assertTrue(self.old.exists())
        self.assertNotEqual(HS.series_signature(self.base, "h1"), before)
        self.assertEqual(HS.read_window(self.base, "h1", 0), rows)
        self.add(NOW)
        self.assertFalse(self.old.exists())
        self.assertEqual(list(HS.iter_window(self.base, "h1", 0)), rows + [{"t": NOW}])

    def test_mixed_restore_and_disordered_day(self):
        self.add(NOW)
        _write(self.old, [{"t": NOW - KEEP - DAY}, {"t": NOW}])
        self.assertEqual(len(HS.read_window(self.base, "h1", NOW)), 2)
        self.add(NOW + 7200)
        self.assertEqual([r["t"] for r in HS.read_window(self.base, "h1", 0)], [NOW, NOW, NOW + 7200])
        with mock.patch.object(S, "_TAIL_CHUNK_BYTES", 16):
            for _ in range(5):
                self.add(NOW, NOW + 7200)
            S._WINDOWS.clear()
            self.assertEqual(HS.read_window(self.base, "h1", NOW + 7200), [{"t": NOW + 7200}])
        HS.remove_series(self.base, "h1")
        self.assertFalse(self.root.exists())

    def test_missing_series_skips_lock(self):
        self.assertEqual(HS.read_window(self.base, "h1", 0), [])
        self.assertEqual(list(HS.iter_window(self.base, "h1", 0)), [])
        HS.remove_series(self.base, "h1")
        self.assertFalse((self.base / ".h1.lock").exists())

    def test_safe_remove_and_failed_write(self):
        self.add(NOW)
        HS.append_sample(self.base, "h10", {"t": NOW}, KEEP, NOW)
        HS.read_window(self.base, "h1", 0)
        cached = dict(S._WINDOWS)
        with mock.patch.object(S, "append_row", side_effect=OSError), self.assertRaises(OSError):
            self.add(NOW)
        self.assertEqual(dict(S._WINDOWS), cached)
        for invalid in ("", ".", "..", "../h10", "h1/../h10"):
            with self.assertRaises(ValueError):
                HS.remove_series(self.base, invalid)
        other = self.root / "20260230.jsonl"
        other.touch()
        HS.remove_series(self.base, "h1")
        self.assertTrue(other.exists())
        self.assertEqual(HS.read_window(self.base, "h1", 0), [])
        self.assertEqual(HS.read_window(self.base, "h10", 0), [{"t": NOW}])

    def test_ephemeral_both_modes(self):
        for hid, kw in (("push", {"sharded": False}), ("agent", {})):
            h = {"id": hid, "ephemeral": True}
            rows = O._series(h, fake_status(), NOW, **kw)
            base = S.state_dir() / "series"
            self.assertFalse((base / hid).exists())
            self.assertEqual(S.read_rows_since(base / f"{hid}.jsonl", 0), rows)


class ConcurrentTest(MediumTest):
    def test_threads_and_processes(self):
        base = isolated(self) / "series"
        for mode in ("thread", "process"):
            root = base / mode
            HS.append_sample(root, "h", {"t": NOW - KEEP}, KEEP, NOW)
            if mode == "thread":
                barrier = threading.Barrier(2)
                with ThreadPoolExecutor(2) as pool:
                    futures = [pool.submit(_writer, root, barrier, i) for i in range(2)]
                    for future in futures:
                        future.result()
            else:
                ctx = multiprocessing.get_context("spawn")
                barrier = ctx.Barrier(2)
                procs = [ctx.Process(target=_writer, args=(root, barrier, i)) for i in range(2)]
                for proc in procs:
                    proc.start()
                for proc in procs:
                    proc.join(20)
                    self.assertEqual(proc.exitcode, 0)
            rows = HS.read_window(root, "h", 0)
            self.assertEqual(sorted(r["id"] for r in rows), [[i, j] for i in range(2) for j in range(8)])


class ContractTest(MediumTest):
    def setUp(self):
        self.tmp = isolated(self, primary=True, reset_overview=True)
        self.base = S.state_dir() / "series"

    def test_collect_twice_and_old_gpu_columns(self):
        (self.tmp / "hosts.toml").write_text('[[hosts]]\nid="h"\nssh="root@192.0.2.1"\n')
        cards = [{"i": i, "uuid": str(i), "used": 1, "total": 2, "util": 30} for i in range(2)]
        st = fake_status(t=NOW, info={"gpus": cards}, gpu_busy={
            "0": {"m10": 40, "alloc10": 50}, "1": {"m10": 60, "alloc10": 70}})
        rows = [{"t": NOW - i, "gpu": [[1, 2, 30], [1, 2, 30, 10]]} for i in range(740, 0, -1)]
        _write(self.base / "h.jsonl", rows)

        def gather(hosts, *args):
            return hosts, {}, {"ok": True}, {"h": ({"status": st}, None)}

        self.enterContext(mock.patch.object(O, "_gather_hosts", side_effect=gather))
        clock = Clock(fixed=NOW).install(self)
        first = O.collect([], use_ssh=False, write_html=False)["hosts"][0]
        rows.append(first["series"][-1])
        self.assertEqual(first["series"], O._thin(rows))
        self.assertEqual(first["busy"], O.gpu_busy(st, rows))
        self.assertEqual(first["busy"][0]["d1"], 40)
        self.assertEqual(first["busy"][1]["d1cov"], 740)
        clock.advance(60)
        with mock.patch.object(S, "_reverse_window", wraps=S._reverse_window) as cold:
            second = O.collect([], use_ssh=False, write_html=False)["hosts"][0]
            self.assertFalse(any(c.args[0].parent.parent == self.base for c in cold.call_args_list))
        rows.append(second["series"][-1])
        self.assertEqual(rows[-1]["t"], NOW + 60)
        self.assertEqual(second["busy"], O.gpu_busy(st, rows))
        self.assertEqual(second["busy"][1]["alloc_d1cov"], 60)
        self.assertEqual(second["series"], O._thin(rows))

    def test_pool_windows_match_single_files(self):
        hosts = ["h1", "h2"]
        snap = {"generated": NOW + 60, "hosts": [
            {"id": h, "status": {"info": {"cpu_quota": 8, "gpus": [{"i": 0}, {"i": 1, "backend": "mps"}]}}}
            for h in hosts]}

        def results():
            return [P.pool_series("p", snap, range_key=k, pcfg={"active_hosts": hosts})
                    for k in ("24h", "7d", "30d")]

        for i, h in enumerate(hosts):
            _write(self.base / f"{h}.jsonl", [
                {"t": NOW + t, "cpu": v, "gpu": [[1, 4, 0, v], [2, 4, 0, 100]], "mem": v, "lim": 100}
                for v, t in enumerate([-29 * DAY, -6 * DAY, -60, 0, -30, 60, 90][i:])])
        expected = results()
        self.assertEqual([r["covered_buckets"] for r in expected], [2, 3, 4])
        for h in hosts:
            HS.append_sample(self.base, h, {"t": NOW + 120, "cpu": 99}, KEEP, NOW)
        self.assertEqual(results(), expected)

    def test_etags_for_migration_and_append(self):
        from fixtures import make_token, memory_request
        from labmon import users as U
        admin = make_token("boss", "admin", ("read", "admin"))
        member = make_token("member", "user", ("read",))
        (self.tmp / "hosts.toml").write_text(
            '[[hosts]]\nid="h"\nssh="root@192.0.2.1"\n[pools.p]\nhosts=["h"]\nmembers=["member"]\n')
        self.enterContext(mock.patch.object(U, "access", return_value=U.Access(set(), {"h"}, {"h"})))
        snap = {"generated": NOW + 60, "hosts": [{"id": "h", "shared_board": {"online": True},
                                                  "status": {"info": {"cpu_quota": 8}}}]}
        S.save_json(S.state_dir() / "snapshot.json", snap)
        _write(self.base / "h.jsonl", [{"t": NOW, "cpu": 0}])
        tags = {}
        for i in range(3):
            if i:
                HS.append_sample(self.base, "h", {"t": NOW + i, "cpu": i}, KEEP, NOW + i)
            for target in ("pool/p", "host/h"):
                url = f"/api/{target}/series.json?range=24h"
                for token, scope in ((admin, "admin"), (member, "user")):
                    key = target, scope
                    status, headers, body = memory_request(url, token, etag=tags.get(key))
                    self.assertEqual(status, 200, body)
                    data = json.loads(body)
                    self.assertEqual(data["usage"]["scope"], scope)
                    self.assertEqual(data["metrics"]["cpu_used"][-1], i / 2)
                    tag = headers["ETag"]
                    self.assertNotEqual(tag, tags.get(key))
                    tags[key] = tag
                    self.assertEqual(memory_request(url, token, etag=tag)[0], 304)
                self.assertNotEqual(tags[target, "admin"], tags[target, "user"])
