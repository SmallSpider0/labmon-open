"""单文件探针的单轮进程快照与有界日志读取（#987）。"""
import base64
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import collect, labmon_agent, probe, probe_source
from labmon.worker import ops, osutil
from tests.sizes import LargeTest, SmallTest


class ProbeIOTest(SmallTest):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = {"root": str(self.root), "jobs": "q.txt", "state": ".", "logs": "."}
        (self.root / "q.txt").write_text("j|echo ok\n", encoding="utf-8")

    def test_probe_stdin_is_utf8_for_local_and_ssh(self):
        def run(cmd, *, input, **kwargs):
            line, body = input.split("\n", 1)
            self.assertEqual(json.loads(body), {})
            source = json.loads(line).encode(kwargs.get("encoding", "ascii"))
            self.assertEqual(source, probe_source.standalone("probe.py").encode("utf-8"))
            compile(source, "probe.py", "exec")
            return SimpleNamespace(returncode=0, stdout='{"ok":true}')

        with mock.patch.object(collect, "probe_spec", return_value={}), \
                mock.patch.object(collect.L, "host_ssh_argv", return_value=["ssh"]), \
                mock.patch.object(collect.L, "ssh_run", side_effect=run), \
                mock.patch.object(collect.subprocess, "run", side_effect=run):
            for ssh in (None, "node"):
                with self.subTest(ssh=ssh):
                    self.assertEqual(collect.run_probe({}, dict(ssh=ssh, python="python")), ({"ok": True}, None))

    def test_explicit_paths_only_for_reader_with_globs(self):
        host = dict(id="reader", worker_home="/demo", mounts=[], checks=[])
        q = dict(self.queue, host="reader", read_via=None, discover=False)
        glob = dict(q, jobs="*.txt", host="other", discover=True)
        cfg = {"queues": [q, glob]}
        spec = collect.probe_spec(cfg, host)
        self.assertEqual(spec["explicit_jobs"], [])
        with mock.patch.object(os.path, "realpath", side_effect=AssertionError):
            self.assertIs(probe.expand_queues(spec["queues"], ["unused"]), spec["queues"])
        glob["read_via"] = "reader"
        spec = collect.probe_spec(cfg, host)
        self.assertEqual(spec["explicit_jobs"], [str(self.root / "q.txt")])
        self.assertEqual(probe.expand_queues(spec["queues"], spec["explicit_jobs"]), spec["queues"][:1])

    def test_history_rechecks_metadata_before_skipping(self):
        state = self.root / "state"
        state.mkdir()
        jobs = self.root / "q.txt"
        env = self.root / "q.env"
        env.write_text("QUEUE_STATE=state")
        marker = state / "j.done"
        marker.touch()
        (state / "current").write_text("\n")
        (state / "attempts.json").write_text("{}")
        self.enterContext(mock.patch.object(probe, "_cache_path", return_value=str(self.root / "cache")))
        q = dict(self.queue, readonly=True)
        raw = probe.queue_gpu_queue(q)
        q.update(done_sig=raw["done_sig"], done_act=raw["activity"])
        with mock.patch.object(probe, "read", side_effect=AssertionError), \
                mock.patch.object(probe, "_tail", side_effect=AssertionError), \
                mock.patch.object(probe, "queue_dirs", side_effect=AssertionError), \
                mock.patch.object(os, "scandir", wraps=os.scandir) as scan:
            self.assertTrue(probe.queue_gpu_queue(q)["readonly_done"])
            if state.stat().st_ctime_ns % 1000000:
                scan.assert_not_called()
        replacement = self.root / "next.txt"
        replacement.write_bytes(jobs.read_bytes())
        os.utime(replacement, ns=(0, jobs.stat().st_mtime_ns))
        replacement.replace(jobs)
        refreshed = probe.queue_gpu_queue(q)
        self.assertTrue(refreshed["jobs"])
        q["done_sig"] = refreshed["done_sig"]
        for file, content in [(state / "attempts.json", '{"j":1}'), (state / "current", "j 1"), (state / "lock", "1"),
                              (state / "queue.log", "变化"), (state / "j.failed", ""), (state / "j.verify", ""),
                              (state / probe.RETRY_FILE, '{"seq":1,"jobs":{"j":1}}'), (state / "other", ""),
                              (marker, "覆盖"), (env, "QUEUE_STATE=state\n"), (jobs, "j|echo ok\nk|echo next")]:
            with self.subTest(file=file.name):
                file.write_text(content, encoding="utf-8")
                fresh = probe.queue_gpu_queue(q)
                self.assertTrue(fresh["jobs"])
                if file == jobs:
                    self.assertEqual(fresh["jobs"][-1]["name"], "k")
                if file.name == probe.RETRY_FILE:
                    self.assertEqual(fresh["retry_seq"], 1)
                if file.parent == state and file != marker:
                    file.unlink()
                q["done_sig"] = probe.queue_gpu_queue(dict(q, done_sig=None))["done_sig"]

    def test_phase_log_directory_matches_probe(self):
        (self.root / "q.env").write_text('BASE="my logs"\nexport QUEUE_LOGS="${BASE}/输出"\n', encoding="utf-8")
        agent = labmon_agent.EphemeralAgent.__new__(labmon_agent.EphemeralAgent)
        agent.worker_home = str(self.root)
        logs = agent._resolve_job_logs_dir(str(self.root), "q.txt")
        self.assertEqual(logs, probe.queue_gpu_queue(self.queue)["logs_dir"])
        self.assertEqual(logs, str(self.root / "my logs" / "输出"))

    def test_initial_queue_replaces_expanded_stale_directories(self):
        root = self.root / "project"
        root.mkdir()
        (root / "q.txt").write_text("j|echo ok\n", encoding="utf-8")
        env = root / "q.env"
        env.write_text(f'BASE="{self.root / "old"}/runs/p/queue"\nQUEUE_STATE=$BASE/state\nQUEUE_LOGS=$BASE/logs\n',
                       encoding="utf-8")
        agent = labmon_agent.EphemeralAgent.__new__(labmon_agent.EphemeralAgent)
        agent.jobs_file = str(root / "q.txt")
        agent.root_dir = agent.par = None
        agent.worker_home = agent.data_root = str(self.root / "new")
        agent.project = "p"
        agent._prepare_initial_queue()
        for directory in osutil.queue_dirs(str(root), env.read_text(encoding="utf-8")):
            self.assertTrue(Path(directory).is_relative_to(agent.data_root))
            self.assertTrue(Path(directory).is_dir())

    def test_retry_reuses_inode_and_time_after_interruption(self):
        marker = self.root / "j.failed"
        marker.touch()
        (self.root / "q.env").write_text("QUEUE_STATE=.\n", encoding="utf-8")
        cfg = dict(self.queue, project="p", all_failed=True)
        replace, stat = osutil.atomic_replace, os.stat

        def interrupt(src, dst):
            if not marker.exists():
                raise OSError("版本收尾中断")
            replace(src, dst)

        def reused(path, *args, **kwargs):
            result = stat(path, *args, **kwargs)
            if Path(path) == marker:
                return SimpleNamespace(st_ino=12, st_mtime=100, st_mtime_ns=100_000_000_000)
            return result

        with mock.patch.object(os, "stat", side_effect=reused):
            with mock.patch.object(osutil, "atomic_replace", side_effect=interrupt):
                self.assertEqual(ops.run_op("queue_retry", cfg)["code"], 503)
            self.assertFalse(marker.exists())
            marker.touch()
            self.assertEqual(probe.queue_gpu_queue(self.queue)["failures"]["j"]["seq"], 1)
            self.assertEqual(osutil.failure_seq(osutil.retry_versions(str(self.root)), "j", os.stat(marker)), 1)
            result = ops.run_op("queue_retry", cfg)
            self.assertEqual(result["retry_seq"], 2)
            self.assertEqual(result["previous_mtimes"], {"j": 100})
            self.assertEqual(result["state_dir"], probe.queue_gpu_queue(self.queue)["state_dir"])
            self.assertEqual(list(self.root.glob(".labmon-released-*")), [])

    def test_retry_rejects_foreign_initial_id(self):
        versions = dict(state_id="a" * 24, seq=1, jobs={"j": 1}, initial_ids={"j": "b" * 24})
        (self.root / osutil.RETRY_FILE).write_text(json.dumps(versions), encoding="utf-8")
        for impl in (osutil, probe):
            with self.assertRaises(ValueError):
                impl.retry_versions(str(self.root))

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
        fake_os.proc_listdir.side_effect = PermissionError
        with mock.patch.object(probe, "os", fake_os):
            current.write_text("j 10 2026-01-01 00:00:00 other\n")
            away, = probe.queue_gpu_queue(dict(self.queue, me="here"))["current"]
            self.assertTrue(away["alive"])
            self.assertIsNone(away["stopped"])
            current.write_text("j 10\nk 11\n")
            probe.queue_gpu_queue(dict(self.queue, readonly=True))
            fake_os.proc_listdir.assert_not_called()
            local = probe.queue_gpu_queue(self.queue)["current"]
            self.assertEqual([c["stopped"] for c in local], [None, None])
            fake_os.proc_listdir.assert_called_once_with("/proc")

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
            fake_os.proc_listdir.reset_mock()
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
            fake_os.proc_listdir.assert_called_once_with("/proc")
            self.assertEqual(reads, {"stat": 1024, "cmdline": 1})

    @staticmethod
    def _fake_proc():
        fake = SimpleNamespace(**vars(os))
        fake.name = "posix"
        fake.path = SimpleNamespace(**vars(os.path))
        fake.path.exists = lambda p: str(p).startswith("/proc/") or os.path.exists(p)
        # 只模拟进程表，状态标记使用临时目录的真实枚举与异常。
        fake.proc_listdir = mock.Mock(return_value=["self"] + list(map(str, range(1, 1025))))
        fake.listdir = lambda path: fake.proc_listdir(path) if path == "/proc" else os.listdir(path)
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


