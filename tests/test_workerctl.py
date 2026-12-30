"""workerctl 的离线测试：拉起 worker（没有 ssh 的主机在本机跑同一段远端命令）、部署只取 main 上已提交的版本。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import py_compile
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import copy_worker, isolated, mkdtemp, no_git_env, skip_on_windows, worker_env  # noqa: E402
from sizes import LargeTest, MediumTest, SmallTest  # noqa: E402
from tests.worker.helpers import wait_until  # noqa: E402
from labmon import workerctl  # noqa: E402


@skip_on_windows("依赖 POSIX bash 与进程组信号")
class StartTest(LargeTest):
    def test_daemon_skips_bytecode_without_changing_job_python(self):
        d = mkdtemp(self, procs=True).resolve()
        env = worker_env(d, LABMON_DATA_ROOT=str(d))
        # 沙箱可能不允许 stop 用 ps 核实身份，仍让测试守卫收回后台进程。
        env.update(LABMON_TICK="1", LABMON_MAX_LIFE_S="6", LABMON_FORECAST_PROCESS="1")
        for key in ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
            env.pop(key, None)
        wh = Path(env["LABMON_HOME"])
        copy_worker(wh)

        def run(*args):
            r = subprocess.run([sys.executable, str(wh / "labmon_worker.py"), *args, "--host", "a"],
                               cwd=d, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)

        root = d / "work"
        root.mkdir()
        (root / "sample.py").write_text("value = 1\n")
        (root / "check.py").write_text(
            "import os, sample, sys\n"
            "if 'PYTHONDONTWRITEBYTECODE' not in os.environ and not sys.dont_write_bytecode and os.path.isfile(sample.__cached__):\n"
            "    open('ok', 'w').close()\n")
        (root / "jobs.txt").write_text(f"test|{shlex.quote(sys.executable)} check.py  # gpus=0\n")
        run("add", str(root), "jobs.txt", "--project", "demo")
        cache = wh / "worker" / "__pycache__"
        self.assertFalse(cache.exists())
        try:
            run("run", "--daemon")
            self.assertTrue(wait_until((root / "ok").exists), "后台 worker 未完成实验环境检查")
            self.assertFalse(cache.exists())
            self.assertEqual(list((wh / "worker").rglob("*.pyc")), [])
        finally:
            run("stop")
            self.assertTrue(wait_until(lambda: not (wh / "hosts/a/worker.pid").exists()), "守护进程未退出")

    def test_entry_ignores_matching_bytecode_recreated_by_old_worker(self):
        """旧进程在隔离后补写同秒同大小的字节码，单用 -B 仍会命中。"""
        d = mkdtemp(self)
        copy_worker(d)
        init = d / "worker" / "__init__.py"
        source = init.read_bytes()
        init.write_bytes(b"raise RuntimeError('stale')".ljust(len(source)))
        stamp = init.stat().st_mtime_ns
        cache = init.parent / "__pycache__" / f"__init__.{sys.implementation.cache_tag}.pyc"
        py_compile.compile(str(init), cfile=str(cache), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        init.write_bytes(source)
        os.utime(init, ns=(stamp, stamp))
        old = subprocess.run([sys.executable, "-E", "-B", "-c", "import worker"], cwd=d, capture_output=True, text=True)
        self.assertIn("RuntimeError: stale", old.stderr)
        new = subprocess.run([sys.executable, "-I", "labmon_worker.py", "--help"], cwd=d, capture_output=True, text=True)
        self.assertEqual(new.returncode, 0, new.stderr)
        self.assertIn("--daemon", new.stdout)

    def test_crash_on_start_is_failure(self):
        """worker 拉起后 START_CHECK_S 秒内就退出了（ls 说未运行）：退出码非 0，输出带 worker.log 末尾的出错位置。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            py = d / "py"                         # 假的 python：run 直接退出，ls 报未运行
            py.write_text('#!/bin/sh\n[ "$1" = -I ] && exec python3 "$@"\n[ "$2" = ls ] && echo "worker：未运行（状态 2026-11-06 19:31:09）"\nexit 0\n')
            py.chmod(0o755)
            log = d / "alice" / "labmon" / "hosts" / "here" / "worker.log"
            log.parent.mkdir(parents=True)
            log.write_text("worker 启动 PID=1\nKeyError: 'stop'\n")
            (d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{d / "alice"}"\npython = "{py}"\n')
            # 记下 run_out 当时取到的 main 版本来比，不在拉起等的那几秒后再取一次：别的 agent 在主 checkout 里 pull（本地 main 各 worktree 共用）
            # 正好落在这几秒里，两次取到的就不同（11-08 整套跑时偶发失败一次，怀疑是它）
            sent = []
            real = workerctl.committed
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(d / "hosts.toml")}):
                # ka.sh 同一条连接写进去（#105）：内容换成固定的一句，不依赖本地 main 上有没有它（PR 合并前 CI 的 main 还没有）
                with mock.patch.object(workerctl, "committed", lambda name: sent.append((name, real(name) if name == "labmon_worker.py" else "#!/bin/sh\n# 假 ka.sh\n"))
                                       or sent[-1][1]), \
                        mock.patch.object(workerctl, "START_WAIT_S", 1), \
                        mock.patch.object(workerctl, "START_CHECK_S", 0.3):      # 假 python 的 run 立刻退出，不用等 3 秒
                    rc, out = workerctl.run_out("start", "here", [])
            self.assertEqual(rc, 3)
            self.assertIn("worker：未运行", out)
            self.assertIn("KeyError: 'stop'", out)
            # worker 照样写进去了，是 main 上已提交的版本（工作区里改了一半的不传）
            sent = dict(sent)
            self.assertIn("ka.sh", sent)
            self.assertIn("labmon_worker.py", sent)
            self.assertEqual((d / "alice" / "labmon" / "labmon_worker.py").read_text(), sent["labmon_worker.py"])
            self.assertEqual((d / "alice" / "labmon" / "ka.sh").read_text(), sent["ka.sh"])   # 停启保活的脚本与 worker 一起写到 worker_home
            for rel, body in sent.items():
                if rel.startswith("worker/"):
                    self.assertEqual((d / "alice" / "labmon" / rel).read_text(), body)

    def _handoff(self, d: Path, run_sh: str, *, check_s: float, wait_s: int, first=False) -> tuple[int, str, int]:
        """#686：--replace 交接的假环境。旧 worker 是一个活着的 sleep，PID 写在 worker.pid；假 python 的 ls 按 pid 文件里的进程在不在报，
        run 在后台跑 run_sh（$0 是 pid 文件、$1 是 worker.log）。返回 (退出码, 输出, 旧 PID)，后台进程在用例结束时收掉。"""
        import base64
        import io
        import signal
        import tarfile
        wh = d / "alice" / "labmon"
        hdir = wh / "hosts" / "here"
        hdir.mkdir(parents=True)
        pidf, log = hdir / "worker.pid", hdir / "worker.log"
        log.write_text("worker 启动 PID=1\n")
        old = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (old.kill(), old.wait()))
        if first:
            run_sh = f"pid={old.pid}; {run_sh}"  # 延迟登记活进程，仍由用例清理
        else:
            pidf.write_text(str(old.pid))

        def kill_new():
            p = pidf.read_text().strip() if pidf.exists() else ""
            if p.isdigit() and int(p) != old.pid:
                try:
                    os.kill(int(p), signal.SIGKILL)
                except OSError:
                    pass
        self.addCleanup(kill_new)
        py = d / "py"
        py.write_text('#!/bin/sh\n[ "$1" = -I ] && exec python3 "$@"\n'
                      f"pidf={pidf}; log={log}\n"
                      'case "$2" in\n'
                      '  ls) p=$(cat "$pidf" 2>/dev/null); if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then echo "worker：运行中 PID $p"; '
                      'else echo "worker：未运行"; fi; exit 0;;\n'
                      f"  run) sh -c '{run_sh}' \"$pidf\" \"$log\" >/dev/null 2>&1 </dev/null & exit 0;;\n"
                      "esac\n")
        py.chmod(0o755)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name in ("labmon_worker.py", "ka.sh"):
                ti = tarfile.TarInfo(name)
                ti.size = 2
                tf.addfile(ti, io.BytesIO(b"#\n"))
        h = {"id": "here", "worker_home": str(wh), "python": str(py), "shared": []}
        with mock.patch.object(workerctl, "host_conf", return_value=h), \
                mock.patch.object(workerctl.LS, "need"), \
                mock.patch.object(workerctl, "worker_bundle", return_value=(base64.b64encode(buf.getvalue()).decode(), [])), \
                mock.patch.object(workerctl, "START_CHECK_S", check_s), \
                mock.patch.object(workerctl, "START_WAIT_S", wait_s):
            rc, out = workerctl.run_out("start", "here", [])
        return rc, out, old.pid

    def test_first_start_delayed_pid(self):
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            rc, out, _ = self._handoff(Path(td).resolve(), 'sleep 4; echo "$pid" > "$0"',
                                       check_s=3, wait_s=10, first=True)
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, r"worker：运行中 PID \d+")

    def test_replace_handoff_gap_is_not_failure(self):
        """#686：--replace 时旧 worker 做完这一轮才退出、删掉 pid 文件，新 worker 等它消失后才写自己的 PID；
        核对那一刻落在这段空档里（ls 未运行、日志末尾是旧 worker 的告别行）不算拉起失败：等 pid 文件换成新 PID 再看。"""
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            gap = ('sleep 0.3; rm -f "$0"; echo "worker 退出（运行中的任务继续跑，下次启动时接管）" >> "$1"; '
                   'sleep 1.5; echo $$ > "$0"; exec sleep 60')
            rc, out, old = self._handoff(Path(td).resolve(), gap, check_s=0.8, wait_s=10)
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, r"worker：运行中 PID \d+")
            self.assertNotIn(f"PID {old}", out)

    def test_replace_without_handoff_is_failure(self):
        """#686：旧 worker 一直没把 pid 文件交出去（新 worker 启动即崩、或旧的这一轮做不完），ls 看到的“运行中”是旧 PID：报拉起失败，写明没交接。"""
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            rc, out, old = self._handoff(Path(td).resolve(), "exit 0", check_s=0.1, wait_s=1)
            self.assertEqual(rc, 3, out)
            self.assertIn(f"worker：运行中 PID {old}", out)
            self.assertIn(f"旧 worker（PID {old}）1 秒内没交接给新 worker", out)

    def test_worker_environment_uses_explicit_host_paths(self):
        """路径可含空格或 shell 字符，按 shell 参数转义。"""
        import shlex
        from labmon import caps as CP
        h = {"ka_bin": "/data/me/keep alive/$x"}
        args = shlex.split(CP.host_env_sh(h))
        # 常驻机无公共根时显式置空，覆盖宿主环境残留，避免 worker 回退到共享根。
        self.assertEqual(args, ["KA_BIN=" + h["ka_bin"], "LABMON_PUBLIC_ROOT="])
        self.assertEqual(shlex.split(CP.host_env_sh({})), ["LABMON_PUBLIC_ROOT="])

    def test_start_receives_keepalive_path(self):
        h = {"worker_home": "/worker", "python": "python3", "shared": [], "ka_bin": "/shared/ka"}
        with mock.patch.object(workerctl, "host_conf", return_value=h), \
                mock.patch.object(workerctl.LS, "need"), \
                mock.patch.object(workerctl, "committed", return_value="worker"), \
                mock.patch.object(workerctl, "ssh", return_value=(0, "ok")) as ssh, \
                mock.patch.object(workerctl.subprocess, "run", return_value=mock.Mock(returncode=0)):
            workerctl.run_out("start", "demo", [])
        command = ssh.call_args.args[1]
        self.assertIn("env KA_BIN=/shared/ka ", command)
        self.assertIn(" --replace --daemon", command)
        self.assertNotIn("setsid ", command)

    def test_guest_inherits_explicit_deployment_paths(self):
        from labmon import config
        h = config.guest_host({"id": "guest", "ssh": "user@host", "holder": "Bob"},
                              [{"id": "a", "data_root": "/shared", "ka_bin": "/shared/ka"}])
        self.assertEqual((h["data_root"], h["ka_bin"]), ("/shared", "/shared/ka"))


