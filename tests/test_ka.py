"""labmon/ka.sh（停启 GPU 保活，#105）的测试：几种起法下 running、stop、start 的退出码与进程组；认保活与发信号同一套规则；
失败的原因写到标准错误；与 worker 的 ka_owned 结论一致（两份：worker 在服务器上跑、不 import 本包，ka.sh 是 shell）。

用真进程（一个等待信号的 Python 脚本当保活）、真 ps 与 /proc：只在 Linux 上跑（macOS 没有 /proc、flock、setsid、realpath -m；
CI 在 Linux 上跑）。脚本路径都在临时目录里，ps 扫到的别的进程对不上，不会误停。

    python -m unittest tests.test_ka -v
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import worker_module  # noqa: E402
from tests.sizes import LargeTest  # noqa: E402

KA = Path(__file__).resolve().parent.parent / "labmon" / "ka.sh"
# 假保活：父子各自在装好信号处理器后通知测试，再阻塞到收到退出信号。
KEEP = """import os, signal, sys
if os.environ.get("KA_CHILD"):
    os.fork()
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
if "KA_READY_FD" in os.environ:
    fd = int(os.environ["KA_READY_FD"])
    os.write(fd, b"1")
    os.close(fd)
while True:
    signal.pause()
"""


@unittest.skipIf(sys.platform == "win32", "依赖 POSIX bash")
class KaPreflightTest(LargeTest):
    REQUIRES = frozenset({"bash", "posix"})

    def test_start_checks_paths_before_waiting(self):
        """模拟已拿锁且没有保活，配置错误应在启动等待前写明路径和调用者。"""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            script = d / "keep.py"
            script.touch()
            script.chmod(0o600)
            config = d / "ka.env"
            config.write_text('flock() { return 0; }\nps() { return 0; }\n')
            checksum = subprocess.check_output(["cksum"], input=tmp.encode()).split()[0].decode()
            lock = Path(f"/tmp/agri-ka-{checksum}.lock")
            lock.touch(exist_ok=False)
            self.addCleanup(lock.unlink, missing_ok=True)
            for directory, name, reason, path in (
                (d / "missing", script.name, "保活目录不存在", d / "missing"),
                (d, "missing.py", "保活脚本不存在", d / "missing.py"),
                (d, script.name, "保活解释器不可执行", script),
            ):
                with self.subTest(reason=reason):
                    env = dict(os.environ, KA_ENV=str(config), KA_CALLER="test", KA_START_S="30",
                               AGRI_ROOT=tmp, AGRI_KA_DIR=str(directory), AGRI_KA_SCRIPT=name, AGRI_KA_PY=str(script))
                    r = subprocess.run(["bash", str(KA), "start"], env=env, timeout=5, capture_output=True, text=True)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    expected = f"RESTORE_FAILED {reason}：{path}；调用者 test"
                    self.assertIn(expected, r.stderr)
                    self.assertIn(expected, (d / "keepalive" / "events.log").read_text())

    def test_start_resolves_python_from_keepalive_directory(self):
        """从外层目录调用，假解释器立即退出，预检通过后应走到启动超时。"""
        with tempfile.TemporaryDirectory() as tmp:
            caller = Path(tmp)
            directory = caller / "kad"
            python = directory / "venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/bin/sh\nexit 1\n")
            python.chmod(0o700)
            (caller / "demo-ka-python").symlink_to(python)
            (directory / "keep.py").touch()
            config = caller / "ka.env"
            config.write_text('flock() { return 0; }\nps() { return 0; }\n')
            checksum = subprocess.check_output(["cksum"], input=tmp.encode()).split()[0].decode()
            lock = Path(f"/tmp/agri-ka-{checksum}.lock")
            lock.touch(exist_ok=False)
            self.addCleanup(lock.unlink, missing_ok=True)
            pid_dir = Path(f"/tmp/agri-ka-{checksum}")
            pid_dir.mkdir()
            self.addCleanup(pid_dir.rmdir)
            for interpreter, code, reason in (
                ("./venv/bin/python", 1, "启动后 0 s 内未见进程"),
                (str(python.parent), 2, f"保活解释器不可执行：{python.parent}"),
                ("demo-ka-python", 2, "保活解释器不可执行：demo-ka-python"),
            ):
                with self.subTest(interpreter=interpreter):
                    env = dict(os.environ, KA_ENV=str(config), KA_CALLER="test", KA_START_S="0",
                               AGRI_ROOT=tmp, AGRI_KA_DIR=str(directory), AGRI_KA_SCRIPT="keep.py", AGRI_KA_PY=interpreter)
                    r = subprocess.run(["bash", str(KA), "start"], cwd=caller, env=env, timeout=5, capture_output=True, text=True)
                    self.assertEqual(r.returncode, code, r.stderr)
                    self.assertIn(f"RESTORE_FAILED {reason}；调用者 test", r.stderr)


@unittest.skipUnless(sys.platform.startswith("linux"), "ka.sh 读 /proc/<pid>/cwd、用 flock 与 setsid：只在 Linux 上跑")
class KaTest(LargeTest):
    REQUIRES = frozenset({"bash", "posix"})

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = d = Path(self.td.name).resolve()
        (d / "kad").mkdir()
        (d / "kad" / "train_keep_alive.py").write_text(KEEP)
        (d / "root").mkdir()
        (d / "ka.env").write_text(f'AGRI_ROOT="{d / "root"}"\nAGRI_KA_DIR="{d / "kad"}"\nAGRI_KA_SCRIPT="train_keep_alive.py"\nAGRI_KA_PY="{sys.executable}"\n')
        self.procs = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
        out = self.ka("running").stdout.split()     # ka.sh start 起的
        for g in out:
            try:
                os.killpg(int(g), signal.SIGKILL)
            except OSError:
                pass
        self.td.cleanup()

    def ka(self, action, *args, **env):
        return subprocess.run(["bash", str(KA), action, *map(str, args)], capture_output=True, text=True, timeout=90,
                              env=dict(os.environ, KA_ENV=str(self.d / "ka.env"), KA_CALLER="test", **env))

    def launch(self, args, cwd, child=False):
        """自己起一个保活（setsid：自成进程组），等它真起来；返回 Popen。"""
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as ready:
            with os.fdopen(write_fd, "wb"):
                env = dict(os.environ, KA_READY_FD=str(write_fd), KA_CHILD="1" if child else "")
                p = subprocess.Popen(args, cwd=cwd, start_new_session=True, env=env, pass_fds=(write_fd,))
                self.procs.append(p)
            for _ in range(2 if child else 1):
                self.assertTrue(select.select([ready], [], [], 5)[0], "等待假保活就绪超时")
                self.assertEqual(ready.read(1), b"1", "假保活就绪前已退出")
        return p

    def gone(self, pid, s=5.0):
        # ka.sh 拉起的进程并非本测试的直接子进程，pidfd 同样能报告退出（含僵尸）。
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return True
        try:
            return bool(select.select([fd], [], [], s)[0])
        finally:
            os.close(fd)

    def ways(self):
        """几种起法：(说明, 命令行, 工作目录)。都跑同一个保活脚本，只有最后一种不是它。"""
        d, py = self.d, sys.executable
        (d / "link").symlink_to(d / "kad")
        (d / "other").mkdir()
        (d / "other" / "train_keep_alive.py").write_text(KEEP)
        return [("完整路径", [py, str(d / "kad" / "train_keep_alive.py")], d, True),
                ("相对路径", [py, "train_keep_alive.py"], d / "kad", True),
                ("./", [py, "./train_keep_alive.py"], d / "kad", True),
                ("..", [py, "../kad/train_keep_alive.py"], d / "root", True),
                ("经符号链接", [py, "train_keep_alive.py"], d / "link", True),
                ("带选项", [py, "-u", "-W", "ignore", "train_keep_alive.py"], d / "kad", True),
                ("同名的别的脚本", [py, "train_keep_alive.py"], d / "other", False)]

    def test_ways_running_stop(self):
        """#102 的根因：相对路径起的保活 running 认得、stop 却一个信号都没发（退出 1）。现在几种起法都认、都停得掉，
        DataLoader 那样 fork 出来的子进程一起退；不是这个脚本的不认、不动。"""
        w = worker_module(self.d)
        ka_full = str(self.d / "kad" / "train_keep_alive.py")
        for name, args, cwd, ours in self.ways():
            with self.subTest(name):
                p = self.launch(args, cwd, child=True)
                r = self.ka("running")
                self.assertEqual((r.returncode, r.stdout.split()), (0, [str(p.pid)]) if ours else (1, []))
                # 与 worker 的 ka_owned 同一个结论（worker 照它判 ka.sh 停不停得了：#29）
                cmd = Path(f"/proc/{p.pid}/cmdline").read_bytes().decode().split("\0")[:-1]
                self.assertEqual(w.ka_owned(cmd, os.readlink(f"/proc/{p.pid}/cwd"), ka_full), ours)
                r = self.ka("stop")
                self.assertEqual(r.returncode, 0, r.stderr)
                if ours:
                    self.assertTrue(self.gone(p.pid), "保活没停掉")
                    self.assertEqual(self.ka("running").returncode, 1)
                    self.assertIn(f"STOPPED 进程组 {p.pid}；调用者 test", (self.d / "root" / "keepalive" / "events.log").read_text())
                else:
                    self.assertFalse(self.gone(p.pid, 0.5), "别的脚本被停了")
                    os.killpg(p.pid, signal.SIGKILL)
                p.wait()

    def test_mixed_group_only_matched(self):
        """同一进程组里还有别的程序（如包着保活的 shell）：只给认出来的保活进程发信号，组里别的进程不动。"""
        sh = self.launch(["bash", "-c", f'"{sys.executable}" train_keep_alive.py & sleep 30; wait'], self.d / "kad")
        r = self.ka("running")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), [str(sh.pid)])
        self.assertEqual(self.ka("stop").returncode, 0)
        self.assertEqual(self.ka("running").returncode, 1)
        self.assertFalse(self.gone(sh.pid, 0.5), "同组的 shell 被停了")

    def test_start_logs_birth_and_kill_by_name(self):
        """start：起成 0、命令行里带 train_keep_alive.py（组里有人 pkill -f train_keep_alive.py 照样匹配），RESTORED 一行带出生时钟；
        已在跑再 start 不另起。被 pkill 停掉后 running 退出 1（就是没了），stop 退出 0。"""
        r = self.ka("start")
        self.assertEqual(r.returncode, 0, r.stderr)
        g = self.ka("running").stdout.split()
        self.assertEqual(len(g), 1)
        args = Path(f"/proc/{g[0]}/cmdline").read_bytes().decode()
        self.assertIn("train_keep_alive.py", args)
        born = Path(f"/proc/{g[0]}/stat").read_text().rsplit(")", 1)[1].split()[19]
        self.assertIn(f"RESTORED 进程组 {g[0]} 出生 {born}；调用者 test", (self.d / "root" / "keepalive" / "events.log").read_text())
        # 已在跑时即使解释器配置失效，判重也应直接成功。
        with (self.d / "ka.env").open("a") as config:
            config.write('AGRI_KA_PY="missing-python-demo"\n')
        self.assertEqual(self.ka("start").returncode, 0)
        self.assertEqual(self.ka("start", "0").returncode, 0)
        self.assertEqual(self.ka("running").stdout.split(), g)
        subprocess.run(["pkill", "-f", str(self.d / "kad" / "train_keep_alive.py")])
        self.assertTrue(self.gone(int(g[0])))
        self.assertEqual(self.ka("running").returncode, 1)
        self.assertEqual(self.ka("stop").returncode, 0)

    def test_failures_to_stderr(self):
        """失败的原因写到标准错误，退出码按契约（docs/fleet.md）：拿不到锁 2；启动后没见到进程 1；不认识的动作 2。"""
        root = str(self.d / "root")
        lock = "/tmp/agri-ka-%s.lock" % subprocess.run(["bash", "-c", 'echo -n "$1" | cksum | cut -d" " -f1', "_", root],
                                                       capture_output=True, text=True).stdout.strip()
        self.addCleanup(lambda: os.path.exists(lock) and os.remove(lock))
        with open(lock, "a") as f:                  # 别的调用者正持着锁（flock(1) 与 fcntl.flock 是同一种锁）
            fcntl.flock(f, fcntl.LOCK_EX)
            for action, ev in (("stop", "STOP_FAILED"), ("start", "RESTORE_FAILED")):
                r = self.ka(action, KA_LOCK_S="1")
                self.assertEqual(r.returncode, 2)
                self.assertIn(f"{ev} 拿不到锁", r.stderr)
        (self.d / "ka.env").write_text((self.d / "ka.env").read_text().replace(f'AGRI_KA_PY="{sys.executable}"', 'AGRI_KA_PY="/bin/false"'))
        r = self.ka("start", KA_START_S="2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("RESTORE_FAILED 启动后 2 s 内未见进程", r.stderr)
        self.assertEqual(self.ka("nope").returncode, 2)
        self.assertEqual(self.ka("start", "bad").returncode, 2)
        self.assertEqual(self.ka("stop", "-1").returncode, 2)

    def test_per_gpu_start_status_stop_isolation(self):
        """#889 P0：ka.sh 支持逐卡启停、status 映射、按卡隔离 PID 文件与局部停卡不影响其余闲卡。"""
        # 一次性批量拉起 4 张卡（支持空格与逗号混合参数）
        r = self.ka("start", "0", "1,2", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.ka("status")
        self.assertEqual(st.returncode, 0)
        by_gpu = {}
        for ln in st.stdout.splitlines():
            gi, pg = ln.split()
            by_gpu[int(gi)] = int(pg)
        self.assertEqual(set(by_gpu), {0, 1, 2, 3})
        self.assertEqual(len(set(by_gpu.values())), 4)
        # 每张卡的保活进程都带各自 CUDA_VISIBLE_DEVICES 与 LABMON_KA_GPU 环境变量
        for gi, pg in by_gpu.items():
            env_raw = Path(f"/proc/{pg}/environ").read_bytes().decode(errors="replace").split("\0")
            self.assertIn(f"CUDA_VISIBLE_DEVICES={gi}", env_raw)
            self.assertIn(f"LABMON_KA_GPU={gi}", env_raw)
        # 按卡查询 running 精确返回对应进程组
        self.assertEqual(self.ka("running", "1", "3").stdout.split(), sorted([str(by_gpu[1]), str(by_gpu[3])], key=int))
        # 按卡隔离 PID 文件已写入
        root = str(self.d / "root")
        ck = subprocess.run(["bash", "-c", 'echo -n "$1" | cksum | cut -d" " -f1', "_", root],
                            capture_output=True, text=True).stdout.strip()
        pid_dir = Path(f"/tmp/agri-ka-{ck}")
        for gi, pg in by_gpu.items():
            self.assertEqual((pid_dir / f"gpu-{gi}.pid").read_text().strip().split()[0], str(pg))
        # 幂等：重复 start 0 1 不重起原进程
        self.assertEqual(self.ka("start", "0", "1").returncode, 0)
        st2 = dict(ln.split() for ln in self.ka("status").stdout.splitlines())
        self.assertEqual({int(k): int(v) for k, v in st2.items()}, by_gpu)
        # 局部停卡 0 1：卡 0/1 退出，卡 2/3 进程纹丝不动
        self.assertEqual(self.ka("stop", "0", "1").returncode, 0)
        self.assertTrue(self.gone(by_gpu[0]))
        self.assertTrue(self.gone(by_gpu[1]))
        self.assertFalse(self.gone(by_gpu[2], 0.3))
        self.assertFalse(self.gone(by_gpu[3], 0.3))
        st3 = dict(ln.split() for ln in self.ka("status").stdout.splitlines())
        self.assertEqual({int(k): int(v) for k, v in st3.items()}, {2: by_gpu[2], 3: by_gpu[3]})
        self.assertEqual(self.ka("running", "0").returncode, 1)
        self.assertEqual(self.ka("running", "2").stdout.split(), [str(by_gpu[2])])
        ev = (self.d / "root" / "keepalive" / "events.log").read_text()
        self.assertIn(f"RESTORED 进程组 {by_gpu[2]}", ev)
        self.assertIn("；卡 2；调用者 test", ev)
        pg01 = " ".join(str(x) for x in sorted([by_gpu[0], by_gpu[1]]))
        self.assertIn(f"STOPPED 进程组 {pg01}；卡 0,1；调用者 test", ev)
        # 补启卡 1：仅拉起卡 1，卡 2/3 保持原 PID
        self.assertEqual(self.ka("start", "1").returncode, 0)
        st4 = {int(k): int(v) for k, v in (ln.split() for ln in self.ka("status").stdout.splitlines())}
        self.assertEqual(set(st4), {1, 2, 3})
        self.assertEqual(st4[2], by_gpu[2])
        self.assertEqual(st4[3], by_gpu[3])
        # 无参 stop 全部停止
        self.assertEqual(self.ka("stop").returncode, 0)
        self.assertEqual(self.ka("status").returncode, 1)
        self.assertEqual(self.ka("running").returncode, 1)

    def test_unscoped_legacy_keepalive_reported_and_stopped(self):
        """未设 CUDA_VISIBLE_DEVICES 的旧保活进程在 status 记为 '*'，可被 stop 0 或无参 stop 安全停掉。"""
        p = self.launch([sys.executable, str(self.d / "kad" / "train_keep_alive.py")], self.d / "kad")
        st = self.ka("status")
        self.assertEqual(st.returncode, 0)
        self.assertEqual(st.stdout.strip(), f"* {p.pid}")
        self.assertEqual(self.ka("stop", "1").returncode, 0)       # 停卡 1 不误杀归属未限/卡 0 的旧进程
        self.assertFalse(self.gone(p.pid, 0.3))
        self.assertEqual(self.ka("stop", "0").returncode, 0)       # 停卡 0 可停掉未限卡旧保活
        self.assertTrue(self.gone(p.pid))
        self.assertEqual(self.ka("status").returncode, 1)

    def test_zombie_child_does_not_emit_star(self):
        """#1155：真实内核下同进程组出现已确认进入僵尸 Z 态的子进程时，status 仅报明确卡号绝不吐 '*'。"""
        zkeep = (
            "import os, signal, sys, time\n"
            "cpid = os.fork()\n"
            "if cpid == 0:\n"
            "    os._exit(0)\n"
            "deadline = time.monotonic() + 5.0\n"
            "while time.monotonic() < deadline:\n"
            "    try:\n"
            "        st = open(f'/proc/{cpid}/stat').read().rsplit(')', 1)[1].split()[0]\n"
            "        if st == 'Z': break\n"
            "    except OSError:\n"
            "        break\n"
            "    time.sleep(0.02)\n"
            "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
            "fd = int(os.environ['KA_READY_FD'])\n"
            "os.write(fd, b'1'); os.close(fd)\n"
            "while True: signal.pause()\n"
        )
        (self.d / "kad" / "train_keep_alive.py").write_text(zkeep)
        read_fd, write_fd = os.pipe()
        env = dict(os.environ, KA_READY_FD=str(write_fd), LABMON_KA_GPU="2", CUDA_VISIBLE_DEVICES="2")
        with os.fdopen(read_fd, "rb", buffering=0) as ready:
            with os.fdopen(write_fd, "wb"):
                p = subprocess.Popen([sys.executable, str(self.d / "kad" / "train_keep_alive.py")],
                                     cwd=self.d / "kad", start_new_session=True, env=env, pass_fds=(write_fd,))
                self.procs.append(p)
            self.assertTrue(select.select([ready], [], [], 5)[0])
            self.assertEqual(ready.read(1), b"1")
        st = self.ka("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertEqual(st.stdout.splitlines(), [f"2 {p.pid}"])
        self.assertEqual(self.ka("running", "0").returncode, 1)


if __name__ == "__main__":
    unittest.main()
