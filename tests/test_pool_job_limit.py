"""共有池限长配置、真实路由与采集。"""
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from labmon import api, collect, config as CF, overview, pool, probe, projects, queuectl, state, users
from labmon.worker import common, ops, pure, sched
from tests.fixtures import fake_status, memory_request, make_token
from tests.sizes import MediumTest, SmallTest
from tests.test_joint import JointBase


class SettingsTest(JointBase, SmallTest):
    def test_limit_hints(self):
        unknown = pure.wait_state_info("job_time_unknown")["why"]
        for part in ("缺少 est_min", "近期成功", "请填写 est_min", "不限时长"):
            self.assertIn(part, unknown)
        self.save(max_job_min=30)
        ctx = dict(project="p", exempt=False, targets={"a": dict(limit=30, cards=[])})
        item = queuectl.validate_line("task|true # gpus=0 est_min=45", is_pool=True)
        with mock.patch.object(queuectl, "execution_hosts", return_value={"a"}), \
                mock.patch.object(pool, "limit_context", return_value=dict(job_limit=ctx)), \
                self.assertRaises(queuectl.QueueError) as pre:
            queuectl.job_limits("p", dict(host="a"), {}, [item])
        with mock.patch.object(sched, "limit_history", return_value={}), self.assertRaises(ops._OpError) as batch:
            sched.check_limits(ctx, [("task", "true # gpus=0 est_min=45")])
        self.assertEqual((pre.exception.code, batch.exception.code), (409, 409))
        self.assertIn("1 条任务", str(batch.exception))
        for msg in (sched.WHY["job_too_long"][1], str(pre.exception), str(batch.exception)):
            for part in ("est_min", "同项目", "同基础名", "同 tag", "近期成功", "最大值", "运行中", "禁止调低 est_min", "假拆段", "拆短", "其他授权池", "不可拆分", "联系管理员"):
                self.assertIn(part, msg)

    def save(self, **kw):
        return CF.save_pool("A", hosts=["nodeA"], members=["u1"], **kw)["pool"]

    def test_three_states(self):
        self.assertNotIn("max_job_min", self.save())
        self.assertEqual(self.save(max_job_min=45)["max_job_min"], 45)
        self.assertEqual(self.save()["max_job_min"], 45)
        self.assertEqual(pool.manage_data({})["pools"][0]["max_job_min"], 45)
        for bad in (False, True, -1, 1.0, "60", 2**53, float("inf")):
            with self.assertRaises(CF.ConfigError):
                self.save(max_job_min=bad)
            self.assertEqual(CF.pools()["A"]["max_job_min"], 45)
        self.assertNotIn("max_job_min", self.save(max_job_min=0))
        self.assertNotIn("max_job_min", self.save(max_job_min=None))
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.A]", '[pools.A]\nowner="u1"'))
        with self.assertRaisesRegex(CF.ConfigError, "个人"):
            self.save(max_job_min=1)

    def test_worker_and_scope(self):
        self.save(max_job_min=20, admin_priority=False)
        for pid, owner in (("alpha", "u0"), ("beta", "u0"), ("legacy", None)):
            projects.put_config(pid, f'id = "{pid}"\n', owner=owner)
        projects.set_compute("beta", ["pool:B"], "u0")
        h = CF.active_hosts()[0]
        snap = dict(hosts=[dict(id=h["id"], status=dict(caps=list(common.CAPS)))])
        doc = overview._to_worker([], time.time(), {}, snap)[1](h)["sched.json"]
        self.assertEqual(doc["job_limit_exempt_projects"], ["alpha"])
        self.assertNotIn("owner_projects", doc)
        self.assertTrue(pure.valid_limit(doc, time.time()))
        old = overview._to_worker([], time.time(), {}, {})[1](h)["sched.json"]
        self.assertEqual((old["allowed_projects"], old["claim"]), ([], []))
        self.assertNotIn("joint", old)
        snap["hosts"][0]["status"]["caps"] = [pure.JOB_LIMIT_CAP]
        legacy = overview._to_worker([], time.time(), {}, snap)[1](h)["sched.json"]
        self.assertEqual(legacy["allowed_projects"], [])
        self.assertNotIn("joint", legacy)
        self.assertFalse(pool.limit_capable(snap["hosts"][0]))

    def test_capacity_intersection(self):
        def entry(n, limit):
            return dict(worker_up=True, status=dict(max_job_min=limit, info=dict(gpus=[dict(total=48000)] * n)))
        entries = {"a": entry(2, 30), "b": entry(1, None)}
        def code(m, n):
            return pool.joint_capacity(entries, entries, n, 2, 1, project="p", name="j", admit_min=m)[0]
        self.assertIsNone(code(30, 2))
        self.assertEqual(code(30.001, 2), "job_too_long")
        self.assertIsNone(code(120, 1))
        entries.pop("b")
        self.assertEqual(code(None, 0), "job_time_unknown")
        self.assertEqual(code(50, 0), "job_too_long")

    def test_two_distinct_rounds(self):
        q = dict(id="lane", project="p", host="a", jobs="q")
        st = dict(max_job_min=30)
        work = dict(wst={"a": dict(status=st, worker_up=True)}, joint_nofit={})
        def cycle(t):
            alerts = []
            work.update(worker_board_t=t, previous_nofit=work["joint_nofit"], joint_nofit={})
            jobs = [dict(id="j", status="queued", ngpu=0, plan=dict(t0=1))]
            collect._joint_limits(q, {}, jobs, dict(jobs=[dict(name="j", cmd="run # est_min=45")]), work, alerts, t)
            return jobs[0], alerts
        initial, notices = cycle(1)
        self.assertIsNone(initial["plan"])
        self.assertNotIn("blocked_why", initial)
        self.assertFalse(notices)
        self.assertFalse(cycle(1)[1])
        job, notices = cycle(2)
        self.assertTrue(job["blocked_why"])
        self.assertEqual(notices[0]["key"], "job_limit:lane")
        for part in ("q 有 1 条任务", "est_min", "同 tag/同族近期实测历史", "禁止低报", "假拆段", "仅因长短任务混用 tag", "未开跑任务细分 tag", "拆短任务或调整目标池"):
            self.assertIn(part, notices[0]["msg"])
        english = collect.localize_alert(notices[0], "en")["msg"]
        for part in ("est_min", "Do not under-report est_min", "separate tags", "split them", "different pool"):
            self.assertIn(part, english)
        self.assertNotRegex(english, r"[\u4e00-\u9fff{}]")
        page, meta = collect._wait_gone_page(json.loads(json.dumps(notices[0])), is_nw=False)
        upgraded = dict(notices[0], page=page, _i18n=dict(notices[0]["_i18n"], page=meta))
        self.assertIn(english, collect.localize_alert(upgraded, "en")["page"])
        st["max_job_min"] = 45
        self.assertFalse(cycle(3)[1])
        self.assertFalse(work["joint_nofit"])

    def test_joint_fit_and_collect(self):
        target = dict(joint_id="reg", root="/demo", jobs="jobs.txt")
        projections = {("disk", h): [dict(joint="reg", pool=p)] for h, p in
                       (("srv-1", "pool-short"), ("srv-2", "pool-long"))}
        row = dict(name="job_s1", status="pending", line="true # gpus=0 est_min=1")
        lane = dict(project="p", root="/demo", queue="./jobs.txt", jobs=["job_s1"])
        short = dict(max_job_min=10, todo=[dict(lane, admission={"job_s1": 10.001}, admit_overrun_min={"job_s1": 10.001})])
        hosts = [dict(id="srv-1", worker_up=True, status=short),
                 dict(id="srv-2", worker_up=True, status=dict(max_job_min=30, todo=[dict(lane, admission={"job_s1": 1})]))]
        self.enterContext(mock.patch.object(api, "snapshot", return_value=dict(hosts=hosts)))
        self.enterContext(mock.patch.object(api.QCTL, "_resolve_reg", return_value=target))
        self.enterContext(mock.patch.object(api.JT, "projections", return_value=projections))
        self.enterContext(mock.patch.object(api.QCTL, "_read_queue_groups", return_value=[dict(par=2, rows=[row])]))
        def fit():
            return api._domain_fit(["/demo", "jobs.txt"], "p", None)["rows"][0]
        self.assertEqual(fit()["fit"], {"pool-short": "job_too_long", "pool-long": "ok"})
        self.assertEqual(fit()["overrun_pools"], ["pool-short"])
        q = dict(target, id="lane", project="p", joint=dict(id="reg"))
        raw = dict(jobs=[dict(name="job_s1", cmd=row["line"])])
        work = dict(wst={h["id"]: h for h in hosts}, worker_board_t=1, previous_nofit={}, joint_nofit={})
        for consumers, reason in ((["srv-1", "srv-2"], None), (["srv-1"], "job_too_long")):
            job = dict(id="job_s1", status="queued", ngpu=0)
            collect._joint_limits(q, dict(consumers=consumers), [job], raw, work, [], 1)
            self.assertTrue(job["overrun"])
            self.assertEqual(job.get("nofit_reason"), reason)
        short.update(todo=[lane], waiting=[dict(lane, name="job_s1", code=pure.CANARY_WAIT)])
        self.assertEqual(fit()["fit"], {"pool-short": pure.CANARY_WAIT, "pool-long": "ok"})
        short["waiting"][0]["why"] = pure.TRIAL_WHY
        self.assertIn(pure.TRIAL_WHY, api._domain_fit(["/demo", "jobs.txt"], "p", None)["out"])
        long_lane = projections.pop(("disk", "srv-2"))
        self.assertEqual(fit()["fit"], {"pool-short": pure.CANARY_WAIT})
        self.assertIn(pure.TRIAL_WHY, api._domain_fit(["/demo", "jobs.txt"], "p", None)["out"])
        projections["disk", "srv-2"] = long_lane
        row["migration"] = dict(state="queued", maintenance=True, from_pool="pool-short")
        self.assertEqual(fit()["fit"], {"pool-short": "job_too_long", "pool-long": "ok"})
        self.assertNotIn("overrun_pools", fit())
        self.assertEqual(api._domain_fit(["/demo", "jobs.txt"], "p", None)["out"].count(pure.MAINTENANCE_WHY), 1)
        for disabled in (None, 0):
            short.update(max_job_min=disabled)
            self.assertEqual(fit()["fit"], {"pool-short": "ok", "pool-long": "ok"})

    def test_queue_ls_guidance(self):
        import io
        from labmon import __main__ as cli
        lane = dict(project="demo", root="/demo", jobs="jobs.txt")
        row = dict(name="sample", status="pending", line="sample|true")
        wait = dict(project="demo", root="/demo", queue="./jobs.txt", name="sample", code=pure.CANARY_WAIT,
                    why=pure.TRIAL_WHY)
        status = dict(max_job_min=20, waiting=[wait])
        snap = dict(hosts=[dict(id="srv-a", status=status)], regs=[dict(host="srv-a", queues=[lane])])
        self.enterContext(mock.patch.object(queuectl, "_check_registered"))
        self.enterContext(mock.patch.object(queuectl, "_run_remote", return_value=dict(items=[dict(lane, rows=[row])])))
        def output():
            reply = queuectl.ls_queues(None, "demo", host="srv-a", snap=snap)
            with mock.patch.object(cli, "_call", return_value=reply), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(cli.cmd_queue(["ls", "--project", "demo", "--host", "srv-a"]), 0)
            return out.getvalue()
        self.assertIn(pure.TRIAL_WHY, output())
        for note in pool.GUARD_REASONS:
            self.assertEqual(pool.guard_text(note, "zh-CN"), note)
            self.assertNotRegex(pool.guard_text(note, "en"), r"[一-龥]")
            for word in ("自动恢复", "6 小时", "48 小时", "≥2 分钟", "无上限长时池", "不必改名", "换项目", "压低 est_min", "PROGRESS"):
                self.assertIn(word, note)
        wait.update(code="job_too_long", why=pure.MAINTENANCE_WHY)
        self.assertIn(pure.MAINTENANCE_WHY, output())
        wait["why"] = "其他诊断"
        self.assertNotIn("其他诊断", output())
        wait["why"] = pure.TRIAL_WHY
        status["max_job_min"] = 0
        self.assertNotIn("PROGRESS", output())

    def test_view_order(self):
        st = dict(max_job_min=1, job_limit_exempt_projects=["private"], job_limit_revision="version", trial_paused=["private"],
                  trial_bans={"private": ["private"]}, trial_serial=["private"],
                  todo=[dict(project="p", jobs=["j"], admission={"j": 88}, admit_overrun_min={"j": 88})])
        h = dict(id="a", status=st)
        for admin in (True, False, False, True):
            view = users._clean_host(h, {"p"}, admin=admin)
            self.assertNotIn("private", json.dumps(view))
            self.assertNotIn("admission", json.dumps(view))
            self.assertNotIn("admit_overrun_min", json.dumps(view))
        self.assertEqual(st["todo"][0]["admission"], {"j": 88})