class StartLockTest(MediumTest):
    def setUp(self):
        def host(hid):
            return {"id": hid, "standalone": False, "python": "python3", "shared": [],
                    "worker_home": {"a": "/one/", "b": "/one", "c": "/two"}[hid]}

        self.enterContext(mock.patch.object(workerctl, "host_conf", host))
        self.need = self.enterContext(mock.patch.object(workerctl.LS, "need"))
        self.enterContext(mock.patch.object(workerctl, "worker_bundle", return_value=("pkg", ["test.py"])))
        self.enterContext(mock.patch.object(workerctl.subprocess, "run", return_value=mock.Mock(returncode=0)))
        self.ssh = self.enterContext(mock.patch.object(workerctl, "ssh"))
        self.lock = threading.Lock()
        self.waiting = threading.Event()
        observed = mock.MagicMock()
        observed.__enter__.side_effect = self.acquire
        observed.__exit__.side_effect = lambda *args: self.lock.release()
        self.enterContext(mock.patch.dict(workerctl._START_LOCKS, {("shared", "/one"): observed}))

    def acquire(self):
        if self.lock.locked():
            self.waiting.set()
        self.assertTrue(self.lock.acquire(timeout=5))

    def test_shared_lock_and_other_domain(self):
        inside = threading.Event()
        finished = threading.Event()
        order = []

        def run(h, cmd, stdin):
            hid = h["id"]
            order.append(hid)
            self.assertEqual(stdin, "pkg")
            self.assertIn(" ls --host ", cmd)
            self.assertEqual(" --replace " in cmd, hid != "b")
            if hid == "a":
                inside.set()
                self.assertTrue(finished.wait(3))
                order.append("结束")
                raise OSError()
            if hid == "c":
                finished.set()
            return 0, ""

        self.ssh.side_effect = run
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(workerctl.run_out, "start", "a", [])
            self.assertTrue(inside.wait(3))
            second = pool.submit(workerctl.run_out, "start", "b", [], deploy="if_missing")
            self.assertTrue(self.waiting.wait(3))
            self.assertEqual(pool.submit(workerctl.run_out, "start", "c", []).result(4), (0, ""))
            with self.assertRaises(OSError):
                first.result(4)
            self.assertEqual(second.result(4), (0, ""))
        self.assertEqual(order, ["a", "c", "结束", "b"])

    def test_recheck_lease_after_wait(self):
        with ThreadPoolExecutor(1) as pool:
            with self.lock:
                pending = pool.submit(workerctl.run_out, "start", "a", [])
                self.assertTrue(self.waiting.wait(3))
                self.need.side_effect = PermissionError("已切主")
            with self.assertRaises(PermissionError):
                pending.result(3)
            self.ssh.assert_not_called()
            self.assertFalse(self.lock.locked())


