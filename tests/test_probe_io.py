"""单文件探针的单轮进程快照与有界日志读取（#987）。"""
import base64
import io
import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import collect, probe
from tests.sizes import SmallTest


class ProbeIOTest(SmallTest):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = {"root": str(self.root), "jobs": "q.txt", "state": ".", "logs": "."}
        (self.root / "q.txt").write_text("j|echo ok\n", encoding="utf-8")

    def test_tail_boundaries(self):
        path = self.root / "j.log"
        self.assertEqual(probe._tail(path), "")
        for data, limit, expected in [
            (b"", 4, ""),
            (b"abc", 4, "abc"),
            (b"ab\r\n", 4, "ab\r\n"),
            (b"old\nabc", 3, "abc"),
            (b"old\rabc", 3, "abc"),
            (b"old\r\nabc", 4, "abc"),
            (b"partial\r\na\nb\r\nc", 10, "a\nb\r\nc"),
            ("旧行\n新行".encode(), 8, "新行"),
            (b"a\n\xff\n", 4, "a\n\ufffd\n"),
            (b"x" * 10000, 32, ""),
            (b"x" * 10000 + b"\n", 32, ""),
        ]:
            with self.subTest(limit=limit, size=len(data)):
                path.write_bytes(data)
                self.assertEqual(probe._tail(path, limit), expected)

    def test_tail_size_changes_during_read(self):
        class ChangingFile(io.BytesIO):
            def read(self, size=-1):
                pos = self.tell()
                self.truncate(0)
                self.seek(0)
                self.write(replacement)
                self.seek(pos)
                return super().read(size)

        for replacement, expected in [(b"", ""), (b"a\nb\nc\nd\n" * 10, "c\nd\n")]:
            with mock.patch.object(probe, "open", return_value=ChangingFile(b"a\nb\nc\nd\n"), create=True):
                self.assertEqual(probe._tail("j.log", 4), expected)

    def test_tail_rewrite_between_full_reads(self):
        path = self.root / "queue.log"
        size = probe.TAIL_BYTES
        path.write_bytes(b"old ".rjust(size) + b"137\n".ljust(size))
        reads = []
        with path.open("rb") as f:
            read = f.read

            def rewrite_then_read(count):
                if len(reads) == 1:
                    # 新文件只有前半段，与旧文件末块拼起来才会出现退出码 137。
                    path.write_bytes("2026-01-01 00:00:01Z 失败 j 退出码 ".encode().rjust(size))
                block = read(count)
                reads.append((count, len(block)))
                return block

            f.read = rewrite_then_read
            with mock.patch.object(probe, "open", return_value=f, create=True):
                result = probe._tail(path, probe.QLOG_TAIL_MAX_BYTES, probe.QLOG_LINES)
        self.assertEqual(reads, [(size, size), (size, size)])
        self.assertEqual(result, "")

    def test_queue_unicode_whitespace_tail(self):
        path = self.root / "queue.log"
        lines = ["记录 %d" % i for i in range(probe.QLOG_LINES)]
        for space in ("　", "\u00a0"):
            with self.subTest(space=repr(space)):
                blank = (space + "\n").encode()
                tail = blank * (probe.TAIL_BYTES // len(blank) + 1)
                path.write_bytes("\n".join(lines).encode() + b"\n" + tail)
                self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], lines)

    def test_queue_log_read_budget_and_collect(self):
        path = self.root / "queue.log"
        data = (b"x" * 63 + b"\n") * 65536
        data += ("\r\n".join("记录 %d" % i for i in range(405)) +
                 "\n2026-01-01 00:00:00Z 开始 j\r\n2026-01-01 00:00:01Z 失败 j 退出码 137  \n\n").encode()
        path.write_bytes(data)
        (self.root / "j.failed").touch()
        reads = []

        def count_open(name, *args, **kwargs):
            f = open(name, *args, **kwargs)
            if Path(name) == path:
                f.read = mock.Mock(wraps=f.read)
                reads.append(f.read)
            return f

        with mock.patch.object(probe, "open", count_open, create=True):
            raw = probe.queue_gpu_queue(self.queue)
        self.assertEqual(raw["log_tail"], data.decode().strip().splitlines()[-400:])
        _, jobs = collect.parse_gpu_queue(raw, 0)
        self.assertEqual((jobs[0]["killed"], jobs[0]["end_ts"] - jobs[0]["start_ts"]), (137, 1))
        sizes = [call.args[0] if call.args else -1 for read in reads for call in read.call_args_list]
        self.assertTrue(sizes and min(sizes) > 0, sizes)
        self.assertLessEqual(sum(sizes), 4001 + probe.TAIL_BYTES + 1)

    def test_long_queue_lines_and_in_place_append(self):
        path = self.root / "queue.log"
        lines = ["记录 %d %s" % (i, "a" * 300) for i in range(400)]
        path.write_bytes(b"x" * (2 << 20) + b"\n" + "\r\n".join(lines).encode())
        self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], lines)
        stamp = self.root.stat()
        with path.open("ab") as f:
            f.write(b"\nnew\n")
        os.utime(self.root, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], lines[1:] + ["new"])
        with path.open("ab") as f:
            f.write(b"\n" * 70000)
        self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], lines[1:] + ["new"])
        path.write_bytes(b"x" * (2 << 20))
        self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], [])

    def test_queue_whitespace_at_block_boundary(self):
        path = self.root / "queue.log"
        for prefix in (b"x", b"\n"):
            data = prefix * 100000 + b"\n" * 9000 + b"end\n"
            path.write_bytes(data)
            self.assertEqual(probe.queue_gpu_queue(self.queue)["log_tail"], data.decode().strip().splitlines()[-400:])

    def test_proc_lazy_and_unavailable(self):
        current = self.root / "current"
        fake_os = self._fake_proc()
        fake_os.listdir.side_effect = PermissionError
        with mock.patch.object(probe, "os", fake_os):
            current.write_text("j 10 2026-01-01 00:00:00 other\n")
            away, = probe.queue_gpu_queue(dict(self.queue, me="here"))["current"]
            self.assertTrue(away["alive"])
            self.assertIsNone(away["stopped"])
            current.write_text("j 10\nk 11\n")
            probe.queue_gpu_queue(dict(self.queue, readonly=True))
            fake_os.listdir.assert_not_called()
            local = probe.queue_gpu_queue(self.queue)["current"]
            self.assertEqual([c["stopped"] for c in local], [None, None])
            fake_os.listdir.assert_called_once_with("/proc")

    def test_proc_once_per_main(self):
        queues = []
        for i in range(16):
            root = self.root / str(i)
            root.mkdir()
            (root / "lock").write_text("1")
            (root / "q.txt").write_text("j|echo ok\n")
            (root / "current").write_text("".join("j%d %d\n" % (k, 10 + i * 8 + k) for k in range(8)))
            queues.append(dict(self.queue, root=str(root), id=str(i), type="gpu_queue", host="h", read_via=None, discover=False))
        host = {"id": "h", "mounts": [], "checks": [], "worker_home": str(self.root)}
        spec = collect.probe_spec({"queues": queues}, host)
        arg = base64.b64encode(json.dumps(spec).encode()).decode()
        reads = Counter()
        fake_os = self._fake_proc()
        for state in ("T", "S"):
            reads.clear()
            fake_os.listdir.reset_mock()
            gpu = "0, A, 0, 0, 100, 40, 50, 90, GPU-0"
            apps = "1, 10, GPU-0\n1, 20, GPU-1"
            with mock.patch.object(probe, "os", fake_os), mock.patch.object(probe, "cgroup", return_value={}), \
                    mock.patch.object(probe, "open", self._proc_open(reads, state), create=True), \
                    mock.patch.object(probe, "sh", side_effect=[(0, gpu), (0, apps)]), \
                    mock.patch.object(probe, "OUT", {"errors": []}), mock.patch("sys.argv", ["-", arg]), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                probe.main()
                result = json.loads(output.getvalue())
            self.assertEqual(result["errors"], [])
            self.assertEqual(len(result["queues"]), 16)
            self.assertTrue(all(q["lock_alive"] for q in result["queues"].values()))
            self.assertEqual([p["cmd"] for p in result["gpu_procs"]], ["labmon_worker"] * 2)
            rows = [c for q in result["queues"].values() for c in q["current"]]
            self.assertEqual(len(rows), 128)
            self.assertEqual([c["stopped"] for c in rows], [state == "T"] + [False] * 127)
            fake_os.listdir.assert_called_once_with("/proc")
            self.assertEqual(reads, {"stat": 1024, "cmdline": 1})

    @staticmethod
    def _fake_proc():
        fake = SimpleNamespace(**vars(os))
        fake.name = "posix"
        fake.path = SimpleNamespace(**vars(os.path))
        fake.path.exists = lambda p: str(p).startswith("/proc/") or os.path.exists(p)
        fake.listdir = mock.Mock(return_value=["self"] + list(map(str, range(1, 1025))))
        return fake

    @staticmethod
    def _proc_open(reads, state):
        def proc_open(path, *args, **kwargs):
            if not str(path).startswith("/proc/"):
                return open(path, *args, **kwargs)
            if path == "/proc/loadavg":
                return io.StringIO("0 0 0")
            _, _, pid, kind = path.split("/")
            reads[kind] += 1
            if kind == "cmdline":
                return io.StringIO("labmon_worker")
            if pid in ("2", "3", "4"):
                raise {"2": FileNotFoundError, "3": ProcessLookupError, "4": PermissionError}[pid]()
            parent = {"1000": "10", "1001": "1000"}.get(pid, "1")
            return io.StringIO("%s (a) b) %s %s 0" % (pid, state if pid == "1001" else "S", parent))
        return proc_open
