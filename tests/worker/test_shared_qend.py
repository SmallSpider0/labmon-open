"""共享池清单跑空结束边沿 qend 回归与端到端归因测试（Issue #943 上半 / Stage 1.1）。"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import Hosts, add_account, isolated  # noqa: E402
from labmon.state import write_atomic  # noqa: E402
from sizes import LargeTest, SmallTest, scale_timeout  # noqa: E402


def read_eio(*suffixes):
    """只让读路径以这几段结尾的文件时抛 EIO（共享盘一时读不了；写照常）。"""
    real = open

    def fake(f, *a, **kw):
        mode = a[0] if a else kw.get("mode", "r")
        if str(f).endswith(suffixes) and not any(c in mode for c in "wax+"):
            raise OSError(5, "Input/output error")
        return real(f, *a, **kw)
    return mock.patch("builtins.open", side_effect=fake)

ROOT = _HERE.parent.parent
NODE = shutil.which("node")
SCRIPT_RE = re.compile(r"<script>(.*?)</script>", re.S)


def _make_shared_list(hosts, m, lines, par=None):
    q, = hosts.queues({"s": (["# labmon: par=%d" % par] if par else []) + lines}, "pa")
    d = hosts.home / "hosts" / "pool:a100" / "shared"
    d.mkdir(parents=True, exist_ok=True)
    slug = m.qslug(q["root"], "jobs/q.txt")
    write_atomic(d / (slug + ".json"), json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
    os.makedirs(q["state"], exist_ok=True)
    return q


def _read_events(w, kind=None):
    p = Path(w.p.events)
    if not p.exists():
        return []
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [r for r in rows if r.get("kind") == kind] if kind else rows


class SharedQendUnitTest(SmallTest):
    """共享清单跑空结束边沿核心边界（无子进程、无 sleep）。"""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.hosts = Hosts(Path(self.tmp.name))
        self.m = self.hosts.m
        self.w = self.hosts.worker("t")
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            write_atomic(Path(w.p.sched), json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def _round(self, w, q, *, gone=None):
        sq = next(x for x in w.registry() if x.get("shared") and x["root"] == q["root"])
        if gone is not None:
            w.gone = set(gone)
        rows = self.m.queue.list_jobs(sq)
        w.shared_round(sq, rows)
        return sq

    def test_shared_empty_emits_once_and_only_clears_own_lock(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "j1.done").write_text("")
        sq = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        lock_f = Path(q["state"], "lock")
        lock_f.write_text(str(os.getpid()))
        self.w.active.add(sq["key"])
        res_q = self._round(self.w, q)
        self.assertTrue(res_q.get("empty"))
        self.assertNotIn(sq["key"], self.w.active)
        self.assertFalse(lock_f.exists())
        evs = _read_events(self.w, "qend")
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["project"], evs[0]["root"], evs[0]["queue"]), ("pa", q["root"], "jobs/q.txt"))
        self._round(self.w, q)
        self.assertEqual(len(_read_events(self.w, "qend")), 1)
        lock_f.write_text("999999")
        self.w.active.add(sq["key"])
        self._round(self.w, q)
        self.assertTrue(lock_f.exists())
        self.assertEqual(lock_f.read_text().strip(), "999999")

    def test_waiting_for_dependencies_is_not_empty(self):
        q = _make_shared_list(self.hosts, self.m, ["a|true # after=x", "b|true # afterany=y"], par=2)
        sq = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        self.w.active.add(sq["key"])
        windows = []
        _, reqs = self.w.requests([sq], True, windows=windows)
        self.assertFalse(reqs)
        self.w.queue_durs([sq])
        self.w.dep_state([sq], self.hosts.now())
        reports = self.w._window_requests(windows)
        self.assertEqual([r["name"] for r in reports if r.get("_window_report")], ["a", "b"])
        self.assertFalse(sq.get("empty"))
        self.assertIn(sq["key"], self.w.active)
        self.assertEqual(_read_events(self.w, "qend"), [])

    def test_idle_member_never_active_does_not_emit_qend(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "j1.done").write_text("")
        sq = self._round(self.o, q)
        self.assertTrue(sq.get("empty"))
        self.assertEqual(_read_events(self.o, "qend"), [])

    def test_other_host_claim_blocks_qend(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0", "j2|true   # gpus=0"], par=2)
        Path(q["state"], "j1.done").write_text("")
        Path(q["state"], "current").write_text("j2 %d %s o a1\n" % (os.getpid(), self.m.now_str()))
        sq0 = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        self.w.active.add(sq0["key"])
        sq1 = self._round(self.w, q)
        self.assertFalse(sq1.get("empty"))
        self.assertIn(sq0["key"], self.w.active)
        self.assertEqual(_read_events(self.w, "qend"), [])
        Path(q["state"], "current").unlink()
        Path(q["state"], "j2.done").write_text("")
        sq2 = self._round(self.w, q)
        self.assertTrue(sq2.get("empty"))
        self.assertEqual(len(_read_events(self.w, "qend")), 1)

    def test_settle_gone_does_not_emit_when_other_host_still_holds_claim(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0", "j2|true   # gpus=0"], par=2)
        now_s = self.m.now_str()
        Path(q["state"], "current").write_text("j1 999991 %s gone1 a1\nj2 %d %s o a1\n" % (now_s, os.getpid(), now_s))
        Path(q["state"], "j1.a1.rc").write_text("0")
        Path(q["state"], "lock").write_text("888888")
        sq1 = self._round(self.w, q, gone={"gone1"})
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.assertFalse(sq1.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        self.assertTrue(Path(q["state"], "lock").exists())
        Path(q["state"], "current").unlink()
        Path(q["state"], "j2.done").write_text("")
        sq2 = self._round(self.w, q, gone={"gone1"})
        self.assertTrue(sq2.get("empty"))
        self.assertEqual(len(_read_events(self.w, "qend")), 1)
        self.assertEqual(Path(q["state"], "lock").read_text().strip(), "888888")

    def test_settle_gone_last_claim_and_retry_or_raced_boundaries(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "current").write_text("j1 999991 %s gone1 a1\n" % self.m.now_str())
        Path(q["state"], "j1.a1.rc").write_text("0")
        with read_eio("j1.a1.rc"):
            sq_retry = self._round(self.w, q, gone={"gone1"})
        self.assertFalse(sq_retry.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        sq_done = self._round(self.w, q, gone={"gone1"})
        self.assertTrue(sq_done.get("empty"))
        self.assertEqual(len(_read_events(self.w, "qend")), 1)
        # 已被别机抢先代收（settle 返回 False）：不加入 active、不发 qend
        self.o.gone = {"gone1"}
        sq_o = next(x for x in self.o.registry() if x.get("shared") and x["root"] == q["root"])
        with mock.patch.object(self.m.queue, "settle", return_value=False):
            st = self.o.settle_gone(sq_o, ("j1", 999991, time.time(), "gone1", 1))
        self.assertEqual(st, "gone")
        self.assertNotIn(sq_o["key"], self.o.active)

    def test_read_failures_and_unsettled_do_not_emit_qend(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "j1.done").write_text("")
        sq0 = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        self.w.active.add(sq0["key"])
        with read_eio("q.txt"):
            sq_jobs_err = self._round(self.w, q)
        self.assertFalse(sq_jobs_err.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        Path(q["state"], "current").write_text("")
        with read_eio("current"):
            sq_cur_err = self._round(self.w, q)
        self.assertFalse(sq_cur_err.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        with mock.patch("os.listdir", side_effect=OSError(5, "Input/output error")):
            sq_st_err = self._round(self.w, q)
        self.assertFalse(sq_st_err.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        self.w.unsettled[(sq0["key"], "j1", 1)] = {"j": {}}
        sq_uns = self._round(self.w, q)
        self.assertFalse(sq_uns.get("empty"))
        self.assertEqual(_read_events(self.w, "qend"), [])
        self.w.unsettled.clear()
        sq_ok = self._round(self.w, q)
        self.assertTrue(sq_ok.get("empty"))
        self.assertEqual(len(_read_events(self.w, "qend")), 1)

    def test_drain_clears_active_without_emitting_qend(self):
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "j1.done").write_text("")
        sq = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        sq["drain"] = True
        self.w.active.add(sq["key"])
        rows = self.m.queue.list_jobs(sq)
        self.w.shared_round(sq, rows)
        self.assertNotIn(sq["key"], self.w.active)
        self.assertEqual(_read_events(self.w, "qend"), [])

    def test_adopt_rc_eio_with_done_mark_blocks_qend_in_shared_and_regular(self):
        # 复现首审 P2：.done 已写但 current 残留且接管读 .rc 遇 EIO，共享清单与普通清单均不得提前发 qend
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        Path(q["state"], "j1.done").write_text("")
        Path(q["state"], "current").write_text("j1 999991 %s t a1\n" % self.m.now_str())
        Path(q["state"], "j1.a1.rc").write_text("0")
        sq0 = next(x for x in self.w.registry() if x.get("shared") and x["root"] == q["root"])
        self.w.active.add(sq0["key"])
        with mock.patch.object(self.m.measure, "gpu_table", return_value=[]), \
                mock.patch.object(self.m.common, "proc_env", return_value=""), \
                mock.patch.object(self.m.common, "pstart", return_value=None):
            with read_eio("j1.a1.rc"):
                sq_err = self._round(self.w, q)
            self.assertFalse(sq_err.get("empty"))
            self.assertIn(sq0["key"], self.w.active)
            self.assertEqual(_read_events(self.w, "qend"), [])
            # 普通清单同模式：current 读 EIO 或 adopt 读 .rc 遇 EIO 均不提前发 qend
            q2, = self.hosts.queues({"r": ["r1|true   # gpus=0"]}, "pa")
            d = self.hosts.home / "hosts" / "t" / "queues"
            d.mkdir(parents=True, exist_ok=True)
            write_atomic(d / (self.m.qslug(q2["root"], "jobs/q.txt") + ".json"), json.dumps({"root": q2["root"], "jobs": "jobs/q.txt", "project": "pa"}))
            os.makedirs(q2["state"], exist_ok=True)
            Path(q2["state"], "r1.done").write_text("")
            Path(q2["state"], "current").write_text("r1 999992 %s t\n" % self.m.now_str())
            Path(q2["state"], "r1.rc").write_text("0")
            rq = next(x for x in self.w.registry() if not x.get("shared") and x["root"] == q2["root"])
            self.w.active.add(rq["key"])
            with read_eio("r1.rc"):
                self.w.requests([rq], False)
            self.assertFalse(rq.get("empty"))
            self.assertIn(rq["key"], self.w.active)
            self.assertEqual(_read_events(self.w, "qend"), [])
            with read_eio("current"):
                self.w.requests([rq], False)
            self.assertFalse(rq.get("empty"))
            self.assertEqual(_read_events(self.w, "qend"), [])


class SharedQendE2ETest(LargeTest):
    """端到端归因链路：真 worker 共享清单跑空 -> overview.fetch -> serve.proj_events -> page.html gapWhy()。"""

    REQUIRES = ("bash", "node")

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts = Hosts(self.d / "share")
        self.m = self.hosts.m
        self.w = self.hosts.worker("t")
        write_atomic(Path(self.w.p.sched), json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))

    def tearDown(self):
        for j in list(getattr(self.w, "running", {}).values()):
            pid = j.get("pid")
            if pid:
                self._kill_and_reap(pid)
        self.tmp.cleanup()
        super().tearDown()

    def _reap_until(self, pid, timeout):
        waiter = threading.Event()
        deadline = time.monotonic() + timeout
        while True:
            try:
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid != 0:
                    return True
            except ChildProcessError:
                return True
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            waiter.wait(min(0.02, rem))

    def _kill_and_reap(self, pid):
        for sig, grace in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)):
            try:
                os.killpg(pid, sig)
            except OSError:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            if self._reap_until(pid, grace):
                return

    def _wait_gone(self, pid, timeout=10.0):
        if self._reap_until(pid, timeout):
            return
        self._kill_and_reap(pid)
        self.fail("任务进程 %d 在 %.1fs 内未退出，已终止并回收" % (pid, timeout))

    def _eval_gap_why(self, root_dir, queue_rel, qend_events, t_batch1_end, t_batch2_start):
        from labmon import collect as C
        page_html = C.render_offline("page.html", {"id": "pa", "hosts": [], "lanes": [], "jobs": []})
        script = SCRIPT_RE.findall(page_html)[0]
        js_path = self.d / "page_e2e.js"
        js_path.write_text(script, encoding="utf-8")
        payload = {
            "js": str(js_path),
            "dom": str(ROOT / "tests" / "pages" / "dom.js"),
            "root": root_dir,
            "queue": queue_rel,
            "events": qend_events,
            "a": t_batch1_end,
            "b": t_batch2_start,
        }
        runner = r"""
