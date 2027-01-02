"""E1（#690 Q6 / #721）：任务统一注入只读环境变量 $LABMON_PROJ、$LABMON_PUBLIC 和 $LABMON_SHARED 离线测试。

覆盖：
1. worker.pure.task_env / apply_task_env（POSIX / Windows 盘符与 UNC / 大小写去重 / 清空外层残留）；
2. 共享盘 worker（Worker.start）真实子进程注入与 .env 引用；
3. 独立/Agent worker（standalone=True）清空外层残留 LABMON_SHARED 且兼容 bash set -u；
4. Windows 环境（LABMON_OS=windows）Worker.start 构造 job_env 大小写规范化；
5. Worker.grant + slot_main 单元放行同步注入；
6. Colab 临时 Agent 带/不带 --drive-root 时的环境变量注入。
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from labmon import caps, config, workerctl
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.worker.helpers import wait_until

from labmon.worker import pure as P  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from labmon.worker import core as WCore  # noqa: E402
from labmon.worker import cli as WCli  # noqa: E402
from labmon.worker import osutil as WOS  # noqa: E402
from labmon.worker import queue as WQ  # noqa: E402


class _FakeSampler:
    """离线测试桩：避免在单元测试中调用 nvidia-smi 或读取真实 /proc。"""

    def gpus(self):
        return []

    def cpu_pct(self):
        return 10.0

    def cpu_count(self):
        return 4.0

    def mem(self):
        return {"used_gb": 1.0, "total_gb": 16.0}

    def storage(self, drive_root, local_paths):
        return []


@contextlib.contextmanager
def _worker_ctx(tmp: Path, *, host: str = "h1", standalone: bool = False, data_root: str | None = None, worker_home: Path | None = None):
    """全程隔离 WC.HOME / WC.DATA_ROOT / WC.LOCAL，避免 reg_lock() 等写入夹具之外。"""
    home = worker_home or tmp / "labmon_home"
    local = tmp / "local"
    home.mkdir(parents=True, exist_ok=True)
    local.mkdir(parents=True, exist_ok=True)
    dr = data_root if data_root is not None else str(tmp / "shared_root")
    with mock.patch.object(WC, "HOME", str(home)), \
         mock.patch.object(WC, "DATA_ROOT", dr), \
         mock.patch.object(WC, "LOCAL", str(local)):
        w = WCore.Worker(host, standalone=standalone)
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"nproc": 4, "gpus": [], "mem": {"limit": 16 * WC.GIB}}
        yield w, dr, str(local)


def _make_queue(tmp: Path, root: Path, *, project: str = "demo", env_text: str = "", jobs_text: str = "") -> dict:
    root.mkdir(parents=True, exist_ok=True)
    st = tmp / "q_state"
    lg = tmp / "q_logs"
    st.mkdir(parents=True, exist_ok=True)
    lg.mkdir(parents=True, exist_ok=True)
    env_file = root / "jobs.env"
    env_file.write_text(
        f"QUEUE_STATE={st}\nQUEUE_LOGS={lg}\n{env_text}",
        encoding="utf-8",
    )
    jobs_file = root / "jobs.txt"
    jobs_file.write_text(jobs_text, encoding="utf-8")
    return {
        "key": f"{root}:jobs.txt",
        "project": project,
        "root": str(root),
        "jobs": "jobs.txt",
        "jobs_path": str(jobs_file),
        "env": str(env_file),
        "state": str(st),
        "logs": str(lg),
        "stop": "term",
        "par": 1,
    }


def _wait_for_file(path: Path, timeout: float = 5.0) -> str:
    if not wait_until(lambda: path.is_file() and path.stat().st_size > 0, timeout):
        raise AssertionError(f"等待文件超时：{path}")
    return path.read_text(encoding="utf-8")


def _task_cases(tmp):
    """从真实主机配置或临时 Agent 构造启动环境、项目目录、共享根和公共根。"""
    from labmon import ephemeral, labmon_agent, storage
    from tests import fixtures

    shared, work = tmp / "shared", tmp / "work"
    hosts = storage.normalize({"storage": {"shared01": {"root": str(shared)}},
                               "hosts": [{"id": "shared01", "storage": "shared01"}]})
    for h in (hosts["hosts"][0], dict(id="shared02", shared=[str(shared)], data_root=str(shared / "sub"))):
        yield h["id"], caps.host_env(config.host_defaults(h)), shared / "AliceLab/projects/demo", str(shared), str(shared)
    for name, owner, path in (("公共独立机", None, "users/alice/projects/demo"), ("机主", "alice", "../external"),
                              ("访客", "alice", "users/bob/projects/demo")):
        h = config.host_defaults(dict(id="workstation01", standalone=True, data_root=str(work), users=["alice", "bob"],
                                      allow_outside_root=bool(owner), **({"owner": owner} if owner else {})))
        yield name, caps.host_env(h), (work / path).resolve(), "", str(work)
    h = config.host_defaults(dict(id="workstation02", standalone=True))
    yield "无工作根", caps.host_env(h), tmp / "demo", "", ""
    cfg = ephemeral._agent_host_cfg(dict(host_id="vm1", project="demo", data_root=str(tmp / "vm")))
    shared.mkdir(exist_ok=True)
    for label, drive, public in (("未挂载", "", ""), ("挂载", str(shared), ""), ("显式公共根", "", str(work)),
                                 ("单独指定公共根", str(shared), str(work))):
        with fixtures.fake_drive_mount(shared, mounted=bool(drive)), mock.patch.dict(os.environ, LABMON_PUBLIC_ROOT=public):
            ag = labmon_agent.EphemeralAgent(["https://board.invalid"], host_id="vm1", project="demo", token="demo",
                                             worker_dir=cfg["data_root"], drive_root=drive or None)
            env = ag._build_worker_env(caps.host_env(cfg))
        yield label, env, tmp / "vm/demo", drive, public or drive


class TaskEnvPureTest(SmallTest):
    def test_task_env_posix_and_empty_shared(self):
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "demo", ".")
            shared = os.path.join(td, "shared", "")
            got = P.task_env(proj, shared)
            self.assertEqual(got["LABMON_PROJ"], os.path.abspath(proj))
            self.assertEqual(got["LABMON_SHARED"], os.path.abspath(shared))
            self.assertEqual(got["LABMON_PUBLIC"], got["LABMON_SHARED"])
            got_local = P.task_env(proj, None)
            self.assertEqual(got_local["LABMON_PROJ"], os.path.abspath(proj))
            self.assertEqual(got_local["LABMON_SHARED"], "")
            self.assertEqual(P.task_env(proj, "   ")["LABMON_SHARED"], "")

    def test_task_env_windows_drive_and_unc_on_any_os(self):
        got = P.task_env(r"d:\labmon\projects\demo", r"\\filesrv\lab\shared")
        self.assertEqual(got["LABMON_PUBLIC"], got["LABMON_SHARED"])
        if os.name == "nt":
            self.assertTrue(got["LABMON_PROJ"].lower().endswith(r"\labmon\projects\demo"))
        else:
            self.assertEqual(got["LABMON_PROJ"], "D:/labmon/projects/demo")
            self.assertEqual(got["LABMON_SHARED"], "//filesrv/lab/shared")

    def test_apply_task_env_overwrites_stale_and_dedupes_case_insensitive(self):
        env = {
            "labmon_shared": "/stale/shared",
            "labmon_public": "/stale/public",
            "Labmon_Proj": "/stale/proj",
            "PATH": "/usr/bin",
        }
        P.apply_task_env(env, "/work/proj", None, case_insensitive=True)
        self.assertEqual(env["LABMON_PROJ"], os.path.abspath("/work/proj"))
        self.assertEqual(env["LABMON_SHARED"], "")
        self.assertNotIn("labmon_shared", env)
        self.assertNotIn("Labmon_Proj", env)
        self.assertNotIn("labmon_public", env)
        self.assertEqual(env["LABMON_PUBLIC"], "")
        self.assertEqual(env["PATH"], "/usr/bin")


class JobNofileTest(SmallTest):
    def test_soft_limit_and_existing_callback(self):
        for soft, hard, expected in (
            (1024, 1048576, 65536), (1024, 4096, 4096), (1024, -1, 65536),
            (131072, 1048576, None), (-1, -1, None), (1024, 1024, None),
        ):
            r = mock.Mock(RLIM_INFINITY=-1)
            r.getrlimit.return_value = soft, hard
            before = mock.Mock()
            with self.subTest(soft=soft, hard=hard), mock.patch.dict(sys.modules, resource=r):
                callback = WOS.job_nofile(before)
                r.setrlimit.assert_not_called()
                callback()
                before.assert_called_once_with()
                if expected is None:
                    r.setrlimit.assert_not_called()
                else:
                    r.setrlimit.assert_called_once_with(r.RLIMIT_NOFILE, (expected, hard))

    def test_unavailable_or_denied(self):
        with mock.patch.dict(sys.modules, resource=None):
            self.assertIsNone(WOS.job_nofile())
        for method in ("getrlimit", "setrlimit"):
            for error in (ValueError, OSError):
                r = mock.Mock(RLIM_INFINITY=-1)
                r.getrlimit.return_value = 1024, 4096
                getattr(r, method).side_effect = error
                before = mock.Mock()
                with self.subTest(method=method, error=error), mock.patch.dict(sys.modules, resource=r):
                    WOS.job_nofile(before)()
                    before.assert_called_once_with()
                    getattr(r, method).assert_called_once()


class JobNofileProcessTest(LargeTest):
    @unittest.skipUnless(os.name == "posix", "仅 POSIX 支持作业文件描述符上限")
    def test_job_inherits_limit_without_changing_worker(self):
        try:
            import resource
        except ImportError:
            self.skipTest("缺少 resource")
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if hard != resource.RLIM_INFINITY and hard <= 1024:
            self.skipTest("硬上限不足")
        # 在隔离的父进程中模拟低上限，测试进程自身的限制不变。
        code = """
