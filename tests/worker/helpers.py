"""labmon worker 测试共用基类（WorkerBase、UnitBase）与路径引导。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import WORKER, Hosts, gate, release, worker_env  # noqa: E402


def wait_until(condition, timeout=10.0, *, interval=0.05):
    """等真实进程或文件状态变化，成功立即返回，超时由调用处给出具体断言。"""
    deadline = time.monotonic() + timeout
    poll = threading.Event()
    while not condition():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        poll.wait(min(interval, remaining))
    return True


def wait_group_exit(w, job, timeout=10.0):
    """信号发给整组，回收组长后还要等其余成员退出，下一轮才能收尾。"""
    if not wait_until(lambda: not w._pgrp_alive(job), timeout):
        raise AssertionError(f"任务 {job['name']} 的进程组仍有存活成员")


def wait_job_done(w, q, name, timeout=20.0):
    """先回收启动任务的子进程，再读非空退出码。外层 shell 的退出码不代表任务结果。"""
    from labmon.worker.queue import rc_path, run_key

    deadline = time.monotonic() + timeout
    job = w.running[run_key(q, name)]
    child = w._procs.get(job["pid"])
    if child is not None:
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"任务 {name} 未在 {timeout} 秒内退出") from None

    path = Path(rc_path(q["state"], name, job.get("attempt")))
    rc = ""

    def ready():
        nonlocal rc
        # shell 重定向先创建空文件，必须等到读出内容。
        rc = path.read_text().strip() if path.is_file() else ""
        return bool(rc)

    if not wait_until(ready, timeout=deadline - time.monotonic()):
        raise AssertionError(f"任务 {name} 没有写回退出码")
    return rc


def gpu_info(
    hid: str = "h",
    ngpus: int = 1,
    *,
    total_mb: float = 81920.0,
    free_mb: float | None = None,
    mem_gb: float = 128.0,
    anon_gb: float = 4.0,
    cpu: float = 16.0,
    gpu_name: str = "A100",
    os_name: str = "linux",
) -> dict:
    """构造标准 worker 硬件信息字典（同 worker.measure.host_info 结构，#897 T3）。"""
    free = total_mb if free_mb is None else free_mb
    used = max(0.0, float(total_mb) - float(free))
    return {
        "os": os_name,
        "gpus": [
            {"i": i, "uuid": f"GPU-{hid}-{i}", "name": gpu_name,
             "total": float(total_mb), "used": used, "free": float(free), "util": 0.0}
            for i in range(ngpus)
        ],
        "mem": {"limit": float(mem_gb), "used": float(anon_gb), "anon": float(anon_gb), "src": "cgroup"},
        "cpu": {"quota": float(cpu), "src": "cgroup"},
        "cpu_quota": float(cpu),
        "cpu_quota_src": "cfs",
        "nproc": max(1, int(cpu)),
    }


