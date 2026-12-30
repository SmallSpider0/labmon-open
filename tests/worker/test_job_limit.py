"""共有池单格时长准入。"""
import json
from pathlib import Path
from unittest import mock

from labmon import config, overview, plan_view, queuectl, state
from tests.worker import test_joint_worker as joint
from labmon.worker import pure as P, sched as S
from tests.sizes import LargeTest, SmallTest


class JobLimitTest(SmallTest):
    def test_invalid_est(self):
        for raw in ("0", "-1", "nan", "inf", "1e2", "1.3.5", "1min", "9" * 400):
            self.assertIsNone(P.job_hints("run # est_min=" + raw)["est_min"], raw)

    def test_history(self):
        row = dict(project="p", name="task", tag="x", rc="0", min=90, est_min=60, t1=1)
        req = dict(row, est_min=1)
        self.assertEqual(S.duration([row], req)["admit_min"], 90)
        self.assertEqual(S.duration([row], dict(req, name="other", est_min=None))["admit_min"], 90)

    def test_upper_bound_and_reset(self):
        h = dict(project="p", name="task", tag="x", rc="0", min=90, t1=10)
        rows = [h, dict(h, name="other", min=110), dict(h, tag=None, min=100)]
        rows += [dict(h, t1=11, min=200, **x) for x in (
            {"project": None}, {"name": "hold"}, {"rc": "1"}, {"void": True}, {"requeued": True})]
        rows.extend(dict(h, min=x) for x in (True, 0, -2, float("inf"), float("nan")))
        req = dict(h, est_min=1)
        def upper(**kw):
            return P.admit_minutes(S.hist_index(rows, dur=True).admit, dict(req, **kw))
        self.assertEqual(upper(), 110)
        self.assertEqual(upper(tag=None), 100)
        self.assertEqual(upper(project="q"), 1)
        self.assertEqual(upper(name="other", tag=None), 110)
        self.assertIsNone(upper(name="new", tag=None, est_min=None))
        rows.extend(dict(h, t1=20+i, min=20+i) for i in range(P.HIST_N))
        self.assertEqual(upper(), 19 + P.HIST_N)

    def test_duration_watermark(self):
        h = dict(project="p", name="work_s1", tag="a", rc="0", min=80, t1=10)
        r = dict(project="p", name="work_s2", est_min=5)
        rule = dict(project="p", all_tags=True, t=11)
        self.assertEqual(S.duration([h], r, resets=[rule])["admit_min"], 80)
        self.assertEqual(S.duration([h], r, resets=[dict(rule, dur=True)])["admit_min"], 5)

    def test_admit_and_borrow(self):
        pol = dict(claim=[dict(pool="A", max_job_min=30, job_limit_exempt_projects=["free"])])
        row = dict(shared="A", project="p", name="j", admit_min=30.001)
        self.assertEqual(P.job_block(pol, row), "job_too_long")
        for change in (dict(shared=P.DOMAIN), dict(project="free"), dict(name="hold"), dict(admit_min=30)):
            self.assertIsNone(P.job_block(pol, dict(row, **change)))
        self.assertEqual(P.job_block(pol, dict(row, admit_min=None)), "job_time_unknown")
        req = dict(row, key="k", ngpu=0)
        denied, = S.admit([req], None, pol, {}, 1, lambda *_: self.fail("超长行不应进入资源放行"))
        self.assertEqual(denied[0]["code"], "job_too_long")
        self.assertFalse(denied[2])


