"""链式多主机场景构造器 World（Part of #897 T3，零第三方依赖）。

用于替代各测试文件中手写的 _make_worker / _relay_board / _run_dep_check / _host_entry_from_status /
手动 LABMON_STATE 隔离等重复搭建，内部一律调用真实上游构造器（overview._host_entry、
waits.board_deps_snapshot、overview._deps_board_payload 与真实 Worker 方法）。

硬约束：
- 通过 fixtures.isolated 隔离 LABMON_STATE / LABMON_HOSTS（本模块零手动 os.environ 读写）；
- 共享 HOME 主机（.shared()）与独立数据目录主机（.standalone()）严格分开建模，每台 standalone 主机
  独占数据目录、HOME、LOCAL 与独立 worker 模块实例，绝不与共享 HOME 混用单份模块；
- 写缓存文件一律经 fixtures.touch_changed（底层 state.write_atomic），零 time.sleep。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

from labmon import caps as CP
from labmon import ephemeral as EP
from labmon import overview as OV
from labmon import projects as PJ
from labmon import state as ST
from labmon import waits as WA
from tests import fixtures as FX
from tests.worker.helpers import gpu_info, running_entry


def _pool_dir_name(pool: str) -> str:
    if pool in ("pool", "domain") or pool.startswith("pool:"):
        return pool
    return f"pool:{pool}"


def _pool_id_of(pool: str) -> str:
    return pool[5:] if pool.startswith("pool:") else pool


class _NoBashShutil:
    """离线 worker 模块内屏蔽 queue.env_of 的 bash 子进程展开，使其直接走产品代码自带的 parse_dotenv 唯一实现。"""

    def __init__(self, real: Any):
        self._real = real

    def which(self, cmd: str, *args: Any, **kwargs: Any) -> str | None:
        if cmd == "bash":
            return None
        return self._real.which(cmd, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _load_offline_worker(home_dir: Path, data_dir: Path, clock: FX.Clock, *, standalone: bool) -> Any:
    """加载离线隔离 worker 模块（唯一入口）：绑定冻结时钟、屏蔽 bash .env 子进程与 POSIX 外部命令回退。"""
    home_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    loc = data_dir / ".tmp"
    loc.mkdir(parents=True, exist_ok=True)
    mod = FX.worker_module(
        home_dir,
        LABMON_LOCAL=str(loc),
        LABMON_DATA_ROOT=str(data_dir),
        LABMON_STANDALONE="1" if standalone else "0",
    )
    mod.time = clock
    mod.queue.shutil = _NoBashShutil(shutil)
    mod.posix_fallback_ok = lambda: False
    return mod


def _fake_launch_for(worker: Any, clock: FX.Clock, launched: list[str], *, live_pid: bool = True):
    """离线确定性 Worker.launch 桩：不拉 OS 子进程，同步更新 running 与 state/current。"""
    def _launch(r: dict, cards: list[dict]) -> None:
        q = r["q"]
        os.makedirs(q["state"], exist_ok=True)
        now = clock.time()
        pid = os.getpid() if live_pid else (90000 + len(launched) + 1)
        worker.running[r["key"]] = {
            "key": r["key"], "kind": "queue", "q": q, "project": r["project"], "name": r["name"],
            "pid": pid, "t0": now, "gpus": [c["uuid"] for c in cards], "ngpu": r["ngpu"],
            "vram": r["vram"], "ram": r["ram"], "tag": r["tag"], "excl": r["excl"],
            "est_min": r["est_min"], "cpus": r["cpus"], "io": r["io"], "est": r["est"],
            "deps": list(r.get("deps") or ()), "deps_any": list(r.get("deps_any") or ()),
            "cmd": r.get("cmd") or "", "use": {}, "stop": q.get("stop", "boundary"),
        }
        cur_p = Path(q["state"], "current")
        prev = cur_p.read_text(encoding="utf-8") if cur_p.exists() else ""
        cur_p.write_text(prev + f"{r['name']} {pid} 2026-12-08 00:00:00 {worker.host}\n", encoding="utf-8")
        launched.append(r["name"])
        return None
    return _launch


class QueueHandle:
    """由 World.queue 创建的队列句柄，支持链式写入标记、状态与重写清单。"""

    def __init__(self, world: "World", q: dict, *, host: "HostHandle | None" = None, pool: str | None = None):
        self.world = world
        self.q = q
        self.host = host
        self.pool = pool
        self.root = Path(q["root"])
        self.state = Path(q["state"])
        self.logs = Path(q["logs"])
        self.jobs_path = Path(q["jobs_path"])
        self.project = q["project"]
        self.jobs = q["jobs"]

    def done(self, *names: str, mtime: float | None = None) -> "QueueHandle":
        self.state.mkdir(parents=True, exist_ok=True)
        for nm in names:
            p = self.state / f"{nm}.done"
            p.write_text("", encoding="utf-8")
            if mtime is not None:
                os.utime(p, (mtime, mtime))
        return self

    def failed(self, *names: str, text: str = "rc=1\n", mtime: float | None = None) -> "QueueHandle":
        self.state.mkdir(parents=True, exist_ok=True)
        for nm in names:
            p = self.state / f"{nm}.failed"
            p.write_text(text, encoding="utf-8")
            if mtime is not None:
                os.utime(p, (mtime, mtime))
        return self

    def clear_mark(self, name: str, suffix: str = "failed") -> "QueueHandle":
        (self.state / f"{name}.{suffix}").unlink(missing_ok=True)
        return self

    def paused(self, reason: str = "") -> "QueueHandle":
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "paused").write_text(reason, encoding="utf-8")
        return self

    def unpause(self) -> "QueueHandle":
        (self.state / "paused").unlink(missing_ok=True)
        return self

    def running(
        self,
        name: str,
        *,
        host: str | None = None,
        pid: int = 90001,
        t0: float | None = None,
        attempt: int | None = None,
        append: bool = False,
    ) -> "QueueHandle":
        self.state.mkdir(parents=True, exist_ok=True)
        hid = host or (self.host.id if self.host is not None else "h1")
        ts = self.world.now if t0 is None else float(t0)
        m = self.host.m if self.host is not None else self.world._default_worker_mod()
        line = m.cur_line(name, pid, ts, hid, attempt) if attempt is not None else f"{name} {pid} 2026-12-08 00:00:00 {hid}"
        cur = self.state / "current"
        prev = cur.read_text(encoding="utf-8") if (append and cur.exists()) else ""
        cur.write_text(prev + line + "\n", encoding="utf-8")
        return self

    def clear_current(self) -> "QueueHandle":
        (self.state / "current").unlink(missing_ok=True)
        return self

    def rewrite(self, lines: Sequence[str]) -> "QueueHandle":
        FX.touch_changed(self.jobs_path, "\n".join(lines) + "\n")
        return self


class HostHandle:
    """由 World.host 创建的主机句柄，支持链式配置共享/独立形态、硬件规格与运行态。"""

    def __init__(self, world: "World", hid: str):
        self.world = world
        self.id = hid
        self.label = hid
        self.is_standalone = False
        self.transport = "ssh"
        self.ssh: str | None = f"u@192.0.2.{len(world._hosts) + 10}"
        self.owner: str | None = None
        self.users: list[str] | None = None
        self.member_auto = False
        self.returned_at: str | None = None
        self.pool: str | None = None
        self.home_dir: Path = world.default_shared_home
        self.data_dir: Path = world.default_shared_data
        self.ngpus = 1
        self.total_mb = 24576.0
        self.free_mb: float | None = None
        self.gpu_name = "RTX 4090"
        self.mem_gb = 64.0
        self.anon_gb = 2.0
        self.cpu_cores = 8.0
        self.os_name = "linux"
        self._offline_err: str | None = None
        self._clock_skew: float | None = None
        self._custom_caps: list[str] | None = None
        self._m: Any = None
        self._w: Any = None
        self._queues: list[QueueHandle] = []

    def shared(
        self,
        *,
        pool: str | None = None,
        home: Path | str | None = None,
        data_root: Path | str | None = None,
        ssh: str | None = None,
        owner: str | None = None,
        users: list[str] | None = None,
        member_auto: bool = False,
        label: str | None = None,
        returned: str | None = None,
    ) -> "HostHandle":
        self.is_standalone = False
        self.pool = pool
        if home is not None:
            self.home_dir = Path(home)
        if data_root is not None:
            self.data_dir = Path(data_root)
        if ssh is not None:
            self.ssh = ssh
        if owner is not None:
            self.owner = owner
        if users is not None:
            self.users = list(users)
        self.member_auto = member_auto
        if label is not None:
            self.label = label
        if returned is not None:
            self.returned_at = returned
        return self

    def standalone(
        self,
        *,
        transport: str = "ssh",
        ssh: str | None = None,
        owner: str | None = None,
        users: list[str] | None = None,
        data_root: Path | str | None = None,
        home: Path | str | None = None,
        label: str | None = None,
    ) -> "HostHandle":
        """独立数据目录与独立 HOME：每台独立主机独占一份 worker_module，绝不与共享 HOME 混用。"""
        self.is_standalone = True
        self.pool = None
        self.transport = transport
        if transport == "agent":
            self.ssh = None
        elif ssh is not None:
            self.ssh = ssh
        if owner is not None:
            self.owner = owner
        if users is not None:
            self.users = list(users)
        self.data_dir = Path(data_root) if data_root is not None else (self.world.root / f"data_{self.id}")
        self.home_dir = Path(home) if home is not None else (self.world.root / f"home_{self.id}")
        if label is not None:
            self.label = label
        return self

    def gpus(
        self,
        n: int,
        *,
        total_mb: float = 81920.0,
        free_mb: float | None = None,
        name: str = "A100",
        os_name: str = "linux",
    ) -> "HostHandle":
        self.ngpus = int(n)
        self.total_mb = float(total_mb)
        self.free_mb = None if free_mb is None else float(free_mb)
        self.gpu_name = name
        self.os_name = os_name
        if self._w is not None:
            self._w.info = self.hardware_info()
        return self

    def vram(self, total_mb: float, free_mb: float | None = None) -> "HostHandle":
        self.total_mb = float(total_mb)
        self.free_mb = None if free_mb is None else float(free_mb)
        if self._w is not None:
            self._w.info = self.hardware_info()
        return self

    def cpu(self, cores: float, *, mem_gb: float = 128.0, anon_gb: float = 4.0) -> "HostHandle":
        self.cpu_cores = float(cores)
        self.mem_gb = float(mem_gb)
        self.anon_gb = float(anon_gb)
        if self._w is not None:
            self._w.info = self.hardware_info()
        return self

    def caps(self, caps_list: Sequence[str] | None) -> "HostHandle":
        self._custom_caps = None if caps_list is None else list(caps_list)
        return self

    def offline(self, err: str = "ssh timeout") -> "HostHandle":
        self._offline_err = err
        return self

    def online(self) -> "HostHandle":
        self._offline_err = None
        return self

    def clock_offset(self, sec: float | None) -> "HostHandle":
        self._clock_skew = None if sec is None else float(sec)
        return self

    def hardware_info(self) -> dict:
        return gpu_info(
            self.id, self.ngpus,
            total_mb=self.total_mb, free_mb=self.free_mb,
            mem_gb=self.mem_gb, anon_gb=self.anon_gb,
            cpu=self.cpu_cores, gpu_name=self.gpu_name, os_name=self.os_name,
        )

    def gpu_env_str(self) -> str:
        free = self.total_mb if self.free_mb is None else self.free_mb
        return ",".join(f"GPU-{self.id}-{i}:{free:g}:{self.total_mb:g}" for i in range(self.ngpus))

    @property
    def m(self) -> Any:
        if self._m is None:
            if self.is_standalone:
                self._m = _load_offline_worker(self.home_dir, self.data_dir, self.world.clock, standalone=True)
            else:
                key = self.home_dir.resolve()
                mod = self.world._shared_mods.get(key)
                if mod is None:
                    mod = _load_offline_worker(self.home_dir, self.data_dir, self.world.clock, standalone=False)
                    self.world._shared_mods[key] = mod
                self._m = mod
        return self._m

    @property
    def worker(self) -> Any:
        if self._w is None:
            w = self.m.Worker(self.id, standalone=self.is_standalone)
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = self.hardware_info()
            self._w = w
            self.world._workers_made.append(w)
        return self._w

    @property
    def worker_home(self) -> Path:
        return Path(self.m.HOME)

    @property
    def cfg(self) -> dict:
        c: dict[str, Any] = {"id": self.id, "label": self.label}
        if self.transport == "agent":
            c["transport"] = "agent"
        elif self.ssh:
            c["ssh"] = self.ssh
        if self.is_standalone:
            c["standalone"] = True
            c["data_root"] = str(self.data_dir)
            c["worker_home"] = str(self.worker_home)
        else:
            c["worker_home"] = str(self.worker_home)
        if self.owner is not None:
            c["owner"] = self.owner
        if self.users is not None:
            c["users"] = list(self.users)
        if self.member_auto:
            c["member_auto"] = True
        if self.returned_at is not None:
            c["returned"] = self.returned_at
        return c

    def sched(self, cfg: dict) -> Path:
        f = Path(self.worker.p.sched)
        return FX.touch_changed(f, json.dumps(cfg, ensure_ascii=False))

    def overrides(self, items: list[dict]) -> Path:
        f = Path(self.worker.p.overrides)
        return FX.touch_changed(f, json.dumps(items, ensure_ascii=False))

    def returned(self, hosts: Sequence[str]) -> Path:
        f = Path(self.worker.p.returned)
        return FX.touch_changed(f, json.dumps({"hosts": list(hosts)}, ensure_ascii=False))

    def put_running(
        self,
        name: str,
        project: str,
        gpus: Sequence[str] = (),
        *,
        t0: float | None = None,
        est_min: float | None = 30.0,
        vram: float = 10.0,
        ram: float = 4.0,
        cpus: int = 2,
        excl: str | None = None,
        pid: int = 99991,
        root: str | None = None,
        hold: bool = False,
    ) -> dict:
        ent = running_entry(
            name, project, list(gpus),
            t0=self.world.now if t0 is None else float(t0),
            est_min=est_min, vram=vram, ram=ram, cpus=cpus,
            excl=excl, pid=pid, root=root or str(self.data_dir), hold=hold,
        )
        self.worker.running[ent["key"]] = ent
        return ent

    def write_status(self, *, age: float = 0.0, stopped: bool = False, reread: bool = True, **fields: Any) -> Path:
        st_path = Path(self.worker.p.status)
        st = FX.fake_status(**dict({"t": self.world.now - age, "host": self.id, "info": self.hardware_info()}, **fields))
        FX.touch_changed(st_path, json.dumps(st, ensure_ascii=False))
        stop_p = st_path.parent / "stopped"
        if stopped:
            ST.write_atomic(stop_p, "")
        else:
            stop_p.unlink(missing_ok=True)
        if reread:
            for h in self.world._hosts.values():
                if h._w is not None and h.home_dir == self.home_dir and not h.is_standalone:
                    h._w.peer_t = 0
                    if isinstance(getattr(h._w, "peer_fcache", None), dict):
                        h._w.peer_fcache.clear()
        return st_path

    def status_dict(self) -> dict | None:
        p = Path(self.worker.p.status)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))


class World:
    """多主机离线测试场景构造器（冻结时钟 + 隔离状态 + 真实上游集成）。"""

    def __init__(self, case: Any, *, fixed_t: float | None = None, lan: str = "off", primary: bool | None = True):
        self.case = case
        self.root = FX.isolated(case, lan=lan, close_db=True, primary=primary, reset_overview=True, fake_gpus="")
        self.state_dir = ST.state_dir()
        self.hosts_toml = self.root / "hosts.toml"
        self.default_shared_home = self.root / "shared_home"
        self.default_shared_data = self.root / "shared_data"
        self.clock = FX.Clock(frozen=True, fixed=fixed_t).install(case)
        self._shared_mods: dict[Path, Any] = {}
        self._hosts: dict[str, HostHandle] = {}
        self._workers_made: list[Any] = []
        self._projects: dict[str, dict] = {}
        self._queues: list[QueueHandle] = []
        self._last_plans: dict[str, dict[tuple[str, str], dict]] = {}
        self.last_snap: dict | None = None
        self.last_sent: dict[str, dict | None] = {}
        self.last_board_deps: dict | None = None
        case.addCleanup(self.close)

    @property
    def now(self) -> float:
        return self.clock.time()

    def advance(self, sec: float) -> float:
        return self.clock.advance(sec)

    def set_time(self, t: float) -> float:
        return self.clock.set(t)

    def _default_worker_mod(self) -> Any:
        key = self.default_shared_home.resolve()
        mod = self._shared_mods.get(key)
        if mod is None:
            mod = _load_offline_worker(self.default_shared_home, self.default_shared_data, self.clock, standalone=False)
            self._shared_mods[key] = mod
        return mod

    def _resolve_host(self, host: str | HostHandle) -> HostHandle:
        if isinstance(host, HostHandle):
            return host
        if host not in self._hosts:
            return self.host(host)
        return self._hosts[host]

    def host(self, hid: str) -> HostHandle:
        if hid not in self._hosts:
            self._hosts[hid] = HostHandle(self, hid)
        return self._hosts[hid]

    def project(
        self,
        pid: str,
        *,
        owner: str = "alice",
        title: str | None = None,
        compute: Sequence[str] | None = None,
        register: bool = True,
    ) -> dict:
        rec = {"id": pid, "owner": owner, "lanes": []}
        self._projects[pid] = rec
        if register:
            PJ.put_config(pid, f'id = "{pid}"\ntitle = "{title or pid}"\n', {}, None, owner=owner)
            if compute is not None:
                PJ.set_compute(pid, list(compute), by="admin")
        return rec

    def queue(
        self,
        proj: str,
        qname: str,
        lines: Sequence[str],
        *,
        on: str | HostHandle | None = None,
        pool: str | None = None,
        par: int | None = None,
        jobs: str = "jobs/q.txt",
        root: Path | str | None = None,
        register: bool = True,
    ) -> QueueHandle:
        host_h = self._resolve_host(on) if on is not None else None
        if root is not None:
            qroot = Path(root)
        elif host_h is not None and host_h.is_standalone:
            qroot = host_h.data_dir / "projects" / proj / qname
        elif host_h is not None:
            qroot = host_h.data_dir / "projects" / proj / qname
        else:
            qroot = self.default_shared_data / "projects" / proj / qname

        qfile = qroot / jobs
        qfile.parent.mkdir(parents=True, exist_ok=True)
        qstate = qroot / "state"
        qlogs = qroot / "logs"
        qstate.mkdir(parents=True, exist_ok=True)
        qlogs.mkdir(parents=True, exist_ok=True)

        body_lines = list(lines)
        if par is not None and not any("par=" in ln for ln in body_lines[:2]):
            body_lines = [f"# labmon: par={int(par)}", *body_lines]
        FX.touch_changed(qfile, "\n".join(body_lines) + "\n")
        env_path = qfile.with_suffix(".env")
        env_path.write_text(f"QUEUE_STATE={qstate}\nQUEUE_LOGS={qlogs}\n", encoding="utf-8")

        m = host_h.m if host_h is not None else self._default_worker_mod()
        slug = m.qslug(str(qroot), jobs)
        q_dict = m.load_queue({"_slug": slug, "root": str(qroot), "jobs": jobs, "project": proj})
        if pool is not None:
            pid = _pool_id_of(pool)
            q_dict = dict(q_dict, shared=pid, pool=pid)

        if register:
            if pool is not None:
                home = host_h.worker_home if host_h is not None else Path(m.HOME)
                sd = home / "hosts" / _pool_dir_name(pool) / "shared"
                FX.touch_changed(sd / f"{slug}.json", json.dumps({"root": str(qroot), "jobs": jobs, "project": proj}, ensure_ascii=False))
            elif host_h is not None:
                qd = Path(host_h.worker.p.queues)
                FX.touch_changed(qd / f"{slug}.json", json.dumps({"root": str(qroot), "jobs": jobs, "project": proj}, ensure_ascii=False))

        qh = QueueHandle(self, q_dict, host=host_h, pool=pool)
        self._queues.append(qh)
        if host_h is not None:
            host_h._queues.append(qh)
        if proj not in self._projects:
            self._projects[proj] = {"id": proj, "owner": "alice", "lanes": []}
        return qh

    def usage(self, host: str | HostHandle, rows: Sequence[dict], *, sqlite: bool = True, jsonl: bool = False) -> None:
        hid = host.id if isinstance(host, HostHandle) else host
        if sqlite:
            OV._keep_usage(ST.state_dir(), hid, list(rows), self.now, {})
        if jsonl and hid in self._hosts:
            h = self._hosts[hid]
            p = Path(h.worker.p.usage)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8", newline="\n") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    def ephemeral(
        self,
        host_id: str,
        project: str,
        jobs: Sequence[dict],
        *,
        instance_id: str = "inst-1",
        accel: str = "T4",
        who: str = "alice",
        who_role: str = "admin",
        **kw: Any,
    ) -> tuple[dict, Any]:
        payload = {"host_id": host_id, "instance_id": instance_id, "project": project, "accel": accel, "jobs": list(jobs), **kw}
        return EP.push(payload, who=who, who_role=who_role, t=self.now)

    def sched(self, host: str | HostHandle, cfg: dict) -> Path:
        return self._resolve_host(host).sched(cfg)

    def _host_queues(self, h: HostHandle, queues: Sequence[dict | QueueHandle] | None) -> list[dict]:
        if queues is not None:
            return [q.q if isinstance(q, QueueHandle) else q for q in queues]
        reg = h.worker.registry()
        if reg:
            return reg
        return [qh.q for qh in h._queues]

    def sync_status(
        self,
        host: str | HostHandle,
        *,
        queues: Sequence[dict | QueueHandle] | None = None,
        plan_lanes: list[dict] | None = None,
    ) -> dict:
        """同步 worker 真实 list_state 并原子落盘 status.json（供 board_round 采集读取）。"""
        h = self._resolve_host(host)
        w, m = h.worker, h.m
        qs = self._host_queues(h, queues)
        for q in qs:
            w.qlists[q["key"]] = (None, [(n, m.hints(c)) for n, c in m.list_jobs(q)])
        w.list_state(qs)
        st = {
            "t": self.now + (h._clock_skew or 0.0),
            "caps": list(h._custom_caps) if h._custom_caps is not None else sorted(m.CAPS),
            "info": h.hardware_info(),
            "todo": w.todo,
            "plan": {"lanes": plan_lanes or []},
            "queues": [{"project": q["project"], "root": q["root"], "jobs": q["jobs"]} for q in qs],
        }
        FX.touch_changed(Path(w.p.status), json.dumps(st, ensure_ascii=False))
        return st

    def tick(
        self,
        host: str | HostHandle,
        *,
        queues: Sequence[dict | QueueHandle] | None = None,
        fake_launch: bool = True,
        first: bool = True,
    ) -> list[str]:
        """对单台主机执行真实 Worker.tick()（离线零子进程、绑定冻结时钟与主机 GPU 规格）。"""
        h = self._resolve_host(host)
        w = h.worker
        qs = self._host_queues(h, queues)
        w.peer_t = -1e9
        launched: list[str] = []
        with mock.patch.dict(os.environ, {"LABMON_GPUS": h.gpu_env_str(), "LABMON_GPU_APPS": ""}):
            if fake_launch:
                with mock.patch.object(w, "launch", _fake_launch_for(w, self.clock, launched)), \
                        mock.patch.object(w, "alive_job", lambda j: True):
                    w.tick(qs, first)
            else:
                w.tick(qs, first)
        return launched

    def snapshot(self, *, prev_entries: dict[str, dict] | None = None) -> dict:
        """经真实 fixtures.host_entry（overview._host_entry）采集当前全部主机快照。"""
        entries = []
        sd = ST.state_dir()
        for h in self._hosts.values():
            st = None if h._offline_err else h.status_dict()
            clk = int(self.now + h._clock_skew) if h._clock_skew is not None else None
            prev = (prev_entries or {}).get(h.id)
            entries.append(FX.host_entry(h.cfg, st, err=h._offline_err, prev=prev, sd=sd, now=self.now, clock=clk))
        snap = {"generated": self.now, "t": self.now, "hosts": entries}
        self.last_snap = snap
        return snap

    def board_round(
        self,
        *,
        projects: Sequence[dict] | None = None,
        prev_snap: dict | None = None,
        ephemeral_recs: list[dict] | None = None,
        deliver: bool = True,
        extra_usage: Sequence[dict] | None = None,
    ) -> tuple[dict, dict[str, dict | None]]:
        """真实看板一轮采集与下发：overview._host_entry -> waits.board_deps_snapshot -> overview._deps_board_payload -> 原子写 deps_board.json。"""
        if extra_usage:
            by_h: dict[str, list[dict]] = {}
            for r in extra_usage:
                by_h.setdefault(r["host"], []).append(r)
            for uh, urows in by_h.items():
                self.usage(uh, urows, sqlite=True, jsonl=False)
        snap = self.snapshot()
        hosts_cfg = [h.cfg for h in self._hosts.values()]
        homes = {c["id"]: CP.host_caps(c).home for c in hosts_cfg}
        ep_recs = list(ephemeral_recs) if ephemeral_recs is not None else list(EP._load_all_cached())
        projs = list(projects) if projects is not None else list(self._projects.values())
        bd = WA.board_deps_snapshot(
            snap,
            prev_snap=prev_snap,
            ephemeral_recs=ep_recs,
            t=self.now,
            since_t=self.now - OV.USAGE_KEEP_S,
            host_homes=homes,
        )
        self.last_board_deps = bd
        sent: dict[str, dict | None] = {}
        for h in self._hosts.values():
            payload = OV._deps_board_payload(h.cfg, bd, projs, self.now, snap)
            sent[h.id] = payload
            if deliver and payload is not None:
                FX.touch_changed(Path(h.worker.p.deps_board), json.dumps(payload, ensure_ascii=False))
        self.last_sent = sent
        return snap, sent

    def blocks(self, host: str | HostHandle, *, queues: Sequence[dict | QueueHandle] | None = None) -> dict[str, Any]:
        """对指定主机运行真实 dep_state + prep + forecast + dep_block，返回 {job_name: block_or_None}。"""
        h = self._resolve_host(host)
        w, m = h.worker, h.m
        qs = self._host_queues(h, queues)
        for q in qs:
            w.qlists[q["key"]] = (None, [(n, m.hints(c)) for n, c in m.list_jobs(q)])
        w.info = h.hardware_info()
        w.reload_hist()
        w.dep_state(qs, self.now)
        reqs = []
        for q in qs:
            todo = m.next_jobs(q, [])
            if todo:
                reqs.append(w.prep(m.queue_req(q, todo[0]), self.now, {}))
        w.forecast(qs, reqs, {}, self.now, w.policy())
        plan_map: dict[tuple[str, str], dict] = {}
        for ln in (w.plan or {}).get("lanes") or []:
            for j in ln.get("jobs") or []:
                plan_map[(ln["project"], j["name"])] = j
        self._last_plans[h.id] = plan_map
        return {r["name"]: w.dep_block(r, self.now) for r in reqs}

    def plan(self, host: str | HostHandle, *, queues: Sequence[dict | QueueHandle] | None = None) -> dict[tuple[str, str], dict]:
        h = self._resolve_host(host)
        if queues is not None or h.id not in self._last_plans:
            self.blocks(h, queues=queues)
        return self._last_plans.get(h.id, {})

    def alerts(self, snap: dict | None = None) -> list[dict]:
        s = snap if snap is not None else (self.last_snap or {})
        return list(s.get("alerts") or [])

    def close(self) -> None:
        self.clock.uninstall()
        me = os.getpid()
        for w in self._workers_made:
            if hasattr(os, "WNOHANG") and hasattr(os, "killpg"):
                for j in list(w.running.values()):
                    pid = j.get("pid") if j.get("kind") == "queue" else None
                    if not pid or pid == me or pid >= 90000:
                        continue
                    try:
                        if os.waitpid(pid, os.WNOHANG) == (0, 0):
                            try:
                                os.killpg(pid, signal.SIGKILL)
                            except (ProcessLookupError, PermissionError):
                                pass
                            os.waitpid(pid, 0)
                    except ChildProcessError:
                        pass
            w.running.clear()
