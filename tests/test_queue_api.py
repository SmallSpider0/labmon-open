"""受控队列 API 与 labmon queue CLI 单元测试（Issue #304）。"""
from __future__ import annotations

import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402, F401
from fixtures import NO_HOSTS, bearer_opener, make_token, post_req  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_HOSTS"] = NO_HOSTS

from tests.sizes import LargeTest, SmallTest  # noqa: E402
from labmon import __main__ as CLI  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import cli_contract, util  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as QCTL  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as WCTL  # noqa: E402
from labmon.worker import cli as WCLI  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402



def _events() -> list[dict]:
    """看板记录（SQLite events 表），按写入先后。"""
    return [ev for _, _, ev in reversed(list(DB.iter_records_merged(include_hostlog=False)))]

class QueueValidationTest(LargeTest):
    """写前强校验、路径围栏与跨项目互斥单元测试。"""

    def test_gpu_count_ignores_command_text(self):
        for cmd in ("echo 'gpus=2'", 'echo "text # gpus=2 more"', "echo gpus=bad"):
            self.assertEqual(QCTL.validate_line("job | " + cmd)["job"]["ngpu"], 1)
            self.assertEqual(QCTL.validate_line("job | " + cmd + " # gpus=0")["job"]["ngpu"], 0)

    def test_gpu_count_and_mode(self):
        from labmon.worker import cli, queue
        for hint in ("gpus=-1", "gpus=1.9", "gpus=0.5", "gpus=2x", "gpus=", "ngpu=-1",
                     "gpus=0 excl=gpu", "vram=0 exclusive=gpu", "gpus=1 gpus=1", "gpus=1 ngpu=2"):
            with self.assertRaisesRegex(QCTL.QueueError, "非负整数"):
                QCTL.validate_line("job | true # " + hint)
        for n, mode, expected in ((0, "host", "host"), (0, "none", None), (1, "gpu", "gpu"), (2, "none", None)):
            job = QCTL.validate_line(f"job | true # gpus={n} excl={mode}")["job"]
            self.assertEqual((job["ngpu"], job["excl"]), (n, expected))
        for n in (-1, 1.9, 0):
            req = queue.new_req("slot", "s", "p", "job", ngpu=n, excl="gpu")
            self.assertTrue(req["gpu_error"])
            self.assertEqual((req["ngpu"], req["excl"]), (0, None))
        for args in (["-1"], ["1.5"], ["0", "--exclusive", "gpu"], ["1", "--gpus", "2"]):
            with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as err:
                cli.slot_main(["--host", "a", "--project", "p", "--name", "j", "--gpus", *args, "--", "true"])
            self.assertEqual(err.exception.code, 2)

    def test_validate_line_syntax_and_injection(self):
        # 合法行
        ok = QCTL.validate_line("exp1 | python train.py --lr 1e-3  # gpus=1 vram=12 est_min=30 after=prep")
        self.assertEqual(ok["name"], "exp1")
        self.assertEqual(ok["job"]["ngpu"], 1)
        self.assertEqual(ok["job"]["vram"], 12.0)
        self.assertEqual(ok["job"]["deps"], ["prep"])

        # 非法行：空行、纯注释、缺分隔符、空命令、多行注入、空字节、非法名
        bad_cases = [
            "",
            "   ",
            "# pure comment",
            "  # indented comment",
            "no_pipe_here python run.py",
            "empty_cmd |   ",
            "bad name | python a.py",
            "bad/name | python a.py",
            ".. | python a.py",
            ". | python a.py",
            "a | echo 1\nb | echo 2",
            "a | echo 1\rb | echo 2",
            "a | echo \x00",
            "x" * 129 + " | python a.py",
        ]
        for line in bad_cases:
            with self.subTest(line=line):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_line(line)
                self.assertEqual(cm.exception.code, 400)

        # 共有池禁止 gang=
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.validate_line("rank0 | python ddp.py  # gang=g1:2", is_pool=True)
        self.assertEqual(cm.exception.code, 400)
        # 非共有池允许 gang=
        g_ok = QCTL.validate_line("rank0 | python ddp.py  # gang=g1:2", is_pool=False)
        self.assertEqual(g_ok["job"]["gang"], "g1")

    def test_check_local_cycle(self):
        # 自环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=a\n", "p1"))
        # 显式互环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2 # after=a\n", "p1"))
        # 串行清单逆序依赖（a 排在 b 前却等 b）成环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2\n", "p1"))
        # 串行清单正序依赖无环
        self.assertIsNone(QCTL.check_local_cycle("a | echo 1\nb | echo 2 # after=a\n", "p1"))
        # 并行清单允许反向依赖，显式互环仍拒绝
        self.assertIsNone(QCTL.check_local_cycle("# labmon: par=2\na | echo 1 # after=b\nb | echo 2\n", "p1"))
        self.assertIsNotNone(QCTL.check_local_cycle("# labmon: par=2\na | echo 1 # after=b\nb | echo 2 # afterany=a\n", "p1"))
        # b 已 done 时 a 等 b 不成环
        self.assertIsNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2\n", "p1", done={"b"}))
        # 并行清单允许多行等待靠后的上游
        cyc_p3 = QCTL.check_local_cycle(
            "# labmon: par=3\n"
            "j1 | echo 1 # after=u1\n"
            "j2 | echo 2 # after=u1\n"
            "j3 | echo 3 # afterany=u2\n"
            "u1 | echo u1\n"
            "u2 | echo u2\n",
            "p1",
        )
        self.assertIsNone(cyc_p3)
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=b\nb | echo 2 # after=c\nc | echo 3\n", "p1"
        ))
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1\nb | echo 2 # after=d\nc | echo 3 # after=d\nd | echo 4\n", "p1"
        ))
        # 在跑行不再等待自己的前置任务
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=c\nb | echo 2\nc | echo 3\n", "p1"
        ))
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=c\nb | echo 2 # after=c\nc | echo 3\n", "p1", running={"a"}
        ))

    def test_parallel_gang_and_deep_chain(self):
        head = "# labmon: par=2\n"
        gang = "a|true # gang=g:2\nb|true # gang=g:2"
        self.assertIsNone(QCTL.check_local_cycle(head + gang, "p"))
        self.assertIsNotNone(QCTL.check_local_cycle(head + gang + " after=c\nc|true # after=a", "p"))
        self.assertIsNotNone(QCTL.check_local_cycle(head + gang.replace(":2", ":3") + "\nc|true # gang=g:3", "p"))
        chain = "".join(f"a{i}|true # after=a{i+1}\n" for i in range(1200))
        self.assertIsNone(QCTL.check_local_cycle(head + chain + "a1200|true", "p"))
        self.assertIsNotNone(QCTL.check_local_cycle(head + chain + "a1200|true # after=a0", "p"))

    def test_check_queue_path_and_cross_project(self):
        nr, nj = QCTL.check_queue_path("/data/alice/proj/", "queues/a.txt")
        self.assertEqual((nr, nj), ("/data/alice/proj", "queues/a.txt"))
        for bad_r, bad_j in [
            ("relative/root", "jobs.txt"),
            ("/data/../etc", "jobs.txt"),
            ("/data/proj", "/etc/passwd"),
            ("/data/proj", "../other/jobs.txt"),
            ("/data/proj", "sub/../../jobs.txt"),
            ("/data/proj\x00", "jobs.txt"),
            ("/data/proj", "jobs.txt\n"),
        ]:
            with self.subTest(r=bad_r, j=bad_j):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.check_queue_path(bad_r, bad_j)
                self.assertEqual(cm.exception.code, 400)

        snap = {"regs": [
            {"host": "h1", "home": "/data1/labmon", "queues": [
                {"root": "/workspace", "jobs": "jobs.txt", "project": "p1"},
            ]},
            {"host": "ext1", "home": "/ext1/labmon", "standalone": True, "queues": [
                {"root": "/workspace", "jobs": "jobs.txt", "project": "p3"},
            ]},
        ]}
        # 同共享盘同项目允许
        QCTL.check_cross_project("/workspace", "jobs.txt", "p1", snap, home="/data1/labmon", host="h2")
        # 同共享盘不同项目拦 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_cross_project("/workspace", "./jobs.txt", "p2", snap, home="/data1/labmon", host="h2")
        self.assertEqual(cm.exception.code, 409)
        # 不同共享盘（不同 worker_home）同名路径允许不同项目登记
        QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/data2/labmon", host="h3")
        # 不同独立主机同名路径允许不同项目登记
        QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/ext2/labmon", host="ext2", standalone=True)
        # 同一独立主机不同项目拦 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/ext1/labmon", host="ext1", standalone=True)
        self.assertEqual(cm.exception.code, 409)

    def test_cross_project_host_and_domain_identity(self):
        queue = {"root": "/workspace", "jobs": "jobs.txt", "project": "p1"}
        snap = {"regs": [{"host": "h1", "home": "/old", "queues": [queue]}]}
        # 实机的配置目录与快照不同，仍必须检查本机登记。
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, host="h1", home="/new")
        self.assertEqual(cm.exception.code, 409)
        # 不同盘上的域入口都叫 domain。
        snap["regs"][0]["host"] = "domain"
        QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, host="domain", home="/new")

    def test_worker_cli_add_blocks_cross_project(self):
        """worker/cli.py add 锁内禁止跨项目登记同一清单文件。"""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj_dir = Path(td) / "proj"
            proj_dir.mkdir(parents=True)
            (proj_dir / "q.txt").write_text("j1 | echo 1\n")
            old_home = WC.HOME
            WC.HOME = str(home)
            try:
                rc1 = WCLI.main(["add", str(proj_dir), "q.txt", "--host", "h1", "--project", "p1"])
                self.assertEqual(rc1, 0)
                buf = io.StringIO()
                with mock.patch("sys.stderr", buf):
                    rc2 = WCLI.main(["add", str(proj_dir), "q.txt", "--host", "h2", "--project", "p2"])
                self.assertEqual(rc2, 2)
                self.assertIn("禁止跨项目登记同一清单", buf.getvalue())
            finally:
                WC.HOME = old_home

    def test_env_from_expanded_directories_do_not_collide(self):
        base = 'BASE=results\nQUEUE_STATE=$BASE/_queue_demo\nexport QUEUE_LOGS="${BASE}/_logs_demo"\n'
        _, state, logs = QCTL.build_env_text("demo.txt", base)
        self.assertEqual((state, logs), ("results/_queue_demo_new", "results/_logs_demo_new"))

    def test_native_rejects_per_host_including_clear(self):
        for op in (QCTL.new_queue, QCTL.set_par):
            for value in (0, 1):
                with self.assertRaisesRegex(QCTL.QueueError, "不支持"):
                    op(None, "pa", "colab:u1", "q.txt", per_host=value)

    def test_validate_par_new_name_and_env_builder(self):
        """#336：par 范围校验、头部重写、新清单名校验与 .env 隔离生成。"""
        self.assertEqual(QCTL.validate_par(1), 1)
        self.assertEqual(QCTL.validate_par("4"), 4)
        self.assertEqual(QCTL.validate_par(WC.PAR_MAX), WC.PAR_MAX)
        for bad in (0, -1, WC.PAR_MAX + 1, True, False, 1.5, "abc", None):
            with self.subTest(bad=bad):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_par(bad)
                self.assertEqual(cm.exception.code, 400)

        # 无头部插入首行；已有头部就地替换并保留同行的其他注释
        self.assertEqual(QCTL.rewrite_par_header("j1 | echo 1\n", 3), "# labmon: par=3\nj1 | echo 1\n")
        self.assertEqual(
            QCTL.rewrite_par_header("# header\n# labmon: par=2  # note\nj1 | echo 1\n", 5),
            "# header\n# labmon: par=5  # note\nj1 | echo 1\n",
        )

        # 新清单名：必须相对路径、安全字符且以 .txt 结尾
        self.assertEqual(QCTL.validate_new_queue_name("queues/gpu_29.txt"), "queues/gpu_29.txt")
        for bad_q in ("", "   ", "/abs/q.txt", "../q.txt", "a/../b.txt", "q.env", "q", ".txt", "sub/.txt", "bad name.txt", "a;b.txt", "q.txt\n"):
            with self.subTest(bad_q=bad_q):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_new_queue_name(bad_q)
                self.assertEqual(cm.exception.code, 400)

        # .env 最小生成与 --env-from 复用（保证独立 QUEUE_STATE / QUEUE_LOGS）
        min_env, st_rel, lg_rel = QCTL.build_env_text("queues/gpu_2.txt")
        self.assertEqual(st_rel, "results/_queue_queues_gpu_2")
        self.assertEqual(lg_rel, "results/_logs_queues_gpu_2")
        self.assertIn(f"QUEUE_STATE={st_rel}\n", min_env)
        self.assertIn(f"QUEUE_LOGS={lg_rel}\n", min_env)

        base = "PY=/opt/conda/bin/python\nQUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\nHF_HOME=/data/hf\n"
        cloned, cst, clg = QCTL.build_env_text("q3.txt", base)
        self.assertIn("PY=/opt/conda/bin/python\n", cloned)
        self.assertIn("HF_HOME=/data/hf\n", cloned)
        self.assertIn(f"QUEUE_STATE={cst}\n", cloned)
        self.assertIn(f"QUEUE_LOGS={clg}\n", cloned)
        self.assertNotIn("results/_q1", cloned)
        self.assertNotIn("results/_l1", cloned)

        # 若原 .env 恰好与默认派生目录同名，自动加 _new 避免冲突
        clash_base = "QUEUE_STATE=results/_queue_q3\nQUEUE_LOGS=results/_logs_q3\n"
        _, cst2, clg2 = QCTL.build_env_text("q3.txt", clash_base)
        self.assertEqual(cst2, "results/_queue_q3_new")
        self.assertEqual(clg2, "results/_logs_q3_new")