class AddTest(SmallTest):
    def test_refuses_outside_stop_path_before_ssh(self):
        with mock.patch.object(workerctl, "ssh") as ssh, mock.patch.object(workerctl, "host_conf",
                return_value={"worker_home": "/worker", "python": "python3"}):
            rc, out = workerctl.run_out("add", "test", ["/root", "q.txt"], stop="file:../outside")
        self.assertEqual(rc, 2)
        self.assertIn("清单目录内的相对路径", out)
        ssh.assert_not_called()


class FitListTest(SmallTest):
    def test_fit_list_passes_flag_and_hosts(self):
        # fit --list（#35 B）：--list 是不带值的开关，--hosts 逗号分隔；位置参数在 --host 前
        with mock.patch.object(workerctl, "ssh", return_value=(0, "")) as ssh, mock.patch.object(workerctl, "host_conf",
                return_value={"worker_home": "/worker", "python": "python3"}):
            workerctl.run_out("fit", "a", ["/root", "jobs/q.txt"], project="p", list=True, hosts="a,b")
        self.assertIn("fit /root jobs/q.txt --list --project p --hosts a,b --host a", ssh.call_args.args[1])


class OverrideCliTest(LargeTest):
    def test_project_pause_focus_global_unless_host(self):
        """#96：labmon pause / focus <项目> 不带 --host 只改主机清单（所有主机，含之后加入的），不连服务器；
        带 --host 照旧只下给那几台；不带 --host 的 pause --now 另给各在用主机下“只停一次”（once），resume 一条撤干净。
        #162：经看板接口（POST /api/override/…），看板那边改主机清单、下指令；输出逐行照旧。"""
        import contextlib
        import io
        from fixtures import board
        from labmon import __main__ as M
        from labmon import config as K, projects
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            (d / "hosts.toml").write_text('[[hosts]]\nid = "a"\n\n[[hosts]]\nid = "b"\n')
            env = {"LABMON_HOSTS": str(d / "hosts.toml"), "LABMON_STATE": str(d / "state")}
            calls = []
            fake = lambda *a, **kw: calls.append((a, kw)) or [{"host": h, "rc": 0, "out": "生效中：…"} for h in a[3]]   # noqa: E731
            with mock.patch.dict(os.environ, env), mock.patch.object(workerctl, "override_each", fake), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                for pid in ("a1", "demo-b"):
                    projects.put_config(pid, f'id = "{pid}"\n')
                board(self)
                self.assertEqual(M.main(["pause", "demo-b"]), 0)
                self.assertEqual((K.sched().get("pause"), calls), ({"demo-b": None}, []))
                self.assertEqual(M.main(["pause", "demo-b", "--now", "--until", "+2h"]), 0)
                self.assertEqual(calls, [(("add", "pause", "demo-b", ["a", "b"], None, True), {"once": True})])
                self.assertIsNotNone(K.sched()["pause"]["demo-b"])                    # 到期写进主机清单的那条
                self.assertEqual(M.main(["resume", "demo-b"]), 0)
                self.assertNotIn("pause", K.sched())
                self.assertEqual(len(calls), 1)
                self.assertEqual(M.main(["focus", "a1", "--host", "b"]), 0)
                self.assertEqual(calls[-1], (("add", "focus", "a1", ["b"], None, False), {"by": "boss", "expect_by": None}))   # #27：带 --host 的记谁下的
                self.assertNotIn("focus", K.sched())
                self.assertIn("[a] 生效中：…\n[b] 生效中：…\n", out.getvalue())
                with contextlib.redirect_stderr(io.StringIO()) as err:              # drain 要 admin 令牌：实验会话的 project 令牌做不了
                    self.assertEqual(M.main(["drain", "a"]), 3)
                self.assertIn("admin", err.getvalue())
                self.assertIn("labmon login --admin", err.getvalue())


