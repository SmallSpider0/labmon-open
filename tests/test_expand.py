"""合成双池经真实采集条目、登记、授权与 worker 清单锁验证扩池。"""
import io
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from threading import Event
from unittest import mock

from labmon import config as CF, expand, joint, overview, plan_view, projects, queuectl, state, workerctl
from labmon.worker import pure
from tests.worker.helpers import gpu_info, wait_job_done
from tests.fixtures import fake_status, make_token, memory_request
from tests.sizes import LargeTest
from tests.worker.test_joint_worker import JointWorkers


class ExpandTest(JointWorkers, LargeTest):
    def setUp(self):
        super().setUp()
        projects.set_compute("demo", ["pool:A", "pool:B"], "u1")
        self.registry = self.home / "hosts/pool:A/shared"
        self.registry.mkdir(parents=True)
        self.snapshot = state.state_dir() / "snapshot.json"
        self.admin = make_token("u0")
        self.member = make_token("u1", "user", ("read", "project"))
        self.enterContext(mock.patch.object(queuectl.LK.SSHLink, "op", side_effect=self.local_op))
        snap = state.snapshot()
        for e in snap["hosts"]:
            e.update(worker_up=True, home=str(self.home))
            e["status"].update(info=dict(gpus=[dict(i=0, uuid="card", total=48000)]))
        state.save_json(self.snapshot, snap)

    def api(self, action, body=None, code=200, *, member=False):
        board = SimpleNamespace(projects={}, shutdown_ev=Event(), min_client_commit=None, ephemeral_urls=[], secure=False)
        status, _, data = memory_request("/api/" + action, self.member if member else self.admin, body=body, board=board)
        self.assertEqual(status, code, data[:300])
        return json.loads(data)

    def add(self, name, extra="vram=2", **flags):
        jobs = name + ".txt"
        (self.root / jobs).write_text("# labmon: par=2\nfirst|true # vram=2\nsecond|true # " + extra + "\nlast|true # vram=2\n")
        (self.root / (name + ".env")).write_text(queuectl.build_env_text(jobs)[0])
        reg = dict(root=str(self.root), jobs=jobs, project="demo", **flags)
        state.save_json(self.registry / (name + ".json"), reg)
        q = self.m.queue.load_queue(dict(reg, _slug=name))
        st = Path(q["state"])
        st.mkdir(parents=True, exist_ok=True)
        return dict(q, shared="A", pool="A"), st

    def refresh(self):
        raw = "".join(f"{overview.REG} pool:A/shared {p.name} 1\n{p.read_text()}\n" for p in sorted(self.registry.glob("*.json")))
        snap = state.snapshot()
        snap["regs"] = [dict(home=str(self.home), host="pool:A", queues=overview._parse_regs(raw).get("pool:A", []))]
        state.save_json(self.snapshot, snap)

    def preview(self):
        return self.api("pools/expand/preview")["items"]

    def apply(self, items, drain=False):
        return self.api("pools/expand/apply", dict(items=items, drain_running=drain))["items"]

    def running(self):
        q, st = self.add("run")
        self.refresh()
        self.assertEqual(self.m.claim_try(q, "first", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(q, "first", self.a.host, 1, 123))
        return q, st

    def test_zero_card_gates(self):
        from labmon import pool
        host = state.snapshot()["hosts"][0]
        h, st = host["id"], host["status"]
        for gate, code in ((dict(disk_gate=dict(on=True)), "disk_gate"),
                           (dict(overrides=[dict(kind="drain")]), "drain"), ({}, None)):
            matched = []
            result = pool.joint_capacity({h: dict(host, status=dict(st, **gate))}, [h], 0, 0,
                                         self.now, project="p", matched=matched)
            self.assertEqual((result[0], matched), (code, [] if code else [h]))

    def test_per_host_requires_all_candidates(self):
        q, _ = self.add("quota", "vram=2 scratch=1")
        path = Path(q["jobs_path"])
        path.write_text(path.read_text().replace("par=2", "par=2 per_host=1"))
        self.refresh()
        snap = state.snapshot()
        caps = next(h["status"]["caps"] for h in snap["hosts"] if h["id"] == self.b.host)
        caps.remove("per_host1")
        state.save_json(self.snapshot, snap)
        item, = self.preview()
        self.assertEqual(item["status"], "skipped")
        self.assertIn("per_host1", str(item))
        caps.append("per_host1")
        caps.remove("scratch1")
        state.save_json(self.snapshot, snap)
        item, = self.preview()
        self.assertEqual(item["status"], "skipped")
        self.assertIn("scratch", str(item))
        caps.append("scratch1")
        state.save_json(self.snapshot, snap)
        item, = self.preview()
        self.assertEqual(item["status"], "ready")
        self.apply([item])
        self.assertTrue(self.m.list_per_host(path.read_text()))

    def test_limits_per_line(self):
        self.add("mix", "vram=2 est_min=90")
        self.refresh()
        path = CF.hosts_file()
        original = path.read_text()
        def limit(value):
            path.write_text(original.replace("[pools.B]", f"[pools.B]\nmax_job_min={value}"))
            self.push()
            snap = state.snapshot()
            for e in snap["hosts"]:
                if e["id"] in self.hosts.ws:
                    e["status"].update(pure.limit_view(self.hosts.ws[e["id"]].policy()))
            state.save_json(self.snapshot, snap)
        limit(30)
        item, = self.preview()
        self.assertEqual(item["status"], "ready", item)
        self.assertEqual(item["limits"], {"B": 30})
        limit(60)
        self.assertNotEqual(self.apply([item])[0]["status"], "expanded")
        row, = self.preview()
        self.assertEqual(self.apply([row])[0]["status"], "expanded")

    def test_offline_limit_target(self):
        self.add("mixed")
        self.refresh()
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.B]", "[pools.B]\nmax_job_min=30"))
        self.push()
        snap = state.snapshot()
        for e in snap["hosts"]:
            if e["id"] == self.b.host:
                e["worker_up"] = False
        state.save_json(self.snapshot, snap)
        row, = self.preview()
        self.assertEqual(row["status"], "ready", row)
        self.assertEqual(self.apply([row])[0]["status"], "expanded")

    def test_limit_reset_invalidates_preview(self):
        self.add("pending", "vram=2 est_min=25")
        self.refresh()
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.B]", "[pools.B]\nmax_job_min=30"))
        self.push()
        snap = state.snapshot()
        for e in snap["hosts"]:
            if e["id"] == self.b.host:
                e["status"].update(pure.limit_view(self.b.policy()))
        state.save_json(self.snapshot, snap)
        before, = self.preview()
        self.assertEqual(before["status"], "ready")
        rule = dict(project="demo", all_tags=True, dur=True, t=self.now-1)
        state.save_json(self.home / "hist_reset.json", dict(rules=[rule]))
        after, = self.preview()
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(self.apply([before])[0]["status"], "skipped")

    def test_model_move_refused_before_cut(self):
        self.register("target|true # vram=2", pools=["A", "B"])
        self.add("src", "gpu=ModelX vram=2")
        self.refresh()
        src = self.root / "src.txt"
        before = src.read_text(), self.path.read_text()
        with self.assertRaisesRegex(queuectl.QueueError, "型号"):
            queuectl.move_jobs(None, "demo", "pool:A", "src.txt", "domain", self.path.name, ["second"])
        self.assertEqual((src.read_text(), self.path.read_text()), before)

    def test_preflight_move_and_add(self):
        self.add("src", "vram=2 est_min=90")
        self.add("dst")
        src, dst = self.root / "src.txt", self.root / "dst.txt"
        dst.write_text("other|true # vram=2 est_min=25\n")
        self.refresh()
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.A]", "[pools.A]\nmax_job_min=30"))
        self.push()
        snap = state.snapshot()
        for e in snap["hosts"]:
            if e["id"] == self.a.host:
                e["status"].update(pure.limit_view(self.a.policy()))
        state.save_json(self.snapshot, snap)
        previous = src.read_text(), dst.read_text()
        with self.assertRaisesRegex(queuectl.QueueError, "时长"):
            queuectl.move_jobs(None, "demo", "pool:A", "src.txt", "pool:A", "dst.txt", ["second"])
        with self.assertRaisesRegex(queuectl.QueueError, "时长"):
            queuectl.add_jobs(None, "demo", "pool:A", "dst.txt", ["new|true # gpus=0 est_min=31"])
        self.assertEqual((src.read_text(), dst.read_text()), previous)

    def test_legacy_registration_expands_after_admin_confirmation(self):
        self.add("legacy", pool_locked=True)
        self.add("plain")
        self.refresh()
        snap = state.snapshot()
        for q in snap["regs"][0]["queues"]:
            self.assertNotIn("pool_locked", q)
            if q["jobs"] == "legacy.txt":
                # 升级前生成的快照也能直接预览，无需等下一次采集。
                q["pool_locked"] = True
        state.save_json(self.snapshot, snap)
        expand.tick(snap)
        self.assertFalse(joint.projections())
        rows = self.preview()
        self.assertEqual([(r["status"], r["auto_expand"]) for r in rows], [("ready", False)] * 2)
        self.assertEqual([r["status"] for r in self.apply(rows)], ["expanded"] * 2)
        self.assertFalse(list(self.registry.glob("*.json")))
        self.assertEqual([len(items) for items in joint.projections().values()], [2, 2])

    def test_classify_and_recheck(self):
        self.add("ready")
        self.add("model", "gpu=L4 vram=2")
        self.add("missing", "gpus=1")
        for name, marker, value in [("verify", "first.verify", ""), ("exit", "first.a1.rc", "0"),
                                    ("pending", "current", "first 0"), ("frozen", "current", "first 22 a b gone"),
                                    ("paused", "paused", "")]:
            _, st = self.add(name)
            (st / marker).write_text(value)
        self.running()
        rows = {r["jobs"][:-4]: r for r in self.preview()}
        self.assertEqual({k: v["status"] for k, v in rows.items()}, dict(
            ready="ready", run="running", model="skipped", missing="skipped", paused="skipped",
            verify="blocked", exit="blocked", pending="blocked", frozen="blocked"))
        self.api("pools/expand/apply", dict(items=[rows["ready"]] * 21), 400)
        self.api("pools/expand/apply", dict(items=[rows["ready"]], drain_running=1), 400)
        self.api("pools/expand/preview", code=403, member=True)
        self.assertEqual(self.apply([rows["run"]])[0]["status"], "running")
        self.assertFalse(expand._load()["drains"])
        self.add("ready")
        self.assertEqual(self.apply([rows["ready"]])[0]["status"], "skipped")

    def test_prepare_distinguishes_verify_and_frozen(self):
        cases = [("only_v", ["v1", "v2"], []), ("only_f", [], ["f1"]), ("both_vf", ["v1", "v2"], ["f1"])]
        for name, _, _ in cases:
            self.add(name)
        _, st_disk = self.add("disk_v")
        (st_disk / "first.verify").write_text("")
        self.refresh()
        snap = state.snapshot()
        for host in snap["hosts"][:2]:
            todo = []
            for name, verify, frozen in cases:
                lane = dict(project="demo", root=str(self.root), queue=f"{name}.txt", jobs=[])
                if verify:
                    lane["verify"] = verify
                if frozen:
                    lane["frozen"] = frozen
                todo.append(lane)
            host["status"]["todo"] = todo
        state.save_json(self.snapshot, snap)
        rows = {r["jobs"][:-4]: r for r in self.preview()}
        self.assertEqual({k: rows[k]["status"] for k in ("only_v", "only_f", "both_vf", "disk_v")},
                         dict(only_v="blocked", only_f="blocked", both_vf="blocked", disk_v="blocked"))
        self.assertEqual(rows["only_v"]["reason"], "存在待核验结果（.verify，2 条）")
        self.assertEqual(rows["only_f"]["reason"], "存在冻结认领（frozen，1 条）")
        self.assertEqual(rows["both_vf"]["reason"], "存在待核验结果（.verify，2 条）；存在冻结认领（frozen，1 条）")
        self.assertEqual(rows["disk_v"]["reason"], expand._REASONS["busy"])

    def test_cli_and_permissions(self):
        from labmon import __main__ as cli
        self.running()
        def request(method, path, body, **kwargs):
            self.assertTrue(kwargs["admin"])
            self.assertEqual(method, "GET" if body is None else "POST")
            self.assertEqual(memory_request(path, self.admin, entry="public", body=body)[0], 404)
            self.assertEqual(memory_request(path, self.member, body=body)[0], 403)
            return self.api(path.removeprefix("/api/"), body)
        def run(*args, items=None):
            out = io.StringIO()
            with mock.patch.object(cli, "_call", side_effect=request), mock.patch.object(cli, "print", out.write, create=True), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(items))):
                self.assertEqual(cli.cmd_pool(["expand", *args]), 0)
            return json.loads(out.getvalue())
        result = run("--preview")
        self.assertEqual(result["limit"], 20)
        result = run("--apply", "--drain-running", items=result["items"])
        self.assertEqual(result["items"][0]["status"], "draining")
        self.assertEqual(run("--cancel", items=result)["items"][0]["status"], "cancelled")
        with mock.patch.object(expand.LS, "primary", return_value=False), mock.patch.object(joint, "_exchange") as exchange:
            expand.tick(state.snapshot())
            with self.assertRaises(CF.ConfigError):
                expand.apply(result)
            exchange.assert_not_called()

    def test_drain(self):
        q, st = self.running()
        current = (st / "current").read_bytes()
        self.assertEqual(self.apply(self.preview(), True)[0]["status"], "draining")
        self.assertTrue((st / "paused").exists())
        self.assertEqual((st / "current").read_bytes(), current)
        self.assertIsNone(self.m.claim_try(q, "second", self.a.host, self.now)[0])
        offline = state.snapshot()
        offline["hosts"] = offline["hosts"][:1]
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("临时失联不转换、不撤销")):
            expand.tick(offline)
        self.assertTrue((st / "paused").exists())
        self.assertTrue(self.m.settle(q, "first", 123, self.a.host, 1, [(".done", "0")]))
        expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.assertFalse(expand._load()["drains"])
        self.assertTrue((st / "first.done").exists())
        self.assertFalse(list(self.registry.glob("*.json")))
        self.assertIsNone(self.m.claim_try(q, "second", self.a.host, self.now)[0])
        self.push()
        self.assertEqual([r[0] for r in self.race("second", "last")], [1, 1])
        self.assertEqual(json.loads((st / "attempts.json").read_text()), dict(first=1, second=1, last=1))

    def test_cancel_and_revoke(self):
        q, st = self.running()
        self.apply(self.preview(), True)
        item, = self.preview()
        self.assertEqual(item["status"], "draining")
        self.api("pools/expand/cancel", dict(items=[item]))
        self.assertFalse((st / "paused").exists())
        self.assertEqual(self.m.claim_try(q, "second", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.settle(q, "second", 0, self.a.host, 1))
        self.apply(self.preview(), True)
        projects.set_compute("demo", ["pool:A"], "u1")
        expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.assertFalse(expand._load()["drains"])
        self.assertFalse(joint.projections())

    def test_batch_retry(self):
        self.add("first")
        self.add("second")
        self.refresh()
        items = self.preview()
        def refuse(q, path, reg, old, par):
            if reg["jobs"] == "first.txt":
                return {"refused": "busy"}
            return install(q, path, reg, old, par)
        install = self.m.queue._joint_install
        with mock.patch.object(self.m.queue, "_joint_install", side_effect=refuse):
            self.assertEqual([i["status"] for i in self.apply(items)], ["blocked", "expanded"])
        self.assertEqual({q["jobs"]: r["host"] for r in state.snapshot()["regs"] for q in r["queues"]},
                         {"first.txt": "pool:A", "second.txt": "domain"})
        self.assertEqual([i["status"] for i in self.apply(items)], ["expanded", "expanded"])
        self.assertEqual(len(joint._index()[str(self.home)]["lists"]), 2)

    def test_batch_index_and_scope_binding(self):
        for i in range(20):
            self.add(f"batch{i}")
        self.refresh()
        with mock.patch.object(self.m.queue, "_joint_index", wraps=self.m.queue._joint_index) as index:
            rows = self.preview()
            self.assertEqual(index.call_count, 1)
            self.add("future")
            self.refresh()
            self.assertEqual(self.apply([dict(rows[0], target_pools=["A", "C"])])[0]["status"], "skipped")
            index.reset_mock()
            with mock.patch.object(os, "replace", wraps=os.replace) as replace:
                self.assertEqual([i["status"] for i in self.apply(rows)], ["expanded"] * 20)
            self.assertEqual(sum(Path(c.args[1]) == self.snapshot for c in replace.call_args_list), 1)
            self.assertEqual(index.call_count, 2)
        self.assertEqual([p.name for p in self.registry.glob("*.json")], ["future.json"])

    def test_alias(self):
        self.add("batch")
        self.refresh()
        self.assertEqual(self.apply(self.preview())[0]["status"], "expanded")
        q = dict(host="pool:A", project="demo", jobs="batch.txt")
        self.api("queue/add", dict(q, line="new|true # vram=2"), member=True)
        self.api("queue/par", dict(q, par=3), member=True)
        got, = self.api("queue/ls?project=demo&host=pool:A&jobs=batch.txt", member=True)["queues"]
        self.assertEqual((got["par"], got["host"]), (3, "domain"))
        snap = state.snapshot()
        run = snap["hosts"][1]["status"]
        run["running"] = [dict(name="new", project="demo", pid=123, root=str(self.root), queue=q["jobs"],
                               shared="domain", joint=got["joint"], pool="B", t0=self.now)]
        state.save_json(self.snapshot, snap)
        self.api("queue/kill", dict(q, job="new"), member=True)
        self.assertTrue((self.home / "hosts/nodeB/kills.json").exists())
        run["running"] = []
        state.save_json(self.snapshot, snap)
        st, logs = self.m.ops.joint_dirs(str(self.root), q["jobs"], [])
        (Path(st) / "new.failed").touch()
        self.api("queue/retry", dict(q, names=["new"]), member=True)
        Path(logs).mkdir(parents=True, exist_ok=True)
        (Path(logs) / "new.log").write_text("ok\n")
        self.assertIn("ok", self.api("queue/log?project=demo&host=pool:A&jobs=batch.txt&job=new", member=True)["text"])
        self.api("queue/rm", dict(q, names=["new"]), member=True)
        for host in ("pool:B", "pool:D"):
            self.api("queue/par", dict(q, host=host, par=1), 403, member=True)
        denied = self.api("queue/ls?project=demo&host=pool:B&jobs=batch.txt", code=403, member=True)
        self.assertIn("domain", str(denied))
        projects.set_compute("demo", ["pool:B"], "u1")
        self.api("queue/par", dict(q, par=1), 403, member=True)

    def test_ambiguous_old_entry(self):
        first = self.root
        self.add("batch")
        (self.registry / "batch.json").rename(self.registry / "first.json")
        self.root = first / "sub"
        self.root.mkdir()
        self.add("batch")
        self.refresh()
        self.assertEqual([r["status"] for r in self.apply(self.preview())], ["expanded", "expanded"])
        q = dict(project="demo", host="pool:A", jobs="batch.txt", par=3)
        denied = self.api("queue/par", q, 409, member=True)
        self.assertIn("domain", str(denied))
        self.api("queue/ls?project=demo&host=pool:A&jobs=batch.txt", code=409, member=True)
        self.api("queue/par", dict(q, root=str(first)), member=True)
        self.assertEqual(pure.list_par((self.root / "batch.txt").read_text()), 2)

    def test_state_conflict_and_member_removal(self):
        self.add("one")
        self.add("two")
        self.add("safe")
        (self.root / "two.env").write_text((self.root / "one.env").read_text())
        self.refresh()
        rows = {r["jobs"]: r for r in self.preview()}
        self.assertEqual([rows[name]["status"] for name in ("one.txt", "two.txt", "safe.txt")],
                         ["skipped", "skipped", "ready"])
        CF.save_pool("B", hosts=["nodeB"], members=[])
        self.assertEqual(self.apply([rows["safe.txt"]])[0]["status"], "skipped")
        self.assertTrue(all(i["status"] == "skipped" for i in self.preview()))

    def local_worker(self):
        src = Path(pure.__file__).parent
        (self.home / "worker").symlink_to(src, target_is_directory=True)
        shutil.copy(src.parent / "labmon_worker.py", self.home)
        host = dict(CF.active_hosts()[0], ssh=None, python=sys.executable, regs=[])
        self.enterContext(mock.patch.object(workerctl, "via_candidates", return_value=[host]))

    def collect(self):
        raw = "".join(f"{overview.REG} pool:A/shared {p.name} 1\n{p.read_text()}\n" for p in self.registry.glob("*.json"))
        def fetch(h):
            st = fake_status(t=self.now, host=h["id"], caps=list(self.m.CAPS), info=gpu_info(h["id"], 1))
            return ("\n" + overview.SEP + "\n").join([json.dumps(st), "", "", str(int(self.now)), "", "", "",
                                                      raw if h.get("regs") is not None else "", ""]), None
        def gather(items, fn, *args):
            return {"ok": True, "since": None}, {k: fn(v) for k, v in items.items()}
        with mock.patch.object(overview, "fetch", side_effect=fetch), mock.patch.object(overview.LS, "decide", return_value="primary"), \
                mock.patch.object(overview.L, "gather", side_effect=gather):
            return overview.collect(use_ssh=True, write_html=False)

    def test_new_pool(self):
        self.local_worker()
        projects.set_compute("demo", None, "u1")
        CF.remove_pool("B")
        CF.remove_pool("C")
        for host, jobs in (("pool", "bare.txt"), ("pool:A", "named.txt")):
            q = dict(host=host, project="demo", jobs=jobs, root=str(self.root))
            res = self.api("queue/new", q, member=True)
            self.assertTrue(res["auto_expand"])
            self.assertEqual(res["entry"], "pool:A")
            self.api("queue/add", dict(q, line="work|true # vram=3"), member=True)
        regs = [json.loads(p.read_text()) for p in self.registry.glob("*.json")]
        self.assertCountEqual([r["jobs"] for r in regs], ["bare.txt", "named.txt"])
        for r in regs:
            self.assertTrue(r["auto_expand"])
            self.assertNotIn("pool_locked", r)
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("配置保存不应扫描")):
            CF.save_pool("B", hosts=["nodeB"], members=[], user_root_prefix=self.prefix, create=True)
            self.collect()
            CF.save_pool("B", hosts=["nodeB"], members=["u1"])
        self.assertFalse(joint.projections())
        snap = self.collect()
        self.assertEqual({q["jobs"]: x["host"] for x in snap["regs"] for q in x["queues"] or []},
                         {"bare.txt": "domain", "named.txt": "domain"})
        self.assertEqual(len(joint.projections()), 2)
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("无变化不查盘")):
            expand.tick(snap)

    def test_auto_expand_invalidates_on_spec_fix(self):
        self.local_worker()
        projects.set_compute("demo", None, "u1")
        CF.remove_pool("B")
        CF.remove_pool("C")
        q = dict(host="pool", project="demo", jobs="spec.txt", root=str(self.root))
        self.assertTrue(self.api("queue/new", q, member=True)["auto_expand"])
        self.api("queue/add", dict(q, line="work|true # gpu=L4 vram=2"), member=True)
        CF.save_pool("B", hosts=["nodeB"], members=["u1"], user_root_prefix=self.prefix, create=True)

        def collect_live():
            self.push()
            qs = self.a.registry()
            self.a.queue_durs(qs)
            self.a.list_state(qs)
            st_a = fake_status(t=self.now, host=self.a.host, caps=list(self.m.CAPS), info=gpu_info(self.a.host, 1), todo=self.a.todo)
            raw = "".join(f"{overview.REG} pool:A/shared {p.name} 1\n{p.read_text()}\n" for p in self.registry.glob("*.json"))
            def fetch(h):
                st = st_a if h["id"] == self.a.host else fake_status(t=self.now, host=h["id"], caps=list(self.m.CAPS), info=gpu_info(h["id"], 1))
                return ("\n" + overview.SEP + "\n").join([json.dumps(st), "", "", str(int(self.now)), "", "", "",
                                                          raw if h.get("regs") is not None else "", ""]), None
            with mock.patch.object(overview, "fetch", side_effect=fetch), mock.patch.object(overview.LS, "decide", return_value="primary"), \
                    mock.patch.object(overview.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
                return overview.collect(use_ssh=True, write_html=False)

        snap = collect_live()
        self.assertEqual([x["host"] for x in snap["regs"] if x["queues"]], ["pool:A"])
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("规格未变不查盘")):
            expand.tick(snap)
        (self.root / "spec.txt").write_text("work|true # vram=2\n", encoding="utf-8")
        snap = collect_live()
        self.assertEqual({q["jobs"]: x["host"] for x in snap["regs"] for q in x["queues"] or []}, {"spec.txt": "domain"})

    def test_handoff(self):
        self.add("batch")
        self.refresh()
        self.apply(self.preview())
        rid, = joint._index()[str(self.home)]["lists"]
        old = dict(root=str(self.root), queue="./batch.txt", project="demo", shared="A")
        new = dict(old, queue="batch.txt", joint=rid, generation=1, shared="domain")
        hosts = state.snapshot()["hosts"]
        for h, lane in zip(hosts, [old, new]):
            h["status"].update(todo=[dict(lane, jobs=["first"])], waiting=[dict(lane, name="first", pos=1)],
                               plan=dict(t=self.now, lanes=[dict(lane, jobs=[dict(name="first", t0=self.now)])]))
            h["status"]["plan_meta"] = dict(component_id="group", plan_version=h["id"], planner_host=h["id"],
                                              planner_epoch=2 if lane is old else 1, computed_at=self.now, complete=True)
        rows = plan_view.QueueRows({h["id"]: h for h in hosts})
        self.assertEqual(rows.hosts[self.a.host]["status"]["plan_meta"]["planner_host"], self.b.host)
        row, = rows.pending.values()
        self.assertEqual(row["lane"]["joint"], rid)
        self.assertEqual(len(row["waiting"]), 1)
        self.assertNotIn("A", rows.backlog)
        self.assertEqual(rows.counts({self.a.host, self.b.host}, {"A", "B"}), {"demo": [1, 1]})
        self.assertEqual(hosts[0]["status"]["todo"][0]["shared"], "A")

    def test_lost_reply(self):
        self.add("batch")
        self.refresh()
        items = self.preview()
        def lost(home, req, *, snap=None):
            reply = self.exchange(home, req, snap=snap)
            if req["op"] == "batch" and req["items"][0]["op"] == "register":
                raise TimeoutError()
            return reply
        with mock.patch.object(joint, "_exchange", side_effect=lost):
            self.assertEqual(self.apply(items)[0]["status"], "blocked")
        key, = joint._index()[str(self.home)]["registering"].values()
        with mock.patch.object(os, "replace", wraps=os.replace) as replace:
            expand.tick(state.snapshot())
            expand.tick(state.snapshot())
        self.assertEqual(sum(Path(c.args[1]) == self.snapshot for c in replace.call_args_list), 1)
        self.assertEqual(self.apply(items)[0]["status"], "expanded")
        self.assertEqual(list(joint._index()[str(self.home)]["lists"]), [key["reg"]["joint"]["id"]])

    def test_lost_publication_and_retry(self):
        self.add("batch")
        self.refresh()
        items = self.preview()
        def fail_publish(home, req, *, snap=None):
            if req["op"] == "publish":
                raise TimeoutError()
            return self.exchange(home, req, snap=snap)
        with mock.patch.object(joint, "_exchange", side_effect=fail_publish):
            for _ in range(2):
                self.assertEqual(self.apply(items)[0]["status"], "pending")
        joint.refresh(state.snapshot())
        self.assertEqual(self.apply(items)[0]["status"], "expanded")
        self.assertEqual(len(joint._index()[str(self.home)]["lists"]), 1)

    def test_interrupted_install_preserves_source(self):
        _, st = self.add("batch")
        self.refresh()
        items = self.preview()
        def interrupt(q, path, reg, old, par):
            (st / pure.JOINT_STATE).write_text(reg["joint"]["id"])
            raise OSError()
        with mock.patch.object(self.m.queue, "_joint_install", side_effect=interrupt):
            self.assertEqual(self.apply(items)[0]["status"], "blocked")
        expand.tick(state.snapshot())
        self.assertFalse((st / pure.JOINT_STATE).exists())
        self.assertTrue((self.registry / "batch.json").exists())
        self.assertEqual(self.apply(items)[0]["status"], "expanded")

    def test_cancel_offline_does_not_resume_conversion(self):
        q, st = self.running()
        pending = self.apply(self.preview(), True)
        with mock.patch.object(joint, "_exchange", side_effect=TimeoutError()):
            result = self.api("pools/expand/cancel", dict(items=pending))
        self.assertEqual(result["items"][0]["status"], "pending")
        self.assertTrue(self.m.settle(q, "first", 123, self.a.host, 1, [(".done", "0")]))
        expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.assertFalse(expand._load()["drains"])
        self.assertFalse(joint.projections())
        self.assertTrue((self.registry / "run.json").exists())

    def test_unchanged_auto_and_replaced_drain(self):
        self.add("auto", "gpu=L4 vram=2", auto_expand=True)
        q, st = self.running()
        expand.tick(state.snapshot())
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("未变不查盘")):
            expand.tick(state.snapshot())
        self.apply([i for i in self.preview() if i["status"] == "running"], True)
        self.add("run")
        self.assertTrue(self.m.settle(q, "first", 123, self.a.host, 1, [(".done", "0")]))
        expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.assertFalse(expand._load()["drains"])
        self.assertFalse(joint.projections())

    def test_scopes(self):
        self.add("batch")
        self.refresh()
        item, = self.preview()
        projects.set_compute("demo", ["pool:A"], "u1")
        self.assertEqual(self.preview()[0]["status"], "skipped")
        projects.set_compute("demo", ["pool:A", "pool:B"], "u1")
        self.assertEqual(self.apply([item])[0]["status"], "skipped")
        self.configure(other=True)
        projects.set_compute("demo", ["pool:A", "pool:C"], "u1")
        self.assertIn("跨盘", self.preview()[0]["reason"])
        projects.set_compute("demo", ["pool:A", "pool:B"], "u1")
        self.configure(suffix="/elsewhere")
        self.assertEqual(self.preview()[0]["status"], "skipped")
        self.configure()
        original = projects.compute_scope
        def borrowed(*args, **kwargs):
            return dict(original(*args, **kwargs), borrowed_hosts=["nodeD"])
        with mock.patch.object(projects, "compute_scope", side_effect=borrowed):
            self.assertIn("借用", self.preview()[0]["reason"])
        projects.set_owner("demo", "u0", "u0")
        self.assertEqual(self.apply([item])[0]["status"], "skipped")

    def test_archive_and_missing(self):
        _, st = self.running()
        self.apply(self.preview(), True)
        with mock.patch.object(projects, "archived", return_value={"demo"}):
            expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.apply(self.preview(), True)
        (self.registry / "run.json").unlink()
        self.refresh()
        expand.tick(state.snapshot())
        self.assertFalse((st / "paused").exists())
        self.assertFalse(expand._load()["drains"])

    def test_upgrade(self):
        self.add("auto", auto_expand=True)
        self.add("old")
        self.refresh()
        snap = state.snapshot()
        caps = snap["hosts"][1]["status"].pop("caps")
        with mock.patch.object(joint, "_exchange", side_effect=AssertionError("未就绪不查盘")):
            expand.tick(snap)
            snap["hosts"][1]["status"]["caps"] = [c for c in caps if c != "expand1"]
            expand.tick(snap)
        snap["hosts"][1]["status"]["caps"] = caps
        expand.tick(snap)
        self.assertTrue((self.registry / "old.json").exists())
        self.assertFalse((self.registry / "auto.json").exists())

    def dispatch(self, w):
        queues = w.registry()
        w.info = gpu_info(w.host, 1)
        pol = w.policy()
        _, reqs = w.requests(queues, False, pol=pol)
        w.queue_durs(queues)
        requests = [w.prep(r, self.hosts.now(), {}) for r in reqs]
        self.m.admit(requests, set(), pol, {"demo": 1, "other": 10}, self.hosts.now(), lambda r: w.place(r, w.snapshot({})))
        return [j["name"] for j in w.running.values()]

    def complete(self, w):
        job, = w.running.values()
        q = next(q for q in w.registry() if q["project"] == job["project"])
        self.m.list_jobs(q)
        self.assertEqual(wait_job_done(w, q, job["name"]), "0")
        self.hosts.advance(5)
        w.finish(job["key"])
        return json.loads(Path(w.p.usage).read_text().splitlines()[-1])

    def test_admin_priority_and_load_balance(self):
        self.local_worker()
        projects.put_config("other", 'id = "other"\n', owner="u0")
        CF.save_pool("B", hosts=["nodeB"], members=["u1"], admin_priority=True)
        q = dict(host="pool", project="demo", jobs="batch.txt", root=str(self.root))
        res = self.api("queue/new", dict(q, par=2), member=True)
        self.assertEqual(res["pools"], ["A", "B"])
        lines = [f"row{i}|true # vram=2 excl=gpu" for i in range(5)]
        self.api("queue/add", dict(q, host=res["entry"], lines=lines), member=True)
        self.push()
        self.assertEqual(self.dispatch(self.a), ["row0"])
        root = self.tmp / "u0/projects/other"
        root.mkdir(parents=True)
        other = dict(host="pool:B", project="other", jobs="admin.txt", root=str(root))
        admin = self.api("queue/new", other)
        self.assertEqual(admin["entry"], "domain")
        self.api("queue/add", dict(other, host=admin["entry"], line="urgent|true # vram=2 excl=gpu"))
        self.push()
        self.assertEqual(self.a.policy().get("owner_projects", []), [])
        self.assertEqual(self.b.policy()["owner_projects"], ["other"])
        self.assertEqual(self.dispatch(self.b), ["urgent"])
        self.assertEqual(self.dispatch(self.a), ["row0"])
        records = [self.complete(self.a)]
        for i in (1, 2):
            self.assertEqual(self.dispatch(self.a), [f"row{i}"])
            self.assertEqual(self.dispatch(self.b), ["urgent"])
            records.append(self.complete(self.a))
        self.assertEqual(self.complete(self.b)["pool"], "B")
        self.assertEqual(self.dispatch(self.b), ["row3"])
        self.assertEqual(self.dispatch(self.a), ["row4"])
        batch, = [q for q in self.a.registry() if q["key"] == res["joint"]]
        self.assertEqual(len(self.m.read_current(batch["state"])), 2)
        records.extend([self.complete(self.b), self.complete(self.a)])
        self.assertEqual([r["pool"] for r in records], list("AAABA"))
        self.assertEqual({r["joint"] for r in records}, {res["joint"]})
        self.assertEqual([r["attempt"] for r in records], [1] * 5)
        self.assertFalse(self.m.read_current(batch["state"]))
        self.b.hist = records[:3]
        self.assertEqual(self.b.hist_share(self.hosts.now(), 3600, (), "B"), ({}, {}))
        self.assertGreater(self.b.hist_share(self.hosts.now(), 3600, (), "A")[0]["demo"], 0)