import resource as r, subprocess, sys
from labmon.worker import osutil
key = r.RLIMIT_NOFILE
hard = r.getrlimit(key)[1]
r.setrlimit(key, (1024, hard))
cmd = [sys.executable, "-c", "import resource as r; print(*r.getrlimit(r.RLIMIT_NOFILE))"]
subprocess.run(cmd, check=True, **osutil.job_popen_kwargs())
print(*r.getrlimit(key))
"""
        output = subprocess.check_output([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                                         text=True, timeout=15)
        expected = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
        self.assertEqual(output.splitlines(), [f"{expected} {hard}", f"1024 {hard}"])


class WorkerTaskEnvTest(LargeTest):
    @unittest.skipUnless(os.name == "posix", "需要 POSIX bash 执行队列命令")
    def test_shared_worker_start_injects_proj_and_shared_for_job_and_dotenv(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            outer_home = tmp / "outer_home"
            outer_home.mkdir()
            shared_root = tmp / "data/shared"
            work = shared_root / "sub"
            work.mkdir(parents=True)
            home = shared_root / "labmon"
            hosts = tmp / "hosts.toml"
            hosts.write_text(f'[[hosts]]\nid = "demo"\nshared = ["{shared_root}"]\n'
                             f'data_root = "{work}"\nworker_home = "{home}"\n')
            with mock.patch.dict(os.environ, LABMON_HOSTS=str(hosts)), \
                 mock.patch.object(workerctl, "committed", return_value="说明"):
                rc, out = workerctl.project_init("demo", "demo")
                h = workerctl.host_conf("demo")
                env = caps.host_env(h)
            self.assertEqual(rc, 0, out)
            self.assertIn(f"共用资源位于 {shared_root}/{{envs,datasets,weights}}", out)
            for directory in workerctl.PUBLIC_RES_DIRS:
                self.assertTrue((shared_root / directory).is_dir())
                self.assertFalse((work / directory).exists())
            proj_root = work / "projects/demo"
            self.assertTrue(proj_root.is_dir())
            self.assertTrue((work / "archive").is_dir())
            self.assertEqual((work / "README.md").read_text(), "说明")
            (shared_root / "weights/demo").touch()
            out_json = tmp / "out.json"
            q = _make_queue(
                tmp,
                proj_root,
                env_text='FROM_DOTENV_PROJ="$LABMON_PROJ"\nFROM_DOTENV_SHARED="$LABMON_SHARED"\nW="$LABMON_SHARED/weights/demo"\n',
                jobs_text="j_shared | echo ok\n",
            )
            py = sys.executable
            cmd = (
                f'set -u; {py} -c '
                f'"import json, os; open({str(out_json)!r}, \'w\').write(json.dumps('
                f'{{k: os.environ.get(k) for k in (\'LABMON_PROJ\', \'LABMON_SHARED\', '
                f'\'FROM_DOTENV_PROJ\', \'FROM_DOTENV_SHARED\')}}))"'
            )
            job = {"name": "j_shared", "cmd": cmd, "ngpu": 0, "est": {"ram": 0, "vram": 0, "cpus": 1}}
            with mock.patch.object(WC, "HOME", str(outer_home)):
                with mock.patch.dict(os.environ, env), \
                     _worker_ctx(tmp, host=h["id"], data_root=env["LABMON_DATA_ROOT"], worker_home=Path(h["worker_home"])) as (w, _dr, _local):
                    self.assertEqual(WQ.env_of(q)["W"], str(shared_root / "weights/demo"))
                    req = dict(job, kind="queue", q=q, needs=["$W", "$LABMON_SHARED/weights/demo"])
                    self.assertIsNone(w.missing(req))
                    self.assertIsNone(w.start(q, job, []))
                    data = json.loads(_wait_for_file(out_json))
            self.assertEqual(list(outer_home.iterdir()), [], "HOME 隔离补丁须覆盖整个启动与收尾流程")
            self.assertEqual(data["LABMON_PROJ"], os.path.abspath(str(proj_root)))
            self.assertEqual(data["LABMON_SHARED"], os.path.abspath(str(shared_root)))
            self.assertEqual(data["FROM_DOTENV_PROJ"], os.path.abspath(str(proj_root)))
            self.assertEqual(data["FROM_DOTENV_SHARED"], os.path.abspath(str(shared_root)))

    @unittest.skipUnless(os.name == "posix", "需要 POSIX bash 执行队列命令")
    def test_standalone_worker_start_clears_stale_shared_and_set_u_safe(self):
        with tempfile.TemporaryDirectory() as td:
            for i, (label, env, proj, shared, public) in enumerate(_task_cases(Path(td))):
                with self.subTest(label=label), mock.patch.dict(os.environ, env, LABMON_PUBLIC="/stale", LABMON_SHARED="/stale"):
                    tmp = Path(td) / str(i)
                    q = _make_queue(tmp, proj, jobs_text="demo | echo ok\n", env_text=(
                        'D="$LABMON_PUBLIC/datasets/x"\nS="$LABMON_SHARED"\nLABMON_PUBLIC=/other\nLABMON_SHARED=/other\n'))
                    out = tmp / "result"
                    cmd = f'set -u; printf "%s\\n" "$LABMON_PUBLIC" "$LABMON_SHARED" "$D" "$S" "$LABMON_PROJ" > "{out}"'
                    job = dict(name="demo", cmd=cmd, ngpu=0, est={"ram": 0, "vram": 0, "cpus": 1})
                    with _worker_ctx(tmp, standalone=env.get("LABMON_STANDALONE") == "1", data_root=env["LABMON_DATA_ROOT"]) as (w, _, _):
                        values = w.qenv(q)
                        self.assertEqual((values["LABMON_SHARED"], values["LABMON_PUBLIC"]), (shared, public))
                        if public:
                            dep = Path(public) / "datasets/x"
                            dep.parent.mkdir(parents=True, exist_ok=True)
                            dep.touch()
                            req = WQ.queue_req(q, WQ.job_of("demo", "true # needs=$LABMON_PUBLIC/datasets/x,$D"))
                            self.assertIsNone(w.missing(req))
                            for need in WQ.check_needs(req, values):
                                self.assertEqual(need["pat"], str(dep))
                                self.assertEqual(WQ.local_need(need["pat"], WQ.need_mounts(w.shared_mounts())), w.local_home())
                        self.assertIsNone(w.start(q, job, []))
                        self.assertEqual(_wait_for_file(out).splitlines(), [public, shared, public + "/datasets/x", shared, str(proj)])

    def test_qenv_and_missing_expand_proj_and_shared(self):
        """#721 Codex P1 回归：qenv()/env_of() 与 check_needs()/missing() 同步注入 $LABMON_PROJ 与 $LABMON_SHARED。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shared_root = tmp / "shared_disk"
            proj_root = shared_root / "projects" / "demo"
            proj_root.mkdir(parents=True)
            (proj_root / "weights.pt").write_bytes(b"w")
            (shared_root / "common.pt").write_bytes(b"c")
            q = _make_queue(
                tmp,
                proj_root,
                env_text='MY_W="$LABMON_PROJ/weights.pt"\nMY_SH="$LABMON_SHARED/common.pt"\n',
            )
            req = {
                "kind": "queue",
                "q": q,
                "project": "demo",
                "name": "j_need",
                "cmd": "python train.py",
                "needs": ["$LABMON_PROJ/weights.pt", "$LABMON_SHARED/common.pt", "$MY_W", "$MY_SH"],
            }
            with _worker_ctx(tmp / "ws", standalone=False, data_root=str(shared_root)) as (w_sh, _dr, _local):
                env_sh = w_sh.qenv(q)
                self.assertEqual(env_sh["LABMON_PROJ"], os.path.abspath(str(proj_root)))
                self.assertEqual(env_sh["LABMON_SHARED"], os.path.abspath(str(shared_root)))
                self.assertEqual(env_sh["MY_W"], os.path.join(os.path.abspath(str(proj_root)), "weights.pt"))
                self.assertEqual(env_sh["MY_SH"], os.path.join(os.path.abspath(str(shared_root)), "common.pt"))
                self.assertIsNone(w_sh.missing(req))

            req_sa = dict(req, needs=["$LABMON_PROJ/weights.pt", "$MY_W"])
            with mock.patch.dict(os.environ, {"LABMON_SHARED": "/stale/qenv"}), \
                 _worker_ctx(tmp / "wl", standalone=True, data_root=str(shared_root)) as (w_sa, _dr, _local):
                env_sa = w_sa.qenv(q)
                self.assertEqual(env_sa["LABMON_PROJ"], os.path.abspath(str(proj_root)))
                self.assertEqual(env_sa["LABMON_SHARED"], "")
                self.assertIsNone(w_sa.missing(req_sa))


