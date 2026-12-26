"""通过真实配置、快照和内存 HTTP 请求验证项目目录与清单围栏。"""
import json
from unittest.mock import patch

from labmon import agent, api, config, disk, ephemeral, labmon_agent, projects, queuectl, state, users, workerctl
from labmon.worker import ops
from tests import fixtures
from tests.sizes import MediumTest


class StorageFenceTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self, primary=True)
        self.shared = self.tmp / "shared"
        self.enterContext(patch.object(workerctl, "ssh", self.local_op))
        self.enterContext(patch.object(workerctl, "committed", return_value=""))
        self.work = self.tmp / "work"
        self.tokens = {"admin1": fixtures.make_token("admin1"),
                       "alice": fixtures.make_token("alice", "user", ("read", "project"))}
        self.admin, self.alice = [users.check({"Authorization": "Bearer " + t}, "read") for t in self.tokens.values()]
        self.cfg = f"""
[storage.shared01]
root = "{self.shared}"
[[hosts]]
id = "shared01"
storage = "shared01"
users = ["alice"]
[[hosts]]
id = "workstation01"
standalone = true
data_root = "{self.work}"
users = ["alice"]
[[hosts]]
id = "personal01"
standalone = true
owner = "alice"
users = ["alice", "admin1"]
allow_outside_root = true
data_root = "{self.tmp}/personal"
"""
        self.write_hosts(self.cfg)
        disk.set_member_dirs("alice", "shared01", "AliceLab", ["AliceOld"], who=self.admin)
        disk.set_member_dirs("admin1", "shared01", "AdminLab", who=self.admin)

    def write_hosts(self, text):
        state.write_atomic(config.hosts_file(), text.replace("[[hosts]]", '[[hosts]]\nssh = "workstation01"'))

    @staticmethod
    def local_op(h, command, stdin="", **kwargs):
        if stdin.startswith("{"):
            req = json.loads(stdin)
            return 0, json.dumps(ops.run_op(req["op"], req["spec"]))
        return 0, command

    def post(self, who, route, expected=200, **body):
        code, _, raw = fixtures.memory_request("/api/" + route, self.tokens[who.name], body=body)
        self.assertEqual(code, expected, raw)
        return json.loads(raw)

    def test_member_dirs_on_config_and_snapshot(self):
        text = 'id = "demo"\n[[hosts]]\nid = "shared01"\n'
        h = config.load(self.tmp / "monitor.toml", text=text, owner="alice")["hosts"][0]
        for hc in (h, fixtures.host_entry(h)):
            for who, member in ((self.admin, "AdminLab"), (self.alice, "AliceLab")):
                own = self.shared / member
                queuectl.check_user_root_fence(who, str(own / "projects/demo"), host_cfg=hc)
                for bad in ("", "projects/demo", "datasets/demo", "weights/demo", "envs/demo",
                            "bob/projects/demo", member, member + "/projects", member + "/tmp"):
                    with self.assertRaises(queuectl.QueueError, msg=bad) as err:
                        queuectl.check_user_root_fence(who, str(self.shared / bad), host_cfg=hc, require_child=True)
                    self.assertEqual(err.exception.code, 403)

    def test_http_init_new_register_add(self):
        self.post(self.admin, "project/init", 403, host="personal01", name="demoadmin1")
        for who, host, base in (
            (self.admin, "shared01", self.shared / "AdminLab"),
            (self.alice, "shared01", self.shared / "AliceLab"),
            (self.admin, "workstation01", self.work / "users/admin1"),
            (self.alice, "workstation01", self.work / "users/alice"),
            (self.alice, "personal01", self.tmp / "personal/users/alice"),
        ):
            with self.subTest(host=host, user=who.name):
                pid = "demo" + who.name
                if not projects.cfg_file(pid).exists():
                    projects.put_config(pid, f'id = "{pid}"\n', owner=who.name)
                root = base / "projects" / pid
                state.save_json(state.state_dir() / "snapshot.json", {"regs": []})
                result = self.post(who, "project/init", host=host, name=pid)
                self.assertEqual(result["rc"], 0, result)
                self.assertIn(str(root), result["out"])
                self.assertIn("$LABMON_PUBLIC/{datasets,weights,envs}", result["out"])
                self.assertIn("$LABMON_SHARED", result["out"])
                row = next(h for h in api.hosts(who)["hosts"] if h["id"] == host)
                self.assertEqual(row["project_root"], str(root.parent))
                self.assertEqual(row["public_root"], str(self.shared if host == "shared01" else base.parent.parent))
                root.mkdir(parents=True)
                body = dict(host=host, project=pid, jobs="jobs.txt")
                with patch.object(workerctl, "run_out", return_value=(0, "")) as run:
                    new = self.post(who, "queue/new", **body)
                    self.assertEqual(new["root"], str(root))
                    self.assertTrue(run.call_args.kwargs["user_fence_child"])
                self.post(who, "queue/add", **body, line="train | echo demo")
                self.assertIn("train", (root / "jobs.txt").read_text())
                self.post(who, "queue/new", 403, **body, root=str(base))

    def test_ephemeral_workspace_new_and_register(self):
        projects.put_config("demo", 'id = "demo"\n', owner="alice")
        root = self.tmp / "workspace"
        root.mkdir()
        h = ephemeral._agent_host_cfg({"host_id": "vm1", "project": "demo", "data_root": str(self.work)})

        def dispatch(hid, op, payload, **kwargs):
            self.assertEqual(hid, "vm1")
            if op == "worker_cmd":
                self.assertEqual(payload["sub"], "add")
                self.assertEqual(payload["args"][0], str(root))
                return {"ok": True, "rc": 0, "out": ""}
            return {"ok": True, "data": ops.run_op(op, payload)}

        with patch.object(ephemeral, "active_agent_host", side_effect=lambda hid: h if hid == "vm1" else None), \
                patch.object(agent, "dispatch", side_effect=dispatch) as calls:
            queuectl.new_queue(self.alice, "demo", "vm1", "q.txt", root=str(root), snap={"regs": []})
            self.assertEqual([c.args[1] for c in calls.call_args_list], ["queue_new", "worker_cmd"])
        self.assertTrue((root / "q.txt").is_file())
        self.assertIn(str(self.work / "runs"), (root / "q.env").read_text())
        for bad in ("../other", ".ssh", "bad\nname"):
            self.assertTrue(workerctl._check_standalone_root(h, str(root / bad), who=self.alice))
        fixed = workerctl.host_conf("workstation01")
        self.assertTrue(workerctl._check_standalone_root(fixed, str(root), who=self.admin))

    def test_admin_reads_owner_manages_registered_member_queues(self):
        self.tokens["bob"] = fixtures.make_token("bob", "user", ("read", "project"))
        bob = users.check({"Authorization": "Bearer " + self.tokens["bob"]}, "read")
        self.write_hosts(self.cfg.replace('users = ["alice"]', 'users = ["alice", "bob"]'))
        disk.set_member_dirs("bob", "shared01", "BobLab", who=self.admin)
        for pid, owner in (("p-bob", "bob"), ("mine", "admin1")):
            projects.put_config(pid, f'id = "{pid}"\n', owner=owner)
        for host, base, admin_base in (("shared01", self.shared / "BobLab", self.shared / "AdminLab"),
                                       ("workstation01", self.work / "users/bob", self.work / "users/admin1")):
            with self.subTest(host=host):
                root = base / "projects/p-bob"
                root.mkdir(parents=True)
                jobs = root / "jobs.txt"
                jobs.write_text("")
                body = dict(host=host, project="p-bob", jobs=jobs.name)
                args = [str(root), jobs.name]
                reg = dict(host=host, standalone=host == "workstation01", queues=[dict(body, root=str(root))])
                state.save_json(state.state_dir() / "snapshot.json", {"regs": [reg]})
                self.post(self.admin, "queue/new", 403, project="mine", host=host, jobs="new.txt", root=str(root))
                self.post(self.admin, "worker/add", 403, project="mine", host=host, args=[str(root), "new.txt"])
                url = "/api/queue/ls?project=p-bob"
                self.assertEqual(fixtures.memory_request(url, self.tokens["alice"])[0], 403)
                self.post(self.alice, "queue/add", 403, **body, line="bad | echo bad")
                self.assertEqual(jobs.read_text(), "")
                with self.assertRaises(queuectl.QueueError) as denied:
                    queuectl.ls_queues(self.alice, "p-bob")
                self.assertEqual(denied.exception.code, 403)
                listed = queuectl.ls_queues(self.admin, "p-bob")
                self.assertEqual([q["root"] for q in listed["queues"]], [str(root)])
                self.assertEqual(fixtures.memory_request(url, self.tokens["admin1"])[0], 200)
                log_url = f"/api/queue/log?project=p-bob&host={host}&jobs=jobs.txt&job=train"
                with patch.object(queuectl, "_run_remote", return_value={"lines": ["ok"]}) as remote:
                    self.assertEqual(fixtures.memory_request(log_url, self.tokens["alice"])[0], 403)
                    self.assertEqual(fixtures.memory_request(log_url, self.tokens["admin1"])[0], 200)
                    self.assertEqual(remote.call_args.args[3]["user_fence"], str(root.parent))
                self.post(self.admin, "queue/add", 403, **body, line="bad | echo bad")
                self.assertEqual(jobs.read_text(), "")
                self.post(bob, "queue/add", **body, line="train | echo demo")
                self.assertIn("train", jobs.read_text())
                with patch.object(workerctl, "run_out", return_value=(0, "")) as run:
                    self.post(self.admin, "worker/fit", 403, project="p-bob", host=host, args=args, list=True)
                    run.assert_not_called()
                    self.post(bob, "worker/fit", project="p-bob", host=host, args=args, list=True)
                    self.assertEqual(run.call_args.kwargs["user_fence"], str(root.parent))
                    self.post(self.admin, "worker/fit", 403, project="p-bob", host=host, args=[str(root), "new.txt"], list=True)
                reg["queues"][0]["root"] = str(admin_base / "projects/p-bob")
                state.save_json(state.state_dir() / "snapshot.json", {"regs": [reg]})
                with patch.object(queuectl, "_run_remote") as remote:
                    self.assertEqual(fixtures.memory_request(url, self.tokens["admin1"])[0], 403)
                    self.assertEqual(fixtures.memory_request(log_url, self.tokens["admin1"])[0], 403)
                    self.post(self.admin, "queue/add", 403, **body, line="bad | echo bad")
                    remote.assert_not_called()

    def test_alias_existing_only(self):
        projects.put_config("demo", 'id = "demo"\n', owner="alice")
        old = self.shared / "AliceOld/projects/demo"
        old.mkdir(parents=True)
        (old / "old.txt").write_text("")
        (old / "old.env").write_text("MODEL_TAG=demo\n")
        body = dict(project="demo", host="shared01", jobs="old.txt")
        reg = dict(host="shared01", home=str(self.shared / "labmon"), queues=[dict(body, root=str(old))])
        state.save_json(state.state_dir() / "snapshot.json", {"regs": [reg]})
        self.post(self.alice, "queue/add", **body, line="train | echo demo")
        self.post(self.alice, "queue/new", 403, **body, root=str(old))
        self.post(self.alice, "project/init", host="shared01", name="demo")
        (self.shared / "AliceLab/projects/demo").mkdir(parents=True)
        with patch.object(workerctl, "run_out", return_value=(0, "")):
            new = self.post(self.alice, "queue/new", env_from="shared01:old.txt", **body)
        self.assertEqual(new["root"], str(self.shared / "AliceLab/projects/demo"))
        self.assertIn("MODEL_TAG=demo", (self.shared / "AliceLab/projects/demo/old.env").read_text())
        disk.set_member_dirs("alice", "shared01", "AliceLab", who=self.admin)
        self.post(self.alice, "queue/add", 403, **body, root=str(old), line="extra | echo demo")

    def test_private_owner_and_guest(self):
        for who in (self.admin, self.alice):
            pid = "demo" + who.name
            projects.put_config(pid, f'id = "{pid}"\n', owner=who.name)
        outside = str(self.tmp / "repo")
        queuectl.check_user_root_fence(self.alice, outside, hid="personal01")
        for who, host, bad in ((self.admin, "personal01", outside), (self.admin, "personal01", "personal/users/alice/projects/demo"),
                               (self.admin, "workstation01", "work/users/alice/projects/demo"),
                               (self.alice, "workstation01", "work/users/admin1/projects/demo"),
                               (self.alice, "personal01", "personal/users/alice")):
            with self.assertRaises(queuectl.QueueError):
                api.worker("add", host, [str(self.tmp / bad), "jobs.txt"], project="demo" + who.name, who=who)

    def test_registered_work_root_requires_same_host_and_owner(self):
        projects.put_config("demo", 'id = "demo"\n', owner="alice")
        old = str(self.work / "projects/demo")
        reg = dict(host="workstation01", standalone=True, queues=[dict(project="demo", root=old, jobs="old.txt")])
        state.save_json(state.state_dir() / "snapshot.json", {"regs": [reg]})
        queuectl.check_user_root_fence(self.alice, old, hid="workstation01", project="demo")
        for who, root in ((self.admin, old), (self.alice, old + "2")):
            with self.assertRaises(queuectl.QueueError):
                queuectl.check_user_root_fence(who, root, hid="workstation01", project="demo")
        for change in ({"host": "personal01"}, {"stale": True}, {"standalone": False}):
            with self.assertRaises(queuectl.QueueError):
                queuectl.check_user_root_fence(self.alice, old, hid="workstation01", project="demo",
                                               snap={"regs": [{**reg, **change}]})

    def test_named_pool_binding_and_old_shared_subdirectory(self):
        self.write_hosts(self.cfg + f"""
[pools.compute]
hosts = ["shared01"]
members = ["alice"]
user_root_prefix = "{self.shared}/{{disk_dir}}"
""")
        pool = config.pools()["compute"]
        for who, directory in ((self.admin, "AdminLab"), (self.alice, "AliceLab")):
            base = self.shared / directory / "projects"
            self.assertEqual(queuectl.project_layout(who, pool_cfg=pool).base(), str(base))
            standard = dict(pool, user_root_prefix=str(self.shared / "{user}/projects"))
            self.assertEqual(queuectl.project_layout(who, pool_cfg=standard).base(), str(base))
            self.assertEqual(queuectl.check_user_root_fence(who, str(base / "demo"), pool), (str(base), True))
            with self.assertRaises(queuectl.QueueError):
                queuectl.check_user_root_fence(who, str(self.shared / "projects/demo"), pool)
        self.write_hosts(f"""
[[hosts]]
id = "shared01"
shared = ["{self.shared}"]
data_root = "{self.shared}/sub"
""")
        queuectl.check_user_root_fence(self.admin, str(self.shared / "sub/projects/demo"), hid="shared01", require_child=True)
        h, = config.all_hosts()
        h["user_root_prefix"] = str(self.shared / "team/{user_lower}/work")
        self.assertEqual(queuectl.project_layout(self.alice, host_cfg=h).base(), str(self.shared / "team/alice/work/projects"))

    def test_registered_root_symlink_and_foreign_registration(self):
        projects.put_config("demo", 'id = "demo"\n', owner="admin1")
        other = self.shared / "AliceLab/projects/demo"
        other.mkdir(parents=True)
        (other / "jobs.txt").write_text("")
        own = self.shared / "AdminLab/projects/demo"
        own.parent.mkdir(parents=True)
        own.symlink_to(other, target_is_directory=True)
        body = dict(host="shared01", project="demo", jobs="jobs.txt")
        self.post(self.admin, "worker/add", 403, host="shared01", project="demo", args=[str(other), "jobs.txt"])
        for root in (own, other, self.shared / "projects/demo"):
            reg = dict(host="shared01", home=str(self.shared / "labmon"), queues=[dict(body, root=str(root))])
            state.save_json(state.state_dir() / "snapshot.json", {"regs": [reg]})
            self.post(self.admin, "queue/add", 403, **body, line="train | echo demo")
            self.post(self.admin, "queue/new", 403, **body, root=str(root))
        self.assertEqual((other / "jobs.txt").read_text(), "")

    def test_agent_project_init_output(self):
        self.write_hosts(self.cfg.replace('id = "workstation01"', 'id = "workstation01"\ntransport = "agent"'))
        client = labmon_agent.LabmonAgent(["https://board.invalid"], "workstation01", "demo", data_root=str(self.work))

        def dispatch(hid, op, payload, **kwargs):
            self.assertEqual((hid, op), ("workstation01", "project_init"))
            return client._op_project_init(payload)

        with patch.object(agent, "dispatch", side_effect=dispatch):
            rc, out = workerctl.project_init("workstation01", None, who=self.alice)
        self.assertEqual(rc, 0, out)
        self.assertIn(str(self.work / "users/alice/projects"), out)
        self.assertIn(f"{self.work}/{{envs,datasets,weights}}", out)
        self.assertIn("$LABMON_PUBLIC/{datasets,weights,envs}", out)
        self.assertIn("$LABMON_SHARED 为空", out)

    def test_agent_project_base_and_links(self):
        agent = labmon_agent.LabmonAgent(["https://board.invalid"], "workstation01", "demo", data_root=str(self.work))
        base = queuectl.project_layout(self.alice, hid="workstation01").base()
        request = {"proj_base": base, "name": "demo"}
        result = agent._op_project_init(request)
        self.assertTrue(result["ok"], result)
        self.assertTrue((self.work / "users/alice/projects/demo/code").is_dir())
        self.assertIn(f"{self.work}/{{envs,datasets,weights}}", result["out"])
        link = self.work / "users/admin1"
        link.symlink_to(self.work / "users/alice", target_is_directory=True)
        admin_base = queuectl.project_layout(self.admin, hid="workstation01").base()
        result = agent._op_project_init({"proj_base": admin_base, "name": "other"})
        self.assertFalse(result["ok"])
        self.assertFalse((self.work / "users/alice/projects/other").exists())
        result = ops.run_op("queue_new", dict(root=admin_base + "/demo", user_fence=admin_base,
                                             user_fence_child=True, jobs="jobs.txt"))
        self.assertEqual(result["code"], 403)

    def test_unbound_account_and_uid_change(self):
        disk.set_member_dirs("alice", "shared01", None, who=self.admin)
        expected = self.shared / "alice/projects"
        self.assertEqual(queuectl.project_layout(self.alice, host_cfg=config.all_hosts()[0]).base(), str(expected))
        queuectl.check_user_root_fence(self.alice, str(expected / "demo"), hid="shared01", require_child=True)
        disk.set_member_dirs("alice", "shared01", "AliceLab", who=self.admin)
        with users._edit() as accounts:
            accounts["users"]["alice"]["uid"] = "new-generation"
        for path in ("AliceLab/projects/demo", "alice/projects/demo"):
            with self.assertRaises(queuectl.QueueError):
                queuectl.check_user_root_fence(self.alice, str(self.shared / path), hid="shared01")
        self.post(self.alice, "project/init", 403, host="shared01", name="demo")
        row = next(h for h in api.hosts(self.alice)["hosts"] if h["id"] == "shared01")
        self.assertEqual(row["project_root"], "")
        self.assertEqual(row["public_root"], str(self.shared))