def _fixture_revision(git, branch):
    """临时仓库直接写入测试树，不触发开发机的提交签名、编辑器与钩子。"""
    git("add", "-A")
    tree = git("write-tree").stdout.strip()
    rev = git("commit-tree", tree, "-m", branch).stdout.strip()
    git("update-ref", "HEAD", rev)


class CommittedTest(LargeTest):
    def test_takes_main_not_branch(self):
        """在分支的 worktree 里跑：部署取 main 上已提交的版本，不取分支上提交了的、也不取工作区改了的；路径相对包目录，不相对仓库根。"""
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve()
            pkg = repo / "labmon"
            pkg.mkdir()
            git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],   # noqa: E731
                                            capture_output=True, text=True, check=True)
            git("init", "-q", "-b", "main")
            (pkg / "labmon_worker.py").write_text("main 上的\n", encoding="utf-8")
            _fixture_revision(git, "main")
            git("checkout", "-q", "-b", "feat")
            (pkg / "labmon_worker.py").write_text("分支上提交的\n", encoding="utf-8")
            _fixture_revision(git, "feat")
            (pkg / "labmon_worker.py").write_text("工作区改了一半的\n", encoding="utf-8")
            with mock.patch.object(workerctl, "HERE", pkg):
                self.assertEqual(workerctl.committed("labmon_worker.py"), "main 上的\n")

    def test_start_deploys_worker_package_from_main_and_prunes_stale(self):
        """#168：worker start 单条连接只打包部署 main 上已提交的 labmon_worker.py、worker/*.py 与 ka.sh；
        忽略分支提交与未提交改动，清理远端已删的旧模块与 __pycache__，脏工作区对 worker/*.py 有提示；解包失败不破坏已有文件。"""
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            pkg = self._prepare_divergent_worker_tree(d)

            wh = d / "alice" / "labmon"
            (wh / "worker" / "__pycache__").mkdir(parents=True)
            (wh / "worker/forecast.py").touch()
            (wh / "worker/forecast_pool.py").touch()
            (wh / "worker" / "obsolete.py").write_text("# 旧模块\n")
            (wh / "worker" / "__pycache__" / "sched.cpython-38.pyc").write_bytes(b"stale")
            py = d / "py"
            py.write_text('#!/bin/sh\n[ "$1" = -I ] && exec python3 "$@"\n[ "$2" = ls ] && echo "worker：运行中 PID 1"\nexit 0\n')
            py.chmod(0o755)
            h = {"id": "here", "worker_home": str(wh), "python": str(py), "shared": []}
            ssh_calls = []
            real_ssh = workerctl.ssh
            with mock.patch.object(workerctl, "HERE", pkg), \
                    mock.patch.object(workerctl, "host_conf", side_effect=lambda hid: dict(h, id=hid)), \
                    mock.patch.object(workerctl.LS, "need"), \
                    mock.patch.object(workerctl, "START_WAIT_S", 1), \
                    mock.patch.object(workerctl, "START_CHECK_S", 0.05), \
                    mock.patch.object(workerctl, "ssh", lambda hh, cmd, stdin="", timeout=None: (ssh_calls.append(cmd), real_ssh(hh, cmd, stdin, timeout))[1]):
                rc, out = workerctl.run_out("start", "here", [])
                self.assertEqual(rc, 0, out)
                self.assertEqual(len(ssh_calls), 1)
                self.assertFalse((wh / "worker" / "__pycache__").exists())
                self._deploy_peer_while_writing(wh, ssh_calls)
            self.assertIn("工作区的 labmon_worker.py、worker/ 或 ka.sh 与 main 上的不同", out)
            self.assertEqual((wh / "labmon_worker.py").read_text(), "#!/usr/bin/env python3\n# main 入口\n")
            self.assertEqual((wh / "ka.sh").read_text(), "#!/bin/sh\n# main ka\n")
            self.assertEqual(sorted(p.name for p in (wh / "worker").glob("*.py")), ["__init__.py", "pure.py", "sched.py"])
            self.assertEqual((wh / "worker" / "pure.py").read_text(), "# main pure\n")
            self.assertEqual((wh / "worker" / "sched.py").read_text(), "# main sched\n")
            self.assertFalse((wh / "worker" / "obsolete.py").exists())
            self.assertEqual((wh / "worker/forecast/pool/__init__.py").read_text(), "value = 3")
            self.assertEqual(list(wh.glob(".deploy.*")), [])

            # 解包失败（传输截断/坏数据）：不覆盖已有文件，不留临时目录
            installed = {p: p.read_bytes() for p in wh.rglob("*") if p.is_file()}
            with mock.patch.object(workerctl, "HERE", pkg), \
                    mock.patch.object(workerctl, "host_conf", return_value=h), \
                    mock.patch.object(workerctl.LS, "need"), \
                    mock.patch.object(workerctl, "worker_bundle", return_value=("not-valid-gzip", ["__init__.py", "sched.py"])):
                rc_bad, _ = workerctl.run_out("start", "here", [])
            self.assertNotEqual(rc_bad, 0)
            self.assertEqual({p: p.read_bytes() for p in wh.rglob("*") if p.is_file()}, installed)
            self.assertEqual(list(wh.glob(".deploy.*")), [])

    def _deploy_peer_while_writing(self, wh, ssh_calls):
        """第二台推包期间，第一台旧解释器仍可能不断创建缓存文件。"""
        cache = wh / "worker" / "__pycache__"
        cache.mkdir()
        stale = cache / "old.pyc"
        stale.touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            deploy = pool.submit(workerctl.run_out, "start", "peer", [], timeout=15)
            while not deploy.done():
                try:
                    cache.mkdir(exist_ok=True)
                    (cache / "active.pyc").write_bytes(b"busy")
                except FileNotFoundError:
                    continue  # 目录刚被隔离，下次导入重建
                wait([deploy], timeout=0.01)
            rc, out = deploy.result()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(ssh_calls), 2)
        self.assertNotIn(f"rm -rf {cache}", ssh_calls[-1])
        self.assertFalse(stale.exists())
        self.assertTrue((cache / "active.pyc").exists())

    def _prepare_divergent_worker_tree(self, d):
        repo = d / "repo"
        pkg = repo / "labmon"
        (pkg / "worker").mkdir(parents=True)
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],   # noqa: E731
                                        capture_output=True, text=True, check=True)
        git("init", "-q", "-b", "main")
        (pkg / "labmon_worker.py").write_text("#!/usr/bin/env python3\n# main 入口\n")
        (pkg / "ka.sh").write_text("#!/bin/sh\n# main ka\n")
        (pkg / "worker" / "__init__.py").write_text("# main init\n")
        pool = pkg / "worker/forecast/pool"
        pool.mkdir(parents=True)
        (pool.parent / "__init__.py").write_text("from .pool import value")
        (pool / "__init__.py").write_text("value = 3")
        (pkg / "worker" / "pure.py").write_text("# main pure\n")
        (pkg / "worker" / "sched.py").write_text("# main sched\n")
        _fixture_revision(git, "main")
        git("checkout", "-q", "-b", "feat")
        (pkg / "worker" / "sched.py").write_text("# 分支 sched\n")
        (pkg / "worker" / "extra.py").write_text("# 分支新增\n")
        _fixture_revision(git, "feat")
        (pkg / "worker" / "sched.py").write_text("# 未提交 sched\n")
        return pkg

    def test_start_if_missing_compat_legacy_and_daemon_worker(self):
        """#114 P4 + #224：deploy='if_missing' 保留远端已有旧 worker 时不传 --daemon（走 setsid/nohup 回退），
        新版 worker（run --help 含 --daemon）走 --daemon 后台启动。"""
        no_git_env(self)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            # 1) 旧 worker：不认识 --daemon（传了直接 exit 2）
            wh_old = d / "old" / "labmon"
            wh_old.mkdir(parents=True)
            (wh_old / "labmon_worker.py").write_text("# legacy worker\n")
            rec_old = d / "old.rec"
            up_old = d / "old.up"
            py_old = d / "py_old"
            py_old.write_text(
                "#!/bin/sh\n"
                "shift\n"
                "case \"$1\" in\n"
                f"  ls) [ -f {up_old} ] && echo 'worker：运行中 PID 1' || echo 'worker：未运行'; exit 0;;\n"
                "  run)\n"
                "    for a in \"$@\"; do [ \"$a\" = --help ] && echo 'usage: run [--host H]' && exit 0; done\n"
                "    for a in \"$@\"; do [ \"$a\" = --daemon ] && echo 'unrecognized arguments: --daemon' >&2 && exit 2; done\n"
                f"    echo \"$*\" > {rec_old}; touch {up_old}; exit 0;;\n"
                "esac\n"
            )
            py_old.chmod(0o755)
            h_old = {"id": "here", "worker_home": str(wh_old), "python": str(py_old), "shared": []}
            with mock.patch.object(workerctl, "host_conf", return_value=h_old), \
                    mock.patch.object(workerctl.LS, "need"), \
                    mock.patch.object(workerctl, "START_WAIT_S", 1), \
                    mock.patch.object(workerctl, "START_CHECK_S", 0.05), \
                    mock.patch.object(workerctl, "worker_bundle", return_value=("", [])):
                rc, out = workerctl.run_out("start", "here", [], deploy="if_missing")
            self.assertEqual(rc, 0, out)
            self.assertEqual((wh_old / "labmon_worker.py").read_text(), "# legacy worker\n")
            self.assertNotIn("--daemon", rec_old.read_text())

            self._assert_daemon_start_if_missing(d)

    def _assert_daemon_start_if_missing(self, d):
        # 2) 新 worker：run --help 含 --daemon，走 --daemon 启动且不覆盖已有文件
        wh_new = d / "new" / "labmon"
        wh_new.mkdir(parents=True)
        (wh_new / "labmon_worker.py").write_text("# existing new worker\n")
        rec_new = d / "new.rec"
        up_new = d / "new.up"
        py_new = d / "py_new"
        py_new.write_text(
            "#!/bin/sh\n"
            "shift\n"
            "case \"$1\" in\n"
            f"  ls) [ -f {up_new} ] && echo 'worker：运行中 PID 2' || echo 'worker：未运行'; exit 0;;\n"
            "  run)\n"
            "    for a in \"$@\"; do [ \"$a\" = --help ] && echo 'usage: run [--daemon] [--host H]' && exit 0; done\n"
            f"    echo \"$*\" > {rec_new}; touch {up_new}; exit 0;;\n"
            "esac\n"
        )
        py_new.chmod(0o755)
        h_new = {"id": "here", "worker_home": str(wh_new), "python": str(py_new), "shared": []}
        with mock.patch.object(workerctl, "host_conf", return_value=h_new), \
                mock.patch.object(workerctl.LS, "need"), \
                mock.patch.object(workerctl, "START_WAIT_S", 1), \
                mock.patch.object(workerctl, "START_CHECK_S", 0.05), \
                mock.patch.object(workerctl, "worker_bundle", return_value=("", [])):
            rc2, out2 = workerctl.run_out("start", "here", [], deploy="if_missing")
        self.assertEqual(rc2, 0, out2)
        self.assertEqual((wh_new / "labmon_worker.py").read_text(), "# existing new worker\n")
        self.assertIn("--daemon", rec_new.read_text())