class SharedStorageTest(MediumTest):
    def test_project_roots_for_scan_and_registration(self):
        from labmon import disk
        from labmon.worker.disk import Disk

        shared = "/data/shared"
        projects = {f"{shared}/alice/projects/{pid}": pid for pid in ("p1", "p2")}
        queues = [WQ.load_queue(dict(root=root + "/run", jobs="jobs/q.txt", project=pid, _slug=pid), read_env=False)
                  for root, pid in projects.items()]
        with tempfile.TemporaryDirectory() as td:
            for work in (shared, shared + "/sub"):
                h = config.host_defaults(dict(id="demo", shared=[shared], data_root=work))
                with self.subTest(work=work), mock.patch.dict(os.environ, caps.host_env(h)), \
                     _worker_ctx(Path(td), data_root=work) as (w, _, _), mock.patch.object(Disk, "step"):
                    w.disk = Disk(shared, w.host)
                    w.scan_local(queues, 1)
                    self.assertEqual(w.storage["projects"], projects)
                    self.assertEqual(w.disk.roots, set(projects))
                    self.assertTrue(set(projects) <= w.disk.forced())
                    for q in queues:
                        self.assertEqual(WC.project_of(q["root"]), q["project"])
                        self.assertEqual(WC.project_dir(q["root"]), disk.shared_project_root(q["root"], shared, prefixes=()))
                    for rel in ("projects/p1", "users/alice/projects/p1", "alice/p1"):
                        for tail in ("/jobs/q.txt", "/monitor.toml"):
                            path = shared + "/" + rel + tail
                            self.assertEqual(WC.project_dir(path), shared + "/" + rel)
                            self.assertEqual(disk.shared_project_root(path, shared, prefixes=()), shared + "/" + rel)

    def test_nested_need_mounts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local = root / ".tmp"
            shared = local / "shared"
            with mock.patch.object(WC, "LOCAL", str(local)):
                mounts = WQ.need_mounts([str(root), str(shared)])
                self.assertTrue(WQ.local_need(WQ.cache_dir("demo"), mounts))
                self.assertFalse(WQ.local_need(str(shared / "x"), mounts))
                self.assertFalse(WQ.local_need(str(root / ".tmp-other/x"), mounts))

    def test_renewal_loss_only_counts_local_files(self):
        from labmon import fleetops, overview, renew
        from labmon.worker.disk import Disk
        from tests import fixtures

        tmp = fixtures.isolated(self)
        shared, extra = tmp / "shared", tmp / "other"
        work = shared / "sub"
        h = config.host_defaults(dict(id="demo", shared=[str(shared), str(extra)], data_root=str(work)))

        def can_renew(worker, now):
            st = dict(t=now, running=[], waiting=[], external=[], local=worker.local)
            entry = fixtures.host_entry(h, st, sd=tmp, now=now, pool_map={})
            overview._annotate(entry, h, [], {}, {}, now)
            return fleetops._host_lease_and_state(
                dict(id="demo", mine=True), {}, {"demo": entry}, {}, boots={}, pool_map={"pool-a": {"hosts": ["demo"]}},
            )[1]

        with mock.patch.dict(os.environ, caps.host_env(h)), _worker_ctx(tmp, data_root=str(work)) as (w, _, _), \
             mock.patch.object(Disk, "step"):
            cache = Path(WQ.cache_dir("demo")) / "x"
            weights = shared / "weights/bar"
            local = tmp / "shared-local/x"
            for f in (shared / "datasets/foo", weights, extra / "y", cache, local):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"x")
            work.mkdir()
            q = WQ.load_queue(dict(root=str(work), jobs="q.txt", project="demo", _slug="demo"))
            Path(q["jobs_path"]).write_text(
                f"public|true # needs=$LABMON_SHARED/datasets/foo,{weights},{extra}/y\n"
                f"mixed|true # needs={weights},$LABMON_CACHE/x<{weights}\n"
                f"private|true # needs={local}\n")
            w.scan_local([q], 1000)
            self.assertFalse(can_renew(w, 1000))
            loss = renew.loss_of({"local": w.local})
            self.assertEqual((loss["fatal"], loss["copy"]), (["private"], ["mixed"]))
            self.assertEqual([r["files"] for r in w.local["jobs"]], [[str(local)], [str(cache)]])
            Path(q["state"]).mkdir(parents=True, exist_ok=True)
            (Path(q["state"]) / "private.done").touch()
            w.scan_local([q], 1500)
            self.assertTrue(can_renew(w, 1500))
            req = WQ.queue_req(q, WQ.job_of("public", "true # needs=$LABMON_SHARED/missing"))
            self.assertIn("共享盘", w.missing(req))
            self.assertNotIn("续租", w.missing(req))
            local_req = WQ.queue_req(q, WQ.job_of("private", "true # needs=$LABMON_CACHE/missing"))
            self.assertIn("续租", w.missing(local_req))
            self.assertTrue(WQ.local_need("/tmp/x", WQ.need_mounts(w.shared_mounts())))
        with _worker_ctx(tmp, data_root=str(work), standalone=True) as (w, _, _), mock.patch.object(Disk, "step"):
            Path(q["jobs_path"]).write_text(f"solo|true # needs={work}/q.txt\n")
            w.scan_local([q], 1000)
            self.assertEqual(renew.loss_of({"local": w.local})["fatal"], ["solo"])


