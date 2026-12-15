"""Issue #1155：ka.sh 退出/僵尸子进程竞态不误判 '*' + keepalive 二道防线、热重启与日志对齐测试。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import load_worker, skip_on_windows, worker_env  # noqa: E402
from tests.sizes import LargeTest, MediumTest  # noqa: E402

KA_SH = Path(__file__).resolve().parent.parent.parent / "labmon" / "ka.sh"


def _write_proc(proc_dir: Path, pid: int, state: str = "S", pgid: int | None = None,
                ppid: int = 1, born: int = 10000, env: bytes | None = b"PATH=/usr/bin\0",
                cwd: str | None = None, comm: str = "python3"):
    p = proc_dir / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    pg = pgid or pid
    (p / "stat").write_text(f"{pid} ({comm}) {state} {ppid} {pg} {pg} " + "0 " * 15 + f"{born} 0 0\n")
    if env is not None:
        (p / "environ").write_bytes(env)
    if cwd is not None:
        (p / "cwd").symlink_to(cwd)


@skip_on_windows("依赖 POSIX bash 与 ka.sh")
class KaShZombieRaceTest(LargeTest):
    REQUIRES = frozenset({"bash", "posix"})

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name).resolve()
        self.proc = self.d / "proc"
        self.proc.mkdir()
        self.bin = self.d / "bin"
        self.bin.mkdir()
        (self.d / "kad").mkdir()
        self.full = str(self.d / "kad" / "train_keep_alive.py")
        (self.d / "root").mkdir()
        (self.d / "ka.env").write_text(
            f'AGRI_ROOT="{self.d / "root"}"\nAGRI_KA_DIR="{self.d / "kad"}"\n'
            f'AGRI_KA_SCRIPT="train_keep_alive.py"\nAGRI_KA_PY="/usr/bin/python3"\n'
        )
        self.ps_data = self.d / "ps.out"
        fake_ps = self.bin / "ps"
        fake_ps.write_text(f'#!/bin/sh\ncat "{self.ps_data}"\n', encoding="utf-8")
        fake_ps.chmod(0o755)
        self.addCleanup(self.td.cleanup)

    def _run_ka(self, *args):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ.get('PATH', '')}",
                   KA_ENV=str(self.d / "ka.env"), KA_PROC=str(self.proc), KA_CALLER="test")
        return subprocess.run(["bash", str(KA_SH), *args], capture_output=True, text=True, timeout=15, env=env)

    def test_zombie_and_gone_children_do_not_emit_star(self):
        """同进程组存在僵尸 Z、死亡 X/x、已消失、空 environ 或改组子进程时，status 仅输出明确卡号绝不吐 '*'。"""
        _write_proc(self.proc, 200, "S", pgid=200, env=b"PATH=/usr/bin\0LABMON_KA_GPU=0,2\0", comm="py (ka) 3")
        _write_proc(self.proc, 201, "Z", pgid=200, ppid=200, env=b"")
        _write_proc(self.proc, 202, "X", pgid=200, ppid=200, env=b"PATH=/usr/bin\0")
        _write_proc(self.proc, 203, "x", pgid=200, ppid=200, env=b"PATH=/usr/bin\0")
        _write_proc(self.proc, 204, "S", pgid=200, ppid=200, env=b"")
        # 205 无对应 /proc/205（ps 快照后刚退出）；206 pgid 已变（PID 复用）
        _write_proc(self.proc, 206, "S", pgid=999, ppid=1, env=b"PATH=/usr/bin\0")
        self.ps_data.write_text("\n".join(f"{pid} 200 /usr/bin/python3 {self.full}" for pid in (200, 201, 202, 203, 204, 205, 206)) + "\n")
        st = self._run_ka("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertEqual(st.stdout.splitlines(), ["0 200", "2 200"])
        self.assertEqual(self._run_ka("running", "1").returncode, 1)
        self.assertEqual(self._run_ka("running", "2").stdout.split(), ["200"])

    def test_same_pgid_directed_inheritance_preserves_unscoped_leader_and_sibling(self):
        """组长有明确卡号时子进程不污染 '*'；反之未限卡组长或同组独立未限卡兄弟绝不被子进程/兄弟吞掉 '*'。"""
        # 1) 组长 210 带卡 2，子进程 211 无卡号 -> 仅 2 210
        _write_proc(self.proc, 210, "S", pgid=210, ppid=1, env=b"PATH=/usr/bin\0LABMON_KA_GPU=2\0")
        _write_proc(self.proc, 211, "S", pgid=210, ppid=210, env=b"PATH=/usr/bin\0HOME=/tmp\0")
        self.ps_data.write_text(f"210 210 /usr/bin/python3 {self.full}\n211 210 /usr/bin/python3 {self.full}\n")
        self.assertEqual(self._run_ka("status").stdout.splitlines(), ["2 210"])
        self.assertEqual(self._run_ka("running", "0").returncode, 1)
        # 2) 组长 220 真实未限卡(*)，子进程 221 带卡 2 -> 必须保留 * 220 与 2 220
        _write_proc(self.proc, 220, "S", pgid=220, ppid=1, env=b"PATH=/usr/bin\0")
        _write_proc(self.proc, 221, "S", pgid=220, ppid=220, env=b"PATH=/usr/bin\0LABMON_KA_GPU=2\0")
        self.ps_data.write_text(f"220 220 /usr/bin/python3 {self.full}\n221 220 /usr/bin/python3 {self.full}\n")
        self.assertEqual(self._run_ka("status").stdout.splitlines(), ["* 220", "2 220"])
        # 3) 混合进程组（shell 230 下两个独立保活：231 为 *、232 为卡 2）-> 231 仍保留 *
        _write_proc(self.proc, 231, "S", pgid=230, ppid=230, env=b"PATH=/usr/bin\0")
        _write_proc(self.proc, 232, "S", pgid=230, ppid=230, env=b"PATH=/usr/bin\0LABMON_KA_GPU=2\0")
        self.ps_data.write_text(f"231 230 /usr/bin/python3 {self.full}\n232 230 /usr/bin/python3 {self.full}\n")
        self.assertEqual(self._run_ka("status").stdout.splitlines(), ["* 230", "2 230"])

    def test_alive_unscoped_keepalive_still_emits_star(self):
        """真实存活且 environ 非空、未设卡号的外部旧式保活仍准确输出 '*'。"""
        _write_proc(self.proc, 300, "S", pgid=300, env=b"PATH=/usr/bin\0USER=tester\0")
        self.ps_data.write_text(f"300 300 /usr/bin/python3 {self.full}\n")
        st = self._run_ka("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertEqual(st.stdout.splitlines(), ["* 300"])
        self.assertEqual(self._run_ka("running", "0").stdout.split(), ["300"])
        self.assertEqual(self._run_ka("running", "1").returncode, 1)

    def test_only_zombie_or_empty_env_group_and_missing_cwd_skipped(self):
        """仅有僵尸态、空/缺失 environ 或缺失 cwd 的进程时直接跳过，status 与 running 均退出 1。"""
        _write_proc(self.proc, 310, "Z", pgid=310, env=b"PATH=/usr/bin\0")
        _write_proc(self.proc, 311, "S", pgid=311, env=b"")
        _write_proc(self.proc, 312, "S", pgid=312, env=None)
        _write_proc(self.proc, 320, "S", pgid=320, env=b"PATH=/usr/bin\0", cwd=None)
        self.ps_data.write_text(
            "\n".join(f"{p} {p} /usr/bin/python3 {self.full}" for p in (310, 311, 312))
            + "\n320 320 /usr/bin/python3 train_keep_alive.py\n"
        )
        self.assertEqual(self._run_ka("status").returncode, 1)
        self.assertEqual(self._run_ka("running").returncode, 1)


class KeepaliveSecondLineAndLogTest(MediumTest):
    """无需子进程：验证 worker keepalive.py 二道防线归卡、热重启持久化、停卡复核、防虚增放行与日志对齐。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        self.proc = self.d / "proc"
        self.proc.mkdir()
        self.btime = int(time.time()) - 3600
        (self.proc / "stat").write_text(f"cpu 0\nbtime {self.btime}\n")
        _write_proc(self.proc, 4100, "S", pgid=4100, born=10000)
        _write_proc(self.proc, 4102, "S", pgid=4102, born=10002)
        _write_proc(self.proc, 5200, "S", pgid=5200, born=20000)
        self.ka_dir = self.d / "ka_root"
        (self.ka_dir / "keepalive").mkdir(parents=True)
        (self.d / "ka_bin").mkdir()
        (self.d / "ka_bin" / "ka.env").write_text(f'AGRI_ROOT="{self.ka_dir}"\n')
        self.env = worker_env(self.d, LABMON_PROC=str(self.proc))
        self.env.update(KA_BIN=str(self.d / "ka_bin"), KA_SH=str(self.d / "ka.sh"),
                        LABMON_GPUS=",".join(f"GPU-{i}:24576:24576:0" for i in range(4)))
        self.patch = mock.patch.dict(os.environ, self.env)
        self.patch.start()
        self.m = load_worker(self.env)
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.td.cleanup)

    def _mk_worker(self, status_rc=0, status_out="", running_out="", stop_rc=0, stop_clears=True):
        w = self.m.Worker("h4")
        os.makedirs(w.p.dir, exist_ok=True)
        w.ka_reg = str(self.ka_dir / "keepalive" / "reg" / "labmon-h4")
        w.ka_ev = str(self.ka_dir / "keepalive" / "events.log")
        w.ka_others = lambda: []
        w.info = {
            "gpus": [{"i": i, "uuid": f"GPU-{i}", "name": "FakeGPU", "total": 24576.0, "used": 0.0, "free": 24576.0, "util": 0.0}
                     for i in range(4)],
            "mem": {"limit": 128.0, "used": 8.0, "anon": 4.0},
            "cpu_quota": 32.0, "cpu_quota_src": "cfs", "nproc": 32, "os": "linux",
        }
        state = {"status_rc": status_rc, "status_out": status_out, "running_out": running_out,
                 "stop_rc": stop_rc, "stop_clears": stop_clears, "calls": []}

        def fake_ka(action, gpus=None):
            if action not in ("status", "running"):
                state["calls"].append((action, gpus))
            if action == "status":
                return subprocess.CompletedProcess(["ka.sh", "status"], state["status_rc"], stdout=state["status_out"], stderr="")
            if action == "running":
                rc = 0 if state["running_out"].strip() else 1
                return subprocess.CompletedProcess(["ka.sh", "running"], rc, stdout=state["running_out"], stderr="")
            if action == "stop":
                if state["stop_rc"] == 0 and state["stop_clears"]:
                    state["status_rc"], state["status_out"], state["running_out"] = 1, "", ""
                return subprocess.CompletedProcess(["ka.sh", "stop"], state["stop_rc"], stdout="", stderr="err" if state["stop_rc"] else "")
            return subprocess.CompletedProcess(["ka.sh", action], 0, stdout="", stderr="")

        w.ka = fake_ka
        return w, state

    def test_rehome_own_star_pgid_prevents_false_kafight_and_full_stop(self):
        """ka.sh status 误把本 worker 明确登记在卡 0 的自有保活吐成 '*' 时归回卡 0，不误报 ka_fight 也不全停。"""
        for status_text in ("0 4100\n* 4100\n", "* 4100\n"):
            with self.subTest(status_text=status_text):
                w, st = self._mk_worker(status_rc=0, status_out=status_text)
                w.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time()), "scoped": True}}
                w.ka_stop_by = {3: time.time() - 30}
                by = w.ka_groups_by_gpu()
                self.assertEqual(list(by.keys()), [0])
                w.keepalive({3})
                self.assertEqual(st["calls"], [])
                self.assertEqual(w.ka_hits, [])
                self.assertIsNone(w.fight)

    def test_hot_restart_preserves_scoped_and_does_not_rehome_unscoped(self):
        """P1-1：write_status -> load_prev 热重启保留 scoped 标记；未限卡登记重启后绝不被错误归到卡 0。"""
        w1, _ = self._mk_worker(status_rc=0, status_out="* 4100\n")
        w1.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time())}}  # 未标 scoped（旧未限卡登记）
        w1.write_status([], [], {}, self.m.POLICY, {}, time.time())
        w2, st2 = self._mk_worker(status_rc=0, status_out="* 4100\n")
        w2.ka_stop_by = {3: time.time() - 30}
        self.assertIn("*", w2.ka_groups_by_gpu())
        w2.keepalive({3})
        self.assertEqual(len(w2.ka_hits), 1)
        self.assertEqual(st2["calls"], [("stop", None)])
        # 明确按卡号登记（scoped=True）经 write_status -> load_prev 热重启后仍可归回卡 0
        w3, _ = self._mk_worker(status_rc=0, status_out="* 4100\n")
        w3.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time()), "scoped": True}}
        w3.write_status([], [], {}, self.m.POLICY, {}, time.time())
        w4, st4 = self._mk_worker(status_rc=0, status_out="* 4100\n")
        w4.ka_stop_by = {3: time.time() - 30}
        self.assertEqual(list(w4.ka_groups_by_gpu().keys()), [0])
        w4.keepalive({3})
        self.assertEqual(st4["calls"], [])

    def test_rehomed_non_zero_card_stop_verifies_process_gone(self):
        """P1-2：自有卡 2 由 '*' 归回后，若远端旧 ka.sh stop 2 假返回 0 但进程仍在，必须检出并转失败路径禁放行。"""
        w, st = self._mk_worker(status_rc=0, status_out="* 4102\n", stop_rc=0, stop_clears=False)
        w.ka_mine_by = {2: {"g": 4102, "born": 10002, "t": round(time.time()), "scoped": True}}
        res = w.ka_stop_for_launch([{"i": 2, "uuid": "GPU-2"}])
        self.assertIsNotNone(res)
        self.assertFalse(res[1])
        self.assertEqual(st["calls"], [("stop", [2])])
        self.assertIn(2, w.ka_fails)

    def test_ghost_keepalive_on_gpu_blocks_optimistic_launch(self):
        """P1-3：ka.sh status 未识别存活保活但 GPU 实测卡 3 仍有可控保活时，放行前必须拒用乐观快照防 OOM。"""
        w, st = self._mk_worker(status_rc=1, status_out="")
        w.gp = [{"hpid": 4103, "pid": 4103, "mb": 8192.0, "uuid": "GPU-3", "owner": "keepalive", "ka": False, "job": None, "_j": None}]
        res = w.ka_stop_for_launch([{"i": 3, "uuid": "GPU-3"}])
        self.assertIsNotNone(res)
        self.assertFalse(res[1])
        self.assertEqual(st["calls"], [])
        self.assertIn(3, w.ka_fails)
        self.assertFalse(w.ka_card_reclaimable(3))

    def test_real_external_star_triggers_kafight_full_stop_and_cleans_state(self):
        """真实外部 '*' 或 PID 复用触发 ka_fight 与无参全停，日志标全停，且全停成功清理 ka_mine_by/ka_fails 而不污染空闲卡 ka_stop_by。"""
        w, st = self._mk_worker(status_rc=0, status_out="0 4100\n* 5200\n")
        w.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time()), "scoped": True}}
        w.ka_fails = {2: {"t0": time.time() - 10, "n": 1, "why": "old", "said": False}}
        w.ka_stop_by = {3: time.time() - 30}
        w.keepalive({3})
        self.assertEqual(len(w.ka_hits), 1)
        self.assertEqual(st["calls"], [("stop", None)])
        self.assertEqual(w.ka_mine_by, {})
        self.assertEqual(w.ka_fails, {})
        self.assertEqual(set(w.ka_stop_by.keys()), {3})
        log_txt = Path(w.p.log).read_text()
        self.assertIn("停 GPU 保活（全停）", log_txt)
        self.assertNotIn("停 GPU 保活（卡 3）", log_txt)

    def test_launch_and_yield_logs_and_failure_dedup(self):
        """ka_stop_for_launch 与 yield_cards 日志与 stop_arg 对齐；全停失败同轮不重复全停、不误清 ka_fails。"""
        w, st = self._mk_worker(status_rc=0, status_out="* 5200\n")
        self.assertIsNone(w.ka_stop_for_launch([{"i": 3, "uuid": "GPU-3"}]))
        self.assertEqual(st["calls"], [("stop", None)])
        self.assertIn("放行前停 GPU 保活（全停）", Path(w.p.log).read_text())
        # 全停失败：同轮 need_set 与 idle yield_cards 共用 '*' 时只发 1 次 stop，且不误清 ka_fails
        w2, st2 = self._mk_worker(status_rc=0, status_out="* 5200\n", stop_rc=1)
        w2.gp = [{"hpid": 8888, "pid": 8888, "mb": 4000.0, "uuid": "GPU-1", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        w2.ka_checked = 0.0
        w2.keepalive({3})
        self.assertEqual(st2["calls"], [("stop", None)])
        self.assertIn(3, w2.ka_fails)
        self.assertIn("停 GPU 保活（全停）没停成", Path(w2.p.log).read_text())
        # yield_cards 独立触发无参全停：日志写“停全部保活让路”
        w3, st3 = self._mk_worker(status_rc=0, status_out="* 5200\n")
        w3.gp = [{"hpid": 8888, "pid": 8888, "mb": 4000.0, "uuid": "GPU-1", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        w3.ka_checked = 0.0
        w3.keepalive(set())
        self.assertEqual(st3["calls"], [("stop", None)])
        self.assertIn("停全部保活让路", Path(w3.p.log).read_text())

    def test_legacy_running_fallback_keeps_star_semantics(self):
        """旧版不支持 status 的 ka.sh 回退 running 时保持 '*' 语义，不因 ka_mine_by 归卡而漏停其他卡。"""
        w, st = self._mk_worker(status_rc=2, status_out="", running_out="4100\n")
        w.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time()), "scoped": True}}
        by = w.ka_groups_by_gpu()
        self.assertIn("*", by)
        self.assertIn(4100, by["*"])
        w.keepalive({3})
        self.assertEqual(st["calls"], [("stop", None)])

    def test_unscoped_history_and_mixed_group_never_promoted_to_scoped(self):
        """P2 回归：历史无 scoped 登记遇到混合进程组（* 4100 与 0 4100 并存）绝不自动升级 scoped，保住卡 3 报警与放行前全停。"""
        w, st = self._mk_worker(status_rc=0, status_out="0 4100\n* 4100\n")
        w.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time())}}
        w.ka_stop_by = {3: time.time() - 30}
        by = w.ka_groups_by_gpu()
        self.assertIn("*", by)
        self.assertIn(4100, by["*"])
        self.assertNotIn("scoped", w.ka_mine_by[0])
        w.keepalive({3})
        self.assertEqual(len(w.ka_hits), 1)
        self.assertEqual(st["calls"], [("stop", None)])
        # 尚无 GPU 采样时放行前检查同样不漏停混合进程组的 '*'
        w2, st2 = self._mk_worker(status_rc=0, status_out="0 4100\n* 4100\n")
        w2.ka_mine_by = {0: {"g": 4100, "born": 10000, "t": round(time.time())}}
        self.assertIsNone(w2.ka_stop_for_launch([{"i": 3, "uuid": "GPU-3"}]))
        self.assertEqual(st2["calls"], [("stop", None)])
        # 同模式：ka_mark 面对混合进程组（同 pg 同时在 '*' 与卡 0）亦不标 scoped=True
        w3, _ = self._mk_worker(status_rc=0, status_out="0 4100\n* 4100\n")
        w3.ka_caller = lambda *a, **kw: "labmon-worker:" + w3.host
        w3.ka_mark([0])
        self.assertIn(0, w3.ka_mine_by)
        self.assertNotIn("scoped", w3.ka_mine_by[0])


if __name__ == "__main__":
    unittest.main()
