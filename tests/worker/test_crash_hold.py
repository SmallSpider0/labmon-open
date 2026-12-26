"""秒崩修复预约。用冻结时钟和真实清单收尾，不启动进程或监听端口。"""
import json
from pathlib import Path
from unittest import mock

from tests.fixtures import Hosts, isolated
from tests.sizes import SmallTest
from tests.worker.helpers import gpu_info, running_entry


class CrashHoldTest(SmallTest):
    def setUp(self):
        self.d = isolated(self, fake_gpus="")
        self.hs = Hosts(self.d)
        self.addCleanup(self.hs.close)
        self.m = self.hs.m
        self.q, = self.hs.queues({"alpha": ["train|false # gpus=2 est_min=60"]})
        self.restart()

    def restart(self):
        self.w = self.hs.worker("node")
        self.w.info = gpu_info("node", 2)

    def finish(self, *, wait=900, dur=300, rc="1", **kw):
        w, q = self.w, self.q
        now = self.hs.now()
        j = running_entry("train", "alpha", [g["uuid"] for g in w.info["gpus"]],
                          t0=now - dur, excl="gpu", key=q["key"])
        j.update(q=q, since=now - dur - wait, **kw)
        w.running[j["key"]] = j
        st = Path(q["state"])
        st.mkdir(parents=True, exist_ok=True)
        (st / "current").write_text("train 99991\n", encoding="utf-8")
        Path(self.m.rc_path(str(st), "train", None)).write_text(rc, encoding="utf-8")
        w.finish(j["key"])

    def test_restart_and_expiry(self):
        self.finish()
        self.assertEqual(len(self.w.excl_hold), 1)
        self.assertTrue(Path(self.w.p.dir, "prev.json").exists())
        self.restart()
        h, = self.w.excl_hold.values()
        self.assertEqual(h["until"], self.hs.now() + 900)
        self.hs.advance(900)
        self.restart()
        self.assertFalse(self.w.excl_hold)

    def spec(self, name, minutes, **changes):
        r = self.m.new_req("queue", name, "beta", name, est_min=minutes, **changes)
        return dict(self.w.job_spec(name, r, self.m.estimate([], r), minutes), key=name, project="beta", allowed=None)

    def test_backfill_and_forecasts(self):
        self.finish()
        now = self.hs.now()
        w, m = self.w, self.m
        for dur, ok in ((5, True), (12.5, True), (13, False), (60, False), (None, False)):
            with self.subTest(minutes=dur):
                x = self.spec("extra", dur)
                s = w.snapshot({}, now=now)
                cards, why, _ = m.place(x, s, now)
                self.assertEqual(cards is not None, ok)
                if not ok:
                    self.assertIn("修复缓冲期至", why)
                    self.assertIn("回填", why)
                lane = dict(key="extra", kind="queue", project="beta", allowed=None, jobs=[x], since=now - 3600, par=1)
                out, _ = m.simulate(now, s, [lane], set(), pol=m.POLICY)
                expected = now if ok else now + 900
                self.assertEqual(out[0]["t0"], expected)
                view = m.shared_room(s, [], now)
                bl, _ = m.backlog_sched(now, [dict(lane, hosts=["node"], run=[])], {"node": view})
                self.assertEqual(bl[0]["t0"], expected)
                self.assertTrue(w.excl_hold)

    def test_partial_reservation_and_ready_wait(self):
        self.finish()
        self.w.info = gpu_info("node", 4)
        now = self.hs.now()
        s = self.w.snapshot({}, now=now)
        x = self.spec("other", 60, ngpu=2)
        cards, _, _ = self.m.place(x, s, now)
        self.assertEqual({c["i"] for c in cards}, {2, 3})
        self.assertEqual(self.m.host_ready_wait(s, x, now), (0, 0.0))
        self.assertEqual(self.m.host_ready_wait(s, dict(x, ngpu=4), now), (0, 900.0))
        self.assertIsNone(self.m.place(dict(x, allowed=[0, 1]), s, now)[0])

    def test_short_wait_with_previous_drain(self):
        w, now = self.w, self.hs.now()
        _, reqs = w.requests([self.q], False)
        r, = reqs
        w.queue_durs([self.q])
        w.prep(r, now, {})
        w.excl_hold[r["key"]] = dict(cards=["GPU-node-0"], until=now + 5)
        r.update(why="正在排空", code="xgpu_wait")
        w.note_waits([r], reqs, now)
        w.write_status([self.q], [r], {}, w.policy(), {}, now)
        self.restart()
        self.hs.advance(10)
        _, reqs = self.w.requests([self.q], False)
        self.w.queue_durs([self.q])
        self.w.prep(reqs[0], self.hs.now(), {})
        self.assertTrue(reqs[0]["had_excl"])
        self.finish(wait=10, had_excl=reqs[0]["had_excl"])
        self.assertIn("crash:", next(iter(self.status()["crash_hold"]))["id"])

    def test_no_false_positive_and_host_exclusive(self):
        for args in (dict(wait=899.99), dict(dur=300.01), dict(rc="0"), dict(rc=""),
                     dict(killing={"by": "tester"}), dict(killing={"requeue": True}), dict(void="打扰"),
                     dict(stopping=True), dict(fenced=True), dict(timeout_hit={"limit_min": 1}),
                     dict(gpus=["GPU-node-0"])):
            with self.subTest(args=args):
                self.finish(**args)
                self.assertFalse(self.w.excl_hold)
        self.finish(wait=10, had_excl=True, gpus=["GPU-node-0"], excl="host")
        h, = self.w.excl_hold.values()
        self.assertEqual(h["cards"], ["*"])
        s = self.w.snapshot({})
        self.assertIsNone(self.m.place(self.spec("cpu", 30, ngpu=0), s, self.hs.now())[0])

    def control(self, ident, action, project="alpha"):
        from contextlib import redirect_stdout
        from io import StringIO
        with redirect_stdout(StringIO()):
            return self.m.cli.main(["override", action, "crash_hold", project, "--host", "node",
                                    "--keep", json.dumps({"id": ident})])

    def test_extend_once_release_and_stale_id(self):
        self.finish(excl=None)
        ident, = self.w.excl_hold
        self.hs.advance(75)
        self.assertNotEqual(self.control(ident, "rm", "beta"), 0)
        self.assertEqual(self.control(ident, "add"), 0)
        self.assertNotEqual(self.control(ident, "add"), 0)
        self.w.settle([self.q])
        self.assertEqual(self.w.excl_hold[ident]["until"], self.hs.now() + 1425)
        h, = self.status()["crash_hold"]
        self.assertFalse(h["can_extend"])
        self.assertEqual((h["extensions"], h["remaining_s"]), (1, 1425))
        self.assertEqual(self.control(ident, "rm"), 0)
        self.w.settle([self.q])
        self.assertFalse(self.w.excl_hold)
        self.finish()
        self.assertNotEqual(self.control(ident, "rm"), 0)
        self.restart()
        self.assertTrue(self.w.excl_hold)

    def test_streak_across_restart_and_reset(self):
        for reset in (dict(rc="0"), dict(dur=301)):
            for n in range(3):
                self.finish()
                self.assertEqual(bool(self.w.excl_hold), n < 2)
                self.hs.advance(901)
                self.restart()
            self.finish(**reset)
            self.restart()
            self.assertFalse(self.w.crash_streak)

    def retry(self):
        q = self.q
        result = self.m.ops.op_queue_retry(dict(root=q["root"], jobs=q["jobs"], project=q["project"], names=["train"]))
        self.assertTrue(result["ok"], result)

    def launch(self):
        w, now = self.w, self.hs.now()
        _, reqs = w.requests([self.q], False)
        w.queue_durs([self.q])
        r, = reqs
        w.prep(r, now, {})
        other = dict(self.spec("other", 1), since=now - 7200)
        order = []

        def attempt(x):
            order.append(x["name"])
            if x is r:
                return w.place(r, w.snapshot({}))
            return "等待", False

        with mock.patch.object(w, "_alloc_master_port", return_value=None), \
                mock.patch.object(w, "ka_stop_for_launch", return_value=None), \
                mock.patch.object(self.m.core.subprocess, "Popen", return_value=mock.Mock(pid=99991)):
            self.m.admit([other, r], set(), self.m.POLICY, {"alpha": 500}, now, attempt, holds=w.excl_hold)
        self.assertEqual(order, [r["name"], "other"])
        self.assertFalse(w.excl_hold)
        j, = w.running.values()
        return j

    def test_retry_inherits_wait_and_consumes_only_on_start(self):
        self.finish(wait=1234)
        self.hs.advance(90)
        self.restart()
        self.retry()
        j = self.launch()
        self.assertEqual(j["since"], self.hs.now() - 1234 - 300 - 90)
        self.restart()
        self.assertFalse(self.w.excl_hold)

    def test_two_retries_then_fuse(self):
        self.finish()
        for n in (1, 2):
            self.assertEqual(list(self.w.crash_streak.values()), [n])
            self.retry()
            self.hs.advance(15)
            with mock.patch.object(self.m.common, "cmdline", return_value=None):
                j = self.launch()
            self.hs.advance(2)
            Path(self.m.rc_path(self.q["state"], j["name"], None)).write_text("1", encoding="utf-8")
            self.w.finish(j["key"])
            self.restart()
        self.assertFalse(self.w.excl_hold)

    def test_retry_forecast_priority(self):
        self.finish()
        self.retry()
        w, m, now = self.w, self.m, self.hs.now()
        _, reqs = w.requests([self.q], False)
        w.queue_durs([self.q])
        w.prep(reqs[0], now, {})
        x = dict(w.as_job(reqs[0]), dur=40)
        other = self.spec("other", 5, ngpu=2)
        qs = [dict(key=job["key"], kind="queue", project=job["project"], allowed=None, jobs=[job],
                   since=now - age, par=1) for job, age in ((x, 900), (other, 1800))]
        s = w.snapshot({}, now=now)
        out, _ = m.simulate(now, s, qs, set(), pol=m.POLICY)
        bl, _ = m.backlog_sched(now, [dict(q, hosts=["node"], run=[]) for q in qs], {"node": m.shared_room(s, [], now)})
        for result in (out, bl):
            self.assertEqual(result[0]["name"], "train")
            self.assertEqual(result[0]["t0"], now)
        self.assertTrue(w.excl_hold)

    def test_failed_admission_keeps_repair(self):
        self.finish()
        self.retry()
        w = self.w
        _, reqs = w.requests([self.q], False)
        w.queue_durs([self.q])
        w.prep(reqs[0], self.hs.now(), {})
        with mock.patch.object(w, "ka_stop_for_launch", return_value=("暂不可用", False)):
            rejected = self.m.admit(reqs, set(), self.m.POLICY, {}, self.hs.now(),
                                    lambda r: w.place(r, w.snapshot({})), holds=w.excl_hold)
        self.assertEqual(rejected[0][1], "暂不可用")
        self.assertTrue(w.excl_hold)
        with (
            mock.patch.object(w, "_alloc_master_port", return_value=None),
            mock.patch.object(w, "ka_stop_for_launch", return_value=None),
            mock.patch.object(self.m.core.subprocess, "Popen", side_effect=OSError("合成启动故障")),
        ):
            self.m.admit(reqs, set(), self.m.POLICY, {}, self.hs.now(),
                         lambda r: w.place(r, w.snapshot({})), holds=w.excl_hold)
        self.assertFalse(w.running)
        self.assertTrue(w.excl_hold)
        self.restart()
        self.assertTrue(self.w.excl_hold)

    def test_peer_start_releases_only_confirmed_claim(self):
        self.finish()
        self.retry()
        self.q["shared"] = "pool"
        path = Path(self.q["state"], "current")
        for pid in (0, 99991):
            path.write_text(f"train {pid} 2001-01-01 00:00:00 peer a1\n", encoding="utf-8")
            self.w.requests([self.q], False)
            self.assertEqual(bool(self.w.excl_hold), pid == 0)
        self.restart()
        self.assertFalse(self.w.excl_hold)

    def test_new_match_skips_preexisting_rows(self):
        p = Path(self.q["jobs_path"])
        with p.open("a", encoding="utf-8") as stream:
            stream.write("old|true # gpus=2\n")
        self.finish()
        with p.open("a", encoding="utf-8") as stream:
            stream.write("small|true # gpus=1\nnew|true # gpus=2\n")
        self.assertEqual(self.launch()["name"], "new")

    def status(self):
        now = self.hs.now()
        self.w.write_status([self.q], [], {}, self.w.policy(), {}, now)
        return json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))

    def test_status_collect_and_wait_owner_only(self):
        from labmon import collect, overview, state, users, waits
        from tests.fixtures import host_entry
        self.hs.bind_board(self)
        self.finish()
        now = self.hs.now()
        st = self.status()
        row, = st["crash_hold"]
        self.assertTrue(row["can_extend"])
        self.assertEqual(row["remaining_s"], 900)
        self.assertEqual(self.m.barrier_of(st, now)["pos"]["until"], now + 900)
        self.assertIsNone(self.m.barrier_of(st, now + 900))
        h = dict(id="node", label="模拟机", transport="ssh", worker_home="/fixture", mounts=[], checks=[], shared=[])
        e = host_entry(h, st, now=now, clock=int(now))
        overview._annotate(e, h, [], {}, {}, now)
        wake = self.d / "global.json"
        state.save_json(wake, {"wake": overview.crash_wakes([e], now)})
        self.assertIn(row["id"], waits._wakes("alpha", None, wake))
        self.assertFalse(waits._wakes("beta", None, wake))
        own = users._clean_host(e, {"alpha"})
        other = users._clean_host(e, {"beta"})
        self.assertEqual(own["status"]["crash_hold"], [row])
        self.assertNotIn(row["id"], json.dumps(other))
        summary, = other["status"]["room"]["hold_summary"]
        self.assertEqual((summary["kind"], summary["gpu_n"]), ("crash_hold", 2))
        self.assertNotIn("alpha", summary["label"])
        self.assertIn("修复缓冲期", summary["label"])
        self.assertIn("alpha/train", own["status"]["room"]["hold_summary"][0]["label"])
        self.assertIn(row["id"], self.m.format_status(st, projects={"alpha"}, now=now))
        self.assertNotIn(row["id"], self.m.format_status(st, projects={"beta"}, now=now))
        cfg = dict(id="alpha", title="样例", interval=60, refresh=60, history_hours=24, hide_done_hours=24,
                   hosts=[], queues=[], groups=[], auto_groups=False, markers=[], alerts=dict(stale_min=5))
        out = self.d / "out"
        snap = collect.build(cfg, {}, out, glob_snap={"hosts": [e]}, t=now)
        state.save_json(out / "snapshot.json", snap)
        sf = self.d / "reported.json"
        messages = waits.wait_check(cfg, out, sf)
        self.assertIn("labmon queue retry", messages[row["id"]])
        self.assertNotIn(row["id"], waits.wait_check(cfg, out, sf))
        self.hs.advance(901)
        self.assertFalse(waits._wakes("alpha", None, wake))
        self.assertNotIn(row["id"], waits.wait_check(cfg, out, self.d / "late.json"))

    def test_cli_route_and_worker_control(self):
        from labmon import __main__ as cli, api, serve, users
        self.hs.bind_board(self)
        self.finish()
        ident, = self.w.excl_hold
        who = users.Ident("owner", "user", frozenset({"project"}), "token", "")
        handler = object.__new__(serve.Handler)
        handler._cli_done = mock.Mock()

        def dispatch(method, path, body, **kw):
            route = serve.route_of(method, path)
            getattr(handler, route.handler)(path[5:], body, who)
            return handler._cli_done.call_args.args[2]["rc"]

        def send(action, kind, target, hosts, keep, by):
            self.assertEqual((kind, target, hosts, by), ("crash_hold", "alpha", ["node"], "owner"))
            return [dict(rc=self.control(keep["id"], action, target), out="执行完毕")]

        with (
            mock.patch.object(cli.dist, "hold_version"),
            mock.patch.object(cli.client, "run", side_effect=dispatch),
            mock.patch.object(users, "can_write_project", return_value=True),
            mock.patch.object(users, "need_host"),
            mock.patch.object(users, "need_host_project"),
            mock.patch.object(users, "check_host_feature", return_value=None),
            mock.patch.object(api.W, "override_each", side_effect=send),
        ):
            for action, expected in (("extend", 0), ("extend", 2), ("release", 0), ("release", 2)):
                self.assertEqual(cli.main(["crash-hold", action, "alpha", "--host", "node", "--id", ident]), expected)

    def test_only_project_owner(self):
        from labmon import api, serve, users
        for action in ("extend", "release"):
            route = serve.route_of("POST", "/api/override/crash-hold/" + action)
            self.assertEqual(route.own, "override")
            self.assertEqual(route.scope, "project")

        def invoke(name, role="user", extend=True):
            who = users.Ident(name, role, frozenset({"project"}), "token", "")
            return api.crash_hold(who, "alpha", ["node"], "crash:sample", extend)
        with mock.patch.object(users, "owner_of", return_value="owner"), \
                mock.patch.object(users, "need_host"), mock.patch.object(users, "need_host_project"), \
                mock.patch.object(users, "check_host_feature", return_value=None), \
                mock.patch.object(api.W, "override_each", return_value=[dict(rc=0, out="已延长")]) as send:
            for extend in (True, False):
                with self.assertRaises(users.Denied) as caught:
                    invoke("other", extend=extend)
                self.assertEqual(caught.exception.code, 403)
            send.assert_not_called()
            self.assertEqual(invoke("owner")["rc"], 0)
            with self.assertRaises(users.Denied) as caught:
                invoke("ops", "admin", extend=False)
            self.assertEqual(caught.exception.code, 403)
            self.assertEqual(invoke("owner", extend=False)["rc"], 0)
            self.assertEqual(send.call_count, 2)
