"""本机侧 Colab 中继上报 labmon colab relay（#577）：复用 labmon_ephemeral 的远端源码、采样注入与收尾，以及真实临时看板端到端。"""
from __future__ import annotations

import ast
import inspect
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402
from sizes import LargeTest, MediumTest, SmallTest  # noqa: E402

from labmon import __main__ as CLI  # noqa: E402
from labmon import client  # noqa: E402
from labmon import colab_relay as CR  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon import projects as PJ  # noqa: E402


def _wrap_json(obj: dict) -> str:
    import json
    return f"banner\n{CR._BEGIN_MARK}\n{json.dumps(obj)}\n{CR._END_MARK}\n"


def _assert_valid_colab_exec_argv(tc: unittest.TestCase, argv: list[str], *, expect_session: str | None = None) -> None:
    """colab exec 参数形态：--config 在 exec 前，-s / --timeout 在 exec 后，没有位置参数（代码只走 stdin）。"""
    exec_idx = argv.index("exec")
    before, after = argv[1:exec_idx], argv[exec_idx + 1:]
    tc.assertNotIn("-s", before)
    tc.assertIn("--timeout", after)
    if expect_session is not None:
        tc.assertEqual(after[after.index("-s") + 1], expect_session)
    for i in range(0, len(after), 2):
        tc.assertTrue(after[i].startswith("-"), f"colab exec 不接受位置参数：{argv!r}")


def _local_kernel(calls: list, *, secret: str | None = None, tc: unittest.TestCase | None = None, on_probe=None):
    """把本机 python 当成远端 kernel：stdin 源码原样在新解释器里跑（真跑 labmon_ephemeral 的远端函数），colab stop 只记下来。"""
    def run(argv, timeout, stdin_text=None):
        argv = list(argv)
        calls.append((argv, stdin_text))
        if "stop" in argv:
            assert stdin_text is None
            return 0, "stopped", ""
        if tc is not None:
            _assert_valid_colab_exec_argv(tc, argv)
            if secret:
                tc.assertNotIn(secret, stdin_text)
                tc.assertNotIn(secret, " ".join(argv))
        if on_probe is not None and "'relay_probe'" in stdin_text:
            on_probe()
        r = subprocess.run([sys.executable, "-I", "-"], input=stdin_text, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    return run


def _spawn(code: str, *, stdin=None, stdout=None) -> subprocess.Popen:
    """远端训练进程的替身：独立会话启动（同 colab.md 要求的 setsid 脱离 kernel）。"""
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdin=stdin, stdout=stdout)
    if not os.path.isdir("/proc"):
        # 无 /proc 的平台（如 macOS）下 _is_target_alive 退化为 os.kill(pid, 0)，直接子进程退出后若未回收会保持 zombie 被误判存活
        threading.Thread(target=proc.wait, daemon=True).start()
    return proc


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _spawn_until_eof(tc: unittest.TestCase) -> subprocess.Popen:
    """启动阻塞等 stdin EOF 的替身进程：父进程关闭写端即毫秒级退出，避免盲睡竞态。"""
    proc = _spawn("import sys; sys.stdin.buffer.read()", stdin=subprocess.PIPE)
    tc.addCleanup(_reap, proc)
    tc.addCleanup(proc.stdin.close)
    return proc


def launch_probe_vm(tmp, *, apps="", memory="0, 0"):
    """只替换目录和硬件采样，其余走实际下发的中继代码。"""
    ns = {}
    exec(CR.remote_source(("guard_status",)), ns)
    ns["_guard_script"] = lambda iid: str(tmp / "guard" / iid / "guard.py")
    ns["shutil"] = mock.Mock(which=lambda _: "nvidia-smi")
    ns["_gpu_output"] = lambda argv: apps if "compute-apps" in argv[1] else memory
    return ns["guard_status"]


class TestLaunchProbe(MediumTest):
    def test_launch_entry_and_output_evidence(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = dict(probe_launch=True, verify_unstarted=True, vm_launch_op_id="launch-test",
                    instance_id="vm", attempt_id="att-test", lease_id="test", lease_gen=1)
        probe = launch_probe_vm(tmp)
        self.assertIn("unstarted", probe(args))
        for options in (dict(apps="42, 0"), dict(memory="0, 1"), dict(memory="0, N/A"), dict(memory="")):
            self.assertNotIn("unstarted", launch_probe_vm(tmp, **options)(args))
        for part in ("out", "ckpt"):
            target = tmp / "leases" / "att-test" / part / "output"
            target.parent.mkdir(parents=True)
            target.touch()
            self.assertNotIn("unstarted", probe(args))
            target.unlink()
        root = tmp / "guard" / "vm"
        path = tmp / "env"
        with mock.patch.object(LE, "_guard_script", return_value=str(root / "guard.py")):
            self.assertIsNone(LE._launch_env(dict(guard=args, env_path=path)))
        self.assertTrue(root.is_dir())
        self.assertNotIn("unstarted", probe(args))
    def test_cancel_probe_never_starts_agent(self):
        import io
        import json
        from contextlib import redirect_stdout
        from labmon.colab_vm_guard import RECOVERY_REQUEST
        job = dict.fromkeys(RECOVERY_REQUEST, "test")
        job.update(phase="cancel_probe", cancel_probe_id="proof", pool_id="colab:demo")

        def kernel(argv, timeout, source):
            out = io.StringIO()
            with redirect_stdout(out):
                exec(source, {})
            return 0, out.getvalue(), ""

        with mock.patch("runpy.run_path", return_value={}) as script, mock.patch.object(subprocess, "run") as run, \
                mock.patch.object(subprocess, "Popen") as launch:
            self.assertEqual(CR.exec_recovery(kernel, "colab", job)["recovery_cancel_protocol"], 0)
            run.assert_not_called()
            script.return_value = {"RECOVERY_CANCEL_PROTOCOL": 1}
            run.return_value = subprocess.CompletedProcess([], 0, b'{"recovery_cancel_protocol":1}')
            self.assertEqual(CR.exec_recovery(kernel, "colab", job)["recovery_cancel_protocol"], 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1], "cancel_probe")
            sent = json.loads(run.call_args.kwargs["input"])
            self.assertEqual(set(sent), {*RECOVERY_REQUEST, "cancel_probe_id"})
            launch.assert_not_called()

    def test_recovery_uses_only_child_stdin(self):
        import io
        import json
        from contextlib import redirect_stdout
        from labmon.colab_vm_guard import RECOVERY_REQUEST
        secret = "synthetic-recovery-secret"
        job = dict.fromkeys(RECOVERY_REQUEST, "test")
        job.update(pool_id="colab:demo", board_url="https://board.invalid", phase="agent_pending",
                   recovery_token=secret, seed_files=["forbidden"], jobs="forbidden")

        def kernel(argv, timeout, source):
            _assert_valid_colab_exec_argv(self, argv, expect_session="test")
            self.assertNotIn(secret, repr((argv, source)))
            out = io.StringIO()
            with redirect_stdout(out):
                exec(source, {})
            self.assertNotIn(secret, out.getvalue())
            return 0, out.getvalue(), ""

        with mock.patch.object(subprocess, "Popen") as popen, mock.patch.object(CR, "_upload_env") as upload:
            popen.return_value.pid = 12345
            self.assertTrue(CR.exec_recovery(kernel, "colab", job)["started"])
            upload.assert_not_called()
        popen.assert_called_once()
        self.assertNotIn(secret, repr(popen.call_args))
        self.assertEqual(popen.call_args.args[0][-1], "recover")
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
        data = json.loads(popen.return_value.stdin.__enter__.return_value.write.call_args.args[0])
        self.assertEqual(data.pop("recovery_token"), secret)
        self.assertEqual(set(data), {*RECOVERY_REQUEST, "pool_id", "board_url"})
        with self.assertRaises(CR.ProbeError) as err:
            CR.exec_recovery(lambda *args: (1, secret, secret), "colab", job)
        self.assertNotIn(secret, str(err.exception))

    def test_launch_error_stage_and_secrets(self):
        secret = "synthetic-secret"
        for stage, replies, before in (
                ("upload", [(-1, secret, "timeout")], True),
                ("upload", [subprocess.TimeoutExpired(secret, 1)], True),
                ("exec", [(0, "", ""), (7, secret, "timeout")], False),
                ("结果标记", [(0, "", ""), (0, secret, "")], False)):
            with self.subTest(stage=stage), mock.patch.object(CR.CC, "colab", side_effect=[*replies, (0, "", "")]) as call:
                with self.assertRaises(CR.ProbeError) as ctx:
                    CR.exec_source_with_env(mock.Mock(), "colab", lambda _: "pass",
                                            env={"LABMON_AGENT_TOKEN": secret}, entry="launch_detached")
                self.assertTrue(ctx.exception.env_removed)
                self.assertEqual(ctx.exception.before_exec, before)
                self.assertIn(stage, str(ctx.exception))
                self.assertNotIn(secret, str(ctx.exception))
                self.assertLessEqual(call.call_args_list[0].args[2], 20)
                self.assertIn("os.unlink", call.call_args.args[3])

    def test_cleanup_failure_cannot_prove_unstarted(self):
        replies = [(0, "", ""), (1, "", "timeout"), (1, "", "timeout")]
        with mock.patch.object(CR.CC, "colab", side_effect=replies), mock.patch("sys.stderr"):
            with self.assertRaises(CR.ProbeError) as ctx:
                CR.exec_source_with_env(mock.Mock(), "colab", lambda _: "pass",
                                        env={"TEST": "synthetic"}, entry="launch_detached")
        self.assertFalse(ctx.exception.before_exec)
        self.assertFalse(ctx.exception.env_removed)

    def test_cancel_capability_requires_exact_installed_digest(self):
        for digest, expected in (
            ("829d87be8eb6a48dbc43bc9debe1a8173a6b1fc9ea0428dd91a9af28182e2254", "unsupported"),
            ("4f5db23a1a7ca0d6fe752f13c3286bfd880f553ae120ff4f7ce97a49f6eaf719", "legacy_list"),
            ("b073492a70a1d01e1341c55b6f6cfc364585efaa023b0c2962c7c1c1ebc0a2ae", "legacy_list"),
            ("7c82597701898f020396d938ceaf527f1efef9cba209ae13344241b18b0b6346", "legacy_generation"),
            ("201a2cd230d6443310c77ced61edb0f543a01eb168b5fa4229fca4739d0fcf99", "native"),
            ("9bdfe48860d806a6778a51d290f1db4b0aa4400a2062a324fb9a715907fac48c", "native"),
        ):
            self.assertEqual(LE._cancel_capability({}, digest), expected)
            self.assertEqual(LE._cancel_capability(dict(VERSION=1), digest[:-1]), "unknown")
            self.assertEqual(LE._cancel_capability(dict(PREPARE_CANCEL_PROTOCOL=3), digest), "unknown")
        self.assertEqual(LE._cancel_capability(dict(PREPARE_CANCEL_PROTOCOL=2), ""), "native")

    def test_guard_invalid_reply_and_restricted_source(self):
        for raw in ("", CR._BEGIN_MARK, CR._BEGIN_MARK+"{"+CR._END_MARK, _wrap_json([])):
            with self.assertRaises(CR.ProbeError) as error:
                CR.parse_marked_json(raw)
            self.assertEqual(error.exception.kind, "guard_reply_invalid")
        with self.assertRaises(CR.ProbeError):
            CR.build_remote_py_source("guard_status", dict(compat_cancel=True, claim=True))
        src = CR.remote_source(("guard_status",))
        ast.parse(src, feature_version=(3, 8))
        self.assertNotIn("def launch_detached", src)

    def test_guard_absent_is_explicit_only_for_launch_probe(self):
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "missing" / "guard.py"
            args = dict(instance_id="vm", vm_launch_op_id="launch")
            with mock.patch.object(LE, "_guard_script", return_value=str(script)):
                self.assertEqual(LE.guard_status(dict(args, probe_launch=True)), dict(args, guard_missing=True))
                self.assertFalse(script.parent.exists())
                with self.assertRaises(FileNotFoundError):
                    LE.guard_status(args)


