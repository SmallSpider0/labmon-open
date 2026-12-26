"""联合清单底座。临时共享盘上运行真实登记程序，代办连接只在本机执行。"""
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

from labmon import config as CF, disk as DK, joint as JT, lease as LS, overview as OV, pool as PO
from labmon import projects as PJ, queuectl as QC, state as ST, users as U, util, workerctl as W
from labmon.worker import common as WC, ops as WO, pure as WP, queue as WQ
from tests.fixtures import add_account, isolated, make_token
from tests.sizes import LargeTest, SmallTest


class JointBase:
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

    def configure(self, other=False, suffix=""):
        rows = []
        for p in "ABCD":
            disk = self.tmp / "other" if other and p in "CD" else self.home
            rows.append(f'[[hosts]]\nid="node{p}"\nssh="node{p}.invalid"\nshare_host=true\n'
                        f'data_root="{self.tmp}"\nworker_home="{disk}"\n')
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
        self.enterContext(mock.patch.object(W, "via", return_value={"python": sys.executable, "worker_home": str(self.home)}))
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
            with self.assertRaisesRegex(QC.QueueError, "暂未开放"):
                QC._resolve_env_source(None, "demo", "general.txt", root=str(self.root), snap=snap)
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

        def lose_publish(home, req):
            reply = exchange(home, req)
            if req["op"] == "publish":
                raise subprocess.TimeoutExpired("publish", LS.TIMEOUT)
            return reply

        return mock.patch.object(JT, "_exchange", side_effect=lose_publish)

    def test_first_publish_and_holder_boundary(self):
        with self.lose_publish():
            with self.assertRaises(subprocess.TimeoutExpired):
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

    def test_full_page_and_timeline(self):
        hosts, _ = self.projections(125)
        self.snap["pool"] = data = PO.tick(hosts, [], util.now())
        self.assertEqual(data["unique_queued"], 130)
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
        with self.assertRaisesRegex(QC.QueueError, "暂未开放"):
            QC._resolve_reg(None, "demo", "domain", "general.txt")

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
