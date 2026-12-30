"""确定性多机调度模拟场景生成器与步进器（Part of #897 T4，零第三方依赖）。

仅使用 Python 标准库 random.Random(seed) 驱动：
- 2–3 台主机：同盘共享主机（domain / pool，避开 Windows 路径非法冒号，跨平台 100% 同口径）+ 独立目录主机（standalone()）；
- 1–3 条清单：共享清单与私有清单、par=1/2、合法 DAG（after= / afterany=）与故障注入（失败/缺失/成环/陈旧看板/短下线）；
- 离线零子进程、零 time.sleep、走真实 claim_try / confirm_claim / settle / dep_state / forecast / board_round / _lane_dep_alerts。
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import random
import time
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

from labmon import collect as CO
from labmon import overview as OV
from labmon import probe as PR
from labmon import state as ST
from labmon.worker import pure as WP
from tests.fixtures import Clock, touch_changed
from tests.scenario import HostHandle, QueueHandle, World
from tests.sim.invariants import InvariantViolation, assert_invariants

BASE_T0 = 1_760_000_000.0
DEFAULT_STEPS = 8
CI_FIXED_SEEDS: tuple[int, ...] = tuple(range(1, 21))


def format_repro_cmd(seed: int, steps: int = DEFAULT_STEPS) -> str:
    """生成失败时可直接复现单一种子的命令行。"""
    return f"python tests/run.py sim --seeds 1 --start {int(seed)} --steps {int(steps)}"


class _SimCase:
    """供脱离 unittest.TestCase 运行的轻量清理栈（按 LIFO 完整执行 addCleanup）。"""

    def __init__(self) -> None:
        self._cleanups: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    def addCleanup(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        self._cleanups.append((fn, args, kwargs))

    def doCleanups(self) -> None:
        while self._cleanups:
            fn, args, kwargs = self._cleanups.pop()
            try:
                fn(*args, **kwargs)
            except Exception:
                pass


@dataclasses.dataclass
class SimResult:
    """单一种子确定性模拟的汇总结果。"""

    seed: int
    steps: int
    ok: bool
    elapsed_s: float
    launched: int
    finished: int
    board_rounds: int
    alerts_seen: int
    error: str | None = None
    invariant: str | None = None
    fail_step: int | None = None
    summary: str = ""


class SimContext:
    """单一种子的确定性模拟上下文，承载 World、主机、清单、虚拟任务表与每步可观测快照。"""

    def __init__(self, seed: int, *, steps: int = DEFAULT_STEPS, case: Any | None = None) -> None:
        self.seed = int(seed)
        self.total_steps = int(steps)
        self.step = 0
        self.rng = random.Random(self.seed)
        self._owned_case = _SimCase() if case is None else None
        self._case = self._owned_case if self._owned_case is not None else case
        self.world = World(self._case, fixed_t=BASE_T0)
        self.hosts: dict[str, HostHandle] = {}
        self.shared_hosts: list[HostHandle] = []
        self.standalone_hosts: list[HostHandle] = []
        self.queues: list[QueueHandle] = []
        self.queue_specs: list[str] = []
        self.fail_jobs: set[tuple[str, str]] = set()
        self.events: list[str] = []

        self.borrower = None
        self.reclaim_at = None
        self.stale_peer = None
        self.board_sent = None
        self._next_pid = 91000
        self._live_pids: dict[int, dict[str, Any]] = {}
        self._usage_offsets: dict[str, int] = {}
        self._offline_until: dict[str, float] = {}
        self._prev_snap: dict[str, Any] | None = None
        self._stale_skip_left = 0

        self.launched_total = 0
        self.finished_total = 0
        self.board_rounds = 0
        self.alerts_seen = 0
        self.last_launched: list[dict[str, Any]] = []
        self.last_blocks: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        self.last_alerts: list[dict[str, Any]] = []
        self.last_alert_lanes: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        if self._owned_case is not None:
            self._owned_case.doCleanups()
        else:
            self.world.close()

    def _log(self, msg: str) -> None:
        self.events.append(f"step={self.step} t=+{int(self.world.now - BASE_T0)}s {msg}")
        if len(self.events) > 40:
            self.events = self.events[-40:]

    def format_summary(self) -> str:
        """构造最小复现摘要（种子、拓扑、清单、当前在跑与近期事件 + 复现命令）。"""
        host_desc = [
            f"{h.id}({'standalone' if h.is_standalone else 'shared'},gpus={h.ngpus}"
            f"{',offline' if h._offline_err else ''})"
            for h in self.hosts.values()
        ]
        run_desc = []
        for h in self.hosts.values():
            w = getattr(h, "_w", None)
            if w is None:
                continue
            for j in (w.running or {}).values():
                run_desc.append(f"{h.id}:{j.get('project')}/{j.get('name')}(att={j.get('attempt')})")
        lines = [
            f"  复现命令：{format_repro_cmd(self.seed, self.total_steps)}",
            f"  当前步：step={self.step}/{self.total_steps} now=+{int(self.world.now - BASE_T0)}s",
            f"  主机：{', '.join(host_desc)}",
            f"  清单：{' | '.join(self.queue_specs)}",
            f"  在跑：{', '.join(run_desc) if run_desc else '无'}",
            f"  故障失败目标：{sorted(self.fail_jobs)}",
            "  近期事件：",
        ]
        for ev in self.events[-10:]:
            lines.append(f"    - {ev}")
        return "\n".join(lines)

    def _install_worker_stubs(self, h: HostHandle) -> None:
        """为离线 Worker 安装零子进程启动与生命周期桩，保留真实锁/认领/收尾路径。"""
        w = h.worker
        m = h.m

        def _alive(j: dict[str, Any]) -> bool:
            return int(j.get("pid") or -1) in self._live_pids

        def _launch(r: dict[str, Any], cards: list[dict[str, Any]], _gb: Any = None, _ab: Any = None) -> Any:
            q = r["q"]
            st = q["state"]
            os.makedirs(st, exist_ok=True)
            now = m.common.time.time()
            att = None
            with contextlib.ExitStack() as stack:
                if not q.get("joint"):
                    stack.enter_context(m.queue.reg_lock())
                if q.get("shared"):
                    att, why, raced = m.queue.claim_try(q, r["name"], w.host, now, stack=stack)
                    if raced:
                        w.excl_hold.pop(r["key"], None)
                        return m.sched.SKIP
                    if why:
                        return why, False
                else:
                    with m.queue.cur_lock(q):
                        mine = {(j["name"], j.get("pid")) for j in w.lane(q["key"])}
                        if any(c[:2] not in mine for c in m.queue.read_current(st)):
                            return "已有别的主机放行 current，这次不放", False
                        try:
                            ms = set(os.listdir(st))
                        except OSError:
                            ms = set()
                        if m.queue.marked(ms, r["name"]):
                            return f"{r['name']} 刚标完，这次不放", False
                        self._next_pid += 1
                        pid = self._next_pid
                        cf = os.path.join(st, "current")
                        old_lines = [ln for ln in (m.common.read(cf, "", True) or "").splitlines() if ln.split()]
                        body = "".join(ln + "\n" for ln in old_lines) + m.queue.cur_line(r["name"], pid, now, w.host) + "\n"
                        ST.write_atomic(Path(cf), body)

                if q.get("shared"):
                    self._next_pid += 1
                    pid = self._next_pid
                    if not m.queue.confirm_claim(q, r["name"], w.host, att, pid):
                        return f"{r['name']} 认领已被隔离", False

            rcf = m.queue.rc_path(st, r["name"], att)
            if os.path.exists(rcf):
                os.remove(rcf)
            k = m.queue.run_key(q, r["name"])
            job_rec = dict(
                r,
                kind="queue",
                key=k,
                pid=pid,
                t0=now,
                q=q,
                gpus=[c["uuid"] for c in cards],
                use={},
                project=q["project"],
                stop=q.get("stop", "boundary"),
                attempt=att,
            )
            w._add_running(job_rec, new=True)
            est_min = float(r.get("est_min") or 2.0)
            dur_s = max(60.0, round(est_min * 60.0 * self.rng.uniform(0.6, 1.1)))
            rc_str = "1" if (q["project"], r["name"]) in self.fail_jobs else "0"
            self._live_pids[pid] = {
                "host": h.id,
                "q": q,
                "m": m,
                "name": r["name"],
                "project": q["project"],
                "attempt": att,
                "end_t": self.world.now + dur_s,
                "rc": rc_str,
            }
            self.launched_total += 1
            self.last_launched.append({
                "host": h.id,
                "gpus": job_rec["gpus"],
                "project": q["project"],
                "name": r["name"],
                "deps": list(r.get("deps") or ()),
                "deps_any": list(r.get("deps_any") or ()),
                "attempt": att,
            })
            self._log(f"放行 {h.id}:{q['project']}/{r['name']}(att={att},rc={rc_str},dur={int(dur_s)}s)")
            return None

        w.launch = _launch
        w.alive_job = _alive
        w._pid_reused = lambda _j: False
        w._pgrp_alive = lambda _j: False

    def build_random_scenario(self) -> None:
        """按 self.rng 生成 2–3 台主机、1–3 条清单（含共享/私有、DAG 与可选故障注入）。"""
        proj = "p1"
        self.world.project(proj, owner="alice")

        # 1) 主机拓扑：2 台同盘共享主机 + 可选 1 台独立目录跨机
        use_standalone = self.rng.random() < 0.78
        share_source = WP.DOMAIN if self.rng.random() < 0.55 else WP.POOL

        s1 = self.world.host("srv-1").shared().gpus(self.rng.choice([1, 2]), total_mb=40960.0)
        s2 = self.world.host("srv-2").shared().gpus(self.rng.choice([1, 2]), total_mb=40960.0)
        self.hosts["srv-1"] = s1
        self.hosts["srv-2"] = s2
        self.shared_hosts = [s1, s2]

        if use_standalone:
            e1 = self.world.host("ext-1").standalone().gpus(1, total_mb=24576.0)
            e1.clock_offset(120 if self.seed % 2 else -120)
            e1.m.time = Clock(fixed=self.world.now + e1._clock_skew)
            self._log(f"独立机时钟偏移 {e1._clock_skew:+g}s")
            self.hosts["ext-1"] = e1
            self.standalone_hosts = [e1]

        # 配置共享认领 sched.json（domain 需写明项目名单，pool 可写 pool_hosts）
        if share_source == WP.DOMAIN:
            sched_cfg: dict[str, Any] = {"claim": [{"pool": WP.DOMAIN, "projects": [proj]}]}
        else:
            sched_cfg = {
                "claim": [{"pool": WP.POOL, "projects": None}],
                "pool": WP.POOL,
                "pool_hosts": [h.id for h in self.shared_hosts],
            }
        for sh in self.shared_hosts:
            sh.sched(sched_cfg)
        for eh in self.standalone_hosts:
            eh.sched({})

        # 2) 清单 1：共享清单（par=1 或 2，覆盖根任务、强弱依赖与多机争抢）
        par_shared = self.rng.choice([1, 2])
        fault_modes = self.rng.sample(["fail_upstream", "missing_dep", "cycle_dep", "stale_board"], k=self.rng.randint(1, 3))
        job_seq = 0

        def _next_job() -> str:
            nonlocal job_seq
            job_seq += 1
            return f"j{job_seq}"

        def _res_hint() -> str:
            ng = self.rng.choice([0, 1])
            est = self.rng.choice([2, 3, 4])
            return f"gpus={ng} vram={8 if ng else 0} ram=2 cpus=1 est_min={est}"

        r1, r2, r3 = _next_job(), _next_job(), _next_job()
        s_lines = [
            f"{r1}|echo {r1}  # {_res_hint()}",
            f"{r2}|echo {r2}  # {_res_hint()}",
            f"{r3}|echo {r3}  # {_res_hint()} after={r1}",
        ]
        # 偶数种子：第一台先领 GPU 行，另一台只读到过期状态；下轮机主回卡。
        if self.seed % 2 == 0:
            self.borrower = s1
            s1.overrides([{"kind": "guest", "target": proj}])
            s_lines[0] = f"{r1}|echo {r1}  # gpus=1 vram=8 ram=2 cpus=1 est_min=3"
        # 约一半场景再给共享清单补一条 afterany= 或链式下游
        r4 = _next_job()
        dep_kw = "afterany" if self.rng.random() < 0.45 else "after"
        s_lines.append(f"{r4}|echo {r4}  # {_res_hint()} {dep_kw}={r2}")

        if "fail_upstream" in fault_modes:
            self.fail_jobs.add((proj, r1))
        if "missing_dep" in fault_modes and par_shared >= 2:
            rm = _next_job()
            s_lines.insert(2, f"{rm}|echo {rm}  # {_res_hint()} after=ghost_up")

        q_shared = self.world.queue(proj, "q_shared", s_lines, on=s1, pool=share_source, par=par_shared)
        self.queues.append(q_shared)
        self.queue_specs.append(f"q_shared({share_source},par={par_shared},n={len(s_lines)})")

        # 3) 清单 2：独立机跨机依赖清单（若有 ext-1）或 srv-1 私有清单
        target_h = self.standalone_hosts[0] if self.standalone_hosts else s1
        par_priv = self.rng.choice([1, 2])
        p1, p2 = _next_job(), _next_job()
        dep_cross_kw = "afterany" if self.rng.random() < 0.4 else "after"
        p_lines = [
            f"{p1}|echo {p1}  # {_res_hint()} {dep_cross_kw}={r2}",
            f"{p2}|echo {p2}  # {_res_hint()} after={p1}",
        ]
        if "missing_dep" in fault_modes and par_shared == 1:
            pm = _next_job()
            p_lines.append(f"{pm}|echo {pm}  # {_res_hint()} after=ghost_up")
        q_priv = self.world.queue(proj, "q_priv", p_lines, on=target_h, par=par_priv)
        self.queues.append(q_priv)
        self.queue_specs.append(f"q_priv({target_h.id},par={par_priv},n={len(p_lines)})")

        # 4) 可选清单 3：成环依赖清单（覆盖 cycle 检出与成环告警键不与失败混用）
        if "cycle_dep" in fault_modes:
            cyc_host = s2 if self.rng.random() < 0.5 else target_h
            ca, cb = _next_job(), _next_job()
            c_lines = [
                f"{ca}|echo {ca}  # {_res_hint()} after={cb}",
                f"{cb}|echo {cb}  # {_res_hint()} after={ca}",
            ]
            q_cyc = self.world.queue(proj, "q_cyc", c_lines, on=cyc_host, par=self.rng.choice([1, 2]))
            self.queues.append(q_cyc)
            self.queue_specs.append(f"q_cyc({cyc_host.id},n=2)")

        if "stale_board" in fault_modes and self.standalone_hosts:
            self._stale_skip_left = 1

        for h in self.hosts.values():
            self._install_worker_stubs(h)
        self._log(f"初始化场景 share={share_source} faults={fault_modes}")

    def _finish_due_virtual_jobs(self) -> None:
        """将已到达虚拟结束时刻且所在主机在线的任务写退出码并移出活跃表，交由真实 Worker.settle 收尾。"""
        now = self.world.now
        for pid, meta in list(self._live_pids.items()):
            h = self.hosts[meta["host"]]
            if h._offline_err:
                continue
            if meta["end_t"] <= now:
                rcf = Path(meta["m"].queue.rc_path(meta["q"]["state"], meta["name"], meta["attempt"]))
                ST.write_atomic(rcf, meta["rc"] + "\n")
                self._live_pids.pop(pid, None)
                self.finished_total += 1
                self._log(f"到期退出 {h.id}:{meta['project']}/{meta['name']}(rc={meta['rc']})")

    def _sync_usage_to_board(self, h: HostHandle) -> None:
        """增量同步主机 usage.jsonl 新行到看板 SQLite（模拟真实 overview.collect 拉取用量）。"""
        p = Path(h.worker.p.usage)
        if not p.exists():
            return
        raw = p.read_text(encoding="utf-8")
        prev = self._usage_offsets.get(h.id, 0)
        if len(raw) <= prev:
            return
        chunk = raw[prev:]
        self._usage_offsets[h.id] = len(raw)
        rows = []
        for ln in chunk.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
        if rows:
            self.world.usage(h, rows, sqlite=True, jsonl=False)

    def _capture_host_blocks(self, h: HostHandle, qs: list[dict[str, Any]]) -> None:
        """按本步 tick 结束时的真实 worker 状态采集每个窗口请求的 dep_block 结果，供不变量 3 核对。"""
        w, m = h.worker, h.m
        now = m.common.time.time()
        entry_map: dict[tuple[str, str], dict[str, Any]] = {}
        dd = getattr(w, "dead_deps", None) or None
        for q in qs:
            busy = [j["name"] for j in w.lane(q["key"])]
            if q.get("shared"):
                busy = list(busy) + m.queue.claimed(q, busy)
            win, reports = m.queue.next_jobs(q, busy, skip_dead=dd, return_dead=True, waiting=w.dep_waiting)
            for item in win + reports:
                req = m.queue.queue_req(q, item)
                blk = w.dep_block(req, now)
                entry_map[(q["project"], item["name"])] = {"req": req, "block": blk}
        self.last_blocks[h.id] = entry_map

    def _collect_dep_alerts(self) -> None:
        """经真实 probe.aggregate_lane_waiting + collect._lane_dep_alerts 汇总当前活跃依赖告警。"""
        lanes: list[dict[str, Any]] = []
        bad_deps_map: dict[str, dict[str, str]] = {}
        jobs_list: list[dict[str, Any]] = []
        hcfg = {h.id: h.cfg for h in self.hosts.values()}
        snap_hosts = [
            {"id": h.id, "label": h.label, "ok": not bool(h._offline_err), "worker_up": not bool(h._offline_err)}
            for h in self.hosts.values()
        ]
        # 按清单聚合各在线主机状态里的 waiting
        for idx, qh in enumerate(self.queues):
            lid = f"lane_{idx}"
            is_shared = bool(qh.q.get("shared"))
            fk = WP.path_key(WP.list_path(str(qh.root), qh.jobs))
            w_items: list[dict[str, Any]] = []
            for h in self.hosts.values():
                if h._offline_err:
                    continue
                st = h.status_dict() or {}
                for w_it in st.get("waiting") or ():
                    if WP.path_key(WP.list_path(str(w_it.get("root") or ""), str(w_it.get("queue") or ""))) == fk:
                        w_items.append(w_it)
            agg = PR.aggregate_lane_waiting(w_items, shared=is_shared)
            m = qh.host.m if qh.host is not None else self.world._default_worker_mod()
            names = list(m.queue.first_rows(m.queue.list_jobs(qh.q)).keys())
            try:
                marks = set(os.listdir(qh.state))
            except OSError:
                marks = set()
            running_n = sum(
                1 for h in self.hosts.values() if getattr(h, "_w", None) is not None
                for j in h.worker.running.values()
                if WP.path_key(WP.list_path(str((j.get("q") or {}).get("root") or ""), str((j.get("q") or {}).get("jobs") or ""))) == fk
            )
            unfinished = sum(1 for nm in names if not m.queue.marked(marks, nm))
            for nm in names:
                if f"{nm}.failed" in marks:
                    jobs_list.append({"id": nm, "status": "failed", "lane": lid})
            host_id = qh.pool if is_shared and qh.pool else (qh.host.id if qh.host is not None else "srv-1")
            ln = {
                "id": lid,
                "label": lid,
                "host": host_id,
                "root": str(qh.root),
                "queue": qh.jobs,
                "par": int(qh.q.get("par") or 1),
                "running_n": running_n,
                "unfinished": unfinished,
                "dep": agg["dep"],
                "head": agg["head"],
                "waiting": agg["wait"],
                "bad": agg["bad"],
                "cycles": agg["cycles"],
                "win_deadlock": agg["win_deadlock"],
                "active_wait": agg["active_wait"],
            }
            lanes.append(ln)
            if agg["bad_deps"]:
                bad_deps_map[lid] = agg["bad_deps"]

        snap = {"hosts": snap_hosts, "lanes": lanes, "jobs": jobs_list, "alerts": []}
        work = {"hcfg": hcfg, "bad_deps": bad_deps_map}
        CO._lane_dep_alerts({"id": "p1"}, snap, work)
        self.last_alerts = list(snap["alerts"])
        self.last_alert_lanes = {ln["id"]: ln for ln in lanes}
        self.alerts_seen += len(self.last_alerts)

    def _toggle_offline_events(self) -> None:
        """按确定性随机注入短暂主机下线与恢复（避开共享机持任务超 STALE_S 的宕机失步）。"""
        now = self.world.now
        for hid, until in list(self._offline_until.items()):
            if now >= until:
                self.hosts[hid].online()
                self._offline_until.pop(hid, None)
                self._log(f"主机恢复在线 {hid}")

        # 小概率让一台当前空闲的主机短下线（<= 120s < STALE_S）或独立机下线
        if self.step >= 2 and not self._offline_until and self.rng.random() < 0.25:
            cands = [
                h for h in self.hosts.values()
                if h is not self.borrower and not h._offline_err and (h.is_standalone or not (getattr(h, "_w", None) and h.worker.running))
            ]
            online_cnt = sum(1 for h in self.hosts.values() if not h._offline_err)
            if cands and online_cnt >= 2:
                pick = self.rng.choice(cands)
                dur = self.rng.choice([90.0, 120.0])
                pick.offline("sim brief offline")
                self._offline_until[pick.id] = now + dur
                self._log(f"主机短暂下线 {pick.id}({int(dur)}s)")

    def _tick_host(self, h: HostHandle) -> None:
        """按主机时间跑一轮；虚拟进程生存期仍以统一经过时间计。"""
        w = h.worker
        apps = ""
        if h is self.borrower and self.step == 2:
            self.reclaim_at = self.world.now
            apps = f"98001:4096:GPU-{h.id}-0"
            self._log(f"{h.id} 机主重新使用卡 0")
        env = {"LABMON_GPUS": h.gpu_env_str(), "LABMON_GPU_APPS": apps}
        if h.is_standalone:
            h.m.time.set(self.world.now + h._clock_skew)
        with mock.patch.dict(os.environ, env):
            w.peer_t = -1e9
            qs = w.registry()
            w.tick(qs, self.step == 1)
            self._capture_host_blocks(h, qs)
        self._sync_usage_to_board(h)

    def _tick_stale_peer(self, reader: HostHandle) -> None:
        """只让竞争者读到过期状态，保留真实 shared_room、todo 与在跑认领。"""
        owner = self.borrower
        path = Path(owner.worker.p.status)
        raw = path.read_text(encoding="utf-8")
        status = json.loads(raw)
        status["t"] -= WP.STALE_S + 1
        self._log(f"{reader.id} 读取过期的 {owner.id}，同时争抢首行")
        touch_changed(path, json.dumps(status))
        try:
            self._tick_host(reader)
            q = self.queues[0].q
            name = reader.m.list_jobs(q)[0][0]
            att, _, raced = reader.m.claim_try(q, name, reader.id, self.world.now)
            self.stale_peer = (reader, owner, name, att, raced)
        finally:
            touch_changed(path, raw)

    def run_step(self, step_idx: int) -> None:
        """执行单步确定性模拟事件，并在步末调用 assert_invariants(self)。"""
        self.step = step_idx
        self.last_launched = []
        self.last_blocks = {}

        # 1) 推进虚拟时钟（陈旧看板注入步跳 950s 跨过 DEPS_BOARD_STALE_S=900s，正常步 60–320s）
        do_stale_jump = (
            step_idx == 2
            and self._stale_skip_left > 0
            and bool(self.standalone_hosts)
        )
        if do_stale_jump:
            dt = 950.0
            self._stale_skip_left -= 1
            self._log("注入看板陈旧跳变 dt=950s（跳过本步 board_round）")
        elif self.borrower and step_idx == 2:
            dt = 60.0
        elif step_idx == 1:
            dt = 0.0
        else:
            dt = float(self.rng.choice([60, 120, 180, 320]))

        if dt > 0:
            self.world.advance(dt)

        # 2) 恢复或短下线主机，并结算到期虚拟任务
        self._toggle_offline_events()
        self._finish_due_virtual_jobs()

        # 3) 对所有在线主机按随机顺序执行真实 Worker.tick（共享主机交叉竞争）
        online_hosts = [h for h in self.hosts.values() if not h._offline_err]
        self.rng.shuffle(online_hosts)
        self.stale_peer = None
        if self.borrower and step_idx == 1:
            online_hosts.sort(key=lambda h: h is not self.borrower)
        for h in online_hosts:
            if self.borrower and step_idx == 1 and h is self.shared_hosts[1]:
                self._tick_stale_peer(h)
            else:
                self._tick_host(h)

        self._collect_dep_alerts()
        self.board_sent = None
        if not do_stale_jump:
            with mock.patch.dict(OV._CLOCK):
                self._prev_snap, self.board_sent = self.world.board_round(prev_snap=self._prev_snap)
            self.board_rounds += 1
        assert_invariants(self)

    def run(self) -> SimResult:
        t0 = time.monotonic()
        try:
            self.build_random_scenario()
            for idx in range(1, self.total_steps + 1):
                self.run_step(idx)
            return SimResult(
                seed=self.seed,
                steps=self.total_steps,
                ok=True,
                elapsed_s=round(time.monotonic() - t0, 4),
                launched=self.launched_total,
                finished=self.finished_total,
                board_rounds=self.board_rounds,
                alerts_seen=self.alerts_seen,
            )
        except InvariantViolation as exc:
            return SimResult(
                seed=self.seed,
                steps=self.total_steps,
                ok=False,
                elapsed_s=round(time.monotonic() - t0, 4),
                launched=self.launched_total,
                finished=self.finished_total,
                board_rounds=self.board_rounds,
                alerts_seen=self.alerts_seen,
                error=str(exc),
                invariant=exc.invariant,
                fail_step=exc.step,
                summary=exc.summary,
            )
        finally:
            self.close()


def run_seed(seed: int, *, steps: int = DEFAULT_STEPS, case: Any | None = None) -> SimResult:
    """运行单一种子确定性模拟并返回 SimResult（不抛出 InvariantViolation，交由调用方断言或汇总）。"""
    ctx = SimContext(seed, steps=steps, case=case)
    return ctx.run()


def run_seeds(
    seeds: Sequence[int],
    *,
    steps: int = DEFAULT_STEPS,
    failfast: bool = False,
) -> list[SimResult]:
    """批量运行一组确定性种子，返回逐种子 SimResult 列表。"""
    results: list[SimResult] = []
    for sd in seeds:
        res = run_seed(int(sd), steps=steps)
        results.append(res)
        if failfast and not res.ok:
            break
    return results
