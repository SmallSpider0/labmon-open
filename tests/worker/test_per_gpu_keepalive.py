"""Issue #889 PR1（P0 逐卡 GPU 保活）专项回归与多主机/性能测试。

覆盖：
- 4 卡全空逐卡保活与批量启卡（ka.sh start 0 1 2 3）；
- 4 卡 1 忙 3 闲（仅停忙卡，闲卡持续保活不误报 ka_fight，ka_lines 标卡准确）；
- 多卡 gpus=2 与 exclusive=gpu 任务放行前按选卡精准停保活并回收可控保活显存（不挡大显存放行、其余闲卡零闪断）；
- 单卡 1 卡主机统一路径与状态契约零回归；
- 借用 4 卡主机对方占卡 0 时仅停卡 0 让路且绝不碰对方进程，卡 1/2/3 照常保活；
- 逐卡 ka_stuck / ka_restarted / 热重启恢复 ka_stop_gpus & stuck.gpus & mine.by_gpu / 全保活进程组信号保护；
- 多主机 Hosts（4 卡机 + 1 卡机）共享盘状态与 room_run_snap 互通；
- 8 卡性能回归（批启仅 1 次 start、单卡启动不向其余 7 张闲卡发冗余 stop）。
"""
from __future__ import annotations

import json
import os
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

from fixtures import Hosts, load_worker, skip_on_windows, worker_env  # noqa: E402
from tests.sizes import LargeTest  # noqa: E402

# 支持逐卡 status/running/start/stop 的假 ka.sh：
# 状态保存在 $AGRI_ROOT/ka_map（每行 "<gpu> <pgid>"），调用记录在 $AGRI_ROOT/ka.calls，
# 有 $AGRI_ROOT/ka_stuck_gpus（逗号或空格分隔卡号，或 "all"）时对应卡 stop 返回 1 并写 stderr。
MULTI_KA_SH = """#!/usr/bin/env bash
. "${KA_ENV:-$(dirname "$0")/ka.env}"
MAP="$AGRI_ROOT/ka_map"
LOG="$AGRI_ROOT/ka.calls"
EV="$AGRI_ROOT/keepalive/events.log"
mkdir -p "$AGRI_ROOT/keepalive"
act=$1; shift || true
printf '%s%s\n' "$act" "${*:+ $*}" >> "$LOG"

case "$act" in
  status)
    [ -s "$MAP" ] || exit 1
    cat "$MAP"
    exit 0
    ;;
  running)
    [ -s "$MAP" ] || exit 1
    awk '{print $2}' "$MAP"
    exit 0
    ;;
  start)
    gpus=("$@")
    [ "${#gpus[@]}" -eq 0 ] && gpus=(0)
    touch "$MAP"
    for g in "${gpus[@]}"; do
      if [ -s "$AGRI_ROOT/ka_fail_start" ] && [[ " $(cat "$AGRI_ROOT/ka_fail_start") " == *" $g "* ]]; then
        fail_any=1
        continue
      fi
      if grep -Eq "^${g} " "$MAP"; then continue; fi
      pg=$((4100 + g))
      printf '%s %s\n' "$g" "$pg" >> "$MAP"
      ts=$(date -Iseconds)
      born=$(awk '{print $22}' "$LABMON_PROC/$pg/stat" 2>/dev/null || echo "$((10000 + g))")
      printf '%s RESTORED 进程组 %s 出生 %s；卡 %s；调用者 %s\n' "$ts" "$pg" "$born" "$g" "${KA_CALLER:-?}" >> "$EV"
    done
    exit "${fail_any:-0}"
    ;;
  stop)
    gpus=("$@")
    if [ -s "$AGRI_ROOT/ka_stuck_gpus" ]; then
      stuck=$(cat "$AGRI_ROOT/ka_stuck_gpus")
      if [ "$stuck" = "all" ] || [ "${#gpus[@]}" -eq 0 ]; then
        echo "ka.sh: STOP_FAILED 锁冲突" >&2
        exit 1
      fi
      for g in "${gpus[@]}"; do
        if [[ " $stuck " == *" $g "* ]]; then
          echo "ka.sh: STOP_FAILED 卡 $g 进程组仍在" >&2
          exit 1
        fi
      done
    fi
    [ -s "$MAP" ] || exit 0
    if [ "${#gpus[@]}" -eq 0 ]; then
      : > "$MAP"
    else
      tmp="$MAP.tmp"
      : > "$tmp"
      while read -r gi pg; do
        drop=0
        for g in "${gpus[@]}"; do [ "$gi" = "$g" ] && drop=1; done
        [ "$drop" -eq 0 ] && printf '%s %s\n' "$gi" "$pg" >> "$tmp"
      done < "$MAP"
      mv -f "$tmp" "$MAP"
    fi
    exit 0
    ;;
  *)
    exit 2
    ;;
esac
"""