class QueueOpsAndServerTest(LargeTest):
    """远端 flock 原子读写、move 安全语义、共有池目录围栏、HTTP 鉴权与审计日志端到端测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        os.environ["LABMON_STATE"] = str(self.base / "state")
        self.hosts_path = self.base / "hosts.toml"
        os.environ["LABMON_HOSTS"] = str(self.hosts_path)

        self.work_home = self.base / "shared" / "labmon"
        self.work_home.mkdir(parents=True)

        # 两个项目目录：amy 的 pa（在用户前缀下），bob 的 pb
        self.pa_root = self.base / "shared" / "users" / "amy" / "pa"
        self.pa_root.mkdir(parents=True)
        (self.pa_root / "q1.txt").write_text("# header\nj1 | echo 1\nj2 | echo 2\nj3 | echo 3\n")
        (self.pa_root / "q1.env").write_text("QUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\n")
        (self.pa_root / "results" / "_q1").mkdir(parents=True)
        (self.pa_root / "results" / "_q1" / "j1.done").write_text("")

        self.pa_q2_state = self.pa_root / "results" / "_q2"
        self.pa_q2_state.mkdir(parents=True)
        (self.pa_root / "q2.txt").write_text("t1 | echo t1\nt2 | echo t2  # after=t1\n")
        (self.pa_root / "q2.env").write_text("QUEUE_STATE=results/_q2\nQUEUE_LOGS=results/_l2\n")

        # amy 的越界目录（不在 user_root_prefix 下）
        self.pa_out = self.base / "shared" / "other" / "pa_out"
        self.pa_out.mkdir(parents=True)
        (self.pa_out / "bad.txt").write_text("o1 | echo o1\n")

        self.pb_root = self.base / "shared" / "users" / "bob" / "pb"
        self.pb_root.mkdir(parents=True)
        (self.pb_root / "qb.txt").write_text("b1 | echo b1\n")

        self.admin_tok = make_token("boss", role="admin", scopes=("admin",))
        self.amy_tok = make_token("amy", role="user", scopes=("project",))
        self.bob_tok = make_token("bob", role="user", scopes=("project",))
        # 写 hosts.toml（模拟三台集群主机，经 patch workerctl.ssh 在本机执行 Python 脚本）
        self.hosts_path.write_text(
            f'[[hosts]]\nid = "h1"\nssh = "u@10.0.0.1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["amy"]\n\n'
            f'[[hosts]]\nid = "h2"\nssh = "u@10.0.0.2"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["amy", "bob"]\n\n'
            f'[[hosts]]\nid = "h3"\nssh = "u@10.0.0.3"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["bob"]\n'
        )
        def _local_ssh(_h, remote, stdin="", timeout=None):
            r = subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout + r.stderr
        self._ssh_patch = mock.patch.object(WCTL, "ssh", side_effect=_local_ssh)
        self._ssh_patch.start()

        # 项目登记
        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")

        self.snap = {
            "generated": 1_700_000_000,
            "hosts": [
                {"id": "h1", "worker_up": True, "status": {"running": []}},
                {"id": "h2", "worker_up": True, "status": {"running": []}},
                {"id": "h3", "worker_up": True, "status": {"running": []}},
            ],
            "regs": [
                {"host": "h1", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"},
                ]},
                {"host": "h2", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"},
                    {"root": str(self.pb_root), "jobs": "qb.txt", "project": "pb"},
                ]},
                {"host": "h3", "home": str(self.work_home), "queues": [
                    {"root": str(self.pb_root), "jobs": "qb.txt", "project": "pb"},
                ]},
            ],
        }
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)

    def tearDown(self):
        self._ssh_patch.stop()
        self.tmp.cleanup()

    def _ident(self, name: str, role: str = "user") -> U.Ident:
        return U.Ident(name, role, frozenset({"read", "project"} | ({"admin"} if role == "admin" else set())), "token", "k")

    def test_shared_host_foreign_owner_new_add_and_init(self):
        from labmon import disk as DK
        amy = self._ident("amy")
        shared = self.base / "shared"
        self.hosts_path.write_text(self.hosts_path.read_text().replace(
            f'data_root = "{shared}"', f'data_root = "{shared}/users"\nshared = ["/other", "{shared}/"]'))
        self.snap["disk"] = {"root": str(shared), "owners": [
            {"name": "bob", "person": True, "dirs": ["users"]},
            {"name": "amy", "person": True, "dirs": ["amy_work"]},
        ]}
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        before = (self.pa_root / "q1.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as new:
            QCTL.new_queue(amy, "pa", "h1", "bad.txt", root=str(self.pa_root), snap=self.snap)
        with self.assertRaises(QCTL.QueueError) as add:
            QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["extra | echo x"], snap=self.snap)
        for err in (new, add):
            self.assertEqual(err.exception.code, 403)
            self.assertIn(f"{shared}/amy_work/projects/", err.exception.msg)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before)
        self.assertFalse((self.pa_root / "bad.txt").exists())
        for who, folder in ((amy, "amy_work"), (self._ident("boss", "admin"), "boss")):
            rc, out = WCTL.project_init("h1", "pa", who=who)
            self.assertEqual(rc, 0, out)
            self.assertTrue((shared / folder / "projects/pa").is_dir(), out)
        QCTL.check_user_root_fence(self._ident("boss", "admin"), str(self.pa_root), hid="h1")
        DK.set_owner("users", "amy")
        added = QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["extra | echo x"], snap=self.snap)
        self.assertEqual(added["added"], ["extra"])

    def test_ls_add_rm_and_running_guard(self):
        amy = self._ident("amy", "user")
        # 标记 j2 为运行中
        (self.pa_root / "results" / "_q1" / "current").write_text("j2 99999 2026-11-29 07:00:00 h1\n")

        ls_res = QCTL.ls_queues(amy, "pa", host="h1", snap=self.snap)
        self.assertEqual(len(ls_res["queues"]), 1)
        rows = {r["name"]: r["status"] for r in ls_res["queues"][0]["rows"]}
        self.assertEqual(rows, {"j1": "done", "j2": "running", "j3": "pending"})

        # 追加与 --before 插入在 j3 之前
        add_res = QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["j2b | echo 2b"], before="j3", snap=self.snap)
        self.assertEqual(add_res["added"], ["j2b"])
        txt = (self.pa_root / "q1.txt").read_text()
        self.assertLess(txt.index("j2b | echo 2b"), txt.index("j3 | echo 3"))

        # 重名拦截 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["j3 | echo dup"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 成环拦截 400（插入在 j3 前的新行 jx 等 j3，串行清单成环，拒绝落盘）
        before_txt = (self.pa_root / "q1.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["jx | echo x  # after=j3"], before="j3", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

        # 追加上游和批量逆序追加都按锁内完整清单的并行度校验。
        path = self.pa_root / "q2.txt"
        path.write_text("# labmon: par=2\na1 | echo 1 # after=u1\na2 | echo 2 # after=u1\n")
        QCTL.add_jobs(amy, "pa", "h2", "q2.txt", ["u1 | echo u1"], snap=self.snap)
        QCTL.add_jobs(amy, "pa", "h2", "q2.txt", ["x | echo x # after=y", "y | echo y"], snap=self.snap)
        self.assertTrue(path.read_text().endswith("u1 | echo u1\nx | echo x # after=y\ny | echo y\n"))

        # 禁删运行中任务 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["j2"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 正常删除未跑任务 j2b
        rm_res = QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["j2b"], snap=self.snap)
        self.assertEqual(rm_res["removed"], ["j2b"])
        self.assertNotIn("j2b | echo 2b", (self.pa_root / "q1.txt").read_text())

        # 检查审计日志
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]
        self.assertEqual([e.get("action") for e in evs[:2]], ["rm", "add"])
        self.assertEqual(evs[0].get("actor"), "amy")
        self.assertEqual(evs[0].get("project"), "pa")

    def test_rm_cascade_dry_run_and_http_passthrough(self):
        """回归 #871：单机清单 rm_jobs 与 HTTP POST /api/queue/rm 端到端级联移除、--dry-run、状态标记清理、漏删拦截与 CLI 透传。"""
        amy = self._ident("amy", "user")
        st_dir = self.pa_root / "results" / "_q1"
        q1 = self.pa_root / "q1.txt"
        orig = (
            "j1 | echo 1\n"
            "jf | echo fail\n"
            "jd1 | echo d1 # after=jf\n"
            "jd2 | echo d2 # after=jd1\n"
            "ja | echo any # afterany=jf\n"
            "jkeep | echo keep\n"
        )
        q1.write_text(orig, encoding="utf-8")
        (st_dir / "j1.done").write_text("0\n", encoding="utf-8")
        (st_dir / "jf.failed").write_text("1\n", encoding="utf-8")
        (st_dir / "jf.rc").write_text("1\n", encoding="utf-8")
        (st_dir / "jd1.verify").write_text("1\n", encoding="utf-8")

        # 未传 cascade_after 时拦截漏删下游
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["jf"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("jd1", cm.exception.msg)
        self.assertIn("jd2", cm.exception.msg)
        self.assertNotIn("ja", cm.exception.msg)
        self.assertEqual(q1.read_text(encoding="utf-8"), orig)

        self._assert_cascade_http(q1, orig, st_dir)

        # CLI 参数解析与请求载荷透传
        calls = []
        with mock.patch.object(CLI, "_call", side_effect=lambda m, p, b=None: (calls.append((m, p, b)), {"ok": True, "out": ""})[1]):
            self.assertEqual(CLI.cmd_queue([
                "rm", "h1", "q1.txt", "--project", "pa", "--job", "jf", "--cascade-after", "--dry-run",
            ]), 0)
        self.assertEqual(calls, [("POST", "/api/queue/rm", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["jf"],
            "cascade_after": True, "dry_run": True,
        })])

    def _assert_cascade_http(self, q1, orig, st_dir):
        # HTTP POST /api/queue/rm --dry-run 与真实级联移除
        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        amy_op = bearer_opener(self.amy_tok)
        try:
            # --dry-run：预览但不写盘、不写审计
            evs_before = len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"])
            with amy_op.open(post_req(f"{base}/api/queue/rm", json.dumps({
                "project": "pa", "host": "h1", "jobs": "q1.txt",
                "names": ["jf"], "cascade_after": True, "dry_run": True,
            }).encode())) as r:
                self.assertEqual(r.status, 200)
                dry_r = json.loads(r.read())
            self.assertTrue(dry_r["dry_run"])
            self.assertEqual(dry_r["removed"], ["jf", "jd1", "jd2"])
            self.assertEqual(dry_r["cascaded"], ["jd1", "jd2"])
            self.assertEqual(sorted(dry_r["cleaned_marks"]), ["jd1.verify", "jf.failed", "jf.rc"])
            self.assertIn("[dry-run]", dry_r["out"])
            self.assertEqual(q1.read_text(encoding="utf-8"), orig)
            self.assertTrue((st_dir / "jf.failed").exists())
            self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before)

            # 真实级联移除：清标记、保留 .done 与 afterany=、写审计
            with amy_op.open(post_req(f"{base}/api/queue/rm", json.dumps({
                "project": "pa", "host": "h1", "jobs": "q1.txt",
                "names": ["jf"], "cascade_after": True,
            }).encode())) as r:
                self.assertEqual(r.status, 200)
                go_r = json.loads(r.read())
            self.assertFalse(go_r["dry_run"])
            self.assertEqual(go_r["removed"], ["jf", "jd1", "jd2"])
            self.assertEqual(go_r["cascaded"], ["jd1", "jd2"])
            self.assertEqual(sorted(go_r["cleaned_marks"]), ["jd1.verify", "jf.failed", "jf.rc"])
        finally:
            srv.shutdown()
            srv.server_close()
        after = q1.read_text(encoding="utf-8")
        self.assertNotIn("jf |", after)
        self.assertNotIn("jd1 |", after)
        self.assertNotIn("jd2 |", after)
        self.assertIn("ja |", after)
        self.assertIn("j1 |", after)
        self.assertIn("jkeep |", after)
        self.assertFalse((st_dir / "jf.failed").exists())
        self.assertFalse((st_dir / "jf.rc").exists())
        self.assertFalse((st_dir / "jd1.verify").exists())
        self.assertTrue((st_dir / "j1.done").exists())
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]
        self.assertEqual(len(evs), evs_before + 1)
        self.assertEqual(evs[0].get("action"), "rm")
        self.assertEqual(evs[0].get("cascaded"), ["jd1", "jd2"])

    def test_move_success_target_fail_and_dep_before_guard(self):
        amy = self._ident("amy", "user")

        # 1. 目标失败（重名 409）不损源端
        (self.pa_root / "q1.txt").write_text("j1 | echo 1\nt1 | echo clash\nj3 | echo 3\n")
        src_before = (self.pa_root / "q1.txt").read_text()
        dst_before = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["t1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), src_before)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), dst_before)

        # 2. 被迁行带未完 after= 时禁止 --before 插前（复用 #291 口径，返 400）
        (self.pa_root / "q1.txt").write_text("j1 | echo 1\nj3 | echo 3\nj4 | echo 4  # after=j3\n")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["j4"], before="t2", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("after=/afterany=", cm.exception.msg)
        self.assertIn("j4 | echo 4", (self.pa_root / "q1.txt").read_text())

        # 3. 正常挪行（不带未完依赖，支持 --before 插在 t2 前）
        mv_res = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["j3"], before="t2", snap=self.snap)
        self.assertEqual(mv_res["moved"], ["j3"])
        self.assertNotIn("j3 | echo 3", (self.pa_root / "q1.txt").read_text())
        q2_txt = (self.pa_root / "q2.txt").read_text()
        self.assertIn("j3 | echo 3", q2_txt)
        self.assertLess(q2_txt.index("j3 | echo 3"), q2_txt.index("t2 | echo t2"))

        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "move"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["jobs"], ["j3"])

    def test_move_same_list_reorder(self):
        """#400：同清单（含同共享盘不同入口）单锁原子重排（插前/置尾/幂等/运行中与已完成 409/锚点冲突/依赖护栏/死锁拒绝/审计）。"""
        amy = self._ident("amy", "user")

        # 准备并行清单：j1 已 done，j2 运行中，其余未跑；t_wait 等外部未完成任务 ext_u
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "j1 | echo 1\n"
            "j2 | echo 2\n"
            "t_wait | echo wait  # after=ext_u\n"
            "t1 | echo t1\n"
            "t2 | echo t2\n"
            "t3 | echo t3\n"
        )
        (self.pa_root / "results" / "_q1" / "j1.done").write_text("")
        (self.pa_root / "results" / "_q1" / "j_fail.failed").write_text("")
        (self.pa_root / "results" / "_q1" / "current").write_text("j2 99999 2026-11-29 07:00:00 h1\n")

        # 1. 同清单 --before 插前（按传入顺序 [t3, t2] 插到 t_wait 前）
        r1 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t3", "t2"], before="t_wait", snap=self.snap)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["reordered"])
        self.assertTrue(r1["changed"])
        self.assertEqual(r1["moved"], ["t3", "t2"])
        self.assertEqual(r1["before"], "t_wait")
        lines1 = [ln for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(
            [ln.split("|", 1)[0].strip() for ln in lines1],
            ["j1", "j2", "t3", "t2", "t_wait", "t1"],
        )

        # 2. 同清单省 --before 置尾（带未完成 after= 依赖允许置尾）
        r2 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], snap=self.snap)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["reordered"])
        self.assertTrue(r2["changed"])
        lines2 = [ln for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(
            [ln.split("|", 1)[0].strip() for ln in lines2],
            ["j1", "j2", "t3", "t2", "t1", "t_wait"],
        )

        # 3. 幂等：顺序未变化时不改盘、返回 changed=False
        before_txt = (self.pa_root / "q1.txt").read_text()
        r3 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], snap=self.snap)
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["reordered"])
        self.assertFalse(r3["changed"])
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

        self._assert_invalid_reorder_targets(amy, before_txt)
        self._assert_satisfied_reorder_dependencies(amy)
        self._assert_reorder_deadlocks(amy)
        self._assert_shared_reorder_audit(amy)

    def _assert_invalid_reorder_targets(self, amy, before_txt):
        # 4. 运行中、已完成(.done) 或已失败(.failed) 任务重排拒绝 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j2"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j_fail"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 5. --before 锚点同名 400、缺失 404、已运行/已完成 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="t1", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="no_such", snap=self.snap)
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="j2", snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="j1", snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 6. 带未完成 after= 依赖的任务禁止 --before 插前（返 400），原文件不变
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], before="t3", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("after=/afterany=", cm.exception.msg)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

    def _assert_satisfied_reorder_dependencies(self, amy):
        # 7. 带已满足依赖（after=j1 且 j1 已 done，afterany=j_fail 且 j_fail 已 failed）允许 --before 插前
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "j1 | echo 1\n"
            "j_fail | echo fail\n"
            "t1 | echo t1\n"
            "t_ok_after | echo ok  # after=j1\n"
            "t_ok_any | echo any  # afterany=j_fail\n"
        )
        r_ok = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ok_after", "t_ok_any"], before="t1", snap=self.snap)
        self.assertTrue(r_ok["changed"])
        lines_ok = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_ok, ["j1", "j_fail", "t_ok_after", "t_ok_any", "t1"])

    def _assert_reorder_deadlocks(self, amy):
        # 8. 重排引入串行逆序依赖（u1 被置尾排到等它的 d1 后面）-> worker.ops.check_cycle 拒绝 400、不落盘
        (self.pa_root / "q2.txt").write_text("u1 | echo u1\nd1 | echo d1  # after=u1\n")
        q2_serial = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h2", "q2.txt", "h2", "q2.txt", ["u1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), q2_serial)

        # 9. 并行清单允许把上游移到两条下游之后。
        (self.pa_root / "q2.txt").write_text(
            "# labmon: par=2\n"
            "u1 | echo u1\n"
            "a1 | echo a1  # after=u1\n"
            "a2 | echo a2  # after=u1\n"
        )
        QCTL.move_jobs(amy, "pa", "h2", "q2.txt", "h2", "q2.txt", ["u1"], snap=self.snap)
        self.assertTrue((self.pa_root / "q2.txt").read_text().endswith("u1 | echo u1\n"))

    def _assert_shared_reorder_audit(self, amy):
        # 10. 同共享盘域不同主机入口指向同一文件时同样走单锁原子重排
        shared_snap = json.loads(json.dumps(self.snap))
        shared_snap["regs"][1]["queues"].append({"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"})
        r_shared = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q1.txt", ["t1"], before="t_ok_after", snap=shared_snap)
        self.assertTrue(r_shared["reordered"])
        self.assertTrue(r_shared["changed"])
        lines_sh = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_sh, ["j1", "j_fail", "t1", "t_ok_after", "t_ok_any"])

        # 11. 审计日志落盘：仅对实际变更的 5 次（含并行清单上游置尾）写入 queue_edit(action="reorder")，幂等 r3 不写
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "reorder"]
        self.assertEqual(len(evs), 5)
        self.assertEqual(evs[0]["jobs"], ["t1"])
        self.assertEqual(evs[0]["actor"], "amy")
        self.assertEqual(evs[0]["project"], "pa")

    def test_move_reorder_cross_list_deps_and_standalone_isolation(self):
        """#400 复审回归：跨清单/跨项目已完成依赖允许插前（pending 覆盖旧结果），独立主机同名路径运行快照不误拦。"""
        amy = self._ident("amy", "user")

        # 1. 跨清单依赖：q2 中 t1 已 .done，q1 中 t_ready 依赖 after=t1，允许插到 t_wait 前
        (self.pa_root / "q2.txt").write_text("t1 | echo t1\n")
        (self.pa_root / "results" / "_q2" / "t1.done").write_text("")
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "t_wait | echo wait  # after=ext_missing\n"
            "t_ready | echo ready  # after=t1\n"
            "t_xproj | echo xproj  # after=pb/b_done\n"
        )
        (self.pa_root / "results" / "_q1" / "current").write_text("")
        r_peer = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_wait", snap=self.snap)
        self.assertTrue(r_peer["changed"])
        lines_p = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_p, ["t_ready", "t_wait", "t_xproj"])

        # 2. 跨项目依赖：pb 项目快照里 b_done 已 done，允许 t_xproj 插到 t_wait 前
        ST.save_json(PJ.out_dir("pb") / "snapshot.json", {
            "lanes": [{"id": "l1", "host": "h3", "label": "qb", "logs_dir": "logs"}],
            "hosts": [{"id": "h3", "label": "h3"}],
            "jobs": [{"id": "b_done", "lane": "l1", "status": "done", "end_ts": 1700000000}],
        })
        r_xp = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_xproj"], before="t_wait", snap=self.snap)
        self.assertTrue(r_xp["changed"])
        lines_xp = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_xp, ["t_ready", "t_xproj", "t_wait"])

        # 3. 跨清单 t1.done 被删（回到 pending），即使看板快照曾有旧 done 记录，也按实盘 pending 覆盖并拒绝插前 400
        (self.pa_root / "results" / "_q2" / "t1.done").unlink()
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", {
            "lanes": [{"id": "l2", "host": "h2", "label": "q2", "logs_dir": "logs"}],
            "hosts": [{"id": "h2", "label": "h2"}],
            "jobs": [{"id": "t1", "lane": "l2", "status": "done", "end_ts": 1700000000}],
        })
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)

        # 3b. 实盘 t1.failed 覆盖旧快照 done：after=t1 拒绝插前 400（不误放行）
        (self.pa_root / "results" / "_q2" / "t1.failed").write_text("")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        (self.pa_root / "results" / "_q2" / "t1.failed").unlink()

        self._assert_orphan_mark_ignored(amy)
        self._assert_standalone_reorder_isolation(amy)

    def _assert_orphan_mark_ignored(self, amy):
        # 3c. 孤立残留标记（q2 正文已移除 t1，但留着旧 t1.done；看板最新快照记 t1 为 failed）不得覆盖看板失败 -> 拒绝插前 400
        (self.pa_root / "q2.txt").write_text("other | echo other\n")
        (self.pa_root / "results" / "_q2" / "t1.done").write_text("")
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", {
            "lanes": [{"id": "l2", "host": "h2", "label": "q2", "logs_dir": "logs"}],
            "hosts": [{"id": "h2", "label": "h2"}],
            "jobs": [{"id": "t1", "lane": "l2", "status": "failed", "end_ts": 1700000100}],
        })
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        (self.pa_root / "results" / "_q2" / "t1.done").unlink()

    def _assert_standalone_reorder_isolation(self, amy):
        # 4. 独立主机快照里有同路径同名的运行中任务，不得误拦本机重排
        iso_snap = json.loads(json.dumps(self.snap))
        iso_snap["hosts"].append({
            "id": "ext1", "worker_up": True, "standalone": True, "home": "/ext1/labmon",
            "status": {
                "running": [
                    {"project": "pa", "name": "t_xproj", "root": str(self.pa_root), "queue": "q1.txt"},
                    {"project": "pa", "name": "t_ready", "root": str(self.pa_root), "queue": "q1.txt"},
                ],
            },
        })
        iso_snap["regs"].append({
            "host": "ext1", "home": "/ext1/labmon", "standalone": True,
            "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"}],
        })
        r_iso = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_xproj"], before="t_ready", snap=iso_snap)
        self.assertTrue(r_iso["changed"])
        lines_iso = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_iso, ["t_xproj", "t_ready", "t_wait"])

        # 5. 大规模无关项目快照（4000 条已完成任务，>160 KiB）经 stdin 传递，不触发 Argument list too long
        ST.save_json(PJ.out_dir("pb") / "snapshot.json", {
            "lanes": [{"id": "l1", "host": "h3", "label": "qb", "logs_dir": "logs"}],
            "hosts": [{"id": "h3", "label": "h3"}],
            "jobs": [{"id": f"bulk_done_job_{i:05d}", "lane": "l1", "status": "done", "end_ts": 1700000000} for i in range(4000)]
            + [{"id": "b_done", "lane": "l1", "status": "done", "end_ts": 1700000000}],
        })
        (self.pa_root / "q1.txt").write_text("a1 | echo 1\na2 | echo 2\na3 | echo 3\n")
        r_big = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["a3"], before="a1", snap=self.snap)
        self.assertTrue(r_big["changed"])
        lines_big = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_big, ["a3", "a1", "a2"])

    def test_per_host_project_scope(self):
        target = dict(host="h1", project="pa", jobs="q1.txt", per_host=2)
        def send(token, expected):
            code, _, raw = fixtures.memory_request("/api/queue/par", token, body=target)
            self.assertEqual(code, expected, raw[:120])
            return json.loads(raw)
        send(self.amy_tok, 409)
        self.snap["hosts"][0]["status"]["caps"] = ["per_host1"]
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        send(self.bob_tok, 403)
        self.assertEqual(send(self.amy_tok, 200)["per_host"], 2)
        self.snap["hosts"][0]["status"]["caps"] = []
        from labmon import snapshot_owner as SO
        base = SO.begin_collect(is_primary=LS.primary)
        SO.publish(dict(ST.snapshot(), hosts=self.snap["hosts"], projects=[]), base, reg_key=CF.reg_key,
                   is_primary=LS.primary, grace=OV.REG_GONE_S, clock=OV.util.now)
        target["per_host"] = 0
        send(self.bob_tok, 403)
        cleared = send(self.amy_tok, 200)
        self.assertEqual((cleared["old_per_host"], cleared["per_host"]), (2, None))

    def test_set_par_update_and_window_deadlock_reject(self):
        """调整并发写审计日志，缩到串行会成环时拒绝落盘。"""
        amy = self._ident("amy", "user")

        # 1. 原清单无 # labmon: par= 头部 -> 插入首行 par=3
        res1 = QCTL.set_par(amy, "pa", "h1", "q1.txt", 3, snap=self.snap)
        self.assertEqual(res1["old_par"], 1)
        self.assertEqual(res1["par"], 3)
        self.assertTrue((self.pa_root / "q1.txt").read_text().startswith("# labmon: par=3\n"))

        # 2. 已有头部 -> 就地更新为 par=2
        res2 = QCTL.set_par(amy, "pa", "h1", "q1.txt", 2, snap=self.snap)
        self.assertEqual(res2["old_par"], 3)
        self.assertEqual(res2["par"], 2)
        self.assertTrue((self.pa_root / "q1.txt").read_text().startswith("# labmon: par=2\n"))

        # 3. 反向排列下从 3 缩到 2 仍可放行。
        (self.pa_root / "q2.txt").write_text(
            "# labmon: par=3\n"
            "a1 | echo 1 # after=u1\n"
            "a2 | echo 2 # after=u1\n"
            "u1 | echo u1\n"
        )
        QCTL.set_par(amy, "pa", "h2", "q2.txt", 2, snap=self.snap)
        before_q2 = (self.pa_root / "q2.txt").read_text()
        self.assertTrue(before_q2.startswith("# labmon: par=2"))

        # 4. 缩窄为串行 par=1 仍拦截逆序依赖。
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.set_par(amy, "pa", "h2", "q2.txt", 1, snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), before_q2)

        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "par"]
        self.assertEqual(len(evs), 3)
        self.assertEqual((evs[0]["old_par"], evs[0]["par"]), (3, 2))

    def test_new_queue_and_par_on_domain(self):
        """#671 B4：queue new domain 把新清单登记到项目所在共享盘的域（worker add domain，带 --env-from 复用 .env），
        之后 queue par domain 按 (domain, 这块盘) 找到同一条登记；项目可用算力里没有共享盘主机的拒绝（409）。"""
        amy = self._ident("amy", "user")
        reg_calls = []

        def ok_worker(sub, hid, rest, **kw):
            reg_calls.append((sub, hid, rest))
            return {"rc": 0, "out": "added\n", "err": ""}
        r = QCTL.new_queue(amy, "pa", "domain", "dom.txt", env_from="q1.txt", par=2, snap=self.snap, worker_fn=ok_worker)
        self.assertEqual((r["host"], r["jobs"], r["par"]), ("domain", "dom.txt", 2))
        self.assertEqual(reg_calls, [("add", "domain", [str(self.pa_root), "dom.txt"])])
        self.assertEqual((self.pa_root / "dom.txt").read_text(), "# labmon: par=2\n")
        dom = next(x for x in self.snap["regs"] if x["host"] == "domain")
        self.assertEqual((dom["home"].rstrip("/"), dom["queues"][0]["project"], dom["queues"][0].get("shared")),
                         (str(self.work_home), "pa", "domain"))
        r2 = QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, snap=self.snap)
        self.assertEqual((r2["host"], r2["par"]), ("domain", 3))
        self.assertEqual((self.pa_root / "dom.txt").read_text(), "# labmon: par=3\n")
        with mock.patch.object(PJ, "compute_scope", return_value={"static_hosts": [], "borrowed_hosts": [], "hosts": set(), "pools": [],
                                                                   "pool_host_ids": set(), "pool_hosts": [], "restricted": True}):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(amy, "pa", "domain", "dom2.txt", snap=self.snap, worker_fn=ok_worker)
            # Codex 审查：可用算力变了、定不出一块盘（没有或分在几块盘上）时，已有的域清单照样能看、能调：按看板核到的那条登记所在的盘
            r3 = QCTL.set_par(amy, "pa", "domain", "dom.txt", 4, snap=self.snap)
            self.assertEqual((r3["host"], r3["par"]), ("domain", 4))
            ls = QCTL.ls_queues(amy, "pa", host="domain", jobs="dom.txt", snap=self.snap)
            self.assertEqual([(q["host"], q["jobs"]) for q in ls["queues"]], [("domain", "dom.txt")])
        self.assertEqual(cm.exception.code, 409)

    def test_domain_fences_only_on_registered_disk(self):
        amy = self._ident("amy")
        a, b = self.work_home.parent, self.base / "disk2"
        own = self.pa_root.parent / "projects/pa"
        own.mkdir(parents=True)
        self.hosts_path.write_text(self.hosts_path.read_text().replace(
            f'data_root = "{a}"', f'data_root = "{a}"\nshared = ["{a}"]') + (
            f'\n[[hosts]]\nid = "h4"\nssh = "u@192.0.2.4"\nworker_home = "{b}/labmon"\n'
            f'data_root = "{b}/admin"\nshared = ["{b}"]\nusers = ["amy"]\n'
            f'[pools.first]\nhosts = ["h1"]\nmembers = ["amy"]\nuser_root_prefix = "{a}/users/{{user}}"\n'
            f'[pools.second]\nhosts = ["h2"]\nmembers = ["amy"]\nuser_root_prefix = "{a}/users/{{user}}/projects"\n'
            f'[pools.remote]\nhosts = ["h4"]\nmembers = ["amy"]\nuser_root_prefix = "{b}/{{user}}"\n'))
        self.snap["regs"] = [{"host": "domain", "home": str(self.work_home), "queues": [
            {"root": str(own), "jobs": "old.txt", "project": "pa", "shared": "domain"}]}]
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        with mock.patch.object(PJ, "compute_scope", return_value={"static_hosts": ["h1", "h2", "h4"]}), \
                mock.patch.object(WCTL, "run_out", return_value=(0, "已登记")) as register:
            for path in (self.pb_root, self.pa_root.parent / "outside"):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.new_queue(amy, "pa", "domain", "bad.txt", root=str(path), snap=self.snap)
                self.assertEqual(cm.exception.code, 403)
            register.assert_not_called()
            res = QCTL.new_queue(amy, "pa", "domain", "ok.txt", snap=self.snap)
            self.assertEqual(res["root"], str(own))
            self.assertEqual(register.call_args.kwargs["home"], str(self.work_home))
            self.assertTrue((own / "ok.txt").is_file())

    def test_domain_project_stays_on_one_disk(self):
        """#699 方向 A：一个项目的域登记只在一块盘上。已有清单只走它那块盘（可用算力换盘、跨盘都一样）；换盘后新建 409；
        可用算力跨两块盘、其中一块是登记所在的盘时新建落在那块；登记分在两块盘上、同一路径两块都有时不串、不猜（409，文件不动）。"""
        amy = self._ident("amy", "user")
        disk2 = self.base / "disk2" / "labmon"
        disk2.mkdir(parents=True)
        self.hosts_path.write_text(self.hosts_path.read_text() + (
            f'\n[[hosts]]\nid = "h4"\nssh = "u@10.0.0.4"\npython = "{sys.executable}"\n'
            f'worker_home = "{disk2}"\ndata_root = "{self.base / "shared"}"\nusers = ["amy"]\n'))

        def scope(*hs):
            return {"static_hosts": list(hs), "borrowed_hosts": [], "hosts": set(hs), "pools": [], "pool_host_ids": set(), "pool_hosts": [], "restricted": True}
        calls = []

        def ok_worker(sub, hid, rest, **kw):
            calls.append((sub, hid, rest[1]))
            return {"rc": 0, "out": "added\n", "err": ""}
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h1")):
            QCTL.new_queue(amy, "pa", "domain", "dom.txt", env_from="q1.txt", snap=self.snap, worker_fn=ok_worker)
        dom_rows = lambda: [(x["home"].rstrip("/"), sorted(q["jobs"] for q in x["queues"])) for x in self.snap["regs"] if x["host"] == "domain"]  # noqa: E731
        self.assertEqual(dom_rows(), [(str(self.work_home), ["dom.txt"])])
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h1", "h4")):    # 跨两块盘：新建落在登记所在的那块
            QCTL.new_queue(amy, "pa", "domain", "dom3.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(dom_rows(), [(str(self.work_home), ["dom.txt", "dom3.txt"])])
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h4")):          # 换到另一块盘：已有的照样调，新建被拒
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(amy, "pa", "domain", "dom4.txt", snap=self.snap, worker_fn=ok_worker)
            self.assertEqual(cm.exception.code, 409)
            self.assertIn("已登记在", cm.exception.msg)
            self.assertFalse((self.pa_root / "dom4.txt").exists())
            r = QCTL.set_par(amy, "pa", "domain", "dom.txt", 2, snap=self.snap)
            self.assertEqual((r["host"], r["par"]), ("domain", 2))
            ls = QCTL.ls_queues(amy, "pa", host="domain", snap=self.snap)
            self.assertEqual(sorted(q["jobs"] for q in ls["queues"]), ["dom.txt", "dom3.txt"])
            # 快照没跟上时两次新建撞在一起：同一路径在两块盘上都登记了。不按快照顺序挑一块（换个顺序就改到另一块盘上的清单），一律 409
            self.snap["regs"].insert(0, {"host": "domain", "home": str(disk2), "queues": [
                {"root": str(self.pa_root), "jobs": "dom.txt", "project": "pa", "shared": "domain"}]})
            before = (self.pa_root / "dom.txt").read_text()
            for fn in (lambda: QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, snap=self.snap),
                       lambda: QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, root=str(self.pa_root), snap=self.snap),
                       lambda: QCTL.ls_queues(amy, "pa", host="domain", snap=self.snap)):
                with self.assertRaises(QCTL.QueueError) as cm:
                    fn()
                self.assertEqual(cm.exception.code, 409)
                self.assertIn("分在几块共享盘上", cm.exception.msg)
            self.assertEqual((self.pa_root / "dom.txt").read_text(), before)
            r = QCTL.set_par(amy, "pa", "domain", "dom3.txt", 2, snap=self.snap)        # 只在一块盘上的那条照样能调（好把多出来的撤掉）
            self.assertEqual(r["par"], 2)

    def test_recent_domain_regs_keyed_by_disk(self):
        """#699 扫查：刚登记的短期保护（record_reg → merge_recent_regs）按 config.reg_key 认项：两块盘上同路径的域登记各是一条，
        A 盘那项已读到不会把 B 盘刚登记的那条当成“已读到”消掉。"""
        a, b, r = str(self.work_home), str(self.base / "disk2" / "labmon"), str(self.pa_root)
        for home in (a, b):
            QCTL.record_reg(None, host="domain", root=r, jobs="d.txt", project="pa", home=home, is_pool=True, pool_id="domain")
        from labmon import snapshot_owner as SO
        baseline = SO.begin_collect(is_primary=LS.primary)
        observed = [{"host": "domain", "home": a, "stale": False, "queues": [{"root": r, "jobs": "d.txt", "project": "pa", "shared": "domain"}]}]
        regs = SO.publish(dict(self.snap, regs=observed, projects=[]), baseline, reg_key=CF.reg_key, is_primary=LS.primary, grace=OV.REG_GONE_S, clock=OV.util.now)["regs"]
        self.assertEqual([x["home"].rstrip("/") for x in regs if x["host"] == "domain"], [a, b])
        QCTL.forget_reg("domain", r, "d.txt", home=b)
        self.assertEqual([x["home"] for x in QCTL.merge_recent_regs([]) if x["host"] == "domain"], [])

    def test_kill_domain_reaches_draining_host(self):
        """#699（Codex 审查）：kill domain 不只在眼下能领新行的主机里找：已从可用算力里去掉、还在收尾的主机上的域行同样找得到（快照里在跑本项目域行的、在域盘上的主机）；
        可用算力一台都不剩也一样。只认域清单的行（shared 为 domain），同名的单机清单行不算。"""
        amy = self._ident("amy", "user")

        def scope(*hs):
            return {"static_hosts": list(hs), "borrowed_hosts": [], "hosts": set(hs), "pools": [], "pool_host_ids": set(), "pool_hosts": [], "restricted": True}

        def row(name, pid, queue, shared=None):
            return {"project": "pa", "name": name, "pid": pid, "t0": 1730000000.0, "root": str(self.pa_root), "queue": queue, **({"shared": shared} if shared else {})}

        def entry(hid, job, home=self.work_home):
            cfg = CF.host_defaults(dict(id=hid, ssh="", worker_home=str(home)))
            e = OV._host_entry(cfg, None, None, False, None, ST.state_dir(), time.time())
            e.update(worker_up=True, status={"running": [job], "waiting": []})
            return e

        job = row("d1", 4001, "dom.txt", "domain")
        snap = {"hosts": [entry("h1", job), entry("h2", row("d2", 4002, "q2.txt")),
                          entry("h3", job, self.base / "other")],
                "regs": [{"host": "domain", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "dom.txt", "project": "pa", "shared": "domain"}]}]}
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h2")):          # h1 已不在可用算力里、还在收尾
            r = QCTL.kill_job(amy, "pa", "domain", "d1", snap=snap)
            self.assertEqual((r["host"], r["pid"]), ("h1", 4001))
            with self.assertRaises(QCTL.QueueError) as cm:                              # h2 上同名的是单机清单的行，不是域任务
                QCTL.kill_job(amy, "pa", "domain", "d2", snap=snap)
            self.assertEqual(cm.exception.code, 404)
        with mock.patch.object(PJ, "compute_scope", return_value=scope()):
            r = QCTL.kill_job(amy, "pa", "domain", "d1", snap=snap)
            self.assertEqual(r["host"], "h1")

        # 已移出配置的收尾主机，定位时只能从快照取下发目录。
        snap["hosts"] = [entry("retired", job)]
        self.assertEqual(QCTL._locate_kill_job(None, "pa", "domain", snap, True, "d1", None)[2], str(self.work_home))

    def test_new_queue_empty_env_from_no_overwrite_and_rollback(self):
        """#336：new_queue 新建空清单、--env-from 独立 QUEUE_STATE/QUEUE_LOGS、防覆盖 409 与登记失败回滚。"""
        amy = self._ident("amy", "user")
        (self.pa_root / "q1.env").write_text("PY=/opt/py/bin/python\nQUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\nCUSTOM=ok\n")
        reg_calls = []

        def ok_worker(sub, hid, rest, **kw):
            reg_calls.append((sub, hid, rest, kw))
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 不带 --env-from 新建空清单（par=1，自动推导唯一 root）
        r1 = QCTL.new_queue(amy, "pa", "h1", "queues/fresh.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r1["par"], 1)
        self.assertEqual(r1["jobs"], "queues/fresh.txt")
        self.assertEqual((self.pa_root / "queues" / "fresh.txt").read_text(), "")
        fresh_env = (self.pa_root / "queues" / "fresh.env").read_text()
        self.assertIn("QUEUE_STATE=results/_queue_queues_fresh\n", fresh_env)
        self.assertIn("QUEUE_LOGS=results/_logs_queues_fresh\n", fresh_env)
        self.assertEqual(reg_calls[-1][0:3], ("add", "h1", [str(self.pa_root), "queues/fresh.txt"]))

        # 2. 带 --env-from q1.txt 与 --par 3：继承 root、复用 PY/CUSTOM 并生成独立 QUEUE_STATE/QUEUE_LOGS
        r2 = QCTL.new_queue(amy, "pa", "h2", "split_h2.txt", par=3, env_from="q1.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r2["par"], 3)
        self.assertEqual(r2["env_from"], "h1:q1.txt")
        self.assertEqual((self.pa_root / "split_h2.txt").read_text(), "# labmon: par=3\n")
        s_env = (self.pa_root / "split_h2.env").read_text()
        self.assertIn("PY=/opt/py/bin/python\n", s_env)
        self.assertIn("CUSTOM=ok\n", s_env)
        self.assertIn("QUEUE_STATE=results/_queue_split_h2\n", s_env)
        self.assertIn("QUEUE_LOGS=results/_logs_split_h2\n", s_env)
        self.assertNotIn("results/_q1", s_env)

        # 3. 防覆盖已存在清单返 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "h2", "split_h2.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(cm.exception.code, 409)

        # 4. 登记失败自动回滚清理新建的 .txt 与 .env
        def fail_worker(*_a, **_kw):
            return {"rc": 2, "out": "", "err": "mock add failed"}

        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "h1", "rollback_q.txt", par=2, snap=self.snap, worker_fn=fail_worker)
        self.assertEqual(cm.exception.code, 409)
        self.assertFalse((self.pa_root / "rollback_q.txt").exists())
        self.assertFalse((self.pa_root / "rollback_q.env").exists())

        # 5. 检查审计记录
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "new"]
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["par"], 3)
        self.assertEqual(evs[0]["env_from"], "h1:q1.txt")

    def test_new_queue_immediate_add_par_ls_and_recent_reg_merge(self):
        """#471：queue new 登记成功后立即同步刷新快照 regs，紧接着 queue add/par/ls 零延迟命中，且不被未刷新的旧采集覆盖。"""
        amy = self._ident("amy", "user")
        bob = self._ident("bob", "user")
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)

        def ok_worker(sub, hid, rest, **kw):
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 新建清单（走磁盘 snapshot.json，不经过 overview.collect）
        r_new = QCTL.new_queue(amy, "pa", "h1", "queues/immediate.txt", worker_fn=ok_worker)
        self.assertEqual(r_new["jobs"], "queues/immediate.txt")

        # 2. 紧接着立刻 queue add / par / ls：必须零延迟命中（修复前会 404/403）
        r_add = QCTL.add_jobs(amy, "pa", "h1", "queues/immediate.txt", ["t1 | echo ok # gpus=0"])
        self.assertEqual(r_add["added"], ["t1"])
        r_par = QCTL.set_par(amy, "pa", "h1", "queues/immediate.txt", 2)
        self.assertEqual(r_par["par"], 2)
        r_ls = QCTL.ls_queues(amy, "pa", host="h1", jobs="queues/immediate.txt")
        self.assertEqual(len(r_ls["queues"]), 1)
        self.assertEqual([r["name"] for r in r_ls["queues"][0]["rows"]], ["t1"])

        # 3. 跨项目隔离校验仍严格生效
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(bob, "pb", "h1", "queues/immediate.txt", ["t2 | echo x # gpus=0"])
        self.assertEqual(cm.exception.code, 403)

        self._assert_recent_registration_merge()

    def _assert_recent_registration_merge(self):
        # 4. 模拟连接失败沿用 stale 旧快照、落盘前二次预览与远端未刷新前的旧采集：保护项均不被提前消费
        h1_home = self.snap["regs"][0].get("home")
        prev_fallback = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": True,
                          "queues": [{"root": str(self.pa_root), "jobs": "queues/immediate.txt", "project": "pa"}]}]
        QCTL.merge_recent_regs(prev_fallback)
        stale_regs = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs)
        QCTL.merge_recent_regs(stale_regs)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in stale_regs[0]["queues"]))
        stale_regs_round2 = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs_round2)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in stale_regs_round2[0]["queues"]))

        # 5. 共享盘搬移（同 worker_home 另一台非独立主机已上报该清单）：原主机保护项自动失效，不影响独立主机同名路径
        QCTL.record_reg(None, host="mac1", root=str(self.pa_root), jobs="queues/immediate.txt",
                        project="pa", home="/mac/wh", standalone=True)
        moved_regs = [
            {"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []},
            {"host": "h2", "label": "H2", "state": "active", "home": h1_home, "standalone": False, "stale": False,
             "queues": [{"root": str(self.pa_root), "jobs": "queues/immediate.txt", "project": "pa"}]},
            {"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []},
        ]
        QCTL.merge_recent_regs(moved_regs)
        self.assertEqual(moved_regs[0]["queues"], [])
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in moved_regs[2]["queues"]))

        # 6. 算力池撤登记不误伤独立主机同名路径；且改写 ROOT/JOBS 分界（same_list 等价）能准确清除对应保护项
        QCTL.forget_reg("pool:lab", str(self.pa_root), "queues/immediate.txt")
        still_mac = [{"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(still_mac)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in still_mac[0]["queues"]))

        QCTL.forget_reg("mac1", str(self.pa_root / "queues"), "immediate.txt")
        stale_regs2 = [{"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs2)
        self.assertEqual(stale_regs2[0]["queues"], [])

    def test_standalone_allow_outside_root_externalizes_runs_and_reads_logs(self):
        """#422：独立主机开 allow_outside_root 时，原地目录 queue new 外置 QUEUE_STATE/QUEUE_LOGS 到 data_root/runs/，且 queue logs 放行外置目录。"""
        amy = self._ident("amy", "user")
        dr = self.base / "mac_work"
        (dr / "projects" / "pa").mkdir(parents=True)
        repo_a = self.base / "repo_a"
        repo_b = self.base / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        # 在 hosts.toml 中增加一台开启 allow_outside_root 的独立主机（本机直连 ssh="" 供 _run_remote 本地执行）
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "mac1"\nplatform_kind = "none"\nstandalone = true\n'
                f'owner = "amy"\nusers = ["amy"]\ndata_root = "{dr}"\nallow_outside_root = true\n'
                f'python = "{sys.executable}"\n'
            )

        def ok_worker(sub, hid, rest, **kw):
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 原地源码仓 repo_a 建清单：QUEUE_STATE/QUEUE_LOGS 外置到 <data_root>/runs/pa/<slug>/{state,logs}
        r_a = QCTL.new_queue(amy, "pa", "mac1", "train.txt", root=str(repo_a), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_a["queue_state"].startswith(f"{dr}/runs/pa/train_"))
        self.assertTrue(r_a["queue_state"].endswith("/state"))
        self.assertTrue(r_a["queue_logs"].startswith(f"{dr}/runs/pa/train_"))
        self.assertTrue(r_a["queue_logs"].endswith("/logs"))
        env_a = (repo_a / "train.env").read_text(encoding="utf-8")
        self.assertIn(f"QUEUE_STATE={r_a['queue_state']}\n", env_a)
        self.assertIn(f"QUEUE_LOGS={r_a['queue_logs']}\n", env_a)
        self.assertFalse((repo_a / "results").exists())

        # 2. 同项目另一原地目录 repo_b 建同名 train.txt：slug 不同，状态目录互不冲突
        r_b = QCTL.new_queue(amy, "pa", "mac1", "train.txt", root=str(repo_b), snap=self.snap, worker_fn=ok_worker)
        self.assertNotEqual(r_a["queue_state"], r_b["queue_state"])
        self.assertNotEqual(r_a["queue_logs"], r_b["queue_logs"])

        # 3. 位于 <data_root>/projects/pa 内的目录不外置，仍用相对路径 results/_queue_...
        r_in = QCTL.new_queue(amy, "pa", "mac1", "in_proj.txt", root=str(dr / "projects" / "pa"), snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r_in["queue_state"], "results/_queue_in_proj")
        self.assertEqual(r_in["queue_logs"], "results/_logs_in_proj")

        self._assert_external_log_access(repo_a, r_a, dr, amy)
        self._assert_external_symlink_and_probe(dr, amy, ok_worker)
        self._assert_sensitive_and_tilde_roots(amy, ok_worker)

    def _assert_external_log_access(self, repo_a, r_a, dr, amy):
        # 4. read_job_log 放行外置 <data_root>/runs/ 目录下的任务日志，拦截任意越界目录
        (repo_a / "train.txt").write_text("exp1 | echo hi\n", encoding="utf-8")
        Path(r_a["queue_logs"]).mkdir(parents=True, exist_ok=True)
        (Path(r_a["queue_logs"]) / "exp1.log").write_text("epoch 1 ok\n", encoding="utf-8")
        snap_mac = {
            **self.snap,
            "regs": self.snap["regs"] + [{
                "host": "mac1", "home": str(dr / "labmon"), "standalone": True,
                "queues": [{"project": "pa", "root": str(repo_a), "jobs": "train.txt"}],
            }],
        }
        log_res = QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "exp1", root=str(repo_a), snap=snap_mac)
        self.assertEqual(log_res["lines"], ["epoch 1 ok"])

        # 把 QUEUE_LOGS 篡改到非 runs/ 且非 root 的目录：403 拒绝
        evil_dir = self.base / "evil_logs"
        evil_dir.mkdir()
        (evil_dir / "exp1.log").write_text("secret\n", encoding="utf-8")
        (repo_a / "train.env").write_text(f"QUEUE_STATE={r_a['queue_state']}\nQUEUE_LOGS={evil_dir}\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "exp1", root=str(repo_a), snap=snap_mac)
        self.assertEqual(cm.exception.code, 403)

        # 4b. 跨项目外置 runs 越权拦截：把空清单的 QUEUE_STATE/QUEUE_LOGS 指向另一项目 runs/pb/...，403 拒绝
        pb_st = dr / "runs" / "pb" / "secret_111111" / "state"
        pb_lg = dr / "runs" / "pb" / "secret_111111" / "logs"
        pb_st.mkdir(parents=True)
        pb_lg.mkdir(parents=True)
        (pb_st / "secret_job.done").write_text("", encoding="utf-8")
        (pb_lg / "secret_job.log").write_text("top secret\n", encoding="utf-8")
        (repo_a / "train.txt").write_text("", encoding="utf-8")
        (repo_a / "train.env").write_text(f"QUEUE_STATE={pb_st}\nQUEUE_LOGS={pb_lg}\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "secret_job", root=str(repo_a), snap=snap_mac)
        self.assertEqual(cm.exception.code, 403)

    def _assert_external_symlink_and_probe(self, dr, amy, ok_worker):
        # 4c. 绝对路径 data_root 下 projects/ 内的符号链接指向外部源码仓时，执行端按 realpath 判定仍外置
        repo_sym_target = self.base / "repo_sym_target"
        repo_sym_target.mkdir()
        sym_in_proj = dr / "projects" / "pa_symlink"
        sym_in_proj.symlink_to(repo_sym_target)
        r_sym = QCTL.new_queue(amy, "pa", "mac1", "symq.txt", root=str(sym_in_proj), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_sym["queue_state"].startswith(f"{dr}/runs/pa/symq_"), r_sym)
        self.assertTrue(r_sym["queue_logs"].startswith(f"{dr}/runs/pa/symq_"), r_sym)

        # 4d. probe.queue_gpu_queue 完整解析带空格引号包裹的外置 QUEUE_STATE/QUEUE_LOGS
        from labmon import probe as PR
        space_dr = self.base / "work space"
        sp_st = space_dr / "runs" / "pa" / "sp_123456" / "state"
        sp_lg = space_dr / "runs" / "pa" / "sp_123456" / "logs"
        sp_st.mkdir(parents=True)
        sp_lg.mkdir(parents=True)
        (sp_st / "j_sp.done").write_text("", encoding="utf-8")
        sp_repo = self.base / "sp_repo"
        sp_repo.mkdir()
        (sp_repo / "sp.txt").write_text("j_sp | echo ok\n", encoding="utf-8")
        env_sp, _, _ = QCTL.build_env_text("sp.txt", state_dir=str(sp_st), logs_dir=str(sp_lg))
        (sp_repo / "sp.env").write_text(env_sp, encoding="utf-8")
        pq = PR.queue_gpu_queue({"root": str(sp_repo), "jobs": "sp.txt"})
        self.assertEqual(pq["state_dir"], str(sp_st))
        self.assertEqual(pq["logs_dir"], str(sp_lg))
        self.assertIn("j_sp.done", pq["marks"])

    def _assert_sensitive_and_tilde_roots(self, amy, ok_worker):
        # 5. 即使开 allow_outside_root，敏感系统目录仍被 400 拒绝
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "mac1", "bad.txt", root="/etc", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(cm.exception.code, 400)

        # 6. data_root 以 ~ 开头时，远端展开并写入真实绝对路径（不留未展开的 ~）
        fake_home = self.base / "fake_home"
        fake_home.mkdir()
        repo_c = self.base / "repo_c"
        repo_c.mkdir()
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "mac2"\nplatform_kind = "none"\nstandalone = true\n'
                f'owner = "amy"\nusers = ["amy"]\ndata_root = "~/labmon_work"\nallow_outside_root = true\n'
                f'python = "{sys.executable}"\n'
            )
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            r_c = QCTL.new_queue(amy, "pa", "mac2", "tilde.txt", root=str(repo_c), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_c["queue_state"].startswith(str(fake_home / "labmon_work" / "runs" / "pa" / "tilde_")))
        self.assertNotIn("~", (repo_c / "tilde.env").read_text(encoding="utf-8"))

    def test_pool_user_root_prefix_fence(self):
        """共有池可选 user_root_prefix 围栏：普通用户越界 403，合法目录放行，管理员不受限。"""
        # 用非回环 ssh 字符串测试 config.pools() 校验，再通过 pool_cfg 直接测围栏函数
        pool_cfg = {
            "id": "gpu", "host_id": "pool:gpu", "label": "GPU 池",
            "hosts": ["h1", "h2"], "active_hosts": ["h1", "h2"],
            "members": ["amy"], "exclusive": True,
            "worker_home": str(self.work_home),
            "user_root_prefix": str(self.base / "shared" / "users" / "{user}"),
        }
        amy = self._ident("amy", "user")
        boss = self._ident("boss", "admin")

        # 合法目录放行
        QCTL.check_user_root_fence(amy, str(self.pa_root), pool_cfg)
        QCTL.check_user_root_fence(amy, str(self.pa_root), pool_cfg, require_child=True)
        # 历史已登记旧清单（require_child=False）允许在个人根目录摘除/查询，但新建/新登记（require_child=True）禁止直接挂在个人根目录本身
        amy_home = str(self.base / "shared" / "users" / "amy")
        QCTL.check_user_root_fence(amy, amy_home, pool_cfg, require_child=False)
        with self.assertRaises(QCTL.QueueError) as cm_root:
            QCTL.check_user_root_fence(amy, amy_home, pool_cfg, require_child=True)
        self.assertEqual(cm_root.exception.code, 403)
        self.assertIn("<项目>/", cm_root.exception.msg)
        # 越界目录拦截 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_user_root_fence(amy, str(self.pa_out), pool_cfg)
        self.assertEqual(cm.exception.code, 403)
        # 相似前缀绕过（.../users/amy2/pa 不能匹配 .../users/amy）同样拦 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_user_root_fence(amy, str(self.base / "shared" / "users" / "amy2" / "pa"), pool_cfg)
        self.assertEqual(cm.exception.code, 403)
        # 管理员不受普通用户前缀限制
        QCTL.check_user_root_fence(boss, str(self.pa_out), pool_cfg)

        # 验证 config.pools() 解析与非法配置拦截
        valid_toml = {
            "hosts": [{"id": "g1", "ssh": "u@10.0.0.1", "worker_home": "/data/labmon"}],
            "pools": {"gpu": {"hosts": ["g1"], "members": ["amy"], "user_root_prefix": "/data/users/{user}"}},
        }
        pm = CF.pools(valid_toml)
        self.assertEqual(pm["gpu"]["user_root_prefix"], "/data/users/{user}")
        bad_toml = {
            "hosts": [{"id": "g1", "ssh": "u@10.0.0.1", "worker_home": "/data/labmon"}],
            "pools": {"gpu": {"hosts": ["g1"], "members": ["amy"], "user_root_prefix": "/data/../etc"}},
        }
        with self.assertRaises(CF.ConfigError):
            CF.pools(bad_toml)

    def test_public_standalone_user_root_fence_and_project_init(self):
        """#423：公共固定独立主机复用 check_user_root_fence 与 project_init 按用户目录隔离，管理员与私有单人机同样受限。"""

        amy = self._ident("amy", "user")
        bob = self._ident("bob", "user")
        boss = self._ident("boss", "admin")
        pub_root = self.base / "pub_work"
        pub_root.mkdir(parents=True, exist_ok=True)

        # 1. is_public_standalone 判定（#481 新模型）：owner 留空的独立机一律为公共固定独立机，填了 owner 的一律为个人独立机
        pub_host = CF.host_defaults({
            "id": "pub-gpu", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy", "bob"], "label": "公共固定机",
        })
        pub_single_u = CF.host_defaults({
            "id": "pub-1u", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy"],
        })
        priv_host = CF.host_defaults({
            "id": "priv-mac", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "owner": "amy", "users": ["amy"],
        })
        admin_personal = CF.host_defaults({
            "id": "adm-box", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "owner": "boss", "users": ["boss"],
        })
        pub_no_users = CF.host_defaults({
            "id": "pub-empty", "transport": "agent", "standalone": True,
            "data_root": str(pub_root),
        })
        custom_urp_host = CF.host_defaults({
            "id": "pub-custom", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy"],
            "user_root_prefix": str(pub_root / "team" / "{user}"),
        })
        self.assertTrue(CF.is_public_standalone(pub_host))
        self.assertTrue(CF.is_public_standalone(pub_single_u))
        self.assertTrue(CF.is_public_standalone(pub_no_users))
        self.assertFalse(CF.is_public_standalone(priv_host))
        self.assertFalse(CF.is_public_standalone(admin_personal))
        self.assertTrue(CF.is_public_standalone(custom_urp_host))

        # 非法主机级 user_root_prefix 被 host_defaults 拦截
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bad", "standalone": True, "user_root_prefix": "relative/path"})
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bad2", "standalone": True, "user_root_prefix": "/srv/../etc"})

        self._assert_public_user_fences(amy, pub_root, pub_host, boss, priv_host, custom_urp_host)
        u_proj, bob_victim, custom_proj = self._assert_worker_root_fences(pub_root, pub_host, custom_urp_host)
        self._assert_multiuser_workdisk(pub_root, u_proj, bob_victim, custom_urp_host, custom_proj)
        self._assert_public_project_init(amy, boss, bob, pub_host)

    def _assert_public_user_fences(self, amy, pub_root, pub_host, boss, priv_host, custom_urp_host):
        # 2. 默认围栏：<data_root>/users/<账号>/projects/<项目>/ 放行；越界、他人目录与 projects 根本身 403
        QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa"), host_cfg=pub_host)
        QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa" / "queues"), host_cfg=pub_host)
        for bad_dir in (
            pub_root / "projects" / "pa",
            pub_root / "users" / "bob" / "projects" / "pa",
            pub_root / "users" / "amy" / "projects",
            pub_root / "users" / "amy2" / "projects" / "pa",
        ):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.check_user_root_fence(amy, str(bad_dir), host_cfg=pub_host)
            self.assertEqual(cm.exception.code, 403)
        # 管理员和机主同样使用个人目录，未核实的裸项目根不可用
        for who, hc in ((boss, pub_host), (amy, priv_host)):
            for rel in ("projects/pa", "users/bob/projects/pb"):
                with self.assertRaises(QCTL.QueueError):
                    QCTL.check_user_root_fence(who, str(pub_root / rel), host_cfg=hc)

        # 3. 显式主机级 user_root_prefix 围栏
        QCTL.check_user_root_fence(amy, str(pub_root / "team" / "amy" / "proj1"), host_cfg=custom_urp_host)
        with self.assertRaises(QCTL.QueueError) as cm_c:
            QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa"), host_cfg=custom_urp_host)
        self.assertEqual(cm_c.exception.code, 403)
        with self.assertRaises(QCTL.QueueError):
            QCTL.check_user_root_fence(boss, str(pub_root / "projects" / "pa"), host_cfg=custom_urp_host)

        # 4. data_root 含 ~/ 时不拿看板本机 HOME 误展开，按路径段比对
        tilde_host = CF.host_defaults({
            "id": "pub-tilde", "ssh": "lab@10.0.0.8", "standalone": True,
            "data_root": "~/.local/share/labmon/work", "users": ["amy"],
        })
        QCTL.check_user_root_fence(amy, "/home/lab/.local/share/labmon/work/users/amy/projects/pa", host_cfg=tilde_host)
        with self.assertRaises(QCTL.QueueError) as cm_t:
            QCTL.check_user_root_fence(amy, "/home/lab/.local/share/labmon/work/users/bob/projects/pa", host_cfg=tilde_host)
        self.assertEqual(cm_t.exception.code, 403)

    def _assert_worker_root_fences(self, pub_root, pub_host, custom_urp_host):
        from labmon.worker import common as WCOM

        # 5. workerctl._check_standalone_root 与 worker 独立主机边界校验同步放行 users/<账号>/projects/<项目>/ 及显式 user_root_prefix，并拦截越界与符号链接逃逸
        u_proj = pub_root / "users" / "amy" / "projects" / "pa"
        u_proj.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(WCTL._check_standalone_root(pub_host, str(u_proj)))
        self.assertIsNotNone(WCTL._check_standalone_root(pub_host, str(pub_root / "users" / "amy" / "projects")))
        self.assertIsNotNone(WCTL._check_standalone_root(pub_host, str(self.base / "outside_repo")))
        self.assertTrue(WP.standalone_root_inside(str(u_proj), str(pub_root)))
        self.assertFalse(WP.standalone_root_inside(str(pub_root / "users" / "amy" / "projects"), str(pub_root)))
        self.assertFalse(WP.standalone_root_inside(str(pub_root / "users" / "amy" / "other" / "pa"), str(pub_root)))
        WCOM.queue_root_ok(str(u_proj), str(pub_root))

        # 自定义 user_root_prefix 同步通过 _check_standalone_root、standalone_root_inside、queue_root_ok 与 _REMOTE_NEW
        custom_proj = pub_root / "team" / "amy" / "projects" / "demo"
        custom_proj.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(WCTL._check_standalone_root(custom_urp_host, str(custom_proj)))
        self.assertIsNotNone(WCTL._check_standalone_root(custom_urp_host, str(pub_root / "team")))
        self.assertIsNotNone(WCTL._check_standalone_root(custom_urp_host, str(pub_root / "other" / "amy")))
        from labmon import caps as CP
        self.assertIn("LABMON_USER_ROOT_PREFIX=", CP.host_env_sh(custom_urp_host))
        WCOM.queue_root_ok(str(custom_proj), str(pub_root), user_root_prefix=custom_urp_host["user_root_prefix"])

        outside = self.base / "outside_repo"
        outside.mkdir(parents=True, exist_ok=True)
        escape_link = pub_root / "users" / "amy" / "projects" / "escape"
        escape_link.symlink_to(outside)
        with self.assertRaises(ValueError):
            WCOM.queue_root_ok(str(escape_link), str(pub_root))
        escape_custom = pub_root / "team" / "amy" / "projects" / "escape"
        escape_custom.symlink_to(outside)
        with self.assertRaises(ValueError):
            WCOM.queue_root_ok(str(escape_custom), str(pub_root), user_root_prefix=custom_urp_host["user_root_prefix"])

        # 5b. 跨用户符号链接逃逸拦截（users/amy/projects/alias -> users/bob/projects/victim）：worker 与 _REMOTE_NEW 均按真实路径拦 403
        bob_victim = pub_root / "users" / "bob" / "projects" / "victim"
        bob_victim.mkdir(parents=True, exist_ok=True)
        amy_alias = pub_root / "users" / "amy" / "projects" / "alias"
        amy_alias.symlink_to(bob_victim)
        amy_fence = str(pub_root / "users" / "amy" / "projects")
        with self.assertRaises(ValueError):
            WCOM.queue_user_fence_ok(str(amy_alias), amy_fence, require_child=True)
        WCOM.queue_user_fence_ok(str(u_proj), amy_fence, require_child=True)
        from labmon import link as LK
        cmd_sym, stdin_sym = LK.build_ssh_ops_invocation(
            {"id": "pub-gpu", "python": sys.executable, "worker_home": ""},
            "queue_new",
            {
                "root": str(amy_alias), "jobs": "queues/hijack.txt",
                "jobs_text": "", "env_text": "",
                "data_root": str(pub_root), "user_fence": amy_fence, "user_fence_child": True,
            }, with_bundle=True,
        )
        r_sym = subprocess.run(["bash", "-c", cmd_sym], input=stdin_sym, capture_output=True, text=True)
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertEqual(json.loads(r_sym.stdout.strip())["code"], 403)
        self.assertFalse((bob_victim / "queues" / "hijack.txt").exists())
        return u_proj, bob_victim, custom_proj

    def _assert_multiuser_workdisk(self, pub_root, u_proj, bob_victim, custom_urp_host, custom_proj):
        from labmon.worker import common as WCOM

        # 5c. project_dir / project_of 与 WorkDisk.summary 对多用户 users/<账号>/projects/<项目>/ 独立映射不互覆盖
        from labmon.worker import disk as WDISK
        with mock.patch.object(WCOM, "DATA_ROOT", str(pub_root)):
            pd_a = WCOM.project_dir(str(u_proj / "queues"))
            pd_b = WCOM.project_dir(str(bob_victim / "queues"))
            self.assertEqual(pd_a, str(pub_root / "users" / "amy" / "projects" / "pa"))
            self.assertEqual(pd_b, str(pub_root / "users" / "bob" / "projects" / "victim"))
            self.assertEqual(WCOM.project_of(str(u_proj / "queues")), "pa")
            self.assertEqual(WCOM.project_of(str(bob_victim / "queues")), "victim")
        pmap = {pd_a: "proj-a", pd_b: "proj-b"}
        wd = WDISK.WorkDisk("pub-gpu", root=str(pub_root))
        wd.ix = {
            "t": 1700000000.0,
            "units": {
                str(u_proj): {"b": 1000, "m": 1700000000.0, "t": 1700000000.0},
                str(bob_victim): {"b": 2500, "m": 1700000000.0, "t": 1700000000.0},
            },
        }
        wk, _ = wd.summary(pmap)
        self.assertEqual(wk["projects"]["proj-a"]["b"], 1000)
        self.assertEqual(wk["projects"]["proj-b"]["b"], 2500)
        self.assertEqual(wk["projects"]["proj-a"]["dir"], "users/amy/projects/pa")
        self.assertEqual(wk["projects"]["proj-b"]["dir"], "users/bob/projects/victim")

        # 5d. 显式自定义 user_root_prefix（如 <data_root>/team/{user}）下 project_dir / WorkDisk.summary 同样按各自项目根独立映射，不归并为 team/
        bob_team_proj = pub_root / "team" / "bob" / "projects" / "demo2"
        bob_team_proj.mkdir(parents=True, exist_ok=True)
        urp_team = custom_urp_host["user_root_prefix"]
        with mock.patch.object(WCOM, "DATA_ROOT", str(pub_root)), \
                mock.patch.dict(os.environ, {"LABMON_USER_ROOT_PREFIX": urp_team}):
            pd_ta = WCOM.project_dir(str(custom_proj / "queues"))
            pd_tb = WCOM.project_dir(str(bob_team_proj / "queues"))
            self.assertEqual(pd_ta, str(custom_proj))
            self.assertEqual(pd_tb, str(bob_team_proj))
            self.assertEqual(WCOM.project_of(str(custom_proj / "queues")), "demo")
            self.assertEqual(WCOM.project_of(str(bob_team_proj / "queues")), "demo2")
        pmap_t = {pd_ta: "proj-ta", pd_tb: "proj-tb"}
        wd2 = WDISK.WorkDisk("pub-custom", root=str(pub_root))
        wd2.ix = {
            "t": 1700000000.0,
            "units": {
                str(pub_root / "team"): {"b": 0, "m": 1700000000.0, "t": 1700000000.0},
                str(custom_proj): {"b": 1200, "m": 1700000000.0, "t": 1700000000.0},
                str(bob_team_proj): {"b": 3400, "m": 1700000000.0, "t": 1700000000.0},
            },
        }
        wk2, _ = wd2.summary(pmap_t)
        self.assertEqual(wk2["projects"]["proj-ta"]["b"], 1200)
        self.assertEqual(wk2["projects"]["proj-tb"]["b"], 3400)
        self.assertEqual(wk2["projects"]["proj-ta"]["dir"], "team/amy/projects/demo")
        self.assertEqual(wk2["projects"]["proj-tb"]["dir"], "team/bob/projects/demo2")

    def _assert_public_project_init(self, amy, boss, bob, pub_host):
        # 6. workerctl.project_init（本机模拟 SSH 路径）为普通用户与管理员都建到 users/<账号>/projects/<项目>/
        ssh_pub_root = self.base / "ssh_pub_work"
        old_hosts = self.hosts_path.read_text()
        try:
            self.hosts_path.write_text(
                old_hosts + (
                    '\n[[hosts]]\nid = "pub-ssh"\nstandalone = true\n'
                    f'data_root = "{ssh_pub_root}"\n'
                    'users = ["amy", "bob"]\n'
                )
            )
            with mock.patch.object(CF, "share_host", return_value=True):
                rc_u, out_u = WCTL.project_init("pub-ssh", "demo-x", who=amy)
                rc_a, out_a = WCTL.project_init("pub-ssh", "demo-x", who=boss)
            self.assertEqual(rc_u, 0, out_u)
            self.assertEqual(rc_a, 0, out_a)
            self.assertTrue((ssh_pub_root / "users" / "amy" / "projects" / "demo-x" / "queues").is_dir())
            self.assertTrue((ssh_pub_root / "users/boss/projects/demo-x/queues").is_dir())
            self.assertTrue((ssh_pub_root / "envs").is_dir())
            self.assertIn("users/amy/projects/demo-x/", out_u)
            self.assertIn("projects/demo-x/", out_a)
            self.assertIn("users/boss/projects/demo-x/", out_a)
            # bob 越界到 amy 的目录被拦 403
            with self.assertRaises(QCTL.QueueError) as cm_b:
                QCTL.check_user_root_fence(bob, str(ssh_pub_root / "users" / "amy" / "projects" / "demo-x"), host_cfg=pub_host)
            self.assertEqual(cm_b.exception.code, 403)
        finally:
            self.hosts_path.write_text(old_hosts)

    def test_kill_job_single_pool_errors_lease_and_audit(self):
        """#340：单机与共有池定位终止、幂等去重、排队中 409 / 不存在 404 / 离线 409 / 越权 403 / 备节点 409 与审计记录。"""
        amy = self._ident("amy")
        bob = self._ident("bob")
        boss = self._ident("boss", "admin")
        # 给 hosts.toml 补一个共有池 g（含 h2，成员 amy）
        old_hosts_txt = self.hosts_path.read_text()
        self.hosts_path.write_text(
            old_hosts_txt
            + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h2"]\nmembers = ["amy"]\n'
        )
        try:
            snap = self._kill_snapshot()
            # 单机正常终止 + 幂等去重
            r1 = QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["host"], "h1")
            self.assertEqual(r1["pid"], 4242)
            self.assertFalse(r1["requeue"])
            self.assertFalse(r1["dedup"])
            kp1 = self.work_home / "hosts" / "h1" / "kills.json"
            rows1 = json.loads(kp1.read_text())
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows1[0]["name"], "j2")
            self.assertEqual(rows1[0]["pid"], 4242)
            self.assertEqual(rows1[0]["by"], "amy")

            r1_dup = QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
            self.assertTrue(r1_dup["dedup"])
            self.assertEqual(len(json.loads(kp1.read_text())), 1)

            # 共有池自动定位到实际运行主机 h2（带 requeue=True）
            r2 = QCTL.kill_job(amy, "pa", "pool:g", "j_pool", requeue=True, snap=snap)
            self.assertEqual(r2["host"], "h2")
            self.assertEqual(r2["pid"], 5353)
            self.assertTrue(r2["requeue"])
            rows2 = json.loads((self.work_home / "hosts" / "h2" / "kills.json").read_text())
            self.assertEqual(rows2[0]["name"], "j_pool")
            self.assertTrue(rows2[0]["requeue"])

            self._assert_kill_errors(amy, snap, boss, bob)

            # 审计日志核对
            from labmon import records as RC
            evs = RC.records()
            kill_evs = [e for e in evs if e.get("kind") == "kill"]
            self.assertTrue(any(e.get("actor") == "amy" and e.get("host") == "h1" and e.get("name") == "j2" and e.get("requeue") is False for e in kill_evs))
            self.assertTrue(any(e.get("actor") == "amy" and e.get("host") == "h2" and e.get("name") == "j_pool" and e.get("requeue") is True for e in kill_evs))
        finally:
            self.hosts_path.write_text(old_hosts_txt)

    def _kill_snapshot(self):
        snap = {
            "hosts": [
                {
                    "id": "h1", "worker_up": True, "home": str(self.work_home),
                    "status": {
                        "running": [{"project": "pa", "name": "j2", "pid": 4242, "t0": 1730000000.0, "root": str(self.pa_root), "queue": "q1.txt"}],
                        "waiting": [{"project": "pa", "name": "j3", "root": str(self.pa_root), "queue": "q1.txt"}],
                    },
                },
                {
                    "id": "h2", "worker_up": True, "home": str(self.work_home),
                    "status": {
                        "running": [{"project": "pa", "name": "j_pool", "pid": 5353, "t0": 1730000100.0, "root": str(self.pa_root), "queue": "q2.txt"}],
                        "waiting": [],
                    },
                },
                {
                    "id": "h3", "worker_up": False, "error": "ssh timeout", "home": str(self.work_home),
                    "status": {
                        "running": [{"project": "pb", "name": "jb1", "pid": 6464, "t0": 1730000200.0, "root": str(self.pb_root), "queue": "qb.txt"}],
                    },
                },
            ],
            "regs": [],
        }
        return snap

    def _assert_kill_errors(self, amy, snap, boss, bob):
        # 排队中任务回 409 并指引 queue rm
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(amy, "pa", "h1", "j3", snap=snap)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("queue rm", cm.exception.msg)

        # 不存在任务回 404
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(amy, "pa", "h1", "no_such", snap=snap)
        self.assertEqual(cm.exception.code, 404)

        # 目标主机离线 / worker 未运行回 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(boss, "pb", "h3", "jb1", snap=snap)
        self.assertEqual(cm.exception.code, 409)

        # 普通用户越权终止他人项目或无权主机/池回 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(bob, "pa", "h2", "j_pool", snap=snap)
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(amy, "pa", "h3", "jb1", snap=snap)
        self.assertEqual(cm.exception.code, 403)

        # 备用节点拒绝 409
        with mock.patch.object(LS, "primary", return_value=False):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
            self.assertEqual(cm.exception.code, 409)

    def test_worker_add_shared_home_scope(self):
        # h2 和 h3 同盘，h1 在另一块盘。只有 h3 登记了这条清单。
        second = self.base / "other" / "labmon"
        self.hosts_path.write_text(self.hosts_path.read_text().replace(
            f'worker_home = "{self.work_home}"', f'worker_home = "{second}"', 1))
        self.snap["regs"] = [{"host": "h3", "home": str(self.work_home), "queues": [
            {"root": str(self.pa_root), "jobs": "q2.txt", "project": "pb"},
        ]}]
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        body = {"project": "pa", "host": "h2", "args": [str(self.pa_root), "q2.txt"]}
        with mock.patch.object(SV.W, "run_out", return_value=(0, "ok")) as run:
            code, _, raw = fixtures.memory_request("/api/worker/add", self.amy_tok, body=body)
            self.assertEqual(code, 403, raw)
            # 随机临时目录名可能包含 pb，只去掉开头的目录前缀。
            error = json.loads(raw)["error"].removeprefix(WP.norm_path(self.base) + "/")
            self.assertNotIn("pb", error)
            run.assert_not_called()
            code, _, raw = fixtures.memory_request("/api/worker/add", self.amy_tok, body=dict(body, host="h1"))
            self.assertEqual(code, 200, raw)
            run.assert_called_once()

    def _queue_http(self):
        """只替换建连，用本地套接字对跑完整 HTTP 报文、鉴权、路由和清单写入。"""
        board = SimpleNamespace(shutdown_ev=threading.Event(), min_client_commit=None, secure=False,
                                overview=SimpleNamespace(wake=threading.Event()))
        server = SimpleNamespace(board=board, entry="lan", secure=False, dport=80, hosts={("localhost", 80)})

        def connect(conn):
            conn.sock, peer = socket.socketpair()
            conn.sock.settimeout(5)

            def serve():
                with peer:
                    SV.Handler(peer, ("127.0.0.1", 0), server)

            thread = threading.Thread(target=serve)
            thread.start()
            self.addCleanup(thread.join)

        self.enterContext(mock.patch.object(http.client.HTTPConnection, "connect", connect))
        self.enterContext(mock.patch.object(CLI.client, "token", return_value=self.amy_tok))
        self.enterContext(mock.patch.object(CLI.client, "servers", return_value=[dict(url="http://localhost", ctx=None)]))
        self.enterContext(mock.patch.object(SV, "log"))

    def test_queue_add_stdin_http(self):
        self._queue_http()
        names = [f"task{i}" for i in range(850)]
        lines = [name + ' | echo ' + '中"\\' * 56 for name in names]
        self.assertGreater(len(json.dumps(lines, ensure_ascii=False).encode()), QCTL.QUEUE_MAX_BYTES)
        data = "\n  # 说明\n".join("  " + line + "  " for line in lines)
        with mock.patch("sys.stdin", io.StringIO(data)), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch.object(CLI.client, "_once", wraps=CLI.client._once) as sent:
            rc = CLI.cmd_queue(["add", "h1", "q1.txt", "--project", "pa", "--stdin", "--json",
                                "--root", str(self.pa_root), "--before", "j2"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertGreater(sent.call_count, 1)
        for call in sent.call_args_list:
            body = call.args[3]
            self.assertLessEqual(len(json.dumps(body, ensure_ascii=False).encode()), QCTL.QUEUE_MAX_BYTES * 3 // 4)
            self.assertEqual((body["root"], body["before"]), (str(self.pa_root), "j2"))
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["added"], names)
        self.assertEqual((reply["total"], reply["before"]), (853, "j2"))
        self.assertIn("[labmon] amy 向 h1 的 q1.txt 追加 850 条任务（插在 j2 前）", reply["out"])
        self.assertEqual(reply["out"].count("[labmon]"), 1)
        actual = (self.pa_root / "q1.txt").read_text().splitlines()
        self.assertEqual(actual, ["# header", "j1 | echo 1", *lines, "j2 | echo 2", "j3 | echo 3"])

    def test_queue_413_http(self):
        self._queue_http()
        path = "/api/queue/add"
        size = QCTL.QUEUE_MAX_BYTES + 4096
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.amy_tok}
        with closing(http.client.HTTPConnection("localhost")) as conn:
            conn.request("POST", path, b"x" * size, headers)
            with conn.getresponse() as resp:
                raw = resp.read()
                self.assertEqual(resp.status, 413)
                self.assertEqual(resp.getheader("Connection"), "close")
                self.assertEqual(int(resp.getheader("Content-Length")), len(raw))
                self.assertEqual(resp.getheader("Content-Type"), "application/json")
                for value in (str(size), str(QCTL.QUEUE_MAX_BYTES), "拆分"):
                    self.assertIn(value, json.loads(raw)["error"])
        # 只声明巨大的长度，客户端不发正文也不先关，服务端应主动结束。
        with closing(http.client.HTTPConnection("localhost")) as conn:
            conn.request("POST", path, headers={**headers, "Content-Length": str(2**40)})
            with conn.sock.dup() as peer, conn.getresponse() as resp:
                self.assertEqual(resp.status, 413)
                self.assertIn(str(2**40), json.loads(resp.read())["error"])
                peer.settimeout(2)
                self.assertEqual(peer.recv(1), b"")
        with self.assertRaises(CLI.client.Failed) as cm:
            CLI.client.call("POST", path, {"lines": ["x" * size]})
        self.assertEqual(cm.exception.code, 413)
        self.assertIn("413", cm.exception.msg)
        self.assertIn("拆分", cm.exception.msg)

    def test_queue_limit_after_login_before_read(self):
        large = b"x" * (QCTL.QUEUE_MAX_BYTES + 1)
        path = "/api/queue/add"
        with mock.patch.object(SV, "log"), mock.patch.object(SV.Handler, "_body", side_effect=AssertionError):
            self.assertEqual(fixtures.memory_request(path, None, body=large)[0], 401)
            with mock.patch.object(LS, "primary", return_value=False):
                self.assertEqual(fixtures.memory_request(path, self.amy_tok, body=large)[0], 409)
            for op in ("add", "rm", "move", "par", "new", "kill", "retry"):
                code, headers, _ = fixtures.memory_request("/api/queue/" + op, self.amy_tok, body=large)
                self.assertEqual((code, headers["Connection"]), (413, "close"), op)

    def test_http_routes_permissions_and_body_limit(self):
        """端到端 HTTP 路由：未登录 401、跨人/跨项目/跨主机 403、超体 413、正常 200。"""
        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        def _post(path: str, payload: dict):
            return post_req(f"{base}{path}", json.dumps(payload).encode())
        try:
            # 未登录 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"{base}/api/queue/ls?project=pa")
            self.assertEqual(cm.exception.code, 401)

            amy_op = bearer_opener(self.amy_tok)
            bob_op = bearer_opener(self.bob_tok)

            self._assert_queue_http_access(amy_op, base, bob_op, _post)

            # 超 256 KiB 请求体 413
            big_payload = {"project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j10 | " + "a" * (QCTL.QUEUE_MAX_BYTES + 100)]}
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/add", big_payload))
            self.assertEqual(cm.exception.code, 413)

            self._assert_standby_rejects_writes(amy_op, _post)
            self._assert_http_kill(amy_op, _post, bob_op)
            self._assert_http_par_and_retry(amy_op, _post, bob_op)
            self._assert_http_new_and_worker_conflict(amy_op, _post)
        finally:
            srv.shutdown()
            srv.server_close()

    def _assert_queue_http_access(self, amy_op, base, bob_op, _post):
        # amy 读取自己项目 200
        with amy_op.open(f"{base}/api/queue/ls?project=pa&host=h1") as r:
            d = json.loads(r.read())
            self.assertTrue(d["ok"])
            self.assertEqual(len(d["queues"]), 1)

        # amy 读取 bob 项目 403
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(f"{base}/api/queue/ls?project=pb")
        self.assertEqual(cm.exception.code, 403)

        # bob 改 amy 项目 403
        with self.assertRaises(urllib.error.HTTPError) as cm:
            bob_op.open(_post("/api/queue/add", {
                "project": "pa", "host": "h2", "jobs": "q2.txt", "lines": ["x1 | echo x"],
            }))
        self.assertEqual(cm.exception.code, 403)

        # amy 改无权主机 h3 403
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/add", {
                "project": "pa", "host": "h3", "jobs": "qb.txt", "lines": ["x1 | echo x"],
            }))
        self.assertEqual(cm.exception.code, 403)

        # amy 正常追加 200
        with amy_op.open(_post("/api/queue/add", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j9 | echo 9"],
        })) as r:
            d = json.loads(r.read())
            self.assertEqual(d["added"], ["j9"])

        # #400：POST /api/queue/move 同清单原子重排 200（把 j9 插到 j2 前）
        with amy_op.open(_post("/api/queue/move", {
            "project": "pa", "from_host": "h1", "from_jobs": "q1.txt",
            "to_host": "h1", "to_jobs": "q1.txt", "names": ["j9"], "before": "j2",
        })) as r:
            d = json.loads(r.read())
            self.assertTrue(d["ok"])
            self.assertTrue(d["reordered"])
            self.assertTrue(d["changed"])
            self.assertEqual(d["moved"], ["j9"])

    def _assert_standby_rejects_writes(self, amy_op, _post):
        # 备用看板拒绝写 409 standby
        with mock.patch.object(LS, "primary", return_value=False):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/add", {
                    "project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j11 | echo 11"],
                }))
            self.assertEqual(cm.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/par", {
                    "project": "pa", "host": "h1", "jobs": "q1.txt", "par": 2,
                }))
            self.assertEqual(cm.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/new", {
                    "project": "pa", "host": "h1", "jobs": "q_standby.txt",
                }))
            self.assertEqual(cm.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/kill", {
                    "project": "pa", "host": "h1", "job": "j2",
                }))
            self.assertEqual(cm.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/retry", {
                    "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["j1"],
                }))
            self.assertEqual(cm.exception.code, 409)

    def _assert_http_kill(self, amy_op, _post, bob_op):
        # #340：POST /api/queue/kill 正常 200（池定位与单机）、越权 403
        kill_snap = {
            "hosts": [
                {
                    "id": "h1", "worker_up": True, "home": str(self.work_home),
                    "status": {"running": [{"project": "pa", "name": "j2", "pid": 7788, "t0": 1730000300.0, "root": str(self.pa_root), "queue": "q1.txt"}]},
                },
            ],
            "regs": [],
        }
        with mock.patch.object(SV, "snapshot", return_value=kill_snap):
            with amy_op.open(_post("/api/queue/kill", {
                "project": "pa", "host": "h1", "job": "j2", "requeue": True,
            })) as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertEqual(d["host"], "h1")
                self.assertEqual(d["pid"], 7788)
                self.assertTrue(d["requeue"])
            with self.assertRaises(urllib.error.HTTPError) as cm:
                bob_op.open(_post("/api/queue/kill", {
                    "project": "pa", "host": "h1", "job": "j2",
                }))
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/kill", {
                    "project": "pa", "host": "h3", "job": "jb1",
                }))
            self.assertEqual(cm.exception.code, 403)

    def _assert_http_par_and_retry(self, amy_op, _post, bob_op):
        # #336：POST /api/queue/par 正常 200、越权 403
        with amy_op.open(_post("/api/queue/par", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "par": 2,
        })) as r:
            d = json.loads(r.read())
            self.assertEqual(d["par"], 2)

        # #409：POST /api/queue/retry 正常 200（单条 + all_failed）、越权 403
        st_q1 = self.pa_root / "results" / "_q1"
        st_q1.mkdir(parents=True, exist_ok=True)
        (st_q1 / "j3.failed").write_text("rc=1\n", encoding="utf-8")
        (st_q1 / "j3.rc").write_text("1\n", encoding="utf-8")
        with amy_op.open(_post("/api/queue/retry", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["j3"],
        })) as r:
            d = json.loads(r.read())
            self.assertTrue(d["ok"])
            self.assertEqual(d["retried"], ["j3"])
        self.assertFalse((st_q1 / "j3.failed").exists())
        self.assertFalse((st_q1 / "j3.rc").exists())
        with amy_op.open(_post("/api/queue/retry", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "all_failed": True,
        })) as r:
            d = json.loads(r.read())
            self.assertTrue(d["ok"])
            self.assertEqual(d["retried"], [])
            self.assertIn("没有可重跑的失败任务", d["out"])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            bob_op.open(_post("/api/queue/retry", {
                "project": "pa", "host": "h1", "jobs": "q1.txt", "all_failed": True,
            }))
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/retry", {
                "project": "pa", "host": "h3", "jobs": "qb.txt", "all_failed": True,
            }))
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            bob_op.open(_post("/api/queue/par", {
                "project": "pa", "host": "h2", "jobs": "q2.txt", "par": 2,
            }))
        self.assertEqual(cm.exception.code, 403)

    def _assert_http_new_and_worker_conflict(self, amy_op, _post):
        # #336：POST /api/queue/new 正常 200、越权主机 403
        with mock.patch.object(A, "worker", return_value={"rc": 0, "out": "ok\n", "err": ""}):
            with amy_op.open(_post("/api/queue/new", {
                "project": "pa", "host": "h1", "jobs": "q_http.txt", "par": 2, "env_from": "q1.txt",
            })) as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertEqual(d["par"], 2)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/new", {
                    "project": "pa", "host": "h3", "jobs": "q_forbid.txt",
                }))
            self.assertEqual(cm.exception.code, 403)

        # POST /api/worker/add 远端返回状态目录冲突时转为 HTTP 409（#314）
        dup_msg = "状态目录 /data/state 已被主机 h1 上登记的 /data/q1.txt 用着：请修改清单旁 .env 中的 QUEUE_STATE\n"
        with mock.patch.object(SV.W, "run_out", return_value=(2, dup_msg)):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/worker/add", {
                    "project": "pa", "host": "h1", "args": [str(self.pa_root), "q2.txt"],
                }))
            self.assertEqual(cm.exception.code, 409)
            err_body = json.loads(cm.exception.read())
            self.assertIn("QUEUE_STATE", err_body["error"])