class ProbeEstTest(SmallTest):
    def _parse(self, cases, **kw):
        with TemporaryDirectory() as d:
            Path(d, "q.txt").write_text("".join(f"t{i}|run {c}\n" for i, c in enumerate(cases)), encoding="utf-8")
            jobs = probe.queue_gpu_queue(dict(root=d, jobs="q.txt", readonly=True, **kw))["jobs"]
        return [j["est_min"] for j in jobs]

    def test_est_min_matches_worker_strict_positive(self):
        bad = ("est_min=0", "est_min=120m", "est_min=2h", "est=180", "est_min=" + "9" * 400,
               "est_min=1.3.5", "fooest_min=10", "-est_min=10", "est_min=-1", "est_min=inf", "est_min=1.")
        cases = {**dict.fromkeys(bad), "est_min=1": 1.0, "est_min=1.5,abc": 1.5, "est_min=2;": 2.0, "est_min=3 x": 3.0}
        self.assertEqual(self._parse(cases), list(cases.values()))
        custom = {"est=180": 180.0, "est=0": None, "est=-1": None, "est=inf": None,
                  "est=nan": None, "est=bad": None, "est=1e999": None, "est_min=1": None}
        self.assertEqual(self._parse(custom, est_re=r"est=(\S+)"), list(custom.values()))
        self.assertEqual(pure.base_name("x4_s146_seed0"), "x4")