class ProbeTransportTest(LargeTest):
    def test_large_stdin_round_trip(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "q.txt").write_text("j|echo ok")
        qid = "测试" * 40000
        spec = {"queues": [dict(root=str(root), jobs="q.txt", type="gpu_queue", id=qid)]}
        commands = []

        def ssh(cmd, *, retry_mux, background, **kwargs):
            self.assertTrue(retry_mux and background)
            commands.append(cmd[-1])
            self.assertLess(len(cmd[-1].encode()), 1024)
            return subprocess.run([sys.executable, *shlex.split(cmd[-1])[1:]], **kwargs)

        with mock.patch.object(collect.L, "host_ssh_argv", return_value=["ssh"]), \
                mock.patch.object(collect.L, "ssh_run", side_effect=ssh):
            host = dict(ssh="test", python="python3")
            self.assertIsNone(collect._run_probe(host, {})[1])
            for h in (host, {"ssh": ""}):
                raw, err = collect._run_probe(h, spec)
                self.assertIsNone(err)
                self.assertEqual(raw["queues"][qid]["jobs"][0]["name"], "j")
            self.assertEqual(commands[0], commands[1])
        agent = labmon_agent.EphemeralAgent.__new__(labmon_agent.EphemeralAgent)
        agent.worker_home = str(root)
        agent.python_bin, agent._host_cfg = sys.executable, {}
        (root / "probe.py").write_text(probe_source.standalone("probe.py"), encoding="utf-8")
        with mock.patch.object(agent, "_enrich_probe_phases"):
            self.assertEqual(agent._run_probe_spec(spec)["queues"][qid]["jobs"][0]["name"], "j")