class QueueCliTest(SmallTest):
    """本机 CLI 参数解析测试（labmon queue ls|add|rm|move）。"""

    def _stdin(self, text):
        with mock.patch("sys.stdin", io.StringIO(text)), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            rc = CLI.cmd_queue(["add", "h1", "q.txt", "--project", "pa", "--stdin", "--json"])
        return rc, out.getvalue(), err.getvalue()

    def test_oversized_line_stops_before_first_write(self):
        line = 'big | echo ' + '\\' * (QCTL.QUEUE_MAX_BYTES // 2)
        size = len(json.dumps(dict(project="pa", host="h1", jobs="q.txt", lines=[line])).encode())
        with mock.patch.object(CLI, "_call", return_value={}) as call:
            rc, out, err = self._stdin("first | echo " + "x" * 200000 + "\n# 忽略\n\n" + line)
        self.assertEqual(call.call_count, 0)
        self.assertEqual((rc, out), (3, ""))
        for word in ("第 4 行", str(size), str(QCTL.QUEUE_MAX_BYTES)):
            self.assertIn(word, err)

    def test_queue_add_byte_boundaries(self):
        fields = dict(project="pa", host="h1", jobs="q.txt", root='目录\\"', before="anchor")
        first, second = 'one | echo 中"\\', "two | echo "
        def size(*lines):
            return len(json.dumps(dict(fields, lines=lines), ensure_ascii=False).encode("utf-8"))
        second += "x" * (cli_contract.QUEUE_CHUNK_BYTES - size(first, second))
        rows = [(1, first), (2, second)]
        self.assertEqual(cli_contract.queue_add_chunks(fields, rows), [(0, 2)])
        rows[1] = (2, second + "x")
        self.assertEqual(cli_contract.queue_add_chunks(fields, rows), [(0, 1), (1, 2)])
        exact = first + "x" * (QCTL.QUEUE_MAX_BYTES - size(first))
        self.assertEqual(cli_contract.queue_add_chunks(fields, [(1, exact), (2, first)]), [(0, 1), (1, 2)])
        with self.assertRaisesRegex(ValueError, str(QCTL.QUEUE_MAX_BYTES + 1)):
            cli_contract.queue_add_chunks(fields, [(1, exact + "x")])

    def test_queue_add_line_colab_summary(self):
        lines = [f"t{i} | echo " + "x" * (QCTL.QUEUE_MAX_BYTES // 2) for i in range(2)]
        replies = [dict(ok=True, host="colab:demo", jobs="q.txt", backend="colab_pool", added=[n],
                        target_blocks={n: "缺卡"}, job_ids={n: i + 1}, total=i + 5, out=f"已追加\n{n} 暂无法开卡，缺卡\n")
                   for i, n in enumerate(("t0", "t1"))]
        args = ["add", "colab:demo", "q.txt", "--project", "pa", "--json", "--line", lines[0], "--line", lines[1]]
        with mock.patch.object(CLI, "_call", side_effect=replies) as sent, mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(CLI.cmd_queue(args), 0)
        self.assertEqual([c.args[2]["lines"] for c in sent.call_args_list], [[line] for line in lines])
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["job_ids"], {"t0": 1, "t1": 2})
        self.assertEqual(reply["target_blocks"], {"t0": "缺卡", "t1": "缺卡"})
        self.assertEqual(reply["total"], 6)
        self.assertIn("追加 2 条任务", reply["out"])
        self.assertEqual(reply["out"].count("暂无法开卡"), 2)

    def test_queue_add_combines_lease_warnings(self):
        replies = []
        for name in ("first", "second"):
            task = dict(name=name, kind="long", force=False, cutoff_ts=1700000000, multiple=False, limit_s=3600, duration_s=7200)
            replies.append(dict(ok=True, host="h1", jobs="q.txt", added=[name], out="已追加\n",
                                warnings=[dict(kind="long", count=1, tasks=[task], message="超时")]))
        text = "\n".join(f"{name} | echo " + "x" * (QCTL.QUEUE_MAX_BYTES // 2) for name in ("first", "second"))
        with mock.patch.object(CLI, "_call", side_effect=replies):
            rc, out, err = self._stdin(text)
        self.assertEqual((rc, err), (0, ""))
        warning, = json.loads(out)["warnings"]
        self.assertEqual(warning["count"], 2)
        self.assertEqual([row["name"] for row in warning["tasks"]], ["first", "second"])
        self.assertIn("共 2 项", warning["message"])

    def test_queue_add_invalid_receipt_stops(self):
        with mock.patch.object(CLI, "_call", return_value=dict(ok=True, added=[])) as call:
            rc, out, err = self._stdin("\n".join(f"t{i} | true" for i in range(QCTL.MAX_BATCH_LINES + 1)))
        self.assertEqual((rc, out, call.call_count), (3, "", 1))
        self.assertIn("追加回执", err)
        self.assertIn("已提交 0 块", err)

    def test_413_drain_limits(self):
        handler = object.__new__(SV.Handler)
        handler.path = "/api/queue/add"
        handler.connection = mock.Mock()
        handler._json = mock.Mock()
        handler.rfile = io.BytesIO(b"x" * (SV._DRAIN_MAX_BYTES + 1))
        handler._too_large("队列操作", 2**40, QCTL.QUEUE_MAX_BYTES)
        self.assertEqual(handler.rfile.tell(), SV._DRAIN_MAX_BYTES)
        with util.freeze_monotonic() as clock:
            def trickle(size):
                clock.advance(SV._DRAIN_TIMEOUT)
                return b"x"
            handler.rfile = mock.Mock()
            handler.rfile.read1.side_effect = trickle
            handler._too_large("队列操作", 2**40, QCTL.QUEUE_MAX_BYTES)
            handler.rfile.read1.assert_called_once()
            self.assertLessEqual(handler.connection.settimeout.call_args.args[0], SV._DRAIN_TIMEOUT)

    def test_queue_add_partial_failure(self):
        lines = [f"t{i} | echo 1" for i in range(1001)]
        first = dict(ok=True, added=[f"t{i}" for i in range(500)], out="成功\n")
        with mock.patch.object(CLI.client, "call", side_effect=[first, CLI.client.Failed(409, "任务重名")]) as call:
            rc, out, err = self._stdin("# 注释\n" + "\n".join(lines))
        self.assertEqual((rc, out, call.call_count), (3, "", 2))
        self.assertEqual(call.call_args.args[2]["lines"], lines[500:1000])
        for word in ("3 块", "1001 条", "已提交 1 块", "500 条", "2–501", "第 2 块", "502–1001", "任务重名"):
            self.assertIn(word, err)

    def test_queue_add_connection_lost(self):
        win = OSError("WinError 10053")
        win.winerror = 10053
        line = "job | echo " + "a" * (QCTL.QUEUE_MAX_BYTES * 3 // 4)
        with mock.patch.object(CLI.client, "token", return_value=None), \
                mock.patch.object(CLI.client.dist, "version", return_value="test"), \
                mock.patch.object(CLI.client, "servers", return_value=[dict(url="http://localhost", ctx=None)] * 2), \
                mock.patch.object(CLI.client, "opener") as opener:
            for exc in (ConnectionResetError(), ConnectionAbortedError(), BrokenPipeError(), win, urllib.error.URLError(win)):
                op = mock.Mock()
                op.open.side_effect = exc
                opener.return_value = op
                rc, out, err = self._stdin(line)
                op.open.assert_called_once()
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("连接中断", err)
                self.assertIn("请求体", err)
                self.assertNotIn("WinError", err)

    def test_ls_display_flags(self):
        from labmon import colabpool

        cmd = "run | " + "x" * 200
        rows = [dict(status=s, line=cmd if s == "running" else s) for s in ("running", "done", "failed", "pending", "verify")]
        queue = dict(host="colab:demo", pool="colab:demo", backend="colab_pool", root="/demo", jobs="q.txt", rows=rows,
                     counts=dict(total=5, running=1, done=1, failed=1, pending=1, verify=1))

        def call(method, path):
            handler = object.__new__(SV.Handler)
            handler.path = path
            handler._json = mock.Mock()
            with mock.patch.object(SV, "snapshot", return_value={}), mock.patch.object(colabpool, "queue_ls", return_value=[queue]):
                handler._get_queue_ls(mock.Mock(), "/api/queue/ls")
            code, result = handler._json.call_args.args
            self.assertEqual(code, 200)
            return result

        def output(*options):
            with mock.patch.object(CLI, "_call", side_effect=call), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(CLI.cmd_queue(["ls", "--project", "pa", "--host", "colab:demo", *options]), 0)
                return out.getvalue()

        brief = output()
        for value in ("[failed]", "[pending]", "[verify]", "已完成 1 条", "--all", "[running] " + cmd[:159] + "…"):
            self.assertIn(value, brief)
        self.assertNotIn("[done]", brief)
        self.assertNotIn(cmd, output("--all"))
        self.assertIn("[done]", output("--all"))
        self.assertIn(cmd, output("--full"))
        self.assertNotIn("[done]", output("--full"))
        payload = json.loads(output("--json"))
        self.assertEqual(payload["queues"], [queue])
        self.assertEqual(payload["out"], output("--all", "--full"))

    def test_worker_progress_overwrites_before_tail(self):
        from labmon.worker import ops

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "q.txt").write_text("job | echo 1\n")
        logs = root / "results/_logs"
        logs.mkdir(parents=True)
        (logs / "job.log").write_bytes(b"old\nerror\r\n" + b"10%\r" * 300 + b"100%\r  \r\n\nend")
        result = ops.op_job_log(dict(root=str(root), jobs="q.txt", job="job", lines=4))
        self.assertEqual(result["lines"], ["error", "100%", "", "end"])

    def _retry_http(self, status, raw, *args):
        resp = mock.MagicMock(status=status, headers={})
        resp.read.return_value = raw
        op = mock.MagicMock()
        op.open.return_value.__enter__.return_value = resp
        with mock.patch.object(CLI.client, "token", return_value=None), \
                mock.patch.object(CLI.client.dist, "version", return_value="test"), \
                mock.patch.object(CLI.client, "servers", return_value=[dict(url="https://example.invalid", ctx=None)] * 2), \
                mock.patch.object(CLI.client, "opener", return_value=op), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            rc = CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", *args])
        op.open.assert_called_once()
        return rc, out.getvalue(), err.getvalue()

    def test_retry_http_requires_success_receipt(self):
        old = dict(ok=True, out="重跑完成\n", retried=["j"])
        incomplete = dict(old, retry_seq=1, state_id="a" * 24)
        current = dict(incomplete, state_dir="/s", previous_mtimes={"j": 1.0})
        pool = dict(old, backend="colab_pool", retried_attempts={"j": dict(attempt_id=None, end_ts=None)})
        invalid = [dict(old, ok=1), dict(old, error="失败"), dict(old, maybe=True), dict(old, out=""),
                   dict(old, retried=["x"]), dict(old, retried=[]), dict(old, retried=["j", "j"]),
                   dict(current, retry_seq=None), dict(current, initial_ids={"j": "b" * 24}),
                   incomplete, dict(incomplete, previous_mtimes={"j": 1.0}), dict(pool, retried_attempts={}),
                   dict(pool, retried_attempts={"j": dict(attempt_id=None, end_ts=True)})]
        for raw in (b"", b"bad", b"[]", b"{}", b'{"ok":false,"ok":true,"retried":["j"],"out":"ok"}',
                    *(json.dumps(d).encode() for d in invalid)):
            with self.subTest(raw=raw):
                rc, out, err = self._retry_http(200, raw, "--job", "j", "--json")
                self.assertEqual((rc, out), (3, ""))
                self.assertIn("核对清单", err)
        for reply in (old, current, pool, dict(pool, retried_attempts={"j": dict(attempt_id="a", end_ts=100)})):
            self.assertEqual(self._retry_http(200, json.dumps(reply).encode(), "--job", " j "), (0, old["out"], ""))
        empty = dict(old, retried=[], out="没有失败任务\n")
        self.assertEqual(self._retry_http(200, json.dumps(empty).encode(), "--all-failed"), (0, empty["out"], ""))

    def test_retry_ambiguous_standby_never_redispatches(self):
        for raw in (b'{"standby":1}', b'{"standby":false,"standby":true}', b'{"standby":true,"maybe":true}',
                    b'{"standby":true,"ok":true,"retried":["j"]}'):
            with self.subTest(raw=raw):
                code, _, err = self._retry_http(409, raw, "--job", "j")
                self.assertEqual(code, 3)
                self.assertIn("核对", err)

    def test_retry_redirect_cannot_replay_after_followup_connection_failure(self):
        from email.message import Message
        import urllib.request
        import urllib.error

        for status in (301, 302, 303, 307, 308):
            seen = []
            def respond(req):
                seen.append(req.get_method())
                if req.get_method() != "POST":
                    raise urllib.error.URLError(ConnectionRefusedError())
                headers = Message()
                headers["Location"] = "/other"
                res = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, status)
                res.msg = "跳转"
                return res
            servers = [dict(url="http://example.invalid", ctx=None)] * 2
            with mock.patch.object(CLI.client, "servers", return_value=servers), \
                    mock.patch.object(CLI.client, "token", return_value=None), \
                    mock.patch.object(CLI.client.dist, "version", return_value="test"), \
                    mock.patch.object(urllib.request.HTTPHandler, "http_open", side_effect=respond):
                with self.assertRaisesRegex(CLI.client.Failed, "核对"):
                    CLI.client.call("POST", "/api/queue/retry", {"names": ["j"]}, patience=0)
            self.assertEqual(seen, ["POST"])

    def test_retry_requires_boolean_all_failed(self):
        for flag in ("false", "true", 1, []):
            with mock.patch.object(SV.QCTL, "retry_jobs", return_value={}) as retry:
                with self.assertRaises(U.Denied):
                    SV.Handler._api_queue_retry(mock.Mock(), "", dict(project="p", host="h", jobs="q", all_failed=flag), mock.Mock())
                retry.assert_not_called()

    def test_retry_real_standby_can_fail_over(self):
        replies = [(409, dict(standby=True, error="备用"), {}), (200, dict(ok=True, retried=[], out="空\n"), {})]
        with mock.patch.object(CLI.client, "token", return_value=None), \
                mock.patch.object(CLI.client, "servers", return_value=[{"url": "a"}, {"url": "b"}]), \
                mock.patch.object(CLI.client, "_once", side_effect=replies) as call, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", "--all-failed"]), 0)
        self.assertEqual(out.getvalue(), "空\n")
        self.assertEqual([c.args[0]["url"] for c in call.call_args_list], ["a", "b"])

    def test_parse_queue_target(self):
        self.assertEqual(CLI.parse_queue_target("29:jobs.txt"), ("29", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("29:sub/jobs.txt"), ("29", "sub/jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:jobs.txt"), ("pool", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:gpu1:jobs.txt"), ("pool:gpu1", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:gpu1:sub/jobs.txt"), ("pool:gpu1", "sub/jobs.txt"))
        for bad in ("", "no_colon", ":jobs.txt", "29:", "pool:"):
            with self.assertRaises(ValueError):
                CLI.parse_queue_target(bad)

    def test_joint_cli(self):
        with mock.patch.object(CLI, "_call", return_value={"ok": True, "out": ""}) as call:
            for host in ("pool", "pool:pool", "pool:A"):
                self.assertEqual(CLI.cmd_queue(["new", host, "batch.txt", "--project", "demo"]), 0)
                body = call.call_args.args[2]
                self.assertEqual(body["host"], host)
                self.assertNotIn("pools", body)
                self.assertNotIn("auto_expand", body)
            for pools in ("auto", "A,B"):
                self.assertEqual(CLI.cmd_queue(["new", "domain", "batch.txt", "--project", "demo", "--pools", pools, "--par", "2"]), 0)
                self.assertEqual(call.call_args.args[2]["pools"], pools)
            self.assertEqual(CLI.cmd_queue(["ls", "domain", "--project", "demo"]), 0)
            self.assertIn("host=domain", call.call_args.args[1])

    def test_joint_worker_cli(self):
        with mock.patch.object(CLI.dist, "version", return_value="test"):
            parser = CLI._main_parser()
        with mock.patch.object(CLI.client, "run", return_value=0) as run:
            for host in ("pool", "pool:pool", "pool:A"):
                args = parser.parse_args(["worker", "add", host, "/shared/demo", "batch.txt", "--project", "demo"])
                self.assertEqual(CLI._cmd_worker(parser, args), 0)
                body = run.call_args.args[2]
                self.assertEqual(body["host"], host)
                self.assertNotIn("pools", body)
                self.assertNotIn("auto_expand", body)
            for cmd, flags, field, value in (("add", ["--pools", "A,B"], "pools", "A,B"), ("fit", ["--list"], "list", True)):
                args = parser.parse_args(["worker", cmd, "domain", "/shared/demo", "batch.txt", "--project", "demo", *flags])
                self.assertEqual(CLI._cmd_worker(parser, args), 0)
                verb, path, body = run.call_args.args
                self.assertEqual((verb, path, body[field]), ("POST", "/api/worker/" + cmd, value))
                self.assertEqual(body["args"], ["/shared/demo", "batch.txt"])

    def test_cmd_queue_calls(self):
        calls = []

        def fake_call(method, path, body=None, **_kw):
            calls.append((method, path, body))
            if path == "/api/queue/retry":
                return {"ok": True, "out": "OK\n", "retried": body.get("names", [])}
            return {"ok": True, "out": "OK\n"}

        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["ls", "--project", "pa", "--host", "29", "--jobs", "q.txt"]), 0)
            self.assertEqual(CLI.cmd_queue(["add", "pool:gpu", "q.txt", "--project", "pa", "--line", "j1 | echo 1", "--before", "j0"]), 0)
            self.assertEqual(CLI.cmd_queue(["rm", "29", "q.txt", "--project", "pa", "--job", "j1", "--job", "j2"]), 0)
            self.assertEqual(CLI.cmd_queue([
                "move", "--project", "pa",
                "--from", "pool:gpu:q1.txt", "--to", "29:q2.txt",
                "--job", "j1", "--before", "j2",
            ]), 0)

        self.assertEqual(calls[0][0], "GET")
        self.assertIn("/api/queue/ls?", calls[0][1])
        self.assertIn("project=pa", calls[0][1])
        self.assertEqual(calls[1], ("POST", "/api/queue/add", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "lines": ["j1 | echo 1"], "before": "j0",
        }))
        self.assertEqual(calls[2], ("POST", "/api/queue/rm", {
            "project": "pa", "host": "29", "jobs": "q.txt", "names": ["j1", "j2"],
        }))
        self.assertEqual(calls[3], ("POST", "/api/queue/move", {
            "project": "pa", "from_host": "pool:gpu", "from_jobs": "q1.txt",
            "to_host": "29", "to_jobs": "q2.txt", "names": ["j1"], "before": "j2",
        }))

        self._assert_stdin_and_queue_options(calls, fake_call)
        self._assert_kill_and_retry_arguments(calls, fake_call)

    def _assert_stdin_and_queue_options(self, calls, fake_call):
        # --stdin 模式
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call), \
             mock.patch("sys.stdin", io.StringIO("# comment\n\nj1 | echo 1\nj2 | echo 2\n")):
            self.assertEqual(CLI.cmd_queue(["add", "29", "q.txt", "--project", "pa", "--stdin"]), 0)
        self.assertEqual(calls[0][2]["lines"], ["j1 | echo 1", "j2 | echo 2"])

        # #336：par 与 new 子命令
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["par", "29", "q.txt", "3", "--project", "pa", "--root", "/data/pa"]), 0)
            self.assertEqual(CLI.cmd_queue([
                "new", "pool:gpu", "queues/gpu2.txt",
                "--env-from", "q.txt", "--par", "4", "--root", "/data/pa", "--project", "pa", "--stop", "term",
            ]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/par", {
            "project": "pa", "host": "29", "jobs": "q.txt", "par": 3, "root": "/data/pa",
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/new", {
            "project": "pa", "host": "pool:gpu", "jobs": "queues/gpu2.txt", "par": 4,
            "env_from": "q.txt", "root": "/data/pa", "stop": "term",
        }))

    def _assert_kill_and_retry_arguments(self, calls, fake_call):
        # #340：kill 子命令
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["kill", "29", "j_stuck", "--project", "pa"]), 0)
            self.assertEqual(CLI.cmd_queue(["kill", "pool:gpu", "j_stuck", "--project", "pa", "--requeue", "--root", "/data/pa"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/kill", {
            "project": "pa", "host": "29", "job": "j_stuck",
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/kill", {
            "project": "pa", "host": "pool:gpu", "job": "j_stuck", "requeue": True, "root": "/data/pa",
        }))

        # #409：retry 子命令（--job / --all-failed / 互斥校验）
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", "--job", "j1", "--job", "j2"]), 0)
            self.assertEqual(CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--all-failed", "--root", "/data/pa"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "29", "jobs": "q.txt", "names": ["j1", "j2"],
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "all_failed": True, "root": "/data/pa",
        }))
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa"])
        self.assertEqual(cm.exception.code, 2)
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", "--job", "j1", "--all-failed"])
        self.assertEqual(cm.exception.code, 2)
        # #581：--force 只和 --job 一起用，透传 force
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--job", "j1", "--force"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "names": ["j1"], "force": True,
        }))
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--all-failed", "--force"])
        self.assertEqual(cm.exception.code, 2)


