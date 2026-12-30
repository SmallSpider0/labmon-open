"""联合清单底座。临时共享盘上运行真实登记程序，代办连接只在本机执行。"""
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

from labmon import config as CF, disk as DK, joint as JT, lease as LS, overview as OV, pool as PO
from labmon import projects as PJ, queuectl as QC, state as ST, users as U, util, workerctl as W
from labmon.worker import common as WC, ops as WO, pure as WP, queue as WQ
from tests.fixtures import add_account, fake_status, isolated, make_token, memory_request
from tests.sizes import LargeTest, SmallTest


class JointBase:
    @staticmethod
    def local_op(op, spec, **kw):
        result = WO.run_op(op, spec)
        if not result.get("ok"):
            raise QC.LK.LinkError(result["code"], result["error"])
        return result

    def setUp(self):
        self.tmp = isolated(self).resolve()
        ST.save_json(ST.state_root() / "server.json", {"id": "test-instance", "primary": True})
        self.home = self.tmp / "disk"
        self.home.mkdir()
        self.root = self.tmp / "u1/projects/demo"
        self.root.mkdir(parents=True)
        self.prefix = str(self.tmp / "{user}")
        add_account("u0", "admin")
        add_account("u1", "user")
        self.configure()
        PJ.put_config("demo", 'id = "demo"\n', owner="u1")
        PJ.set_compute("demo", ["pool:A", "pool:B", "pool:C"], "u1")

    def configure(self, other=False, suffix="", nodes="ABCD"):
        rows = []
        for p in nodes:
            disk = self.tmp / "other" if other and p in "CD" else self.home
            rows.append(f'[[hosts]]\nid="node{p}"\nssh="node{p}.invalid"\nshare_host=true\n'
                        f'data_root="{self.tmp}"\nworker_home="{disk}"\npython="{sys.executable}"\n')
            members = '["u1"]' if other or p != "D" else "[]"
            prefix = self.prefix + (suffix if p == "B" else "")
            rows.append(f'[pools.{p}]\nhosts=["node{p}"]\nmembers={members}\n')
            if prefix:
                rows.append(f'user_root_prefix="{prefix}"\n')
        CF.hosts_file().write_text("".join(rows))


class JointScopeTest(JointBase, SmallTest):
    def test_pool_only_and_no_legacy_expansion(self):
        self.assertFalse(PJ.compute_scope("demo")["static_hosts"])
        self.assertEqual(PO.domain_home("demo", new=True, joint="auto"), str(self.home))
        self.assertEqual(PO.joint_eligibility("demo", ["B", "A"])["hosts"], {"nodeA": "A", "nodeB": "B"})
        self.assertIsNotNone(PJ.check_compute_target("demo", WP.DOMAIN))
        self.assertIsNone(PJ.check_compute_target("demo", WP.DOMAIN, joint=["A", "B"]))

    def test_owner_scope_and_locked_recheck(self):
        admin = U.Ident("u0", "admin", frozenset(), "scope", "")
        member = U.Ident("u1", "user", frozenset(), "scope", "")
        PJ.set_compute("demo", None, "u1")
        self.assertEqual(PJ.compute_view("demo", who=admin)["pool_groups"], [list("ABC")])
        with self.assertRaises(U.Denied):
            PO.submission_target("demo", "pool:D", None, admin, {})
        PJ.set_compute("demo", ["pool:A"], "u1")
        selected = PO.submission_target("demo", "pool", None, member, {})
        named = PO.submission_target("demo", "pool:A", None, member, {})
        self.assertEqual(selected.entry, named.entry)
        self.assertTrue(selected.auto_expand)
        self.assertTrue(named.auto_expand)
        PJ.set_compute("demo", ["pool:A", "pool:B"], "u1")
        with CF.HOSTS_LOCK, PJ._reg_locked():
            with self.assertRaisesRegex(CF.ConfigError, "已变化"):
                named.verify("demo", member)
            with self.assertRaisesRegex(CF.ConfigError, "已变化"):
                selected.verify("demo", member)
        PJ.put_config("free", 'id = "free"\n')
        PJ.set_compute("free", ["pool:A"], "u0")
        self.assertEqual(PO.submission_target("free", "pool", None, admin, {}).entry, "pool:A")

    def test_cross_disk_and_invalid(self):
        self.configure(other=True)
        for pools in ("auto", ["A", "C"]):
            with self.assertRaisesRegex(CF.ConfigError, "同盘"):
                PO.domain_home("demo", new=True, joint=pools)
        self.assertEqual(PO.domain_home("demo", new=True, joint=["A", "B"]), str(self.home))
        for pools in ([], ["A"], ["A", "A"], ["A", "D"], ["A", "1"], ["A", "domain"], ["A", "X"], ["A", None]):
            self.assertTrue(PJ.check_compute_target("demo", WP.DOMAIN, joint=pools), pools)

    def test_fence_intersection(self):
        for suffix, n in (("", 1), ("/projects", 2)):
            self.configure(suffix=suffix)
            e = PO.joint_eligibility("demo", ["A", "B"])
            self.assertEqual(len(QC.joint_fences(e, str(self.root), "jobs.txt")), n)
        with self.assertRaises(QC.QueueError):
            QC.joint_fences(e, str(self.root), "jobs.txt", env_from=str(self.tmp / "u1/old.env"))
        e["configs"][1]["user_root_prefix"] = str(self.tmp / "other/{user}")
        with self.assertRaisesRegex(QC.QueueError, "共同"):
            QC.joint_fences(e, str(self.root), "jobs.txt")