def _write_fake_proc(proc_dir: Path, pid: int, born: int, pgid: int | None = None):
    p = proc_dir / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    pg = pgid or pid
    (p / "cmdline").write_bytes(b"/usr/bin/python3\0/x/kad/train_keep_alive.py\0")
    (p / "stat").write_text(f"{pid} (python3) S 1 {pg} {pg} " + "0 " * 15 + f"{born} 0 0\n")


@skip_on_windows("依赖 POSIX bash 与 ka.sh")
class PerGpuKeepaliveTest(LargeTest):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        self.proc = self.d / "proc"
        self.proc.mkdir()
        self.btime = int(time.time()) - 3600
        (self.proc / "stat").write_text(f"cpu 0\nbtime {self.btime}\n")
        tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        born_now = int((time.time() - self.btime) * tck)
        for g in range(8):
            _write_fake_proc(self.proc, 4100 + g, born_now + g)
        self.ka_dir = self.d / "ka_root"
        (self.ka_dir / "keepalive").mkdir(parents=True)
        (self.d / "ka_bin").mkdir()
        (self.d / "ka_bin" / "ka.env").write_text(
            f'AGRI_ROOT="{self.ka_dir}"\nAGRI_KA_DIR="/x/kad"\nAGRI_KA_SCRIPT="train_keep_alive.py"\n'
        )
        self.ka_sh = self.d / "ka.sh"
        self.ka_sh.write_text(MULTI_KA_SH, encoding="utf-8")
        self.ka_sh.chmod(0o755)
        self.env = worker_env(self.d, LABMON_PROC=str(self.proc))
        self.env.update(
            KA_BIN=str(self.d / "ka_bin"),
            KA_SH=str(self.ka_sh),
            LABMON_GPUS="GPU-0:24576:24576:0,GPU-1:24576:24576:0,GPU-2:24576:24576:0,GPU-3:24576:24576:0",
        )
        self.patch = mock.patch.dict(os.environ, self.env)
        self.patch.start()
        self.m = load_worker(self.env)
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.td.cleanup)

    def _mk_worker(self, host="h4", ncards=4, free_mb=24576.0, total_mb=24576.0):
        w = self.m.Worker(host)
        os.makedirs(w.p.dir, exist_ok=True)
        w.ka_others = lambda: []
        w.info = {
            "gpus": [{"i": i, "uuid": f"GPU-{i}", "name": "FakeGPU", "total": total_mb, "used": total_mb - free_mb, "free": free_mb, "util": 0.0}
                     for i in range(ncards)],
            "mem": {"limit": 128.0, "used": 8.0, "anon": 4.0},
            "cpu_quota": 32.0, "cpu_quota_src": "cfs", "nproc": 32, "os": "linux",
        }
        w.gp_ok = True  # 夹具直接提供本轮卡表与进程，跳过 sample。
        return w

    def _calls(self):
        p = self.ka_dir / "ka.calls"
        return [ln for ln in p.read_text().splitlines() if not ln.startswith(("status", "running"))] if p.exists() else []

    def _ka_map(self):
        p = self.ka_dir / "ka_map"
        if not p.exists():
            return {}
        return {int(ln.split()[0]): int(ln.split()[1]) for ln in p.read_text().splitlines() if ln.strip()}

    def test_start_failure_logs_last_stderr_line(self):
        """批量拉起失败只记最后一条非空原因，最多 200 字，无原因时仅记退出码。"""
        reason = "ka.sh: RESTORE_FAILED 保活脚本不存在：/demo/keep.py"
        for tail in (reason, "错" * 201, ""):
            with self.subTest(tail=tail):
                w = self._mk_worker()
                error = f"echo 前文 >&2\necho '{tail}' >&2\necho '  ' >&2\n" if tail else ""
                self.ka_sh.write_text('[ "$1" = start ] || exit 1\n' + error + 'exit 2\n')
                for _ in range(2):
                    w.ka_checked = 0.0
                    w.keepalive(set())
                expected = "拉起 GPU 保活（卡 0,1,2,3）失败（退出码 2）" + ("：" + tail[:200] if tail else "")
                log = Path(w.p.log).read_text()
                self.assertTrue(log.splitlines()[-1].endswith(expected), log)
                self.assertNotIn("前文", log)

    def test_start_does_not_wait_for_inherited_stderr(self):
        """后台进程继承标准输出和错误，脚本退出后 worker 应立即拿到结果。"""
        w = self._mk_worker()
        self.ka_sh.write_text("sleep 4 &\necho 输出\necho 失败原因 >&2\nexit 2\n")
        started = time.monotonic()
        result = w.ka("start")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "输出\n", "失败原因\n"))

    def test_four_cards_all_idle_starts_all_in_one_call_and_protects_all_pgids(self):
        """4 卡全空连空 2 轮后一次性批量拉起全部 4 张卡保活，全部保活 PGID 受信号保护。"""
        w = self._mk_worker("h4", ncards=4)
        for _ in range(2):
            w.ka_checked = 0.0
            w.keepalive(set())
        self.assertEqual(self._ka_map(), {0: 4100, 1: 4101, 2: 4102, 3: 4103})
        self.assertEqual(self._calls(), ["start 0 1 2 3"])
        self.assertEqual(set(w.ka_mine["by_gpu"].keys()), {"0", "1", "2", "3"})
        self.assertEqual(w.ka_mine_pgids(), {4100, 4101, 4102, 4103})
        # 全部 4 个保活进程组均受 send_signal 与 _pgrp_alive 保护
        for pg in (4100, 4101, 4102, 4103):
            with self.assertRaises(ValueError):
                w.send_signal({"pid": pg, "kind": "queue"}, 15)
            self.assertFalse(w._pgrp_alive({"pid": pg, "kind": "queue"}))

    def test_four_cards_one_busy_three_idle_no_kafight(self):
        """4 卡 1 忙 3 闲：仅停卡 0 保活，卡 1/2/3 继续保活且绝不误报 ka_fight，ka_lines 准确标卡。"""
        w = self._mk_worker("h4", ncards=4)
        for _ in range(2):
            w.ka_checked = 0.0
            w.keepalive(set())
        (self.ka_dir / "ka.calls").write_text("")
        # 卡 0 跑任务，卡 1/2/3 空闲
        w.running["q1"] = {"key": "q1", "kind": "queue", "name": "j0", "project": "p1", "pid": 12345, "gpus": ["GPU-0"], "ngpu": 1, "t0": time.time(), "use": {}}
        w.gpu_state([], now=time.time())
        self.assertEqual(self._ka_map(), {1: 4101, 2: 4102, 3: 4103})
        self.assertEqual(self._calls(), ["stop 0"])
        # 后续轮次卡 1/2/3 持续保活，绝不触发 ka_fight
        w.ka_checked = 0.0
        w.gpu_state([], now=time.time())
        self.assertEqual(self._ka_map(), {1: 4101, 2: 4102, 3: 4103})
        self.assertEqual(w.ka_hits, [])
        self.assertIsNone(w.fight)
        # write_status 与 ka_lines 反映 1 停 3 保
        w.gp = [{"hpid": 4100 + i, "pid": 4100 + i, "mb": 6144.0, "uuid": f"GPU-{i}", "owner": "keepalive", "ka": False, "job": None, "_j": None}
                for i in (1, 2, 3)]
        w.gprocs = [{k: v for k, v in g.items() if k != "_j"} for g in w.gp]
        w.write_status([], [], {}, self.m.POLICY, {}, time.time())
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(list(st["ka_stop_gpus"].keys()), ["0"])
        lines = self.m.ka_lines(st)
        self.assertEqual(len(lines), 1)
        self.assertIn("卡 0 有任务已停保活", lines[0])

    def test_multi_gpu_launch_reclaims_ka_and_stops_only_target_cards(self):
        """4 卡均跑保活（占 8 GiB 剩 16 GiB）：放行 20 GiB 的 gpus=2 任务与 exclusive=gpu 任务时回收保活显存并仅停目标卡。"""
        w = self._mk_worker("h4", ncards=4, free_mb=16384.0, total_mb=24576.0)
        for _ in range(2):
            w.ka_checked = 0.0
            w.keepalive(set())
        (self.ka_dir / "ka.calls").write_text("")
        w.gp = [{"hpid": 4100 + i, "pid": 4100 + i, "mb": 8192.0, "uuid": f"GPU-{i}", "owner": "keepalive", "ka": False, "job": None, "_j": None}
                for i in range(4)]
        w.gprocs = [{k: v for k, v in g.items() if k != "_j"} for g in w.gp]
        gpus = [(i, f"GPU-{i}", 16384.0) for i in range(4)]
        # 不开 reclaim_ka（write_status 口径）：每卡 free=16384，不重复加回
        S_status = w.snapshot({}, gpus, w.gp, reclaim_ka=False)
        self.assertEqual([c["free"] for c in S_status["cards"]], [16384.0] * 4)
        # 真放行开启 reclaim_ka=True：每卡加回 8192 -> 24576，且 gp 过滤掉可控保活
        S_admit = w.snapshot({}, gpus, w.gp, reclaim_ka=True)
        self.assertEqual([c["free"] for c in S_admit["cards"]], [24576.0] * 4)
        self.assertEqual(S_admit["gp"], [])
        # 选中卡 0、1 放行 2 卡大显存任务：launch 仅停卡 0、1，卡 2、3 保活纹丝不动
        req2 = {"key": "k2", "kind": "queue", "project": "p1", "name": "big2", "ngpu": 2, "allowed": None,
                "excl": None, "vram": 20.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值",
                "cpus": 2, "cpu_src": "提示值", "tag": None, "hold": False, "dur": 10.0, "q": {"key": "q"}}
        cards2, why2, _ = self.m.place(req2, S_admit, time.time())
        self.assertIsNone(why2)
        self.assertEqual([c["i"] for c in cards2], [0, 1])
        launched = []
        w.start = lambda q, r, cs: launched.append([c["i"] for c in cs]) and None
        self.assertIsNone(w.launch(req2, cards2, gpus_buf=gpus, apps_buf=list(w.gp)))
        self.assertEqual(launched, [[0, 1]])
        self.assertEqual(self._ka_map(), {2: 4102, 3: 4103})
        self.assertEqual(self._calls(), ["stop 0 1"])
        # 紧接着在剩余卡上放行 exclusive=gpu 任务：选中卡 2，仅停卡 2，卡 3 保持保活
        w.running["k2"] = {"key": "k2", "kind": "queue", "name": "big2", "project": "p1", "pid": 12346,
                           "gpus": ["GPU-0", "GPU-1"], "ngpu": 2, "t0": time.time(),
                           "est": {"vram": 20.0, "ram": 4.0, "cpus": 2}, "use": {}}
        S_ex = w.snapshot({}, gpus, w.gp, reclaim_ka=True)
        req_ex = dict(req2, key="kex", name="ex1", ngpu=1, excl="gpu", vram=12.0)
        cards_ex, why_ex, _ = self.m.place(req_ex, S_ex, time.time())
        self.assertIsNone(why_ex)
        self.assertEqual([c["i"] for c in cards_ex], [2])
        self.assertIsNone(w.launch(req_ex, cards_ex, gpus_buf=gpus, apps_buf=list(w.gp)))
        self.assertEqual(self._ka_map(), {3: 4103})
        self.assertEqual(self._calls(), ["stop 0 1", "stop 2"])

    def test_single_card_zero_regression(self):
        """单卡 1 卡主机走统一逻辑且保持无参 ka.sh start/stop 与 status.json 契约零变化。"""
        with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-0:24576:24576:0"}):
            w = self._mk_worker("h1", ncards=1)
            for _ in range(2):
                w.ka_checked = 0.0
                w.gpu_state([], now=time.time())
            self.assertEqual(self._calls(), ["start"])
            self.assertEqual(set(w.ka_mine.keys()), {"g", "born", "t"})
            w.running["j"] = {"key": "j", "kind": "queue", "name": "j0", "project": "p1", "pid": 12347, "gpus": ["GPU-0"], "ngpu": 1, "t0": time.time(), "use": {}}
            w.gpu_state([], now=time.time())
            self.assertEqual(self._calls(), ["start", "stop"])
            w.write_status([], [], {}, self.m.POLICY, {}, time.time())
            st = json.loads(Path(w.p.status).read_text())
            self.assertNotIn("ka_stop_gpus", st)
            self.assertEqual(set(st["keepalive"].keys()), {"ctl", "why", "stuck", "mine"})

    def test_guest_four_cards_owner_on_card0_yields_only_card0(self):
        """借用 4 卡主机：对方进程出现在卡 0 时仅停卡 0 保活让路、绝不碰对方进程，卡 1/2/3 照常保活。"""
        w = self._mk_worker("g4", ncards=4)
        w.ovr = [{"kind": "guest", "target": "p1", "keep": {"vram": 4, "ram": 8, "cpu": 2, "hold": True}}]
        for _ in range(2):
            w.ka_checked = 0.0
            w.keepalive(set())
        (self.ka_dir / "ka.calls").write_text("")
        # 对方在卡 0 上起了计算进程（owner='other'）
        w.gp = [
            {"hpid": 8888, "pid": 8888, "mb": 6000.0, "uuid": "GPU-0", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None},
            *[{"hpid": 4100 + i, "pid": 4100 + i, "mb": 4096.0, "uuid": f"GPU-{i}", "owner": "keepalive", "ka": False, "job": None, "_j": None}
              for i in range(4)],
        ]
        w.ka_checked = 0.0
        w.keepalive(set())
        self.assertEqual(self._ka_map(), {1: 4101, 2: 4102, 3: 4103})
        self.assertEqual(self._calls(), ["stop 0"])

    def test_per_gpu_stuck_isolation_and_restart_recovery(self):
        """仅卡 0 停保活失败进入 ka_stuck：仅卡 0 在 snapshot/sim/fit/room_run_snap/ka_lines 中按 stuck 扣减，热重启精确恢复。"""
        w = self._mk_worker("h4", ncards=4, free_mb=18000.0, total_mb=24576.0)
        for _ in range(2):
            w.ka_checked = 0.0
            w.keepalive(set())
        # 让卡 0 停保活失败，卡 1/2/3 正常
        (self.ka_dir / "ka_stuck_gpus").write_text("0\n")
        w.gp = [{"hpid": 4100 + i, "pid": 4100 + i, "mb": 6000.0, "uuid": f"GPU-{i}", "owner": "keepalive", "ka": False, "job": None, "_j": None}
                for i in range(4)]
        w.gprocs = [{k: v for k, v in g.items() if k != "_j"} for g in w.gp]
        w.keepalive({0})
        self.assertIsNone(w.ka_stuck())
        w.ka_fails[0]["t0"] -= self.m.KA_STUCK_S + 10
        w.keepalive({0})
        ks = w.ka_stuck()
        self.assertEqual(ks["gpus"], [0])
        # snapshot(reclaim_ka=True)：卡 0 计入 other=6000 不加回，卡 1/2/3 加回 6000
        S_rec = w.snapshot({}, [(i, f"GPU-{i}", 18000.0) for i in range(4)], w.gp, reclaim_ka=True)
        self.assertEqual([c["other"] for c in S_rec["cards"]], [6000.0, 0.0, 0.0, 0.0])
        self.assertEqual([c["free"] for c in S_rec["cards"]], [18000.0, 24000.0, 24000.0, 24000.0])
        self.assertEqual([g["uuid"] for g in S_rec["gp"]], ["GPU-0"])
        # sim_snapshot：仅卡 0 总上限扣 6000
        sim = self.m.sim_snapshot(S_rec, None)
        self.assertEqual([c["total"] for c in sim["cards"]], [24576.0 - 6000.0, 24576.0, 24576.0, 24576.0])
        # write_status -> fit_snapshot & ka_lines & room_run_snap 均只扣卡 0
        w.ka_stop_by[1] = time.time()
        w.shv = self.m.shared_room(sim, [], time.time(), nrun=0)
        w.write_status([], [], {}, self.m.POLICY, {}, time.time())
        st = json.loads(Path(w.p.status).read_text())
        S_fit = self.m.fit_snapshot(st)
        self.assertEqual([round(c["free"]) for c in S_fit["cards"]], [18000, 24000, 24000, 24000])
        self.assertEqual([g["uuid"] for g in S_fit["gp"]], ["GPU-0"])
        S_room = self.m.room_run_snap(st, st["t"])
        self.assertEqual([g["uuid"] for g in S_room["gp"]], ["c0"])
        lines = self.m.ka_lines(st)
        self.assertIn("卡 0 上 worker 要卡时停它没停成", lines[0])
        # 重启接管：精确恢复 ka_stop_gpus、stuck.gpus 与 mine.by_gpu
        w2 = self.m.Worker("h4")
        self.assertEqual(set(w2.ka_stop_by.keys()), {1})
        self.assertEqual(w2.ka_stuck()["gpus"], [0])
        self.assertEqual(set(w2.ka_mine["by_gpu"].keys()), {"0", "1", "2", "3"})

    def test_per_gpu_restarted_only_logs_affected_exclusive_job(self):
        """多卡 ka_restarted：卡 0 保活被外部重拉时，仅给卡 0 独占任务写队列日志，不误写卡 2 的独占任务。"""
        w = self._mk_worker("h4", ncards=4)
        w.ka_stop_by = {0: time.time() - 60, 2: time.time() - 60}
        qlogs = []
        w.qlog = lambda q, msg: qlogs.append((q["id"], msg))
        w.running["j0"] = {"key": "j0", "name": "ex0", "excl": "gpu", "gpus": ["GPU-0"], "q": {"id": "q0"}}
        w.running["j2"] = {"key": "j2", "name": "ex2", "excl": "gpu", "gpus": ["GPU-2"], "q": {"id": "q2"}}
        # 仅卡 0 上被外部拉起了保活
        (self.ka_dir / "ka_map").write_text("0 4100\n")
        w.keepalive({0, 2})
        self.assertEqual([q for q, _ in qlogs], ["q0"])
        self.assertEqual(len(w.ka_hits), 1)

    def test_multi_host_four_and_one_card_shared_home(self):
        """多主机 Hosts 场景：同一共享盘下 4 卡机与 1 卡机各自按卡保活并生成规范状态供 peer room_run_snap 消费。"""
        multi_d = self.d / "multi_hosts"
        multi_d.mkdir()
        hs = Hosts(multi_d, LABMON_PROC=str(self.proc))
        hs.m.KA_BIN = str(self.d / "ka_bin")
        hs.m.KA_SH = str(self.ka_sh)
        w4 = hs.worker("h4")
        w1 = hs.worker("h1")
        w4.ka_others = lambda: []
        w1.ka_others = lambda: []
        w4.info = {"gpus": [{"i": i, "uuid": f"GPU-h4-{i}", "name": "G", "total": 24576.0, "used": 0.0, "free": 24576.0, "util": 0.0} for i in range(4)],
                   "mem": {"limit": 128.0, "used": 8.0, "anon": 4.0}, "cpu_quota": 32.0, "cpu_quota_src": "cfs", "os": "linux"}
        w1.info = {"gpus": [{"i": 0, "uuid": "GPU-h1-0", "name": "G", "total": 24576.0, "used": 0.0, "free": 24576.0, "util": 0.0}],
                   "mem": {"limit": 64.0, "used": 4.0, "anon": 2.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs", "os": "linux"}
        w4.gp_ok = w1.gp_ok = True
        w4.ka_stop_by = {0: hs.now()}
        w4.shv = hs.m.shared_room(hs.m.sim_snapshot(w4.snapshot({}), None), [], hs.now(), nrun=0)
        w4.write_status([], [], {}, hs.m.POLICY, {}, hs.now())
        w1.ka_stop_by = {0: hs.now()}
        w1.shv = hs.m.shared_room(hs.m.sim_snapshot(w1.snapshot({}), None), [], hs.now(), nrun=0)
        w1.write_status([], [], {}, hs.m.POLICY, {}, hs.now())
        st4 = json.loads(Path(w4.p.status).read_text())
        st1 = json.loads(Path(w1.p.status).read_text())
        self.assertIn("ka_stop_gpus", st4)
        self.assertNotIn("ka_stop_gpus", st1)
        for st, count in ((st4, 4), (st1, 1)):
            snap = hs.m.room_run_snap(st, st["t"])
            self.assertFalse(snap["gpu_blocked"])
            self.assertEqual(len(snap["cards"]), count)

    def test_eight_cards_batch_perf_no_redundant_stops(self):
        """8 卡性能回归：全空批启只发 1 次 ka.sh start；放行 1 卡任务仅发 1 次 ka.sh stop，不扰动其余 7 张闲卡。"""
        gpus_env = ",".join(f"GPU-{i}:24576:24576:0" for i in range(8))
        with mock.patch.dict(os.environ, {"LABMON_GPUS": gpus_env}):
            w = self._mk_worker("h8", ncards=8)
            t0 = time.monotonic()
            for _ in range(2):
                w.ka_checked = 0.0
                w.keepalive(set())
            self.assertEqual(self._calls(), ["start 0 1 2 3 4 5 6 7"])
            self.assertEqual(len(self._ka_map()), 8)
            (self.ka_dir / "ka.calls").write_text("")
            # 放行单卡任务到卡 3：只发 1 次 stop 3，卡 0/1/2/4/5/6/7 零扰动
            self.assertIsNone(w.ka_stop_for_launch([{"i": 3, "uuid": "GPU-3"}]))
            elapsed = time.monotonic() - t0
            self.assertEqual(self._calls(), ["stop 3"])
            self.assertEqual(set(self._ka_map().keys()), {0, 1, 2, 4, 5, 6, 7})
            self.assertLess(elapsed, self.perf_limit(2.0))

    def test_gpu_procs_failure_with_and_without_known_gpus(self):
        """回归（CI 无 nvidia-smi 复现）：未采到卡（info.gpus 空）且 gpu_procs 返回 False 时沿用旧口径正常拉起；
        已知有卡（info.gpus 非空）且 gpu_procs 查询失败/超时时保守不拉起保活并记录原因。"""
        # 1) 无 GPU 环境（info.gpus 为空）且 gpu_procs 失败：照旧连续两轮拉起
        w_no_gpu = self.m.Worker("h0")
        os.makedirs(w_no_gpu.p.dir, exist_ok=True)
        w_no_gpu.ka_others = lambda: []
        with mock.patch.object(self.m.measure, "gpu_procs", return_value=([], False)):
            for _ in range(2):
                w_no_gpu.ka_checked = 0.0
                w_no_gpu.keepalive(False)
        self.assertEqual(self._calls(), ["start"])
        # 2) 有 4 卡环境且 gpu_procs 驱动超时失败：保守不拉起保活
        (self.ka_dir / "ka.calls").write_text("")
        (self.ka_dir / "ka_map").write_text("")
        w4 = self._mk_worker("h4", ncards=4)
        with mock.patch.object(self.m.measure, "gpu_procs", return_value=([], False)):
            for _ in range(2):
                w4.ka_checked = 0.0
                w4.keepalive(set())
        self.assertEqual(self._calls(), [])
        self.assertIn("查不到 GPU 进程状态", w4.ka_why or "")

    def test_launch_stop_fail_entering_stuck_refuses_stale_reclaim_no_oom(self):
        """回归（P1-2）：24 GiB 卡保活占 8 GiB（实余 16 GiB）、未限卡任务申 20 GiB；
        首次停保活失败拒绝放行；达到 ka_stuck 门槛的那一次失败同样绝不可沿用停前虚增快照放行防 OOM；
        进入 stuck 后下轮按实测 16 GiB 重评：20 GiB 拒放（或改选健康卡），10 GiB 非独占小任务安全放行。"""
        with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-0:24576:16384:0,GPU-1:24576:16384:0"}):
            w = self._mk_worker("h2", ncards=2, free_mb=16384.0, total_mb=24576.0)
            for _ in range(2):
                w.ka_checked = 0.0
                w.keepalive(set())
            (self.ka_dir / "ka_stuck_gpus").write_text("0\n")
            w.gp = [
                {"hpid": 4100, "pid": 4100, "mb": 8192.0, "uuid": "GPU-0", "owner": "keepalive", "ka": False, "job": None, "_j": None},
                {"hpid": 4101, "pid": 4101, "mb": 8192.0, "uuid": "GPU-1", "owner": "keepalive", "ka": False, "job": None, "_j": None},
            ]
            w.gprocs = [{k: v for k, v in g.items() if k != "_j"} for g in w.gp]
            gpus = [(0, "GPU-0", 16384.0), (1, "GPU-1", 16384.0)]
            req20 = {"key": "k20", "kind": "queue", "project": "p1", "name": "big20", "ngpu": 1, "allowed": None,
                     "excl": None, "vram": 20.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值",
                     "cpus": 2, "cpu_src": "提示值", "tag": None, "hold": False, "dur": 10.0, "q": {"key": "q"}}
            launched = []
            w.start = lambda q, r, cs: launched.append((r["name"], [c["i"] for c in cs])) and None
            # 1) 首次放行：快照回收卡 0 保活 8 GiB -> 24 GiB 选中卡 0，停保活失败拒绝放行
            S1 = w.snapshot({}, gpus, w.gp, reclaim_ka=True)
            cards1, why1, _ = self.m.place(req20, S1, time.time())
            self.assertIsNone(why1)
            self.assertEqual([c["i"] for c in cards1], [0])
            res1 = w.launch(req20, cards1, gpus_buf=gpus, apps_buf=list(w.gp))
            self.assertIsNotNone(res1)
            self.assertFalse(res1[1])
            self.assertEqual(launched, [])
            self.assertIsNone(w.ka_stuck())
            # 2) 拨过 KA_STUCK_S，直接再试沿用停前虚增选卡放行：本次失败恰好让卡 0 跃迁入 ka_stuck，仍必须拒绝放行防 OOM！
            w.ka_fails[0]["t0"] -= self.m.KA_STUCK_S + 10
            w._ka_tried_fail.clear()
            res2 = w.launch(req20, cards1, gpus_buf=gpus, apps_buf=list(w.gp))
            self.assertIsNotNone(res2)
            self.assertFalse(res2[1])
            self.assertEqual(launched, [])
            self.assertEqual(w.ka_stuck()["gpus"], [0])
            self._assert_stuck_card_capacity_and_retry(w, gpus, req20, launched)

    def _assert_stuck_card_capacity_and_retry(self, w, gpus, req20, launched):
        # 3) 进入 stuck 后快照按真实 16 GiB 算卡 0（ka_card_reclaimable(0) 为 False），卡 1 仍可回收 24 GiB：
        self.assertFalse(w.ka_card_reclaimable(0))
        self.assertTrue(w.ka_card_reclaimable(1))
        S2 = w.snapshot({}, gpus, w.gp, reclaim_ka=True)
        self.assertEqual([c["free"] for c in S2["cards"]], [16384.0, 24576.0])
        # 仅限卡 0 的 20 GiB 任务直接因显存不足被 place 拒绝（绝不 OOM）
        cards_only0, why_only0, _ = self.m.place(dict(req20, allowed=[0]), S2, time.time())
        self.assertIsNone(cards_only0)
        self.assertIsNotNone(why_only0)
        # 未限卡的 20 GiB 任务自动绕开 stuck 的卡 0，选健康卡 1 精准停卡 1 安全放行
        cards_alt, why_alt, _ = self.m.place(req20, S2, time.time())
        self.assertIsNone(why_alt)
        self.assertEqual([c["i"] for c in cards_alt], [1])
        self.assertIsNone(w.launch(req20, cards_alt, gpus_buf=gpus, apps_buf=list(w.gp)))
        self.assertEqual(launched, [("big20", [1])])
        # 4) 仅限卡 0 的 10 GiB 非独占小任务按实测 16 GiB 可与 stuck 保活安全共跑
        req10 = dict(req20, key="k10", name="small10", vram=10.0, allowed=[0])
        cards10, why10, _ = self.m.place(req10, S2, time.time())
        self.assertIsNone(why10)
        self.assertEqual([c["i"] for c in cards10], [0])
        self.assertIsNone(w.launch(req10, cards10, gpus_buf=gpus, apps_buf=list(w.gp)))
        self.assertEqual(launched[-1], ("small10", [0]))
        # 5) 核验 gpu_state 对 ka_fails 持续每轮重试停故障卡（推进 ka_stuck），绝不误停其余健康卡
        w2 = self._mk_worker("h2b", ncards=2, free_mb=16384.0, total_mb=24576.0)
        (self.ka_dir / "ka_map").write_text("0 4100\n1 4101\n")
        (self.ka_dir / "ka.calls").write_text("")
        w2.gp = list(w.gp)
        w2.ka_fails = {0: {"t0": time.time() - self.m.KA_STUCK_S - 5, "n": 1, "why": "err", "said": False}}
        active_req = {"key": "r0", "ngpu": 1, "excl": None, "allowed": None, "held": None, "dep": None, "stall": False, "no_hold": False}
        w2.gpu_state([active_req], now=time.time())
        self.assertEqual(w2.ka_stuck()["gpus"], [0])
        self.assertEqual(self._calls(), ["stop 0"])
        self.assertEqual(self._ka_map(), {0: 4100, 1: 4101})

    def test_partial_start_failure_still_marks_started_cards(self):
        """回归（P2-3 同模式）：worker 多卡批启部分卡成功、另一卡失败返回非零时，ka_mark 仍登记已启动卡并受信号保护。"""
        with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-0:24576:24576:0,GPU-1:24576:24576:0"}):
            w = self._mk_worker("h2", ncards=2)
            (self.ka_dir / "ka_fail_start").write_text("1\n")
            for _ in range(2):
                w.ka_checked = 0.0
                w.keepalive(set())
            self.assertEqual(self._ka_map(), {0: 4100})
            self.assertIn("0", (w.ka_mine or {}).get("by_gpu", {}))
            self.assertEqual(w.ka_mine_pgids(), {4100})
            with self.assertRaises(ValueError):
                w.send_signal({"pid": 4100, "kind": "queue"}, 15)


if __name__ == "__main__":
    unittest.main()
