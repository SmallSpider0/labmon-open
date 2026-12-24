"""SCM 长任务提醒。只构造隔离的项目、主机与采集数据。"""
from __future__ import annotations

import io
import json
import time
from unittest import mock

from tests.fixtures import NO_HOSTS, isolated, register
from tests.sizes import MediumTest, SmallTest
from labmon import __main__ as cli, caps, collect, config, fleet, fleetops, overview, projects, queuectl, renew, serve, waits


class TaskLeaseBoundaryTest(SmallTest):
    def test_period_and_deadline(self):
        for days, force in [(fleet.DEFAULT_LEASE_DAYS, 30), (3, 75), (5, 0)]:
            period = days * 86400
            window = renew.TaskLease(100 + period, period, force * 60, 3600)
            limit = days * 1440 - force
            self.assertIsNone(renew.task_lease_risk([window], 100, limit))
            risk = renew.task_lease_risk([window], 100, limit + 1)
            self.assertEqual(risk["kind"], "long")
            self.assertEqual(risk["cutoff_ts"], 100 + limit * 60)
            self.assertEqual(risk["limit_s"], limit * 60)
            queued = renew.task_lease_risk([window], 101, limit)
            if force:
                self.assertIsNone(queued)
            else:
                self.assertEqual(queued["kind"], "late")
            self.assertEqual(renew.task_lease_risk([window], 101, limit, elapsed_min=0)["kind"], "late")
            self.assertIsNone(renew.task_lease_risk([window], 101, 0))

    def test_shared_needs_every_candidate(self):
        short = renew.TaskLease(3700, 86400, 1800, 3600)
        long = renew.TaskLease(7300, 604800, 0, 0)
        for other in [long, None]:
            self.assertIsNone(renew.task_lease_risk([short, other], 100, 90))
        self.assertIsNone(renew.task_lease_risk([short, long], 100, 90, plan_start_ts=2000))
        fixed = renew.TaskLease(3700, 86400, 0, 0)
        risk = renew.task_lease_risk([fixed, long], 100, 90, plan_start_ts=2000)
        self.assertEqual(risk["kind"], "late")
        self.assertFalse(risk["force"])
        self.assertEqual(risk["cutoff_ts"], 7300)
        self.assertIsNone(renew.task_lease_risk([], 100, 99999))

    def test_no_eta_needs_both_thresholds(self):
        w = renew.TaskLease(100000, 604800, 1800, 3600)
        self.assertIsNone(renew.task_lease_risk([w], 96399, None, elapsed_min=1440))
        self.assertIsNone(renew.task_lease_risk([w], 96400, None, elapsed_min=1439))
        r = renew.task_lease_risk([w], 96400, None, elapsed_min=1440)
        self.assertIn("结束时间未知", renew.task_lease_message(["demo"], r))