class JointCommitTest(JointBase, LargeTest):
    CI_SPLIT_BY_METHOD = True

    def setUp(self):
        super().setUp()
        (self.home / "worker").symlink_to(Path(WQ.__file__).parent, target_is_directory=True)
        ST.save_json(self.home / LS.FILE, {"holder": LS.ident(), "renew": int(util.now()), "ttl": LS.TTL})
        self.directory = Path(WP.joint_dir(str(self.home)))
        self.snap = {"hosts": [], "regs": []}
        t = util.now()
        for h in CF.active_hosts():
            status = {"t": t, "host": h["id"], "caps": list(WC.CAPS)}
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(status), "", "", str(int(t)), "", "", "", "", ""])
            self.snap["hosts"].append(OV._host_entry(h, raw, None, False, None, ST.state_dir(), t))
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        # 保留真实候选和各机命令，只把传输落到隔离目录。
        ssh = W.ssh
        self.enterContext(mock.patch.object(W, "ssh", new=lambda h, *a, **kw: ssh(dict(h, ssh=None), *a, **kw)))
        for name in ("general", "large"):
            (self.root / f"{name}.txt").write_text("")
            (self.root / f"{name}.env").write_text(QC.build_env_text(f"{name}.txt")[0])

    def register(self, pools="auto", jobs="general.txt"):
        return JT.register("demo", str(self.root), jobs, pools)

    def auth(self):
        return ST.load_json_strict(self.directory / "authority", {})

    def sched(self, snap=None):
        _, put = OV._to_worker([], util.now(), {}, snap or ST.snapshot())
        return {h["id"]: put(h)["sched.json"] for h in CF.active_hosts()}

    def test_refresh_uses_current_online_reader_and_keeps_plan(self):
        from labmon import collect
        self.configure(nodes="BA")
        hosts, lane = self.projections(1)
        rid = lane["joint"]
        t = util.now()
        # 上轮只见 B 在线，本轮 B 采集失败，A 接手。
        ST.save_json(ST.state_dir() / "snapshot.json", dict(hosts=[dict(hosts[1], worker_up=True)]))
        b, a = CF.active_hosts()
        down = OV._host_entry(b, None, "kex_exchange_identification: closed", False, hosts[1], ST.state_dir(), t)
        raw = fake_status(**hosts[0]["status"])
        live = OV._host_entry(a, dict(status=raw), None, False, None, ST.state_dir(), t)
        OV._annotate(live, a, [], {}, {}, t)
        self.assertTrue(live["worker_up"])
        snap = dict(hosts=[down, live], regs=self.snap["regs"])
        with mock.patch.object(W, "ssh", wraps=W.ssh) as run:
            JT.refresh(snap)
        self.assertEqual([c.args[0]["id"] for c in run.call_args_list], ["nodeA"])
        disk = JT._index()[str(self.home)]
        self.assertGreater(disk["until"], t)
        self.assertEqual(disk["generation"], self.auth()["generation"])
        view = JT.views()[rid]
        self.assertEqual((view["joint_state"], view["pools"]), ("reduced", ["A"]))
        self.assertEqual(list(JT.projections()), [(CF.home_key(a), "nodeA")])
        cfg = dict(id="demo", hosts=[CF._norm_host(h) for h in (b, a)], queues=[], hide_done_hours=24)
        q, = collect.lanes_cfg(cfg, snap, ST.state_dir(), t, save=False)["queues"]
        self.assertEqual(q["read_via"], "nodeA")
        for row in [*raw["shared_lists"], *raw["todo"], *raw["plan"]["lanes"]]:
            if row.get("joint") == rid:
                row["generation"] = disk["generation"]
        shared = collect._shared_view(q, {e["id"]: e for e in snap["hosts"]}, t, project=cfg["id"])
        self.assertEqual(shared["consumers"], ["nodeA"])
        self.assertIn("row0", shared["plans"])

    def test_busy_drops_only_new_intent(self):
        home = str(self.home)
        with mock.patch.object(W, "ssh", side_effect=JT.L.SshBusyError()) as run:
            with self.assertRaisesRegex(CF.ConfigError, "请求未发出"):
                self.register()
            self.assertEqual(run.call_args.kwargs["purpose"], "core")
            run.assert_called_once()
            self.assertFalse(JT._index()[home]["registering"])
        with mock.patch.object(W, "ssh", side_effect=subprocess.TimeoutExpired("register", 1)):
            with self.assertRaisesRegex(CF.ConfigError, "登记结果待确认"):
                self.register()
        pending = JT._index()[home]["registering"]
        self.assertTrue(pending)
        with mock.patch.object(W, "ssh", side_effect=JT.L.SshBusyError()):
            with self.assertRaisesRegex(CF.ConfigError, "请求未发出"):
                self.register()
        self.assertEqual(JT._index()[home]["registering"], pending)

    def test_publish_transport_fallback(self):
        self.configure(nodes="BA")
        rid = self.register("A,B")["joint"]["id"]
        ssh = W.ssh
        for failure in (255, subprocess.TimeoutExpired("publish", 1), ConnectionResetError()):
            index = JT._index()
            index[str(self.home)]["until"] = 0
            JT._save(index)
            tried = []

            def send(h, *args, **kw):
                tried.append(h["id"])
                if h["id"] == "nodeB":
                    if failure == 255:
                        return 255, "connection lost"
                    raise failure
                return ssh(h, *args, **kw)

            with self.subTest(failure=failure), mock.patch.object(W, "ssh", new=send):
                JT.refresh(self.snap)
                self.assertEqual(tried, ["nodeB", "nodeA"])
                self.assertGreater(JT._index()[str(self.home)]["until"], util.now())
                self.assertEqual(JT.views()[rid]["joint_state"], "active")

    def test_publish_lost_after_write_recovers_same_generation(self):
        self.configure(nodes="BA")
        rid = self.register("A,B")["joint"]["id"]
        prior = self.auth()
        self.snap["hosts"][1]["status"] = None
        ssh = W.ssh
        replies = []

        def send(h, *args, **kw):
            rc, out = ssh(h, *args, **kw)
            self.assertEqual(rc, 0)
            replies.append((h["id"], json.loads(out)))
            if len(replies) == 1:
                raise subprocess.TimeoutExpired("publish", 1)
            return rc, out

        with mock.patch.object(W, "ssh", new=send):
            JT.refresh(self.snap)
        self.assertEqual([h for h, _ in replies[:2]], ["nodeB", "nodeA"])
        self.assertTrue(replies[1][1]["conflict"])
        disk = JT._index()[str(self.home)]
        self.assertEqual(disk["generation"], prior["generation"] + 1)
        self.assertEqual(disk["revision"], replies[0][1]["revision"])
        self.assertEqual(self.auth()["revision"], disk["revision"])
        self.assertEqual(JT.views()[rid]["pools"], ["A"])

    def test_exchange_stops_on_remote_error(self):
        for rc, out, error in [(3, "", CF.ConfigError), (1, "", CF.ConfigError),
                               (0, '{"refused":"busy"}', JT._Rejected), (0, "{", json.JSONDecodeError),
                               (0, "[]", CF.ConfigError), (0, "{}", CF.ConfigError),
                               (255, '{"refused":"busy"}', CF.ConfigError)]:
            with self.subTest(rc=rc, out=out), mock.patch.object(W, "ssh", return_value=(rc, out)) as run:
                with self.assertRaises(error):
                    JT._exchange(str(self.home), {"op": "publish"})
                run.assert_called_once()
        with mock.patch.object(W, "ssh", side_effect=FileNotFoundError()) as run, self.assertRaises(FileNotFoundError):
            JT._exchange(str(self.home), {"op": "publish"})
        run.assert_called_once()

    def test_preview_batch_retries_timeout_but_not_refusal(self):
        req = dict(op="batch", items=[dict(op="preview")])
        reply = dict(items=[dict(refused="busy")])
        with mock.patch.object(W, "ssh", side_effect=[subprocess.TimeoutExpired("preview", 1), (0, json.dumps(reply))]) as run:
            self.assertEqual(JT._exchange(str(self.home), req), reply)
            self.assertEqual(run.call_count, 2)

    def test_uncertain_writes_are_not_replayed(self):
        for op in ("deny", "register", "remove", "batch"):
            req = dict(op=op, items=[dict(op="preview"), dict(op="register")])
            for failure in (subprocess.TimeoutExpired(op, 1), (255, "connection lost")):
                with self.subTest(op=op, failure=failure), mock.patch.object(W, "ssh", side_effect=[failure]) as run:
                    with self.assertRaises((CF.ConfigError, subprocess.TimeoutExpired)):
                        JT._exchange(str(self.home), req)
                    run.assert_called_once()

    def test_registration_retries_handshake_only(self):
        self.configure(nodes="BA")
        ssh = W.ssh
        tried = []

        def send(h, cmd, stdin, **kw):
            tried.append((json.loads(stdin)["op"], h["id"]))
            if h["id"] == "nodeB":
                return 255, "kex_exchange_identification: Connection closed by remote host"
            return ssh(h, cmd, stdin, **kw)

        with mock.patch.object(W, "ssh", new=send):
            self.register("A,B")
        self.assertEqual(tried, [(op, h) for op in ("register", "publish") for h in ("nodeB", "nodeA")])

    def maintenance_setup(self, *, local_module=False):
        self.token = make_token("u0")
        self.configure(suffix="/projects")
        reg = self.register("A,B")
        (self.root / "general.txt").write_text("task | true # vram=1\n")
        state = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        self.mark = state / "task.failed"
        self.mark.touch()
        self.target = dict(project="demo", action="retry", host="domain", root=str(self.root), jobs="general.txt", job="task")
        if not local_module:
            self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        return reg["joint"]["id"]

    def test_maintenance_active_and_reduced(self):
        rid = self.maintenance_setup()
        for n, expected in enumerate((["A", "B"], ["A"])):
            if n:
                self.mark.touch()
                CF.save_pool("B", hosts=["nodeB"], members=[])
            before = JT.index_file().read_bytes(), self.auth()
            item = JT._index()[str(self.home)]["lists"][rid]
            fences = [Path(f).relative_to(self.tmp) for f in item["fences"]]
            self.assertCountEqual(fences, [Path("u1"), Path("u1/projects")] if n == 0 else [Path("u1")])
            preview = self.request("maintenance/preview", self.target)
            self.assertEqual(preview["joint_state"], "reduced" if n else "active")
            self.assertEqual(preview["active_pools"], expected)
            self.assertEqual(preview["joint_hint"], "当前仅在剩余有效池运行" if n else "")
            body = dict(preview_id=preview["preview_id"], operation_id=f"operation-{n}", reason="故障已排除", confirmed=True)
            result = self.request("maintenance/retry", body)
            self.assertEqual((result["actor"], result["owner"]), ("u0", "u1"))
            self.assertFalse(self.mark.exists())
            self.assertEqual((JT.index_file().read_bytes(), self.auth()), before)
            self.assertEqual(PJ.owner("demo"), "u1")

    def test_maintenance_kill_actual_host(self):
        rid = self.maintenance_setup(local_module=True)
        self.mark.unlink()
        self.target.update(action="kill", requeue=True)
        generation = self.auth()["generation"]
        for n, pool in enumerate(("B", "A")):
            host = "node" + pool
            snap = ST.snapshot()
            job = dict(kind="queue", project="demo", name="task", pid=1234, t0=util.now(), root=str(self.root),
                       queue="general.txt", shared="domain", joint=rid, generation=generation, pool=pool, attempt=n+1)
            for entry in snap["hosts"]:
                entry.update(worker_up=True, error=None)
                entry["status"]["running"] = [job] if entry["id"] == host else []
            ST.save_json(ST.state_dir() / "snapshot.json", snap)
            local = self.home / "hosts" / host
            ST.save_json(local / "status.json", fake_status(host=host, running=[job]))
            current = self.mark.parent / "current"
            current.write_text(WQ.cur_line("task", 1234, job["t0"], host, n+1) + f" {pool} {generation}\n")
            preview = self.request("maintenance/preview", self.target)
            self.assertEqual(preview["joint_state"], "reduced" if n else "active")
            self.assertEqual(preview["actual_host"], host)
            body = dict(preview_id=preview["preview_id"], operation_id=f"operation-{n}", reason="主机需要维护", confirmed=True)
            if not n:
                CF.save_pool("B", hosts=["nodeB"], members=[])
                self.request("maintenance/kill", body, 409)
                self.request("maintenance/preview", self.target, 409)
                self.assertFalse((local / "kills.json").exists())
            else:
                reply = self.request("maintenance/kill", body)
                self.assertEqual(reply["after"], "kill_requested")
                req, = json.loads((local / "kills.json").read_text())
                self.assertEqual((req["joint"], req["generation"]), (rid, generation))
                self.assertTrue(req["requeue"])
        CF.save_pool("A", hosts=["nodeA"], members=[])
        self.request("maintenance/preview", self.target, 409)

    def test_maintenance_invalid_grant(self):
        rid = self.maintenance_setup()
        initial = JT._index()
        for change in (dict(pending=True), dict(until=0), dict(grants={}), dict(holder="other")):
            JT._save({str(self.home): dict(initial[str(self.home)], **change)})
            self.request("maintenance/preview", self.target, 409)
        JT._save(initial)
        d = JT._index()
        d[str(self.home)]["lists"][rid]["next_owner"] = ["u1", U.current_uid("u1")]
        JT._save(d)
        self.request("maintenance/preview", self.target, 409)
        JT._save(initial)
        with U._edit() as data:
            data["users"]["u1"]["uid"] = "different"
        self.request("maintenance/preview", self.target, 409)
        self.assertTrue(self.mark.exists())

    def test_maintenance_remote_authority_and_paths(self):
        self.maintenance_setup()
        preview = self.request("maintenance/preview", self.target)
        body = dict(preview_id=preview["preview_id"], operation_id="operation-1", reason="故障已排除", confirmed=True)
        auth = self.auth()
        ST.save_json(self.directory / "authority", dict(auth, generation=auth["generation"] + 1))
        self.request("maintenance/retry", body, 409)
        ST.save_json(self.directory / "authority", auth)
        (self.mark.parent / "current").write_text("task 0 - - nodeA a1 t0 A 1 pending\n")
        self.request("maintenance/preview", self.target, 409)
        (self.mark.parent / "current").unlink()
        (self.mark.parent / WP.JOINT_STATE).write_text("different")
        self.request("maintenance/preview", self.target, 409)
        self.assertTrue(self.mark.exists())

    def test_maintenance_no_admin_substitution_or_alias(self):
        self.maintenance_setup()
        saved = CF.hosts_file().read_text()
        CF.hosts_file().write_text(saved.replace("{user}", "u0"))
        self.request("maintenance/preview", self.target, 403)
        CF.hosts_file().write_text(saved)
        snap = ST.snapshot().copy()
        reg = dict(project="demo", root=str(self.root), jobs="general.txt", shared="A")
        snap["regs"] = [dict(host="pool:A", home=str(self.home), queues=[reg])]
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        self.request("maintenance/preview", self.target, 409)
        self.assertTrue(self.mark.exists())

    def test_maintenance_concurrent_retries(self):
        from concurrent.futures import ThreadPoolExecutor
        from labmon import maintenance as ma
        self.maintenance_setup()
        admins = [U.check({"Authorization": "Bearer " + make_token(n)}, "admin") for n in ("u0", "u3")]
        bodies = [dict(preview_id=ma.preview(w, self.target)["preview_id"], operation_id=f"operation-{i}",
                       reason="故障已排除", confirmed=True) for i, w in enumerate(admins)]
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(ma.execute, w, b, lambda pid: None, action="retry") for w, b in zip(admins, bodies)]
        self.assertEqual(sorted(f.result()[0] for f in results), [200, 409])
        self.assertFalse(self.mark.exists())

    def test_register_lost_receipt(self):
        exchange = JT._exchange
        def lose(home, req):
            exchange(home, req)
            raise subprocess.TimeoutExpired("register", 1)
        with mock.patch.object(JT, "_exchange", side_effect=lose), self.assertRaisesRegex(CF.ConfigError, "待确认"):
            self.register()
        pending, = JT._index()[str(self.home)]["registering"].values()
        self.assertFalse(JT.projections())
        reg = self.register()
        self.assertEqual(reg, pending["reg"])
        item = JT._index()[str(self.home)]["lists"][reg["joint"]["id"]]
        self.assertEqual(item["state"], WO.joint_dirs(str(self.root), "general.txt", [])[0])
        self.assertEqual(len(list(self.directory.glob("*.json"))), 1)
        self.assertFalse(JT._index()[str(self.home)]["registering"])
        self.assertIn(reg["joint"]["id"], self.auth()["grants"])

    def test_transfer_empty_then_recover(self):
        self.prefix = ""
        self.configure()
        add_account("u2", "user")
        reg = self.register()
        row = dict(reg, home=str(self.home))
        PJ.set_owner("demo", "u2", "u0")
        JT.refresh(self.snap)
        with self.assertRaises(QC.QueueError):
            JT.read_fences(row)
        self.assertFalse(self.auth()["grants"])
        CF.save_pool("A", hosts=["nodeA"], members=["u2"])
        JT.refresh(self.snap)
        self.assertEqual(JT.read_fences(row), [])
        self.assertEqual(self.auth()["grants"][reg["joint"]["id"]]["hosts"], {"nodeA": "A"})

    def request(self, path, body=None, code=200):
        from types import SimpleNamespace
        from threading import Event
        board = SimpleNamespace(projects={}, min_client_commit=None, secure=False, shutdown_ev=Event(), ephemeral_urls=[])
        status, _, data = memory_request("/api/" + path, self.token, body=body, board=board)
        self.assertEqual(status, code, data[:300])
        return json.loads(data)

    def test_single_registration_and_refresh(self):
        self.token = make_token("u1", "user", ("read", "project"))
        PJ.set_compute("demo", ["pool:A"], "u1")
        self.assertEqual(PJ.compute_view("demo")["pool_auto"], "single")
        with self.assertRaises(U.Denied):
            PO.submission_target("demo", "pool", None, None, self.snap)
        shutil.copy(Path(WQ.__file__).parents[1] / "labmon_worker.py", self.home)
        host = dict(CF.active_hosts()[0], ssh=None, python=sys.executable, regs=[])
        self.enterContext(mock.patch.object(W, "via_candidates", return_value=[host]))
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        args = dict(project="demo", host="pool", args=[str(self.root), "batch.txt"])
        res = self.request("queue/new", dict(project="demo", host="pool", jobs="batch.txt", root=str(self.root)))
        self.assertEqual((res["entry"], res["auto_expand"]), ("pool:A", True))
        self.assertTrue(ST.snapshot()["regs"][0]["queues"][0]["auto_expand"])
        stale = dict(ST.snapshot()["regs"][0], stale=True)
        stale["queues"] = [dict(stale["queues"][0])]
        stale["queues"][0].pop("auto_expand")
        self.assertTrue(QC.merge_recent_regs([stale])[0]["queues"][0]["auto_expand"])
        def refresh():
            text = subprocess.check_output(["bash", "-c", OV._reg_cmd(host)], text=True)
            raw = (OV.SEP + "\n").join([""] * 7 + [text])
            regs = OV._regs([], {host["id"]: host}, {host["id"]: (raw, None)}, {}, util.now())
            return next(r for r in QC.merge_recent_regs(regs) if r["host"] == "pool:A")["queues"][0]
        self.assertTrue(refresh()["auto_expand"])
        self.assertTrue(self.request("worker/add", args)["auto_expand"])
        named = self.request("worker/add", dict(args, host="pool:A"))
        self.assertTrue(named["auto_expand"])
        self.assertTrue(ST.snapshot()["regs"][0]["queues"][0]["auto_expand"])
        self.assertTrue(refresh()["auto_expand"])
        self.assertEqual(self.request("worker/add", args)["rc"], 0)
        PJ.set_compute("demo", ["pool:A", "pool:B"], "u1")
        for host_id in ("pool", "pool:A"):
            self.assertNotEqual(self.request("worker/add", dict(args, host=host_id))["rc"], 0)
        self.assertTrue(refresh()["auto_expand"])
        self.assertFalse(JT.projections())

    def test_auto_joint_http_and_named_default(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.assertFalse(PJ.compute_scope("demo")["static_hosts"])
        self.assertEqual(PJ.compute_view("demo")["pool_auto"], "joint")
        q = dict(project="demo", host="pool", jobs="batch.txt")
        res = self.request("queue/new", q)
        self.assertEqual((res["host"], res["entry"], res["pools"]), ("domain", "domain", list("ABC")))
        self.assertIn("domain", res["out"])
        self.assertNotIn("auto_expand", res)
        self.request("queue/new", dict(q, pools="auto"), 400)
        self.request("queue/new", dict(q, host="pool:A", auto_expand=True), 400)
        self.request("worker/add", dict(project="demo", host="pool:A", args=[str(self.root), "general.txt"], auto_expand=True), 400)
        self.request("worker/add", dict(project="demo", host="pool", args=[str(self.root), "general.txt"], pools="auto"), 400)
        CF.hosts_file().write_text(CF.hosts_file().read_text().replace("[pools.C]", "[pools.pool]"))
        PJ.set_compute("demo", None, "u1")
        self.assertEqual(CF.resolve_pool("pool")["id"], "pool")
        args = dict(project="demo", host="pool:pool", args=[str(self.root), "general.txt"])
        reg = self.request("worker/add", args)
        self.assertEqual((reg["entry"], reg["pools"]), ("domain", ["A", "B", "pool"]))
        self.assertIn("domain", reg["out"])

    def test_named_pool_selects_all_eligible_pools_on_its_disk(self):
        self.token = make_token("u1", "user", ("read", "project"))
        q = dict(project="demo", host="pool:B", jobs="all.txt", root=str(self.root))
        res = self.request("queue/new", q)
        self.assertEqual((res["entry"], res["pools"]), ("domain", list("ABC")))
        self.assertNotIn("auto_expand", res)
        self.configure(other=True)
        res = self.request("queue/new", dict(q, jobs="same.txt"))
        self.assertEqual((res["host"], res["pools"]), ("domain", ["A", "B"]))
        args = dict(project="demo", host="pool:A", args=[str(self.root), "general.txt"])
        added = self.request("worker/add", args)
        self.assertEqual((added["rc"], added["entry"], added["pools"]), (0, "domain", ["A", "B"]))
        member = U.Ident("u1", "user", frozenset(), "scope", "")
        single = PO.submission_target("demo", "pool:C", None, member, self.snap)
        self.assertEqual((single.entry, single.auto_expand), ("pool:C", True))
        with CF.HOSTS_LOCK, PJ._reg_locked():
            single.verify("demo", member)
        PJ.set_compute("demo", ["pool:A", "pool:B", "pool:C", "pool:D"], "u1")
        with CF.HOSTS_LOCK, PJ._reg_locked(), self.assertRaisesRegex(CF.ConfigError, "已变化"):
            single.verify("demo", member)

    def test_auto_disks_before_caps_and_no_enumeration(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.configure(other=True)
        self.snap["hosts"][2]["status"]["caps"] = []
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        view = PJ.compute_view("demo")
        self.assertEqual(view["joint_groups"], [["A", "B"]])
        self.assertEqual(view["pool_auto"], "choose")
        self.assertEqual(self.request("hosts?project=demo")["compute_scope"]["pool_groups"], [["A", "B"], ["C"]])
        visible = U._clean_proj_compute({"compute": view}, my_pools={"B", "C"})["compute"]
        self.assertEqual((visible["pool_groups"], visible["joint_groups"], visible["pool_auto"]), ([["B"], ["C"]], [], "choose"))
        q = dict(project="demo", host="pool", jobs="batch.txt")
        args = dict(project="demo", host="pool", args=[str(self.root), "general.txt"])
        for path, data in (("queue/new", q), ("worker/add", args)):
            self.assertIn("同盘", self.request(path, data, 409)["error"])
        self.configure()
        self.assertEqual(PJ.compute_view("demo")["pool_auto"], "upgrade")
        for host in ("pool", "pool:A"):
            self.assertIn("升级", self.request("queue/new", dict(q, host=host), 409)["error"])
        PJ.set_compute("demo", [], "u1")
        self.assertEqual(PJ.compute_view("demo")["pool_auto"], "none")
        for path, data in (("queue/new", q), ("worker/add", args)):
            for host in ("pool", "pool:D", "pool:missing"):
                err = self.request(path, dict(data, host=host), 403)["error"]
                self.assertNotIn("pool:", err)
        self.assertFalse(self.directory.exists())

    def legacy_snapshot(self, snap):
        """模拟冷备里尚未采到登记的快照，验证只凭联合索引仍可操作。"""
        ST.overview_snapshot_path().with_name("snapshot.owner.json").unlink(missing_ok=True)
        ST.save_json(ST.overview_snapshot_path(), snap)

    def test_pool_only_http(self):
        self.assertFalse(PJ.compute_scope("demo")["static_hosts"])
        self._http_lifecycle("A,B")

    def test_pool_only_before_collection(self):
        PJ.set_compute("demo", ["pool:A", "pool:B"], "u1")
        CF.save_pool("C", hosts=["nodeC"], members=[])
        self.assertFalse(PO.domain_hosts("demo"))
        self.token = make_token("u1", "user", ("read", "project"))
        q = dict(project="demo", host="domain", jobs="batch.txt")
        args = dict(host="domain", project="demo", args=[str(self.root), q["jobs"]])
        path = "queue/ls?project=demo&host=domain&jobs=batch.txt"
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        for h in self.snap["hosts"]:
            h.update(worker_up=True, error=None)
            h["status"].update(info=dict(gpus=[dict(i=0, total=48000)]))
        res = self.request("queue/new", dict(q, pools="auto"))
        self.assertEqual(res["pools"], ["A", "B"])
        self.legacy_snapshot(self.snap)
        self.assertEqual(ST.snapshot()["regs"], [])
        self.request("queue/add", dict(q, line="run | true # vram=4"))
        queue, = self.request(path)["queues"]
        self.assertEqual((queue["root"], queue["jobs"], queue["joint"]), (str(self.root), q["jobs"], res["joint"]))
        self.assertEqual([r["name"] for r in queue["rows"]], ["run"])
        fit = self.request("worker/fit", dict(args, list=True))
        self.assertEqual(fit["rows"][0]["fit"], {"A": "ok", "B": "ok"})
        self.request("queue/par", dict(q, par=3))
        self.assertEqual(self.request(path)["queues"][0]["par"], 3)
        self.request("worker/rm", dict(args, project="other"), 403)
        with mock.patch.object(self, "token", make_token("u2", "user", ("read", "project"))):
            self.request(path, code=403)
            self.request("worker/rm", args, 403)
        self.assertEqual(ST.snapshot()["regs"], [])
        self.assertEqual(self.request("worker/rm", args)["rc"], 0)
        self.assertFalse(JT._index()[str(self.home)]["lists"])
        self.assertFalse(self.auth()["grants"])
        self.assertFalse(list(self.directory.glob("*.json")))

    def test_worker_add_before_collection(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        root, jobs = str(self.root), "general.txt"
        (self.root / jobs).write_text("one | true\ntwo | true\n")
        args = dict(host="domain", args=[root, jobs])
        self.assertEqual(self.request("worker/add", dict(args, project="demo", pools="auto"))["rc"], 0)
        self.legacy_snapshot(self.snap)
        with mock.patch.object(JT, "_exchange", side_effect=subprocess.TimeoutExpired("register", 1)):
            with self.assertRaisesRegex(CF.ConfigError, "待确认"):
                self.register(jobs="large.txt")
        self.assertFalse(PO.domain_reg_homes("demo", self.snap, root, "large.txt"))
        self.assertFalse(PO.domain_reg_homes("demo", self.snap, root + "/other", jobs))
        self.assertFalse(PO.domain_reg_homes("other", self.snap, root, jobs))
        self.assertEqual(PO.domain_home("demo", snap=self.snap), str(self.home))
        with self.assertRaisesRegex(CF.ConfigError, "待确认"):
            list(JT.project_regs("demo"))
        self.request("queue/move", dict(project="demo", from_host="domain", to_host="domain",
                                        from_jobs=jobs, to_jobs=jobs, names=["two"], before="one"))
        queue, = self.request("queue/ls?project=demo")["queues"]
        self.assertEqual([r["name"] for r in queue["rows"]], ["two", "one"])
        self.assertEqual(self.request("worker/rm", args)["rc"], 0)
        self.assertFalse(PO.domain_reg_homes("demo", self.snap))

    def test_user_http(self):
        self._with_personal_host()
        self._http_lifecycle("auto")

    def _with_personal_host(self):
        with CF.hosts_file().open("a") as f:
            f.write(f'[[hosts]]\nid="own"\nssh="own.invalid"\nusers=["u1"]\n'
                    f'data_root="{self.tmp}"\nworker_home="{self.home}"\n')
        PJ.set_compute("demo", ["own", "pool:A", "pool:B"], "u1")
        self.assertTrue(PJ.compute_scope("demo")["static_hosts"])

    def test_ordinary_domain_fit(self):
        from labmon import api
        self._with_personal_host()
        (self.root / "general.txt").write_text("train | true # gpus=1 vram=60\n")
        QC.record_reg(None, host="domain", home=str(self.home), project="demo", root=str(self.root),
                      jobs="general.txt", is_pool=True, pool_id="domain")
        snap = ST.snapshot()
        snap["hosts"].append(dict(id="own", worker_up=True, status=dict(info=dict(gpus=[dict(i=0, total=48000)]))))
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        who = U.Ident("u1", "user", frozenset({"read", "project"}), "session", "", lang="en")
        with mock.patch.object(QC.LK.SSHLink, "op", side_effect=lambda op, spec, **kw: WO.run_op(op, spec)) as read:
            reply = api.worker("fit", "domain", [str(self.root), "general.txt"], lst=True, project="demo", who=who)
        self.assertEqual(reply["rc"], 0, reply)
        self.assertEqual(reply["rows"][0]["fit"], {"domain": "vram"})
        self.assertIn("Insufficient", reply["out"])
        self.assertEqual(read.call_count, 1)

    def test_per_host_retry_requires_both_limits(self):
        exchange = JT._exchange
        def lose(home, req):
            exchange(home, req)
            raise subprocess.TimeoutExpired("register", 1)
        args = ("demo", str(self.root), "general.txt", "auto")
        with mock.patch.object(JT, "_exchange", side_effect=lose), self.assertRaisesRegex(CF.ConfigError, "待确认"):
            JT.register(*args, par=5, per_host=2)
        for par, limit in ((6, 2), (5, 1), (5, None)):
            with self.assertRaisesRegex(CF.ConfigError, "per_host"):
                JT.register(*args, par=par, per_host=limit)
        receipt = {}
        JT.register(*args, par=5, per_host=2, receipt=receipt)
        self.assertEqual((receipt["par"], receipt["per_host"]), (5, 2))
        self.assertEqual(len(self.auth()["grants"]), 1)

    def test_per_host_downgrade_and_restore(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        target = dict(project="demo", host="domain", jobs="batch.txt")
        self.request("queue/new", dict(target, pools="auto", par=5))
        self.request("queue/par", dict(target, per_host=1))
        snap = ST.snapshot()
        entry = snap["hosts"][0]
        entry["status"]["caps"].remove(WP.PER_HOST_CAP)
        JT.refresh(snap)
        self.assertNotIn(entry["id"], [h for _, h in JT.projections()])
        self.assertTrue(JT.projections())
        self.legacy_snapshot(snap)
        self.request("queue/par", dict(target, per_host=2), 409)
        self.request("queue/par", dict(target, per_host=0))
        JT.refresh(snap)
        self.assertIn(entry["id"], [h for _, h in JT.projections()])

    def test_per_host_shared_scope(self):
        pm = CF.pools()
        host = next(h for h in CF.active_hosts() if h["id"] == pm["A"]["active_hosts"][0])
        reg = dict(project="demo", shared="A", root=str(self.root), jobs="general.txt")
        regs = [dict(host=pm["A"]["host_id"], queues=[reg])]
        OV._queue_limits(regs, [dict(id=host["id"], status=dict(shared_lists=[dict(reg, pool="A", per_host=2)]))], {})
        self.assertEqual(PO.claim_sources(host, pm, regs)[0]["projects"], [])
        self.assertIsNone(PO.claim_sources(host, pm, regs, caps=WC.CAPS)[0]["projects"])
        OV._queue_limits(regs, [dict(id=host["id"], status=dict(shared_lists=[dict(reg, pool="A", per_host=None)]))], {})
        self.assertIsNone(PO.claim_sources(host, pm, regs)[0]["projects"])

    def test_per_host_permissions_and_caps(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        target = dict(project="demo", host="domain", jobs="batch.txt")
        self.snap["hosts"][0]["status"]["caps"].remove(WP.PER_HOST_CAP)
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        self.request("queue/new", dict(target, pools="auto", par=5, per_host=2), 409)
        self.assertFalse((self.root / "batch.txt").exists())
        self.snap["hosts"][0]["status"]["caps"].append(WP.PER_HOST_CAP)
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        res = self.request("queue/new", dict(target, pools="auto", par=5, per_host=2))
        self.assertEqual(res["per_host"], 2)
        for bad in (None, False, True, 1.0, -1, 33, "1"):
            self.request("queue/par", dict(target, per_host=bad), 400)
        self.request("queue/par", target, 400)
        result = self.request("queue/par", dict(target, per_host=3))
        self.assertEqual((result["old_per_host"], result["per_host"], result["par"]), (2, 3, 5))
        self.assertEqual(ST.snapshot()["regs"][0]["queues"][0]["per_host"], 3)
        self.request("queue/par", dict(target, par=7))
        queue, = self.request("queue/ls?project=demo&host=domain")["queues"]
        self.assertEqual((queue["per_host"], queue["par"]), (3, 7))
        self.token = make_token("u1", "user", ("read",))
        self.request("queue/par", dict(target, per_host=0), 403)
        self.token = make_token("u1", "user", ("read", "project"))
        self.assertIsNone(self.request("queue/par", dict(target, per_host=0))["per_host"])

    def test_register_par_cycle_is_atomic(self):
        from labmon import api
        path = self.root / "general.txt"
        text = "# labmon: par=3\none|true # after=two\nother|true # afterany=two\ntwo|true\n"
        path.write_text(text)
        args = ("add", "domain", [str(self.root), path.name])
        remote = self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        reply = api.worker(*args, project="demo", pools="auto", par=1)
        self.assertTrue(reply["rc"])
        self.assertIn("依赖", reply["err"])
        self.assertEqual(path.read_text(), text)
        self.assertFalse(list(self.directory.glob("*.json")))
        self.assertFalse(self.auth().get("grants"))
        disk = JT._index()[str(self.home)]
        self.assertFalse(disk["lists"] or disk["registering"] or JT.projections())
        self.assertEqual(api.worker(*args, project="demo", pools="auto", par="2")["rc"], 0)
        self.assertEqual(WP.list_par(path.read_text()), 2)
        self.assertEqual(len(self.auth()["grants"]), 1)
        remote.assert_not_called()

    def test_joint_fit_spec(self):
        from labmon import api
        path = self.root / "general.txt"
        model = "model|true # gpu=ModelX vram=4\n"
        (self.root / "large.txt").write_text(model)
        with self.assertRaisesRegex(CF.ConfigError, "型号"):
            self.register(["A", "B"], jobs="large.txt")

        path.write_text("big|true # vram=24\nsmall|true # vram=4\nmissing|true\n")
        rid = self.register(["A", "B"])["joint"]["id"]
        # 模拟登记后绕过提交直接改盘，保留 missing 为末行以核对两池画像。
        path.write_text(model + path.read_text())
        snap = ST.snapshot()
        for h in snap["hosts"]:
            h.update(worker_up=True, error=None)
            h["status"].update(info=dict(gpus=[dict(uuid="card", i=0, total=48*1024)]), room=dict(vram_cap={"card": 16*1024}))
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        result = api.worker("fit", "domain", [str(self.root), path.name], project="demo", lst=True)
        self.assertEqual(result["rc"], 0, result)
        for pid in ("A", "B"):
            self.assertEqual({r["name"]: r["fit"][pid] for r in result["rows"]},
                             dict(big="vram", model="model", small="ok", missing="unknown"))

        for h, profile in zip(snap["hosts"], ({"vram": 6}, {"vram": 0})):
            h["status"]["todo"] = [dict(joint=rid, requirements={"missing": WP.joint_spec(WP.job_hints("true"), profile)})]
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        result = api.worker("fit", "domain", [str(self.root), path.name], project="demo", lst=True)
        self.assertEqual(result["rows"][-1]["fit"], {"A": "ok", "B": "profile"})

    def test_registration_lost_after_creation(self):
        self.token = make_token("u1", "user", ("read", "project"))
        q = dict(project="demo", host="domain", jobs="batch.txt", pools=["A", "B"], par=3)
        exchange = JT._exchange
        def lose(home, req):
            exchange(home, req)
            raise subprocess.TimeoutExpired("register", 1)
        with mock.patch.object(JT, "_exchange", side_effect=lose):
            self.request("queue/new", q, 409)
        pending, = JT._index()[str(self.home)]["registering"].values()
        path = self.root / "batch.txt"
        before = path.stat().st_ino, path.read_text()
        self.request("queue/new", dict(q, par=1), 409)
        self.assertFalse(JT.projections())
        self.assertNotIn("env_text", json.dumps(pending))
        with self.assertRaisesRegex(CF.ConfigError, "待确认"):
            JT.register("demo", str(self.root), path.name, q["pools"], convert=True, par=3)
        res = self.request("queue/new", q)
        self.assertEqual((res["par"], WP.list_par(path.read_text())), (3, 3))
        self.assertEqual(res["joint"], pending["reg"]["joint"]["id"])
        self.assertEqual((path.stat().st_ino, path.read_text()), before)
        self.assertEqual(len(list(self.directory.glob("*.json"))), 1)

    def _http_lifecycle(self, pools):
        self.token = make_token("u1", "user", ("read", "project"))
        q = dict(project="demo", host="domain", jobs="batch.txt")
        res = self.request("queue/new", dict(q, pools=pools, par=2))
        self.assertEqual((res["pools"], res["root"]), (["A", "B"], str(self.root)))
        def local(link, op, spec, **kw):
            result = WO.run_op(op, spec)
            self.assertTrue(result.get("ok"), result)
            return result
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", autospec=True, side_effect=local))
        self.request("queue/add", dict(q, line="r1 | echo 1 # gpus=2 vram=30"))
        self.request("queue/add", dict(q, line="r2 | echo 2", pools="auto"), 400)
        self.request("queue/par", dict(q, par=3))
        queue, = self.request("queue/ls?project=demo&host=domain")["queues"]
        self.assertEqual((queue["par"], queue["counts"]["pending"], queue["pools"]), (3, 1, ["A", "B"]))
        snap = ST.snapshot()
        for i, h in enumerate(snap["hosts"]):
            h.update(worker_up=True, error=None)
            h["status"].update(info=dict(gpus=[dict(i=n, total=48000) for n in range(1+i)]))
        self.legacy_snapshot(snap)
        args = dict(host="domain", project="demo", args=[str(self.root), "batch.txt"])
        fit = self.request("worker/fit", dict(args, list=True))
        self.assertEqual(fit["rows"][0]["fit"], {"A": "nofit", "B": "ok"})
        snap["regs"] = []  # 运行状态已到，登记采集仍滞后。
        run = snap["hosts"][1]["status"]
        run["running"] = [dict(name="r1", project="demo", pid=123, root=str(self.root), queue=q["jobs"],
                               shared="domain", joint=res["joint"], pool="B", t0=util.now())]
        self.legacy_snapshot(snap)
        self.request("queue/kill", dict(q, job="r1"))
        self.assertTrue((self.home / "hosts/nodeB/kills.json").exists())
        run["running"] = []
        self.legacy_snapshot(snap)
        state, logs = WO.joint_dirs(str(self.root), "batch.txt", [])
        (Path(state) / "r1.failed").touch()
        self.request("queue/retry", dict(q, names=["r1"]))
        Path(logs).mkdir(parents=True, exist_ok=True)
        (Path(logs) / "r1.log").write_text("ok\n")
        self.assertIn("ok", self.request("queue/log?project=demo&host=domain&jobs=batch.txt&job=r1")["text"])
        self.request("queue/rm", dict(q, names=["r1"]))
        self.assertEqual(self.request("worker/rm", args)["rc"], 0)
        self.assertFalse(self.auth()["grants"])
        self.assertEqual(self.request("queue/ls?project=demo")["queues"], [])

    def test_kill_domain_pool_only(self):
        reg = self.register(["A", "B"])
        scope = PJ.compute_scope("demo")
        self.assertFalse(scope["static_hosts"] or scope["borrowed_hosts"])
        host = self.snap["hosts"][1]
        host["worker_up"] = True
        running = [dict(name="r1", project="demo", pid=123, root=str(self.root), queue=reg["jobs"],
                        shared="domain", joint=reg["joint"]["id"], pool="B", t0=util.now())]
        host["status"]["running"] = running
        with mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op):
            result = QC.kill_job(None, "demo", "domain", "r1", snap=self.snap)
        self.assertEqual((result["host"], result["pid"]), (host["id"], 123))
        self.assertTrue((self.home / "hosts" / host["id"] / "kills.json").exists())
        running.clear()
        with self.assertRaises(QC.QueueError) as cm:
            QC.kill_job(None, "demo", "domain", "r1", snap=self.snap)
        self.assertEqual((cm.exception.code, cm.exception.msg), (409, "没有找到正在运行的联合任务，请刷新清单状态"))

    def test_domain_status_without_active_reg(self):
        host = self.snap["hosts"][1]
        q = dict(project="demo", root=str(self.root), jobs="general.txt", shared="domain")
        host["status"].update(shared_lists=[dict(q, pool="domain", per_host=2)],
                              running=[dict(name="r1", root=q["root"], queue=q["jobs"])])
        regs = [dict(host="domain", home=str(self.home), queues=[q])]
        OV._queue_limits(regs, [host], {})
        self.assertEqual(regs[0]["queues"][0]["per_host"], 2)
        self.assertNotIn("per_host", q)
        self.assertEqual(QC._snap_running_names(self.snap, q["root"], q["jobs"], host="nodeA", home=str(self.home)), {"r1"})

    def test_revoked_running_job(self):
        self.token = make_token("u1", "user", ("read", "project"))
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=lambda op, spec, **kw: WO.run_op(op, spec)))
        reg = self.register(["A", "B"])
        rid = reg["joint"]["id"]
        (self.root / "general.txt").write_text("r1 | true\n")
        st = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        (st / "current").write_text("r1 123 - - nodeB a1 t1 B 1\n")
        snap = ST.snapshot()
        host = snap["hosts"][1]
        host["worker_up"] = True
        host["status"]["running"] = [dict(name="r1", project="demo", pid=123, root=str(self.root),
                                         queue=reg["jobs"], shared="domain", joint=rid, pool="B", t0=util.now())]
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        path = "queue/ls?project=demo&host=domain"
        row, = self.request(path)["queues"][0]["rows"]
        self.assertEqual((row["host"], row["exec_pool"], row["generation"]), ("nodeB", "B", 1))
        CF.save_pool("B", hosts=["nodeB"], members=[])
        row, = self.request(path)["queues"][0]["rows"]
        self.assertEqual(row["status"], "running")
        self.assertNotIn("host", row)
        self.assertNotIn("exec_pool", row)
        req = dict(host="domain", project="demo", job="r1")
        result = self.request("queue/kill", req)
        self.assertNotIn("nodeB", json.dumps(result))
        self.assertTrue((self.home / "hosts/nodeB/kills.json").exists())
        host["worker_up"] = False
        ST.save_json(ST.state_dir() / "snapshot.json", snap)
        self.assertNotIn("nodeB", json.dumps(self.request("queue/kill", req, 409)))

    def test_admin_remove_after_transfer_and_deleted_root(self):
        rid = self.register()["joint"]["id"]
        self.assertIn(rid, self.auth()["grants"])
        PJ.set_owner("demo", "u0", "u0")
        shutil.rmtree(self.root)
        self.token = make_token("u0", "admin", ("read", "project", "admin"))
        result = self.request("worker/rm", dict(host="domain", project="demo", args=[str(self.root), "general.txt"]))
        self.assertEqual(result["rc"], 0, result)
        self.assertFalse(self.root.exists())
        self.assertFalse((self.directory / (rid + ".json")).exists())
        self.assertFalse(list(JT.project_regs("demo")))
        self.assertNotIn(rid, self.auth()["grants"])

    def test_remove_external_state_after_env_and_project_deleted(self):
        st = self.root.parent / "external"
        env = self.root / "general.env"
        env.write_text(f'QUEUE_STATE="{st}"\n')
        rid = self.register()["joint"]["id"]
        path = self.directory / (rid + ".json")
        marker = st / WP.JOINT_STATE
        index = JT._index()
        item = index[str(self.home)]["lists"][rid]
        (st / WQ.ATTEMPTS).write_text('{"r1":1}')
        (st / "current").write_text("r1 123 - - nodeB a1 t1700000000 B 1\n")

        def remove():
            return JT.remove_locked("demo", str(self.root), "general.txt", str(self.home), None)

        env.unlink()
        for deleted in (False, True):
            if deleted:
                shutil.rmtree(self.root)
            with self.assertRaisesRegex(CF.ConfigError, "运行"):
                remove()
            self.assertEqual(JT._index(), index)
            self.assertEqual(json.loads(path.read_text()), item["reg"])
            self.assertEqual(marker.read_text(), rid)
            self.assertIn(rid, self.auth()["grants"])
        self.assertEqual(item["state"], str(st))
        (st / "current").write_text("\n")
        self.assertTrue(remove())
        self.assertFalse(self.root.exists())
        self.assertFalse(path.exists())
        self.assertFalse(marker.exists())
        self.assertNotIn(rid, JT._index()[str(self.home)]["lists"])
        self.assertNotIn(rid, self.auth()["grants"])

    def test_remove_checks_both_states_after_env_change(self):
        rid = self.register()["joint"]["id"]
        item = JT._index()[str(self.home)]["lists"][rid]
        old = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        new = self.root.parent / "new"
        new.mkdir()
        (self.root / "general.env").write_text(f'QUEUE_STATE="{new}"\n')
        req = dict(op="remove", reg=item["reg"], fences=item["fences"], state=item.get("state"))
        with mock.patch.object(WC, "HOME", str(self.home)):
            def remove():
                return WQ.joint_update(req, LS.ident(), util.now() + 60, util.now)

            for st in (old, new):
                pending = st / "r1.verify"
                pending.touch()
                self.assertEqual(remove(), {"refused": "busy"})
                self.assertEqual((old / WP.JOINT_STATE).read_text(), rid)
                pending.unlink()
            self.assertEqual(remove(), {"registered": rid})
            self.assertFalse((old / WP.JOINT_STATE).exists())

    def test_remove_missing_state(self):
        rid = self.register()["joint"]["id"]
        st = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        shutil.rmtree(st)
        self.assertTrue(JT.remove_locked("demo", str(self.root), "general.txt", str(self.home), None))
        self.assertFalse(st.exists())
        self.assertFalse((self.directory / (rid + ".json")).exists())
        self.assertNotIn(rid, self.auth()["grants"])

    def test_remove_busy_with_and_without_list(self):
        rid = self.register()["joint"]["id"]
        item = JT._index()[str(self.home)]["lists"][rid]
        req = dict(op="remove", reg=item["reg"], fences=item["fences"])
        st = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        jobs = self.root / "general.txt"
        jobs.write_text("r1 | true\n")
        (st / WQ.ATTEMPTS).write_text('{"r1":1}')
        marker = st / WP.JOINT_STATE
        path = self.directory / (rid + ".json")
        with mock.patch.object(WC, "HOME", str(self.home)):
            def remove():
                return WQ.joint_update(req, LS.ident(), util.now() + 60, util.now)

            for pid, tail in ((123, ""), (0, ""), (0, " pending")):
                (st / "current").write_text(f"r1 {pid} - - nodeB a1 t1700000000 B 1{tail}\n")
                self.assertEqual(remove(), {"refused": "busy"})
                self.assertTrue(path.exists())
                self.assertEqual(marker.read_text(), rid)
                jobs.unlink(missing_ok=True)
            (st / "current").write_text("\n")
            for name in ("r1.verify", "r1.a1.rc"):
                (st / name).touch()
                self.assertEqual(remove(), {"refused": "busy"})
                (st / name).unlink()
            self.assertEqual(remove(), {"registered": rid})
            self.assertFalse(marker.exists())
            self.assertFalse(path.exists())

    def test_remove_legacy_index_without_state(self):
        rid = self.register()["joint"]["id"]
        index = JT._index()
        st = Path(index[str(self.home)]["lists"][rid].pop("state"))
        JT._save(index)
        self.assertTrue(JT.remove_locked("demo", str(self.root), "general.txt", str(self.home), None))
        self.assertFalse((st / WP.JOINT_STATE).exists())

    def test_remove_missing_marker(self):
        rid = self.register()["joint"]["id"]
        st = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        (st / WP.JOINT_STATE).unlink()
        self.assertTrue(JT.remove_locked("demo", str(self.root), "general.txt", str(self.home), None))
        self.assertFalse((self.directory / (rid + ".json")).exists())

    def test_remove_checks_fences_and_identity(self):
        rid = self.register()["joint"]["id"]
        item = JT._index()[str(self.home)]["lists"][rid]
        req = dict(op="remove", reg=item["reg"], fences=item["fences"])
        path = self.directory / (rid + ".json")
        st = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        marker = st / WP.JOINT_STATE
        (self.root / "general.txt").unlink()
        with mock.patch.object(WC, "HOME", str(self.home)):
            def remove(**changes):
                return WQ.joint_update(dict(req, **changes), LS.ident(), util.now() + 60, util.now)

            self.assertEqual(remove(reg=dict(item["reg"], project="other")), {"refused": "changed"})
            with self.assertRaises(WO._OpError):
                remove(fences=[str(self.tmp / "other")])
            with self.assertRaises(WO._OpError):
                remove(state=str(self.tmp / "outside"))
            marker.write_text("other")
            self.assertEqual(remove(), {"refused": "changed"})
            self.assertEqual(marker.read_text(), "other")
            marker.unlink()
            (st / WQ.ATTEMPTS).unlink()
            (st / "current").write_text("r1 0 - - nodeB a1 t1700000000 B 1 pending\n")
            self.assertEqual(remove(), {"refused": "busy"})
            self.assertTrue(path.exists())
            (st / "current").unlink()
            self.assertEqual(remove(), {"registered": rid})
            self.assertFalse(path.exists())

    def test_conversion_and_archive(self):
        from labmon import api
        self.token = make_token("u1", "user", ("read", "project"))
        old = self.directory.parent / "ordinary.json"
        reg = dict(root=str(self.root), jobs="general.txt", project="demo")
        ST.save_json(old, reg)
        QC.record_reg(None, host="domain", home=str(self.home), **reg, is_pool=True, pool_id="domain")
        args = dict(host="domain", project="demo", args=[str(self.root), "general.txt"], pools="auto")
        state = Path(WO.joint_dirs(str(self.root), "general.txt", [])[0])
        state.mkdir(parents=True, exist_ok=True)
        (self.root / "general.txt").write_text("r1 | true\n")
        for name, value in (("current", "r1 0"), ("current", "r1 42"), ("r1.verify", "{}"), ("r1.a1.rc", "0")):
            mark = state / name
            mark.write_text(value)
            result = self.request("worker/add", args)
            self.assertNotEqual(result["rc"], 0)
            self.assertIn("待核验", result["err"])
            self.assertTrue(old.exists())
            mark.unlink()
        self.assertEqual(self.request("worker/add", args)["rc"], 0)
        self.assertFalse(old.exists())
        self.assertEqual(len(self.auth()["grants"]), 1)
        self.assertTrue(api.worker("fit", "domain", [], project="demo")["rc"])
        t = util.now()
        psnap = dict(generated=t, no_work_since=t)
        with mock.patch.object(PJ.L, "check", return_value={"ok": True}):
            PJ.archive("demo", psnap, dict(generated=t), who=U.ident({"Authorization": "Bearer " + self.token}))
        self.assertFalse(self.auth()["grants"])
        self.assertFalse(list(self.directory.glob("*.json")))
        self.assertTrue((self.root / "general.txt").exists())

    def test_joint_views_and_cache(self):
        from labmon import serve
        add_account("u2", "user")
        CF.save_pool("A", hosts=["nodeA"], members=["u1", "u2"])
        hosts, lane = self.projections(4)
        rid = lane["joint"]
        self.snap["regs"] = ST.snapshot()["regs"]
        self.snap.update(pool=PO.tick(hosts, self.snap["regs"], util.now()), generated=util.now(),
                         projects=[dict(id="demo", compute=PJ.compute_view("demo"), lanes=[dict(host="domain", joint=rid)])])
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)
        def viewer(name, role):
            return U.ident({"Authorization": "Bearer " + make_token(name, role, ("read",))})
        admin = U.read_viewer(viewer("u0", "admin"), "all")
        member = viewer("u2", "user")
        owner = viewer("u1", "user")
        def packed(who):
            return json.loads(serve._packed_raw(serve._overview_packed(who)))
        for who in (member, admin, owner, admin, member):
            view = packed(who)
            self.assertEqual(view["pool"]["my_unique_queued"], 9 if who == owner else 0)
            self.assertNotIn("_queue_counts", view["pool"])
            if who == member:
                self.assertEqual(view["pool"]["unique_queued"], 7)
                page = U.view_pool_queue(who, self.snap, "A")
                self.assertTrue(any(row.get("joint") is True for row in page["items"]))
                self.assertEqual(U.view_pool_queue(who, self.snap, "A", project="demo")["total"], 0)
                for marker in ("nodeB", "pool:B", "demo", str(self.root), rid, "row0"):
                    self.assertNotIn(marker, json.dumps([view, page]))
            else:
                self.assertEqual(view["pool"]["unique_queued"], 9)
                self.assertEqual(view["regs"][0]["queues"][0]["pools"], ["A", "B"])
        self.assertEqual(packed(owner)["projects"][0]["compute"]["joint_groups"], [["A", "B", "C"]])
        CF.save_pool("B", hosts=["nodeB"], members=[])
        view = packed(owner)
        self.assertEqual(view["pool"]["my_unique_queued"], 7)
        q = view["regs"][0]["queues"][0]
        self.assertEqual((q["pools"], q["joint_state"]), (["A"], "reduced"))
        self.assertNotIn("nodeB", json.dumps(view))
        self.assertNotIn("pool:B", json.dumps(view))
        self.assertEqual(self.snap["regs"][0]["queues"][0]["joint"]["pools"], ["A", "B"])

    def test_expiry_and_alert(self):
        from labmon import collect, waits
        reg = self.register()
        rid = reg["joint"]["id"]
        sig = JT.cache_sig()
        with mock.patch.object(util, "now", return_value=self.auth()["until"] + 1):
            self.assertNotEqual(JT.cache_sig(), sig)
            self.assertEqual(JT.views()[rid]["pools"], [])
        PJ.set_compute("demo", [], "u1")
        work = dict(joint_nofit={})
        owner = U.Ident("u1", "user", frozenset({"read"}), "session", "", lang="en")
        for count, at in enumerate((None, 0, 10, 10, 9, None, 11)):
            alerts = []
            jobs = [dict(id=n, status="queued", lane="batch") for n in ("train", "train2", "starting")]
            lane = dict(id="batch", joint=rid, host=WP.DOMAIN, consumers=[])
            work.update(previous_nofit=work["joint_nofit"], joint_nofit={}, worker_board_t=at)
            collect._joint_limits(reg, lane, jobs, dict(current=[dict(name="starting")]), work, alerts, count + 100)
            self.assertEqual(jobs[0]["nofit_reason"], "no_consumer")
            self.assertNotIn("blocked_why", jobs[-1])
            snap = dict(id="demo", lanes=[lane], jobs=jobs)
            view = U.project_joint_view(snap, owner, set())
            self.assertEqual(view["lanes"][0]["pools"], [])
            self.assertEqual(view["lanes"][0]["joint_hint"], view["jobs"][0]["blocked_why"])
            state = waits.job_state(snap, "train", [])
            if at != 11:
                self.assertEqual(alerts, [])
                self.assertEqual(state["st"], "queued")
                self.assertIn("核对", state["text"])
                self.assertIn("Checking", view["jobs"][0]["blocked_why"])
        self.assertEqual(state["st"], "blocked")
        self.assertIn("No pool", view["jobs"][0]["blocked_why"])
        self.assertEqual([a["key"] for a in alerts], ["no_consumer:" + rid])
        msg = collect.localize_alert(alerts[0], "en")["msg"]
        self.assertIn("No pool", msg)
        self.assertNotIn(str(self.root), msg)

    def test_single_blocked_round_then_recovered(self):
        from labmon import collect
        reg = self.register()
        saved = JT._index()
        work = dict(joint_nofit={})
        for at in (1, 2, 3):
            disk = saved[str(self.home)]
            disk["pending"] = at != 2
            JT._save(saved)
            work.pop("joint_views", None)
            work.update(previous_nofit=work["joint_nofit"], joint_nofit={}, worker_board_t=at)
            job = dict(id="task", status="queued")
            alerts = []
            collect._joint_limits(reg, dict(consumers=[]), [job], {}, work, alerts, at)
            self.assertFalse(alerts)
            self.assertEqual(bool(work["joint_nofit"]), at != 2)
            self.assertEqual(bool(JT.projections()), at == 2)
            if at == 3:
                self.assertEqual(next(iter(work["joint_nofit"].values()))["first"], at)

    def test_joint_grant_survives_planned_restart(self):
        from labmon import serve
        host = dict(CF.active_hosts()[0], ssh=None, python=sys.executable)
        self.enterContext(mock.patch.object(LS, "active_hosts", return_value=[host]))
        self.assertEqual(LS.tick(), "primary")
        reg = self.register(["A", "B"])
        grant = self.sched()["nodeA"]["joint"][0]
        overview = mock.Mock()
        overview.halt.return_value = True
        with mock.patch.dict(serve.DP.RESTART, {"at": None}, clear=True):
            serve.DP.local_restart("prepare", "deploy")
            serve._halt_overview(overview, serve.signal.SIGTERM)
        holder, now = WP.lease_snapshot(str(self.home))
        self.assertTrue(WP.joint_authorized(self.auth(), grant, reg, "nodeA", "A", holder, now))
        self.assertEqual(LS.tick(), "primary")
        self.assertEqual(grant, self.sched()["nodeA"]["joint"][0])

    def test_refresh_resends_only_changed_sched(self):
        self.register(["A", "B"])
        self.enterContext(mock.patch.dict(OV._SENT, clear=True))
        # 首轮还没有能力快照，授权也已到期。先按旧输入生成空投影。
        index = JT._index()
        index[str(self.home)]["until"] = 0
        JT._save(index)
        ST.save_json(ST.state_dir() / "snapshot.json", {})
        _, put = OV._to_worker([], util.now(), {}, {})
        by = {h["id"]: dict(h, put=put(h), ssh=None, python=sys.executable) for h in CF.active_hosts()}
        self.assertFalse(any(h["put"]["sched.json"].get("joint") for h in by.values()))
        with mock.patch.object(OV, "sync_sched_now", wraps=OV.sync_sched_now) as sync:
            OV._refresh_joint_sched(by, self.snap["hosts"], [], use_ssh=True)
            sync.assert_called_once()
            self.assertEqual({hid for hid, name in OV._SENT if name == "sched.json"}, {"nodeA", "nodeB"})
            for hid, h in by.items():
                path = self.home / "hosts" / hid / "sched.json"
                if hid in ("nodeA", "nodeB"):
                    sh = json.loads(path.read_text())
                    self.assertEqual(sh["joint"][0]["generation"], self.auth()["generation"])
                    h["put"]["sched.json"] = sh
                else:
                    self.assertFalse(path.exists())
            OV._refresh_joint_sched(by, self.snap["hosts"], [], use_ssh=True)
            sync.assert_called_once()
            # 一台失去能力，清除本机旧授权，余下主机同步新代次。
            self.snap["hosts"][0]["status"]["caps"] = [WC.DOMAIN_CAP]
            OV._refresh_joint_sched(by, self.snap["hosts"], [], use_ssh=True)
            self.assertEqual(sync.call_count, 2)
            self.assertNotIn("joint", OV._SENT[("nodeA", "sched.json")])
            self.assertEqual(OV._SENT[("nodeB", "sched.json")]["joint"][0]["generation"], self.auth()["generation"])

    def test_resend_refuses_lost_lease(self):
        self.register(["A", "B"])
        _, put = OV._to_worker([], util.now(), {}, {})
        h = CF.active_hosts()[0]
        by = {h["id"]: dict(h, put=put(h), ssh=None, python=sys.executable)}
        path = self.home / "hosts" / h["id"] / "sched.json"
        for lease in ({"holder": "other", "renew": util.now(), "ttl": LS.TTL}, {},
                      {"holder": LS.ident(), "renew": util.now() - LS.TTL - 1, "ttl": LS.TTL}):
            ST.save_json(self.home / LS.FILE, lease)
            OV._refresh_joint_sched(by, self.snap["hosts"], [], use_ssh=True)
            self.assertFalse(path.exists())
        LS.set_marker(False, "备用")
        self.assertFalse(JT.projections())
        with mock.patch.object(OV, "sync_sched_now") as sync:
            OV._refresh_joint_sched(by, self.snap["hosts"], [], use_ssh=True)
        sync.assert_not_called()

    def test_project_revoked_location(self):
        from labmon import serve
        rid = self.register(["A", "B"])["joint"]["id"]
        owner = U.Ident("u1", "user", frozenset({"read"}), "session", "", lang="en")
        lane = dict(id="batch", host="domain", joint=rid, consumers=["nodeA", "nodeB"], consumer_spans={"nodeB": [0, 1]})
        job = dict(lane="batch", id="r1", status="running", exec_pool="B", host="nodeB")
        snap = dict(id="demo", generated=util.now(), lanes=[lane], jobs=[job, dict(lane="batch", id="r2", status="queued", wait_pool="A")])
        snap.update(compute=PJ.compute_view("demo"), history=[dict(host="nodeB")],
                    events=[dict(host="nodeB")], alerts=[dict(host="nodeB", key="hold", msg="nodeB")])
        job["plan"] = dict(host="nodeB", est_host="nodeB", wait_pool="B")
        self.assertEqual(serve._project_projection(snap, owner, "demo")["jobs"][0]["exec_pool"], "B")
        CF.save_pool("B", hosts=["nodeB"], members=[])
        view = serve._project_projection(snap, owner, "demo")
        self.assertNotIn("nodeB", json.dumps(view))
        self.assertNotIn("exec_pool", view["jobs"][0])
        self.assertNotIn("B", view["compute"]["pools"])
        self.assertNotIn("pool:B", json.dumps(view))
        self.assertNotIn("wait_pool", view["jobs"][0]["plan"])
        PJ.set_compute("demo", [], "u1")
        view = serve._project_projection(snap, owner, "demo")
        self.assertEqual(view["lanes"][0]["pools"], [])
        self.assertFalse(view["lanes"][0]["consumers"])
        self.assertNotIn("wait_pool", view["jobs"][1])
        self.assertIn("Checking", view["jobs"][1]["blocked_why"])
        self.assertEqual(job["exec_pool"], "B")

    def test_lost_publish_receipt(self):
        rid = self.register()["joint"]["id"]
        prior = self.auth()
        self.snap["hosts"][0]["status"]["caps"] = [WC.DOMAIN_CAP]
        ssh = W.ssh

        def lose_reply(*args, **kwargs):
            rc, _ = ssh(*args, **kwargs)
            self.assertEqual(rc, 0)
            raise subprocess.TimeoutExpired("publish", LS.TIMEOUT)

        with mock.patch.object(W, "ssh", side_effect=lose_reply):
            JT.refresh(self.snap)
        committed = self.auth()
        self.assertNotIn("nodeA", committed["grants"][rid]["hosts"])
        self.assertEqual(JT._index()[str(self.home)]["revision"], prior["revision"])
        lease = ST.load_json_strict(self.home / LS.FILE, {})
        ST.save_json(self.home / LS.FILE, dict(lease, ttl=LS.TTL + 30))
        JT.refresh(self.snap)
        renewed = self.auth()
        self.assertEqual(renewed, dict(committed, until=committed["until"] + 30))
        self.assertEqual(JT._index()[str(self.home)]["revision"], renewed["revision"])
        self.assertNotIn("joint", self.sched()["nodeA"])

    def test_lost_publish_then_caps_change_and_deny(self):
        self.register()
        prior = self.auth()
        self.snap["hosts"][0]["status"]["caps"] = []
        with self.lose_publish():
            JT.refresh(self.snap)
        self.assertNotEqual(self.auth()["grants"], prior["grants"])
        self.assertFalse(JT.projections())
        JT.refresh(ST.snapshot())
        self.assertEqual(self.auth()["grants"], prior["grants"])
        self.assertEqual(self.auth()["generation"], prior["generation"] + 2)
        JT._exchange(str(self.home), dict(op="deny"))
        denied = self.auth()
        JT.refresh(self.snap)
        self.assertEqual(self.auth(), denied)
        self.assertFalse(denied["grants"])

    def test_env_source_respects_selected_root(self):
        self.register()
        snap = ST.snapshot()
        other = self.root / "ordinary"
        other.mkdir()
        (other / "general.txt").write_text("")
        (other / "general.env").write_text("DEMO_ENV=ordinary\n")
        QC.record_reg(snap, host="pool:A", root=str(other), jobs="general.txt", project="demo",
                      home=str(self.home), is_pool=True, pool_id="A")
        for _ in range(2):
            src = QC._resolve_env_source(None, "demo", "general.txt", root=str(other), snap=snap)
            self.assertEqual(src["root"], str(other))
            src = QC._resolve_env_source(None, "demo", "general.txt", root=str(self.root), snap=snap)
            self.assertTrue(src["joint_fences"])
            snap["regs"].reverse()

        def local(_h, _cmd, stdin=""):
            req = json.loads(stdin)
            return 0, json.dumps(WO.run_op(req["op"], req["spec"]))

        QC.new_queue(None, "demo", "pool:A", "copy.txt", root=str(other), env_from="general.txt",
                     snap=snap, worker_fn=mock.Mock(return_value={"rc": 0}), ssh_fn=local)
        self.assertIn("DEMO_ENV=ordinary", (other / "copy.env").read_text())

    def test_owner_uid_backfill_and_recreation(self):
        with U._edit() as data:
            del data["users"]["u1"]["uid"]
        reg = self.register()
        row = dict(reg, home=str(self.home))
        rid = reg["joint"]["id"]
        fences = JT.read_fences(row)
        uid = U._read()["users"]["u1"]["uid"]
        self.assertTrue(uid)
        with CF.hosts_file().open("a") as f:
            f.write(f'[storage.shared01]\nroot="{self.tmp}/shared"\n')
        admin = U.check({"Authorization": "Bearer " + make_token("u0")}, "read")
        DK.set_member_dirs("u1", "shared01", "Demo", who=admin)
        self.assertEqual(U.account_uid("u1"), uid)
        DK.set_member_dirs("u1", "shared01", None, who=admin)
        JT.refresh(ST.snapshot())
        self.assertIn(rid, self.auth()["grants"])
        self.assertEqual(JT.read_fences(row), fences)
        self.assertEqual(JT._index()[str(self.home)]["lists"][rid]["owner"], ["u1", uid])
        created = U._read()["users"]["u1"]["t"]
        U.remove("u1", "u0")
        add_account("u1", "user", t=created)
        self.assertNotEqual(U._read()["users"]["u1"]["uid"], uid)
        # 恢复同名归属和池资格，模拟外置配置，不能靠缺少资格挡住旧登记。
        self.configure()
        ST.save_json(PJ.root() / "demo/meta.json", {"owner": "u1"})
        JT.refresh(ST.snapshot())
        self.assertNotIn(rid, self.auth()["grants"])
        with self.assertRaises(QC.QueueError):
            JT.read_fences(row)

    def lose_publish(self):
        exchange = JT._exchange

        def lose_publish(home, req, *, snap=None):
            reply = exchange(home, req, snap=snap)
            if req["op"] == "publish":
                raise subprocess.TimeoutExpired("publish", LS.TIMEOUT)
            return reply

        return mock.patch.object(JT, "_exchange", side_effect=lose_publish)

    def test_first_publish_and_holder_boundary(self):
        with self.lose_publish():
            with self.assertRaisesRegex(CF.ConfigError, "授权待确认"):
                self.register()
        committed = self.auth()
        ST.save_json(self.directory / "authority", dict(committed, holder="other"))
        JT.refresh(self.snap)
        self.assertEqual(self.auth(), dict(committed, holder="other"))
        self.assertFalse(JT.projections())
        ST.save_json(self.directory / "authority", committed)
        JT.refresh(self.snap)
        self.assertEqual(JT._index()[str(self.home)]["revision"], committed["revision"])
        self.assertTrue(JT.projections())

    def test_transfer_lost_receipt_checks_new_uid(self):
        self.prefix = ""
        self.configure()
        add_account("u2", "user")
        with U._edit() as data:
            del data["users"]["u2"]["uid"]
        CF.save_pool("B", hosts=["nodeB"], members=["u1", "u2"])
        reg = self.register()
        row = dict(reg, home=str(self.home))
        with self.lose_publish(), self.assertRaisesRegex(CF.ConfigError, "尚未同步"):
            PJ.set_owner("demo", "u2", "u0")
        with self.assertRaises(QC.QueueError):
            JT.read_fences(row)
        JT.refresh(ST.snapshot())
        self.assertEqual(JT.read_fences(row), [])
        self.assertEqual(self.auth()["grants"][reg["joint"]["id"]]["hosts"], {"nodeB": "B"})

    def test_empty_grants_cannot_bridge_deny(self):
        self.register()
        old = self.auth()
        JT._exchange(str(self.home), dict(op="deny"))
        denied = self.auth()
        with self.assertRaises(CF.ConfigError):
            JT._exchange(str(self.home), dict(op="publish", revision=old["revision"],
                                              generation=old["generation"], grants={}))
        self.assertEqual(self.auth(), denied)

    def test_legacy_owner_without_proof(self):
        reg = self.register()
        rid = reg["joint"]["id"]
        index = JT._index()
        index[str(self.home)]["lists"][rid]["owner"] = ["u1", None]
        JT._save(index)
        with U._edit() as data:
            data["users"]["u1"]["uid"] = None
        for _ in range(2):
            JT.refresh(self.snap)
            self.assertNotIn(rid, self.auth()["grants"])
            with self.assertRaises(QC.QueueError):
                JT.read_fences(dict(reg, home=str(self.home)))
            with CF.HOSTS_LOCK:
                self.assertTrue(U.account_uid("u1"))

    def projections(self, n):
        reg = self.register(["A", "B"])
        self.snap["regs"] = [dict(host="domain", queues=[dict(reg, shared="domain")])]
        rid = reg["joint"]["id"]
        gen = self.auth()["generation"]
        t = util.now()
        def lane(pid, count, **extra):
            return dict(project="demo", root=str(self.root), shared=pid, queue=pid + ".txt" if not extra else "general.txt",
                        jobs=[f"row{i}" for i in range(count)], **extra)
        ab = lane("domain", n, joint=rid, generation=gen)
        a, b = lane("A", 3), lane("B", 2)
        hosts = self.snap["hosts"][:2]
        for h, local in zip(hosts, (a, b)):
            pid = local["shared"]
            share = dict(pool=pid, weight={}, use={}, cuse={}, half_life_h=24, wait_cap_min=30)
            plans = [dict(x, proxy=x["shared"] not in (pid, "domain"),
                          jobs=[dict(name=name, t0=t+i, t1=t+i+1, host=h["id"], gpu_n=1, gpus=[0])
                                for i, name in enumerate(x["jobs"])]) for x in (a, b, ab)]
            h.update(worker_up=True, pool_id=pid)
            h["status"].update(share=share, info=dict(gpus=[dict(total=48000, i=0, uuid="card")]),
                               shared_pools=[pid], shared_scope={pid: None}, joint_scope={rid: "demo"},
                               shared_lists=[dict(x, pool=x["shared"], jobs=x["queue"], fc=True) for x in (local, ab)],
                               waiting=[dict(ab, name="row0", wait_pool="A", pos=1, gpu_n=1, since=t)],
                               todo=[local, ab], running=[], plan=dict(t=t, lanes=plans))
        return hosts, ab

    def test_unique_projection_and_switch(self):
        hosts, ab = self.projections(4)
        for i, leader in enumerate(hosts):
            t = util.now()
            leader["status"]["plan"]["t"] = t + i
            data = PO.tick(hosts, self.snap["regs"], t)
            self.assertEqual(data["unique_queued"], 9 - i)
            view = OV.sched_view(hosts, [{"id": "demo"}], t, {}, {})
            self.assertEqual(view["unique_queued"], 9 - i)
            self.assertEqual(U._clean_sched(view, set())["unique_queued"], 0)
            self.assertEqual(U._clean_sched(view, {"demo"})["unique_queued"], 9 - i)
            proj, = view["projects"]
            self.assertEqual((proj["queued"], proj["waiting"]), (9 - i, 1 - i))
            for pool, count in zip(data["pools"], (3, 2)):
                q = pool["queue"]
                self.assertEqual((q["queued_total"], q["backlog"], q["joint_eligible"]), (count, count, 4 - i))
                self.assertEqual(q["joint_waiting"], int(count == 3 and i == 0))
                self.assertEqual(len(q["items"]), count + 4 - i)
                self.assertEqual({x["est_host"] for x in q["items"] if x.get("joint")}, {leader["id"]})
            hosts[0]["status"]["running"] = [dict(ab, name="row0", pool="A", attempt=1)]

    def test_independent_slots_with_same_name(self):
        from labmon import plan_view
        hosts, _ = self.projections(1)
        slot = dict(project="demo", kind="slot", name="row0", gpu_n=1)
        for h in hosts:
            h["status"]["waiting"].append(dict(slot, id="first"))
        waiting = hosts[0]["status"]["waiting"]
        for extra, count in (([], 4), ([dict(slot, id="second")], 5), ([slot, slot], 7)):
            waiting.extend(extra)
            data = PO.tick(hosts, self.snap["regs"], util.now())
            queues = {p["id"]: p["queue"] for p in data["pools"]}
            self.assertEqual((queues["A"]["queued_total"], queues["B"]["queued_total"]), (count, 3))
            self.assertEqual(data["unique_queued"], count + 3 + 1)  # 联合清单只计一次
            self.assertFalse(any("_request" in x for x in queues["A"]["items"]))
        hosts[0]["status"]["running"] = [dict(slot, id="running")]
        rows = plan_view.QueueRows({h["id"]: h for h in hosts})
        self.assertEqual(sum(row["lane"].get("kind") == "slot" for row in rows.pending.values()), 5)
        self.assertEqual(PO.tick(hosts, self.snap["regs"], util.now(), rows=rows)["unique_queued"], 11)

    def test_sched_counts_ordinary_rows_alongside_joint(self):
        hosts, _ = self.projections(4)
        st = hosts[0]["status"]
        st["plan"]["t"] += 1
        st["plan"]["lanes"].append(dict(project="demo", jobs=[{}, {}, dict(run=True)]))
        st["plan"]["lanes"].append(dict(project="plan_only", jobs=[dict(name="extra")]))
        st["waiting"].extend([dict(project="demo", pos=1), dict(project="demo", name="paused", held="pause")])
        st["todo"].append(dict(project="demo", jobs=["later"]))
        view = OV.sched_view(hosts, [{"id": "demo"}], util.now(), {}, {})
        proj, = view["projects"]
        self.assertEqual((proj["queued"], proj["waiting"], view["unique_queued"]), (11, 2, 11))

    def test_my_queue_before_pagination(self):
        hosts, ab = self.projections(240)
        who = U.Ident("u1", "user", frozenset({"read"}), "session", "")
        for host in hosts:
            st = host["status"]
            st["todo"] = [ab]
            st["plan"]["lanes"] = st["plan"]["lanes"][-1:]
        for n in (240, 125):
            ab["jobs"] = ab["jobs"][:n]
            for host in hosts:
                del host["status"]["plan"]["lanes"][0]["jobs"][n:]
            data = json.loads(json.dumps(PO.tick(hosts, [], util.now())))
            view = U.view(who, dict(self.snap, pool=data, generated=util.now()), lite=True)["pool"]
            self.assertEqual(len(view["pools"][0]["queue"]["items"]), 120)
            self.assertEqual(view["my_unique_queued"], n)
            self.assertNotIn("_queue_counts", view)
            self.assertEqual(sum(p["my_stat"]["queued"] for p in view["pools"]), 1)
            acc = U.access(who)
            acc.projects.clear()
            self.assertEqual(PO.summary(data, who, acc)["my_unique_queued"], 0)

    def test_full_page_and_timeline(self):
        hosts, _ = self.projections(125)
        self.snap["pool"] = data = PO.tick(hosts, [], util.now())
        self.assertEqual(data["unique_queued"], 130)
        owner = U.Ident("u1", "user", frozenset({"read"}), "session", "")
        admin = U.Ident("u0", "admin", frozenset({"read"}), "session", "")
        self.assertEqual(PO.summary(data, owner)["my_unique_queued"], 130)
        self.assertEqual(PO.summary(data, admin)["my_unique_queued"], 0)
        q = data["pools"][0]["queue"]
        items = PO.pool_queue_all("A", CF.pools()["A"], self.snap)
        self.assertEqual((q["items_total"], len(items), len(q["items"])), (128, 128, 120))
        self.assertEqual(items[:120], q["items"])
        page = U.view_pool_queue(U.Ident("u1", "user", frozenset({"read"}), "session", ""), self.snap, "A", offset=120)
        self.assertEqual((page["total"], len(page["items"]), page["has_more"]), (128, 8, False))
        occupancy = OV.occupancy(hosts, [], util.now() - 100)
        self.assertEqual(sum(len(rows) for rows in occupancy.values()), 130)
        timeline = list(PO.timeline_plan("domain", {h["id"]: h for h in hosts}))
        self.assertEqual(len(timeline), 125)
        self.assertEqual({n for _, n, _ in timeline}, {x["name"] for x in items if x.get("joint")})

    def test_unavailable_rows_and_old_version(self):
        hosts, ab = self.projections(6)
        st = hosts[1]["status"]
        st["t"] += 1
        st["todo"][1] = dict(ab, jobs=ab["jobs"][1:], requirements={}, verify=["row1"], frozen=["row2"], claimed=["row3"])
        by_host = {h["id"]: h for h in hosts}
        self.assertEqual({n for _, n, _ in PO.timeline_plan("domain", by_host)}, {"row4", "row5"})
        self.assertEqual(PO.tick(hosts, [], util.now())["unique_queued"], 7)
        st["shared_lists"][1]["generation"] += 1
        self.assertFalse(list(PO.timeline_plan("domain", by_host)))
        self.assertEqual(PO.tick(hosts, [], util.now())["unique_queued"], 5)

    def test_project_joint_specs(self):
        from labmon import collect
        hosts, ab = self.projections(3)
        for h in hosts:
            h["status"]["room"] = dict(vram_cap={"card": 16384})
        work = dict(wst={h["id"]: h for h in hosts}, joint_nofit={})
        raw = dict(jobs=[dict(name="row0", cmd="true # vram=24"), dict(name="row1", cmd="true # gpu=ModelX vram=4"),
                         dict(name="row2", cmd="true")])
        for at in (1, 2):
            _, jobs = collect.parse_gpu_queue(raw, at)
            work.update(worker_board_t=at, previous_nofit=work["joint_nofit"], joint_nofit={})
            collect._joint_limits(dict(joint=dict(id=ab["joint"])), dict(consumers=list(work["wst"])), jobs, raw, work, [], at)
        self.assertIn("24 GiB", jobs[0]["blocked_why"])
        self.assertIn("型号", jobs[1]["blocked_why"])
        self.assertEqual(jobs[2]["nofit_reason"], "unknown")
        self.assertFalse(jobs[2].get("blocked_why"))

    def test_hardware_blocked_and_recovery(self):
        from labmon import collect, waits
        hosts, ab = self.projections(1)
        by_host = {h["id"]: h for h in hosts}
        lane = dict(id="batch", consumers=list(by_host))
        work = dict(wst=by_host, joint_nofit={})
        raw = dict(jobs=[dict(name="row0", cmd="true # vram=80")])
        def cycle(at, cards=1):
            raw["jobs"][0]["cmd"] = f"true # vram=80 gpus={cards}"
            _, jobs = collect.parse_gpu_queue(raw, at)
            job, = jobs
            job.update(lane="batch")
            work.update(worker_board_t=at, previous_nofit=work["joint_nofit"], joint_nofit={})
            collect._joint_limits(dict(joint=dict(id=ab["joint"])), lane, [job], raw, work, [], at)
            return waits.job_state(dict(jobs=[job], lanes=[lane]), "row0", [])
        self.assertEqual(cycle(1)["st"], "queued")
        self.assertEqual(cycle(1)["st"], "queued")
        self.assertIn("80 GiB", cycle(2)["text"])
        self.assertEqual(cycle(3)["st"], "blocked")
        b = hosts[1]
        b.update(worker_up=False)
        self.assertEqual(cycle(4)["st"], "queued")
        self.assertEqual(cycle(5)["st"], "queued")
        b.update(worker_up=True)
        card, = b["status"]["info"]["gpus"]
        card.pop("total")
        self.assertEqual(cycle(6)["st"], "queued")
        self.assertEqual(cycle(7)["st"], "queued")
        card.update(total=96000, free=1000)
        self.assertEqual(cycle(8)["st"], "queued")
        self.assertEqual(cycle(9, 8)["st"], "queued")
        self.assertEqual(cycle(10, 8)["st"], "blocked")

    def test_lists(self):
        reg = self.register(["A", "B"])
        self.register(["B", "C"], "large.txt")
        wst = {h["id"]: h for h in ST.snapshot()["hosts"]}
        self.assertEqual(PO.shared_consumer_view("domain", "demo", wst, joint=reg["joint"])[0], ["nodeA", "nodeB"])
        sent = self.sched()
        self.assertEqual([[Path(x["path"]).name for x in sent["node" + p].get("joint", [])] for p in "ABCD"],
                         [["general.txt"], ["general.txt", "large.txt"], ["large.txt"], []])
        for p in "ABCD":
            self.assertEqual(sent["node" + p]["claim"], [{"pool": p, "projects": None}])
        old = ST.snapshot()
        old["hosts"][0]["status"]["caps"] = [WC.DOMAIN_CAP]
        self.assertNotIn("joint", self.sched(old)["nodeA"])

    def test_isolated_registry_and_old_control(self):
        reg = self.register()
        self.assertEqual(WQ.regs(str(self.directory.parent)), [])
        cmd = OV._reg_cmd(dict(CF.active_hosts()[0], regs=[]))
        rows = OV._parse_regs(subprocess.check_output(["sh", "-c", cmd], text=True), strict=True)
        self.assertEqual(rows["domain"][0]["joint"], reg["joint"])
        self.assertFalse(PO.domain_projects(ST.snapshot()["regs"], CF.home_key(CF.active_hosts()[0])))
        self.assertFalse(WP.consumes({"shared_pool": "domain"}, "domain", "demo", joint=reg["joint"]))
        # 旧控制端仍在同一盘调用登记代办，包含相对路径别名及其他入口。
        for hid in ("domain", "pool:A", "nodeA"):
            args = [sys.executable, "-c", "from worker.cli import main; raise SystemExit(main())",
                    "add", str(self.root), "./general.txt", "--host", hid, "--project", "demo"]
            result = subprocess.run(args, cwd=self.home, capture_output=True, text=True,
                                    env={"LABMON_HOME": str(self.home)})
            self.assertEqual(result.returncode, 2)
            self.assertIn("已有联合登记", result.stderr)
        self.assertEqual(len(list(self.home.glob("hosts/**/*.json"))), 1)

    def test_revocation_and_rollback_rejected(self):
        reg = self.register(["A", "B"])
        prior = self.auth()
        grant = self.sched()["nodeB"]["joint"][0]
        args = grant, reg, "nodeB", "B", LS.ident(), util.now()
        self.assertTrue(WP.joint_authorized(prior, *args))
        CF.save_pool("B", hosts=["nodeB"], members=[])
        current = self.auth()
        self.assertGreater(current["generation"], prior["generation"])
        self.assertFalse(WP.joint_authorized(current, *args))
        self.assertEqual(current["grants"][grant["joint"]]["hosts"], {"nodeA": "A"})
        self.assertNotIn("joint", self.sched()["nodeB"])
        with self.assertRaises(CF.ConfigError):
            JT._exchange(str(self.home), dict(op="publish", revision=prior["revision"], grants=prior["grants"]))
        self.assertEqual(self.auth(), current)
        PJ.set_compute("demo", [], "u1")
        self.assertGreater(self.auth()["generation"], current["generation"])
        self.assertEqual(self.auth()["grants"], {})

    def test_rebuilt_authority_never_reuses_generation(self):
        self.register(["A", "B"])
        PJ.set_compute("demo", ["pool:B"], "u1")
        old = self.auth()
        (self.directory / "authority").unlink()
        PJ.set_compute("demo", ["pool:A"], "u1")
        self.assertGreater(self.auth()["generation"], old["generation"])

    def test_auto_does_not_follow_new_pool_or_recreation(self):
        reg = self.register()
        rid = reg["joint"]["id"]
        self.assertEqual(reg["joint"]["pools"], ["A", "B", "C"])
        CF.save_pool("D", hosts=["nodeD"], members=["u1"])
        PJ.set_compute("demo", None, "u1")
        self.assertNotIn("nodeD", self.auth()["grants"][rid]["hosts"])
        old = self.auth()
        CF.remove_pool("B")
        self.assertGreater(self.auth()["generation"], old["generation"])
        CF.save_pool("B", hosts=["nodeB"], members=["u1"], create=True, user_root_prefix=self.prefix)
        JT.refresh(ST.snapshot())
        self.assertEqual(self.auth()["grants"][rid]["hosts"], {"nodeA": "A", "nodeC": "C"})

    def test_lost_lease_does_not_commit_or_renew(self):
        self.register()
        old = self.auth()
        (self.home / LS.FILE).unlink()
        with self.assertRaisesRegex(CF.ConfigError, "未同步"):
            PJ.set_compute("demo", [], "u1")
        self.assertEqual(PJ.compute("demo"), ["pool:A", "pool:B", "pool:C"])
        self.assertFalse(JT.projections())
        JT.refresh(ST.snapshot())
        self.assertEqual(self.auth(), old)

    def test_two_disks_deny_before_commit(self):
        self.configure(other=True)
        other = self.tmp / "other"
        other.mkdir()
        (other / "worker").symlink_to(Path(WQ.__file__).parent, target_is_directory=True)
        lease = ST.load_json_strict(self.home / LS.FILE, {})
        ST.save_json(other / LS.FILE, lease)
        PJ.put_config("other", 'id = "other"\n', owner="u1")
        PJ.set_compute("other", ["pool:C", "pool:D"], "u1")
        self.register(["A", "B"])
        JT.register("other", str(self.root), "large.txt", ["C", "D"])
        (other / LS.FILE).unlink()
        with self.assertRaisesRegex(CF.ConfigError, "未同步"):
            CF.remove_pool_member("u1", "u0")
        self.assertIn("u1", CF.pools()["A"]["members"])
        self.assertFalse(self.auth()["grants"])
        self.assertFalse(JT.projections())
        ST.save_json(other / LS.FILE, lease)
        CF.remove_pool_member("u1", "u0")
        self.assertNotIn("u1", CF.pools()["A"]["members"])
        self.assertFalse(ST.load_json_strict(Path(WP.joint_dir(str(other))) / "authority", {})["grants"])

    def test_failed_positive_publish_leaves_deny(self):
        self.register()
        old = self.auth()
        (self.root / "general.env").write_text(f'QUEUE_LOGS="{self.tmp}/outside"\n')
        with self.assertRaisesRegex(CF.ConfigError, "旧授权已失效"):
            PJ.set_compute("demo", ["pool:B"], "u1")
        self.assertGreater(self.auth()["generation"], old["generation"])
        self.assertFalse(self.auth()["grants"])
        self.assertFalse(JT.projections())

    def test_real_fences_and_unique_state(self):
        for name in ("QUEUE_STATE", "QUEUE_LOGS"):
            (self.root / "general.env").write_text(f'{name}="{self.tmp}/outside"\n')
            with self.assertRaises(CF.ConfigError):
                self.register()
        (self.root / "general.env").unlink()
        (self.root / "general.env").symlink_to(self.tmp / "outside")
        with self.assertRaises(CF.ConfigError):
            self.register()
        (self.root / "general.env").unlink()
        (self.root / "general.env").write_text((self.root / "large.env").read_text())
        self.register()
        with self.assertRaises(CF.ConfigError):
            self.register(jobs="large.txt")

    def test_host_change_and_last_consumer(self):
        reg = self.register(["A", "B"])
        old = self.auth()
        CF.remove_pool("D")
        CF.save_pool("B", hosts=["nodeD"], members=["u1"])
        self.assertGreater(self.auth()["generation"], old["generation"])
        rid = reg["joint"]["id"]
        self.assertEqual(self.auth()["grants"][rid]["hosts"], {"nodeA": "A", "nodeD": "B"})
        PJ.set_compute("demo", ["pool:A"], "u1")
        with self.assertRaisesRegex(CF.ConfigError, "没跑完"):
            CF.remove_pool("A")
        def local(_h, _cmd, stdin=""):
            req = json.loads(stdin)
            self.assertTrue(req["spec"]["items"][0]["joint_fences"])
            return 0, json.dumps(WO.run_op(req["op"], req["spec"]))
        (self.root / "general.txt").write_text("j1 | echo ok\n")
        queues = QC.ls_queues(None, "demo", host=WP.DOMAIN, ssh_fn=local)["queues"]
        self.assertEqual(queues[0]["counts"]["pending"], 1)
        CF.remove_pool("A", force=True)
        self.assertFalse(self.auth()["grants"])

    def test_legacy_registration_and_bad_version(self):
        directory = self.directory.parent
        directory.mkdir(parents=True)
        old = {"root": str(self.root), "jobs": "general.txt", "project": "demo"}
        ST.save_json(directory / "ordinary.json", old)
        with self.assertRaises(CF.ConfigError):
            self.register()
        reg = self.register(jobs="large.txt")
        self.assertEqual(len(WQ.regs(str(directory))), 1)
        reg["joint"]["version"] = 2
        header = f'{OV.REG} {WP.JOINT_KEY} {reg["joint"]["id"]}.json\n'
        self.assertFalse(OV._parse_regs(header + json.dumps(reg))["domain"])
        with self.assertRaises(ValueError):
            OV._parse_regs(header + json.dumps(reg), strict=True)

    def test_capability_and_registration_generation(self):
        reg = self.register()
        auth = self.auth()
        grant = self.sched()["nodeA"]["joint"][0]
        now = util.now()
        raw = WQ.regs(str(self.directory))[0][1]
        self.assertTrue(WP.joint_authorized(auth, grant, raw, "nodeA", "A", LS.ident(), now))
        for host, pid, holder, t in (("nodeB", "A", LS.ident(), now), ("nodeA", "B", LS.ident(), now),
                                     ("nodeA", "A", "", now), ("nodeA", "A", LS.ident(), auth["until"])):
            self.assertFalse(WP.joint_authorized(auth, grant, reg, host, pid, holder, t))
        self.snap["hosts"][0]["status"]["caps"] = [WC.DOMAIN_CAP]
        JT.refresh(self.snap)
        self.assertNotIn("nodeA", self.auth()["grants"][grant["joint"]]["hosts"])
        self.assertEqual(QC._resolve_reg(None, "demo", "domain", "general.txt")["joint_id"], reg["joint"]["id"])

    def test_transfer_checks_new_owner_scope(self):
        self.prefix = ""
        self.configure()
        add_account("u2", "user")
        CF.save_pool("B", hosts=["nodeB"], members=["u1", "u2"])
        reg = self.register()
        old = self.auth()
        PJ.set_owner("demo", "u2", "u0")
        self.assertGreater(self.auth()["generation"], old["generation"])
        self.assertEqual(self.auth()["grants"][reg["joint"]["id"]]["hosts"], {"nodeB": "B"})

    def test_missing_owner_and_admin_do_not_expand(self):
        self.assertFalse(PJ.check_compute_target("demo", "domain", joint="auto"))
        PJ.set_compute("demo", None, "u1")
        self.assertEqual(PO.joint_eligibility("demo", "auto")["pools"], ["A", "B", "C"])
        self.register()
        PJ.set_owner("demo", "u0", "u0")
        self.assertFalse(self.auth()["grants"])
        ST.save_json(PJ.root() / "demo/meta.json", {"owner": "gone"})
        with self.assertRaisesRegex(CF.ConfigError, "主人账号"):
            PO.joint_eligibility("demo", "auto")

    def test_joint_fit_order(self):
        from labmon import api
        path = self.root / "general.txt"
        path.write_text("small|true # vram=4\n")
        self.register(["A", "B"])
        self.enterContext(mock.patch.object(QC.LK.SSHLink, "op", side_effect=self.local_op))
        snap = ST.snapshot()
        for h in snap["hosts"]:
            p = h["id"][-1]
            h.update(worker_up=True, error=None)
            h["status"].update(share=dict(pool=p, admin_prio=p == "A"),
                               info=dict(gpus=[dict(uuid="card", i=0, total=48*1024)]))

        def order():
            ST.save_json(ST.state_dir() / "snapshot.json", snap)
            result = api.worker("fit", "domain", [str(self.root), path.name], project="demo", lst=True)
            return list(result["rows"][0]["fit"])
        self.assertEqual(order(), ["B", "A"])
        first = snap["hosts"][0]["status"]
        caps = first["caps"]
        first["caps"] = [c for c in caps if c != WP.HOST_PREF_CAP]
        self.assertEqual(order(), ["A", "B"])
        first["caps"] = caps
        first["share"]["owner_projects"] = ["demo"]
        self.assertEqual(order(), ["A", "B"])
        first["info"]["gpus"][0]["total"] = 1024
        self.assertEqual(order(), ["B", "A"])