class QueueRetryTest(LargeTest):
    """#409：labmon queue retry 受控重跑失败任务（SSH / pool:<id> / 出站 Agent / 休眠唤醒 / 权限围栏 / 4 处文案）。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.prev_state = os.environ.get("LABMON_STATE")
        self.prev_hosts = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_STATE"] = str(self.root / "state")
        self.hosts_path = self.root / "hosts.toml"
        os.environ["LABMON_HOSTS"] = str(self.hosts_path)

        self.work_home = self.root / "wh"
        self.pa_root = self.root / "users" / "amy" / "projects" / "pa"
        self.pa_root.mkdir(parents=True)
        self.st_dir = self.pa_root / "results" / "_queue"
        self.st_dir.mkdir(parents=True)

        self.q_file = self.pa_root / "q1.txt"
        self.q_file.write_text(
            "j_done | echo done\n"
            "j_run | echo run\n"
            "j_fail1 | echo fail1\n"
            "j_fail2 | echo fail2\n"
            "j_pend | echo pend\n",
            encoding="utf-8",
        )
        (self.st_dir / "j_done.done").write_text("", encoding="utf-8")
        (self.st_dir / "current").write_text("j_run 12345 2026-12-03 10:00:00 h1\n", encoding="utf-8")
        (self.st_dir / "j_fail1.failed").write_text("rc=1\n", encoding="utf-8")
        (self.st_dir / "j_fail1.rc").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_fail2.failed").write_text("rc=137\n", encoding="utf-8")

        self.hosts_path.write_text(
            f'[[hosts]]\nid = "h1"\nssh = "fake-h1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\nusers = ["amy"]\n\n'
            f'[[hosts]]\nid = "ag1"\ntransport = "agent"\nstandalone = true\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}_ag"\ndata_root = "{self.root}"\nusers = ["amy"]\n\n'
            f'[pools.gpu]\nhosts = ["h1"]\nmembers = ["amy"]\n'
            f'user_root_prefix = "{self.root}/users/{{user}}"\n',
            encoding="utf-8",
        )
        self.snap = {
            "hosts": [{"id": "h1", "worker_up": True, "home": str(self.work_home), "status": {}}],
            "regs": [
                {"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": False}]},
                {"host": "pool:gpu", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": True}]},
                {"host": "ag1", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": False}]},
            ],
        }
        self.amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")

        def _local_ssh(_h, remote, stdin="", timeout=None):
            p = subprocess.run(remote, shell=True, input=stdin, text=True, capture_output=True, timeout=timeout or 15)
            return p.returncode, p.stdout + p.stderr
        self._ssh = _local_ssh

    def tearDown(self):
        if self.prev_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self.prev_state
        if self.prev_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self.prev_hosts
        self.td.cleanup()

    def test_committed_retry_preserves_receipt_after_local_state_error(self):
        body = dict(project="pa", host="h1", jobs="q1.txt", names=["j_fail1"])
        for error in (OSError("只读"), ValueError("历史损坏")):
            handler, project = mock.Mock(), mock.Mock()
            handler.board.projects = {"pa": project}
            result = dict(ok=True, retried=["j_fail1"], out="已重跑\n", audit_warning="请补录")
            with mock.patch.object(SV.QCTL, "retry_jobs", return_value=result) as retry, \
                    mock.patch.object(SV.WT, "reset_retried", side_effect=error), mock.patch.object(SV, "log"):
                SV.Handler._api_queue_retry(handler, "", body, self.amy)
            retry.assert_called_once()
            project.wake.set.assert_called_once()
            handler.board.overview.wake.set.assert_called_once()
            code, data = handler._json.call_args.args
            self.assertEqual(code, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["audit_warning"], "请补录")
            self.assertIn("已生效", data["state_warning"])
            with mock.patch.object(CLI.client, "call", return_value=data), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err, mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(CLI.cmd_queue(["retry", "h1", "q1.txt", "--project", "pa", "--job", "j_fail1"]), 0)
                self.assertIn(data["state_warning"], err.getvalue())
                self.assertIn("请补录", err.getvalue())

    def test_retry_ssh_single_and_utime_wakeup(self):
        # 模拟休眠 3 天的清单文件，重跑后删 .failed/.rc 且 mtime 变化以唤醒 worker
        # 同时验证 .env 使用 `export QUEUE_STATE=...` 时 SSH 路径复用唯一 parse_dotenv 解析
        custom_st = self.pa_root / "results" / "custom_st"
        custom_st.mkdir(parents=True, exist_ok=True)
        (self.pa_root / "q_exp.txt").write_text("j_e1 | echo e1\n", encoding="utf-8")
        (self.pa_root / "q_exp.env").write_text('export QUEUE_STATE="results/custom_st"\n', encoding="utf-8")
        (custom_st / "j_e1.failed").write_text("rc=1\n", encoding="utf-8")
        (custom_st / "j_e1.rc").write_text("1\n", encoding="utf-8")
        exp_snap = {
            "hosts": self.snap["hosts"],
            "regs": [{"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q_exp.txt", "project": "pa", "pool": False}]}],
        }
        res_exp = QCTL.retry_jobs(self.amy, "pa", "h1", "q_exp.txt", ["j_e1"], snap=exp_snap, ssh_fn=self._ssh)
        self.assertTrue(res_exp["ok"])
        self.assertEqual(res_exp["retried"], ["j_e1"])
        self.assertFalse((custom_st / "j_e1.failed").exists())
        self.assertFalse((custom_st / "j_e1.rc").exists())

        old_ts = time.time() - 3 * 86400
        os.utime(self.q_file, (old_ts, old_ts))
        sig_before = WP.file_sig(str(self.q_file))

        res = QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_fail1"], snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried"], ["j_fail1"])
        self.assertFalse((self.st_dir / "j_fail1.failed").exists())
        self.assertFalse((self.st_dir / "j_fail1.rc").exists())
        self.assertTrue((self.st_dir / "j_fail2.failed").exists())
        self.assertTrue((self.st_dir / "j_done.done").exists())
        self.assertNotEqual(WP.file_sig(str(self.q_file)), sig_before)

        # 审计日志记 action="retry"
        from labmon import records as RC
        ev_rows = list(reversed(RC.records()))
        retry_evs = [r for r in ev_rows if r.get("kind") == "queue_edit" and r.get("action") == "retry"]
        self.assertEqual(len(retry_evs), 2)
        self.assertEqual(retry_evs[-1]["jobs"], ["j_fail1"])

    def test_retry_all_failed_pool_and_empty_noop(self):
        # 经 pool:gpu 路由执行 --all-failed，仅重跑两个失败任务，跳过 done/running/pending
        res = QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried"], ["j_fail1", "j_fail2"])
        self.assertFalse((self.st_dir / "j_fail1.failed").exists())
        self.assertFalse((self.st_dir / "j_fail2.failed").exists())
        self.assertTrue((self.st_dir / "j_done.done").exists())

        # 再次 --all-failed 无失败任务时返回 200 清晰提示且不新增审计
        from labmon import records as RC
        before_n = len(RC.records())
        res2 = QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["retried"], [])
        self.assertIn("没有可重跑的失败任务", res2["out"])
        self.assertEqual(len(RC.records()), before_n)

    def test_retry_rejections_and_cycle_check(self):
        # 参数互斥 / 空参数 → 400
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", [], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_fail1"], all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)

        # 不在清单中 → 404
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_ghost"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 404)

        # 运行中 → 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_run"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 已完成 .done → 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_done"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 未失败（pending）→ 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 恢复待跑后成环 → 400 且不删 .failed
        q_cyc = self.pa_root / "q_cyc.txt"
        q_cyc.write_text("j_a | echo a # after=j_b\nj_b | echo b\n", encoding="utf-8")
        (self.st_dir / "j_a.failed").write_text("rc=1\n", encoding="utf-8")
        cyc_snap = {
            "hosts": self.snap["hosts"],
            "regs": [{"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q_cyc.txt", "project": "pa", "pool": False}]}],
        }
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q_cyc.txt", ["j_a"], snap=cyc_snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("依赖成环", cm.exception.msg)
        self.assertTrue((self.st_dir / "j_a.failed").exists())

    def test_retry_ambiguous_result_never_redispatches_and_wakes(self):
        from labmon import agent as AG
        handler = mock.Mock()
        project = mock.Mock()
        handler.board.projects = {"pa": project}
        ssh = dict(id="h1", ssh="fake", worker_home=str(self.work_home))
        agent = dict(id="ag1", transport="agent", standalone=True, data_root=str(self.root))
        for via, result in ((ssh, (255, "中断")), (ssh, (0, "{")), (ssh, ConnectionError()),
                            (agent, {"rc": 255, "error": "超时"}),
                            (agent, {"rc": 1, "data": None})):
            handler.reset_mock()
            project.reset_mock()
            body = dict(project="pa", host=via["id"], jobs="q1.txt", all_failed=True)
            candidates = [ssh, dict(ssh, id="peer")] if via is ssh else [agent]
            with self.subTest(result=result), mock.patch.object(SV, "snapshot", return_value=self.snap), \
                    mock.patch.object(QCTL.W, "via_candidates", return_value=candidates), \
                    mock.patch.object(QCTL.W, "ssh", side_effect=[result, (0, '{"ok":true,"retried":[]}')]) as run, \
                    mock.patch.object(AG, "require_current_bundle", return_value=None), \
                    mock.patch.object(AG, "dispatch", return_value=result) as dispatch:
                with self.assertRaises(QCTL.QueueError) as cm:
                    SV.Handler._api_queue_retry(handler, "", body, self.amy)
                self.assertEqual((cm.exception.code, cm.exception.maybe), (502, True))
                self.assertEqual(run.call_count + dispatch.call_count, 1)
                handler._json.assert_not_called()
                handler.board.overview.wake.set.assert_called_once()
                project.wake.set.assert_called_once()

    def test_retry_cli_dispatch_once(self):
        import sqlite3
        from labmon import agent as AG
        from types import SimpleNamespace

        ssh = dict(id="h1", ssh="fake", worker_home=str(self.work_home))
        agent = dict(id="ag1", transport="agent", standalone=True, data_root=str(self.root))
        partial = dict(ok=False, code=503, error="部分放行")
        incomplete = dict(ok=True, retried=["j_fail1"], retry_seq=1, state_id="a" * 24)
        done = dict(incomplete, state_dir=str(self.st_dir), previous_mtimes={"j_fail1": 1.0})
        wrong_dir = dict(done, initial_ids={"j_fail1": "b" * 24})
        need = '{"need_bundle":true}'
        for host, reply, code in (
            (ssh, (255, ""), 502), (ssh, (2, json.dumps(partial)), 503),
            (ssh, subprocess.TimeoutExpired("ssh", 1), 504), (ssh, (0, json.dumps(done)), 200),
            (ssh, (0, json.dumps(incomplete)), 502), (agent, dict(ok=True, rc=0, data=incomplete), 502),
            (agent, dict(ok=True, rc=0, data=dict(done, previous_mtimes={})), 502),
            (ssh, (0, json.dumps(done) + "\n" + need), 502), (ssh, (0, need + "\n" + json.dumps(done)), 502),
            (ssh, (0, need + "\n" + need), 502), (ssh, (0, '{"need_bundle":1}'), 502),
            (ssh, (0, '{"need_bundle":false,"need_bundle":true}'), 502), (ssh, (0, json.dumps(wrong_dir)), 502),
            (agent, dict(ok=True, rc=0, data=wrong_dir), 502),
            (agent, dict(ok=True, rc=0, error="失败", data=dict(ok=True, retried=[])), 502),
            (agent, dict(ok=False, rc=255), 502), (agent, dict(ok=True, rc=2, data=partial), 502),
            (agent, dict(ok=True, rc=0, data=partial), 502), (agent, dict(ok=True, rc=2, data=done), 502),
            (agent, dict(ok=False, rc=2, data=partial), 503), (agent, dict(ok=True, rc=0, data=done), 200),
        ):
            h = mock.Mock()
            h._matched_route = SimpleNamespace(handler="_api_queue_retry")
            h._api_queue_retry = SV.Handler._api_queue_retry.__get__(h)
            project = mock.Mock()
            h.board.projects = {"pa": project}
            h._json.side_effect = lambda status, data: (status, data, {})

            def request(server, method, path, body, *_):
                h._body.return_value = body
                return SV.Handler._api(h, path, self.amy)

            with self.subTest(reply=reply), mock.patch("labmon.service.log"), mock.patch.object(SV, "snapshot", return_value=self.snap), \
                    mock.patch.object(QCTL.W, "via_candidates", return_value=[host, ssh]), \
                    mock.patch.object(QCTL.W, "ssh", side_effect=[reply, (0, json.dumps(done))]) as run, \
                    mock.patch.object(AG, "require_current_bundle", return_value=None), \
                    mock.patch.object(AG, "dispatch", return_value=reply) as dispatch, \
                    mock.patch.object(QCTL, "log_events", side_effect=sqlite3.OperationalError("忙")), \
                    mock.patch.object(SV.WT, "reset_retried") as reset, \
                    mock.patch.object(CLI.client, "token", return_value=""), \
                    mock.patch.object(CLI.client, "servers", return_value=[{"url": "a"}, {"url": "b"}]), \
                    mock.patch.object(CLI.client, "_once", side_effect=request) as http:
                rc = CLI.cmd_queue(["retry", host["id"], "q1.txt", "--project", "pa", "--all-failed"])
                self.assertEqual((http.call_count, run.call_count + dispatch.call_count), (1, 1))
                status, data = h._json.call_args.args
                self.assertEqual((status, rc), (code, 0 if code == 200 else 3))
                self.assertTrue(data["audit_warning" if code == 200 else "maybe"])
                self.assertEqual(reset.call_count, int(code == 200))
                project.wake.set.assert_called_once()
                h.board.overview.wake.set.assert_called_once()

    def test_cli_lost_reply_does_not_consume_immediate_refailure(self):
        from types import SimpleNamespace
        from labmon.worker import osutil

        handler = mock.Mock()
        handler._matched_route = SimpleNamespace(handler="_api_queue_retry")
        handler._api_queue_retry = SV.Handler._api_queue_retry.__get__(handler)
        handler._json.side_effect = lambda code, data: (code, data, {})
        marker = self.st_dir / "j_fail1.failed"
        submitted = []

        def local(host, remote, stdin="", timeout=None):
            rc, out = self._ssh(host, remote, stdin, timeout)
            reply = json.loads(out)
            if reply.get("need_bundle"):
                return rc, out
            self.assertEqual(rc, 0, out)
            submitted.append(reply["retry_seq"])
            marker.touch()
            return 255, "回执丢失"

        def request(server, method, path, body, *_):
            handler._body.return_value = body
            return SV.Handler._api(handler, path, self.amy)

        with mock.patch.object(SV, "snapshot", return_value=self.snap), \
                mock.patch.object(QCTL.W, "ssh", side_effect=local), \
                mock.patch.object(CLI.client, "token", return_value=""), \
                mock.patch.object(CLI.client, "servers", return_value=[{"url": "a"}, {"url": "b"}]), \
                mock.patch.object(CLI.client, "_once", side_effect=request) as http:
            rc = CLI.cmd_queue(["retry", "h1", "q1.txt", "--project", "pa", "--all-failed"])
        self.assertEqual((rc, http.call_count, submitted), (3, 1, [1]))
        self.assertTrue(marker.exists())
        self.assertEqual(osutil.retry_versions(self.st_dir)["jobs"]["j_fail1"], 1)

    def test_retry_agent_missing_bundle_or_invalid_receipt(self):
        from labmon import agent as AG

        def retry():
            return QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_fail1"], snap=self.snap)

        with mock.patch.object(AG, "_bundle_sha", return_value=None), mock.patch.object(AG, "dispatch") as dispatch:
            with self.assertRaises(QCTL.QueueError) as cm:
                retry()
            self.assertEqual(cm.exception.code, 409)
            dispatch.assert_not_called()
        valid = dict(ok=True, retried=["j_fail1"], state_id="a" * 24, retry_seq=1,
                     state_dir=str(self.st_dir), previous_mtimes={"j_fail1": 1.0})
        with mock.patch.object(AG, "_bundle_sha", return_value="bundle"), \
                mock.patch.object(AG, "_load_state", return_value={"meta": {"worker_sha": "bundle"}}), \
                mock.patch.object(AG, "dispatch") as dispatch:
            for data in ({"ok": True, "retried": ["j_fail1"]}, dict(valid, retry_seq=True), dict(valid, retry_seq=-1),
                         dict(valid, state_id=None), dict(valid, retried="j_fail1"), dict(valid, retried=["wrong"]),
                         dict(valid, state_dir=""), dict(valid, previous_mtimes={"wrong": 1.0}),
                         dict(valid, previous_mtimes={"j_fail1": float("nan")}), dict(valid, previous_mtimes={"j_fail1": True})):
                dispatch.return_value = {"ok": True, "rc": 0, "data": data}
                with self.assertRaises(QCTL.QueueError) as cm:
                    retry()
                self.assertEqual(cm.exception.code, 502)
                self.assertTrue(cm.exception.maybe)
        self.assertTrue((self.st_dir / "j_fail1.failed").exists())

    def test_retry_agent_host_dispatch(self):
        # 出站 HTTPS Agent 主机：真实执行 LabmonAgent.execute_op（兼容 Windows/Linux 文件锁与路径）
        from labmon import agent as AG
        from labmon import labmon_agent as LA
        from labmon.worker import osutil

        ag_wh = Path(str(self.work_home) + "_ag")
        (ag_wh / "worker").mkdir(parents=True, exist_ok=True)
        (ag_wh / "worker" / "__init__.py").write_text("", encoding="utf-8")
        repo_w = Path(__file__).resolve().parent.parent / "labmon" / "worker"
        for fn in ("pure.py", "osutil.py"):
            (ag_wh / "worker" / fn).write_text((repo_w / fn).read_text(encoding="utf-8"), encoding="utf-8")
        ag = LA.LabmonAgent(
            ["https://127.0.0.1:1"], "ag1", "lma_test",
            worker_home=str(ag_wh), data_root=str(self.root),
            interval=5, poll_timeout=1,
        )
        old_ts = time.time() - 3 * 86400
        os.utime(self.q_file, (old_ts, old_ts))
        sig_before = WP.file_sig(str(self.q_file))

        def fake_dispatch(hid, op, spec, *, timeout=None, need_primary=True):
            self.assertEqual(hid, "ag1")
            self.assertEqual(op, "queue_retry")
            self.assertTrue(need_primary)
            return ag.execute_op(op, spec)

        removed_order = []
        real_remove, real_replace = os.remove, os.replace

        def track_replace(src, dst):
            if os.path.basename(src).endswith(".failed"):
                removed_order.append(os.path.basename(src))
            return real_replace(src, dst)

        def track_remove(path):
            removed_order.append(os.path.basename(path))
            return real_remove(path)

        with mock.patch.object(AG, "require_current_bundle", return_value=None), \
             mock.patch.object(AG, "dispatch", side_effect=fake_dispatch), \
             mock.patch.object(LA.os, "replace", side_effect=track_replace), \
             mock.patch.object(LA.os, "remove", side_effect=track_remove):
            res = QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_fail1"], snap=self.snap)
            self.assertTrue(res["ok"])
            self.assertEqual(res["retried"], ["j_fail1"])
            release = osutil.released_name(osutil.retry_versions(self.st_dir), "j_fail1")
            self.assertEqual(removed_order, ["j_fail1.rc", "j_fail1.failed", release])
            self.assertFalse((self.st_dir / "j_fail1.failed").exists())
            self.assertFalse((self.st_dir / "j_fail1.rc").exists())
            self.assertNotEqual(WP.file_sig(str(self.q_file)), sig_before)

            # Agent 侧 --all-failed 与已完成 409 校验
            res_all = QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", all_failed=True, snap=self.snap)
            self.assertEqual(res_all["retried"], ["j_fail2"])
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_done"], snap=self.snap)
            self.assertEqual(cm.exception.code, 409)

            self._assert_agent_retry_fence()

    def _assert_agent_retry_fence(self):
        # Agent 侧目录围栏越权拦截（403）
        outside_root = self.root / "users" / "other" / "projects" / "pa"
        outside_root.mkdir(parents=True, exist_ok=True)
        (outside_root / "q1.txt").write_text("j_fail1 | echo fail\n", encoding="utf-8")
        bad_snap = {
            "hosts": self.snap["hosts"],
            "regs": [{"host": "ag1", "queues": [{"root": str(outside_root), "jobs": "q1.txt", "project": "pa", "pool": False}]}],
        }
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_fail1"], snap=bad_snap)
        self.assertEqual(cm.exception.code, 403)

    def test_retry_hints_unified_and_ephemeral_preserved(self):
        # 核实 4 处失败提示文案：collect.py / waits.py / api.py / worker/deps.py，并保留 ephemeral 分支
        from labmon import waits as W
        from labmon.worker import deps as WD

        # 1. worker/deps.py
        class _Dummy(WD.DepsMixin):
            def __init__(self):
                self.dep_idx = {("pa", "j_pre"): "failed"}
                self.dep_miss = {}
                self.ends = {}
                self.dead = {("pa", "j_pre")}
                self.dep_where = {}
                self.dep_lanes = {}
                self.queues = {}
                self.running = {}
            def local_home(self):
                return False

        st, reason = _Dummy().dep_block({"project": "pa", "name": "j_next", "deps": ["j_pre"]}, time.time())
        self.assertEqual(st, "failed")
        self.assertIn("labmon queue retry", reason)
        self.assertNotIn("删掉它的 .failed", reason)

        # 2. waits.py（常驻走 queue retry，ephemeral 保留产物续跑）
        psnap = {
            "id": "pa", "hosts": [{"id": "29", "label": "29"}, {"id": "colab1", "label": "Colab"}],
            "lanes": [
                {"id": "l1", "label": "车道 1", "host": "29", "queue": "jobs.txt", "state_dir": "/r/s", "logs_dir": "/r/l"},
                {"id": "l2", "label": "Colab", "host": "colab1", "type": "ephemeral"},
            ],
            "jobs": [
                {"id": "j1", "lane": "l1", "status": "failed", "end_ts": 1730000000},
                {"id": "je", "lane": "l2", "status": "failed", "end_ts": 1730000000, "artifact_dir": "/drive/run1"},
            ],
        }
        s1 = W.job_state(psnap, "j1", [])
        self.assertIn("labmon queue retry 29 jobs.txt --project pa --job j1", s1["text"])
        se = W.job_state(psnap, "je", [])
        self.assertIn("产物目录 /drive/run1", se["text"])
        self.assertNotIn("labmon queue retry", se["text"])

        # 3. api.py（labmon status 失败区块提示）
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", psnap)
        out = A.status("pa")["out"]
        self.assertIn("labmon queue retry", out)
        self.assertNotIn("删状态目录里的", out)

        self._assert_collect_retry_hints()

    def _assert_collect_retry_hints(self):
        from labmon import collect as C

        # 4. collect.py（用真实上游 _lane_specs 构造含 jobs 字段的 q，验证不退化为 <清单> 且 ephemeral 保留原文案）
        now = time.time()
        cfg = {
            "id": "pa", "name": "PA",
            "hosts": [{"id": "pool:gpu", "label": "共有池", "returned": False}],
            "queues": [{"id": "l1", "name": "", "host": "pool:gpu", "root": "/r", "jobs": "sub/jobs.txt", "type": "gpu_queue", "discover": False}],
            "groups": [], "auto_groups": [], "alerts": {},
        }
        q_norm = C._lane_specs(cfg, {"pool:gpu": {"queues": {"l1": {"jobs": [{"name": "j1", "cmd": "echo 1"}], "marks": {"j1.failed": now - 10}, "state_dir": "/r/s"}}}}, now)[0][0]
        self.assertEqual(q_norm.get("jobs"), "sub/jobs.txt")
        self.assertNotIn("queue", q_norm)
        snap_out = {"hosts": [{"id": "pool:gpu", "ok": True}, {"id": "colab1", "ok": True}], "jobs": [], "lanes": [], "alerts": []}
        work = {
            "hcfg": {
                "pool:gpu": {"id": "pool:gpu", "label": "共有池", "returned": False},
                "colab1": {"id": "colab1", "label": "Colab", "returned": False},
            },
            "running": set(), "prev_jobs": {}, "prev_lanes": {}, "attempts": {}, "segs": {}, "wst": {},
        }
        raw_norm = {
            "pool:gpu": {
                "queues": {
                    "l1": {
                        "jobs": [{"name": "j1", "cmd": "echo 1"}],
                        "marks": {"j1.failed": now - 10},
                        "state_dir": "/r/s",
                    }
                }
            }
        }
        C._lane(q_norm, cfg, snap_out, raw_norm, work, now)
        failed_alerts = [a for a in snap_out["alerts"] if a["key"].startswith("failed:j1:q:") and ":r0:m:" in a["key"] and a["key"].endswith(f":t:{int(now - 10)}")]
        self.assertEqual(len(failed_alerts), 1)
        self.assertIn("labmon queue retry pool:gpu sub/jobs.txt --project pa --job j1", failed_alerts[0]["msg"])

        snap_out["alerts"].clear()
        q_eph = {"id": "l2", "name": "Colab", "host": "colab1", "root": "", "queue": "", "type": "ephemeral", "discover": False}
        raw_eph = {
            "colab1": {
                "queues": {
                    "l2": {
                        "jobs": [{"id": "je", "status": "failed", "artifact_dir": "/drive/run1", "dur": {}, "plan": None, "est_min": None}],
                        "lane": {"id": "l2", "label": "Colab", "host": "colab1", "type": "ephemeral"},
                    }
                }
            }
        }
        with mock.patch.dict(C.QUEUE_PARSERS, {"ephemeral": lambda raw, t: (raw["lane"], list(raw["jobs"]))}):
            C._lane(q_eph, cfg, snap_out, raw_eph, work, now)
        eph_alerts = [a for a in snap_out["alerts"] if a["key"].startswith("failed:je:q:") and a["key"].endswith(":r0")]
        self.assertEqual(len(eph_alerts), 1)
        self.assertIn("产物目录 /drive/run1", eph_alerts[0]["msg"])
        self.assertNotIn("labmon queue retry", eph_alerts[0]["msg"])


class SharedQueueCtlTest(LargeTest):
    """#581：算力池共享清单的受控编辑。待核验（.verify）的行经 queue retry 显式重试（--all-failed 不带它）；
    认领行的主机失联满 10 分钟或已归还时 --force 在清单锁内收回它那一行（旧 owner 回来时被 attempt 隔离），审计记 retry_force；
    ls 标出待核验与认领行所在主机；挪行不挪待核验的行；清单锁锁不上的远端脚本一律不改。"""

    tearDown = QueueRetryTest.tearDown

    def setUp(self):
        QueueRetryTest.setUp(self)                                               # 同一套夹具（h1 与 pool:gpu 共用 worker_home），不重跑那边的用例
        (self.st_dir / "current").write_text(
            "j_run 12345 2026-12-03 10:00:00 h1 a2\nj_pend2 23456 2026-12-03 10:00:00 h2 a1\n", encoding="utf-8")
        (self.st_dir / "j_run.a2.rc").write_text("0", encoding="utf-8")
        (self.st_dir / "j_v.verify").write_text(json.dumps({"attempt": 1, "host": "h2", "why": "进程已不在"}), encoding="utf-8")
        (self.st_dir / "j_v.a1.rc").write_text("137", encoding="utf-8")
        with open(self.q_file, "a", encoding="utf-8") as f:
            f.write("j_v | echo v\nj_pend2 | echo p2\n")
        (self.pa_root / "q2.txt").write_text("k1 | echo k1\n", encoding="utf-8")
        self.snap = {
            "hosts": [{"id": "h1", "worker_up": True, "home": str(self.work_home), "status": {}}],
            "regs": [
                {"host": "pool:gpu", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": "gpu", "shared": "gpu"}]},
                {"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "pool": False}]},
            ],
        }

    def retry(self, names=None, **kw):
        return QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", names, snap=self.snap, ssh_fn=self._ssh, **kw)

    def test_verify_rows_need_explicit_retry(self):
        res = self.retry(all_failed=True)
        self.assertEqual(res["retried"], ["j_fail1", "j_fail2"])                 # 待核验的不跟着 --all-failed 重跑
        self.assertTrue((self.st_dir / "j_v.verify").exists())
        res = self.retry(["j_v"])
        self.assertEqual((res["retried"], res["forced"]), (["j_v"], []))
        self.assertFalse((self.st_dir / "j_v.verify").exists())
        self.assertFalse((self.st_dir / "j_v.a1.rc").exists())                   # 旧 attempt 的退出码一并清掉
        with self.assertRaises(QCTL.QueueError) as cm:                           # 待跑的行：不在失败或待核验状态
            self.retry(["j_pend"])
        self.assertIn("失败或待核验", cm.exception.msg)

    def test_force_reclaims_only_lost_owner_rows(self):
        with self.assertRaises(QCTL.QueueError) as cm:                           # 不加 --force：提示可以收回
            self.retry(["j_run"])
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("可加 --force 收回：j_run（主机 h1）", cm.exception.msg)
        with self.assertRaises(QCTL.QueueError) as cm:
            self.retry(all_failed=True, force=True)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:                           # 整条清单不收回
            QCTL.retry_jobs(self.amy, "pa", "h1", "q2.txt", ["k1"], force=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("不是共享清单", cm.exception.msg)
        with self.assertRaises(QCTL.QueueError) as cm:                           # h1 还在线：行可能还在跑
            self.retry(["j_run"], force=True)
        self.assertIn("所在主机还在线", cm.exception.msg)
        self.assertIn("j_run 12345", (self.st_dir / "current").read_text())
        ST.save_json(ST.state_dir() / "pool.json", {"down_state": {"h1": {"fails": 12, "down": "主机离线/worker 失联满 10 分钟"}}})
        res = self.retry(["j_run"], force=True)
        self.assertEqual(res["retried"], ["j_run"])
        self.assertEqual(res["forced"], [{"name": "j_run", "host": "h1", "attempt": "a2", "rc": "0"}])
        self.assertEqual((self.st_dir / "current").read_text().split()[0], "j_pend2")   # 只删收回的那一行
        self.assertFalse((self.st_dir / "j_run.a2.rc").exists())
        ev = [r for r in _events() if r.get("kind") == "queue_edit"][-1]
        self.assertEqual(ev["action"], "retry_force")
        self.assertIn("收回失联主机上的认领行：j_run（h1，a2，留下退出码 0）", ev["msg"])
        # h2 不在主机清单里（已删掉的主机）：同样算不在了
        res = self.retry(["j_pend2"], force=True)
        self.assertEqual([f["host"] for f in res["forced"]], ["h2"])
        self.assertFalse((self.st_dir / "current").exists())

    def test_ls_marks_verify_and_claim_host(self):
        res = QCTL.ls_queues(self.amy, "pa", host="pool:gpu", jobs="q1.txt", snap=self.snap, ssh_fn=self._ssh)
        q, = res["queues"]
        st = {r["name"]: (r["status"], r.get("host")) for r in q["rows"]}
        self.assertEqual(st["j_v"], ("verify", None))
        self.assertEqual(st["j_run"], ("running", "h1"))
        self.assertEqual(q["counts"]["verify"], 1)
        self.assertIn("/ 待核验 1）", res["out"])
        self.assertIn("[running@h1] j_run", res["out"])

    def test_move_refuses_verify_rows(self):
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_v"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("待核验", cm.exception.msg)
        self.assertNotIn("j_v", (self.pa_root / "q2.txt").read_text())

    def _names(self, path=None):
        return [l.split("|")[0].strip() for l in (path or self.q_file).read_text().splitlines()]

    def _unresolved(self):
        return [r for r in _events() if r.get("action") == "move_unresolved"]

    def test_move_cuts_unclaimed_rows_in_lock(self):
        # 往池外挪共享清单的行（#581 PR3）：核对与剪掉在同一把清单锁里（先剪源、再写目标），中间池内各台认领不到；认领着的行一律拒
        calls = []
        real = QCTL._run_remote

        def spy(host, home, op, cfg, **kw):
            calls.append(op)
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=spy):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(calls, ["queue_extract", "queue_ls", "queue_extract", "queue_add"])  # 预读、只读预检目标、锁内再核并剪、写目标；不再另删源
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertIn("j_pend | echo pend", (self.pa_root / "q2.txt").read_text())
        with self.assertRaises(QCTL.QueueError) as cm:                           # 认领着（在跑）的行不挪
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("j_pend2", self.q_file.read_text())
        self.assertNotIn("j_pend2", (self.pa_root / "q2.txt").read_text())
        self.assertGreaterEqual(cm.exception.code, 400)

    def test_move_prechecks_target_before_cut(self):
        # 动源之前只读预检目标（B 方案）：目标里同名但整行不同、或同名已跑过的，不剪源、直接拒；同名且整行一字不差还没跑的算上次挪过，照常收尾
        calls = []
        real = QCTL._run_remote

        def spy(host, home, op, cfg, **kw):
            calls.append((op, bool(cfg.get("cut"))))
            return real(host, home, op, cfg, **kw)
        q2 = self.pa_root / "q2.txt"
        before = self.q_file.read_text()
        q2.write_text("k1 | echo k1\nj_pend | echo other\n")
        with mock.patch.object(QCTL, "_run_remote", side_effect=spy), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("已有同名任务", cm.exception.msg)
        self.assertNotIn(("queue_extract", True), calls)                         # 没进锁剪
        self.assertEqual(self.q_file.read_text(), before)
        q2.write_text("k1 | echo k1\nj_pend | echo pend\n")
        (self.pa_root / "q2.env").write_text("QUEUE_STATE=results/_q2\n")        # 目标清单另用一个状态目录：同名一字不差但已跑过
        q2_st = self.pa_root / "results" / "_q2"
        q2_st.mkdir(parents=True)
        (q2_st / "j_pend.done").write_text("")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("已有同名任务", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(), before)
        (q2_st / "j_pend.done").unlink()
        QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)          # 不重写第二份

    def test_move_restores_cut_rows_when_target_fails(self):
        # 剪下之后写目标失败（连不上，再发也连不上，只读核过没写进去）：按原位置写回源清单（插在原来后面那一行之前），报 409 说明已写回
        before = self._names()
        real = QCTL._run_remote

        def fail_dst(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                raise QCTL.QueueError(502, "目标主机连不上")
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=fail_dst), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)
        self.assertNotIn("j_pend", (self.pa_root / "q2.txt").read_text())

    def test_move_cut_response_lost_resends_then_restores(self):
        # 剪源那一步回包丢了（502）：原样再发一次（只剪预读时的原样，按内容幂等），再不成按内容只读核；
        # 核出剪了就往下写目标，核出没剪就报源清单没动；连核都核不了才按预读的原行写回（整行原样已在的不重写）
        before = self._names()
        real = QCTL._run_remote

        def lost(times, run_first, ls_ok=True):
            n = {"cut": 0}

            def fn(host, home, op, cfg, **kw):
                if op == "queue_extract" and cfg.get("cut"):
                    n["cut"] += 1
                    if n["cut"] <= times:
                        if n["cut"] == 1 and run_first:
                            real(host, home, op, cfg, **kw)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and cfg["items"][0]["jobs"] == "q1.txt":
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return fn
        q2 = self.pa_root / "q2.txt"
        for times, run_first in ((1, True), (1, False), (2, True)):              # 再发成了、或核出已剪：挪成，只在目标一处
            with mock.patch.object(QCTL, "_run_remote", side_effect=lost(times, run_first)):
                QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
            self.assertNotIn("j_pend |", self.q_file.read_text(), (times, run_first))
            self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
            q2.write_text("k1 | echo k1\n")
            self.q_file.write_text(self.q_file.read_text() + "j_pend | echo pend\n")
            before = self._names()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(2, False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)                                 # 两次都没剪、核出原样都在
        self.assertIn("源清单没动", cm.exception.msg)
        self.assertEqual(self._names(), before)
        self.assertNotIn("j_pend", q2.read_text())
        for run_first, say in ((True, "已把剪下的行写回源清单"), (False, "都在源清单")):   # 核不了：按原行写回，原样已在的不重写
            with mock.patch.object(QCTL, "_run_remote", side_effect=lost(2, run_first, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
                QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
            self.assertEqual(cm.exception.code, 502, cm.exception.msg)
            self.assertIn(say, cm.exception.msg)
            self.assertEqual(self._names(), before)
            self.assertNotIn("j_pend", q2.read_text())

    def test_move_cut_dropped_then_peer_refuses_checks_by_content(self):
        # 剪源经第一台代办时连接中途断了（ssh 255，远端其实已剪），换下一台代办再剪回 404“找不到”：不能当成明确没剪而丢下不管
        # （旧代码：两边都没有这几行、也不记 move_unresolved）；带 maybe 交给 _apply 再发、按内容核，核出已剪就照常写目标
        real_vc = QCTL.W.via_candidates

        def vc(hid, home=None, **kw):
            c = real_vc(hid, home, **kw)
            return [c[0], dict(c[0], id=c[0]["id"] + "-peer")]
        n = {"cut": 0}

        def ssh(h, remote, stdin="", timeout=None):
            rc, out = self._ssh(h, remote, stdin=stdin, timeout=timeout)
            if '"cut": true' in stdin and 'need_bundle' not in out and n["cut"] == 0:
                n["cut"] += 1
                return 255, "Connection reset by peer"
            return rc, out
        q2 = self.pa_root / "q2.txt"
        with mock.patch.object(QCTL.W, "via_candidates", side_effect=vc):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=ssh)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
        self.assertEqual(self._unresolved(), [])
        # 交互操作（单步写）照旧报那台的拒绝，只补一句先前那次可能已做成
        with mock.patch.object(QCTL.W, "via_candidates", side_effect=vc), self.assertRaises(QCTL.QueueError) as cm:
            n["cut"] = 0
            QCTL.rm_jobs(self.amy, "pa", "h1", "q2.txt", ["nope"], snap=self.snap,
                         ssh_fn=lambda h, r, stdin="", timeout=None: (255, "reset") if h["id"] == "h1" else self._ssh(h, r, stdin=stdin, timeout=timeout))
        self.assertTrue(cm.exception.maybe)
        self.assertIn("可能已经做成", cm.exception.msg)

    def test_move_restore_keeps_each_row_in_place(self):
        # 挪不连续的几行、写目标失败：各回原位置（不并成一块）；原位置后面那一行这时被认领了（在跑）也照样插回它前面
        with open(self.q_file, "a", encoding="utf-8") as f:
            f.write("j_x | echo x\nj_y | echo y\n")
        before = self._names()
        real = QCTL._run_remote

        def fail_dst(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                with open(self.st_dir / "current", "a", encoding="utf-8") as f:     # 剪下之后 j_y 被池内别的主机认领
                    f.write("j_y 34567 2026-12-03 10:00:00 h2 a1\n")
                raise QCTL.QueueError(409, "目标清单拒了")
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=fail_dst), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend", "j_x"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)

    def test_move_restore_response_lost_is_idempotent(self):
        # 写回源清单的回包丢了：原样再发，整行原样已在的算写回过（不出第二份）；
        # 写回再发也不成、又核不了：报错带原行，并记一条 move_unresolved（原行、源清单位置），不看返回值的调用方也能从记录里找回
        before = self._names()
        real = QCTL._run_remote

        def mk(times, write_first, ls_ok=True):
            n = {"r": 0}

            def f(host, home, op, cfg, **kw):
                if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                    raise QCTL.QueueError(409, "目标清单拒了")
                if op == "queue_add" and cfg.get("restore"):
                    n["r"] += 1
                    if n["r"] <= times:
                        if n["r"] == 1 and write_first:
                            real(host, home, op, cfg, **kw)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and cfg["items"][0]["jobs"] == "q1.txt":
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return f
        with mock.patch.object(QCTL, "_run_remote", side_effect=mk(1, True)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("都在源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)                                  # 只一份，回原位
        self.assertEqual(self._unresolved(), [])
        with mock.patch.object(QCTL, "_run_remote", side_effect=mk(2, False, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)
        self.assertIn("j_pend | echo pend", cm.exception.msg)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        ev, = self._unresolved()
        self.assertIn("pool:gpu:q1.txt", ev["msg"])
        self.assertEqual(ev["detail"], "j_pend | echo pend")
        self.assertEqual(ev["from_queue"], f"{self.pa_root}/q1.txt")

    def test_move_target_response_lost_checks_target_by_content(self):
        # 写目标的回包丢了（502）：原样再发（same_ok：整行一字不差已在的算写过），再不成按内容只读核。
        # 写进去了照成功（源已剪、不写回）；同名但内容不同的不是这次写的，按没写进去写回源；核不了就两边都不动、报错带原行并记录
        real = QCTL._run_remote
        calls = []

        def lost(write, times=1, ls_ok=True, plant=None):
            n = {"add": 0}

            def fn(host, home, op, cfg, **kw):
                calls.append(op)
                if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                    n["add"] += 1
                    if n["add"] <= times:
                        if n["add"] == 1 and write:
                            real(host, home, op, cfg, **kw)
                        if n["add"] == 1 and plant:
                            q2.write_text(q2.read_text() + plant)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and calls.count("queue_ls") > 1:
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return fn
        q2 = self.pa_root / "q2.txt"

        def reset():
            q2.write_text("k1 | echo k1\n")
            if "j_pend |" not in self.q_file.read_text():
                self.q_file.write_text(self.q_file.read_text() + "j_pend | echo pend\n")
            calls.clear()
        # 写进去了、回包丢：再发按内容幂等成功，不再另读目标核
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(True)):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(calls, ["queue_extract", "queue_ls", "queue_extract", "queue_add", "queue_add"])
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
        # 没写进去、这时目标冒出同名但内容不同的一行：不是这次写的（只按名字核会当成写进去了、源已剪就丢了），写回源
        reset()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(False, plant="j_pend | echo other\n")), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertIn("j_pend | echo pend", self.q_file.read_text())
        self.assertNotIn("j_pend | echo pend", q2.read_text())
        # 再发也丢、核不了：不写回、不删源，报错带原行并记一条 move_unresolved
        reset()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(True, times=2, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)
        self.assertIn("确定不了", cm.exception.msg)
        self.assertIn("j_pend | echo pend", cm.exception.msg)                  # 原行写在报错里，供核对后补回
        self.assertNotIn("j_pend |", self.q_file.read_text())                  # 不写回：目标可能已有，写回会两边都能放行
        ev, = self._unresolved()
        self.assertEqual(ev["detail"], "j_pend | echo pend")
        self.assertIn("pool:gpu:q1.txt", ev["msg"])

    def test_move_whole_lists_by_content(self):
        # 固定清单同样先剪行。剪行与写目标都丢回包时仍按内容核对，源行在剪前被改则两边都不写。
        q2, q3 = self.pa_root / "q2.txt", self.pa_root / "q3.txt"
        q2.write_text("k1 | echo k1\nj_a | echo a\nj_b | echo b\n")
        q3.write_text("m1 | echo m1\n")
        snap = json.loads(json.dumps(self.snap))
        snap["regs"][1]["queues"].append({"root": str(self.pa_root), "jobs": "q3.txt", "project": "pa", "pool": False})
        real = QCTL._run_remote

        def lost_q3(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q3.txt" and not lost_q3.done:
                lost_q3.done = True
                real(host, home, op, cfg, **kw)
                raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
            if op == "queue_extract" and cfg.get("cut") and not lost_q3.rm:
                lost_q3.rm = True
                real(host, home, op, cfg, **kw)
                raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
            return real(host, home, op, cfg, **kw)
        lost_q3.done = lost_q3.rm = False
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost_q3):
            QCTL.move_jobs(self.amy, "pa", "h1", "q2.txt", "h1", "q3.txt", ["j_a"], snap=snap, ssh_fn=self._ssh)
        self.assertNotIn("j_a", q2.read_text())
        self.assertEqual(q3.read_text().count("j_a | echo a"), 1)

        def edit_src(host, home, op, cfg, **kw):
            if op == "queue_extract" and cfg.get("cut"):
                q2.write_text(q2.read_text().replace("j_b | echo b", "j_b | echo b2"))
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=edit_src), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "h1", "q2.txt", "h1", "q3.txt", ["j_b"], snap=snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("刚被改过", cm.exception.msg)
        self.assertIn("j_b | echo b2", q2.read_text())
        self.assertNotIn("j_b | echo b", q3.read_text())
        self.assertFalse(self._unresolved())

    def test_move_cut_refuses_rows_changed_since_preread(self):
        # 预读之后、剪之前这一行被改了：不剪、不写目标（409）
        real = QCTL._run_remote

        def edit_between(host, home, op, cfg, **kw):
            if op == "queue_extract" and cfg.get("cut"):
                self.q_file.write_text(self.q_file.read_text().replace("j_pend | echo pend", "j_pend | echo changed"))
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=edit_between), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("刚被改过", cm.exception.msg)
        self.assertIn("j_pend | echo changed", self.q_file.read_text())
        self.assertNotIn("j_pend", (self.pa_root / "q2.txt").read_text())

    def test_unreadable_state_refuses_in_lock_edits(self):
        # 清单锁内改清单前读状态（#581）：只有不存在才算没有；current 读不了（这里换成目录）时挪、删、重试、重排、调并行数一律不改，
        # 不把认领着的 j_pend2 当成没认领剪走或删掉
        cur = self.st_dir / "current"
        cur.rename(self.st_dir / "current.bak")
        cur.mkdir()
        before = self.q_file.read_text()
        for fn in (lambda: QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh),
                   lambda: QCTL.rm_jobs(self.amy, "pa", "pool:gpu", "q1.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh),
                   lambda: self.retry(["j_v"]),
                   lambda: QCTL.set_par(self.amy, "pa", "pool:gpu", "q1.txt", 3, snap=self.snap, ssh_fn=self._ssh)):
            with self.assertRaises(QCTL.QueueError) as cm:
                fn()
            self.assertEqual(cm.exception.code, 503, cm.exception.msg)
            self.assertIn("读不了清单的状态目录", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(), before)
        self.assertNotIn("j_pend2", (self.pa_root / "q2.txt").read_text())
        cur.rmdir()                                                              # 不存在才算没有：照常挪
        QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("j_pend | echo pend", (self.pa_root / "q2.txt").read_text())

    def test_remote_list_lock_failure_refuses(self):
        # 清单短锁锁不上（共享盘没起 lockd 等）：唯一实现 worker.ops 对全部 7 个清单写操作一律返回 503，不落盘
        from labmon.worker import ops as WOPS
        from labmon.worker import osutil as WOS
        before = self.q_file.read_text(encoding="utf-8")
        cases = (
            ("queue_add", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "items": [{"name": "j_new", "line": "j_new | echo 1"}]}),
            ("queue_rm", {"root": str(self.pa_root), "jobs": "q1.txt", "names": ["j_pend"]}),
            ("queue_retry", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "names": ["j_v"]}),
            ("queue_extract", {"root": str(self.pa_root), "jobs": "q1.txt", "names": ["j_pend"]}),
            ("queue_reorder", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "names": ["j_pend"]}),
            ("queue_par", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "par": 3}),
            ("queue_new", {"root": str(self.pa_root), "jobs": "q_lockfail.txt", "jobs_text": "", "env_text": ""}),
        )
        with mock.patch.object(WOS, "lock_file", side_effect=OSError("No locks available")):
            for op, spec in cases:
                with self.subTest(op=op):
                    res = WOPS.run_op(op, spec)
                    self.assertFalse(res.get("ok"), res)
                    self.assertEqual(res.get("code"), 503, res)
                    self.assertIn("清单锁不上", res.get("error", ""))
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), before)
        self.assertFalse((self.pa_root / "q_lockfail.txt").exists())

    def test_ls_queues_and_resolve_dedup_prefer_non_stale(self):
        """回归 #853：snap['regs'] 存在同 (host, root, jobs) 重复项（含 stale=True 与非 stale）时，
        ls_queues 去重且优先保留非 stale 项，_resolve_reg / _resolve_env_source / _snap_running_names 同样优先非 stale。"""
        q2 = self.pa_root / "q2.txt"
        q2.write_text("j_ok | echo ok\n", encoding="utf-8")
        stale_row = {
            "host": "h1", "label": "h1", "state": "unlisted", "stale": True,
            "home": "/stale/home/path", "standalone": True,
            "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"}],
        }
        fresh_row = {
            "host": "h1", "label": "h1", "state": "active", "stale": False,
            "home": str(self.work_home), "standalone": False,
            "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"}],
        }

        for order_name, regs in (("stale_first", [stale_row, fresh_row]), ("fresh_first", [fresh_row, stale_row])):
            with self.subTest(order=order_name):
                dup_snap = {"hosts": list(self.snap["hosts"]), "regs": regs}
                seen_calls: list[tuple[str, str | None, list[dict]]] = []
                real_run = QCTL._run_remote

                def spy_run(host, home, op, cfg, **kw):
                    seen_calls.append((host, home, list(cfg.get("items") or [])))
                    return real_run(host, home, op, cfg, **kw)

                with mock.patch.object(QCTL, "_run_remote", side_effect=spy_run):
                    res = QCTL.ls_queues(self.amy, "pa", host="h1", snap=dup_snap, ssh_fn=self._ssh)
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["queues"]), 1, f"{order_name} 返回重复队列：{res['queues']}")
                self.assertEqual(len(seen_calls), 1)
                self.assertEqual(seen_calls[0][1], str(self.work_home))
                self.assertEqual(len(seen_calls[0][2]), 1)

                chosen = QCTL._resolve_reg(self.amy, "pa", "h1", "q2.txt", snap=dup_snap)
                self.assertEqual(chosen["home"], str(self.work_home))
                self.assertFalse(chosen["standalone"])

                env_src = QCTL._resolve_env_source(self.amy, "pa", "q2.txt", snap=dup_snap)
                self.assertEqual(env_src["home"], str(self.work_home))
                self.assertFalse(env_src["standalone"])

                run_snap = {
                    "hosts": [{
                        "id": "h1",
                        "status": {"running": [{"name": "j_run", "root": str(self.pa_root), "queue": "q2.txt"}], "external": []},
                    }],
                    "regs": regs,
                }
                self.assertEqual(
                    QCTL._snap_running_names(run_snap, str(self.pa_root), "q2.txt", host="h2", home=str(self.work_home), standalone=False),
                    {"j_run"},
                )

        self._assert_domain_registration_keys()

    def _assert_domain_registration_keys(self):
        # Codex P2 回归：两块不同共享盘上同路径的 host="domain" 登记必须经 CF.reg_key(xh, xhome) 保留为 2 条；
        # 同一共享盘上同路径的 domain 重复项（含 stale）则仍合并为 1 条。
        home_a, home_b = str(self.work_home), str(self.work_home.parent / "disk_b_home")
        dom_snap = {
            "hosts": list(self.snap["hosts"]),
            "regs": [
                {"host": "domain", "home": home_a, "stale": True,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
                {"host": "domain", "home": home_a, "stale": False,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
                {"host": "domain", "home": home_b, "stale": False,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
            ],
        }
        dom_calls: list[str | None] = []

        def fake_dom_run(host, home, op, cfg, **kw):
            dom_calls.append(home)
            return {"ok": True, "items": [{"root": it["root"], "jobs": it["jobs"], "par": 1, "rows": []} for it in cfg["items"]]}

        with mock.patch.object(QCTL, "_run_remote", side_effect=fake_dom_run):
            dom_res = QCTL.ls_queues(self.amy, "pa", host=None, snap=dom_snap)
        self.assertTrue(dom_res["ok"])
        self.assertEqual(len(dom_res["queues"]), 2, f"跨盘 domain 不应被误合并：{dom_res['queues']}")
        self.assertEqual(sorted(dom_calls), sorted([home_a, home_b]))

    def test_shared_pool_rm_cascade_and_running_guard(self):
        """回归 #871：算力池共享清单（pool:gpu）多波次 after= 级联移除、afterany= 豁免、
        池认领 .verify/.aN.rc 清理、级联命中在跑认领行原子拒绝 409 与 --dry-run 不写盘。"""
        orig = (
            "# labmon: par=4\n"
            "j_done | echo done\n"
            "j_fail | echo fail\n"
            "j_w1 | echo w1 # after=j_fail\n"
            "j_w2 | echo w2 # after=j_w1\n"
            "j_any | echo any # afterany=j_fail\n"
            "j_keep | echo keep\n"
        )
        self.q_file.write_text(orig, encoding="utf-8")
        (self.st_dir / "j_done.done").write_text("0\n", encoding="utf-8")
        (self.st_dir / "j_fail.failed").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_fail.a1.rc").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_w1.verify").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_w1.a2.rc").write_text("1\n", encoding="utf-8")
        # 池内另一台主机 h2 正在认领运行 j_w2 → 级联删除必须原子拒绝 409
        (self.st_dir / "current").write_text("j_w2 222 1700000000 0 h2 a1\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"], cascade_after=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("j_w2", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), orig)
        self.assertTrue((self.st_dir / "j_fail.failed").exists())

        # 移除 current 后：dry-run 预览不写盘不记审计
        (self.st_dir / "current").unlink()
        evs_before = len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"])
        dry = QCTL.rm_jobs(
            self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"],
            cascade_after=True, dry_run=True, snap=self.snap, ssh_fn=self._ssh,
        )
        self.assertTrue(dry["ok"] and dry["dry_run"])
        self.assertEqual(dry["removed"], ["j_fail", "j_w1", "j_w2"])
        self.assertEqual(dry["cascaded"], ["j_w1", "j_w2"])
        self.assertEqual(sorted(dry["cleaned_marks"]), ["j_fail.a1.rc", "j_fail.failed", "j_w1.a2.rc", "j_w1.verify"])
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), orig)
        self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before)

        # 真实执行级联移除：清理全部残留标记并保留 .done 与 afterany= 行
        go = QCTL.rm_jobs(
            self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"],
            cascade_after=True, snap=self.snap, ssh_fn=self._ssh,
        )
        self.assertTrue(go["ok"] and not go["dry_run"])
        self.assertEqual(go["removed"], ["j_fail", "j_w1", "j_w2"])
        after = self.q_file.read_text(encoding="utf-8")
        self.assertNotIn("j_fail |", after)
        self.assertNotIn("j_w1 |", after)
        self.assertNotIn("j_w2 |", after)
        self.assertIn("j_done |", after)
        self.assertIn("j_any |", after)
        self.assertIn("j_keep |", after)
        for dead_mark in ("j_fail.failed", "j_fail.a1.rc", "j_w1.verify", "j_w1.a2.rc"):
            self.assertFalse((self.st_dir / dead_mark).exists(), dead_mark)
        self.assertTrue((self.st_dir / "j_done.done").exists())
        self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before + 1)


class EnvFromDiskFallbackTest(LargeTest):
    """Issue #887：queue new --env-from 回退复用同项目目录围栏内未登记清单磁盘 .env 的全链路回归与安全集成测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        os.environ["LABMON_STATE"] = str(self.base / "state")
        self.hosts_path = self.base / "hosts.toml"
        os.environ["LABMON_HOSTS"] = str(self.hosts_path)

        self.shared = self.base / "shared"
        self.work_home = self.shared / "labmon"
        self.work_home.mkdir(parents=True)

        self._prepare_pool_projects()

        self._prepare_standalone_projects()

        self.boss_tok = make_token("boss", role="admin", scopes=("admin",))
        self.amy_tok = make_token("amy", role="user", scopes=("project",))
        self.bob_tok = make_token("bob", role="user", scopes=("project",))
        self.hosts_path.write_text(
            f'[[hosts]]\nid = "p1"\nssh = "u@192.0.2.11"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.shared}"\n\n'
            f'[[hosts]]\nid = "s1"\nssh = "u@192.0.2.12"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.shared}"\nusers = ["amy", "bob"]\n\n'
            f'[[hosts]]\nid = "s2"\nssh = "u@192.0.2.13"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.shared}"\nusers = ["amy"]\n\n'
            f'[[hosts]]\nid = "s3"\nssh = "u@192.0.2.14"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.shared}"\nusers = ["bob"]\n\n'
            f'[[hosts]]\nid = "pub1"\nssh = "u@192.0.2.15"\npython = "{sys.executable}"\n'
            f'platform_kind = "none"\nstandalone = true\ndata_root = "{self.pub_dr}"\nusers = ["amy"]\n\n'
            f'[[hosts]]\nid = "bob_box"\nssh = "u@192.0.2.16"\npython = "{sys.executable}"\n'
            f'platform_kind = "none"\nstandalone = true\nowner = "bob"\nusers = ["bob", "boss", "amy"]\n'
            f'data_root = "{self.bob_box_dr}"\nallow_outside_root = true\n\n'
            f'[[hosts]]\nid = "bob_priv"\nssh = "u@192.0.2.17"\npython = "{sys.executable}"\n'
            f'platform_kind = "none"\nstandalone = true\nowner = "bob"\nusers = ["bob"]\n'
            f'data_root = "{self.bob_box_dr}"\n\n'
            f'[[hosts]]\nid = "mac_a"\nssh = "u@192.0.2.18"\npython = "{sys.executable}"\n'
            f'platform_kind = "none"\nstandalone = true\nowner = "amy"\nusers = ["amy"]\n'
            f'data_root = "{self.mac_a_dr}"\n\n'
            f'[[hosts]]\nid = "mac_b"\nssh = "u@192.0.2.19"\npython = "{sys.executable}"\n'
            f'platform_kind = "none"\nstandalone = true\nowner = "amy"\nusers = ["amy"]\n'
            f'data_root = "{self.mac_b_dr}"\n\n'
            f'[pools.gpu]\nlabel = "GPU 池"\nhosts = ["p1"]\nmembers = ["amy", "bob"]\n'
            f'exclusive = true\nuser_root_prefix = "{self.shared}/users/{{user}}"\n\n'
            f'[pools.secret]\nlabel = "隐藏池"\nhosts = ["s3"]\nmembers = ["bob"]\nexclusive = true\n',
            encoding="utf-8",
        )

        def _local_ssh(_h, remote, stdin="", timeout=None):
            r = subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout + r.stderr

        self._ssh_patch = mock.patch.object(WCTL, "ssh", side_effect=_local_ssh)
        self._ssh_patch.start()

        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")
        PJ.put_config("p_boss", 'id = "p_boss"\n', owner="boss")

        self.boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "token", "k_boss")
        self.amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k_amy")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "token", "k_bob")

        # 用真实上游 overview._host_entry() 构造快照 hosts（含 caps/tags），校验配置态与快照态等价
        from labmon import caps as CP
        from labmon import overview as OV
        pm = CF.pools()
        t_now = time.time()
        sd = ST.state_dir()
        self.host_entries = []
        for raw_h in CF.active_hosts():
            hd = CF.host_defaults(raw_h)
            entry = OV._host_entry(hd, None, None, False, None, sd, t_now, pool_map=pm)
            entry["worker_up"] = True
            entry["status"] = {"running": [], "waiting": []}
            self.assertEqual(CP.host_caps(hd, pool_map=pm), CP.caps_of_entry(entry))
            self.host_entries.append(entry)

        self.empty_snap = {"generated": int(t_now), "hosts": list(self.host_entries), "regs": []}
        ST.save_json(ST.state_dir() / "snapshot.json", self.empty_snap)

    def _prepare_pool_projects(self):
        # 共有池用户规范目录（user_root_prefix = <shared>/users/{user}）与标准项目目录
        self.amy_pool_proj = self.shared / "users" / "amy" / "projects" / "pa"
        (self.amy_pool_proj / "queues").mkdir(parents=True)
        (self.amy_pool_proj / "queues" / "old.txt").write_text("j0 | echo old\n", encoding="utf-8")
        (self.amy_pool_proj / "queues" / "old.env").write_text(
            "PY=/opt/venv/bin/python\n"
            "OUT=/shared/users/amy/projects/pa/out\n"
            "CODE=/shared/users/amy/projects/pa/src\n"
            "QUEUE_STATE=results/_queue_old\n"
            "QUEUE_LOGS=results/_logs_old\n",
            encoding="utf-8",
        )

        self.boss_proj_dir = self.shared / "projects" / "p_boss"
        (self.boss_proj_dir / "queues").mkdir(parents=True)
        (self.boss_proj_dir / "queues" / "old.env").write_text(
            "PY=/opt/boss/python\nQUEUE_STATE=results/_old_b\nQUEUE_LOGS=results/_log_b\n",
            encoding="utf-8",
        )

        self.bob_pool_proj = self.shared / "users" / "bob" / "projects" / "pb"
        (self.bob_pool_proj / "queues").mkdir(parents=True)
        (self.bob_pool_proj / "queues" / "pb_old.env").write_text(
            "PY=/opt/bob/python\nSECRET_BOB=topsecret\nQUEUE_STATE=results/_q_pb\nQUEUE_LOGS=results/_l_pb\n",
            encoding="utf-8",
        )

    def _prepare_standalone_projects(self):
        # 独立机工作目录（含公共固定独立机、个人共享独立机、他人私有独立机、两台普通独立机）
        self.pub_dr = self.base / "pub_work"
        (self.pub_dr / "users" / "amy" / "projects" / "pa").mkdir(parents=True)
        (self.pub_dr / "users" / "amy" / "projects" / "pa" / "old_pub.env").write_text(
            "PY=/pub/py\nQUEUE_STATE=results/_old_pub\nQUEUE_LOGS=results/_log_pub\n", encoding="utf-8",
        )
        (self.pub_dr / "projects" / "pa").mkdir(parents=True)
        (self.pub_dr / "projects" / "pa" / "outside_pub.env").write_text("SECRET=pub_root\n", encoding="utf-8")

        self.bob_box_dr = self.base / "bob_box_work"
        (self.bob_box_dr / "projects" / "pb").mkdir(parents=True)
        (self.bob_box_dr / "projects" / "pb" / "bob_only.env").write_text("SECRET=bob_owner\n", encoding="utf-8")
        (self.bob_box_dr / "projects" / "p_boss").mkdir(parents=True)
        (self.bob_box_dr / "projects" / "p_boss" / "bad_place.env").write_text("PY=/bad\n", encoding="utf-8")
        (self.bob_box_dr / "users" / "boss" / "projects" / "p_boss").mkdir(parents=True)
        (self.bob_box_dr / "users" / "boss" / "projects" / "p_boss" / "good_boss.env").write_text(
            "PY=/boss_box/py\nQUEUE_STATE=results/_gb\nQUEUE_LOGS=results/_lgb\n", encoding="utf-8",
        )

        self.mac_a_dr = self.base / "mac_a_work"
        (self.mac_a_dr / "users/amy/projects/pa").mkdir(parents=True)
        (self.mac_a_dr / "users/amy/projects/pa" / "legacy.env").write_text(
            "PY=/mac_a/venv/python\nMODEL_TAG=v2\nQUEUE_STATE=results/_ma\nQUEUE_LOGS=results/_lma\n",
            encoding="utf-8",
        )
        self.mac_b_dr = self.base / "mac_b_work"
        (self.mac_b_dr / "users/amy/projects/pa").mkdir(parents=True)

    def tearDown(self):
        self._ssh_patch.stop()
        self.tmp.cleanup()

    def _ok_worker(self):
        calls: list[tuple] = []

        def fn(sub, hid, rest, **kw):
            calls.append((sub, hid, rest, kw))
            return {"rc": 0, "out": "added\n", "err": ""}

        return fn, calls

    def test_env_from_disk_fallback_after_restore_and_worker_rm(self):
        """#887：project restore / worker rm 后，--env-from 回退读同项目目录围栏内磁盘 .env（pool / pool:<id> / 单机 / 无前缀 / domain），
        保留 restore 不自动恢复登记设计，自动隔离 QUEUE_STATE/QUEUE_LOGS；磁盘不存在明确 404 不生成空 .env；命中他项目登记直接拒绝。"""
        # 1. 验证 project restore 保持既有不自动恢复登记行为
        ST.save_json(ST.state_dir() / "projects.json", {
            "archived": {"pa": {"id": "pa", "title": "pa", "t": int(time.time()), "by": "测试",
                                "regs": [{"host": "pool:gpu", "root": str(self.amy_pool_proj), "jobs": "queues/old.txt"}]}}
        })
        PJ.restore("pa")
        self.assertNotIn("pa", PJ.archived())
        # restore 后快照里没有任何 pa 登记
        snap = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}

        ok_w, calls = self._ok_worker()

        # 2. pool:queues/old.txt（单池别名，无 --root，自动按 user_root_prefix 推导出规范目录）
        r_pool = QCTL.new_queue(
            self.amy, "pa", "pool", "queues/new_pool.txt", par=2,
            env_from="pool:queues/old.txt", snap=snap, worker_fn=ok_w,
        )
        self.assertTrue(r_pool["ok"])
        self.assertEqual(r_pool["host"], "pool:gpu")
        self.assertEqual(r_pool["root"], str(self.amy_pool_proj))
        self.assertEqual(r_pool["env_from"], "pool:gpu:queues/old.txt")
        env_pool = (self.amy_pool_proj / "queues" / "new_pool.env").read_text(encoding="utf-8")
        self.assertIn("PY=/opt/venv/bin/python\n", env_pool)
        self.assertIn("OUT=/shared/users/amy/projects/pa/out\n", env_pool)
        self.assertIn("CODE=/shared/users/amy/projects/pa/src\n", env_pool)
        self.assertIn("QUEUE_STATE=results/_queue_queues_new_pool\n", env_pool)
        self.assertIn("QUEUE_LOGS=results/_logs_queues_new_pool\n", env_pool)
        self.assertNotIn("results/_queue_old", env_pool)
        self.assertNotIn("results/_logs_old", env_pool)

        # 3. pool:gpu:queues/old.txt 命名池写法
        snap_empty = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}
        r_named = QCTL.new_queue(
            self.amy, "pa", "pool:gpu", "queues/new_named.txt",
            env_from="pool:gpu:queues/old.txt", snap=snap_empty, worker_fn=ok_w,
        )
        self.assertEqual(r_named["env_from"], "pool:gpu:queues/old.txt")
        self.assertIn("PY=/opt/venv/bin/python\n", (self.amy_pool_proj / "queues" / "new_named.env").read_text(encoding="utf-8"))

        self._assert_env_after_worker_rm(ok_w)
        self._assert_missing_and_conflicting_env(calls, ok_w)

        # 审计事件记录完整
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "new"]
        self.assertTrue(any(e.get("env_from") == "pool:gpu:queues/old.txt" for e in evs))

    def _assert_env_after_worker_rm(self, ok_w):
        # 4. 同主机无前缀写法 queues/old.txt（分别在 pool、单机 s1 与 domain 上验证）
        snap_empty2 = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}
        r_bare_pool = QCTL.new_queue(
            self.amy, "pa", "pool", "queues/new_bare_pool.txt",
            env_from="queues/old.txt", snap=snap_empty2, worker_fn=ok_w,
        )
        self.assertEqual(r_bare_pool["env_from"], "pool:gpu:queues/old.txt")
        self.assertIn("CODE=/shared/users/amy/projects/pa/src\n", (self.amy_pool_proj / "queues" / "new_bare_pool.env").read_text(encoding="utf-8"))

        # 模拟 worker rm 后：s1 上仅有另一条同项目清单 active.txt 在 amy_pool_proj，old.txt 已摘除
        snap_after_rm = {
            "generated": int(time.time()), "hosts": list(self.host_entries),
            "regs": [{"host": "s1", "home": str(self.work_home), "queues": [
                {"root": str(self.amy_pool_proj), "jobs": "queues/active.txt", "project": "pa"},
            ]}],
        }
        r_s1 = QCTL.new_queue(
            self.amy, "pa", "s1", "queues/new_s1.txt",
            env_from="s1:queues/old.txt", snap=snap_after_rm, worker_fn=ok_w,
        )
        self.assertEqual(r_s1["env_from"], "s1:queues/old.txt")
        self.assertIn("PY=/opt/venv/bin/python\n", (self.amy_pool_proj / "queues" / "new_s1.env").read_text(encoding="utf-8"))

        r_bare_s1 = QCTL.new_queue(
            self.amy, "pa", "s1", "queues/new_bare_s1.txt",
            env_from="queues/old.txt", snap=snap_after_rm, worker_fn=ok_w,
        )
        self.assertEqual(r_bare_s1["env_from"], "s1:queues/old.txt")
        self.assertIn("OUT=/shared/users/amy/projects/pa/out\n", (self.amy_pool_proj / "queues" / "new_bare_s1.env").read_text(encoding="utf-8"))

        # domain:queues/old.txt（需先将 pa 可用算力收口到单块共享盘 s1/s2）
        r_dom = QCTL.new_queue(
            self.amy, "pa", "domain", "queues/new_dom.txt",
            root=str(self.amy_pool_proj), env_from="domain:queues/old.txt",
            snap={"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []},
            worker_fn=ok_w,
        )
        self.assertEqual((r_dom["host"], r_dom["env_from"]), ("domain", "domain:queues/old.txt"))
        self.assertIn("PY=/opt/venv/bin/python\n", (self.amy_pool_proj / "queues" / "new_dom.env").read_text(encoding="utf-8"))

    def _assert_missing_and_conflicting_env(self, calls, ok_w):
        # 5. 磁盘也不存在时明确 404，绝不静默生成空 .env 或 .txt，也不调用 worker_fn
        calls_before = len(calls)
        snap_missing = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(
                self.amy, "pa", "pool", "queues/should_not_create.txt",
                env_from="pool:queues/not_exists.txt", snap=snap_missing, worker_fn=ok_w,
            )
        self.assertEqual(cm.exception.code, 404)
        self.assertIn("未找到未登记源清单", cm.exception.msg)
        self.assertIn("not_exists.env", cm.exception.msg)
        self.assertFalse((self.amy_pool_proj / "queues" / "should_not_create.txt").exists())
        self.assertFalse((self.amy_pool_proj / "queues" / "should_not_create.env").exists())
        self.assertEqual(len(calls), calls_before)

        # 6. 优先命中已登记队列；命中他项目登记直接拒绝（普通用户 403、管理员 409），绝不回退读盘
        snap_foreign = {
            "generated": int(time.time()), "hosts": list(self.host_entries),
            "regs": [{"host": "s1", "home": str(self.work_home), "queues": [
                {"root": str(self.bob_pool_proj), "jobs": "queues/pb_old.txt", "project": "pb"},
            ]}],
        }
        for bad_spec in ("s1:queues/pb_old.txt", "queues/pb_old.txt"):
            with self.subTest(spec=bad_spec):
                with self.assertRaises(QCTL.QueueError) as cm_u:
                    QCTL.new_queue(self.amy, "pa", "s1", "queues/f1.txt", env_from=bad_spec, snap=snap_foreign, worker_fn=ok_w)
                self.assertEqual(cm_u.exception.code, 403)
                with self.assertRaises(QCTL.QueueError) as cm_a:
                    QCTL.new_queue(self.boss, "p_boss", "s1", "queues/f2.txt", env_from=bad_spec, snap=snap_foreign, worker_fn=ok_w)
                self.assertEqual(cm_a.exception.code, 409)
        self.assertFalse((self.amy_pool_proj / "queues" / "f1.txt").exists())
        self.assertFalse((self.boss_proj_dir / "queues" / "f2.txt").exists())

    def test_env_from_disk_fallback_security_fences_and_permissions(self):
        """#887：全套权限、能力、路径围栏、个人共享机非机主（含管理员）、独立机 data_root、符号链接与跨项目冲突拦截。"""
        ok_w, _ = self._ok_worker()
        snap = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}

        self._assert_env_source_paths(snap, ok_w)
        self._assert_env_standalone_roots(snap, ok_w)
        self._assert_env_personal_access(snap, ok_w)
        self._assert_env_compute_permissions(ok_w, snap)
        self._assert_env_cross_host_fallback(snap, ok_w)

    def _assert_env_source_paths(self, snap, ok_w):
        # 1. 非 .txt 源名、路径穿越、绝对路径、控制字符、敏感系统目录 -> 400
        (self.amy_pool_proj / "secret.key").write_text("TOP_SECRET=1\n", encoding="utf-8")
        for bad_from, bad_root in (
            ("pool:secret.key", str(self.amy_pool_proj)),
            ("pool:queues/old.env", str(self.amy_pool_proj)),
            ("pool:../pb/queues/pb_old.txt", str(self.amy_pool_proj)),
            ("pool:/etc/passwd.txt", str(self.amy_pool_proj)),
            ("pool:old.txt\n", str(self.amy_pool_proj)),
            ("s1:old.txt", "/etc"),
        ):
            with self.subTest(bad_from=bad_from, bad_root=bad_root):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.new_queue(self.amy, "pa", "s1", "queues/bad.txt", root=bad_root, env_from=bad_from, snap=snap, worker_fn=ok_w)
                self.assertEqual(cm.exception.code, 400)

        # 2. 共有池 user_root_prefix 围栏（越界目录 + 相似前缀 amy2 + 指向他人目录的符号链接逃逸）-> 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pool", "queues/x.txt", root=str(self.bob_pool_proj), env_from="pool:queues/pb_old.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

        amy2_dir = self.shared / "users" / "amy2" / "projects" / "pa"
        amy2_dir.mkdir(parents=True)
        (amy2_dir / "old.env").write_text("SECRET=amy2\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pool", "queues/x.txt", root=str(amy2_dir), env_from="pool:old.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

        # 在 amy 合法围栏内建符号链接指向 bob 目录 -> 远端 op_queue_read_env realpath 围栏拦截 403
        sym_to_bob = self.amy_pool_proj / "sym_bob"
        sym_to_bob.symlink_to(self.bob_pool_proj)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pool", "queues/x.txt", root=str(sym_to_bob), env_from="pool:queues/pb_old.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

        # .env 文件本身是符号链接指向 root 外部 -> 远端 _safe_join 拦截 403
        (self.amy_pool_proj / "queues" / "sym_env.env").symlink_to(self.bob_pool_proj / "queues" / "pb_old.env")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pool", "queues/x.txt", root=str(self.amy_pool_proj), env_from="pool:queues/sym_env.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

    def _assert_env_standalone_roots(self, snap, ok_w):
        # 3. 公共固定独立机默认围栏（<data_root>/users/<user>/projects/<proj>）：越界 403，合法目录放行
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pub1", "new_pub.txt", root=str(self.pub_dr / "projects" / "pa"), env_from="pub1:outside_pub.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)
        r_pub = QCTL.new_queue(self.amy, "pa", "pub1", "new_pub.txt", env_from="pub1:old_pub.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(r_pub["root"], str(self.pub_dr / "users" / "amy" / "projects" / "pa"))
        self.assertIn("PY=/pub/py\n", (self.pub_dr / "users" / "amy" / "projects" / "pa" / "new_pub.env").read_text(encoding="utf-8"))

        # 4. 独立机 data_root 围栏（未开 allow_outside_root 越界 403；~ 开头 data_root 按路径段拦截 403）
        out_mac = self.base / "outside_mac_a"
        out_mac.mkdir()
        (out_mac / "old.env").write_text("PY=/bad\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "mac_a", "new.txt", root=str(out_mac), env_from="mac_a:old.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

        fake_home = self.base / "tilde_home"
        (fake_home / "work" / "users/amy/projects/pa").mkdir(parents=True)
        (fake_home / "work" / "users/amy/projects/pa" / "ok_t.env").write_text("PY=/tilde/py\n", encoding="utf-8")
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "mac_tilde"\nssh = "u@192.0.2.25"\npython = "{sys.executable}"\n'
                f'platform_kind = "none"\nstandalone = true\nowner = "amy"\nusers = ["amy"]\n'
                f'data_root = "~/work"\n'
            )
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            # 越界目录在目标校验或远端 op_queue_read_env 实盘拦截 403
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(self.amy, "pa", "mac_a", "from_t_bad.txt", root=str(out_mac), env_from="mac_tilde:old.txt", snap=snap, worker_fn=ok_w)
            self.assertEqual(cm.exception.code, 403)
            # 无登记和 --root 时，源清单与新清单都按目标机家目录推导
            r_t = QCTL.new_queue(
                self.amy, "pa", "mac_tilde", "new_t.txt",
                env_from="mac_tilde:ok_t.txt", snap=snap, worker_fn=ok_w,
            )
            self.assertEqual(r_t["root"], str(fake_home / "work/users/amy/projects/pa"))
            self.assertIn("PY=/tilde/py\n", (fake_home / "work" / "users/amy/projects/pa" / "new_t.env").read_text(encoding="utf-8"))
            self.assertEqual(r_t["env_from"], "mac_tilde:ok_t.txt")

    def _assert_env_personal_access(self, snap, ok_w):
        # 5. 个人共享独立机非机主（含被共享管理员 boss！）：即使机主 bob 开了 allow_outside_root，管理员也不豁免目录围栏且只能动自己项目
        # 5a. 被共享管理员操作机主项目 pb -> need_host_project 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.boss, "pb", "s1", "q_steal.txt", root=str(self.bob_box_dr / "projects" / "pb"), env_from="bob_box:bob_only.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)
        # 5b. 被共享管理员操作自己项目 p_boss，但越出 users/boss/projects/ -> 不豁免管理员且不受 allow_outside_root 豁免，403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.boss, "p_boss", "bob_box", "q_out.txt", root=str(self.bob_box_dr / "projects" / "p_boss"), env_from="bob_box:bad_place.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)
        # 5c. 被共享管理员在自己围栏内建 symlink 指向机主目录 -> 远端 user_fence_inside 403
        sym_boss = self.bob_box_dr / "users" / "boss" / "projects" / "p_boss_sym"
        sym_boss.symlink_to(self.bob_box_dr / "projects" / "pb")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.boss, "p_boss", "bob_box", "q_sym.txt", root=str(sym_boss), env_from="bob_box:bob_only.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)
        # 5d. 被共享管理员在自己合法围栏下复用未登记 .env -> 成功
        r_boss_box = QCTL.new_queue(
            self.boss, "p_boss", "bob_box", "q_ok_boss.txt",
            env_from="bob_box:good_boss.txt", snap=snap, worker_fn=ok_w,
        )
        self.assertEqual(r_boss_box["root"], str(self.bob_box_dr / "users" / "boss" / "projects" / "p_boss"))
        self.assertIn("PY=/boss_box/py\n", (self.bob_box_dr / "users" / "boss" / "projects" / "p_boss" / "q_ok_boss.env").read_text(encoding="utf-8"))

        # 6. 他人个人私有主机（未共享给管理员）-> 管理员 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.boss, "p_boss", "s1", "q_priv.txt", env_from="bob_priv:bob_only.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

    def _assert_env_compute_permissions(self, ok_w, snap):
        from labmon import ephemeral as EP

        # 7. check_cross_project：源路径虽不在 pool:gpu 登记下，但在同共享盘 s1 上登记在 pb 名下 -> 409 拦截
        snap_cross = {
            "generated": int(time.time()), "hosts": list(self.host_entries),
            "regs": [{"host": "s1", "home": str(self.work_home), "queues": [
                {"root": str(self.amy_pool_proj), "jobs": "queues/old.txt", "project": "pb"},
            ]}],
        }
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "pool", "queues/cross.txt", env_from="pool:queues/old.txt", snap=snap_cross, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 409)

        # 8. projects.check_compute_target：项目 pa 可用算力仅限 ["s1"] 时，即使 amy 有权用 s2，--env-from s2:... 仍 403
        PJ.set_compute("pa", ["s1"], "amy", who=self.amy)
        try:
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(self.amy, "pa", "s1", "queues/oos.txt", root=str(self.amy_pool_proj), env_from="s2:queues/old.txt", snap=snap, worker_fn=ok_w)
            self.assertEqual(cm.exception.code, 403)
            self.assertIn("可用算力范围", cm.exception.msg)
        finally:
            PJ.set_compute("pa", None, "amy", who=self.amy)

        # 9. 普通用户无权源主机（s3）与无权源算力池（pool:secret）-> 403
        for bad_target in ("s3:queues/old.txt", "pool:secret:queues/old.txt"):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.new_queue(self.amy, "pa", "s1", "queues/noauth.txt", root=str(self.amy_pool_proj), env_from=bad_target, snap=snap, worker_fn=ok_w)
                self.assertEqual(cm.exception.code, 403)

        # 10. 推模式临时主机（经真实上游 ephemeral.push + ephemeral.overview_hosts 构造）-> caps.supports 400 拒绝，且不泄露给他人
        now_t = time.time()
        EP.push({
            "host_id": "colab-push", "instance_id": "inst-t4-1", "project": "pa",
            "label": "Colab T4", "spec": "T4", "gpus": [{"name": "T4", "util": 0}],
        }, who="amy", who_role="user", t=now_t)
        EP.push({
            "host_id": "colab-push-boss", "instance_id": "inst-a100-1", "project": "p_boss",
            "label": "Colab A100", "spec": "A100", "gpus": [{"name": "A100", "util": 0}],
        }, who="boss", who_role="admin", t=now_t)
        eph_hosts, _ = EP.overview_hosts([{"id": "pa", "title": "pa"}, {"id": "p_boss", "title": "p_boss"}], {}, {}, now_t)
        snap_eph = {"generated": int(now_t), "hosts": list(self.host_entries) + eph_hosts, "regs": []}
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.amy, "pa", "s1", "queues/from_eph.txt", root=str(self.amy_pool_proj), env_from="colab-push:queues/old.txt", snap=snap_eph, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("临时实例", cm.exception.msg)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.boss, "p_boss", "s1", "queues/from_eph_b.txt", root=str(self.boss_proj_dir), env_from="colab-push-boss:queues/old.txt", snap=snap_eph, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("临时实例", cm.exception.msg)
        # 他人（bob）不可探测 amy 的临时实例，统一 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(self.bob, "pb", "s1", "queues/from_eph_bob.txt", root=str(self.bob_pool_proj), env_from="colab-push:queues/old.txt", snap=snap_eph, worker_fn=ok_w)
        self.assertEqual(cm.exception.code, 403)

    def _assert_env_cross_host_fallback(self, snap, ok_w):
        # 11. 跨独立机回退（mac_a -> mac_b，未传 --root）：各自按独立机 data_root 推导，成功复用并隔离状态目录
        r_cross_sa = QCTL.new_queue(self.amy, "pa", "mac_b", "cloned.txt", env_from="mac_a:legacy.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual(r_cross_sa["host"], "mac_b")
        self.assertEqual(r_cross_sa["root"], str(self.mac_b_dr / "users/amy/projects/pa"))
        self.assertEqual(r_cross_sa["env_from"], "mac_a:legacy.txt")
        cloned_env = (self.mac_b_dr / "users/amy/projects/pa" / "cloned.env").read_text(encoding="utf-8")
        self.assertIn("PY=/mac_a/venv/python\n", cloned_env)
        self.assertIn("MODEL_TAG=v2\n", cloned_env)
        self.assertIn("QUEUE_STATE=results/_queue_cloned\n", cloned_env)
        self.assertNotIn("results/_ma", cloned_env)

        # 12. 出站 Agent 主机端到端走 AgentLink -> LabmonAgent.execute_op -> worker/ops.py:op_queue_read_env
        from labmon import agent as AG
        from labmon import labmon_agent as LA
        ag_dr = self.base / "ag_work"
        ag_wh = ag_dr / "labmon"
        ag_proj = ag_dr / "users/amy/projects/pa"
        ag_proj.mkdir(parents=True)
        (ag_wh / "worker").mkdir(parents=True)
        repo_w = Path(__file__).resolve().parent.parent / "labmon" / "worker"
        for fn in ("pure.py", "osutil.py", "ops.py"):
            (ag_wh / "worker" / fn).write_text((repo_w / fn).read_text(encoding="utf-8"), encoding="utf-8")
        (ag_proj / "ag_old.env").write_text("PY=/ag/venv/python\nQUEUE_STATE=results/_ag_old\nQUEUE_LOGS=results/_ag_log\n", encoding="utf-8")
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "ag_box"\ntransport = "agent"\nstandalone = true\n'
                f'owner = "amy"\nusers = ["amy"]\nworker_home = "{ag_wh}"\ndata_root = "{ag_dr}"\n'
            )
        ag_inst = LA.LabmonAgent(["https://127.0.0.1:1"], "ag_box", "lma_test", worker_home=str(ag_wh), data_root=str(ag_dr))
        seen_ops: list[tuple[str, bool]] = []

        def fake_ag_dispatch(hid, op, spec, *, timeout=None, need_primary=True):
            self.assertEqual(hid, "ag_box")
            seen_ops.append((op, bool(need_primary)))
            return ag_inst.execute_op(op, spec)

        with mock.patch.object(AG, "require_current_bundle", return_value=None), \
             mock.patch.object(AG, "dispatch", side_effect=fake_ag_dispatch):
            r_ag = QCTL.new_queue(self.amy, "pa", "ag_box", "ag_new.txt", env_from="ag_old.txt", snap=snap, worker_fn=ok_w)
        self.assertEqual((r_ag["host"], r_ag["env_from"]), ("ag_box", "ag_box:ag_old.txt"))
        self.assertEqual(seen_ops, [("queue_read_env", False), ("queue_new", True)])
        ag_new_env = (ag_proj / "ag_new.env").read_text(encoding="utf-8")
        self.assertIn("PY=/ag/venv/python\n", ag_new_env)
        self.assertIn("QUEUE_STATE=results/_queue_ag_new\n", ag_new_env)
        self.assertNotIn("results/_ag_old", ag_new_env)

    def test_env_from_disk_fallback_http_multiuser_order(self):
        """#887：同进程 HTTP POST /api/queue/new 多用户双序（先管理员后普通用户 + 先普通用户后管理员）与越权/404 边界集成验证。"""
        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        boss_op = bearer_opener(self.boss_tok)
        amy_op = bearer_opener(self.amy_tok)

        def _post(url: str, data: dict):
            return post_req(f"{base}{url}", json.dumps(data).encode())

        try:
            snap_empty = {"generated": int(time.time()), "hosts": list(self.host_entries), "regs": []}
            with mock.patch.object(SV, "snapshot", return_value=snap_empty), \
                 mock.patch.object(A, "worker", return_value={"rc": 0, "out": "added\n", "err": ""}):
                # 顺序 1：先管理员后普通用户
                with boss_op.open(_post("/api/queue/new", {
                    "project": "p_boss", "host": "s1", "jobs": "queues/http_b1.txt",
                    "env_from": "s1:queues/old.txt",
                })) as r:
                    d_b1 = json.loads(r.read())
                    self.assertTrue(d_b1["ok"])
                    self.assertEqual(d_b1["env_from"], "s1:queues/old.txt")
                self.assertIn("PY=/opt/boss/python\n", (self.boss_proj_dir / "queues" / "http_b1.env").read_text(encoding="utf-8"))

                with amy_op.open(_post("/api/queue/new", {
                    "project": "pa", "host": "pool", "jobs": "queues/http_a1.txt",
                    "env_from": "pool:queues/old.txt",
                })) as r:
                    d_a1 = json.loads(r.read())
                    self.assertTrue(d_a1["ok"])
                    self.assertEqual(d_a1["env_from"], "pool:gpu:queues/old.txt")
                self.assertIn("PY=/opt/venv/bin/python\n", (self.amy_pool_proj / "queues" / "http_a1.env").read_text(encoding="utf-8"))

                # 顺序 2：先普通用户后管理员
                with amy_op.open(_post("/api/queue/new", {
                    "project": "pa", "host": "pool", "jobs": "queues/http_a2.txt",
                    "env_from": "queues/old.txt",
                })) as r:
                    d_a2 = json.loads(r.read())
                    self.assertTrue(d_a2["ok"])
                    self.assertEqual(d_a2["env_from"], "pool:gpu:queues/old.txt")

                with boss_op.open(_post("/api/queue/new", {
                    "project": "p_boss", "host": "s1", "jobs": "queues/http_b2.txt",
                    "env_from": "queues/old.txt",
                })) as r:
                    d_b2 = json.loads(r.read())
                    self.assertTrue(d_b2["ok"])
                    self.assertEqual(d_b2["env_from"], "s1:queues/old.txt")

                self._assert_env_http_errors(amy_op, _post)
        finally:
            srv.shutdown()
            srv.server_close()

    def _assert_env_http_errors(self, amy_op, _post):
        # 普通用户越权源主机 / 越界目录 -> HTTP 403；磁盘不存在 -> HTTP 404
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/new", {
                "project": "pa", "host": "s1", "jobs": "queues/http_forbid.txt",
                "root": str(self.amy_pool_proj), "env_from": "s3:queues/old.txt",
            }))
        self.assertEqual(cm.exception.code, 403)

        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/new", {
                "project": "pa", "host": "pool", "jobs": "queues/http_oob.txt",
                "root": str(self.bob_pool_proj), "env_from": "pool:queues/pb_old.txt",
            }))
        self.assertEqual(cm.exception.code, 403)

        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/new", {
                "project": "pa", "host": "pool", "jobs": "queues/http_404.txt",
                "env_from": "pool:queues/missing_disk.txt",
            }))
        self.assertEqual(cm.exception.code, 404)
        self.assertFalse((self.amy_pool_proj / "queues" / "http_404.txt").exists())