class TestRemoteSourceReuse(LargeTest):
    def test_remote_source_is_labmon_ephemeral_code_not_a_copy(self):
        """远端只送 labmon_ephemeral 现成函数（按引用自动收齐）；colab_relay 里不再有采样、/proc、信号的平行实现。"""
        src = CR.remote_source()
        for fn in ("relay_probe", "relay_signal", "collect_gpus", "collect_mem", "collect_storage", "read_cpu_raw",
                   "detect_started_at", "detect_boot_id", "check_drive_mount", "_anchor_target", "_is_target_alive", "_signal_attached",
                   "_signal_pgroup_remaining", "_read_log_chunk", "_log_open", "_log_blocks", "_state_lines",
                   "parse_phase", "parse_progress"):
            self.assertIn(f"def {fn}(", src)
            self.assertTrue(inspect.isfunction(getattr(LE, fn)))
        relay_code = Path(CR.__file__).read_text(encoding="utf-8")
        for dup in ("nvidia-smi", "/proc/", "statvfs", "killpg", "inactive_file", "cpu.max", "PROGRESS_RE", "_win_mean", "util_mean"):
            self.assertNotIn(dup, relay_code, f"colab_relay.py 不应再写一份 {dup} 相关实现")
        for name in ("REMOTE_PROBE_PY", "REMOTE_STOP_PY", "_MemoryLogConsumer"):
            self.assertFalse(hasattr(CR, name))
        ast.parse(src, feature_version=(3, 8))

    def test_stdin_source_ascii_py38_no_argv_no_token_and_no_kernel_globals(self):
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": "lmt_secret_xyz"}):
            stdin = CR.build_remote_py_source("relay_probe", {"drive_root": "/content/drive/MyDrive/中文", "pid": 4242})
        self.assertTrue(stdin.isascii())
        ast.parse(stdin, feature_version=(3, 8))
        self.assertNotIn("sys.argv", stdin)
        self.assertNotIn("lmt_secret_xyz", stdin)
        self.assertNotIn("LABMON_TOKEN", stdin)
        with self.assertRaises(ValueError):
            CR.build_remote_py_source("os.system", {})
        r = subprocess.run([sys.executable, "-I", "-"], input=CR.build_remote_py_source("relay_probe", {}) +
                           "\nassert not [k for k in globals() if 'labmon' in k or k in ('collect_gpus', 'relay_probe')]\n",
                           capture_output=True, text=True, check=True)
        d = CR.parse_marked_json(r.stdout)
        self.assertIn("cpu", d)
        self.assertIn("mono", d)

    def test_probe_log_increment_and_signal_on_real_local_process(self):
        """经 stdin 在本机跑远端源码：首轮核对目标与预读日志尾，之后按 inode+偏移续读；relay_signal 与 attach 同一套停进程。"""
        with tempfile.TemporaryDirectory() as td:
            logp = Path(td) / "train.log"
            logp.write_text("init\nPROGRESS 5/20 loss=0.9\n", encoding="utf-8")
            proc = _spawn("import time; time.sleep(60)")
            self.addCleanup(_reap, proc)
            run = _local_kernel([], tc=self)
            relay = CR.ColabRelay(pid=proc.pid, log_path=str(logp), runner=run)
            d1 = relay.probe(first=True)
            self.assertNotIn("error", d1)
            relay.starttime = d1["starttime"]
            self.assertTrue(d1["alive"])
            tr = mock.Mock()
            relay.tailer.apply(CR._log_result(d1), tr)
            self.assertEqual([c.args[0] for c in tr.feed_line.call_args_list], ["init", "PROGRESS 5/20 loss=0.9"])

            with open(logp, "a", encoding="utf-8") as fh:
                fh.write("PROGRESS 12/20\rPROGRESS 13/20\n")
            d2 = relay.probe()
            tr.reset_mock()
            relay.tailer.apply(CR._log_result(d2), tr)
            self.assertEqual([c.args[0] for c in tr.feed_line.call_args_list], ["PROGRESS 12/20", "PROGRESS 13/20"])

            res = relay.call_remote("relay_signal", {"pid": proc.pid, "starttime": relay.starttime, "sig": "TERM"})
            self.assertEqual(res, {"sent": True, "pgid": proc.pid})
            self.assertEqual(proc.wait(timeout=5), -signal.SIGTERM)
            self.assertFalse(relay.probe()["alive"])

            # 首轮核对：目标不在、PID 复用（启动时钟不符）都不认
            dead = CR.ColabRelay(pid=proc.pid, runner=run).probe(first=True)
            self.assertIn("不存在或已退出", dead["error"])

    def test_read_log_chunk_rotation_truncation_and_cap(self):
        """_read_log_chunk 是 attach 与 relay 共用的唯一读法：轮转、截断从头重读；max_bytes 只留末尾并丢半行。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.log"
            p.write_bytes(b"x" * 100 + b"\nPROGRESS 1/9\n")
            inode, off, data, reset = LE._read_log_chunk(str(p), tail_bytes=20)
            self.assertEqual((data, reset), (b"PROGRESS 1/9\n", False))
            self.assertEqual(LE._read_log_chunk(str(p), inode, off), (inode, off, b"", False))
            with open(p, "ab") as fh:
                fh.write(b"y" * 50 + b"\nPROGRESS 2/9\n")
            _, off2, data2, reset2 = LE._read_log_chunk(str(p), inode, off, max_bytes=20)
            self.assertEqual((data2, reset2), (b"PROGRESS 2/9\n", True))
            p.write_bytes(b"PROGRESS 3/9\n")                     # 截断变短
            inode3, off3, data3, reset3 = LE._read_log_chunk(str(p), inode, off2)
            self.assertEqual((data3, reset3), (b"PROGRESS 3/9\n", True))
            q = Path(td) / "b.log"
            q.write_bytes(b"PROGRESS 4/9 rotated\n")
            os.replace(q, p)                                      # 轮转：新 inode，哪怕更长也从头读
            self.assertEqual(LE._read_log_chunk(str(p), inode3, off3)[2:], (b"PROGRESS 4/9 rotated\n", True))
            self.assertIsNone(LE._read_log_chunk(str(p) + ".none"))

    def test_probe_mono_taken_next_to_cpu_counter(self):
        """远端单调时钟紧挨 CPU 累计值读取：nvidia-smi 慢的那一轮不会把差分时间段拉长、把 CPU% 算低。"""
        def slow_gpus():
            # 这里测量真实采样耗时与 CPU 计数的先后关系，不等待后台状态。
            time.sleep(0.4)
            return []

        with mock.patch.object(LE, "collect_gpus", side_effect=slow_gpus):
            t0 = time.monotonic()
            d = LE.relay_probe({})
        self.assertGreaterEqual(d["mono"], round(t0 + 0.4, 3) - 0.002)

    def test_attach_tailer_reads_backlog_in_bounded_chunks(self):
        """attach 的 _LogTailer.poll 遇到大积压按 64 KiB 分块读（内存不随积压长度涨），行一条不丢。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.log"
            p.write_bytes(b"")
            tailer = LE._LogTailer(str(p))
            tr = mock.Mock()
            tailer.init_read(tr)
            with open(p, "wb") as fh:
                for i in range(1, 40001):
                    fh.write(b"PROGRESS %d/40000 padding-padding\n" % i)
            with mock.patch.object(tailer, "apply", wraps=tailer.apply) as spy:
                tailer.poll(tr)
            sizes = [len(c.args[0][2]) for c in spy.call_args_list if c.args[0]]
            self.assertGreater(p.stat().st_size, 1 << 20)
            self.assertGreater(len(sizes), 16)
            self.assertLessEqual(max(sizes), LE.ATTACH_LOG_READ_CHUNK)
            lines = [c.args[0] for c in tr.feed_line.call_args_list]
            self.assertEqual(len(lines), 40000)
            self.assertEqual(lines[-1], "PROGRESS 40000/40000 padding-padding")


    def test_attach_tailer_finishes_old_file_when_rotated_between_chunks(self):
        """积压超过一块、读完第一块后日志被改名轮转：旧文件余下内容在同一描述符上读完，下一轮再从新文件开头接着读。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "train.log"
            p.write_bytes(b"")
            tailer = LE._LogTailer(str(p))
            lines: list = []
            rotated = [False]

            def feed(line):
                lines.append(line)
                if not rotated[0]:                                  # 第一块刚解析：模拟 logrotate 改名并新建同名文件
                    rotated[0] = True
                    os.rename(p, str(p) + ".1")
                    p.write_bytes(b"PROGRESS 1/100 new-file\n")

            tr = mock.Mock()
            tr.feed_line.side_effect = feed
            tailer.init_read(tr)
            with open(p, "wb") as fh:
                for i in range(1, 5001):
                    fh.write(b"step %d padding-padding-padding\n" % i)
                fh.write(b"PROGRESS 99/100 old-file tail\n")
            self.assertGreater(p.stat().st_size, 2 * LE.ATTACH_LOG_READ_CHUNK)
            tailer.poll(tr)
            self.assertTrue(rotated[0])
            self.assertEqual(len(lines), 5001)
            self.assertEqual(lines[-1], "PROGRESS 99/100 old-file tail")
            tailer.poll(tr)
            self.assertEqual(lines[-1], "PROGRESS 1/100 new-file")
            self.assertEqual(len(lines), 5002)


class TestAttachRelayLoopParity(LargeTest):
    def test_attach_local_interrupt_beats_target_exit_in_same_round(self):
        """attach 与 relay 同序：同一轮里本机 Ctrl+C 与目标退出碰在一起时只脱离，不报终态、不释放（--unassign 也不）。"""
        proc = _spawn_until_eof(self)
        real = LE._is_target_alive
        fired = [False]

        def alive(pid, st, proc_root=None):
            ok = real(pid, st, proc_root=proc_root)
            if pid == proc.pid and ok and not fired[0]:
                # 首轮存活核对后主动触发退出，确保与本机中断落在同一轮，不靠盲睡赌时序。
                proc.stdin.close()
                proc.wait(timeout=5)
                ok = False
            if pid == proc.pid and not ok and not fired[0]:
                fired[0] = True
                os.kill(os.getpid(), signal.SIGINT)                # 这一轮探到目标已退出时，本机正好按了 Ctrl+C
            return ok

        sent: list = []
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True) as munassign, \
                mock.patch("sys.stderr"):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_t", project="proj-a", host_id="colab-race", job="race_s1",
                interval=999, unassign=True,
                poster=lambda u, t, b, timeout=15.0: (sent.append(b), (200, {"ok": True, "warnings": []}))[1],
            )
            with mock.patch.object(LE, "_is_target_alive", side_effect=alive):
                rc = LE.attach_process(proc.pid, tr, poll_interval=0.05)
        self.assertTrue(fired[0])
        self.assertEqual(rc, 128 + signal.SIGINT)
        munassign.assert_not_called()
        self.assertFalse(any(b.get("closing") for b in sent))


class TestTruncatedReadKeepsStateLines(MediumTest):
    """验证补挂检查点与中继有界窗口内的阶段和进度。"""

    @staticmethod
    def _tracker(phase):
        return LE.EphemeralTracker(url="http://127.0.0.1:1", token="", project="proj-a", job="j1", host_id="colab-x",
                                   accel="L4", started_at=1.0, allow_unmounted=True, phase=phase, start_wait=0.0,
                                   poster=lambda *a, **k: (200, {"ok": True}), sampler=mock.Mock(**{"gpus.return_value": []}))

    @staticmethod
    def _noise(fh, n):
        for i in range(n):
            fh.write(b"step %d loss=0.123 lr=0.0001 padding-padding\n" % i)

    def test_relay_round_over_64k_keeps_phase_running_from_cut_head(self):
        with tempfile.TemporaryDirectory() as td:
            logp = Path(td) / "train.log"
            logp.write_bytes(b"PHASE staging\ndownloading weights\n")
            tr = self._tracker("staging")
            tailer = LE._LogTailer(str(logp))

            def probe_round(first):
                args = {"log": str(logp), **tailer.read_args(first=first),
                        "max_bytes": None if first else CR.MAX_LOG_CHUNK_BYTES}
                with mock.patch.object(LE, "collect_gpus", return_value=[]):
                    data = LE.relay_probe(args)
                tailer.apply(CR._log_result(data), tr)

            probe_round(True)
            self.assertEqual(tr.phase, "staging")
            with open(logp, "ab") as fh:                                # 两轮之间：切到 running、打了进度，又刷了 100 KB 别的输出
                fh.write(b"PHASE running\nPROGRESS 3/10 epoch\n")
                self._noise(fh, 2500)
                fh.write(b"PROGRESS 5/10 epoch\nstep tail\n")
            self.assertGreater(logp.stat().st_size, 2 * CR.MAX_LOG_CHUNK_BYTES - 32 * 1024)
            probe_round(False)
            self.assertEqual(tr.phase, "running")
            self.assertEqual(tr._job.progress, [5, 10])                    # 跳过段的行先喂，末尾的进度后到、仍以末尾为准
            self.assertEqual(tr._job.last_line, "step tail")

    def test_first_round_tail_keeps_earlier_phase_and_progress(self):
        """attach 首轮只预读末尾 32 KiB：更早的 PHASE running 与最后一条进度照样恢复（同一个读取实现）。"""
        with tempfile.TemporaryDirectory() as td:
            logp = Path(td) / "train.log"
            with open(logp, "wb") as fh:
                fh.write(b"PHASE staging\nPHASE running\nPROGRESS 1/4\nPROGRESS 2/4\r")
                self._noise(fh, 2000)
            tr = self._tracker("staging")
            LE._LogTailer(str(logp)).init_read(tr)
            self.assertEqual(tr.phase, "running")
            self.assertEqual(tr._job.progress, [2, 4])

    @staticmethod
    def _read_bytes(path, action):
        """只累计目标日志描述符实际返回的字节，检查点文件单独读取。"""
        counts = []

        def counted(name, *args, **kwargs):
            stream = open(name, *args, **kwargs)
            if str(name) == str(path):
                read = stream.read

                def measure(n=-1):
                    data = read(n)
                    counts.append(len(data))
                    return data

                stream.read = measure
            return stream

        with mock.patch.object(LE, "open", counted, create=True):
            action()
        return sum(counts)

    def test_bounded_cold_attach_and_incremental_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            path.write_bytes(b"PHASE running\nPROGRESS 2/9\n" + b"x" * (4 << 20) + b"\ntail\n")
            tailer = LE._LogTailer(str(path))
            tr = self._tracker("staging")
            count = self._read_bytes(path, lambda: tailer.init_read(tr))
            self.assertLessEqual(count, 160 * 1024)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("running", [2, 9], "tail"))
            # 增量中的标记随后落在两个冷读窗口之外，只能靠轮询检查点恢复。
            with path.open("ab") as fh:
                fh.write(b"PHASE postprocess\rPROGRESS 6/9\n" + b"x\n" * 60000)
            tailer.poll(tr)
            for extra in (b"", b"next\n", b"PROGRESS 7/", b"9\n"):
                with path.open("ab") as fh:
                    fh.write(extra)
                tr = self._tracker("staging")
                restart = LE._LogTailer(str(path))
                count = self._read_bytes(path, lambda: restart.init_read(tr))
                self.assertEqual(count, len(b"PROGRESS 7/9\n") if extra == b"9\n" else len(extra))
                self.assertEqual(tr.phase, "postprocess")
                self.assertEqual(tr._job.progress, [7 if extra == b"9\n" else 6, 9])

    def test_checkpoint_invalidated_by_truncation_and_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            path.write_bytes(b"PHASE running\nPROGRESS 5/9\n" + b"x" * (4 << 20) + b"\n")
            LE._LogTailer(str(path)).init_read(self._tracker("staging"))
            path.write_bytes(b"new\n")
            tr = self._tracker("staging")
            LE._LogTailer(str(path)).init_read(tr)
            self.assertEqual((tr.phase, tr._job.progress), ("staging", None))
            with path.open("ab") as fh:
                fh.write(b"PHASE grace\nPROGRESS 8/9\n")
            LE._LogTailer(str(path)).init_read(tr)
            other = path.with_suffix(".new")
            other.write_bytes(b"PHASE running\n" + b"x" * (4 << 20) + b"\nrotated\n")
            other.replace(path)
            tr = self._tracker("staging")
            count = self._read_bytes(path, lambda: LE._LogTailer(str(path)).init_read(tr))
            self.assertLessEqual(count, 160 * 1024)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("running", None, "rotated"))

    def test_relay_cap_bounds_skipped_reads(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            path.write_bytes(b"first\n")
            inode, offset, _, _ = LE._read_log_chunk(str(path))
            with path.open("ab") as fh:
                fh.write(b"PHASE running\nPROGRESS 1/9\n" + b"x" * (4 << 20) + b"\nPROGRESS 4/9\n")
                fh.write(b"y" * (70 << 10) + b"\ntail\n")
            result = []

            def probe():
                result.append(LE._read_log_chunk(str(path), inode, offset, max_bytes=CR.MAX_LOG_CHUNK_BYTES))

            self.assertLessEqual(self._read_bytes(path, probe), 192 * 1024)
            self.assertLessEqual(len(result[0][2]), CR.MAX_LOG_CHUNK_BYTES)
            tr = self._tracker("staging")
            LE._LogTailer(str(path)).apply(result[0], tr)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("running", [4, 9], "tail"))

    def test_rotation_during_poll_and_invalid_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            path.write_bytes(b"PHASE running\nPROGRESS 3/9\npartial")
            tr = self._tracker("staging")
            tailer = LE._LogTailer(str(path))
            tailer.init_read(tr)
            path.rename(path.with_suffix(".old"))
            path.write_bytes(b"new\n")
            tailer.poll(tr)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("staging", None, "new"))
            tr = self._tracker("staging")
            LE._LogTailer(str(path)).init_read(tr)
            self.assertEqual((tr.phase, tr._job.progress), ("staging", None))
            Path(tailer._checkpoint).write_bytes(b"[")
            path.write_bytes(b"PHASE running\nPROGRESS 1/3\n")
            LE._LogTailer(str(path)).init_read(tr)
            self.assertEqual((tr.phase, tr._job.progress), ("running", [1, 3]))

    def test_relay_state_and_tail_share_payload_budget(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            path.write_bytes(b"PHASE postprocess\n" + b"PROGRESS 3/9\n" + b"x\n" * 32760 + b"end\n")
            res = LE._read_log_chunk(str(path), max_bytes=CR.MAX_LOG_CHUNK_BYTES)
            self.assertLessEqual(len(res[2]), CR.MAX_LOG_CHUNK_BYTES)
            tr = self._tracker("staging")
            LE._LogTailer(str(path)).apply(res, tr)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("postprocess", [3, 9], "end"))

    def test_late_log_creation_clears_staging_progress(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "late.log"
            tr = self._tracker("running")
            tailer = LE._LogTailer(str(path))
            tailer.init_read(tr)
            path.write_bytes(b"PHASE staging\nPROGRESS 1/1\nPHASE running\nPHASE postprocess\n"
                             + b"x" * (4 << 20) + b"\nend\n")
            count = self._read_bytes(path, lambda: tailer.poll(tr))
            self.assertLessEqual(count, 160 * 1024)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("postprocess", None, "end"))

    def test_first_attach_repeated_running_keeps_progress(self):
        with tempfile.TemporaryDirectory() as td:
            for sep in (b" ", b"\n"):
                path = Path(td) / ("same.log" if sep == b" " else "split.log")
                path.write_bytes(b"PHASE running" + sep + b"PROGRESS 1/2\nPHASE running\n" + b"step\n" * 8000)
                tr = self._tracker("staging")
                LE._LogTailer(str(path)).init_read(tr)
                self.assertEqual((tr.phase, tr._job.progress), ("running", [1, 2]))

    def test_relay_recompresses_repeated_running(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "train.log"
            # 尾部恰好占满预算，第二个 running 会被移入摘要。
            tail = b"PHASE running\n" + b"step\n" * 10 + b"end\n"
            path.write_bytes(b"PHASE running\nPROGRESS 1/2\n" + tail)
            res = LE._read_log_chunk(str(path), max_bytes=len(tail))
            self.assertLessEqual(len(res[2]), len(tail))
            tr = self._tracker("staging")
            LE._LogTailer(str(path)).apply(res, tr)
            self.assertEqual((tr.phase, tr._job.progress, tr._job.last_line), ("running", [1, 2], "end"))

    def test_state_lines_matches_replay_at_every_split(self):
        def replay(initial, data):
            tr = self._tracker(initial)
            tr.feed_line("PROGRESS 3/8")
            for line in data.decode().splitlines():
                tr.feed_line(line)
            return tr.phase, tr._job.progress

        for data in (
            b"PHASE running PROGRESS 1/2\nPHASE running\n",
            b"PHASE running\nPROGRESS 1/2\nPHASE running\n",
            b"PHASE running PROGRESS 1/2\nPHASE staging\nPHASE running\n",
            b"PHASE staging PROGRESS 1/2\nPHASE running\n",
            b"PROGRESS 1/2\nPHASE running\n",
            b"PHASE postprocess\nPHASE running\nPHASE grace\n",
            b"PHASE grace PROGRESS 1/2\nPHASE staging\nPHASE grace\n",
            b"PHASE running\nPHASE grace\nPROGRESS 4/9\rPHASE postprocess\nPHASE running\nPROGRESS 1/2\n",
        ):
            lines = data.splitlines(keepends=True)
            once = LE._state_lines(lines)
            for initial in LE._load_worker_pure().PHASES:
                expected = replay(initial, data)
                for i in range(len(lines) + 1):
                    with self.subTest(initial=initial, data=data, split=i):
                        summary = LE._state_lines((LE._state_lines(lines[:i]), *lines[i:]))
                        self.assertEqual(summary, once)
                        self.assertEqual(replay(initial, summary), expected)

    def test_state_lines_bounded_and_ordered(self):
        cycle = b"PHASE staging\nPHASE running\nPROGRESS 2/9\nPHASE running\nPHASE grace\n"
        self.assertLessEqual(len(LE._state_lines((cycle * 1000,)).splitlines()), 3)
        lines = LE._state_lines(iter([b"PROGRESS 1/9\nPHASE staging\nPROGRESS 2/9 a\rPROGRESS 3/9 b\n", b"x" * (LE.ATTACH_LOG_PENDING_MAX + 10),
                                      b"\nPHASE running PROGRESS 4/9\nnoise\n"]))
        self.assertEqual(lines, b"PHASE running PROGRESS 4/9\n")
        self.assertEqual(LE._state_lines(iter([b"PHASE grace\nPROGRESS 7/9\nok\n"])), b"PHASE grace\nPROGRESS 7/9\n")
        self.assertEqual(LE._state_lines(iter([b"no state here\n"])), b"")


class TestRelayHeartbeatBudget(LargeTest):
    def test_slow_board_does_not_block_relay_loop_or_ctrl_c(self):
        """看板慢响应：中继主循环的同步心跳与 attach 等同走 EphemeralTracker.heartbeat 的墙钟上限，Ctrl+C 不用等整个响应读完。"""
        proc = _spawn("import time; time.sleep(30)")
        self.addCleanup(_reap, proc)
        posted: list = []
        timers: list = []
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_poster(url, token, payload, timeout=8.0):
            posted.append(time.monotonic())
            if len(posted) == 1:                                   # 第一跳发出后不久本机按 Ctrl+C
                timers.append(threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGINT)))
                timers[-1].start()
            release.wait(timeout=3.0)                              # 慢速流式响应，测试结束即释放
            return 200, {"ok": True}

        relay = CR.ColabRelay(colab_bin="colab", colab_config=None, server=None, pid=proc.pid, log_path=None, drive_root=None,
                              interval=5.0, grace_s=1.0, probe_timeout=20.0, max_probe_fails=10, runner=_local_kernel([]))
        CR.remote_source(("relay_probe",))  # 独立分片冷跑时先缓存真函数源码，避免落入下方 LE.collect_gpus mock 上下文
        with mock.patch("sys.stderr"), mock.patch.object(LE, "collect_gpus", return_value=[]):
            rc = relay.run(url="http://127.0.0.1:9", token="", poster=slow_poster, project="proj-a", job="j1",
                           host_id="colab-slow", push_timeout=0.5)
            done = time.monotonic()
        for t in timers:
            t.join(timeout=2.0)
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertTrue(posted)
        self.assertLess(done - posted[0], 2.0, "同步心跳没有墙钟上限，Ctrl+C 要等慢响应读完")


class TestHeartbeatEntry(MediumTest):
    """EphemeralTracker.heartbeat 是 run / batch / attach / relay 共用的在线心跳入口。"""

    @staticmethod
    def _tracker(urls, poster, sampler=None, **kw):
        return LE.EphemeralTracker(url=urls, token="t", project="proj-a", job="j1", host_id="colab-hb", accel="L4",
                                   started_at=1.0, allow_unmounted=True, start_wait=0.0, poster=poster,
                                   sampler=sampler or mock.Mock(**{"gpus.return_value": [], "cpu_pct.return_value": None,
                                                                   "mem.return_value": None, "storage.return_value": [],
                                                                   "cpu_count.return_value": 2.0}), **kw)

    def test_multi_url_standby_409_moves_to_next_entry(self):
        """attach / run 的多 --url 同理：备用看板回 409 standby 时换下一个入口，不当作被拒。"""
        hits: list = []

        def poster(url, token, payload, timeout=8.0):
            hits.append(url)
            if url == "http://a":
                return 409, {"error": "这台是备用", "standby": True}
            return 200, {"ok": True}

        tr = self._tracker(["http://a", "http://b"], poster)
        with mock.patch("sys.stderr"):
            code, _ = tr.heartbeat()
        self.assertEqual(code, 200)
        self.assertEqual(hits, ["http://a", "http://b"])
        self.assertFalse(tr._is_non_retryable_4xx(409, {"standby": True}))
        self.assertTrue(tr._is_non_retryable_4xx(409, {"error": "冲突"}))

    def test_slow_sampling_does_not_eat_send_budget(self):
        """心跳前的同步采样（nvidia-smi 走满超时）不吃掉发送预算：单入口照样发出这一跳。"""
        posted: list = []
        slow = self._slow_sampler(0.6)
        tr = self._tracker(["http://a"], lambda u, t, b, timeout=8.0: (posted.append(u), (200, {"ok": True}))[1],
                           sampler=slow, push_timeout=0.3)
        with tr._lock:
            tr._last_sample_t = None                                # 采样已过期：这一跳要先同步采样
        code, _ = tr.heartbeat()
        self.assertEqual(code, 200)
        self.assertEqual(posted, ["http://a"])

    def test_lock_wait_still_counts_against_caller_budget(self):
        """heartbeat(within=剩余时间)：等在途心跳释放锁的时间仍从预算里扣（失败保修期、交棒确认的截止时间不被拉长）。"""
        release = threading.Event()
        self.addCleanup(release.set)
        timeouts_seen: list[float] = []

        def slow_poster(url, token, payload, timeout=8.0):
            timeouts_seen.append(timeout)
            release.wait(5.0)
            return 200, {"ok": True}

        tr = self._tracker(["http://a"], slow_poster)
        tr._push_lock.acquire()
        threading.Timer(0.4, tr._push_lock.release).start()
        t0 = time.monotonic()
        code, _ = tr.heartbeat(within=0.5)
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 0)
        for t in timeouts_seen:
            self.assertLess(t, 0.3, f"等锁时间未从请求超时预算扣除：{timeouts_seen}")
        self.assertLess(elapsed, 1.5, "等锁时间没算进预算：调用方剩余时间上限失效")

    @staticmethod
    def _slow_sampler(delay, calls=None):
        slow = mock.Mock(**{"cpu_pct.return_value": None, "mem.return_value": None, "storage.return_value": [],
                            "cpu_count.return_value": 2.0})

        def sample():
            if calls is not None:
                calls.append(1)
            # 被测预算使用单调时钟，保留真实采样耗时以覆盖同步采样占用的时间。
            time.sleep(delay)
            return []

        slow.gpus.side_effect = sample
        return slow

    def _blocking_tracker(self, sampler, posted=None, *, timeouts=None, **kw):
        release = threading.Event()
        self.addCleanup(release.set)

        def poster(url, token, payload, timeout=8.0):
            if posted is not None:
                posted.append((time.monotonic(), payload.get("closing")))
            if timeouts is not None:
                timeouts.append((timeout, payload.get("closing")))
            release.wait(5.0)
            return 200, {"ok": True}

        tr = self._tracker(["http://a"], poster, sampler=sampler, **kw)
        with tr._lock:
            tr._last_sample_t = None                                # 采样已过期：这一跳要先同步采样
        return tr

    def test_explicit_within_counts_sampling_time(self):
        """within 是从调用开始算的绝对截止：同步采样用掉的时间也从里面扣，不补回（7f10b99 补回了，约 0.6 秒才返回）。"""
        timeouts: list = []
        tr = self._blocking_tracker(self._slow_sampler(0.25), timeouts=timeouts, push_timeout=2.0)
        t0 = time.monotonic()
        code, _ = tr.heartbeat(within=0.35)
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 0)
        self.assertTrue(all(t <= 0.2 for t, _ in timeouts), f"同步采样耗时未从 within 预算扣除：{timeouts}")
        self.assertLess(elapsed, 1.5, "显式剩余时间没扣同步采样：越过调用方截止时间还在等网络")

    def test_within_longer_than_send_budget_keeps_send_after_sampling(self):
        """within 比发送预算宽时：采样不吃发送预算（采完照样发），但整次调用仍不越过 within。"""
        posted: list = []
        timeouts: list = []
        tr = self._blocking_tracker(self._slow_sampler(0.4), posted, timeouts=timeouts, push_timeout=0.4)
        t0 = time.monotonic()
        tr.heartbeat(within=0.6)
        elapsed = time.monotonic() - t0
        self.assertEqual(len(posted), 1, "采样后剩余的调用方时间里没发这一跳")
        self.assertLess(timeouts[0][0], 0.28, f"采样耗时补回后越过了 within 封顶：{timeouts}")
        self.assertLess(elapsed, 1.5, "采样耗时补回后越过了调用方截止")

    def test_lock_wait_exhausting_within_skips_sampling(self):
        """等在途心跳释放锁已用完调用方剩余时间：不再同步采样（采样会把调用拖过截止），也不发。"""
        calls: list = []
        tr = self._blocking_tracker(self._slow_sampler(0.3, calls), push_timeout=2.0)
        calls.clear()                                               # 建 tracker 时探测过一次 GPU
        tr._push_lock.acquire()
        threading.Timer(0.42, tr._push_lock.release).start()
        t0 = time.monotonic()
        code, _ = tr.heartbeat(within=0.45)
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 0)
        self.assertEqual(calls, [], "截止已到还在同步采样")
        self.assertLess(elapsed, 1.5)

    def test_fail_grace_releases_on_time_with_slow_sampling(self):
        """失败保修期（fail_grace=0.3）：采样与看板都慢时，保修期的心跳不越过截止，到点就发终态（7f10b99 约 0.53 秒）。"""
        posted: list = []
        timeouts: list = []
        tr = self._blocking_tracker(self._slow_sampler(0.22), posted, timeouts=timeouts, fail_grace=0.3, finish_budget=0.2,
                                    degraded_budget=0.2, finish_lock_wait=0.2, degraded_lock_wait=0.2)
        t0 = time.monotonic()
        with mock.patch("sys.stderr"):
            tr.finish(ok=False, rc=1)
        closing_at = [t for t, c in posted if c]
        self.assertTrue(closing_at, "保修期满没发终态")
        self.assertTrue(all(t <= 0.15 for t, c in timeouts if not c), f"保修期心跳预算越过 fail_grace 封顶：{timeouts}")
        self.assertLess(closing_at[0] - t0, 1.5, "保修期心跳越过了保修截止，实例晚放")


    def test_slow_board_inflight_threads_bounded_by_entries(self):
        """看板持续慢速返回：超时放弃的请求没回收前，同一入口不再起新请求（跳过、算一次失败），在途线程数不超过入口数。"""
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_poster(url, token, payload, timeout=8.0):
            release.wait(10.0)                                     # 慢流响应：一直不结束
            return 200, {"ok": True}

        def inflight():
            return sum(1 for t in threading.enumerate() if t.name == "labmon-ephemeral-post" and t.is_alive())

        base = inflight()
        tr = self._tracker(["http://a", "http://b"], slow_poster, push_timeout=0.1)
        with mock.patch("sys.stderr"):
            for _ in range(5):
                code, _ = tr.heartbeat()
                self.assertEqual(code, 0)
        self.assertLessEqual(inflight() - base, 2, "超时请求没回收前又起新请求：在途线程随轮次累积")
        self.assertGreaterEqual(tr._consec_fail, 5)

    def test_inflight_entry_skipped_to_next(self):
        """上一个请求还在途的入口直接跳过，转去下一个入口；它返回后照常回收、下轮又能用。"""
        release = threading.Event()
        self.addCleanup(release.set)
        hits: list = []

        def poster(url, token, payload, timeout=8.0):
            hits.append(url)
            if url == "http://a" and len(hits) == 1:
                release.wait(10.0)
            return 200, {"ok": True}

        tr = self._tracker(["http://a", "http://b"], poster, push_timeout=0.1)
        with mock.patch("sys.stderr"):
            self.assertEqual(tr.heartbeat()[0], 200)                # a 超时，b 成功
            tr._url_idx = 0                                         # 让下一跳从 a 开始
            self.assertEqual(tr.heartbeat()[0], 200)                # a 仍在途：跳过，不再发给 a
            self.assertEqual(hits, ["http://a", "http://b", "http://b"])
            release.set()
            th = tr._inflight.get("http://a")
            if th is not None:
                th.join(timeout=1.0)
                self.assertFalse(th.is_alive(), "已放行的心跳仍未完成")
            tr._url_idx = 0
            self.assertEqual(tr.heartbeat()[0], 200)                # a 已返回、回收：照常用
        self.assertEqual(hits[-1], "http://a")


class TestTrackerInjection(MediumTest):
    def test_tracker_uses_injected_sampler_and_releaser(self):
        """EphemeralTracker 的采样与释放可注入：payload 全取注入的采样，远程 stop 收尾调注入的释放，不碰本机 collect_* 与 unassign。"""
        data = {"mono": 100.0, "gpus": [{"index": 0, "uuid": "GPU-a", "name": "NVIDIA L4", "util": 80.0, "mem_used": 9000.0, "mem_total": 23034.0}],
                "cpu": {"cg": 10.0, "proc": None, "cap": 2.0}, "cpu_count": 2.0, "mem": {"used_gb": 5.0, "limit_gb": 50.0},
                "storage": [{"kind": "local", "label": "本地盘 /content", "path": "/content", "total_gb": 100.0, "avail_gb": 60.0}]}
        sampler = CR._RemoteSampler(data)
        released = []
        posts = []

        def poster(url, token, payload, timeout=8.0):
            posts.append(payload)
            return 200, ({"ok": True, "action": "stop"} if len(posts) == 2 else {"ok": True})

        boom = mock.Mock(side_effect=AssertionError("不该读本机"))
        with mock.patch.multiple(LE, collect_gpus=boom, collect_mem=boom, collect_storage=boom, collect_cpu_count=boom,
                                 unassign_runtime=boom):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:1", token="", project="proj-a", job="j1", host_id="colab-x",
                                     accel="L4", started_at=1.0, allow_unmounted=True, poster=poster,
                                     sampler=sampler, releaser=lambda: released.append(1), start_wait=0.0)
            tr._sample_once()
            tr.push_once()
            sampler.update({**data, "mono": 104.0, "cpu": {"cg": 14.0, "proc": None, "cap": 2.0}})
            tr._sample_once()
            tr.push_once()
            self.assertTrue(tr.stop_requested)
            tr.finish(ok=False, rc=143)
        p = posts[1]
        self.assertEqual(p["cpu_pct"], 50.0)                     # (14-10) / (4 秒 × 2 核)
        self.assertEqual(p["cpu_count"], 2.0)
        self.assertEqual(p["mem"], {"used_gb": 5.0, "limit_gb": 50.0})
        self.assertEqual(p["storage"][0]["path"], "/content")
        self.assertEqual(p["jobs"][0]["gpus"], [0])
        self.assertEqual(p["jobs"][0]["util_mean"], 80.0)
        self.assertTrue(posts[-1]["closing"])
        self.assertEqual(posts[-1]["release_reason"], "看板远程停止并释放")
        self.assertEqual(released, [1])


class TestCli(LargeTest):
    def test_build_colab_argv_and_parse(self):
        argv = CR.build_colab_argv("/usr/local/bin/colab", "exec", colab_config="/tmp/c.json", server="s1", extra_args=["--timeout", "20"])
        self.assertEqual(argv, ["/usr/local/bin/colab", "--config", "/tmp/c.json", "exec", "-s", "s1", "--timeout", "20"])
        _assert_valid_colab_exec_argv(self, argv, expect_session="s1")
        self.assertEqual(CR.build_colab_argv("colab", "stop", colab_config="/tmp/c.json", server="s1"),
                         ["colab", "--config", "/tmp/c.json", "stop", "-s", "s1"])
        self.assertEqual(CR.parse_marked_json("\x1b[32mConnecting\x1b[0m" + _wrap_json({"ok": 1})), {"ok": 1})
        for bad in ("no markers", f"{CR._BEGIN_MARK}\n{{bad\n{CR._END_MARK}"):
            with self.assertRaises(CR.ProbeError):
                CR.parse_marked_json(bad)

    def test_real_colab_cli_arg_parse_smoke(self):
        """本机装了 google-colab-cli 时，用不存在的 --config 冒烟参数位置（-s 在子命令后，代码不走位置参数）。"""
        exe = shutil.which("colab")
        if not exe:
            self.skipTest("本机未安装 google-colab-cli")
        with tempfile.TemporaryDirectory() as td:
            cfg = str(Path(td) / "none.json")
            for argv, stdin in ((CR.build_colab_argv(exe, "exec", colab_config=cfg, server="s", extra_args=["--timeout", "5"]), ""),
                                (CR.build_colab_argv(exe, "stop", colab_config=cfg, server="s"), None)):
                r = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=15)
                self.assertNotIn("No such option", r.stdout + r.stderr)
                self.assertNotIn("unexpected extra argument", r.stdout + r.stderr)

    def test_default_runner_strips_token_and_uses_stdin(self):
        seen = {}

        def fake_run(argv, **kw):
            self.assertNotIn("print(1)", str(argv))
            seen.update(kw)
            return subprocess.CompletedProcess(argv, 0, stdout='["ok","ok"]' , stderr="")

        with mock.patch.object(CR.CC, "assignment_python", return_value=Path(sys.executable)), \
                mock.patch.dict(os.environ, {"LABMON_TOKEN": "lmt_x", "LABMON_AGENT_TOKEN": "fake", "KEEP_ME": "1"}), \
                mock.patch.object(CR.CC, "_system_proxy", return_value={}), mock.patch.object(CR.subprocess, "run", side_effect=fake_run):
            self.assertEqual(CR._default_runner(["colab", "exec"], 15.0, "print(1)"), (0, "ok", ""))
        self.assertEqual(json.loads(seen["input"])["source"], "print(1)")
        self.assertEqual(seen["encoding"], "utf-8")
        self.assertNotIn("LABMON_TOKEN", seen["env"])
        self.assertNotIn("LABMON_AGENT_TOKEN", seen["env"])
        self.assertEqual(seen["env"]["KEEP_ME"], "1")

    def test_cli_validation_and_dispatch(self):
        with mock.patch.object(EP, "find_colab_bin", side_effect=FileNotFoundError("not found")):
            self.assertEqual(CLI.main(["colab", "relay", "--project", "proj-a", "--job", "j1"]), 3)
        with mock.patch.object(EP, "find_colab_bin", return_value="/usr/bin/colab"):
            self.assertEqual(CLI.main(["colab", "relay", "--project", "proj-a", "--job", "j1", "--pid", "0"]), 2)
            self.assertEqual(CLI.main(["colab", "relay", "--project", "proj-a", "--job", "j1", "--max-probe-fails", "-1"]), 2)
        with mock.patch.object(CR, "relay_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "relay", "--project", "proj-a", "--job", "j1", "--pid", "123", "--log", "/tmp/a.log",
                                       "--colab-config", "/tmp/c.json", "--session", "srv1", "--max-probe-fails", "5", "--stop-vm"]), 0)
        kw = m.call_args.kwargs
        self.assertEqual((kw["pid"], kw["log_path"], kw["colab_config"], kw["server"], kw["max_probe_fails"], kw["stop_vm"]),
                         (123, "/tmp/a.log", "/tmp/c.json", "srv1", 5, True))

    def test_cli_reuses_labmon_ephemeral_arg_definitions(self):
        """relay 的任务参数与目标参数来自 labmon_ephemeral 的唯一定义（含 --phase），不带只在实例里用的 --url / --token / --unassign。"""
        with mock.patch.object(LE, "_add_track_args", wraps=LE._add_track_args) as m_track, \
                mock.patch.object(LE, "_add_target_args", wraps=LE._add_target_args) as m_target, \
                mock.patch.object(CR, "relay_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "relay", "--project", "p", "--job", "j", "--phase", "staging", "--grace", "3"]), 0)
        self.assertTrue(m_track.called)
        self.assertEqual(m_target.call_args.kwargs, {"pid_required": False})
        self.assertEqual((m.call_args.kwargs["phase"], m.call_args.kwargs["grace_s"], m.call_args.kwargs["pid"],
                          m.call_args.kwargs["ttl_s"], m.call_args.kwargs["probe_timeout"]),
                         ("staging", 3.0, None, None, CR.DEFAULT_PROBE_TIMEOUT))
        self.assertEqual(CR.DEFAULT_PROBE_TIMEOUT, 30.0)
        for bad in ("--url", "--token", "--unassign"):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                CLI.main(["colab", "relay", "--project", "p", "--job", "j", bad] + ([] if bad == "--unassign" else ["x"]))
        at = LE.build_parser().parse_args(["attach", "--project", "p", "--job", "j", "--pid", "7", "--log", "/tmp/l", "--url", "http://x"])
        self.assertEqual((at.pid, at.log, at.url, at.ttl), (7, "/tmp/l", ["http://x"], LE.DEFAULT_TTL))

    def test_resolve_ttl_s_auto_floor_cap_and_explicit_override(self):
        """未传 --ttl 时按 interval 与 probe_timeout 自动保底并封顶 600s；显式传 --ttl 时尊重用户值。"""
        self.assertEqual(CR.resolve_ttl_s(30.0, 30.0, None), 210)
        self.assertEqual(CR.resolve_ttl_s(60.0, 30.0, None), 300)
        self.assertEqual(CR.resolve_ttl_s(30.0, 60.0, None), 300)
        self.assertEqual(CR.resolve_ttl_s(120.0, 120.0, None), EP.TTL_MAX)
        self.assertEqual(CR.resolve_ttl_s(5.0, 5.0, None), EP.TTL_DEFAULT)
        self.assertEqual(CR.resolve_ttl_s(60.0, 60.0, 150), 150)

    def test_probe_timeout_first_round_widened_and_retries_transient_errors(self):
        """首轮探测超时至少 45s，遇瞬时 ProbeError 按短退避重试；明确核对错误不重试；Ctrl+C 立即脱离。"""
        seen_timeouts: list = []
        waits: list = []
        ok_out = _wrap_json({"alive": True, "now": time.time(), "mono": 1.0, "cpu": {}, "gpus": [], "storage": []})

        # 1) 前 2 次瞬时失败，第 3 次成功；且首轮超时 >= 45s、后续轮次按 probe_timeout
        def flaky_runner(argv, timeout, stdin_text=None):
            seen_timeouts.append(argv[argv.index("--timeout") + 1])
            if len(seen_timeouts) <= 2:
                return 1, "", "websocket timeout"
            return 0, ok_out, ""

        relay = CR.ColabRelay(probe_timeout=30.0, runner=flaky_runner)
        with mock.patch.object(relay, "_wait", side_effect=waits.append), mock.patch("sys.stderr"):
            tracker, _sampler, _first = CR.start(relay, url="http://127.0.0.1:1", token="", project="proj-a", job="j1",
                                                 host_id="colab-retry", poster=lambda *a, **k: (200, {"ok": True}))
            relay.probe()
        self.assertEqual(seen_timeouts, ["45", "45", "45", "30"])
        self.assertEqual(waits, list(CR.FIRST_PROBE_BACKOFF_S))
        self.assertEqual(tracker.ttl_s, 210)

        # 用户显式传入更大 probe_timeout=60 时首轮不缩小
        seen_timeouts.clear()
        relay_wide = CR.ColabRelay(probe_timeout=60.0, runner=lambda argv, t, s=None: (seen_timeouts.append(argv[argv.index("--timeout") + 1]), (0, ok_out, ""))[1])
        relay_wide.probe(first=True)
        self.assertEqual(seen_timeouts, ["60"])

        # 2) 连续失败耗尽重试次数抛 ProbeError
        fails = [0]
        waits.clear()
        relay_fail = CR.ColabRelay(runner=lambda *a: (fails.__setitem__(0, fails[0] + 1), (1, "", "connect failed"))[1])
        with mock.patch.object(relay_fail, "_wait", side_effect=waits.append), mock.patch("sys.stderr"):
            with self.assertRaises(CR.ProbeError):
                CR.start(relay_fail, url="http://127.0.0.1:1", token="", project="proj-a", job="j1", host_id="colab-fail")
        self.assertEqual(fails[0], 1 + CR.FIRST_PROBE_RETRIES)
        self.assertEqual(len(waits), CR.FIRST_PROBE_RETRIES)

        # 3) 远端返回明确 error（确定性核对失败）立即抛 RuntimeError，不重试
        err_calls = [0]
        err_out = _wrap_json({"error": "目标进程 PID 999 不存在或已退出"})
        relay_err = CR.ColabRelay(pid=999, runner=lambda *a: (err_calls.__setitem__(0, err_calls[0] + 1), (0, err_out, ""))[1])
        with mock.patch("sys.stderr"):
            with self.assertRaises(RuntimeError):
                CR.start(relay_err, url="http://127.0.0.1:1", token="", project="proj-a", job="j1", host_id="colab-err")
        self.assertEqual(err_calls[0], 1)

        # 4) 首轮退避期间收到本机中断：立即脱离返回 128+SIGINT
        sig_calls = [0]
        relay_sig = CR.ColabRelay(runner=lambda *a: (sig_calls.__setitem__(0, sig_calls[0] + 1), (1, "", "timeout"))[1])

        def interrupt_wait(_sec):
            os.kill(os.getpid(), signal.SIGINT)

        with mock.patch.object(relay_sig, "_wait", side_effect=interrupt_wait), mock.patch("sys.stderr"):
            rc = relay_sig.run(url="http://127.0.0.1:1", token="", project="proj-a", job="j1", host_id="colab-sig")
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertEqual(sig_calls[0], 1)


@unittest.skipIf(sys.platform == "win32", "依赖 POSIX 信号与 /proc 进程探测")
class TestRelayEndToEndBoard(LargeTest):
    """真实临时看板（FX.board）+ 本机 python 充当远端 kernel：中继经 client.call 上报、收尾与远程 stop。"""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = mock.patch.dict(os.environ, {"LABMON_STATE": td.name, "LABMON_HOSTS": str(Path(td.name) / "hosts.toml"),
                                           "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.srv = FX.board(self, scopes=("read", "project"), name="boss", role="admin")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "内网项目"\n', {}, None, owner="boss")
        self.srv.sync()
        self.td = Path(td.name)
        for p in (mock.patch.object(EP, "MIN_PUSH_GAP_S", 0.0), mock.patch.object(EP, "find_colab_bin", return_value="colab"),
                  mock.patch.object(CR.ColabRelay, "_wait", lambda self, sec: self.wake.wait(min(sec, 0.3)))):
            p.start()
            self.addCleanup(p.stop)

    def _relay(self, runner, **kw) -> int:
        base = dict(project="proj-a", job="exp1", interval=5.0, runner=runner)
        base.update(kw)
        return CR.relay_cli(**base)

    def test_natural_exit_reports_progress_done_and_releases_with_stop_vm(self):
        logp = self.td / "train.log"
        # 首段进度落盘后阻塞等 stdin EOF，首轮探测完成后再写终段进度并退出，消除慢机竞态。
        proc = _spawn(
            f"import sys\nlog = open({str(logp)!r}, 'a')\nlog.write('PROGRESS 25/100\\n'); log.flush()\n"
            f"print('ready', flush=True)\nsys.stdin.buffer.read()\n"
            f"log.write('PROGRESS 100/100 done\\n'); log.flush()\n",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.addCleanup(_reap, proc)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.stdout.close)
        self._expect_marker(proc, b"ready")
        calls: list = []
        real = _local_kernel(calls, secret=os.environ["LABMON_TOKEN"], tc=self)
        probed = [False]

        def runner(argv, timeout, stdin_text=None):
            res = real(argv, timeout, stdin_text)
            if not probed[0] and stdin_text and "'relay_probe'" in stdin_text:
                probed[0] = True
                proc.stdin.close()
                proc.wait(timeout=5)
            return res

        rc = self._relay(runner, pid=proc.pid, log_path=str(logp),
                         host_id="colab-relay-ok", instance_id="inst-ok", colab_config="/tmp/cfg.json", server="s-ok", stop_vm=True)
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls if "stop" in c[0]], [["colab", "--config", "/tmp/cfg.json", "stop", "-s", "s-ok"]])
        rec = EP.load_json(EP._file("colab-relay-ok"), None)
        self.assertEqual((rec["state"], rec["released"], rec["project"]), ("down", True, "proj-a"))
        job = rec["jobs"][0]
        self.assertEqual((job["id"], job["status"], job["rc"], job["progress"]), ("exp1", "done", 0, [100, 100]))
        self.assertIn("--stop-vm", rec["release_reason"])
        self.assertEqual(rec["accel"], LE.detect_accel(LE.collect_gpus()))   # 硬件在远端识别（这里远端就是本机）

    def test_first_probe_seeing_exit_finishes_like_later_rounds(self):
        """首轮探测就发现目标已退出：与后续轮次同一个分支，直接收尾并按 --stop-vm 释放，不先报 running、不等下一轮。"""
        proc = _spawn("import time; time.sleep(30)")
        self.addCleanup(_reap, proc)
        calls: list = []
        real = _local_kernel(calls)
        n = [0]

        def runner(argv, timeout, stdin_text=None):
            if stdin_text and "'relay_probe'" in stdin_text:
                n[0] += 1
                if n[0] > 1:
                    return 1, "", "kernel busy"                    # 之后的探测都失败：旧代码会连续失败退出 3、不报终态
                rc, out, err = real(argv, timeout, stdin_text)
                self.assertIn('"alive": true', out)
                _reap(proc)                                        # 首轮核对之后、采样途中目标退出
                return rc, out.replace('"alive": true', '"alive": false'), err
            return real(argv, timeout, stdin_text)

        rc = self._relay(runner, pid=proc.pid, host_id="colab-first-exit", stop_vm=True, max_probe_fails=2)
        self.assertEqual(rc, 0)
        self.assertEqual(n[0], 1)
        self.assertEqual(len([c for c in calls if "stop" in c[0]]), 1)
        rec = EP.load_json(EP._file("colab-first-exit"), None)
        self.assertEqual((rec["state"], rec["released"], rec["jobs"][0]["status"]), ("down", True, "done"))

    def _assert_entry_failover(self, host_id, code, body):
        real_srvs = client.servers()
        first = dict(real_srvs[0], url="http://192.0.2.1:9")
        real_once = client._once
        hits: list = []
        proc = self._spawn_until_eof()

        def once(srv, *a, **kw):
            hits.append(srv["url"])
            if srv["url"] == first["url"]:
                return code, body, {}
            return real_once(srv, *a, **kw)

        def finish_target(_sec):
            # 首轮心跳完成后才让目标自然退出，终态上报应沿用健康入口。
            proc.stdin.close()
            proc.wait(timeout=5)

        with mock.patch.object(client, "servers", return_value=[first] + real_srvs), \
                mock.patch.object(client, "_once", side_effect=once), \
                mock.patch.object(CR.ColabRelay, "_wait", side_effect=finish_target):
            rc = self._relay(_local_kernel([]), pid=proc.pid, host_id=host_id)
        self.assertEqual(rc, 0)
        rec = EP.load_json(EP._file(host_id), None)
        self.assertIsNotNone(rec)
        self.assertEqual((rec["state"], rec["jobs"][0]["status"]), ("down", "done"))
        self.assertEqual(hits, [first["url"], real_srvs[0]["url"], real_srvs[0]["url"]])

    def test_heartbeat_fails_over_to_next_client_entry(self):
        """首个入口持续 504，心跳切换到健康入口。"""
        self._assert_entry_failover("colab-failover", 504, {"error": "gateway timeout"})

    def test_standby_entry_is_skipped_to_primary(self):
        """首个入口是备用看板（409 standby），心跳切换到主看板。"""
        self._assert_entry_failover("colab-standby", 409, {"error": "这台是备用", "standby": True})

    def _signal_target(self, setup):
        # 信号处理器装好后才通知父进程，避免启动慢时误发 SIGTERM。
        proc = _spawn(setup + "\nprint('ready', flush=True)\ntime.sleep(60)", stdout=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(_reap, proc)
        self._expect_marker(proc, b"ready")
        return proc

    def _expect_marker(self, proc, marker):
        self.assertTrue(select.select([proc.stdout], [], [], 5)[0], f"未收到子进程标记 {marker!r}")
        self.assertEqual(proc.stdout.readline().strip(), marker)

    def test_board_remote_stop_terms_then_kills_and_releases(self):
        proc = self._signal_target("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)")
        n = [0]

        def on_probe():
            n[0] += 1
            if n[0] == 2:                                          # 首轮上报之后，看板上点「停止实例」
                client.call("POST", "/api/ephemeral/colab-relay-stop/stop", {})

        calls: list = []
        rc = self._relay(_local_kernel(calls, tc=self, on_probe=on_probe), pid=proc.pid, host_id="colab-relay-stop",
                         grace_s=0.5, server="s-stop")
        self.assertEqual(rc, 137)
        self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)
        sigs = ["KILL" if '"sig": "KILL"' in c[1] else "TERM" for c in calls if c[1] and "'relay_signal'" in c[1]]
        self.assertEqual(sigs, ["TERM", "KILL"])
        self.assertEqual([c[0] for c in calls if "stop" in c[0]], [["colab", "stop", "-s", "s-stop"]])   # 远程停止一律释放实例
        rec = EP.load_json(EP._file("colab-relay-stop"), None)
        self.assertEqual((rec["state"], rec["released"]), ("down", True))
        self.assertEqual((rec["jobs"][0]["status"], rec["jobs"][0]["rc"]), ("failed", 137))
        self.assertIn("远程停止", rec["release_reason"])

    def test_local_interrupt_during_probe_detaches_even_if_target_exited(self):
        proc = self._spawn_until_eof()
        calls: list = []
        real = _local_kernel(calls)
        n = [0]

        def runner(argv, timeout, stdin_text=None):
            if stdin_text and "'relay_probe'" in stdin_text:
                n[0] += 1
                if n[0] == 2:                                      # 第二轮探测途中：目标已退出，本机按了 Ctrl+C
                    proc.stdin.close()
                    proc.wait(timeout=5)
                    os.kill(os.getpid(), signal.SIGINT)
            return real(argv, timeout, stdin_text)

        rc = self._relay(runner, pid=proc.pid, host_id="colab-detach", stop_vm=True)
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertEqual([c for c in calls if "stop" in c[0]], [])  # 没释放实例
        rec = EP.load_json(EP._file("colab-detach"), None)
        self.assertEqual(rec["state"], "online")                   # 没报终态
        self.assertFalse(rec.get("released"))

    def test_remote_stop_with_zero_grace_pulls_final_log_before_finish(self):
        logp = self.td / "stop.log"
        proc = self._signal_target(
            f"import signal, time\nlog = open({str(logp)!r}, 'a')\nlog.write('PROGRESS 1/100\\n'); log.flush()\n"
            "def h(*_):\n    log.write('PROGRESS 99/100 checkpoint saved\\n'); log.flush()\n"
            "    print('checkpoint', flush=True)\n"
            "signal.signal(signal.SIGTERM, h)"
        )
        real = _local_kernel([])
        n = [0]

        def runner(argv, timeout, stdin_text=None):
            if stdin_text and "'relay_probe'" in stdin_text:
                n[0] += 1
                if n[0] == 2:
                    client.call("POST", "/api/ephemeral/colab-stop-log/stop", {})
            out = real(argv, timeout, stdin_text)
            if stdin_text and "'relay_signal'" in stdin_text and '"sig": "TERM"' in stdin_text:
                self._expect_marker(proc, b"checkpoint")
            return out

        rc = self._relay(runner, pid=proc.pid, log_path=str(logp), host_id="colab-stop-log", grace_s=0.0)
        self.assertEqual(rc, 137)
        job = EP.load_json(EP._file("colab-stop-log"), None)["jobs"][0]
        self.assertEqual(job["progress"], [99, 100])               # 尾行按 tracker 收尾惯例记成“看板远程停止”，同 attach

    def test_dead_target_refused_and_probe_failures_exit_without_closing(self):
        proc = _spawn("pass")
        proc.wait()
        self.assertEqual(self._relay(_local_kernel([]), pid=proc.pid, host_id="colab-dead"), 2)
        self.assertIsNone(EP.load_json(EP._file("colab-dead"), None))

        live = _spawn("import time; time.sleep(60)")
        self.addCleanup(_reap, live)
        real = _local_kernel([])
        n = [0]

        def flaky(argv, timeout, stdin_text=None):
            n[0] += 1
            if n[0] == 1:
                return real(argv, timeout, stdin_text)
            return 1, "", "session disconnected"

        self.assertEqual(self._relay(flaky, pid=live.pid, host_id="colab-broken", max_probe_fails=2), 3)
        self.assertEqual(n[0], 3)                                  # 首轮 + 连续 2 次失败
        rec = EP.load_json(EP._file("colab-broken"), None)
        self.assertEqual(rec["state"], "online")                   # 不伪造终态，交给看板按 ttl_s 判断连
        self.assertFalse(rec.get("released"))
        self.assertIsNone(live.poll())

    def test_cli_to_board_auto_ttl_floor_and_explicit_override(self):
        """端到端上游集成：经 CLI.main 调真实 relay_cli 到临时看板，未传 --ttl 自动保底，显式传 --ttl 尊重用户值。"""
        real_runner = _local_kernel([])

        def _run_cli(host_id: str, job: str, extra: list[str]) -> dict:
            proc = self._spawn_until_eof()

            def finish_target(_sec: float) -> None:
                # 首轮心跳完成后再关闭写端，避免慢机上子进程在首轮探针前提前退出。
                if not proc.stdin.closed:
                    proc.stdin.close()
                    proc.wait(timeout=5)

            with mock.patch.object(CR, "_default_runner", side_effect=real_runner), \
                    mock.patch.object(CR.ColabRelay, "_wait", side_effect=finish_target), \
                    mock.patch("sys.stderr"):
                rc = CLI.main(["colab", "relay", "--project", "proj-a", "--job", job, "--pid", str(proc.pid),
                               "--host-id", host_id, "--interval", "60", "--probe-timeout", "45", *extra])
            self.assertEqual(rc, 0)
            return EP.load_json(EP._file(host_id), None)

        # 1) 未传 --ttl，调大 --interval 60 与 --probe-timeout 45 -> 自动保底 3*(60+45)+30 = 345
        self.assertEqual(_run_cli("colab-auto-ttl", "exp-auto-ttl", [])["ttl_s"], 345)
        # 2) 显式传 --ttl 150 -> 尊重用户值 150
        self.assertEqual(_run_cli("colab-explicit-ttl", "exp-explicit-ttl", ["--ttl", "150"])["ttl_s"], 150)

    def test_boot_id_derivation_and_first_probe_only(self):
        """#817：detect_boot_id / boot_instance_id 规范化校验；仅首轮探测带回 boot_id；
        仅当同时具备 (boot_id, pid, starttime) 时派生稳定 instance_id，缺失任一项回退随机，显式 --instance-id 优先。"""
        self._assert_boot_id_format()

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "detect_boot_id", return_value="11111111-2222-3333-4444-555555555555") as mb:
            d1 = LE.relay_probe({"first": True})
            d2 = LE.relay_probe({"first": False})
        self.assertEqual(d1.get("boot_id"), "11111111-2222-3333-4444-555555555555")
        self.assertNotIn("boot_id", d2)
        self.assertEqual(mb.call_count, 1)

        def _fake_runner(boot_val, starttime_val=4200):
            def run(argv, timeout, stdin_text=None):
                payload = {"now": time.time(), "mono": time.monotonic(), "started_at": time.time() - 60,
                           "accel": "L4", "gpus": [], "cpu": {}, "cpu_count": 2.0, "mem": None, "storage": [],
                           "alive": True, "starttime": starttime_val}
                if boot_val is not None:
                    payload["boot_id"] = boot_val
                return 0, _wrap_json(payload), ""
            return run

        tr1, _, _ = CR.start(CR.ColabRelay(pid=777, runner=_fake_runner("aa-bb-cc", 4200)),
                             url="http://127.0.0.1:9", token="", project="proj-a", job="j1", host_id="colab-b1")
        self.assertEqual(tr1.instance_id, "boot-aa-bb-cc-p777-4200")
        tr2, _, _ = CR.start(CR.ColabRelay(pid=777, runner=_fake_runner("aa-bb-cc", 4200)),
                             url="http://127.0.0.1:9", token="", project="proj-a", job="j1", host_id="colab-b1",
                             instance_id="custom-inst-1")
        self.assertEqual(tr2.instance_id, "custom-inst-1")
        # 无 --pid 或无 starttime 或无 boot_id：均回退随机 run-...
        tr_nopid, _, _ = CR.start(CR.ColabRelay(runner=_fake_runner("aa-bb-cc", 4200)),
                                  url="http://127.0.0.1:9", token="", project="proj-a", job="j1", host_id="colab-b1")
        self.assertTrue(tr_nopid.instance_id.startswith("run-"))
        tr_nost, _, _ = CR.start(CR.ColabRelay(pid=777, runner=_fake_runner("aa-bb-cc", None)),
                                 url="http://127.0.0.1:9", token="", project="proj-a", job="j1", host_id="colab-b1")
        self.assertTrue(tr_nost.instance_id.startswith("run-"))
        tr_noboot, _, _ = CR.start(CR.ColabRelay(pid=777, runner=_fake_runner(None, 4200)),
                                   url="http://127.0.0.1:9", token="", project="proj-a", job="j1", host_id="colab-b1")
        self.assertTrue(tr_noboot.instance_id.startswith("run-"))

    def _assert_boot_id_format(self):
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "boot_id"
            bp.write_text("550E8400-E29B-41D4-A716-446655440000\n", encoding="utf-8")
            raw = LE.detect_boot_id(str(bp))
            self.assertEqual(raw, "550E8400-E29B-41D4-A716-446655440000")
            iid = LE.boot_instance_id(raw, pid=12345, starttime=98765)
            self.assertEqual(iid, "boot-550e8400-e29b-41d4-a716-446655440000-p12345-98765")
            self.assertRegex(iid, EP.INSTANCE_ID_RE)
            self.assertIsNone(LE.detect_boot_id(str(Path(td) / "missing")))
            self.assertIsNone(LE.boot_instance_id("   ", pid=1, starttime=1))
            self.assertIsNone(LE.boot_instance_id(None, pid=1, starttime=1))
            # 缺 pid 或 starttime（或非法类型）一律返回 None，绝不退化为仅 boot-<boot_id>
            self.assertIsNone(LE.boot_instance_id(raw))
            self.assertIsNone(LE.boot_instance_id(raw, pid=12345))
            self.assertIsNone(LE.boot_instance_id(raw, pid=0, starttime=10))
            self.assertIsNone(LE.boot_instance_id(raw, pid=12345, starttime=-1))
            # 超长 boot_id 折叠头部但完整保留 suffix，总长 <= 64 且不同 pid/starttime 必不同
            long_a = LE.boot_instance_id("___" + "a" * 80, pid=101, starttime=500)
            long_b = LE.boot_instance_id("___" + "a" * 80, pid=101, starttime=501)
            self.assertLessEqual(len(long_a), 64)
            self.assertRegex(long_a, EP.INSTANCE_ID_RE)
            self.assertNotEqual(long_a, long_b)

    def test_same_vm_reconnect_reuses_boot_id_without_false_failure(self):
        """#817 端到端回归：同台未重启 VM 重连同一在跑进程 (boot_id, pid, starttime) 复用稳定 instance_id 不误判 failed；
        超时后重连撤销误结转行；同 VM 切换新进程 / 重跑同名短任务 / 重启换 boot_id 均自然获得新 instance_id。"""
        boot_a = "550e8400-e29b-41d4-a716-446655440000"
        self._assert_reconnect_and_rerun(boot_a)
        self._assert_timeout_recovery(boot_a)
        self._assert_switch_settles_previous_job(boot_a)
        self._assert_reboot_settles_previous_job(boot_a)
        self._assert_explicit_instance_id(boot_a)

    @staticmethod
    def _runner_with_boot(boot_val: str, *, starttime_fallback: int = 1001, detach_on_probe: int = 0,
                          on_first_probe=None):
        real = _local_kernel([])
        n = [0]

        def run(argv, timeout, stdin_text=None):
            if stdin_text and "'relay_probe'" in stdin_text:
                n[0] += 1
                if detach_on_probe and n[0] == detach_on_probe:
                    os.kill(os.getpid(), signal.SIGINT)
            rc, out, err = real(argv, timeout, stdin_text)
            if rc == 0 and stdin_text and "'relay_probe'" in stdin_text and CR._BEGIN_MARK in out:
                obj = CR.parse_marked_json(out)
                if "started_at" in obj:
                    obj["boot_id"] = boot_val
                    if obj.get("starttime") is None:
                        obj["starttime"] = starttime_fallback
                    if on_first_probe is not None:
                        on_first_probe()
                    out = _wrap_json(obj)
            return rc, out, err

        return run

    def _spawn_until_eof(self):
        return _spawn_until_eof(self)

    def _assert_reconnect_and_rerun(self, boot_a):
        from labmon import store as DB

        # 1) 同 VM 脱离后重连同一个在跑进程：复用同一 (boot_id, pid, starttime)，不写 rc=-1 failed，最终仅一条 done
        proc1 = self._spawn_until_eof()
        rc1 = self._relay(self._runner_with_boot(boot_a, starttime_fallback=1001, detach_on_probe=2),
                          pid=proc1.pid, host_id="colab-reconn", job="exp-keep")
        self.assertEqual(rc1, 128 + signal.SIGINT)
        rec1 = EP.load_json(EP._file("colab-reconn"), None)
        iid1 = rec1["instance_id"]
        self.assertTrue(iid1.startswith(f"boot-{boot_a}-p{proc1.pid}-"))
        self.assertEqual(rec1["state"], "online")
        start_ts_1 = rec1["jobs"][0]["start_ts"]

        # 调整参数重连同一个在跑进程（不传 --instance-id），随后让它自然退出
        rec1["last_push_t"] = time.time() - 10.0
        EP.save_json(EP._file("colab-reconn"), rec1)
        rc2 = self._relay(
            self._runner_with_boot(boot_a, starttime_fallback=1001, on_first_probe=proc1.stdin.close),
            pid=proc1.pid, host_id="colab-reconn", job="exp-keep",
        )
        self.assertEqual(rc2, 0)
        rec1_end = EP.load_json(EP._file("colab-reconn"), None)
        self.assertEqual(rec1_end["instance_id"], iid1)
        usage_rows = [r for _, r in DB.query_usage(host="colab-reconn", project="proj-a")]
        self.assertEqual(len(usage_rows), 1, f"同 VM 重连同一进程不应产生 rc=-1 失败行：{usage_rows!r}")
        self.assertEqual(usage_rows[0]["st"], "done")
        self.assertEqual(usage_rows[0]["s"], round(start_ts_1))

        # 2) 同 VM 在上一个任务正常 closing=True 后立刻重跑同名短任务（新进程不同 pid/starttime）：自然换新 instance_id，不撞 closing / 10s 幂等窗口
        # 确定性拨快墙钟 +3s（仍在 10s 幂等窗口内，但严格跨过上一轮整秒桶，避免亚秒碰撞且零 wall-clock sleep，#897 1d）
        proc_rerun = self._spawn_until_eof()
        real_time = time.time
        with mock.patch.object(time, "time", lambda: real_time() + 3.0):
            rc_rerun = self._relay(
                self._runner_with_boot(boot_a, starttime_fallback=1002, on_first_probe=proc_rerun.stdin.close),
                pid=proc_rerun.pid, host_id="colab-reconn", job="exp-keep",
            )
        self.assertEqual(rc_rerun, 0)
        rec_rerun = EP.load_json(EP._file("colab-reconn"), None)
        self.assertNotEqual(rec_rerun["instance_id"], iid1)
        usage_after_rerun = [r for _, r in DB.query_usage(host="colab-reconn", project="proj-a")]
        self.assertEqual([r["st"] for r in usage_after_rerun], ["done", "done"])

    def _assert_timeout_recovery(self, boot_a):
        from labmon import store as DB

        # 3) 同 VM 脱离后超过 ttl_s 被误结转为 failed，再重连同一个进程并完成：撤销超时失败行，仅留唯一 done
        proc_to = self._spawn_until_eof()
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=2001, detach_on_probe=2),
                        pid=proc_to.pid, host_id="colab-reconn-to", job="exp-to"),
            128 + signal.SIGINT,
        )
        EP.tick(t=time.time() + 400.0)
        to_rows = [r for _, r in DB.query_usage(host="colab-reconn-to", project="proj-a")]
        self.assertEqual([(r["n"], r["st"]) for r in to_rows], [("exp-to", "failed")])
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=2001, on_first_probe=proc_to.stdin.close),
                        pid=proc_to.pid, host_id="colab-reconn-to", job="exp-to"),
            0,
        )
        final_to_rows = [r for _, r in DB.query_usage(host="colab-reconn-to", project="proj-a")]
        self.assertEqual([(r["n"], r["st"]) for r in final_to_rows], [("exp-to", "done")])

    def _assert_switch_settles_previous_job(self, boot_a):
        from labmon import store as DB

        # 4) 同 VM 脱离后在 TTL 内切换去监控另一个新任务（新进程）：自然派生新 instance_id，旧 running 自动按 rc=-1 结转进 usage
        proc_sw1 = _spawn("import time; time.sleep(60)")
        self.addCleanup(_reap, proc_sw1)
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=3001, detach_on_probe=2),
                        pid=proc_sw1.pid, host_id="colab-switch", job="exp-sw-old"),
            128 + signal.SIGINT,
        )
        proc_sw2 = self._spawn_until_eof()
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=3002, on_first_probe=proc_sw2.stdin.close),
                        pid=proc_sw2.pid, host_id="colab-switch", job="exp-sw-new"),
            0,
        )
        sw_rows = [r for _, r in DB.query_usage(host="colab-switch", project="proj-a")]
        self.assertEqual({r["n"]: (r["st"], r.get("rc")) for r in sw_rows},
                         {"exp-sw-old": ("failed", "-1"), "exp-sw-new": ("done", "0")})

    def _assert_reboot_settles_previous_job(self, boot_a):
        from labmon import store as DB

        # 5) 真正重启/新开 VM（boot_id 变更）：自然派生新 instance_id，旧实例残留 running 按 rc=-1 结转为 failed
        boot_b = "660e8400-e29b-41d4-a716-446655440001"
        proc_old = _spawn("import time; time.sleep(60)")
        self.addCleanup(_reap, proc_old)
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=4001, detach_on_probe=2),
                        pid=proc_old.pid, host_id="colab-reboot", job="exp-old"),
            128 + signal.SIGINT,
        )
        proc_new = self._spawn_until_eof()
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_b, starttime_fallback=4001, on_first_probe=proc_new.stdin.close),
                        pid=proc_new.pid, host_id="colab-reboot", job="exp-new"),
            0,
        )
        rec_new = EP.load_json(EP._file("colab-reboot"), None)
        self.assertTrue(rec_new["instance_id"].startswith(f"boot-{boot_b}-p{proc_new.pid}-"))
        reboot_rows = [r for _, r in DB.query_usage(host="colab-reboot", project="proj-a")]
        self.assertEqual({r["n"]: (r["st"], r.get("rc")) for r in reboot_rows},
                         {"exp-old": ("failed", "-1"), "exp-new": ("done", "0")})

    def _assert_explicit_instance_id(self, boot_a):
        # 6) 显式 --instance-id 覆盖远端 boot_id
        proc_exp = self._spawn_until_eof()
        self.assertEqual(
            self._relay(self._runner_with_boot(boot_a, starttime_fallback=5001, on_first_probe=proc_exp.stdin.close),
                        pid=proc_exp.pid, host_id="colab-override", job="exp-ovr", instance_id="manual-id-99"),
            0,
        )
        self.assertEqual(EP.load_json(EP._file("colab-override"), None)["instance_id"], "manual-id-99")


class TestColabAuthPassthrough(SmallTest):
    def test_normalize_and_build_colab_argv_auth(self):
        self.assertIsNone(CR.normalize_colab_auth(None))
        self.assertIsNone(CR.normalize_colab_auth(""))
        self.assertIsNone(CR.normalize_colab_auth("   "))
        self.assertEqual(CR.normalize_colab_auth("ADC"), "adc")
        self.assertEqual(CR.normalize_colab_auth(" oauth2 "), "oauth2")
        for bad in ("service_account", "token", 123):
            with self.assertRaises(ValueError):
                CR.normalize_colab_auth(bad)  # type: ignore[arg-type]
        self.assertEqual(
            CR.build_colab_argv("/usr/local/bin/colab", "usage", colab_auth="ADC"),
            ["/usr/local/bin/colab", "--auth", "adc", "usage"],
        )
        self.assertEqual(
            CR.build_colab_argv("colab", "exec", colab_config="/tmp/c.json", colab_auth="adc", server="s1", extra_args=["--timeout", "9"]),
            ["colab", "--config", "/tmp/c.json", "--auth", "adc", "exec", "-s", "s1", "--timeout", "9"],
        )
        self.assertEqual(
            CR.build_colab_argv("colab", "stop", colab_config="/tmp/c.json", colab_auth="", server="s1"),
            ["colab", "--config", "/tmp/c.json", "stop", "-s", "s1"],
        )

    def test_exec_source_relay_and_cli_passthrough_auth(self):
        self.enterContext(mock.patch.object(CR.CC, "MIN_INTERVAL", 0))
        self.enterContext(mock.patch.object(CR.CC, "_last", {}))
        seen: list[list[str]] = []

        def fake_runner(argv, _timeout, _stdin):
            seen.append(list(argv))
            if "upload" in argv:
                return 0, "", ""
            return 0, _wrap_json({"ok": True}), ""

        CR.exec_source_with_env(
            fake_runner, "colab", lambda _p: "print(1)", env={"LABMON_AGENT_TOKEN": "tok"},
            colab_config="/c.json", colab_auth="ADC", server="s1", timeout=10,
        )
        self.assertEqual(seen[0][:6], ["colab", "--config", "/c.json", "--auth", "adc", "upload"])
        self.assertEqual(seen[1][:6], ["colab", "--config", "/c.json", "--auth", "adc", "exec"])
        seen.clear()
        CR.exec_remote(fake_runner, "colab", "relay_probe", {"first": True}, colab_auth="adc", server="s1")
        self.assertEqual(seen[0][:4], ["colab", "--auth", "adc", "exec"])
        seen.clear()
        relay = CR.ColabRelay(colab_bin="colab", colab_config="/c.json", colab_auth="ADC", server="s1", runner=fake_runner)
        self.assertEqual(relay.sync.colab_auth, "adc")
        relay.call_remote("relay_probe", {"first": True})
        relay.release_vm()
        self.assertEqual(seen[0][:6], ["colab", "--config", "/c.json", "--auth", "adc", "exec"])
        self.assertEqual(seen[1], ["colab", "--config", "/c.json", "--auth", "adc", "stop", "-s", "s1"])
        with mock.patch.object(CR, "relay_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "relay", "--project", "p", "--job", "j", "--colab-auth", "ADC"]), 0)
        self.assertEqual(m.call_args.kwargs["colab_auth"], "adc")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            CLI.main(["colab", "relay", "--project", "p", "--job", "j", "--colab-auth", "invalid"])
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), mock.patch("sys.stderr"):
            self.assertEqual(CR.relay_cli(project="p", job="j", colab_auth="invalid"), 2)


if __name__ == "__main__":
    unittest.main()