class WorkerTaskEnvMockTest(SmallTest):
    def test_dotenv_cannot_replace_managed_paths(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, LABMON_PUBLIC_ROOT=td):
            q = _make_queue(Path(td), Path(td) / "demo", env_text=(
                'W="$LABMON_PUBLIC/weights"\nLABMON_PUBLIC=/other\nLABMON_SHARED=/other\nLABMON_PROJ=/other\n'))
            for windows in (False, True):
                with self.subTest(windows=windows), mock.patch.object(WOS, "is_windows", return_value=windows), \
                     mock.patch.object(WQ.shutil, "which", return_value=None):
                    got = WQ.env_of(q, shared_root="")
                    self.assertEqual(got["LABMON_PUBLIC"], td)
                    self.assertEqual(got["LABMON_SHARED"], "")
                    self.assertEqual(got["LABMON_PROJ"], q["root"])
                    self.assertEqual(got["W"], td + "/weights")

    @mock.patch.object(WQ.shutil, "which", return_value=None)
    def test_qenv_refreshes_when_only_public_root_changes(self, _which):
        with tempfile.TemporaryDirectory() as td, _worker_ctx(Path(td), standalone=True) as (w, _, _):
            q = _make_queue(Path(td), Path(td) / "demo", env_text='D="$LABMON_PUBLIC/datasets"\n')
            for public in (td, td + "/work", ""):
                with mock.patch.dict(os.environ, LABMON_PUBLIC_ROOT=public):
                    self.assertEqual(w.qenv(q)["D"], public + "/datasets")
                    self.assertEqual(w.qenv(q)["LABMON_SHARED"], "")

    def test_dep_disk_state_without_sched(self):
        from labmon.worker.deps import DepsMixin

        w = DepsMixin()
        w.hist_last = lambda: {}
        w.marks = {}
        lane = dict(project="demo", root="/work/demo", queue="jobs.txt", jobs=["demo"], deps={})
        w.todo = [lane]
        w.peer_todo = [("peer", 1, 1, lane)]
        with mock.patch.object(WC, "DATA_ROOT", "/work"):
            self.assertEqual(len(w._dep_disk_state([], 2)[-1]), 1)
            with mock.patch.dict(os.environ, LABMON_SHARED_ROOT="/resources"):
                self.assertEqual(len(w._dep_disk_state([], 2)[-1]), 2)
            w.standalone = True
            self.assertEqual(len(w._dep_disk_state([], 2)[-1]), 2)
            w.standalone, w._sched_standalone = False, True
            self.assertEqual(len(w._dep_disk_state([], 2)[-1]), 2)

    def test_lane_dedup_uses_shared_mount(self):
        root = "/data/shared"
        work = root + "/sub"
        h = config.host_defaults(dict(id="demo", shared=[root, "/data/other"], data_root=work))
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, caps.host_env(h)):
            for local, path, shared, count in (
                (False, work, None, 1), (False, root + "/alice", None, 1), (False, root + "-local", None, 2),
                (False, root + "/alice", "pool:demo", 1), (False, "/data/other/p1", None, 1), (True, work, None, 2),
            ):
                with self.subTest(local=local, path=path, shared=shared), \
                     _worker_ctx(Path(td), standalone=local, data_root=work) as (w, _, _):
                    lane = dict(project="demo", root=path, queue="jobs.txt", shared=shared, jobs=["demo"],
                                deps={"demo": [["demo", "alice"]]})
                    w.todo = [lane]
                    w.peer_todo = [("alice", 1, 1, lane)]
                    self.assertEqual(len(w._dep_disk_state([], 2)[-1]), count)
                    w.todo = []
                    q = dict(lane, jobs=lane["queue"], _jobs_ok=True)
                    peer = w._dep_disk_state([q], 2)[-1][0][-1]
                    self.assertEqual(peer["deps"], {} if count == 1 else lane["deps"])

    def test_windows_worker_start_injects_case_normalized_task_env(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proj_root = tmp / "win_proj"
            q = _make_queue(tmp, proj_root, jobs_text="j_win | python train.py\n")
            q["root"] = r"D:\labmon\projects\demo"
            job = {"name": "j_win", "cmd": "python train.py", "ngpu": 0, "est": {"ram": 0, "vram": 0, "cpus": 1}}
            captured: dict = {}

            class _FakeProc:
                pid = 43210
                _handle = None

            def fake_popen(args, **kw):
                captured["env"] = dict(kw["env"])
                return _FakeProc()

            with mock.patch.dict(os.environ, {"labmon_shared": r"Z:\stale", "LABMON_OS": "windows"}), \
                 _worker_ctx(tmp, standalone=True, data_root=r"D:\labmon") as (w, _dr, _local), \
                 mock.patch.object(WOS, "is_windows", return_value=True), \
                 mock.patch.object(WOS, "WinJob", side_effect=OSError("no winjob on posix")), \
                 mock.patch.object(WOS, "job_popen_kwargs", return_value={}), \
                 mock.patch.object(WCore.subprocess, "Popen", side_effect=fake_popen):
                self.assertIsNone(w.start(q, job, []))
            env = captured["env"]
            self.assertEqual(env["LABMON_SHARED"], "")
            self.assertNotIn("labmon_shared", env)
            if os.name == "nt":
                self.assertTrue(env["LABMON_PROJ"].lower().endswith(r"\labmon\projects\demo"))
            else:
                self.assertEqual(env["LABMON_PROJ"], "D:/labmon/projects/demo")


class SlotTaskEnvTest(LargeTest):
    def test_slot_grant_and_slot_main_inject_task_env(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            slots = tmp / "slots"
            slots.mkdir(parents=True, exist_ok=True)
            req = {"id": "100-1", "key": "slot:100-1", "project": "demo", "name": "s1", "pid": os.getpid(), "ngpu": 0, "est": {"cpus": 1}}
            for i, (label, env, _, shared, public) in enumerate(_task_cases(tmp)):
                with self.subTest(label=label), mock.patch.dict(os.environ, env), mock.patch.object(WC, "SLOTS", str(slots)), \
                     _worker_ctx(tmp / str(i), standalone=env.get("LABMON_STANDALONE") == "1", data_root=env["LABMON_DATA_ROOT"]) as (w, _, _):
                    w.grant(req, [])
                    grant = json.loads((slots / "100-1.ok").read_text(encoding="utf-8"))
                    self.assertEqual((grant["shared"], grant["public"]), (shared, public))
                    with mock.patch.dict(os.environ, LABMON_PUBLIC_ROOT="/other", LABMON_SHARED_ROOT="/other"):
                        self._check_slot(grant, shared, public)
                    del grant["shared"], grant["public"]
                    self._check_slot(grant, shared, public)

    def _check_slot(self, grant, shared, public):
        def fake_execvp(_prog, _argv):
            self.assertEqual(os.environ["LABMON_PROJ"], os.path.abspath(os.getcwd()))
            self.assertEqual(os.environ["LABMON_SHARED"], shared)
            self.assertEqual(os.environ["LABMON_PUBLIC"], public)
            raise SystemExit(0)

        with mock.patch.dict(os.environ, LABMON_PROJ="", QUEUE_ROOT=""), \
             mock.patch.object(WC, "read", return_value=json.dumps(grant)), \
             mock.patch.object(WOS, "is_windows", return_value=False), \
             mock.patch.object(WOS, "job_nofile") as prepare, \
             mock.patch.object(WCli.os, "execvp", side_effect=fake_execvp), self.assertRaises(SystemExit):
            WCli.slot_main(["--host", "demo", "--project", "demo", "--name", "demo", "--", "echo", "ok"])
        prepare.return_value.assert_called_once_with()


class ManagedTaskDirsTest(MediumTest):
    def setUp(self):
        from tests import fixtures
        from labmon import labmon_agent
        self.tmp = fixtures.isolated(self).resolve()
        self.leases = self.tmp / "leases"
        root = self.leases / "cold/work"
        root.mkdir(parents=True)
        (root / "input").write_text("输入", encoding="utf-8")
        (root / "jobs.txt").write_text("train|echo ok", encoding="utf-8")
        with mock.patch.dict(os.environ, LABMON_WORKSPACE_OWNER="luna"):
            self.agent = labmon_agent.EphemeralAgent(
                urls=["https://board.invalid"], project="atlas", host_id="orion", token="test",
                worker_dir=str(self.tmp / "worker"), leases_root=str(self.leases), colab_pool="colab:orion",
                jobs_file="jobs.txt", lease_id="lease", attempt_id="cold", lease_gen=1,
                work_dir=str(root), root_dir=str(root), lease_dir=str(root.parent))
        self.addCleanup(self.agent.stop)
        self.agent._prepare_initial_queue()
        self.work = Path(self.agent._lease_env["LABMON_WORK_DIR"])
        self.enterContext(mock.patch("shutil.which", return_value=None))

    def append(self):
        agent = self.agent
        home = Path(agent.worker_home)
        home.mkdir(parents=True, exist_ok=True)
        (home / "labmon_worker.py").touch()
        agent._active_slots["hot"] = dict(attempt_id="hot", lease_gen=2, submitted_by="luna", project="atlas",
                                          work_dir=str(self.leases / "hot/work"))
        with mock.patch.object(agent, "_register_lease_queue", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(agent, "_worker_running", return_value=True):
            agent._run_pool_lease_start(dict(lease_id="lease", attempt_id="hot", gen=2, job_name="train",
                                             project="atlas", submitted_by="luna", cmd="echo ok", append_slot=True))

    def test_cold_and_hot_needs_stage_publish_cleanup(self):
        self.append()
        with _worker_ctx(self.tmp, standalone=True) as (worker, _, local):
            legacy = Path(local) / "jobs/atlas/train"
            legacy.mkdir(parents=True)
            for aid in ("cold", "hot"):
                root = self.leases / aid / "work"
                lease = self.agent._lease_env if aid == "cold" else self.agent._active_slots[aid]["env"]
                with (root / "jobs.env").open("a", encoding="utf-8") as stream:
                    stream.write("LABMON_PROJ=old\nLABMON_CACHE=old\nLABMON_SCRATCH=old\nLABMON_PUBLIC=old\n")
                q = WQ.load_queue(dict(_slug=aid, root=str(root), jobs="jobs.txt", project="atlas", lease=WQ.task_lease(lease)))
                with mock.patch.dict(os.environ, LABMON_PUBLIC_ROOT=str(self.tmp / "public")):
                    env = worker.qenv(q)
                self.assertEqual(env["LABMON_PUBLIC"], str(self.tmp / "public"))
                self.assertEqual(env["LABMON_ATTEMPT_ID"], aid)
                self.assertEqual(env["LABMON_PROJ"], str(self.work))
                self.assertEqual(env["LABMON_CACHE"], str(self.work / ".cache"))
                scratch = root / ".scratch"
                self.assertEqual(env["LABMON_SCRATCH"], str(scratch))
                cmd = "echo ok # needs=$LABMON_PROJ/input,$LABMON_SCRATCH/copy<$LABMON_PROJ/input,$LABMON_CACHE/new<$LABMON_PROJ/saved"
                job = dict(WQ.job_of("train", cmd), project="atlas", q=q)
                src, dst, cache = WQ.check_needs(job, env)
                self.assertEqual(src["files"], [str(self.work / "input")])
                self.assertEqual(dst["copy"], [(src["pat"], str(scratch / "copy"))])
                WQ.stage(dst["copy"])
                path = Path(cache["pat"])
                path.parent.mkdir(exist_ok=True)
                path.touch()
                worker.done_after(job)
                saved = self.work / "saved"
                self.assertTrue(saved.exists())
                saved.unlink()
                self.assertTrue(path.exists() and legacy.exists())
                self.assertFalse(scratch.exists())
                scratch.mkdir()
                worker._clear_scratch(job)
                self.assertFalse(scratch.exists())


class EphemeralTaskEnvTest(SmallTest):
    """#690 C4+C5：Colab 经统一 worker 临时 Agent（labmon_agent.EphemeralAgent）透传 --drive-root → LABMON_SHARED_ROOT，
    由 worker.core.Worker.shared_root() + worker.pure.apply_task_env 唯一入口注入 $LABMON_PROJ / $LABMON_SHARED；
    薄推模式（Notebook track / attach）不再拉起子进程，caps.FEATURE_NEEDS['task_env'] 对推模式返回 False。"""

    def test_explicit_drive_must_remain_mounted(self):
        from labmon.labmon_agent import EphemeralAgent
        from tests import fixtures
        root = fixtures.isolated(self)
        drive = root / "drive"
        drive.mkdir()
        kw = dict(urls=["https://board.invalid"], project="atlas", host_id="orion",
                  token="test", worker_dir=str(root / "worker"), drive_root=str(drive))
        with fixtures.fake_drive_mount(drive, mounted=False), self.assertRaisesRegex(RuntimeError, "挂载点"):
            EphemeralAgent(**kw)
        if os.name == "posix":
            local = root / "local"
            local.mkdir()
            link = drive / "redirect"
            link.symlink_to(local, target_is_directory=True)
            with fixtures.fake_drive_mount(drive, mounted=True), fixtures.fake_drive_mount(local, mounted=False), \
                 self.assertRaisesRegex(RuntimeError, "挂载点"):
                EphemeralAgent(**dict(kw, drive_root=str(link)))
        with fixtures.fake_drive_mount(drive, mounted=True):
            with mock.patch.object(os, "statvfs", side_effect=OSError(), create=True), self.assertRaisesRegex(RuntimeError, "失效"):
                EphemeralAgent(**kw)
            agent = EphemeralAgent(**kw)
        with fixtures.fake_drive_mount(drive, mounted=False), self.assertRaisesRegex(RuntimeError, "挂载点"):
            agent._build_worker_env()

    def test_ephemeral_agent_worker_with_and_without_drive_root(self):
        from labmon import caps as CP
        from labmon import labmon_agent as LA
        from labmon.worker import core as WCore
        from labmon.worker import pure as WP

        # 能力声明：临时 Agent 支持 task_env，最薄推模式不支持
        ok_ag, _ = CP.supports(CP.caps_of_entry(CP.CAP_PROFILES["colab_agent"].cfg), "task_env")
        ok_push, why_push = CP.supports(CP.caps_of_entry(CP.CAP_PROFILES["colab_ephemeral"].cfg), "task_env")
        self.assertTrue(ok_ag)
        self.assertFalse(ok_push)
        self.assertIn("queue new", why_push)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drive = tmp / "MyDrive" / "labmon"
            drive.mkdir(parents=True)
            proj_dir = tmp / "work" / "demo"
            proj_dir.mkdir(parents=True)

            from tests import fixtures
            self.enterContext(fixtures.fake_drive_mount(drive, mounted=True))
            common = dict(urls=["https://board.example.test"], project="demo", token="tok_test", root_dir=str(proj_dir))
            ag_yes = LA.EphemeralAgent(**common, host_id="colab-env-1", worker_dir=str(tmp / "wdir1"), drive_root=str(drive))
            wenv_yes = ag_yes._build_worker_env()
            self.assertEqual(wenv_yes.get("LABMON_STANDALONE"), "1")
            self.assertEqual(wenv_yes.get("LABMON_SHARED_ROOT"), os.path.abspath(str(drive)))
            with mock.patch.dict(os.environ, wenv_yes, clear=True):
                w = WCore.Worker(host="colab-env-1", standalone=True)
                self.assertEqual(w.shared_root(), os.path.abspath(str(drive)))
                env_task = WP.task_env(str(proj_dir), w.shared_root())
                self.assertEqual(env_task["LABMON_PROJ"], os.path.abspath(str(proj_dir)))
                self.assertEqual(env_task["LABMON_SHARED"], os.path.abspath(str(drive)))

            # 未挂载 Drive 时，父进程的公共根和任务变量都应清空。
            ag_no = LA.EphemeralAgent(**common, host_id="colab-env-2", worker_dir=str(tmp / "wdir2"))
            with mock.patch.dict(os.environ, LABMON_SHARED_ROOT=str(drive)):
                wenv_no = ag_no._build_worker_env({"LABMON_SHARED_ROOT": str(drive)})
            self.assertIsNone(wenv_no.get("LABMON_SHARED_ROOT"))
            with mock.patch.dict(os.environ, {**wenv_no, "LABMON_SHARED": "/stale/drive"}, clear=True):
                w2 = WCore.Worker(host="colab-env-2", standalone=True)
                self.assertEqual(w2.shared_root(), "")
                sub = dict(os.environ)
                WP.apply_task_env(sub, str(proj_dir), w2.shared_root())
                self.assertEqual(sub["LABMON_PROJ"], os.path.abspath(str(proj_dir)))
                self.assertEqual(sub["LABMON_SHARED"], "")


if __name__ == "__main__":
    unittest.main()