class TaskLeaseFlowTest(MediumTest):
    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS, primary=True)
        path = self.d / "demo.toml"
        path.write_text('id = "demo"\n', encoding="utf-8")
        self.pid = register(path)
        self.out = projects.out_dir(self.pid)
        self.t = int(time.time())
        self.h = config.host_defaults(dict(caps.CAP_PROFILES["scm_self"].cfg, id="node", returned=None, mounts=[], checks=[]))
        self.q = dict(id="lane", host="node", name="测试清单", type="gpu_queue", root="/demo", jobs="train.txt", discover=False)
        self.cfg = dict(projects.load_cfg(self.pid), hosts=[self.h], queues=[self.q])
        self.ar = {"enabled_by_id": {"node": True}, "force_renew_min": 30, "force_warn_min": 60}
        self.raw = {"jobs": [{"name": "train", "est_min": 120}], "worker": {}, "current": []}
        self.board = self.make_board(self.t + 5400)
        self.entry = self.board["hosts"][0]

    def make_board(self, end):
        st = dict(t=self.t, info={"started": end - 7 * 86400, "gpus": []}, running=[], external=[], waiting=[])
        e = overview._host_entry(self.h, {"status": st, "clock": self.t}, None, False, None, self.d, self.t)
        overview._annotate(e, self.h, [], {}, {}, self.t)
        overview.health([e], {"node": self.h}, self.t, fleet_ids=set())
        self.assertEqual(e["lease_end"], end)
        self.assertEqual(caps.host_caps(self.h), caps.caps_of_entry(e))
        return {"hosts": [e], "generated": self.t, "fleet": {"ops": {"auto_renew": self.ar}}}

    def collect_risks(self, dt=0, *, stale=False):
        t = self.t + dt
        probe = {"queues": {"lane": self.raw}, "t": t - (600 if stale else 0), "gpus": []}
        self.snap = collect.build(self.cfg, {"node": (probe, None)}, self.out, {"ok": True}, self.board, t=t)
        return [a for a in self.snap["alerts"] if a["key"].startswith("task_lease:")]

    def test_effective_policy_and_container(self):
        self.ar["force_renew_min"] = 45
        w = fleetops.task_lease_windows(self.board, self.t)["node"]
        self.assertEqual(w.force, 2700)
        for policy in [{"enabled_by_id": {"node": False}}, {"force_renew_min": 0},
                       {"skip": {"node": {"lease_end": w.end + 10}}},
                       {"tried": {"node": {"lease_end": w.end, "force": {"ok": False}}}}]:
            self.board["fleet"]["ops"]["auto_renew"] = {**self.ar, **policy}
            page = self.collect_risks()[0]["page"]
            self.assertIn("平台到期", page)
            self.assertNotIn("强续", page)
        self.ar["skip"] = {"node": {"lease_end": w.end - 604800}}
        self.board["fleet"]["ops"]["auto_renew"] = self.ar
        self.assertFalse(self.collect_risks())
        self.raw["current"] = [dict(name="train", alive=True, t0=self.t - 60)]
        self.assertIn("强续窗口", self.collect_risks()[0]["page"])
        self.entry["lease_end"] -= 3600
        self.assertFalse(self.collect_risks())

    def test_other_platforms_and_missing_period(self):
        for name in ("leased_other", "guest_borrow", "swap_borrow", "member_auto", "colab_ephemeral", "pub_standalone_ssh"):
            h = dict(caps.CAP_PROFILES[name].cfg, lease_end=self.t + 3600, lease_days=7)
            self.assertFalse(fleetops.task_lease_windows({"hosts": [h]}, self.t), name)
        self.entry["lease_days"] = None
        self.assertFalse(self.collect_risks())

    def test_queue_add_and_cli(self):
        target = dict(self.q, home="/demo", is_pool=False)
        lines = [f"task{i} | echo ok # est_min=10800" for i in range(6)]
        lines += ["quick | true # est_min=120", "hold | true # est_min=12000", "short | true"]
        with mock.patch.object(queuectl, "_resolve_reg", return_value=target), mock.patch.object(queuectl, "_run_remote", return_value={}):
            res = queuectl.add_jobs(None, "demo", "node", "train.txt", lines, snap=self.board)
            self.assertEqual([(w["kind"], w["count"]) for w in res["warnings"]], [("long", 6)])
            self.ar["enabled_by_id"]["node"] = False
            fixed = queuectl.add_jobs(None, "demo", "node", "train.txt", lines, snap=self.board)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["added"]), len(lines))
        self.assertEqual([(w["kind"], w["count"]) for w in fixed["warnings"]], [("long", 6), ("late", 1)])
        argv = ["add", "node", "train.txt", "--project", "demo", "--line", lines[0]]
        for as_json in (False, True):
            with mock.patch.object(cli, "_call", return_value=res), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(cli.cmd_queue(argv + (["--json"] if as_json else [])), 0)
            if as_json:
                self.assertEqual(json.loads(out.getvalue()), res)
                self.assertFalse(err.getvalue())
            else:
                self.assertIn("167.5 小时", err.getvalue())
                self.assertIn("6 项", err.getvalue())
                self.assertNotIn("task5", err.getvalue())

    def test_discovered_list(self):
        self.ar["enabled_by_id"]["node"] = False
        self.q.update(discover=True, jobs="*.txt")
        self.raw.update(discovered={"root": "/demo", "jobs": "train.txt"})
        probe = {"queues": {"lane:train": self.raw}, "t": self.t, "gpus": []}
        snap = collect.build(self.cfg, {"node": (probe, None)}, self.out, {"ok": True}, self.board, t=self.t)
        alerts = [a for a in snap["alerts"] if a["key"].startswith("task_lease:")]
        self.assertEqual(len(alerts), 1)
        self.assertIn("train.txt", alerts[0]["msg"])

    def test_queue_plan_history_and_exclusions(self):
        self.raw["jobs"][0]["est_min"] = 30
        self.assertFalse(self.collect_risks())
        self.raw["worker"]["plan"] = {"train": {"t0": self.t + 2400, "t1": self.t + 4200}}
        self.assertFalse(self.collect_risks())
        waits.publish_snapshot(self.out, self.snap)
        keys = waits.wait_check(self.cfg, self.out, waits.state_file(self.out))
        self.assertFalse(any(k.startswith("task_lease:") for k in keys))
        self.ar["enabled_by_id"]["node"] = False
        self.raw["worker"]["plan"]["train"] = {"t0": self.t + 4200, "t1": self.t + 6000}
        self.assertIn("排队", self.collect_risks()[0]["page"])
        self.raw["worker"] = {"dur": {"train": {"min": 100, "src": "同类近 3 次实际用时", "cut": 99999}}}
        self.assertIn("同类", self.collect_risks()[0]["msg"])
        self.raw["worker"]["dur"]["train"]["src"] = "项目统计兜底"
        self.assertFalse(self.collect_risks())
        self.raw["jobs"][0]["est_min"] = 120
        self.assertFalse(self.collect_risks(stale=True))
        for args in ({"paused": True}, {"marks": {"train.verify": 1}}, {"marks": {"train.done": self.t}},
                     {"current": [{"name": "train", "alive": True, "stopped": True, "t0": self.t - 300}]}):
            old = self.raw
            self.raw = {**old, **args}
            self.assertFalse(self.collect_risks(), args)
            self.raw = old

    def test_progress_requires_distinct_samples_and_resets(self):
        self.raw["jobs"][0]["est_min"] = None
        cur = dict(name="train", alive=True, t0=self.t - 600)
        self.raw["current"] = [cur]
        def tick(dt, k):
            cur.update(progress_line=f"PROGRESS {k}/1000", log_mtime=self.t + dt)
            return self.collect_risks(dt)
        self.assertFalse(tick(0, 1))
        self.assertFalse(tick(20, 2))
        self.assertFalse(self.collect_risks(25))
        self.assertFalse(tick(40, 900))
        self.assertFalse(tick(60, 1))
        self.assertFalse(tick(80, 2))
        self.entry["lease_end"] += 1
        a = tick(100, 3)[0]
        self.assertIn("在跑", a["page"])
        self.assertEqual(tick(120, 4)[0]["key"], a["key"])

    def test_unknown_eta_and_old_data(self):
        self.board = self.make_board(self.t + 3300)
        self.raw["current"] = [dict(name="train", alive=True, t0=self.t - 86400, last_line="心跳")]
        alert = self.collect_risks()[0]
        self.assertIn(":unknown:", alert["key"])
        self.assertIn("结束时间未知", alert["page"])
        self.ar["force_renew_min"] = 0
        self.assertFalse(self.collect_risks())
        self.ar["force_renew_min"] = 30
        self.raw["current"][0]["t0"] -= 7 * 86400
        self.assertFalse(self.collect_risks())

    def test_both_channels_batch_recovery_and_owner(self):
        self.raw["jobs"] = [dict(name=f"run{i}", est_min=11000) for i in range(12)]
        alerts = self.collect_risks()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["to"], "both")
        self.assertIn("12 项", serve._project_alert_summary(alerts)["alert_msgs"][0])
        waits.publish_snapshot(self.out, self.snap)
        sf = waits.state_file(self.out)
        def poll():
            return [k for k in waits.wait_check(self.cfg, self.out, sf) if k.startswith("task_lease:")]
        self.assertEqual(poll(), [alerts[0]["key"]])
        self.assertFalse(poll())
        with mock.patch.object(serve, "notify") as notify, mock.patch.object(serve.U, "owner_of", return_value="tester"), \
                mock.patch.object(serve.U, "account", return_value={"name": "tester"}):
            project = serve.Project(self.pid)
            notify.return_value = None
            self.assertFalse(project.push_owner(alerts, self.t))
            notify.return_value = object()
            self.assertEqual(len(project.push_owner(alerts, self.t + 1)), 1)
            self.assertEqual(notify.call_args.kwargs, {"to": ["tester"], "cat": "project_alert", "handled": mock.ANY, "now": self.t + 1})
            self.assertFalse(serve.Project(self.pid).push_owner(alerts, self.t + 2))
            self.raw["jobs"].pop(0)
            remaining = self.collect_risks(5)
            waits.publish_snapshot(self.out, self.snap)
            self.assertFalse(poll())
            self.assertFalse(project.push_owner(remaining, self.t + 5))
            self.raw["jobs"].append(dict(name="extra", est_min=10500))
            updated = self.collect_risks(10)
            waits.publish_snapshot(self.out, self.snap)
            self.assertIn("extra", poll()[0])
            self.assertIn("extra", serve.Project(self.pid).push_owner(updated, self.t + 10)[0])
            self.assertEqual(notify.call_count, 3)
            body = notify.call_args.args[0][0].render("en")
            self.assertIn("New jobs: 1 (extra)", body)
            self.assertIn("lease limit", body)

    def test_project_view_isolation_and_deferred_delivery(self):
        self.raw["jobs"] = [dict(name=f"run{i}", est_min=12000) for i in range(3)]
        alerts = self.collect_risks()
        waits.publish_snapshot(self.out, self.snap)
        summary = {"projects": [{"id": self.pid, **serve._project_alert_summary(alerts)}]}
        for name, allowed in [("owner", {self.pid}), ("other", set())]:
            who = serve.U.Ident(name, "user", frozenset({"read"}), "token", "test")
            access = serve.U.Access(allowed, set(), set())
            view = serve.U.view(who, summary, acc=access)
            self.assertEqual(bool(view["projects"]), bool(allowed))
            self.assertEqual("run0" in json.dumps(view), bool(allowed))
        sf = waits.state_file(self.out)
        current = set()
        pending = waits.wait_check(self.cfg, self.out, sf, commit=False, out_current=current)
        self.assertEqual(pending, waits.wait_check(self.cfg, self.out, sf, commit=False))
        self.assertTrue(set(alerts[0]["task_keys"]) <= current)
        waits.commit_delivery(self.pid, sf, pending, current)
        self.assertFalse(waits.wait_check(self.cfg, self.out, sf))

    def test_expired_policy_and_pauses(self):
        self.ar["enabled_by_id"]["node"] = False
        self.board["sched"] = {"projects": [{"id": "demo", "paused": {"hosts": None}}]}
        self.assertFalse(self.collect_risks())
        del self.board["sched"]
        self.entry["status"]["overrides"] = [{"kind": "target_pause", "allow_projects": []}]
        self.assertFalse(self.collect_risks())
        self.entry["status"]["overrides"] = []
        self.assertFalse(self.collect_risks(300))
        self.ar["enabled_by_id"]["node"] = True
        del self.ar["force_renew_min"]
        self.assertIn("平台到期", self.collect_risks()[0]["page"])

    def test_same_period_and_six_hour_receipts(self):
        self.ar["enabled_by_id"]["node"] = False
        first = self.collect_risks()
        self.entry["lease_end"] += 2
        self.raw["jobs"][0]["est_min"] += 10
        self.assertEqual(self.collect_risks()[0]["key"], first[0]["key"])
        self.board = self.make_board(self.t + 6600)
        self.assertNotEqual(self.collect_risks()[0]["key"], first[0]["key"])
        with mock.patch.object(serve, "notify", return_value=object()), mock.patch.object(serve.U, "admins", return_value=["admin"]):
            project = serve.Project(self.pid)
            self.assertTrue(project.push_owner(first, self.t))
            project.push_owner([], self.t + 20)
            self.assertFalse(project.push_owner(first, self.t + 30))
            self.assertFalse(serve.Project(self.pid).push_owner(first, self.t + serve.PUSH_AGAIN_S + 10))
            self.assertTrue(project.push_owner(first, self.t + 2 * serve.PUSH_AGAIN_S + 11))