def running_entry(
    name: str,
    project: str,
    gpus: list[str] | tuple[str, ...] = (),
    *,
    t0: float,
    est_min: float | None = 30.0,
    vram: float = 10.0,
    ram: float = 4.0,
    cpus: int = 2,
    excl: str | None = None,
    pid: int = 99991,
    root: str = "/tmp",
    jobs: str | None = None,
    stop: str = "boundary",
    hold: bool = False,
    key: str | None = None,
) -> dict:
    """构造标准 Worker.running 运行中任务条目（#897 T3）。"""
    rkey = key or f"run:{name}"
    return {
        "key": rkey,
        "kind": "queue",
        "project": project,
        "name": name,
        "pid": pid,
        "t0": t0,
        "gpus": list(gpus),
        "ngpu": len(gpus),
        "vram": vram,
        "excl": excl,
        "hold": hold,
        "est": {"vram": vram, "ram": ram, "cpus": cpus, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
        "est_min": est_min,
        "use": {},
        "q": {
            "key": f"q_{name}",
            "root": str(root),
            "jobs": jobs or f"{name}.txt",
            "state": str(root),
            "logs": str(root),
            "project": project,
            "stop": stop,
        },
    }


class WorkerBase(unittest.TestCase):
    """起真 worker 进程的公共部分：临时目录、假保活、登记队列、等条件。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = worker_env(self.d)                 # 假保活本来在跑、一张 40 GiB 空卡
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.terminate()
            p.wait()
        # 停在闸门上的任务（worker 的孙进程，worker 退出后照跑）先放走，再删目录：它们退出时收尾会往状态目录写 .rc，
        # 和删目录撞上就报 “Directory not empty”（#185 同一类，CI 上 test_exclusive_gpu_takes_free_card 撞到过）。删不掉就等它写完再删
        shutil.rmtree(self.d / "gates", ignore_errors=True)

        def cleanup():
            try:
                self.tmp.cleanup()
            except OSError:
                return False
            return True

        if not wait_until(cleanup, timeout=5):
            self.tmp.cleanup()  # 最后一次保留原始异常

    def w(self, *args):
        return subprocess.run([sys.executable, str(WORKER), *args, "--host", "t"], env=self.env,
                              capture_output=True, text=True)

    def start(self):
        p = subprocess.Popen([sys.executable, str(WORKER), "run", "--host", "t", "--replace"], env=self.env)
        self.procs.append(p)
        return p

    def queue(self, name, lines, env="", *opts):
        root = self.d / name
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("\n".join(lines) + "\n")
        (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n" + env)
        if "--project" not in opts:                                           # add 必写项目 id：缺省用目录名
            opts += ("--project", name)
        self.assertEqual(self.w("add", str(root), "jobs/q.txt", *opts).returncode, 0)
        return root

    def status(self):
        st = self.d / "home" / "hosts" / "t" / "status.json"
        try:
            return json.loads(st.read_text())
        except (OSError, ValueError):
            return {}

    def gate(self, name="go"):
        """任务命令里的闸门：停在这里直到 release(name)（fixtures.gate）。"""
        return gate(self.d, name)

    def release(self, name="go"):
        release(self.d, name)

    def usage(self):
        """本机 usage.jsonl 的各行（还没有为空）。收尾先写 .done 再写用量行：要读用量行就等它，不以 .done 为准。"""
        f = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def until(self, cond, timeout=15):
        self.assertTrue(wait_until(cond, timeout), "等待超时")
        return True

    def wait_ticks(self, count=1):
        """以 worker 写出的状态时间确认已跨过指定拍数。"""
        self.until(lambda: self.status().get("t"))
        target = self.status()["t"] + count * float(self.env["LABMON_TICK"])
        self.until(lambda: self.status().get("t", 0) >= target)


class UnitBase(unittest.TestCase):
    """不起进程、直接调 worker 函数的公共部分：临时目录下的多主机夹具（hosts，共享 HOME），worker 模块与本机 t 的 Worker（状态目录已建）。
    别的主机的状态、用量记录与清单都经 hosts 写（fixtures.Hosts）。"""

    def extra(self) -> dict:
        """worker 模块另加的环境变量（假 cgroup 等），子类按需覆盖。"""
        return {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts = Hosts(self.d, **self.extra())
        self.m = self.hosts.m
        self.w = self.hosts.worker("t")

    def tearDown(self):
        self.hosts.close()                        # tick 真放行的任务还在写状态目录时删不掉（#185）
        self.tmp.cleanup()

    def wait_exit(self, w, name):
        """等已放行任务真正退出，后续 tick 再收尾。"""
        job = next(j for j in w.running.values() if j["name"] == name)
        self.assertTrue(wait_until(lambda: job["pid"] and not w.alive_job(job), 20), f"{name} 没退出")

    def req(self, **kw):
        """一次单元申请（缺省不用卡），与 tick 一样经 new_req 拼、prep 补全（est、held、stall、since、dur、charge）；kw 覆盖字段。"""
        now = self.hosts.now()
        r = self.m.new_req("slot", kw.pop("key", "r"), kw.pop("project", "p"), kw.pop("name", "u"), id="1", pid=1, ngpu=kw.pop("ngpu", 0), t=now, **kw)
        return self.w.prep(r, now, {})

    def place(self, r, gpus=None, apps=()):
        """真放行一个请求：按此刻的快照（gpus 为 query_gpus 形状的各卡空闲，不给用 info 里的；apps 是 GPU 进程）。"""
        return self.w.place(r, self.w.snapshot({}, gpus, apps))

    def cards(self, *free, total=40000.0):
        """主机现状里的几张卡 GPU-a、GPU-b…，各空 free MB；返回 query_gpus 形状的 [(序号, UUID, 空闲)]。"""
        gs = [{"i": i, "uuid": "GPU-" + "abcd"[i], "name": "A", "total": total, "used": total - f, "free": f, "util": 0.0} for i, f in enumerate(free)]
        self.w.info = dict(self.w.info, gpus=gs)
        return [(g["i"], g["uuid"], g["free"]) for g in gs]

    def events(self, kind=None):
        f = Path(self.w.p.events)
        ev = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [e for e in ev if kind is None or e["kind"] == kind]
