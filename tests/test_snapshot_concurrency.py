"""全量采集与跨线程、跨进程局部回执的确定性交错。"""
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from types import SimpleNamespace

from labmon import config, lease, overview, projects, queuectl, serve, snapshot_owner as owner, state, util, waits
from tests.fixtures import isolated, make_token, memory_request
from tests.sizes import LargeTest, MediumTest


def _begin():
    return owner.begin_collect(is_primary=lease.primary)


def _publish(candidate, base):
    return owner.publish(candidate, base, reg_key=config.reg_key, is_primary=lease.primary,
                         clock=util.now, grace=overview.REG_GONE_S)


class CollectionTest(MediumTest):
    def setUp(self):
        self.root = isolated(self, reset_overview=True)
        self.path = state.overview_snapshot_path()
        self.target = dict(host="h", home="/d", root="/r", jobs="a.txt", project="p")
        self.old = dict(generated=1, hosts=[], projects=[dict(id="p", alerts=1, alert_msgs=["旧提醒"])],
                        regs=[dict(host="h", home="/d", queues=[dict(root="/r", jobs="a.txt", project="p", per_host=1)])])
        state.save_json(self.path, self.old)
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))

    def paused(self, action):
        ready, resume = threading.Barrier(2, timeout=5), threading.Event()

        def run():
            base = _begin()
            ready.wait()
            self.assertTrue(resume.wait(5))
            return action(base)
        task = self.pool.submit(run)
        ready.wait()
        return resume, task

    def test_limit_change_clear_and_revert(self):
        for limit in (7, None, 1):
            candidate = state.snapshot()
            resume, task = self.paused(lambda base: _publish(candidate, base))
            queuectl._record_limit(self.target, 3)
            queuectl._record_limit(self.target, limit)
            resume.set()
            snap = task.result(5)
            self.assertEqual(snap["regs"][0]["queues"][0]["per_host"], limit)
            self.assertEqual(snap, state.snapshot())

    def test_long_collection_keeps_all_three_changes(self):
        with util.freeze_clock(1000) as clock:
            candidate = dict(self.old, hosts=[dict(id="new")], generated=1000)
            resume, task = self.paused(lambda base: _publish(candidate, base))
            target = dict(self.target, jobs="b.txt")
            queuectl.record_reg(None, **target, per_host=4)
            queuectl._record_limit(target, None)
            queuectl._record_limit(self.target, 8)
            owner.replace_project_alerts("p", dict(alerts=0, alert_msgs=[]), is_primary=lease.primary)
            clock.advance(120)
            self.assertFalse(queuectl.merge_recent_regs([]))
            resume.set()
            snap = task.result(5)
        self.assertEqual(snap, state.snapshot())
        self.assertEqual(snap["hosts"], candidate["hosts"])
        self.assertEqual(snap["projects"], [dict(id="p", alerts=0, alert_msgs=[])])
        self.assertEqual({q["jobs"]: q["per_host"] for q in snap["regs"][0]["queues"]}, {"a.txt": 8, "b.txt": None})
        self.assertFalse(state.load_json(self.path.with_name("snapshot.owner.json"), {})["changes"])

    def test_newer_round_and_new_epoch(self):
        for reset in (False, True):
            resume, task = self.paused(lambda base: _publish(self.old, base))
            if reset:
                self.path.with_name("snapshot.owner.json").unlink()
                _begin()
            else:
                _publish(dict(self.old, generated=2), _begin())
            resume.set()
            with self.assertRaises(owner.Superseded):
                task.result(5)
            self.assertEqual(state.snapshot()["generated"], 2)

    def board(self):
        board = serve.Overview([])
        for obj, name in ((serve, "start_migrate"), (serve.MA, "recover"), (serve, "push_host_users"),
                          (serve.AN, "push_due"), (serve, "notify"), (serve, "trouble")):
            self.enterContext(mock.patch.object(obj, name))
        self.enterContext(mock.patch.object(serve.FO, "auto_tick", return_value=[]))
        self.enterContext(mock.patch.object(overview, "relaunch", return_value=[]))
        self.enterContext(mock.patch.object(board, "wake_moved"))
        return board

    def test_ack_after_project_read(self):
        board = self.board()
        read, resume = threading.Event(), threading.Event()
        token = make_token("member", "user", ("read", "project"))
        projects.put_config("p", 'id = "p"\n', owner="member")
        out = projects.out_dir("p")
        key = "no_work:1000"
        state.save_json(waits.state_file(out), dict(pending_no_work=dict(key=key, since=1000, msg="跑空")))
        state.save_json(out / "snapshot.json", dict(alerts=[dict(key=key, to="both", msg="跑空", wait_escalated=True)]))
        server = SimpleNamespace(projects={}, overview=board, shutdown_ev=threading.Event(),
                                 min_client_commit=None, ephemeral_urls=[], secure=False)
        collect = overview.collect

        def paused(projects, **kw):
            read.set()
            self.assertTrue(resume.wait(5))
            return collect(projects, use_ssh=False, **kw)
        with mock.patch.object(board, "proj_info", return_value=self.old["projects"]), \
                mock.patch.object(overview, "collect", side_effect=paused):
            task = self.pool.submit(board.once)
            self.assertTrue(read.wait(5))
            code, _, data = memory_request("/api/project/p/ack-no-work", token, body={"key": key}, board=server)
            self.assertEqual(code, 200, data)
            self.assertEqual(state.load_json(out / "snapshot.json", {})["alerts"], [])
            queuectl.record_reg(None, **dict(self.target, jobs="new.txt"))
            resume.set()
            self.assertIsNone(task.result(8))
        snap = board.wake_moved.call_args.args[0]
        self.assertEqual(snap["projects"][0]["alerts"], 0)
        self.assertEqual({q["jobs"] for q in snap["regs"][0]["queues"]}, {"a.txt", "new.txt"})
        self.assertEqual(snap["regs"], state.snapshot()["regs"])
        serve.FO.auto_tick.assert_called_once_with(snap)

    def test_switch_at_replace_stops_actions(self):
        board = self.board()
        primary = threading.Event()
        primary.set()
        ready, resume = threading.Event(), threading.Event()
        save = state.save_json

        def pause(path, *args, **kw):
            sig = save(path, *args, **kw)
            if path.name == ".snapshot.json.tmp":
                ready.set()
                self.assertTrue(resume.wait(5))
            return sig
        with mock.patch.object(lease, "primary", side_effect=primary.is_set), \
                mock.patch.object(state, "save_json", side_effect=pause):
            task = self.pool.submit(board.once)
            self.assertTrue(ready.wait(6))
            primary.clear()
            resume.set()
            self.assertIn("备用", task.result(5))
        self.assertEqual(state.snapshot(), self.old)
        board.wake_moved.assert_not_called()
        serve.FO.auto_tick.assert_not_called()
        overview.relaunch.assert_not_called()
        serve.notify.assert_not_called()

    def test_standby_no_files_and_stale_round_retry(self):
        with mock.patch.object(lease, "primary", return_value=False):
            self.assertIsNone(_begin())
            queuectl.record_reg(None, **self.target)
            self.assertFalse(self.path.with_suffix(".lock").exists())
            self.assertFalse(self.path.with_name("snapshot.owner.json").exists())
        board = self.board()
        with mock.patch.object(overview, "collect", side_effect=owner.Superseded):
            self.assertNotIn("备用", board.once())
        self.assertTrue(board.wake.is_set())
        serve.FO.auto_tick.assert_not_called()


