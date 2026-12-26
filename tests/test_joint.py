"""联合清单底座。临时共享盘上运行真实登记程序，代办连接只在本机执行。"""
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

from labmon import config as CF, joint as JT, lease as LS, overview as OV, pool as PO
from labmon import projects as PJ, queuectl as QC, state as ST, util, workerctl as W
from labmon.worker import common as WC, ops as WO, pure as WP, queue as WQ
from tests.fixtures import add_account, isolated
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