const fs = require("fs");
const cfg = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));
const {mkCtx, run} = require(cfg.dom);
const snap = {
  id: "pa", generated: cfg.b + 60, alerts: [], history: [], deps: [], groups: [],
  hosts: [{id: "pool:a100", name: "a100", is_pool: true}, {id: "t", name: "srv-t"}, {id: "o", name: "srv-o"}],
  lanes: [{host: "pool:a100", shared: "a100", consumers: ["t", "o"], root: cfg.root, queue: cfg.queue, unfinished: 0}],
  jobs: []
};
const src = fs.readFileSync(cfg.js, "utf8");
const C = mkCtx(src, snap, {filename: "page.js"});
C.EV0 = {events: cfg.events, occ: {}, colors: {}};
run(C, "EV = EV0;");
const why = run(C, `gapWhy(D.lanes[0], ${cfg.a}, ${cfg.b}, {iv: [], ticks: []}, new Map())`);
process.stdout.write(JSON.stringify(why));
"""
        cfg_path = self.d / "e2e_cfg.json"
        cfg_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        res = subprocess.run([NODE, "-e", runner, str(cfg_path)], capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(30))
        self.assertEqual(res.returncode, 0, res.stderr[-2000:])
        return json.loads(res.stdout)

    def _pull(self, hid):
        """在本机执行原样 SSH 命令，保留续租、条件写与每轮一次连接的约束。"""
        from labmon import overview as O
        from labmon import store as DB

        h = dict(id=hid, worker_home=str(self.hosts.home), ssh="demo.invalid", python=sys.executable,
                 lease="renew", put={"eta.json": {"jobs": {}}})
        path = self.hosts.home / "hosts" / hid / "events.jsonl"
        with mock.patch.object(O.L, "host_ssh_argv", return_value=["bash", "-c"]), \
                mock.patch.object(O.L, "ssh_run", side_effect=lambda *a, retry_mux=False, purpose, **kw: subprocess.run(*a, **kw)) as ssh:
            for i in range(10):
                raw, err = O.fetch(h)
                self.assertIsNone(err)
                self.assertEqual(ssh.call_count, i + 1)
                self.assertEqual(O.lease_part(raw)["lease"]["holder"], O.LS.ident())
                self.assertEqual(len(raw.split(O.SEP + "\n")), 9)
                O._host_entry(h, raw, err, False, None, O.state_dir(), self.hosts.now())
                if (DB.get_cursor(hid, "events") or {}).get("offset") == path.stat().st_size:
                    break
            self.assertTrue((path.parent / "eta.json").is_file())
            self.assertEqual(sum("input" in call.kwargs for call in ssh.call_args_list), 1)
            self.assertEqual(DB.get_cursor(hid, "events")["offset"], path.stat().st_size)
            return i + 1

    def test_worker_shared_qend_flows_to_page_gapwhy(self):
        from labmon import serve as SV
        from labmon import users as U

        tmp = isolated(self, primary=True, reset_overview=True)
        add_account("boss", "admin")
        add_account("demo", "user")
        (tmp / "hosts.toml").write_text('[[hosts]]\nid = "t"\nssh = "t.invalid"\nusers = ["demo"]\n[[hosts]]\nid = "o"\nssh = "o.invalid"\nusers = ["demo"]\n', encoding="utf-8")
        q = _make_shared_list(self.hosts, self.m, ["j1|true   # gpus=0"])
        self.w.tick(self.w.registry(), True)
        self.assertEqual(len(self.w.running), 1)
        self._wait_gone(next(iter(self.w.running.values()))["pid"])
        for i in range(1000):
            self.w.event("wait", f"等待 {i}", project="pb")
        self.w.tick(self.w.registry(), False)
        evs = _read_events(self.w, "qend")
        self.assertEqual(len(evs), 1)
        t_qend = evs[0]["t"]
        for i in range(120):
            self.w.event("wait", f"另一个项目等待 {i}", project="pb")
        self.assertNotIn(evs[0], _read_events(self.w)[-100:])
        rounds = self._pull("t")
        SV.PJ.put_config("pa", 'id = "pa"\n[[hosts]]\nid = "t"\n', owner="demo", by="demo")
        proj = SV.Project("pa")
        snap = {"hosts": [{"id": "pool:a100"}], "lanes": [{"consumers": ["t", "o"]}]}
        write_atomic(proj.out / "snapshot.json", json.dumps(snap))
        user = U.Ident("demo", "user", frozenset({"read"}), "token", "")
        handler = mock.Mock(path="/p/pa/events.json", _matched_route=None)
        with self.assertRaises(U.Denied):
            SV.Handler._get_project_events(handler, U.Ident("other", "user", user.scopes, "token", ""), proj)
        for n in (1, 2):
            if n == 2:
                other = self.hosts.worker("o")
                other.active.add(q["key"])
                other._emit_qend(q)
                self._pull("o")
            SV.Handler._get_project_events(handler, user, proj)
            ev_map = json.loads(SV._packed_raw(handler._send_packed.call_args.args[0]))["events"]
            self.assertEqual([e["kind"] for e in ev_map["t"] if e["kind"] in ("qend", "wait")], ["qend"])
            why = self._eval_gap_why(q["root"], "jobs/q.txt", ev_map, t_qend - 5, t_qend + 1200)
            empty = [x["text"] for x in why if x.get("short") == "队列空"]
            self.assertEqual(len(empty), 1, why)
            self.assertIn("t确认" if n == 1 else "t、o确认", empty[0])
        self.assertEqual(rounds, 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