class ProcessTest(LargeTest):
    def test_two_independent_writers(self):
        isolated(self)
        state.save_json(state.overview_snapshot_path(), dict(regs=[], projects=[], generated=1))
        base = _begin()
        code = """
import sys
from labmon import queuectl, snapshot_owner as owner, state
if sys.argv[1] == "a":
    commit = owner._Writer.commit
    def pause(self, *args, **kw):
        print("已持锁", flush=True)
        input()
        return commit(self, *args, **kw)
    owner._Writer.commit = pause
else:
    try:
        with owner.osutil.file_lock(state.overview_snapshot_path().with_suffix(".lock"), nonblocking=True):
            raise AssertionError("未持锁")
    except OSError:
        print("已争用", flush=True)
queuectl.record_reg(None, host="h", home="/d", project="p", root="/r", jobs=sys.argv[1])
"""
        def start(name):
            child = self.enterContext(subprocess.Popen([sys.executable, "-c", code, name], stdin=subprocess.PIPE,
                                                       stdout=subprocess.PIPE, text=True, encoding="utf-8"))
            self.addCleanup(lambda: child.kill() if child.poll() is None else None)
            return child
        with ThreadPoolExecutor(max_workers=1) as pool:
            a = start("a")
            self.assertEqual(pool.submit(a.stdout.readline).result(10).strip(), "已持锁")
            b = start("b")
            self.assertEqual(pool.submit(b.stdout.readline).result(10).strip(), "已争用")
            a.communicate("\n", timeout=10)
            b.communicate(timeout=10)
            self.assertEqual((a.returncode, b.returncode), (0, 0))
        self.assertEqual(len(owner.recent_regs_view()), 2)
        snap = _publish(dict(regs=[], projects=[], generated=2), base)
        self.assertEqual([q["jobs"] for q in snap["regs"][0]["queues"]], ["a", "b"])
