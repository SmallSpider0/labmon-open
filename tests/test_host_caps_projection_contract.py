"""#990 配置、快照与可见主机投影契约。仅使用隔离的合成数据。"""
from copy import deepcopy
from http.client import parse_headers
from io import BytesIO
import json
from threading import Event
from types import MappingProxyType, SimpleNamespace
from typing import get_type_hints, is_typeddict
from unittest.mock import patch

from labmon import caps as CP, config as CF, ephemeral as EP, overview as OV
from labmon import projects as PJ, records, serve, state, users as U
from labmon.worker.pure import consumes
from tests import fixtures
from tests.sizes import MediumTest

T = 1_790_000_000
HOSTS = """
[[hosts]]
id = "cluster"
ssh = "u@192.0.2.1"
platform_kind = "scm"
worker_home = "/shared/custom"
users = ["reader"]
[[hosts]]
id = "pool-node"
ssh = "u@192.0.2.2"
platform_kind = "scm"
[pools.blue]
hosts = ["pool-node"]
members = ["reader"]
[[hosts]]
id = "local-ssh"
ssh = "u@192.0.2.3"
standalone = true
[[hosts]]
id = "outbound"
transport = "agent"
[[hosts]]
id = "owner-only"
ssh = "u@192.0.2.4"
owner = "owner"
[[hosts]]
id = "shared"
transport = "agent"
owner = "owner"
users = ["reader", "boss"]
[[fleet.servers]]
id = "member"
ssh = "u@192.0.2.5"
holder = "owner"
"""


class HostProjectionTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, reset_overview=True)
        for name in ("boss", "reader", "owner"):
            fixtures.add_account(name, "admin" if name == "boss" else "user", t=T)
        state.write_atomic(CF.hosts_file(), HOSTS)
        for pid, name in (("mine", "reader"), ("other", "owner")):
            PJ.put_config(pid, f'id = "{pid}"\n', owner=name)
        self.boss = U.Ident("boss", "admin", frozenset({"read"}), "token", "a")
        self.reader = U.Ident("reader", "user", frozenset({"read"}), "token", "b")
        self.cfg = {h["id"]: CF.host_defaults(h) for h in CF.user_hosts()}

    def test_real_caps_matrix(self):
        expected = {
            "cluster": ("public", "ssh", "shared", None),
            "pool-node": ("public", "ssh", "shared", "blue"),
            "member": ("member_auto", "ssh", "shared", None),
            "owner-only": ("personal", "ssh", "local", None),
            "shared": ("owner_shared", "agent", "local", None),
            "local-ssh": ("public", "ssh", "local", None),
            "outbound": ("public", "agent", "local", None),
        }
        self.assertEqual(set(self.cfg), set(expected))
        pools = CF.pools()
        for hid, h in self.cfg.items():
            with self.subTest(host=hid):
                self.assertFalse(h.keys() - CP.HostConfig.__annotations__.keys())
                c = CP.host_caps(h)
                self.assertEqual((c.tenancy, c.link, c.home[0], c.pool), expected[hid])
                for st in (None, fixtures.fake_status(host=hid)):
                    e = fixtures.host_entry(h, st, now=T)
                    self.assertEqual(CP.caps_of_entry(e), c)
                    # 显式池表强制重新推导。组员快照的来源标志保存在 caps.source。
                    self.assertEqual(CP.caps_of_entry(e, pool_map=pools), c)
                    self.assertEqual((CF.host_kind(e), CF.host_owner(e)), (CF.host_kind(h), CF.host_owner(h)))
                    self.assertFalse(e.keys() - CP.HostEntry.__annotations__.keys())
                    self.assertNotIn("users", e)
                    self.assertEqual(CP.caps_of_entry(U._clean_host(e, set(), lite=True)), c)

    def test_legacy_member_snapshot(self):
        cfg = self.cfg["member"]
        original = fixtures.host_entry(cfg, None, now=T)
        self.assertEqual((original["member_account"], original["member_holder"], original["host_kind"]),
                         ("owner", "owner", "personal"))
        owner = U.Ident("owner", "user", frozenset(), "session", "")
        for removed in (False, True):
            if removed:
                state.write_atomic(CF.hosts_file(), HOSTS.split("[[fleet.servers]]")[0])
                self.assertNotIn("member", {h["id"] for h in CF.user_hosts()})
            for missing in ("caps", "source"):
                with self.subTest(removed=removed, missing=missing):
                    e = deepcopy(original)
                    if missing == "caps":
                        del e["caps"]
                    else:
                        del e["caps"]["source"]
                    self.assertEqual(CP.caps_of_entry(e), CP.host_caps(cfg))
                    self.assertEqual(CF.member_owner(e), "owner")
                    snap = {"hosts": [e], "projects": [{"id": pid, "lanes": [{"host": "member"}]}
                                                       for pid in ("mine", "other")]}
                    for who in (self.boss, self.reader):
                        self.assertEqual(U.view(who, snap)["hosts"], [])
                    view, = U.view(owner, snap)["hosts"]
                    self.assertEqual(CP.caps_of_entry(view), CP.host_caps(cfg))
        for marker in ({"member_holder": "owner"}, {"member_account": "owner"}, {"host_kind": "member"}):
            self.assertEqual(CP.caps_of_entry(marker).source, "member")

    def test_explicit_pool_map(self):
        entry = fixtures.host_entry(self.cfg["pool-node"], None, now=T)
        entry["pool_id"] = "blue"
        for pid in (None, "green", "blue"):
            with self.subTest(pool=pid):
                pm = {pid: dict(CF.pools()["blue"], id=pid)} if pid else {}
                self.assertEqual(CP.caps_of_entry(entry, pool_map=pm).pool, pid)
                self.assertEqual(CP.caps_of_entry(entry).pool, "blue")

    def test_projected_shared_home(self):
        entry = fixtures.host_entry(self.cfg["cluster"], None, now=T)
        view = U._clean_host(entry, set())
        self.assertNotIn("worker_home", view)
        self.assertEqual(CP.caps_of_entry(view, pool_map={}).home, ("shared", "/shared/custom"))
        for home in (["local", "cluster"], ["shared", None], ["shared"], "shared"):
            bad = dict(view, caps={"home": home}, data_root="/fallback")
            self.assertEqual(CP.caps_of_entry(bad, pool_map={}).home, ("shared", "/fallback/labmon"))

    def test_pool_revoked_with_public_lane(self):
        entry = fixtures.host_entry(self.cfg["pool-node"], fixtures.fake_status(host="pool-node"), now=T)
        entry.update(pool_id="blue", pool_label="旧池", pool_exclusive=True)
        CP.attach_caps(entry)
        snap = {"hosts": [entry], "projects": [{"id": "mine", "lanes": [{"host": "pool-node"}]}]}
        original = deepcopy(snap)
        self.assertIn("池·旧池", str(U.view(self.reader, snap)["hosts"]))
        state.write_atomic(CF.hosts_file(), HOSTS.replace('members = ["reader"]', 'members = ["owner"]'))
        self.assertFalse(U.may_host(self.reader, "pool-node"))
        for lite in (True, False):
            view, = U.view(self.reader, snap, lite=lite)["hosts"]
            self.assertFalse({"pool_id", "pool_label", "pool_exclusive"} & view.keys())
            self.assertIsNone(view["caps"]["pool"])
            self.assertEqual(view["tags"], CP.host_tags(CP.caps_of_entry(view), runtime=CP.host_runtime(view)))
            self.assertNotIn("旧池", str(view))
            self.assertNotIn("blue", str(view))
        self.assertEqual(snap, original)

    def test_ephemeral_constructors(self):
        base = dict(project="mine", started_at=T - 10, accel="L4", label="临时机")
        EP.push(dict(base, host_id="colab-p", instance_id="i-p", jobs=[]), t=T)
        EP.register_agent(dict(base, host_id="colab-a", instance_id="i-a",
                               data_root="/tmp/unit", worker_home="/tmp/unit/w"), who="reader", t=T)
        entries, ended = EP.overview_hosts([{"id": "mine"}], {}, {}, T + 1)
        self.assertEqual(ended, [])
        self.assertEqual({e["id"] for e in entries}, {"colab-p", "colab-a"})
        # 推模式没有常驻配置，取真实心跳记录的 host_id，补上构造器赋予的临时机标志。
        recs = {r["host_id"]: r for r in EP.tick(T + 1)}
        configs = {"colab-p": dict(recs["colab-p"], ephemeral=True), "colab-a": EP.active_agent_host("colab-a", T + 1)}
        self.assertFalse(configs["colab-a"].keys() - CP.HostConfig.__annotations__.keys())
        for e in entries:
            hid = e["id"]
            c = CP.host_caps(configs[hid])
            self.assertEqual((c.source, c.link, c.home), ("ephemeral", "agent" if hid == "colab-a" else "push", ("ephemeral", hid)))
            self.assertEqual(CP.caps_of_entry(e), c)
            self.assertEqual(CP.caps_of_entry(e, pool_map={}), c)
            closed = EP._ended_entry(recs[hid], {"mine"})
            self.assertEqual(CP.caps_of_entry(closed), c)
            self.assertFalse(e.keys() - CP.HostEntry.__annotations__.keys())
            ended_snap = {"ephemeral_ended": [dict(closed, internal_token="内部字段")]}
            self.assertEqual(U.view(self.reader, ended_snap)["ephemeral_ended"], [closed])
            self.assertEqual(U.view(self.boss, ended_snap)["ephemeral_ended"], [])
        snap = {"hosts": entries, "projects": [{"id": "other", "lanes": [{"host": "colab-a"}]}]}
        self.assertFalse(U.view(self.boss, snap)["hosts"])
        self.assertFalse(U.view(U.Ident("owner", "user", frozenset(), "session", ""), snap)["hosts"])
        self.assertEqual(len(U.view(self.reader, snap)["hosts"]), 2)

    def test_host_list_ephemeral_caps(self):
        EP.push(dict(project="mine", host_id="colab-p", instance_id="unit", started_at=T - 10, jobs=[]), t=T)
        entries, _ = EP.overview_hosts([{"id": "mine"}], {}, {}, T + 1)
        entries[0]["caps"]["internal_token"] = "内部字段"
        state.save_json(state.state_dir() / "snapshot.json", {"hosts": entries})
        for name, role in (("boss", "admin"), ("reader", "user")):
            token = fixtures.make_token(name, role, ("read",))
            code, _, data = self._get("/api/hosts", token)
            self.assertEqual(code, 200)
            self.assertNotIn("内部字段", json.dumps(data, ensure_ascii=False))
            expected = [] if role == "admin" else ["colab-p"]
            self.assertEqual([h["id"] for h in data["ephemeral_hosts"]], expected)
            self.assertNotIn("owner-only", json.dumps(data))

    def test_visibility_one_pass(self):
        hosts = [fixtures.host_entry(dict(self.cfg["cluster"], id=f"node-{i}"), None, now=T) for i in range(50)]
        for who in (self.boss, self.reader):
            with patch.object(CP, "caps_of_entry", wraps=CP.caps_of_entry) as derive:
                U._view_scope(who, {"hosts": hosts})
                self.assertLessEqual(derive.call_count, len(hosts))

    def _snapshot(self):
        hosts = []
        for hid, h in self.cfg.items():
            st = fixtures.fake_status(host=hid, t=T, shared_scope={"blue": ["other"]},
                                      running=[fixtures.running_job("same", "other", pid=7, cmd="内部任务"),
                                               fixtures.running_job("same", "mine", pid=8)],
                                      gpu_procs=[{"owner": "job", "job": "same", "pid": 7, "uuid": "gpu"}])
            e = fixtures.host_entry(h, st, now=T)
            OV._annotate(e, h, [], {}, {}, T)
            self.assertTrue(e["series"])
            hosts.append(e)
        return {"generated": T, "hosts": hosts, "projects": [{"id": "mine", "lanes": [{"host": "shared", "root": "/old"}],
                                                             "compute": {"hosts": ["shared"], "configured": ["shared"]}}],
                "sched": {"projects": [{"id": "mine", "paused": {"hosts": ["shared"], "by": {"shared": "reader"}}}]},
                "regs": [{"host": "shared", "queues": [{"project": "mine"}]}],
                "occ": {hid: [{"p": "other", "n": "same", "st": "run"}] for hid in self.cfg}}

    def test_host_allowlist_and_dual_order(self):
        for order in ((self.boss, self.reader), (self.reader, self.boss)):
            snap = self._snapshot()
            for h in snap["hosts"]:
                h.update(users=["禁止透传"], ssh_key_fp="禁止透传", credential_path="/禁止透传", internal_token="禁止透传",
                         private_path="/禁止透传", host_metadata={"raw": "禁止透传"})
                h["status"]["future_secret"] = "禁止透传"
                h["caps"]["future_secret"] = "禁止透传"
                h["platform"] = {"job": "轮次", "credential_path": "禁止透传"}
            original = deepcopy(snap)
            for who in order:
                admin = who.role == "admin"
                for lite in (False, True):
                    out = U.view(who, snap, lite=lite)
                    self.assertNotIn("禁止透传", json.dumps(out, ensure_ascii=False))
                    by = {e["id"]: e for e in out["hosts"]}
                    self.assertEqual(set(by), {"cluster", "pool-node", "shared"} | ({"local-ssh", "outbound"} if admin else set()))
                    for hid, entry in by.items():
                        self.assertFalse(entry.keys() - U.HostView.__annotations__.keys())
                        detail = admin and hid != "shared"
                        self.assertEqual(entry["status"]["running"][0].get("cmd"), "内部任务" if detail else None)
                        self.assertEqual(entry["status"]["gpu_procs"][0]["owner"], "job" if detail else "other_job")
                        self.assertNotIn("shared_scope", entry["status"])
                        self.assertEqual("series" in entry, not lite)
                        self.assertEqual(CP.caps_of_entry(entry), CP.host_caps(self.cfg[hid]))
                    self.assertEqual(out["occ"], U.view_occ(who, snap)["occ"])
                    self.assertEqual(snap, original)
            self.assertFalse(U.can_manage_host(self.boss, self.cfg["shared"]))
            self.assertFalse(U.may_host(self.boss, "owner-only"))
            self.assertIsNone(U.check_host_feature("owner-only", "pool_join", who=self.boss, snap=snap))
            self.assertIsNotNone(U.check_host_feature("local-ssh", "pool_join", who=self.boss, snap=snap))

    def test_shared_consumer_scope(self):
        st = fixtures.fake_status(shared_pools=["blue"], shared_scope={"blue": ["other"]},
                                  shared_lists=[{"pool": "blue", "project": "other", "root": "/other", "jobs": "q"}],
                                  waiting=[fixtures.waiting_job("hidden", "other", root="/other", queue="q")])
        entry = fixtures.host_entry(self.cfg["cluster"], st, now=T)
        self.assertTrue(consumes(entry["status"], "blue", "other"))
        self.assertFalse(consumes(entry["status"], "blue", "mine"))
        for pools, expected in (({"blue"}, "blue"), (set(), True)):
            view = U._clean_host(entry, {"mine"}, vis_pools=pools)
            self.assertEqual(view["status"]["waiting"][0]["shared"], expected)
            self.assertNotIn("/other", json.dumps(view))
            self.assertNotIn("shared_scope", view["status"])
        self.assertTrue(consumes(entry["status"], "blue", "other"))

    def _get(self, path, token, etag=None):
        """经真实路由、鉴权、响应缓存与条件请求处理，只用内存流代替网络连接。"""
        req = object.__new__(serve.Handler)
        req.server = SimpleNamespace(entry="lan", dport=80, hosts={("localhost", 80)},
                                     board=SimpleNamespace(shutdown_ev=Event(), min_client_commit=None,
                                                           projects={pid: serve.Project(pid) for pid in ("mine", "other")}))
        req.command, req.path, req.request_version = "GET", path, "HTTP/1.1"
        req.headers = {"Host": "localhost", "Authorization": "Bearer " + token, "If-None-Match": etag}
        req.log_request = lambda *args: None
        req.wfile = BytesIO()
        req.do_GET()
        req.wfile.seek(0)
        code = int(req.wfile.readline().split()[1])
        tag = parse_headers(req.wfile).get("ETag")
        raw = req.wfile.read()
        return code, tag, json.loads(raw) if raw else None

    def test_dual_order_cache_and_same_name_scopes(self):
        snap = self._snapshot()
        boss = fixtures.make_token("boss", "admin", ("read",))
        reader = fixtures.make_token("reader", "user", ("read",))
        other_reader = fixtures.make_token("reader", "user", ("read",))
        writer = fixtures.make_token("reader", "user", ("project",))
        records.log_events([{"kind": "host_down", "host": h, "msg": h} for h in self.cfg], T)
        for first, second in ((boss, reader), (reader, boss)):
            state.save_json(state.state_dir() / "snapshot.json", snap)
            for path in ("/overview.json", "/api/overview/occ.json", "/records.json?cats=1&view=alerts"):
                previous = None
                for token in (first, second):
                    code, tag, data = self._get(path, token, previous)
                    self.assertEqual(code, 200)
                    self.assertNotEqual(tag, previous)
                    self.assertEqual(self._get(path, token, tag), (304, tag, None))
                    self.assertNotIn("owner-only", json.dumps(data))
                    if "rows" in data:
                        n = 5 if token == boss else 3
                        links = [r for r in data["rows"] if r["kind"] == "host_down"]
                        self.assertEqual((len(links), data["cats"]["link"]), (n, n))
                        self.assertEqual(data["views"]["alerts"], len(data["rows"]))
                    if token == reader:
                        self.assertEqual(self._get(path, other_reader, tag), (304, tag, None))
                        if path == "/overview.json":
                            # 项目写权限改变个人池动作，不能扩大主机可见范围。
                            code, write_tag, writable = self._get(path, writer, tag)
                            self.assertEqual(code, 200)
                            self.assertNotEqual(write_tag, tag)
                            self.assertEqual(writable["hosts"], data["hosts"])
                            self.assertFalse(data["colab_pools"][0]["actions"]["edit_config"]["allowed"])
                            self.assertTrue(writable["colab_pools"][0]["actions"]["edit_config"]["allowed"])
                            self.assertEqual(self._get(path, writer, write_tag), (304, write_tag, None))
                            self.assertEqual(self._get(path, reader, tag), (304, tag, None))
                        else:
                            self.assertEqual(self._get(path, writer, tag), (304, tag, None))
                    previous = tag

    def test_overview_timeline_etag_after_rebuild(self):
        path = "/overview.json"
        token = fixtures.make_token("reader", "user", ("read",))
        snap = self._snapshot()
        f = state.state_dir() / "snapshot.json"
        state.save_json(f, snap)
        code, tag, data = self._get(path, token)
        self.assertEqual(code, 200)
        self.assertEqual(data["colab_pools"][0]["timeline"]["now"], T)
        # 同一份快照重新落盘，强制重建，避免缓存命中掩盖投影漂移。
        state.save_json(f, snap)
        with patch.object(U, "view", wraps=U.view) as build:
            self.assertEqual(self._get(path, token, tag), (304, tag, None))
            self.assertTrue(build.called)
        state.save_json(f, dict(snap, generated=T + 30))
        code, fresh, data = self._get(path, token, tag)
        self.assertEqual(code, 200)
        self.assertNotEqual(fresh, tag)
        self.assertEqual(data["colab_pools"][0]["timeline"]["now"], T + 30)

    def test_revoke_with_stale_lane_records_and_etag(self):
        snap = self._snapshot()
        state.save_json(state.state_dir() / "snapshot.json", snap)
        records.log_events([{"kind": "done", "host": "shared", "project": "mine", "msg": "共享任务"},
                            {"kind": "done", "hosts": ["cluster", "shared"], "project": "mine", "msg": "联合任务"}], T)
        token = fixtures.make_token("reader", "user", ("read",))
        paths = ("/overview.json", "/api/host/shared/series.json", "/api/overview/occ.json", "/api/hosts", "/records.json?host=shared&cats=1")
        before = [self._get(path, token) for path in paths]
        self.assertEqual([r[0] for r in before], [200] * len(paths))
        self.assertEqual({h["id"] for h in before[3][2]["hosts"]}, {"cluster", "shared", "pool-node"})
        self.assertEqual(before[-1][2]["views"]["all"], 2)
        self.assertTrue(U.may_host(self.reader, "shared"))
        hf = CF.hosts_file()
        state.write_atomic(hf, hf.read_text().replace('["reader", "boss"]', '["boss"]').replace('members = ["reader"]', 'members = ["owner"]'))
        self.assertFalse(U.may_host(self.reader, "shared"))
        self.assertIsNotNone(U.view_host_series(self.boss, snap, "shared"))
        after = [self._get(path, token, old[1]) for path, old in zip(paths, before)]
        self.assertEqual([r[0] for r in after], [200, 404, 200, 200, 200])
        out, _, occ, listed, events = [r[2] for r in after]
        self.assertEqual([h["id"] for h in listed["hosts"]], ["cluster"])
        self.assertEqual([h["id"] for h in out["hosts"]], ["cluster"])
        self.assertEqual(out["regs"], [])
        self.assertIsNone(out["sched"]["projects"][0]["paused"])
        self.assertEqual(out["projects"][0]["lanes"], [])
        self.assertEqual(out["projects"][0]["compute"]["hosts"], [])
        self.assertEqual(set(occ["occ"]), {"cluster"})
        self.assertEqual((events["rows"], events["cats"], events["views"]), ([], {}, {}))

    def test_project_events_recheck_viewer_hosts(self):
        snap = self._snapshot()
        state.save_json(state.state_dir() / "snapshot.json", snap)
        state.save_json(PJ.out_dir("mine") / "snapshot.json",
                        {"hosts": [{"id": h} for h in ("shared", "cluster", "pool-node", "owner-only")]})
        records.log_events([{"kind": "void", "project": "mine", "host": "cluster", "msg": "仍可见"},
                            {"kind": "void", "project": "mine", "hosts": ["cluster", "pool-node"], "msg": "联合任务"},
                            {"kind": "host_down", "host": "shared", "msg": "共享机掉线"}])
        path = "/p/mine/events.json?days=2"
        reader = fixtures.make_token("reader", "user", ("read",))
        boss = fixtures.make_token("boss", "admin", ("read",))
        code, tag, before = self._get(path, reader)
        self.assertEqual(code, 200)
        self.assertEqual(set(before["events"]), {"cluster", "shared", "pool-node"})
        self.assertIn("联合任务", str(before["events"]["cluster"]))
        self.assertEqual(self._get(path, reader, tag), (304, tag, None))
        state.write_atomic(CF.hosts_file(), HOSTS.replace('["reader", "boss"]', '["boss"]')
                           .replace('members = ["reader"]', 'members = ["owner"]'))
        code, current, after = self._get(path, reader, tag)
        self.assertEqual(code, 200)
        self.assertNotEqual(current, tag)
        self.assertEqual(set(after["events"]), {"cluster"})
        self.assertEqual(set(after["occ"]), {"cluster"})
        self.assertEqual([e["msg"] for e in after["events"]["cluster"]], ["仍可见"])
        self.assertEqual(self._get(path, reader, current), (304, current, None))
        code, _, admin = self._get(path, boss, current)
        self.assertEqual(code, 200)
        self.assertEqual(set(admin["events"]), {"cluster", "shared", "pool-node", "owner-only"})
        self.assertTrue(admin["readonly"])
        self.assertFalse(admin["can_manage"])
        self.assertNotIn("owner-only", str(before))

    def test_admin_project_events_show_private_hosts_readonly(self):
        snap = self._snapshot()
        member = next(h for h in snap["hosts"] if h["id"] == "member")
        snap["hosts"].remove(member)
        snap["occ"] = {h: [{"p": "mine", "n": "task", "st": "run"}] for h in self.cfg}
        del member["caps"]
        state.write_atomic(CF.hosts_file(), HOSTS.split("[[fleet.servers]]")[0])
        state.save_json(state.state_dir() / "snapshot.json", snap)
        # 项目采集的已归还主机可能只带静态能力，不再包含机主与共享名单。
        retired = {"id": "retired", "caps": CP.caps_to_dict(CP.host_caps(dict(self.cfg["owner-only"], id="retired")))}
        state.save_json(PJ.out_dir("other") / "snapshot.json",
                        {"hosts": [member, retired, {"id": "cluster"}, {"id": "shared"}, {"id": "owner-only"}]})
        records.log_events([{"kind": "host_down", "host": h, "msg": h} for h in self.cfg])
        token = fixtures.make_token("boss", "admin", ("read",))
        code, _, data = self._get("/p/other/events.json?days=2", token)
        self.assertEqual(code, 200)
        self.assertEqual(set(data["events"]), {"cluster", "shared", "member", "retired", "owner-only"})
        self.assertTrue(data["readonly"])
        self.assertFalse(data["can_manage"])
        self.assertEqual(data["events"]["owner-only"][0]["msg"], "owner-only")
        reader = fixtures.make_token("reader", "user", ("read",))
        self.assertEqual(self._get("/p/other/events.json?days=2", reader)[0], 403)
        self.assertEqual([e["msg"] for e in data["events"]["cluster"]], ["cluster"])
        self.assertEqual(set(data["occ"]), {"cluster", "shared", "owner-only"})
        self.assertEqual(data["occ"]["cluster"][0]["p"], "mine")
        self.assertEqual(data["occ"]["shared"][0]["p"], "mine")

    def test_read_only_host_inputs(self):
        cfg = MappingProxyType(self.cfg["cluster"])
        entry = MappingProxyType(OV._host_entry(cfg, None, None, False, None, state.state_dir(), T))
        view = MappingProxyType(U._clean_host(entry, {"mine"}))
        self.assertEqual(CP.host_caps(cfg), CP.caps_of_entry(view, pool_map={}))
        self.assertEqual(CP.shared_home_of_entry(view), "/shared/custom")
        self.assertNotIn("worker_home", view)
        rec = MappingProxyType({"host_id": "temp", "project": "mine", "mode": "agent"})
        self.assertEqual(CP.host_caps(EP._agent_host_cfg(rec)), CP.caps_of_entry(EP._ended_entry(rec, {"mine"})))

    def test_static_contract(self):
        for cls in (CP.HostConfig, CP.HostEntry, U.HostView):
            self.assertTrue(is_typeddict(cls))
            self.assertIn("id", cls.__required_keys__)
        self.assertIs(get_type_hints(OV._host_entry)["return"], CP.HostEntry)
        self.assertIs(get_type_hints(EP._agent_host_cfg)["return"], CP.HostConfig)
        self.assertIs(get_type_hints(U._clean_host)["return"], U.HostView)
        self.assertFalse({"users", "ssh_key_fp", "local_dir", "worker_home", "dep_last", "clock_skew"} & get_type_hints(U.HostView).keys())

    def test_host_short_config_and_projection(self):
        """#1856 主机短名配置归一化、写回保留、monitor.toml 覆写与真实上游快照透传。"""
        from labmon import collect as CL, pool as PO, queuectl as QC
        toml_text = HOSTS + '\n[[hosts]]\nid = "node-long"\nssh = "u@192.0.2.9"\nlabel = "节点八（A6000）"\nshort = "  n08  "\n[[hosts]]\nid = "node-blank"\nssh = "u@192.0.2.10"\nshort = "   "\n'
        state.write_atomic(CF.hosts_file(), toml_text)
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bad", "short": 123})
        CF.edit_host("node-long", {"lease_until": "2027-01-01 00:00"}, "测试保留 short")
        by_id = {h["id"]: CF.host_defaults(h) for h in CF.user_hosts()}
        self.assertEqual(by_id["node-long"]["short"], "n08")
        self.assertIsNone(by_id["node-blank"]["short"])
        self.assertIsNone(by_id["cluster"]["short"])
        proj_cfg = CF._norm_host(CF._merge_host(by_id["node-long"], {"label": "覆写全名"}))
        self.assertEqual(proj_cfg["short"], "n08")
        self.assertEqual(CF._norm_host(CF._merge_host(by_id["node-long"], {"short": " m8 "}))["short"], "m8")
        self.assertIsNone(CF._norm_host(CF._merge_host(by_id["node-long"], {"short": "  "}))["short"])
        e_long = OV._host_entry(by_id["node-long"], {"status": fixtures.fake_status(host="node-long")}, None, False, None, state.state_dir(), T)
        e_blank = OV._host_entry(by_id["node-blank"], None, None, False, None, state.state_dir(), T)
        self.assertEqual(e_long.get("short"), "n08")
        self.assertNotIn("short", e_blank)
        self.assertEqual(U._clean_host(e_long, {"mine"}, lite=True).get("short"), "n08")
        self.assertNotIn("short", U._clean_host(e_blank, {"mine"}, lite=True))
        regs = OV._regs([e_long, e_blank], {"node-long": by_id["node-long"], "node-blank": by_id["node-blank"]},
                        {"node-long": (None, None), "node-blank": (None, None)}, {}, T)
        reg_by = {r["host"]: r for r in regs}
        self.assertEqual(reg_by["node-long"].get("short"), "n08")
        self.assertNotIn("short", reg_by["node-blank"])
        pv = PO._host_view("node-long", by_id, {"node-long": e_long}, T)
        self.assertEqual(pv.get("short"), "n08")
        self.assertNotIn("short", PO._host_view("node-blank", by_id, {"node-blank": e_blank}, T))
        hd, _ = CL._probe_host_card(by_id["node-long"], CP.host_caps(by_id["node-long"]), None, None, {}, None, True, {}, {}, {"id": "mine"})
        hd_b, _ = CL._probe_host_card(by_id["node-blank"], CP.host_caps(by_id["node-blank"]), None, None, {}, None, True, {}, {}, {"id": "mine"})
        self.assertEqual(hd.get("short"), "n08")
        self.assertNotIn("short", hd_b)
        snap_reg = {"regs": []}
        QC.record_reg(snap_reg, host="node-long", root="/r", jobs="j.txt", project="mine", short=" n08 ", persist=False)
        self.assertEqual(snap_reg["regs"][0].get("short"), "n08")

    def test_stale_reg_clears_removed_short(self):
        """#1856 归还主机沿用旧登记时，配置清空或删除 short 后不得残留旧短名。"""
        ret_toml = HOSTS + '\n[[hosts]]\nid = "ret-old"\nssh = "u@192.0.2.11"\nlabel = "旧节点"\nreturned = "2026-12-01 10:00"\nshort = ""\n'
        old = {"regs": [{"host": "ret-old", "label": "旧节点", "short": "old-s", "state": "returned",
                         "home": "/shared/custom", "standalone": False, "stale": False, "t": T - 60, "queues": []}]}
        state.write_atomic(CF.hosts_file(), ret_toml)
        regs = OV._regs([], {}, {}, old, T)
        self.assertEqual(len(regs), 1)
        self.assertTrue(regs[0]["stale"])
        self.assertNotIn("short", regs[0])
        state.write_atomic(CF.hosts_file(), ret_toml.replace('short = ""\n', ""))
        regs_del = OV._regs([], {}, {}, old, T)
        self.assertNotIn("short", regs_del[0])
        state.write_atomic(CF.hosts_file(), ret_toml.replace('short = ""', 'short = "new-s"'))
        regs_upd = OV._regs([], {}, {}, old, T)
        self.assertEqual(regs_upd[0].get("short"), "new-s")