class NestedInstallTest(SmallTest):
    flat = ("__init__.py", "forecast.py", "forecast_pool.py")
    nested = ("__init__.py", "forecast/__init__.py", "forecast/pool/__init__.py",
              "forecast/solvers/__init__.py", "forecast/solvers/exact.py")

    def stage(self, files):
        stage = mkdtemp(self)
        for name in files:
            dst = stage / "worker" / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text("# " + files[-1])
        (stage / "labmon_worker.py").write_text("# " + files[-1])
        return stage

    def check_tree(self, home, files):
        worker = home / "worker"
        self.assertCountEqual([p.relative_to(worker).as_posix() for p in worker.rglob("*.py")], files)
        for name in files:
            self.assertEqual((worker / name).read_text(), "# " + files[-1])
        self.assertEqual((home / "labmon_worker.py").read_text(), "# " + files[-1])

    def test_upgrade_downgrade_cache_and_manifest(self):
        home = self.stage(self.flat)
        for files in (self.nested, self.flat, self.nested):
            cache = home / "worker" / ("forecast/pool" if files == self.flat else "") / "__pycache__"
            cache.mkdir()
            (cache / "obsolete.pyc").touch()
            (home / ".zipapp_sha").touch()
            stage = self.stage(files)
            with self.assertRaises(ValueError):
                workerctl._install_tree(stage, home, files[:-1])
            workerctl._install_tree(stage, home, files)
            self.assertFalse(cache.exists())
            self.assertFalse((home / ".zipapp_sha").exists())
            self.check_tree(home, files)
            self.assertEqual((home / "worker/forecast").exists(), files == self.nested)

    def test_rollback_both_directions(self):
        for before, after in ((self.flat, self.nested), (self.nested, self.flat)):
            home, stage = self.stage(before), self.stage(after)

            def fail_on_entry(src, dst):
                if Path(src) == stage / "labmon_worker.py":
                    raise OSError("模拟入口替换失败")
                os.replace(src, dst)

            with self.assertRaises(OSError):
                workerctl._install_tree(stage, home, after, fail_on_entry)
            self.check_tree(home, before)
            self.assertEqual((home / "worker/forecast").exists(), before == self.nested)

    def test_agent_rejects_flat_installer_before_replacement(self):
        from labmon import serve
        isolated(self)
        raw, _ = serve.AG.issue_token("ag-test", "boss")
        who = serve.AG.AgentIdent("ag-test", serve.AG._h(raw), "boss")
        handler = mock.Mock(headers={})
        bundle = dict(pkg_names=list(self.nested))
        with mock.patch.object(serve.AG, "bundle", return_value=bundle):
            serve.Handler._get_agent_bundle(handler, who, "")
            self.assertEqual(handler._json.call_args.args[0], 426)
            handler.headers["X-Labmon-Worker-Tree"] = "1"
            serve.Handler._get_agent_bundle(handler, who, "")
            handler._json.assert_called_with(200, bundle)

    def test_agent_installs_recursive_bundle(self):
        from labmon import labmon_agent
        home = self.stage(self.flat)
        agent = mock.Mock()
        with mock.patch.object(workerctl, "committed_tree", return_value=["worker/" + n for n in self.nested]), \
                mock.patch.object(workerctl, "committed", return_value="# " + self.nested[-1]):
            b64, names = workerctl.worker_bundle()
        agent.http.request.return_value = (200, dict(bundle_b64=b64, pkg_names=names, sha256="test"))
        ok, msg = labmon_agent.LabmonAgent._fetch_and_install_bundle(agent, str(home), str(home / "probe.py"))
        self.assertTrue(ok, msg)
        agent._save_bundle_sha.assert_called_once()
        self.check_tree(home, self.nested)


if __name__ == "__main__":
    unittest.main()