class OrphanAndDrainingPoolTest(LargeTest):
    """#902：退池成员机收尾、已删孤儿池与移出成员收尾（queue kill/ls/log/rm/move --from 与 pause/resume）及跨项目防枚举隔离。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.wh = self.root / "wh"
        (self.wh / "hosts" / "h1").mkdir(parents=True)
        (self.wh / "hosts" / "h2").mkdir(parents=True)
        (self.wh / "hosts" / "h3").mkdir(parents=True)

        self.pa_root = self.root / "shared" / "pa"
        self.pb_root = self.root / "shared" / "pb"
        self.pc_root = self.root / "shared" / "pc"
        for pr in (self.pa_root, self.pb_root, self.pc_root):
            (pr / "_st").mkdir(parents=True)
            (pr / "_lg").mkdir(parents=True)

        (self.pa_root / "q_old.txt").write_text("j_run | python run.py\nj_pend | python pend.py\nj_move | python mv.py\n", encoding="utf-8")
        (self.pa_root / "q_old.env").write_text("QUEUE_STATE=_st\nQUEUE_LOGS=_lg\n", encoding="utf-8")
        (self.pa_root / "_lg" / "j_run.log").write_text("step 1\nstep 2 loss=0.12\n", encoding="utf-8")

        (self.pa_root / "q_h1.txt").write_text("h1_j0 | python base.py\n", encoding="utf-8")
        (self.pa_root / "q_h1.env").write_text("QUEUE_STATE=_st_h1\nQUEUE_LOGS=_lg_h1\n", encoding="utf-8")

        (self.pb_root / "qb_old.txt").write_text("jb_run | python b.py\njb_pend | python b2.py\n", encoding="utf-8")
        (self.pb_root / "qb_old.env").write_text("QUEUE_STATE=_st\nQUEUE_LOGS=_lg\n", encoding="utf-8")
        (self.pb_root / "_lg" / "jb_run.log").write_text("bob secret log\n", encoding="utf-8")

        self.hosts_path = self.root / "hosts.toml"
        self.env_patch = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state_dir),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_LAN": "on",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(self.tmp.cleanup)

        self.boss_tok = make_token("boss", role="admin", scopes=("admin",))
        self.amy_tok = make_token("amy", role="user", scopes=("project",))
        self.bob_tok = make_token("bob", role="user", scopes=("project",))
        self.carol_tok = make_token("carol", role="user", scopes=("project",))
        # h1 对 amy 开放单机访问；h2、h3 不对 amy 开放单机 users（模拟仅经算力池获得权限的普通成员）
        self.hosts_base = (
            f'[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.wh.as_posix()}"\nusers = ["amy", "bob"]\n'
            f'[[hosts]]\nid = "h2"\nssh = "u@192.0.2.2"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.wh.as_posix()}"\n'
            f'[[hosts]]\nid = "h3"\nssh = "u@192.0.2.3"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.wh.as_posix()}"\n'
        )
        self.hosts_path.write_text(
            self.hosts_base + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1"]\nmembers = ["amy"]\n',
            encoding="utf-8",
        )

        def _local_ssh(_h, remote, stdin="", timeout=None):
            r = subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout + r.stderr

        self.ssh_patch = mock.patch.object(WCTL, "ssh", side_effect=_local_ssh)
        self.ssh_patch.start()
        self.addCleanup(self.ssh_patch.stop)


        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")
        PJ.put_config("pc", 'id = "pc"\n', owner="carol")
        PJ.put_config("p_boss", 'id = "p_boss"\n', owner="boss")

        self.boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "token", "k_boss")
        self.amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k_amy")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "token", "k_bob")
        self.carol = U.Ident("carol", "user", frozenset({"read", "project"}), "token", "k_carol")

    def _build_entries(self, extra_status: dict[str, dict]) -> list[dict]:
        """经真实上游 overview._host_entry() 构造快照 hosts（并验证配置态与快照态能力等价）。"""
        from labmon import caps as CP
        from labmon import overview as OV

        pm = CF.pools()
        t_now = time.time()
        sd = ST.state_dir()
        entries = []
        for raw_h in CF.all_hosts():
            hd = CF.host_defaults(raw_h)
            entry = OV._host_entry(hd, None, None, False, None, sd, t_now, pool_map=pm)
            entry["worker_up"] = True
            entry["status"] = extra_status.get(str(hd["id"]), {"running": [], "waiting": []})
            self.assertEqual(CP.host_caps(hd, pool_map=pm), CP.caps_of_entry(entry))
            entries.append(entry)
        return entries

    def test_log_prefers_online_runner_then_pool_then_peers(self):
        job = dict(project="pa", shared="g", name="j_run", root=str(self.pa_root), queue="q_old.txt")
        entries = self._build_entries({
            "h2": {"running": [dict(job, queue="other.txt")]},
            "h3": {"running": [job]},
        })
        reg = dict(root=job["root"], jobs=job["queue"], project="pa", shared="g")
        snap = {"hosts": entries, "regs": [{"host": "pool:g", "queues": [reg]}]}
        calls = []

        def ssh(host, cmd, stdin=""):
            calls.append(host["id"])
            return (0, '{"ok":true,"lines":[]}') if host["id"] == "h2" else (255, "断开")

        for online, expected in [(True, ["h3", "h1", "h2"]), (False, ["h1", "h2"])]:
            next(e for e in entries if e["id"] == "h3")["worker_up"] = online
            calls.clear()
            result = QCTL.read_job_log(self.amy, "pa", "pool:g", job["queue"], job["name"], snap=snap, ssh_fn=ssh)
            self.assertEqual(result["host"], "pool:g")
            self.assertEqual(calls, expected)

    def test_kill_pool_ex_member_draining_and_isolation(self):
        """#902：正常池退池成员机（含 active_hosts 为空、成员机迁入新池带不同围栏）的共享收尾任务可被 queue kill，同机非该池任务严格隔离。"""
        # pool:g 仅含 h1；h2 已退池进入带不同 user_root_prefix 的 pool:other，但 h2 仍在跑 pa 的 shared=="g" 任务与一条非该池单机任务
        self.hosts_path.write_text(
            self.hosts_base
            + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1"]\nmembers = ["amy"]\n'
            + '\n[pools.other]\nlabel = "其他池"\nhosts = ["h2"]\nmembers = ["bob"]\nuser_root_prefix = "/other_only/{user}"\n',
            encoding="utf-8",
        )
        entries = self._build_entries({
            "h1": {"running": [], "waiting": []},
            "h2": {
                "running": [
                    {"project": "pa", "name": "j_drain", "pid": 7101, "t0": 1730000000.0,
                     "root": str(self.pa_root), "queue": "q_old.txt", "shared": "g"},
                    {"project": "pa", "name": "j_solo", "pid": 7102, "t0": 1730000010.0,
                     "root": str(self.pa_root), "queue": "q_h1.txt"},
                ],
                "waiting": [],
            },
        })
        snap = {"generated": int(time.time()), "hosts": entries, "regs": []}

        # 1. 普通用户 amy 无 h2 单机权限，且 h2 已迁入带不同围栏的 pool:other，但仍能经 pool:g 终止退池收尾任务 j_drain
        r = QCTL.kill_job(self.amy, "pa", "pool:g", "j_drain", snap=snap)
        self.assertTrue(r["ok"])
        self.assertEqual((r["host"], r["pid"]), ("h2", 7101))
        self.assertIn("退池收尾", r["out"])

        # 2. 同机非该池任务 j_solo（无 shared=="g"）绝不被 pool:g 误匹配
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(self.amy, "pa", "pool:g", "j_solo", snap=snap)
        self.assertEqual(cm.exception.code, 404)

        # 3. 当 pool:g 的 active_hosts 全部已归还为空，但 h2 仍在收尾时仍可终止
        self.hosts_path.write_text(
            f'[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.wh.as_posix()}"\nreturned = "2026-11-01 10:00"\n'
            f'[[hosts]]\nid = "h2"\nssh = "u@192.0.2.2"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.wh.as_posix()}"\n'
            + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1"]\nmembers = ["amy"]\n',
            encoding="utf-8",
        )
        entries_empty_act = self._build_entries({
            "h2": {
                "running": [
                    {"project": "pa", "name": "j_drain2", "pid": 7109, "t0": 1730000020.0,
                     "root": str(self.pa_root), "queue": "q_old.txt", "shared": "g"},
                ],
                "waiting": [],
            },
        })
        snap_empty_act = {"generated": int(time.time()), "hosts": entries_empty_act, "regs": []}
        r2 = QCTL.kill_job(self.amy, "pa", "pool:g", "j_drain2", snap=snap_empty_act)
        self.assertEqual((r2["host"], r2["pid"]), ("h2", 7109))

    def test_orphan_pool_http_kill_ls_log_rm_move_pause_and_isolation(self):
        """#902：已删孤儿池下管理员与无单机权限普通用户的端到端 HTTP 收尾（kill/ls/log/rm/move --from/pause/resume）与跨项目防枚举隔离。"""
        snap = self._write_orphan_snapshot()

        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        boss_op = bearer_opener(self.boss_tok)
        amy_op = bearer_opener(self.amy_tok)
        bob_op = bearer_opener(self.bob_tok)
        carol_op = bearer_opener(self.carol_tok)

        def _post(path: str, payload: dict):
            return post_req(f"{base}{path}", json.dumps(payload).encode())

        try:
            self._assert_orphan_kill_and_reads(amy_op, _post, boss_op, base)
            self._assert_orphan_queue_edits(amy_op, _post, boss_op)
            self._assert_orphan_pause_resume(amy_op, _post, snap, boss_op, carol_op)
            self._assert_orphan_isolation(bob_op, _post, carol_op, base)
            self._assert_pool_membership_revoked(amy_op, _post, carol_op)
        finally:
            srv.shutdown()
            srv.server_close()

    def _write_orphan_snapshot(self):
        # 仅保留无池的 hosts.toml（原 pool:old 已被彻底移除；amy 对 h2 无单机 users 权限）
        self.hosts_path.write_text(self.hosts_base, encoding="utf-8")
        entries = self._build_entries({
            "h1": {"running": [], "waiting": []},
            "h2": {
                "running": [
                    {"project": "pa", "name": "j_run", "pid": 8201, "t0": 1730000100.0,
                     "root": str(self.pa_root), "queue": "q_old.txt", "shared": "old"},
                    {"project": "pb", "name": "jb_run", "pid": 8202, "t0": 1730000110.0,
                     "root": str(self.pb_root), "queue": "qb_old.txt", "shared": "old"},
                ],
                "waiting": [],
                "overrides": [],
            },
        })
        # 故意把 h2 的 home 置空一份以验证 _snap_running_names 不依赖 home 也能拦住孤儿池在跑任务
        entries_no_home = [{**e, **({"home": None} if e["id"] == "h2" else {})} for e in entries]
        snap = {
            "generated": int(time.time()),
            "hosts": entries_no_home,
            "regs": [
                {
                    "host": "pool:old", "state": "pool", "pool_id": "old", "home": str(self.wh), "stale": False,
                    "queues": [
                        {"root": str(self.pa_root), "jobs": "q_old.txt", "project": "pa", "shared": "old"},
                        {"root": str(self.pb_root), "jobs": "qb_old.txt", "project": "pb", "shared": "old"},
                    ],
                },
                {
                    "host": "h1", "state": "active", "home": str(self.wh), "stale": False,
                    "queues": [{"root": str(self.pa_root), "jobs": "q_h1.txt", "project": "pa"}],
                },
            ],
        }
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        return snap

    def _assert_orphan_kill_and_reads(self, amy_op, _post, boss_op, base):
        # 1. queue kill：项目主人可终止孤儿池任务并重试，其他管理员不能借去重绕过鉴权
        with amy_op.open(_post("/api/queue/kill", {"project": "pa", "host": "pool:old", "job": "j_run"})) as r:
            dk = json.loads(r.read())
            self.assertTrue(dk["ok"])
            self.assertEqual((dk["host"], dk["pid"]), ("h2", 8201))
            self.assertIn("pool:old", dk["out"])
        kill = {"project": "pa", "host": "pool:old", "job": "j_run"}
        with self.assertRaises(urllib.error.HTTPError) as cm:
            boss_op.open(_post("/api/queue/kill", kill))
        self.assertEqual(cm.exception.code, 403)
        with amy_op.open(_post("/api/queue/kill", kill)) as r:
            dk_b = json.loads(r.read())
            self.assertTrue(dk_b["ok"])
            self.assertTrue(dk_b["dedup"])

        # 2. queue ls：指定 host=pool:old 与省略 host 均能看到 pa 的孤儿池残留登记（且绝不混入 pb）
        with amy_op.open(f"{base}/api/queue/ls?project=pa&host=pool:old") as r:
            dl = json.loads(r.read())
            self.assertEqual([q["jobs"] for q in dl["queues"]], ["q_old.txt"])
        with amy_op.open(f"{base}/api/queue/ls?project=pa") as r:
            dl_all = json.loads(r.read())
            self.assertIn("q_old.txt", {q["jobs"] for q in dl_all["queues"]})
            self.assertNotIn("qb_old.txt", {q["jobs"] for q in dl_all["queues"]})

        # 3. queue log：无单机权限普通用户 amy 可读孤儿池残留清单的任务日志
        with amy_op.open(f"{base}/api/queue/log?project=pa&host=pool:old&jobs=q_old.txt&job=j_run") as r:
            dlg = json.loads(r.read())
            self.assertTrue(dlg["ok"])
            self.assertIn("loss=0.12", dlg["text"])

    def _assert_orphan_queue_edits(self, amy_op, _post, boss_op):
        # 4. queue rm：在跑任务 j_run 仍被 409 硬拦截，待跑任务 j_pend 可正常移除
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/rm", {
                "project": "pa", "host": "pool:old", "jobs": "q_old.txt", "names": ["j_run"],
            }))
        self.assertEqual(cm.exception.code, 409)

        with amy_op.open(_post("/api/queue/rm", {
            "project": "pa", "host": "pool:old", "jobs": "q_old.txt", "names": ["j_pend"],
        })) as r:
            drm = json.loads(r.read())
            self.assertEqual(drm["removed"], ["j_pend"])

        # 5. queue move --from pool:old → h1 允许移出；--to pool:old 严格拒绝
        with amy_op.open(_post("/api/queue/move", {
            "project": "pa", "from_host": "pool:old", "from_jobs": "q_old.txt",
            "to_host": "h1", "to_jobs": "q_h1.txt", "names": ["j_move"],
        })) as r:
            dmv = json.loads(r.read())
            self.assertEqual(dmv["moved"], ["j_move"])
        self.assertIn("j_move | python mv.py", (self.pa_root / "q_h1.txt").read_text(encoding="utf-8"))

        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/move", {
                "project": "pa", "from_host": "h1", "from_jobs": "q_h1.txt",
                "to_host": "pool:old", "to_jobs": "q_old.txt", "names": ["h1_j0"],
            }))
        self.assertEqual(cm.exception.code, 403)

        # 6. queue add / par / retry / new 在已删孤儿池上一律拒绝（他人项目 403，管理员自己的项目报池不存在）
        for ep, payload in (
            ("/api/queue/add", {"project": "pa", "host": "pool:old", "jobs": "q_old.txt", "lines": ["x1 | echo 1"]}),
            ("/api/queue/par", {"project": "pa", "host": "pool:old", "jobs": "q_old.txt", "par": 2}),
            ("/api/queue/retry", {"project": "pa", "host": "pool:old", "jobs": "q_old.txt", "names": ["j_run"]}),
            ("/api/queue/new", {"project": "pa", "host": "pool:old", "jobs": "q_new.txt"}),
        ):
            with self.subTest(endpoint=ep, role="user"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post(ep, payload))
                self.assertEqual(cm.exception.code, 403)
            with self.subTest(endpoint=ep, role="admin"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    boss_op.open(_post(ep, payload))
                self.assertEqual(cm.exception.code, 403)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    boss_op.open(_post(ep, dict(payload, project="p_boss")))
                self.assertEqual(cm.exception.code, 400)

    def _assert_orphan_pause_resume(self, amy_op, _post, snap, boss_op, carol_op):
        # 7. pause / resume --host pool:old 支持收尾定位到 h2；focus 不开放孤儿池；且守住 need_pause
        ov_calls: list[tuple] = []

        def fake_ovr(action, kind, tgt, hs, until, now, **kw):
            ov_calls.append((action, kind, tgt, list(hs), now, kw.get("by"), kw.get("host_pools")))
            return [{"host": h, "rc": 0, "out": f"生效中：暂停 {tgt}，一直\n"} for h in hs]

        with mock.patch.object(WCTL, "override_each", side_effect=fake_ovr):
            with amy_op.open(_post("/api/override/pause", {"target": "pa", "hosts": ["pool:old"], "now": True})) as r:
                dp = json.loads(r.read())
                self.assertEqual(dp["rc"], 0)
            self.assertEqual(ov_calls[-1][0:4], ("add", "pause", "pa", ["h2"]))
            self.assertEqual(ov_calls[-1][6], {"h2": "old"})

            with amy_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]})) as r:
                dr = json.loads(r.read())
                self.assertEqual(dr["rc"], 0)
            self.assertEqual(ov_calls[-1][0:4], ("rm", "pause", "pa", ["h2"]))

            # focus 对已删孤儿池拒绝 403
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/override/focus", {"target": "pa", "hosts": ["pool:old"]}))
            self.assertEqual(cm.exception.code, 403)

            # 若 h2 上存在管理员下的暂停，普通用户 resume --host pool:old 仍被 need_pause 403 拦截
            snap_paused = json.loads(json.dumps(snap))
            snap_paused["hosts"][1]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "boss", "pool": "old"}]
            ST.save_json(ST.state_dir() / "snapshot.json", snap_paused)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]}))
            self.assertEqual(cm.exception.code, 403)

            # 7b. 孤儿池 pause --now 停掉任务后（running 已清空，overrides 留有带 pool="old" 的 pause）：
            # amy 仍可经 resume --host pool:old 解除自己下的暂停；boss 暂停的需先接手项目再解除；carol 仍 403 防枚举
            snap_after_now = json.loads(json.dumps(snap))
            snap_after_now["hosts"][1]["status"]["running"] = []
            snap_after_now["hosts"][1]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "amy", "pool": "old"}]
            ST.save_json(ST.state_dir() / "snapshot.json", snap_after_now)
            with amy_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]})) as r:
                dr2 = json.loads(r.read())
                self.assertEqual(dr2["rc"], 0)
            self.assertEqual(ov_calls[-1][0:4], ("rm", "pause", "pa", ["h2"]))

            # 管理员下的暂停在 running 清空后：amy 与未接手的 boss 均为 403
            snap_after_boss = json.loads(json.dumps(snap_after_now))
            snap_after_boss["hosts"][1]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "boss", "pool": "old"}]
            ST.save_json(ST.state_dir() / "snapshot.json", snap_after_boss)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]}))
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                boss_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]}))
            self.assertEqual(cm.exception.code, 403)
            PJ.set_owner("pa", "boss", "boss")
            with boss_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:old"]})) as r:
                dr_boss = json.loads(r.read())
                self.assertEqual(dr_boss["rc"], 0)
            PJ.set_owner("pa", "amy", "boss")
            self.assertEqual(ov_calls[-1][0:4], ("rm", "pause", "pa", ["h2"]))

            # carol 持 pc 探测 resume --host pool:old（running 清空态）仍严格 403 防枚举
            with self.assertRaises(urllib.error.HTTPError) as cm:
                carol_op.open(_post("/api/override/resume", {"target": "pc", "hosts": ["pool:old"]}))
            self.assertEqual(cm.exception.code, 403)
            err_c = cm.exception.read().decode("utf-8", errors="replace")
            for secret in ("h2", "pa", "pb"):
                self.assertNotIn(secret, err_c)

            # 7c. 活跃池退池成员机（active_hosts=["h1"]，h2 退池，pause --now 后 h2 running 为空且挂着带 pool="g" 的 pause）：
            # resume --host pool:g 同时覆盖 h1 与退池机 h2，不残留幽灵暂停；同盘他池与异盘单机暂停绝不被误带入
            self.hosts_path.write_text(
                self.hosts_base + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1"]\nmembers = ["amy"]\n',
                encoding="utf-8",
            )
            snap_ex_paused = json.loads(json.dumps(snap_after_now))
            snap_ex_paused["hosts"][1]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "amy", "pool": "g"}]
            snap_ex_paused["hosts"].append({
                "id": "h_other", "worker_up": True, "home": self.wh.as_posix(), "standalone": False,
                "status": {"running": [], "waiting": [], "overrides": [{"kind": "pause", "target": "pa", "by": "amy"}]},
            })
            ST.save_json(ST.state_dir() / "snapshot.json", snap_ex_paused)
            with amy_op.open(_post("/api/override/resume", {"target": "pa", "hosts": ["pool:g"]})) as r:
                dr_ex = json.loads(r.read())
                self.assertEqual(dr_ex["rc"], 0)
            self.assertEqual(ov_calls[-1][0:4], ("rm", "pause", "pa", ["h1", "h2"]))
            self.hosts_path.write_text(self.hosts_base, encoding="utf-8")
            ST.save_json(ST.state_dir() / "snapshot.json", snap)

    def _assert_orphan_isolation(self, bob_op, _post, carol_op, base):
        # 8. 严格防枚举与跨项目隔离：
        # (a) bob 尝试操作 amy 的项目 pa -> 403
        for ep, payload in (
            ("/api/queue/kill", {"project": "pa", "host": "pool:old", "job": "j_run"}),
            ("/api/queue/rm", {"project": "pa", "host": "pool:old", "jobs": "q_old.txt", "names": ["j_run"]}),
            ("/api/override/pause", {"target": "pa", "hosts": ["pool:old"]}),
        ):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                bob_op.open(_post(ep, payload))
            self.assertEqual(cm.exception.code, 403)

        # (b) carol 持本人项目 pc（无 pool:old 任何运行任务或登记）探测 pool:old 与 pool:nope -> 均回 403 且绝不泄露 h2/pa/pb
        for probe_pool in ("pool:old", "pool:nope"):
            for method, path, payload in (
                ("POST", "/api/queue/kill", {"project": "pc", "host": probe_pool, "job": "j_run"}),
                ("GET", f"/api/queue/ls?project=pc&host={probe_pool}", None),
                ("GET", f"/api/queue/log?project=pc&host={probe_pool}&jobs=q_old.txt&job=j_run", None),
                ("POST", "/api/queue/rm", {"project": "pc", "host": probe_pool, "jobs": "q_old.txt", "names": ["j_run"]}),
                ("POST", "/api/queue/move", {"project": "pc", "from_host": probe_pool, "from_jobs": "q_old.txt", "to_host": "h1", "to_jobs": "q_h1.txt", "names": ["j_run"]}),
                ("POST", "/api/override/pause", {"target": "pc", "hosts": [probe_pool]}),
            ):
                with self.subTest(probe_pool=probe_pool, path=path):
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        if method == "GET":
                            carol_op.open(f"{base}{path}")
                        else:
                            carol_op.open(_post(path, payload))
                    self.assertEqual(cm.exception.code, 403)
                    body_err = cm.exception.read().decode("utf-8", errors="replace")
                    for secret in ("h2", "pa", "pb", "jb_run"):
                        self.assertNotIn(secret, body_err)

    def _assert_pool_membership_revoked(self, amy_op, _post, carol_op):
        # 9. 池仍在 hosts.toml 但 amy 被移出 members 后的在跑收尾（POOL_NOT_MEMBER 场景）：
        # amy 仍可通过 pool:old 终止自己项目 pa 的在跑任务，不能再 add；carol 仍被 403 挡住防枚举
        self.hosts_path.write_text(
            self.hosts_base + '\n[pools.old]\nlabel = "原池"\nhosts = ["h2"]\nmembers = ["bob"]\n',
            encoding="utf-8",
        )
        with amy_op.open(_post("/api/queue/kill", {"project": "pa", "host": "pool:old", "job": "j_run"})) as r:
            dk_nm = json.loads(r.read())
            self.assertTrue(dk_nm["ok"])
            self.assertEqual(dk_nm["host"], "h2")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            amy_op.open(_post("/api/queue/add", {
                "project": "pa", "host": "pool:old", "jobs": "q_old.txt", "lines": ["x2 | echo 2"],
            }))
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            carol_op.open(_post("/api/queue/kill", {"project": "pc", "host": "pool:old", "job": "j_run"}))
        self.assertEqual(cm.exception.code, 403)

    def test_pool_resume_same_home_other_pool_not_resumed(self):
        """#902（PR #910 P2 回归）：双池同 worker_home 时 resume --host pool:g 绝不误撤他池或单机暂停；
        经 pause --host pool:<pid> 写入 pool 标记后，退池/删池且 running 清空仍精准恢复，且迁入他池改单机暂停后不误撤。"""

        wh_s = self.wh.as_posix()
        self.hosts_path.write_text(
            self.hosts_base
            + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h1"]\nmembers = ["amy"]\n'
            + '\n[pools.other]\nlabel = "共有池Other"\nhosts = ["h3"]\nmembers = ["amy"]\n',
            encoding="utf-8",
        )
        # 1. 双池共用同一 worker_home：h3 属于 pool:other，挂着单机暂停（无 pool 标记）或 pool:other 暂停；
        #    h2 已退池并迁入 pool:other，挂着之前由 pool:g 下发的暂停（带 pool="g"）
        snap = {
            "t": 1700000100.0,
            "hosts": [
                {"id": "h1", "worker_up": True, "home": wh_s, "standalone": False,
                 "status": {"running": [], "waiting": [], "shared_pools": ["g"],
                            "overrides": [{"kind": "pause", "target": "pa", "by": "amy", "pool": "g"}]}},
                {"id": "h2", "worker_up": True, "home": wh_s, "standalone": False,
                 "status": {"running": [], "waiting": [], "shared_pools": ["other"],
                            "overrides": [{"kind": "pause", "target": "pa", "by": "amy", "pool": "g"}]}},
                {"id": "h3", "worker_up": True, "home": wh_s, "standalone": False,
                 "status": {"running": [], "waiting": [], "shared_pools": ["other"],
                            "overrides": [{"kind": "pause", "target": "pa", "by": "amy"}]}},
            ],
            "regs": [],
        }
        # resume --host pool:g 应仅恢复 h1 与带 pool="g" 标记的退池机 h2，绝不碰同盘他池 h3 的单机暂停
        exp = QCTL.expand_override_hosts(self.amy, "pa", ["pool:g"], verb="resume", snap=snap)
        self.assertEqual(exp[0], ["h1", "h2"])
        self.assertEqual(exp[1], {"h2"})

        # 若 h3 挂着显式 pool="other" 暂停，且 h2 已被用户改成单机暂停（无 pool）或 pool="other"：
        # resume --host pool:g 只能恢复 h1，h2 与 h3 均不被误撤
        snap2 = json.loads(json.dumps(snap))
        snap2["hosts"][1]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "amy"}]
        snap2["hosts"][2]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "amy", "pool": "other"}]
        exp2 = QCTL.expand_override_hosts(self.amy, "pa", ["pool:g"], verb="resume", snap=snap2)
        self.assertEqual(exp2[0], ["h1"])
        self.assertEqual(exp2[1], set())

        # 2. 兼容无 pool 字段的旧暂停：仅当主机按项目范围认领目标池（WP.consumes(st, pid, project)）时才命中；
        #    仅替他项目 pb 外援 pool:g 的借用机 h3（shared_scope={"g": ["pb"]}）绝不误撤 pa 的单机暂停
        snap_legacy = json.loads(json.dumps(snap2))
        snap_legacy["hosts"][1]["status"]["shared_pools"] = ["g"]
        snap_legacy["hosts"][2]["status"]["shared_pools"] = ["g"]
        snap_legacy["hosts"][2]["status"]["shared_scope"] = {"g": ["pb"]}
        snap_legacy["hosts"][2]["status"]["overrides"] = [{"kind": "pause", "target": "pa", "by": "amy"}]
        exp_leg = QCTL.expand_override_hosts(self.amy, "pa", ["pool:g"], verb="resume", snap=snap_legacy)
        self.assertEqual(exp_leg[0], ["h1", "h2"])
        self.assertEqual(exp_leg[1], {"h2"})
        # 若 h3 的 shared_scope 包含 pa，则合法命中
        snap_legacy["hosts"][2]["status"]["shared_scope"] = {"g": ["pa"]}
        exp_leg_pa = QCTL.expand_override_hosts(self.amy, "pa", ["pool:g"], verb="resume", snap=snap_legacy)
        self.assertEqual(exp_leg_pa[0], ["h1", "h2", "h3"])
        self.assertEqual(exp_leg_pa[1], {"h2", "h3"})

        self._assert_pause_pool_argument(snap2)

    def _assert_pause_pool_argument(self, snap2):
        from labmon import api as API

        # 3. 端到端写入校验：api.override("pause", "pa", ["pool:g"], ...) 向 override_each 传 host_pools；
        #    worker/cli.py --pool g 真实落盘 pool="g"，后续单机 pause（无 --pool）自动覆盖清掉 pool 字段
        ST.save_json(ST.state_dir() / "snapshot.json", snap2)
        seen_kw: list[dict] = []

        def fake_ovr(action, kind, target, hosts, *args, **kwargs):
            seen_kw.append({"action": action, "kind": kind, "target": target, "hosts": list(hosts), **kwargs})
            return [{"host": h, "rc": 0, "out": f"生效中：暂停 {target}\n"} for h in hosts]

        with mock.patch.object(WCTL, "override_each", side_effect=fake_ovr):
            res = API.override("pause", "pa", ["pool:g"], None, True, by="amy", own=True, who=self.amy)
        self.assertEqual(res["rc"], 0)
        self.assertEqual(seen_kw[-1]["hosts"], ["h1"])
        self.assertEqual(seen_kw[-1].get("host_pools"), {"h1": "g"})

        # 真实 workerctl.override_each SSH 参数拼接（含 --pool 与非池暂停不含 --pool）+ worker/cli.py 落盘与单机覆盖清 pool 验证
        ssh_cmds: list[str] = []

        def cap_ssh(_h, remote, stdin="", timeout=None):
            ssh_cmds.append(remote)
            return 0, "生效中：暂停 pa\n"

        with mock.patch.object(WCTL, "ssh", side_effect=cap_ssh):
            WCTL.override_each("add", "pause", "pa", ["h1", "h3"], host_pools={"h1": "g"})
        self.assertIn("--pool g", ssh_cmds[0])
        self.assertNotIn("--pool", ssh_cmds[1])

        wh_tmp = Path(self.tmp.name) / "w_ovr_home"
        with mock.patch.object(WCLI._C, "HOME", str(wh_tmp)):
            self.assertEqual(WCLI.main(["override", "add", "pause", "pa", "--by", "amy", "--pool", "g", "--host", "h2"]), 0)
            ovr_path = wh_tmp / "hosts" / "h2" / "overrides.json"
            rows = json.loads(ovr_path.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].get("pool"), "g")
            self.assertEqual(rows[0].get("by"), "amy")
            # 单机覆盖不传 --pool：自动清除旧 pool 标记，避免后续被原池误恢复
            self.assertEqual(WCLI.main(["override", "add", "pause", "pa", "--by", "amy", "--host", "h2"]), 0)
            rows2 = json.loads(ovr_path.read_text(encoding="utf-8"))
            self.assertNotIn("pool", rows2[0])


if __name__ == "__main__":
    unittest.main()