class JointLimitTest(joint.JointWorkers, LargeTest):
    forecast_status = joint.JointWorkerTest.forecast_status

    def limit(self, n=30, both=False):
        pm = config.pools()
        for p in ("AB" if both else "A"):
            pm[p]["max_job_min"] = n
        self.push(pm)
        return self.a.policy()

    def test_claim_by_execution_pool(self):
        self.register("long|true # gpus=0 est_min=90", pools=["A", "B"])
        self.limit()
        self.assertIsNone(self.m.claim_try(self.q, "long", self.a.host, self.now)[0])
        self.assertFalse(self.m.read_current(self.q["state"]))
        other, = self.b.registry()
        self.assertEqual(self.m.claim_try(other, "long", self.b.host, self.now)[0], 1)

    def test_real_window(self):
        self.register("long|true # vram=2 est_min=90", "unknown|true # vram=2", "ok|true # vram=2 est_min=30",
                      par=2, pools=["A", "B"])
        attempts = self.st / "attempts.json"
        before = state.load_json(attempts, {})
        pol = self.limit()
        w = self.a
        qs = w.registry()
        w.queue_durs(qs)
        _, reqs = w.requests(qs, False, pol=pol)
        for r in reqs:
            w.prep(r, self.now, {})
        self.assertEqual([r["name"] for r in reqs if not r["held"]], ["ok"])
        self.assertFalse(w._job_recheck(reqs[0]), reqs[0]["name"])
        self.assertEqual(state.load_json(attempts, {}), before)
        self.assertFalse((self.st / "long.failed").exists())
        self.limit(20)
        self.assertFalse(w._job_recheck(reqs[-1]))

    def test_bad_weights_keep_limit(self):
        pol = self.limit()
        path = Path(self.a.p.sched)
        state.save_json(path, dict(state.load_json(path, {}), weight="bad", owner=[], person_weight="bad"))
        actual = self.a.policy()
        self.assertEqual(actual["job_limit_revision"], pol["job_limit_revision"])
        for key in ("w", "own", "pw"):
            self.assertEqual(actual[key], {})

    def test_missing_limit_policy(self):
        pol = self.limit()
        Path(self.a.p.sched).unlink()
        target = dict(limit=30, revision=pol["job_limit_revision"])
        with self.assertRaises(ValueError):
            self.m.sched.limit_history(dict(project="demo", targets={self.a.host: target}))

    def test_serial_and_policy_loss(self):
        self.register("long|true # gpus=0 est_min=90", "ok|true # gpus=0 est_min=20", pools=["A", "B"])
        pol = self.limit()
        _, reqs = self.a.requests(self.a.registry(), False, pol=pol)
        self.assertEqual([r["name"] for r in reqs], ["long"])
        path = Path(self.a.p.sched)
        doc = state.load_json(path, {})
        state.write_atomic(path, "{")
        self.assertTrue(self.a.policy()["job_limit_error"])
        state.save_json(path, dict(doc, job_limit_until=1))
        self.assertTrue(self.a.policy()["job_limit_error"])
        state.save_json(path, dict(doc, max_job_min=100))
        self.assertTrue(self.a.policy()["job_limit_error"])
        snap = state.snapshot()
        for entry in snap["hosts"]:
            if entry["id"] == self.a.host:
                entry["status"].update(job_limit_error=True)
        state.save_json(state.state_dir() / "snapshot.json", snap)
        self.push()
        self.assertFalse(self.a.policy().get("job_limit_error"))

    def test_forecast(self):
        self.register("long|true # vram=2 est_min=90", "ok|true # vram=2 est_min=20", par=2, pools=["A", "B"])
        self.limit()
        peer = self.forecast_status(self.b, {})
        self.assertIsNone(peer.get("job_limit_revision"))
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            for _ in range(3):
                st = self.forecast_status(self.a, {self.b.host: peer})
                self.assertTrue(st["job_limit_revision"])
                rows = {r["name"]: r for r in st["plan"]["lanes"][0]["jobs"]}
                self.assertEqual(rows["long"]["host"], self.b.host)
                self.assertEqual(rows["ok"]["host"], self.a.host)
                view = plan_view.protocol.project({self.a.host: st, self.b.host: peer})
                selected = view[self.a.host]
                self.assertTrue(selected["plan_meta"]["complete"])
                self.assertEqual(selected["plan"]["lanes"], st["plan"]["lanes"])

    def test_joint_forecast_constraints(self):
        self.register("ok|true # vram=2 est_min=20", par=2, pools=["A", "B"])
        state.write_atomic(self.path, "bad|true # gpu=ModelX vram=2 est_min=20\n" + self.path.read_text())
        self.limit(both=True)
        peer = self.forecast_status(self.b, {})
        specs = {}
        build = self.m.pure.job_spec
        def capture(*args, **kwargs):
            spec = build(*args, **kwargs)
            specs[spec["name"]] = spec
            return spec
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host), mock.patch.object(self.m.pure, "job_spec", capture):
            st = self.forecast_status(self.a, {self.b.host: peer})
        self.assertEqual(specs["ok"]["vram_floor"], 2)
        self.assertEqual(specs["bad"]["joint_error"], P.JOINT_ERRORS["model"])
        self.assertEqual([j["name"] for ln in st["plan"]["lanes"] for j in ln["jobs"]], ["ok"])

    def limit_snapshot(self, pools="AB"):
        self.register("seed|true # gpus=0 est_min=20", pools=["A", "B"])
        path = config.hosts_file()
        doc = path.read_text()
        for pid in pools:
            doc = doc.replace(f"[pools.{pid}]", f"[pools.{pid}]\nmax_job_min=30")
        path.write_text(doc)
        self.push()
        snap = state.snapshot()
        for e in snap["hosts"]:
            if e["id"] in self.hosts.ws:
                e["worker_up"] = True
                e["status"].update(P.limit_view(self.hosts.ws[e["id"]].policy()))
        return snap

    def limits_for(self, snap, minutes=20):
        target = dict(host=P.DOMAIN, shared=P.DOMAIN, joint=dict(id=self.rid))
        item = queuectl.validate_line(f"task|true # gpus=0 est_min={minutes}", is_pool=True)
        return queuectl.job_limits("demo", target, snap, [item])["job_limit"]

    def test_available_targets(self):
        snap = self.limit_snapshot()
        a, b = [next(e for e in snap["hosts"] if e["id"] == w.host) for w in (self.a, self.b)]
        b["worker_up"] = False
        ctx = self.limits_for(snap)
        self.assertEqual(list(ctx["targets"]), [self.a.host])
        self.m.sched.check_limits(ctx, [("task", "true # gpus=0 est_min=20")])
        with self.assertRaises(queuectl.QueueError):
            self.limits_for(snap, 31)
        b["worker_up"] = True
        b["status"]["job_limit_error"] = True
        self.assertEqual(list(self.limits_for(snap)["targets"]), [self.a.host])
        a["worker_up"] = False
        with self.assertRaises(queuectl.QueueError) as err:
            self.limits_for(snap)
        self.assertEqual(err.exception.code, 409)

    def test_unlimited_target_must_be_online(self):
        snap = self.limit_snapshot("A")
        b = next(e for e in snap["hosts"] if e["id"] == self.b.host)
        ctx = self.limits_for(snap, 90)
        self.m.sched.check_limits(ctx, [("task", "true # gpus=0 est_min=90")])
        b["worker_up"] = False
        with self.assertRaisesRegex(queuectl.QueueError, "时长上限"):
            self.limits_for(snap, 90)

    def test_retired_history(self):
        snap = self.limit_snapshot()
        def record(home, hid, minutes, start, count):
            rows = [dict(host=hid, project="demo", name="task", rc="0", min=minutes,
                         t0=self.now+i-6000, t1=self.now+i) for i in range(start, start+count)]
            overview._keep_usage(state.state_dir(), hid, rows, self.now, {})
            path = home / "hosts" / hid / "usage.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        record(self.home, self.a.host, 90, -20, 1)
        record(self.home, "retired", 20, -10, 5)
        record(self.tmp / "other", "elsewhere", 120, -1, 1)
        ctx = self.limits_for(snap, 1)
        groups = self.m.sched.limit_history(ctx)
        self.assertEqual(P.admit_minutes(groups, dict(project="demo", name="task")), 20)
        self.m.sched.check_limits(ctx, [("task", "true # gpus=0 est_min=1")])
        record(self.home, "retired2", 60, -2, 1)
        with self.assertRaisesRegex(self.m.ops._OpError, "时长上限"):
            self.m.sched.check_limits(ctx, [("task", "true # gpus=0 est_min=1")])

    def test_no_destination_or_qend(self):
        self.register(*[f"run{i}|true # gpus=0 est_min=45" for i in range(20)], par=2, pools=["A", "B"])
        pol = self.limit(both=True)
        qs = self.a.registry()
        self.a.queue_durs(qs)
        _, reqs = self.a.requests(qs, False, pol=pol)
        self.assertFalse(qs[0].get("empty"))
        self.assertEqual(len(reqs), 1)
        self.a.prep(reqs[0], self.now, {})
        self.assertEqual(reqs[0]["code"], "job_too_long")
        peer = self.forecast_status(self.b, {})
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            st = self.forecast_status(self.a, {self.b.host: peer})
        self.assertFalse([j for ln in st["plan"]["lanes"] for j in ln["jobs"]])
        self.assertEqual(len(st["todo"][0]["admission"]), 20)

    def test_slot_and_direct(self):
        pol = self.limit()
        w = self.a
        for n, excl in [(0, None), (2, "gpu"), (1, "host")]:
            r = self.m.new_req("slot", "slot:x", "demo", "x", ngpu=n, excl=excl, est_min=31, t=self.now)
            w.prep(r, self.now, {})
            self.assertEqual(r["code"], "job_too_long")
            self.assertFalse(w._job_recheck(r))
        self.assertEqual(pol["max_job_min"], 30)
        self.assertFalse(w.excl_hold)
        self.assertFalse(w.gang_hold)

    def test_fit_reads_raw_history(self):
        self.register("item|true # gpus=0 est_min=1 tag=x", pools=["A", "B"])
        self.limit()
        w = self.a
        st = self.forecast_status(w, {})
        history = [dict(project="demo", name="other", tag="x", min=50, rc="0", t1=1)]
        fh = self.m.FitHost(w.host, st, history, {})
        r, e, x = fh.req(self.q, "item", "true # gpus=0 est_min=1 tag=x", "demo")
        self.assertEqual(x["admit_min"], 50)
        self.assertEqual(fh.open(r, e, x, self.now)[1], S.WHY["job_too_long"][1])
        self.assertFalse(self.m.forecast.room.peer_room(dict(st, job_limit_revision="stale")))

    def test_locked_ops(self):
        self.register("long|true # gpus=0 est_min=90", pools=["A", "B"])
        pol = self.limit()
        target = dict(pool="A", revision=pol["job_limit_revision"], cards=[], limit=30)
        ctx = dict(project="demo", targets={self.a.host: target}, exempt=False)
        cfg = dict(project="demo", root=str(self.root), jobs=self.path.name, job_limit=ctx)
        def run(op, **kw):
            return self.m.ops.run_op(op, dict(cfg, **kw), limit_check=self.m.sched.check_limits)
        old = self.path.read_text()
        msg = run("queue_add", items=[dict(name="x", line="x|true # gpus=0")])
        self.assertFalse(msg["ok"])
        self.assertEqual(self.path.read_text(), old)
        flag = self.st / "long.failed"
        flag.write_text("1")
        for force in (False, True):
            self.assertFalse(run("queue_retry", names=["long"], force=force)["ok"])
            self.assertEqual(flag.read_text(), "1")
        result = run("queue_add", items=[dict(name="x", line="x|true # gpus=0 est_min=30")])
        self.assertTrue(result["ok"], result)