class SaveRouteTest(JointBase, MediumTest):
    def test_save_route(self):
        admin = make_token("u0")
        body = dict(id="A", hosts=["nodeA"], members=["u1"], max_job_min=True)
        board = SimpleNamespace(overview=mock.Mock(), shutdown_ev=mock.Mock(is_set=lambda: False),
                                min_client_commit=None, ephemeral_urls=[], secure=False, projects={})
        def send():
            status, _, raw = memory_request("/api/pools/save", admin, body=body, board=board)
            return status, json.loads(raw)
        self.assertEqual(send()[0], 400)
        body.update(max_job_min=20)
        self.assertEqual(send()[0], 409)
        h = CF.active_hosts()[0]
        now = time.time()
        doc = fake_status(t=now, host=h["id"], caps=list(common.CAPS))
        raw = ("\n" + overview.SEP + "\n").join([json.dumps(doc), "", "", str(int(now)), "", "", "", "", ""])
        entry = overview._host_entry(h, raw, None, False, None, state.state_dir(), now)
        overview._annotate(entry, h, [], {}, {}, now)
        state.save_json(state.state_dir() / "snapshot.json", dict(hosts=[entry]))
        code, saved = send()
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["job_limit_status"], "pending")
        body.update(max_job_min=None)
        self.assertIsNone(send()[1]["max_job_min"])
