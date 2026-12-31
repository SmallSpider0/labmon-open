"""物理计费、槽位生命周期与同机进程隔离。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from labmon import agent, api, labmon_agent, colab_vm_guard as guard, colabpool as pool, ephemeral, overview, projects, store, users
from labmon.colab_pool import attempts, billing, grab, leases, model, sessions, views
from labmon.state import write_atomic
from labmon.worker import common, osutil
from tests import fixtures, test_colab_warm_reuse as warm
from tests.sizes import LargeTest, MediumTest, SmallTest


class SlotAccounting(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.pid = "colab:demo"
        pool.ensure_pool("demo", t=1)
        self.db = self.enterContext(store.colab_write_tx("合成槽位"))

    def add(self, aid, start, end, vram=None, *, host="vm", iid="one", rate=4):
        meta = {"cu_rate": rate, "vram_gb": vram}
        self.db.execute("""INSERT INTO colab_attempts
            (pool_id,attempt_id,job_name,project,host_id,instance_id,start_ts,end_ts,submitted_by,meta_json)
            VALUES (?,?,?,'demo',?,?,?,?,?,?)""", (self.pid, aid, aid, host, iid, start, end, aid, json.dumps(meta)))

    def settle(self, delta):
        buckets = billing._settle_cu_delta_in_tx(self.db, self.pid, "demo", t0=0, t1=3600,
                                                  delta_cu=delta, active_count=None, active_recs=[])
        self.assertEqual(sum(round(b["cu"] * 10000) for b in buckets), round(delta * 10000))
        return {b["user"]: b for b in buckets}

    def test_three_way_segments_and_independent_vm(self):
        self.add("a", -5, 3610, 1)
        self.add("b", 900, 2700, 3)
        self.add("c", 1800, 2700, 4)
        self.add("d", 0, 3600, 2, host="other", rate=2)
        result = self.settle(6)
        self.assertEqual({k: r["cu"] for k, r in result.items()}, dict(a=2.375, b=1.125, c=.5, d=2))
        self.assertEqual(sum(r["weight"] for r in result.values()), 6)
        self.assertEqual(self.settle(.0007)["d"]["cu"], .0002)

    def test_missing_share_and_idle_union(self):
        self.add("a", 0, 1800, 8, iid=None)
        self.add("b", 900, 2700, iid=None)
        self.db.execute("""INSERT INTO colab_leases (pool_id,lease_id,host_id,project,acquired_at,meta_json)
                           VALUES (?,'lease','vm','demo',0,?)""", (self.pid, json.dumps(dict(cu_rate=4))))
        result = self.settle(4)
        self.assertEqual({k: r["cu"] for k, r in result.items()}, dict(a=1.5, b=1.5, demo=1))
        self.assertEqual(result["demo"]["kind"], "pool_idle")

    def test_equal_split_no_rounding_loss_or_instance_alias(self):
        for aid in "abc":
            self.add(aid, 0, 3600, 0)
        self.add("d", 0, 3600, iid="two")
        result = self.settle(8)
        self.assertEqual(result["d"]["cu"], 4)
        self.assertEqual(sorted(result[k]["cu"] for k in "abc"), [1.3333, 1.3333, 1.3334])

    def test_shared_hours_reuse_cu_segments(self):
        rows = [(0, 3600, user, json.dumps(dict(shared=True, vram_gb=size)), None, None, "vm", user, "one")
                for user, size in (("a", 1), ("b", 3))]
        by_user, *_ = views._pool_gpu_sources("demo", 0, 3600, rows, [])
        self.assertEqual(by_user, {"a": [(0, 3600, .25)], "b": [(0, 3600, .75)]})

    def test_existing_schema_upgrades_without_rewriting_history(self):
        self.add("old", 1, 2)
        self.db.execute("DROP INDEX idx_colab_attempts_vm_active")
        before = self.db.execute("SELECT * FROM colab_attempts").fetchall()
        for _ in range(2):
            self.assertTrue(store._upgrade_schema(self.db))
        self.assertEqual(before, self.db.execute("SELECT * FROM colab_attempts").fetchall())
        names = {r[1] for r in self.db.execute("PRAGMA index_list(colab_attempts)")}
        self.assertIn("idx_colab_attempts_vm_active", names)
        self.assertIn("idx_colab_attempts_job_active", names)


class _SlotFixture:
    first_hints = "vram=4 cpus=2 ram=3"

    def setUp(self):
        self.now = 1796000000.
        self.root, owner, member, self.third, _ = warm._setup_pool_env(self, now=self.now)
        self.owner, self.member = owner, member
        self.pid = "colab:" + owner.name
        self.hid, self.iid = "colab-pool-demo", "inst-demo"
        warm._register_online_pool_card(self.hid, self.iid, now=self.now)
        for actor, key, size in ((owner, "a", 4), (member, "b", 8)):
            args = actor, "proj-" + key, self.pid, "jobs.txt"
            pool.queue_new(*args, t=self.now)
            hints = self.first_hints if key == "a" else f"vram={size} cpus=2 ram=3"
            pool.queue_add(*args, [f"{key}|echo ok # {hints} max_cu=5"], t=self.now)
        with store.colab_read_conn() as db:
            jobs = dict(db.execute("SELECT name,job_id FROM colab_jobs"))
        self.second = jobs["b"]
        self.first = pool.dispatch_pool_lease_start(self.pid, self.hid, jobs["a"], t=self.now,
            dispatch_fn=lambda *_: dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy")))
        self.lid = self.first["lease_id"]
        self.aid = self.first["attempt_id"]
        self.save_agent(self.heartbeat({})["pool_lease"])

    def sample_room(self, *, free=20480, util=35, used=5, cpus=8, running=None, age=0):
        gpu = dict(i=0, name="A100", uuid="card", total=24576, used=24576-free, free=free, util=util)
        info = dict(gpus=[gpu], mem=dict(limit=32, used=used), nproc=cpus)
        status = dict(t=self.now-age, info=info, running=running or [], waiting=[], external=[], queues=[])
        ephemeral.save_json(agent._state_file(self.hid), dict(last_sync=self.now, status=status))

    def save_agent(self, pl):
        path = ephemeral._file(self.hid)
        rec = json.loads(path.read_text(encoding="utf-8"))
        ephemeral.save_json(path, dict(rec, pool_lease=pl))

    def append_slot(self, job_id=None, aid="second", *, prepared=False):
        self.sample_room()
        with store.colab_write_tx("绑定第二槽") as db:
            ps = json.loads(model._provider_row(db, self.pid)[0])
            grab = model._norm_colab_grab(ps["grab"])
            card = grab["warm_cards"][self.hid]
            payload = leases.append_slot_in_tx(db, self.pid, grab, card, job_id or self.second, self.now,
                                               attempt_id=aid, lease_id=self.lid, instance_id=self.iid, prepared=prepared)
            model._save_grab_in_tx(db, self.pid, ps, grab, self.now)
            self.assertEqual(attempts._occupied_pool_slots_in_conn(db, self.pid, grab, self.now), 1)
            return payload

    def view(self):
        return views.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"][0]

    def heartbeat(self, extra):
        first = dict(instance_id=self.iid, attempt_id=self.aid, project="proj-a", lease_id=self.lid,
                     lease_gen=self.first["gen"], warm_state="busy", stage="running")
        pl = dict(first, slot_protocol=1, active_slots=[first], completed_slots=[extra])
        return dict(host_id=self.hid, instance_id=self.iid, colab_pool=self.pid,
                    pool_lease=ephemeral._norm_pool_lease_meta(pl))

    def start_identity(self, slot):
        return leases._StartIdentity(self.pid, self.hid, self.iid, self.lid, "second", self.second, slot["gen"], "first")

    def refusal(self):
        return dict(ok=False, rc=2, data=dict(unexecuted=True))

    def start_request(self, slot, key="first"):
        from dataclasses import replace
        start = self.start_identity(slot)
        ok, why = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, key)
        self.assertTrue(ok, why)
        return replace(start, request_id=key)

    def card_from_disk(self):
        store.close_all()
        with store.colab_read_conn() as db:
            return json.loads(model._provider_row(db, self.pid)[0])["grab"]["warm_cards"][self.hid]

    def assert_second_closed(self, status):
        self.assertNotIn("second", [s["attempt_id"] for s in self.view()["slots"]])
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], status)
            row = db.execute("SELECT status,start_ts,end_ts,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:3]), ("killed", self.now, self.now))
            self.assertEqual(json.loads(row[3])["provisional_cu"], 0)


    def change_card(self, update):
        with store.colab_write_tx("推进合成槽位") as db:
            ps = json.loads(model._provider_row(db, self.pid)[0])
            state = model._norm_colab_grab(ps["grab"])
            update(db, state, state["warm_cards"][self.hid])
            model._save_grab_in_tx(db, self.pid, ps, state, self.now)

    def disappear(self, db, state, vm):
        for seq in (1, 2):
            sessions._sync_warm_cards_from_sessions(state, [], self.now+80+seq, conn=db,
                sample_key=f"missing-{seq}", observed_at=self.now+seq, sample_seq=seq, boot_id="boot")
        self.assertFalse(state["warm_cards"])


class SlotVisibility(_SlotFixture, MediumTest):
    def snapshot(self, actor, project):
        if project == "proj-b":
            self.append_slot()
        else:
            projects.put_config(project, f'id = "{project}"\ntitle = "{project}"\n', {}, None, owner=actor.name)
            fixtures.join_colab_pool(self.pid, actor.name, who=self.owner, t=self.now)
            args = actor, project, self.pid, "jobs.txt"
            pool.queue_new(*args, t=self.now)
            job = pool.queue_add(*args, ["adminjob|echo ok # vram=4 cpus=2 ram=3 max_cu=5"], t=self.now)
            self.append_slot(job["job_ids"]["adminjob"])
        rows = [dict(project="proj-a", name="secret-job", cmd="secret-cmd", root="/secret-path", log="secret-log",
                     attempt_id=self.aid, pid=122, t0=self.now), dict(project=project, name="mine", attempt_id="second", pid=123, t0=self.now)]
        self.sample_room(running=rows)
        ps = [dict(id=r["project"]) for r in rows]
        hosts, _ = ephemeral.overview_hosts(ps, {}, {}, self.now)
        occ = [dict(p=r["project"], n=r["name"], st="run", t0=self.now) for r in rows]
        return dict(hosts=hosts, projects=ps, occ={self.hid: occ}, regs=[dict(host=self.hid, queues=rows)])

    def check_view(self, actor, project, snap):
        for lite in (False, True):
            data = users.view(actor, snap, lite=lite)
            host, = data["hosts"]
            other, mine = host["status"]["running"]
            self.assertIsNone(host["project"])
            self.assertTrue(other["other"])
            self.assertEqual((mine["project"], mine["name"]), (project, "mine"))
            self.assertEqual([r["p"] for r in data["occ"][self.hid]], [None, project])
            self.assertEqual([r["project"] for r in data["regs"][0]["queues"]], [project])
            for key in ("hosts", "occ", "regs", "proj_meta", "colors"):
                self.assertNotRegex(json.dumps(data.get(key)), r"proj-a\b|secret-")
        occ = users.view_occ(actor, snap)["occ"][self.hid]
        self.assertEqual([r["p"] for r in occ], [None, project])
        self.assertEqual(occ[0]["n"], "他人占用")
        row, = api._ephemeral_host_rows(actor, snap, project)
        self.assertIsNone(row["project"])
        with patch.object(leases, "slot_projects", wraps=leases.slot_projects) as lookup:
            visible, = users.visible_ephemeral(actor, snap, project)
            lookup.assert_called_once_with(self.pid, self.hid, self.iid)
        self.assertNotRegex(json.dumps(visible), r"proj-a\b|secret-")
        self.assertEqual(users.visible_ephemeral(actor, snap, "proj-a"), [])
        self.assertEqual(snap["hosts"][0]["project"], "proj-a")

    def test_secondary_and_unassigned(self):
        snap = self.snapshot(self.member, "proj-b")
        self.check_view(self.member, "proj-b", snap)
        self.assertIn(self.hid, users.access(self.third, snap).hidden)
        self.assertEqual(users.visible_ephemeral(self.third, snap), [])
        for key in ("hosts", "regs", "occ"):
            self.assertFalse(users.view(self.third, snap)[key])
        h = snap["hosts"][0]
        self.assertTrue(users.can_host_project(self.member, h, "proj-b"))
        self.assertFalse(users.can_host_project(self.member, h, "proj-a"))
        with self.assertRaises(users.Denied) as denied:
            users.need_host_project(self.member, self.hid, "proj-a", host_cfg=h)
        self.assertNotIn("proj-a", str(denied.exception))
        with patch.object(ephemeral, "active_agent_host", return_value=h):
            self.assertTrue(users.may_host(self.member, self.hid))
            self.assertIsNone(projects.check_compute_target("proj-b", self.hid, who=self.member))
        self.assertFalse(users.can_manage_host(self.member, h))
        self.assertFalse(users.can_manage_host(self.owner, h))
        self.assertNotIn("proj-b", json.dumps(users.view(self.owner, snap)["hosts"]))
        with patch.object(pool, "user_pool_ids", return_value=set()):
            self.assertEqual(users.visible_ephemeral(self.member, snap), [])
            self.assertIn(self.hid, users.access(self.member, snap).hidden)
            self.assertFalse(users.can_host_project(self.member, h, "proj-b"))

    def test_drawer_records_and_series(self):
        from labmon import records, state
        snap = self.snapshot(self.member, "proj-b")
        write_atomic(state.state_dir() / "snapshot.json", json.dumps(snap))
        records.log_events([dict(host=self.hid, project=key, kind="start", msg=key, colab_pool=self.pid)
                            for key in ("proj-a", "proj-b")])
        records.log_events([dict(host=self.hid, project="proj-b", pool_id=self.pid, kind="start", msg="同池"),
                            dict(host=self.hid, project="proj-b", pool_id="colab:elsewhere", kind="start", msg="他池")])
        for actor, project in ((self.owner, "proj-a"), (self.member, "proj-b"), (self.third, None)):
            token = fixtures.make_token(actor.name, "user", ("read",))
            url = f"/records.json?host={self.hid}&view=all"
            code, _, raw = fixtures.memory_request(url, token)
            self.assertEqual(code, 200)
            rows = [r["msg"] for r in json.loads(raw)["rows"] if r["kind"] == "start"]
            expected = [project] if project else []
            self.assertCountEqual(rows, expected + (["同池"] if actor == self.member else []))
            code, _, _ = fixtures.memory_request(f"/api/host/{self.hid}/series.json", token)
            self.assertEqual(code, 200 if project else 404)

    def test_owner_read_only_without_own_slot(self):
        snap = self.snapshot(self.member, "proj-b")
        host = snap["hosts"][0]
        with patch.object(leases, "slot_projects", return_value={"proj-b"}):
            host["project"] = "proj-b"
            host["status"]["running"] = host["status"]["running"][1:]
            shown, = users.view(self.owner, snap, lite=True)["hosts"]
            self.assertIsNone(shown["project"])
            self.assertNotIn("proj-b", json.dumps(shown))
            self.assertIsNotNone(users.view_host_series(self.owner, snap, self.hid))
            self.assertFalse(users.can_manage_host(self.owner, host))
            self.assertFalse(users.can_host_project(self.owner, host, "proj-b"))
            self.assertIsNone(users.view_host_series(self.third, snap, self.hid))

    def test_whole_host_operations(self):
        from labmon import serve
        from unittest.mock import Mock
        self.snapshot(self.member, "proj-b")
        cfg = ephemeral.active_agent_host(self.hid, t=self.now)
        self.assertEqual(overview._host_allowed_projects(cfg), {"proj-a", "proj-b"})
        handler = Mock()
        handler._body.return_value = dict(host=self.hid, target=self.hid)
        with patch.object(ephemeral, "active_agent_host", return_value=cfg):
            for actor in (self.owner, self.member):
                for sub in ("stop", "limit"):
                    with self.assertRaises(users.Denied):
                        serve.Handler._own_worker_ctrl(handler, None, f"/api/worker/{sub}", actor)
                with self.assertRaises(users.Denied):
                    serve.Handler._own_drain(handler, None, "/api/override/drain", actor)
                with self.assertRaises(users.Denied):
                    serve.Handler._own_ephemeral_stop(handler, None, f"/api/ephemeral/{self.hid}/stop", actor)

    def test_single_project_without_pool(self):
        h = dict(id=self.hid, ephemeral=True, project="proj-a", instance_id=self.iid)
        snap = dict(hosts=[h, dict(id="ordinary")])
        admin = users.Ident("boss", "admin", frozenset({"admin"}), "session", "test")
        with patch.object(leases, "slot_projects") as lookup:
            self.assertTrue(users.can_manage_host(self.owner, h))
            self.assertFalse(users.can_host_project(admin, h, "proj-a"))
            self.assertFalse(users.can_host_project(admin, h, "proj-b"))
            self.assertTrue(users.visible_ephemeral(self.owner, snap))
            self.assertFalse(users.visible_ephemeral(self.member, snap))
            self.assertIn(self.hid, users.access(self.owner, snap).hosts)
            lookup.assert_not_called()

    def test_member_worker_status(self):
        snap = self.snapshot(self.member, "proj-b")
        cfg = ephemeral.active_agent_host(self.hid, t=self.now)
        with patch.object(ephemeral, "active_agent_host", return_value=cfg), patch.object(api, "snapshot", return_value=snap), \
                patch.object(api.W, "run_out") as remote:
            result = api.worker("status", self.hid, [], who=self.member, own=True)
            self.assertEqual(result["rc"], 0)
            self.assertIn("mine", result["out"])
            self.assertNotRegex(result["out"], r"proj-a\b|secret-")
            self.assertNotEqual(api.worker("status", self.hid, [], who=self.third, own=True)["rc"], 0)
            remote.assert_not_called()

    def test_admin_details_on_visible_slots(self):
        admin = users.Ident("boss", "admin", frozenset({"admin"}), "session", "test")
        snap = self.snapshot(admin, "proj-adm")
        for lite in (False, True):
            data = users.view(admin, snap, lite=lite)
            host, = data["hosts"]
            self.assertEqual(host["project"], "proj-a")
            self.assertEqual([r["name"] for r in host["status"]["running"]], ["secret-job", "mine"])
            self.assertEqual([r["p"] for r in data["occ"][self.hid]], ["proj-a", "proj-adm"])
            self.assertEqual([r["project"] for r in data["regs"][0]["queues"]], ["proj-a", "proj-adm"])
        self.assertEqual(users.view_occ(admin, snap)["occ"][self.hid][0]["n"], "secret-job")
        visible, = users.visible_ephemeral(admin, snap, "proj-adm")
        self.assertEqual(visible["project"], "proj-a")
        self.assertEqual(visible["status"]["running"][0]["name"], "secret-job")
        h = snap["hosts"][0]
        self.assertFalse(users.can_manage_host(admin, h))
        self.assertTrue(users.can_host_project(admin, h, "proj-adm"))
        self.assertFalse(users.can_host_project(admin, h, "proj-a"))
        self.assertIn(self.hid, users._admin_detail_hosts(admin, snap, {self.hid}))
        with patch.object(users, "snapshot", return_value=snap):
            see = users.visible(admin)
            event = dict(kind="start", host=self.hid, project="proj-adm")
            self.assertTrue(see(dict(event, colab_pool=self.pid)))
            self.assertFalse(see(dict(event, colab_pool="colab:elsewhere")))
            self.assertFalse(see(dict(event, pool_id="colab:elsewhere")))
        with patch.object(ephemeral, "active_agent_host", return_value=h), self.assertRaises(users.Denied):
            users.need_host_manage(admin, self.hid)
        cfg = ephemeral.active_agent_host(self.hid, t=self.now)
        with patch.object(ephemeral, "active_agent_host", return_value=cfg), patch.object(api, "snapshot", return_value=snap), \
                patch.object(api.W, "run_out") as remote:
            result = api.worker("status", self.hid, [], who=admin)
            remote.assert_not_called()
            self.assertEqual(result["rc"], 0)
            self.assertIn("mine", result["out"])
            self.assertIn("secret-job", result["out"])
            with patch.object(leases, "slot_projects", return_value={"proj-a"}):
                self.assertFalse(users.visible_ephemeral(admin, snap))
                self.assertFalse(users.view(admin, snap)["hosts"])
                self.assertNotEqual(api.worker("status", self.hid, [], who=admin)["rc"], 0)
            with patch.object(pool, "user_pool_ids", return_value=set()):
                self.assertFalse(users.visible_ephemeral(admin, snap))
                self.assertFalse(users.can_host_project(admin, h, "proj-a"))
                self.assertFalse(users.can_host_project(admin, h, "proj-adm"))
                self.assertFalse(users.can_manage_host(admin, h))
                self.assertFalse(users.view(admin, snap)["hosts"])
                self.assertNotEqual(api.worker("status", self.hid, [], who=admin)["rc"], 0)
            remote.assert_not_called()

    def test_empty_slots_override_single_binding(self):
        snap = self.snapshot(self.member, "proj-b")
        h = snap["hosts"][0]
        with patch.object(leases, "slot_projects", return_value=set()):
            self.assertFalse(users.visible_ephemeral(self.owner, snap))
            self.assertIn(self.hid, users.access(self.owner, snap).hidden)
            self.assertFalse(users.can_host_project(self.owner, h, "proj-a"))
            self.assertFalse(users.can_manage_host(self.owner, h))
            self.assertEqual(overview._host_allowed_projects(h), set())
        with patch.object(leases, "slot_projects", return_value=None):
            self.assertTrue(users.can_host_project(self.owner, h, "proj-a"))
            self.assertFalse(users.can_host_project(self.member, h, "proj-b"))
            self.assertFalse(users.visible_ephemeral(self.member, snap))


class Packing(_SlotFixture, MediumTest):
    def config(self, **body):
        return pool.update_pool_config(self.pid, body, who=self.owner, t=self.now)

    def dispatch(self, jid=None):
        return pool.dispatch_pool_lease_start(self.pid, self.hid, jid or self.second, t=self.now,
            dispatch_fn=lambda *_: dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy")))

    def add_job(self, actor, project, hints):
        args = actor, project, self.pid, "more.txt"
        pool.queue_new(*args, t=self.now)
        return pool.queue_add(*args, ["more|echo ok # " + hints], t=self.now)["job_ids"]["more"]

    def test_config_route_and_projection(self):
        from labmon import serve
        from unittest.mock import Mock
        self.assertEqual(model._norm_colab_grab({})["pack_policy"], "pool")
        for bad in ("all", 1, None, []):
            with self.assertRaises(model.ColabPoolError) as caught:
                self.config(pack_policy=bad)
            self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(model.ColabPoolError) as caught:
            pool.update_pool_config(self.pid, dict(pack_policy="off"), who=self.member)
        self.assertEqual(caught.exception.code, 403)
        handler = object.__new__(serve.Handler)
        handler.server = Mock()
        with patch.object(handler, "_json") as respond:
            handler._api_colab_pool_config("colab/pools/"+self.pid+"/config", dict(pack_policy="same_user"), self.owner)
        self.assertEqual(respond.call_args.args[1]["pool"]["pack_policy"], "same_user")
        self.assertEqual(self.config(max_concurrent=3)["pack_policy"], "same_user")
        self.assertEqual(views.get_pool_host_view(self.pid, who=self.member)["pack_policy"], "same_user")
        item = next(p for p in views.overview_pools_for_user(self.member) if p["pool_id"] == self.pid)
        self.assertEqual(item["pack_policy"], "same_user")

    def test_cu_limits_api_and_owner_only(self):
        from labmon import serve
        from unittest.mock import Mock
        handler = object.__new__(serve.Handler)
        handler.server = Mock()
        path = "colab/pools/" + self.pid + "/config"
        for key in model.POOL_CU_LIMITS:
            self.assertIsNone(views.get_pool_host_view(self.pid, who=self.member)[key])
            for bad in (-1, "5", True, float("nan"), float("inf")):
                with self.assertRaises(model.ColabPoolError) as raised:
                    self.config(**{key: bad})
                self.assertEqual(raised.exception.code, 400)
            with self.assertRaises(model.ColabPoolError) as raised:
                handler._api_colab_pool_config(path, {key: 5}, self.member)
            self.assertEqual(raised.exception.code, 403)
            with patch.object(handler, "_json") as respond:
                handler._api_colab_pool_config(path, {key: 8.5}, self.owner)
            self.assertEqual(respond.call_args.args[1]["pool"][key], 8.5)
            pool.save_provider_state(self.owner.name, {key: 1}, t=self.now)
            self.assertEqual(views.get_pool_host_view(self.pid, who=self.member)[key], 8.5)
            self.assertIsNone(self.config(**{key: None})[key])
            self.assertIsNone(self.config(**{key: 0})[key])

    def test_lifetime_blocks_packing_by_history_and_drain(self):
        self.change_card(lambda db, state, vm: vm.update(born_at=self.now-21*3600))
        self.sample_room()
        jid = self.add_job(self.third, "proj-c", "vram=4")
        overview._keep_usage(overview.state_dir(), "demo", [
            dict(project="proj-c", name="more", t0=self.now-10860, t1=self.now-60, rc="0", min=180,
                 kind="queue", vram_peak=4096, gpu="A100")], self.now, {})
        with self.assertRaises(model.ColabPoolError):
            self.dispatch(jid)
        self.change_card(lambda db, state, vm: vm.update(born_at=self.now-22*3600))
        with self.assertRaises(model.ColabPoolError):
            self.dispatch()
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_shrink_before_append_dispatch(self):
        slot = self.append_slot()
        self.config(targets=["L4"])
        ok, reason = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, "check")
        self.assertEqual((ok, reason), (False, "target_revoked"))
        self.assert_second_closed("queued")
        self.sample_room()
        with self.assertRaises(model.ColabPoolError):
            self.dispatch()
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_budget_tightened_during_slot_preparation(self):
        slot = self.append_slot()
        ephemeral.save_colab(self.owner.name, {"balance": 10, "updated": self.now}, t=self.now)
        self.config(min_balance_cu=6)
        ok, reason = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, "check")
        self.assertFalse(ok)
        self.assertEqual(reason, "budget")
        self.config(min_balance_cu=None)
        self.start_request(slot)

    def test_reserved_balance_prevents_new_slot_only(self):
        self.sample_room()
        ephemeral.save_colab(self.owner.name, {"balance": 10, "updated": self.now}, t=self.now)
        self.config(min_balance_cu=6)
        with self.assertRaisesRegex(model.ColabPoolError, "已预留 5"):
            self.dispatch()
        self.assertEqual(self.view()["state"], "busy")
        self.config(min_balance_cu=5)
        self.assertTrue(self.dispatch()["confirmed_running"])

    def test_policy_and_exclusive_requests(self):
        self.sample_room()
        local = self.add_job(self.owner, "proj-a", "vram=4")
        for policy in ("off", "same_user"):
            self.config(pack_policy=policy)
            with self.assertRaises(model.ColabPoolError):
                self.dispatch()
        self.config(pack_policy="off")
        with self.assertRaises(model.ColabPoolError):
            self.dispatch(local)
        self.config(pack_policy="same_user")
        self.assertTrue(self.dispatch(local)["confirmed_running"])

    def test_missing_vram_and_exclusive(self):
        self.sample_room()
        jid = self.add_job(self.third, "proj-c", "ram=1")
        with self.assertRaises(model.ColabPoolError):
            self.dispatch(jid)
        for value in ("excl=gpu", "excl=host", "exclusive=gpu"):
            with store.colab_write_tx("切换单任务独占提示") as db:
                cmd = "echo ok # vram=2 " + value
                db.execute("UPDATE colab_jobs SET cmd=?,hints_json=? WHERE job_id=?",
                           (cmd, json.dumps(attempts.WP.job_hints(cmd)), jid))
            with self.assertRaises(model.ColabPoolError):
                self.dispatch(jid)
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_existing_slot_exclusive_or_unknown(self):
        self.sample_room()
        for hints in (dict(vram=4, excl="gpu"), {}, dict(vram=4, excl="host")):
            with store.colab_write_tx("原任务的资源提示") as db:
                db.execute("UPDATE colab_jobs SET hints_json=? WHERE name='a'", (json.dumps(hints),))
            with self.assertRaises(model.ColabPoolError):
                self.dispatch()

    def test_historical_peak(self):
        jid = self.add_job(self.third, "proj-c", "ram=2")
        overview._keep_usage(overview.state_dir(), "demo", [
            dict(project="proj-c", name="more", t0=self.now-600, t1=self.now-60, rc="0", min=9,
                 kind="queue", vram_peak=5120, gpu="A100")], self.now, {})
        self.sample_room()
        self.assertTrue(self.dispatch(jid)["confirmed_running"])
        self.assertEqual(self.view()["slots"][1]["vram_gb"], 5.5)

    def test_idle_first_sample_and_worker_accounting(self):
        self.sample_room(free=24576, util=None)
        path = agent._state_file(self.hid)
        raw = json.loads(path.read_text(encoding="utf-8"))
        for room in (dict(gpus=dict(card=8192)), dict(ram=2), dict(cpu=1), dict(unacct=["card"])):
            raw["status"]["room"] = room
            ephemeral.save_json(path, raw)
            with self.subTest(room=room), self.assertRaises(model.ColabPoolError):
                self.dispatch()
        raw["status"]["room"] = dict(gpus=dict(card=9216), ram=3, cpu=2)
        ephemeral.save_json(path, raw)
        self.assertTrue(self.dispatch()["confirmed_running"])

    def test_release_blocks_dispatch_and_recheck(self):
        self.sample_room()
        path = ephemeral._file(self.hid)
        rec = json.loads(path.read_text(encoding="utf-8"))
        for key in ("closing", "drained", "release_pending", "want_stop"):
            ephemeral.save_json(path, dict(rec, **{key: True}))
            with self.subTest(key=key), self.assertRaises(model.ColabPoolError):
                self.dispatch()
        ephemeral.save_json(path, rec)
        slot = self.append_slot()
        ephemeral.save_json(path, dict(rec, want_stop=True))
        ok, _ = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, "late")
        self.assertFalse(ok)

    def test_explicit_sync_off_with_capable_provider(self):
        self.config(require_drive_sync=False)
        self.change_card(lambda db, state, vm: vm.update(sync_protocol=1))
        status = dict(online=True, reconciled=True, drive_share_ready=True, drive_sync_ready=True, sync_protocol=1)
        with patch.object(agent, "provider_status", return_value=status):
            self.assertFalse(self.append_slot()["require_drive_sync"])
        self.assertFalse(self.card_from_disk()["slot_states"][1]["require_drive_sync"])

    def test_gate_boundaries_and_reserved_delta(self):
        for sample in (dict(free=13*1024-1), dict(util=90), dict(util=None), dict(used=22.1),
                       dict(cpus=3), dict(age=common.STATUS_STALE_S+1)):
            with self.subTest(sample=sample), self.assertRaises(model.ColabPoolError):
                self.sample_room(**sample)
                self.dispatch()
        row = dict(attempt_id=self.aid, use=dict(vram=2048, ram=1))
        self.sample_room(free=11*1024-1, running=[row])
        with self.assertRaises(model.ColabPoolError):
            self.dispatch()
        self.sample_room(free=11*1024, util=89, used=23, cpus=4, running=[row])
        self.assertTrue(self.dispatch()["confirmed_running"])

    def report_cards(self, *names):
        cards = [dict(name=name, accel="A100", high_mem=True, status="ACTIVE") for name in names]
        agent.provider_record_heartbeat(self.pid, dict(sessions=cards, sample_id="存在", observed_at=self.now+1),
                                        provider_id="p1", t=self.now+1)

    def test_slot_cap_freeze_and_rescue(self):
        from labmon.colab_pool import schedule
        self.sample_room()
        with patch.object(schedule, "MAX_VM_SLOTS", 1), self.assertRaises(model.ColabPoolError):
            self.dispatch()
        for key, value in (("guard_state", "rescuing"), ("reset_release", True), ("release_claimed", True)):
            self.change_card(lambda db, state, vm: vm.update({key: value}))
            with self.subTest(key=key), self.assertRaises(model.ColabPoolError):
                self.dispatch()
            self.change_card(lambda db, state, vm: vm.pop(key))
        self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        with self.assertRaises(model.ColabPoolError):
            self.dispatch()

    def test_auto_prepare_append(self):
        from labmon.colab_pool import sync
        self.change_card(lambda db, state, vm: vm.update(vm_launch_op_id="launch", sync_protocol=1))
        binding = dict(state="shared", binding_id="key", binding_generation=1, folder_id="demo")
        shares = {self.member.name.lower(): binding}
        with patch.object(leases.DP, "policy", return_value=(dict(drive_sync_ready=True), shares, True)):
            self.append_slot()
        def prepare(db, state, vm):
            slot = vm["slot_states"][1]
            task = sync._assignment(db, self.pid, slot, shares, self.now)
            self.assertTrue(task["append_slot"])
            self.assertEqual(task["previous_gen"], self.first["gen"])
            self.assertEqual(task["drive_stage"], "preparing")
            self.assertTrue(sync._prepared(slot, state, dict(cwd_rel="demo"), self.now+1))
            self.assertEqual(slot["drive_stage"], "ready")
            self.assertIn("/demo", slot["start_op_payload"]["cmd"])
        self.change_card(prepare)

    def test_failed_input_only_cancels_new_slot(self):
        from labmon.colab_pool import sync
        self.change_card(lambda db, state, vm: vm.update(vm_launch_op_id="launch", sync_protocol=1))
        plan = dict(mode="auto", version=1, binding_id="demo", binding_generation=1)
        with patch.object(leases.DP, "plan_for", return_value=plan):
            self.append_slot()
        def failed(db, state, vm):
            slot = vm["slot_states"][1]
            slot["prepare_failed"] = True
            self.assertTrue(sync.inspect_delivery(db, self.pid, slot, self.now+1, vm=vm))
            self.assertEqual(vm["append_cancel"]["attempt_id"], "second")
            self.assertEqual(vm["attempt_id"], self.aid)
            self.assertEqual(vm["state"], "busy")
            self.assertEqual(db.execute("SELECT state FROM colab_leases").fetchone()[0], "active")
        self.change_card(failed)
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_waiting_intent_absorbed_before_grab(self):
        self.config(targets=[dict(accel="A100", high_mem=True)], max_concurrent=1)
        pool.save_provider_state(self.owner.name, dict(balance=5., updated=self.now), t=self.now)
        self.sample_room()
        def waiting(db, state, vm):
            state["tasks"].append(dict(id="waiting", job_id=self.second, submitted_by=self.member.name,
                                       status="waiting", rev=1))
        self.change_card(waiting)
        self.report_cards(self.hid)
        with patch.object(agent, "dispatch", return_value=dict(ok=True, data=dict(accepted=True))) as send:
            result = pool.colab_grab_tick(self.pid, t=self.now+1)["pools"][self.pid]
        self.assertEqual(result["dispatched"], [])
        self.assertEqual(result["absorbed"][0]["job_id"], self.second)
        self.assertTrue(send.call_args.args[2]["append_slot"])
        self.assertEqual(send.call_args.args[2]["lease_id"], self.lid)
        self.assertEqual(self.view()["slots"][1]["state"], "start_pending")
        another = self.add_job(self.third, "proj-c", "vram=1")
        with self.assertRaises(model.ColabPoolError):
            self.dispatch(another)
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM colab_leases").fetchone()[0], 1)

    def test_tick_before_idle_and_new(self):
        self.config(targets=[dict(accel="A100", high_mem=True)], max_concurrent=3)
        self.sample_room()
        warm._register_online_pool_card("colab-spare", "inst-spare", now=self.now)
        self.report_cards(self.hid, "colab-spare")
        with patch.object(agent, "dispatch", return_value=dict(ok=True)) as send, \
                patch.object(attempts, "_pool_dep_status_maps_in_conn", wraps=attempts._pool_dep_status_maps_in_conn) as deps:
            result = pool.colab_grab_tick(self.pid, t=self.now+1)["pools"][self.pid]
        self.assertEqual(deps.call_count, 1)
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["absorbed"][0]["append_slot"])
        self.assertEqual(send.call_args.args[0], self.hid)

    def test_slot_projection(self):
        self.append_slot()
        row = dict(attempt_id="second", project="proj-b", name="b", use=dict(vram=2560))
        self.sample_room(running=[row])
        prog = {("proj-b", "b"): dict(progress=[2, 7], secret="hidden")}
        hosts, _ = ephemeral.overview_hosts([dict(id="proj-a"), dict(id="proj-b")], prog, {}, self.now)
        with patch.object(views, "snapshot", return_value=dict(hosts=hosts)):
            card = views.get_pool_host_view(self.pid, who=self.member)["warm_cards"][0]
            hidden = views.get_pool_host_view(self.pid, who=self.third)["warm_cards"][0]
            item = next(p for p in views.overview_pools_for_user(self.member) if p["pool_id"] == self.pid)
            self.assertEqual(item["warm_cards"][0]["slots"], card["slots"])
        slot = card["slots"][1]
        self.assertEqual((slot["project"], slot["job_name"], slot["jobs_name"]), ("proj-b", "b", "jobs.txt"))
        self.assertEqual((slot["progress"], slot["used_vram_gb"]), ([2, 7], 2.5))
        for s in hidden["slots"]:
            self.assertFalse(s["project"])
            self.assertFalse(s["job_name"])
            self.assertTrue({"attempt_id", "job_id", "progress", "artifact_dir"}.isdisjoint(s))


class LightPacking(_SlotFixture, MediumTest):
    first_hints = "vram=1 cpus=1 ram=1"

    def test_six_on_t4_then_exact_limits(self):
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        self.change_card(lambda db, state, vm: vm.update(accel="T4", high_mem=False))
        pool.queue_par(*args, 6, t=self.now)
        jobs = pool.queue_add(*args, [f"j{i}|echo ok # vram={size} cpus=1 ram=1"
                                     for i, size in enumerate([1]*5+[10, 9])], t=self.now)["job_ids"]
        pl = self.heartbeat({})["pool_lease"]

        def dispatch(i, util=89):
            gpu = dict(i=0, name="T4", uuid="card", total=16384, used=0, free=16384, util=util)
            info = dict(gpus=[gpu], mem=dict(limit=32, used=1), nproc=8)
            status = dict(t=self.now, info=info, running=[], waiting=[], external=[], queues=[])
            ephemeral.save_json(agent._state_file(self.hid), dict(last_sync=self.now, status=status))
            res = pool.dispatch_pool_lease_start(self.pid, self.hid, jobs[f"j{i}"], t=self.now,
                dispatch_fn=lambda *_: dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy")))
            self.assertTrue(res["confirmed_running"])
            self.assertEqual(res["lease_id"], self.lid)
            pl["active_slots"].append(dict(pl["active_slots"][0], attempt_id=res["attempt_id"], lease_gen=res["gen"]))
            self.save_agent(ephemeral._norm_pool_lease_meta(pl))

        for i in range(5):
            dispatch(i)
        self.assertEqual(len(self.view()["slots"]), 6)
        self.assertEqual(self.view()["reserved_vram_gb"], 6)
        with self.assertRaises(model.ColabPoolError):
            dispatch(6)
        pool.queue_par(*args, 7, t=self.now)
        with self.assertRaises(model.ColabPoolError):
            dispatch(5)
        with self.assertRaises(model.ColabPoolError):
            dispatch(6, util=90)
        dispatch(6)


class SlotRestart(_SlotFixture, LargeTest):
    def resume(self, body, data, *, dt=90):
        program = """import json, sys
from labmon.colab_pool import leases, attempts
from labmon.state import state_root
from labmon import lease
root, pid, hid, iid, now, data = json.load(sys.stdin)
if str(state_root()) != root:
    raise RuntimeError("未继承测试隔离目录")
lease.primary = lambda: True
""" + body
        store.close_all()
        inputs = [str(self.root/"state"), self.pid, self.hid, self.iid, self.now+dt, data]
        result = subprocess.run([sys.executable, "-B", "-c", program], cwd=Path(__file__).resolve().parents[1],
                                input=json.dumps(inputs), encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lost_vm_cutoff_survives_delayed_cleanup(self):
        self.append_slot()
        self.change_card(self.disappear)
        self.resume("""from labmon.colab_pool import provider
from labmon import store
with store.colab_read_conn() as db:
    assert dict(db.execute("SELECT job_name,end_ts FROM colab_attempts")) == {"a": now, "b": now-82}
assert provider.flush_pool_side_effects(pid, t=now+1000)["cleaned"] == 1
""", None, dt=82)
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT job_name,end_ts FROM colab_attempts")), {"a": self.now+82, "b": self.now})

    def test_stopped_before_loss_reconciles_unsent_slot(self):
        self.append_slot()
        self.resume("attempts.confirm_instance_stopped(hid, iid, t=now)", None, dt=10)
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "killed", "b": "queued"})
            self.assertEqual(db.execute("SELECT end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()[0], self.now)

        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), set())
        def inspect(db, state, vm):
            resets = []
            for dt in (20, 125, 500):
                sessions._inspect_orphaned_and_idle_cards_in_tx(
                    db, self.pid, self.owner.name, 120, state, self.now+dt, events=[], pending_lease_resets=resets)
            self.assertEqual(resets, [])
        self.change_card(inspect)

    def test_inferred_requeue_then_success_after_restart(self):
        self.start_request(self.append_slot())
        pool.queue_kill(self.member, "proj-b", self.pid, "b", requeue=True, t=self.now+14,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+20)
        job = dict(id="b", attempt_id="second", status="done", rc=0, end_ts=self.now+13)
        self.resume("leases._reconcile_ephemeral_terminal_jobs(pid, hid, iid, data, now)", dict(jobs=[job]))
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], "done")

    def test_last_cleanup_identity_survives_fresh_process(self):
        self.start_request(self.append_slot())
        def stop(db, state, vm):
            attempts._stop_lease_attempts(db, self.lid, self.now+10, state)
        self.change_card(stop)
        last = dict(instance_id=self.iid, attempt_id="second", lease_id=self.lid, lease_gen=3,
                    stage="cleaned", warm_state="warm_idle")
        leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid, dict(pool_lease=last), self.now+12)
        first = dict(last, attempt_id=self.aid, lease_gen=2, warm_state="busy")
        self.resume("leases._reconcile_pool_lease_sync(pid, hid, iid, data, now)", dict(pool_lease=first))
        vm = self.card_from_disk()
        self.assertEqual((vm["state"], vm["cleaned_attempt_id"], vm["lease_gen"]), ("warm_idle", "second", 3))

    def test_two_refusals_survive_reopen(self):
        slot = self.append_slot()
        one, two = self.start_request(slot), self.start_request(slot, "other")
        for request in (one, one):
            self.assertFalse(leases._reject_start_ack(request, self.now+2, self.refusal())["rolled_back"])
        self.assertEqual(self.card_from_disk()["slot_states"][1]["start_requests"], {"first": "refused", "other": "pending"})
        # 只把原派发请求和回执传给新进程，卡、尝试和另一笔派发的结论均须从隔离库恢复。
        self.resume("""start = leases._StartIdentity(**data[0])
assert leases._reject_start_ack(start, now, data[1])["rolled_back"]
""", [vars(two), self.refusal()])
        self.assert_second_closed("queued")


class SlotLifecycle(_SlotFixture, MediumTest):
    def sample(self, lo, hi, cu=.03):
        with store.colab_write_tx("分摊合成余额") as db:
            billing._settle_cu_delta_in_tx(db, self.pid, self.owner.name, t0=self.now+lo, t1=self.now+hi,
                                           delta_cu=cu, active_count=1, active_recs=[])

    def assert_charged(self, total=.03):
        with store.colab_read_conn() as db:
            rows = db.execute("SELECT attempt_id,sum(round(cu*10000)) FROM colab_cu_ledger GROUP BY attempt_id")
            self.assertEqual(dict(rows), {self.aid: round(total*10000)})
            raw = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()[0]
            self.assertFalse(json.loads(raw).get("reconciled_cu"))

    def done_b(self, at):
        job = dict(id="b", attempt_id="second", status="done", rc=0, end_ts=self.now+20)
        pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), jobs=[job]), t=self.now+at)

    def test_missing_vm_settles_unsent_before_deferred_cleanup(self):
        self.priced_pair()
        self.change_card(self.disappear)
        self.assert_lost_bill()
        self.assertEqual(pool.flush_pool_side_effects(self.pid, t=self.now+1082)["cleaned"], 1)
        self.assert_lost_bill()

    def assert_lost_bill(self):
        store.close_all()
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "killed", "b": "queued"})
            self.assertEqual(dict(db.execute("SELECT job_name,end_ts FROM colab_attempts")), {"a": self.now+82, "b": self.now})
            self.assertEqual(db.execute("SELECT released_at FROM colab_leases").fetchone()[0], self.now+82)
        self.assert_bill({}, .0911, .9089)

    def test_missing_vm_replays_prior_sample(self):
        self.priced_pair()
        self.sample(0, 45, .05)
        self.change_card(self.disappear)
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+90)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 500}, .0411, .9589)

    def test_expiry_holds_one_physical_reservation(self):
        self.priced_pair()
        self.start_running_second()
        with store.colab_write_tx("设置到期时间") as db:
            db.execute("UPDATE colab_leases SET expires_at=?", (self.now+45,))
            for table in ("colab_leases", "colab_attempts"):
                db.execute("UPDATE "+table+" SET meta_json=json_set(meta_json,'$.reserved_cu',0.5)")
            for dt in (44, 45, 50):
                attempts._expire_stale_leases_in_tx(db, self.pid, self.now+dt)
                self.assertEqual(attempts._occupied_pool_slots_in_conn(db, self.pid, {}, self.now+dt), 1)
                self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now+dt), .5)
                self.assertFalse(billing._reserve_cu_check_in_conn(db, self.pid, .99, self.now+dt)[0])
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+90)
        with store.colab_read_conn() as db:
            self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now+90), .1)

    def check_last_cleaned_first(self, release):
        self.append_slot()
        self.start_running_second()
        a, b = self.budget(self.aid, 5), self.budget("second", 6)
        if release:
            def release_vm(db, state, vm):
                vm.update(state="releasing", release_kind="manual", release_reason="明确释卡")
                for slot in model.card_slots(vm):
                    slot.update(compute_state="ended", result_state="not_required")
            self.change_card(release_vm)
            self.inspect_at(120)
        with patch.object(leases, "flush_pool_side_effects"):
            last = dict(stage="cleaned", warm_state="warm_idle")
            leases.reconcile_reset_ack(self.hid, b, last, self.now+121)
            self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-a"})
            store.close_all()
            first = dict(a, lease_gen=a["gen"], stage="cleaned", warm_state="busy")
            leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid, dict(pool_lease=first), self.now+122)
            vm = self.card_from_disk()
            self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), set())
            self.assertEqual(vm["state"], "releasing" if release else "warm_idle")
            self.assertEqual(model.project_vm_identity(vm), dict(attempt_id="second", lease_id=self.lid, lease_gen=3))
            if release:
                with store.colab_read_conn() as db:
                    state = json.loads(model._provider_row(db, self.pid)[0])["grab"]
                stop = next(x for x in state["pending_outbox"] if x["op_id"] == vm["stop_op_id"])
                self.verify_provider_stop(stop["payload"], "second", 3)
            with store.colab_read_conn() as db:
                self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "killed", "b": "killed"})

    def test_last_receipt_before_primary_during_release(self):
        self.check_last_cleaned_first(True)

    def test_last_receipt_before_primary_during_reset(self):
        self.check_last_cleaned_first(False)

    def test_switch_freezes_only_pending_child_and_rechecks_under_lock(self):
        from labmon.colab_pool import provider
        slot = self.append_slot()
        self.switch()
        with patch.object(leases, "is_pool_dispatch_frozen", return_value=False):
            ok, why = leases._verify_start_dispatch_preconditions(
                self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, "r")
        self.assertEqual((ok, why), (False, "frozen"))
        self.assertEqual(self.card_from_disk()["slot_states"][1]["start_requests"], {})
        self.assertTrue(provider.is_pool_lease_frozen(self.pid, t=self.now+2))

    def test_switch_detects_pending_child_before_dispatch(self):
        from labmon.colab_pool import provider
        self.append_slot()
        self.switch()
        self.assertTrue(provider.is_pool_lease_frozen(self.pid, t=self.now+2))

    def switch(self):
        self.change_card(lambda db, state, vm: state.update(lease_owner="old-primary"))

    def test_timeout_switch(self):
        from labmon.colab_pool import provider
        self.timeout_start(self.append_slot())
        self.switch()
        self.assertTrue(provider.is_pool_lease_frozen(self.pid, t=self.now+132))

    def test_switch_running_ack(self):
        start = self.start_request(self.append_slot())
        self.switch()
        ack = dict(data=dict(stage="running", warm_state="busy"))
        result = leases._accept_start_ack(start, self.now+3, ack, "b", "proj-b")
        self.assertFalse(result["confirmed_running"])
        self.assertEqual(self.card_from_disk()["slot_states"][1]["state"], "start_pending")

    def test_frozen_inspection(self):
        slot = self.append_slot()
        self.start_request(slot)
        self.switch()
        pl = self.heartbeat({})["pool_lease"]
        pl["active_slots"].append(dict(slot, stage="running", warm_state="busy", lease_gen=slot["gen"]))
        self.save_agent(pl)
        self.inspect_at(4)
        self.assertEqual(self.card_from_disk()["slot_states"][1]["state"], "start_pending")

    def freeze_safe_failure(self):
        slot = self.priced_pair()
        start = self.start_request(slot)
        leases._accept_start_ack(start, self.now+2, dict(data=dict(stage="accepted")), "b", "proj-b")
        self.switch()
        failed = dict(slot, stage="start_failed", warm_state="start_failed", start_safe=True)
        for bad in (dict(lease_id="other"), dict(lease_gen=3), dict(project="proj-c")):
            pool.on_ephemeral_agent_synced(self.heartbeat(dict(failed, **bad)), t=self.now+3)
        with store.colab_read_conn() as db:
            self.assertIsNone(db.execute("SELECT end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()[0])
        result = pool.on_ephemeral_agent_synced(self.heartbeat(failed), t=self.now+3)
        self.assertTrue(result["frozen_held"])
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()[0], self.now)
        self.assertEqual(self.card_from_disk()["slot_states"][1]["state"], "start_pending")

    def test_frozen_safe_failure_then_stopped(self):
        self.freeze_safe_failure()
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+40)
        self.assert_second_closed("queued")
        self.assert_bill({}, .0444, .9556)

    def test_thaw_safe_failure(self):
        self.freeze_safe_failure()
        self.inspect_at(121)
        self.assertEqual(self.card_from_disk()["slot_states"][1]["attempt_id"], "second")
        self.change_card(lambda db, state, vm: state.update(lease_frozen=False))
        self.inspect_at(122)
        self.assert_second_closed("queued")

    def reserve_single_b(self):
        self.finish(self.aid, self.first["gen"], True)
        result = pool.dispatch_pool_lease_start(self.pid, self.hid, self.second, t=self.now+62,
            dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        self.assertTrue(result["ok"], result)
        return dict(instance_id=self.iid, attempt_id=result["attempt_id"], lease_id=result["lease_id"],
                    project="proj-b", lease_gen=result["gen"], warm_state="start_failed", stage="start_failed", start_safe=True)

    def assert_single_failure(self, pl, expected):
        rec = dict(host_id=self.hid, instance_id=self.iid, colab_pool=self.pid, pool_lease=pl)
        out = pool.on_ephemeral_agent_synced(rec, t=self.now+130)["pool_lease"]
        self.assertTrue(out.get("start_failed_reconciled"), out)
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], expected)
            row = db.execute("SELECT start_ts,end_ts,meta_json FROM colab_attempts WHERE job_name='b'").fetchone()
            self.assertEqual((row[1], json.loads(row[2])["provisional_cu"]), (row[0], 0))

    def test_safe_failure_releasing(self):
        pl = self.reserve_single_b()
        pool.queue_kill(self.owner, "proj-b", self.pid, "b", release=True, t=self.now+63,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        self.inspect_at(125)
        before = self.card_from_disk()
        self.assertEqual((before["state"], before["reset_gen"]), ("releasing", pl["lease_gen"]+1))
        self.assert_single_failure(pl, "killed")
        after = self.card_from_disk()
        self.assertNotEqual(before["stop_op_id"], after["stop_op_id"])
        self.assertEqual((after["state"], after["cleaned_attempt_id"], after["lease_gen"]),
                         ("releasing", pl["attempt_id"], pl["lease_gen"]))

    def test_historical_unknown_request_stays_held(self):
        self.reserve_single_b()
        def downgrade(db, state, vm):
            del vm["start_binding"], vm["start_requests"], vm["start_accepted_at"]
        self.change_card(downgrade)
        self.inspect_at(185)
        vm = self.card_from_disk()
        self.assertEqual((vm["state"], vm["start_requests"]), ("reconcile_hold", {"prior": "unknown"}))

    def test_historical_start(self):
        pl = self.reserve_single_b()
        def downgrade(db, state, vm):
            del vm["start_binding"], vm["start_requests"]
        self.change_card(downgrade)
        self.assertFalse(attempts.start_excluded(self.card_from_disk()))
        self.assert_single_failure(pl, "queued")
        self.inspect_at(185)
        self.assertEqual(self.card_from_disk()["state"], "warm_idle")

    def expire_pair(self):
        self.append_slot()
        self.start_running_second()
        with store.colab_write_tx("物理租约过期") as db:
            db.execute("UPDATE colab_leases SET expires_at=?", (self.now+5,))
            attempts._expire_stale_leases_in_tx(db, self.pid, self.now+5)

    def test_expired_manual(self):
        self.expire_pair()
        sent = []
        pool.queue_kill(self.member, "proj-b", self.pid, "b", t=self.now+6,
                        dispatch_fn=lambda h, op, p: sent.append(p) or dict(ok=True, data=dict(stage="accepted")))
        self.assertEqual((sent[0]["lease_id"], sent[0]["gen"]), (self.lid, 3))

    def test_expired_budget(self):
        self.expire_pair()
        with store.colab_write_tx("待重试的预算停止") as db:
            attempts._update_attempt_meta_in_tx(db, "second", lambda m: m.update(budget_stopped=True) or True)
        request = self.budget("second", 6)
        self.assertEqual((request["lease_id"], request["gen"]), (self.lid, 3))

    def merge_b(self, usage):
        rec = dict(self.heartbeat({}), project="proj-a")
        projects = {self.aid: "proj-a", "second": "proj-b"}
        agent._validate_ephemeral_payload(self.hid, "proj-a", status={}, events=[], regs=[], usage=usage, slot_projects=projects)
        ephemeral.merge_slot_jobs(rec, projects, {}, usage, {}, self.now+30)
        pool.on_ephemeral_agent_synced(rec, t=self.now+30)

    def test_failed_after_stop(self):
        self.priced_pair()
        self.start_running_second()
        pool.queue_kill(self.member, "proj-b", self.pid, "b", t=self.now+10,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        for dt in (20, 18, 20):
            self.merge_b([dict(project="proj-b", name="b", attempt_id="second", rc=1, t0=self.now, t1=self.now+dt)])
        with store.colab_read_conn() as db:
            for table in ("colab_jobs", "colab_attempts"):
                row = db.execute("SELECT status,end_ts FROM "+table+" WHERE status='killed'").fetchone()
                self.assertEqual(tuple(row), ("killed", self.now+18))
            raw = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()[0]
            self.assertEqual(json.loads(raw)["provisional_cu"], .0133)

    def test_short_worker_failure(self):
        self.append_slot()
        self.start_running_second()
        module = fixtures.worker_module(self.root)
        module.time = fixtures.Clock(fixed=self.now+2.21)
        worker = module.Worker("demo")
        worker.info = {}
        rows = []
        worker.usage_add = rows.append
        worker.event = lambda *_args, **_kw: None
        worker.qenv = lambda _: dict(LABMON_ATTEMPT_ID="second")
        q = dict(root=str(self.root), state=str(self.root/"missing"), project="proj-b", jobs="jobs.txt", env="env")
        worker.fail_unstarted(q, dict(name="b"), "启动失败", now=self.now+2.2)
        self.merge_b(rows)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,end_ts FROM colab_jobs WHERE name='b'").fetchone()
            self.assertEqual(tuple(row), ("failed", self.now+2.21))

    def test_safe_failure_crosses_reset_only_for_bound_start(self):
        slot = self.append_slot()
        start = self.start_request(slot)
        leases._accept_start_ack(start, self.now+1, dict(data=dict(stage="accepted")), "b", "proj-b")
        self.assertEqual(self.request_second_reset()["gen"], 3)
        store.close_all()
        failed = dict(slot, stage="start_failed", warm_state="start_failed", start_safe=True)
        for bad in (dict(start_safe=False), dict(lease_gen=3), dict(project="proj-c"), dict(lease_id="wrong")):
            pool.on_ephemeral_agent_synced(self.heartbeat(dict(failed, **bad)), t=self.now+4)
            self.assertEqual(self.card_from_disk()["slot_states"][1]["state"], "resetting")
        pool.on_ephemeral_agent_synced(self.heartbeat(failed), t=self.now+5)
        self.assert_second_closed("killed")
        self.assertEqual(self.view()["attempt_id"], self.aid)

    def test_inferred_requeue_corrects_job_before_next_attempt(self):
        self.append_slot()
        self.start_running_second()
        pool.queue_kill(self.member, "proj-b", self.pid, "b", requeue=True, t=self.now+14,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+20)
        store.close_all()
        self.worker_result("second", "b", 13, 22)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,current_attempt_id,end_ts,rc FROM colab_jobs WHERE name='b'").fetchone()
            self.assertEqual(tuple(row), ("done", "second", self.now+13, 0))

    def test_requeued_success_cannot_replace_newer_attempt(self):
        self.start_request(self.append_slot())
        pool.queue_kill(self.member, "proj-b", self.pid, "b", requeue=True, t=self.now+14,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+20)
        with store.colab_write_tx("同一时刻后继尝试也已回排") as db:
            db.execute("""INSERT INTO colab_attempts(attempt_id,job_id,pool_id,project,job_name,host_id,start_ts,status)
                       SELECT 'later',job_id,pool_id,project,job_name,host_id,?,'killed'
                       FROM colab_attempts WHERE attempt_id='second'""", (self.now+20,))
        self.worker_result("second", "b", 13, 22)
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], "queued")

    def test_safe_failure_after_budget_reset_is_final(self):
        slot = self.append_slot()
        start = self.start_request(slot)
        leases._accept_start_ack(start, self.now+1, dict(data=dict(stage="accepted")), "b", "proj-b")
        self.budget("second", 12)
        failed = dict(slot, stage="start_failed", warm_state="start_failed", start_safe=True)
        pool.on_ephemeral_agent_synced(self.heartbeat(failed), t=self.now+14)
        self.assert_second_closed("killed")
        with store.colab_read_conn() as db:
            meta = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()[0]
            self.assertTrue(json.loads(meta)["budget_stop_confirmed"])

    def test_unsent_primary_stop_skips_remote_reset(self):
        def reserve(db, state, vm):
            leases._reserve_start(vm, dict(gen=vm["lease_gen"]), self.now)
        self.change_card(reserve)
        result = pool.queue_kill(self.owner, "proj-a", self.pid, "a", t=self.now+1,
                                 dispatch_fn=lambda *_: self.fail("首槽从未派发"))
        self.assertTrue(result["confirmed"])
        self.assertEqual(self.card_from_disk()["state"], "warm_idle")
        with store.colab_read_conn() as db:
            self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now+2), 0)
            self.assertEqual(db.execute("SELECT end_ts FROM colab_attempts").fetchone()[0], self.now)

    def test_primary_release_with_two_late_refusals(self):
        def reserve(db, state, vm):
            leases._reserve_start(vm, dict(gen=vm["lease_gen"]), self.now)
            vm["start_requests"] = dict(one="pending", two="pending")
        self.change_card(reserve)
        vm = self.card_from_disk()
        pool.queue_kill(self.owner, "proj-a", self.pid, "a", release=True, t=self.now+1,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        for key in ("one", "two"):
            start = leases._StartIdentity(self.pid, self.hid, self.iid, self.lid, self.aid,
                                          vm["job_id"], vm["lease_gen"], key)
            result = leases._reject_start_ack(start, self.now+2, self.refusal())
            self.assertEqual(result["rolled_back"], key == "two")
            current = self.card_from_disk()
            self.assertEqual(current["state"], "draining_release" if key == "one" else "releasing")
        self.assertTrue(current["stop_op_id"])
        self.assertFalse(leases._reject_start_ack(start, self.now+3, self.refusal())["rolled_back"])
        self.assertEqual(self.card_from_disk()["stop_op_id"], current["stop_op_id"])

    def test_unsent_requeue_returns_committed_status(self):
        self.append_slot()
        out = pool.queue_kill(self.member, "proj-b", self.pid, "b", requeue=True, t=self.now+5)
        self.assert_second_closed("queued")
        self.assertEqual((out["confirmed"], out["requeue"], out["status"]), (True, True, "queued"))

    def test_real_usage_merge_earlier_cutoff_survives_later_duplicate(self):
        rec = self.heartbeat({})
        for dt in (-1, 20, 18, 21):
            usage = dict(name="a", project="proj-a", attempt_id=self.aid, rc=0, t0=self.now, t1=self.now+dt)
            rec["jobs"] = ephemeral._merge_agent_usage("proj-a", rec, rec.get("jobs", []), [], [usage], {}, 0)
            leases._reconcile_ephemeral_terminal_jobs(self.pid, self.hid, self.iid, rec, self.now+30)
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT end_ts FROM colab_attempts").fetchone()[0], self.now+18)
        self.assertEqual(rec["jobs"][0]["end_ts"], self.now+18)

    def test_zero_delta_reprices_partial_shared_tails(self):
        self.priced_pair()
        self.start_running_second()
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+90)
        pool.save_provider_state(self.owner.name, dict(balance=1., updated=self.now+45), t=self.now+95)
        with store.colab_read_conn() as db:
            self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now+96), .05)
            self.assertTrue(billing._reserve_cu_check_in_conn(db, self.pid, .93, self.now+96)[0])
            self.assertEqual({aid: json.loads(raw)["provisional_cu"] for aid, raw in
                db.execute("SELECT attempt_id,meta_json FROM colab_attempts")}, {self.aid: .0167, "second": .0333})

    def test_replay_respects_later_zero_delta_on_other_vm(self):
        self.priced_pair()
        self.start_running_second()
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+90)
        with store.colab_write_tx("两台独立实例共享余额窗口") as db:
            db.execute("UPDATE colab_attempts SET host_id='other',instance_id='other' WHERE attempt_id='second'")
        for dt in (30, 60):
            pool.save_provider_state(self.owner.name, dict(balance=.94, updated=self.now+dt), t=self.now+95)
        with store.colab_write_tx("重放早期正差额窗口") as db:
            def tail():
                raw = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()[0]
                return json.loads(raw)["provisional_cu"]
            self.assertEqual(tail(), .0333)
            billing.record_compute_end(db, self.aid, self.now+100, end_ts=self.now+20, correction=True)
            self.assertEqual(tail(), .0333)

    def test_grab_tasks_and_history_hide_other_job_ids(self):
        def tasks(db, state, vm):
            state["tasks"] = [dict(id=st, status=st, job_id=123, submitted_by=self.member.name) for st in ("waiting", "done")]
        self.change_card(tasks)
        for actor in (self.member, self.third):
            data = views.get_pool_host_view(self.pid, who=actor, t=self.now)["grab"]
            for key in ("tasks", "history"):
                self.assertEqual(data[key][0].get("job_id"), 123 if actor == self.member else None)

    def test_frozen_terminal_cuts_off_before_balance(self):
        self.append_slot()
        self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        self.done_b(20)
        self.sample(20, 47)
        self.assert_charged()
        self.change_card(lambda db, state, vm: state.update(lease_frozen=False))
        self.done_b(50)
        self.assert_charged()

    def test_calibrated_end_replays_prior_windows_once(self):
        self.append_slot()
        self.sample(20, 47)
        self.sample(47, 70, .0001)
        for at in (100, 101):
            self.done_b(at)
            self.assert_charged(.0301)
            with store.colab_read_conn() as db:
                for table in ("colab_attempts", "colab_jobs"):
                    self.assertEqual(db.execute("SELECT end_ts FROM "+table+" WHERE status='done'").fetchone()[0], self.now+20)

    def test_unexecuted_refunds_booked_share(self):
        slot = self.append_slot()
        start = self.start_request(slot)
        self.sample(10, 37)
        self.assertTrue(leases._reject_start_ack(start, self.now+40, self.refusal())["rolled_back"])
        self.assert_charged()

    def budget(self, aid, dt):
        from labmon.colab_pool import budgets
        cand = dict(pool_id=self.pid, host_id=self.hid, instance_id=self.iid, attempt_id=aid, est_cu=5, max_cu=5)
        lid, gen, _ = budgets._claim_budget_stop(cand, self.now+dt)
        return dict(pool_id=self.pid, instance_id=self.iid, attempt_id=aid, lease_id=lid, gen=gen, release=False)

    def test_budget_exit_cuts_off_before_cleanup(self):
        slot = self.append_slot()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, warm_state="busy", stage="running")), t=self.now+2)
        payload = self.budget("second", 12)
        report = dict(slot, lease_gen=payload["gen"], stage="exited", warm_state="resetting")
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+20)
        self.sample(20, 47)
        self.assert_charged()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(report, stage="cleaned", warm_state="busy")), t=self.now+100)
        with store.colab_read_conn() as db:
            self.assertEqual(billing._shared_seconds(db, self.pid, self.now+20, self.now+100), {self.aid: 80})
            row = db.execute("SELECT status,end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row), ("killed", self.now+20))

    def test_synchronous_budget_cleanup_checks_echo_and_preserves_neighbor(self):
        slot = self.append_slot()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, warm_state="busy", stage="running")), t=self.now+2)
        payload = self.budget("second", 12)
        data = dict(stage="cleaned", warm_state="busy")
        for conflict in (dict(attempt_id=self.aid), dict(lease_id="old"), dict(instance_id="old"),
                         dict(lease_gen=payload["gen"]-1), dict(release=True)):
            self.assertFalse(leases.reconcile_reset_ack(self.hid, payload, dict(data, **conflict), self.now+14))
        self.assertEqual(len(self.view()["slots"]), 2)
        leases.reconcile_reset_ack(self.hid, payload, data, self.now+15)
        leases.reconcile_reset_ack(self.hid, payload, data, self.now+16)
        self.assertEqual([s["attempt_id"] for s in self.view()["slots"]], [self.aid])
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "running", "b": "killed"})

    def test_budget_cleaned_after_upgrade_does_not_clear_release(self):
        from labmon.colab_pool import budgets
        def upgrade(hid, op, payload):
            pool.queue_kill(self.owner, "proj-a", self.pid, "a", release=True, t=self.now+13,
                            dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
            return dict(ok=True, data=dict(stage="cleaned", warm_state="warm_idle"))
        def force_budget(db, state, vm):
            attempts._update_attempt_meta_in_tx(db, self.aid, lambda m: m.update(max_cu=.001, cu_rate=10) or True)
        self.change_card(force_budget)
        result = budgets.check_cu_budgets(self.pid, t=self.now+12, dispatch_fn=upgrade)
        self.assertEqual(result["stopped"][0]["stage"], "accepted")
        with store.colab_read_conn() as db:
            vm = json.loads(model._provider_row(db, self.pid)[0])["grab"]["warm_cards"][self.hid]
            self.assertEqual((vm["state"], vm["attempt_id"], vm["reset_gen"]), ("draining_release", self.aid, 3))
            status, meta = db.execute("SELECT status,meta_json FROM colab_attempts").fetchone()
            self.assertEqual(status, "stopping")
            self.assertFalse(json.loads(meta).get("budget_stop_confirmed"))

    def inspect_at(self, dt):
        self.change_card(lambda db, state, vm: sessions._inspect_orphaned_and_idle_cards_in_tx(
            db, self.pid, self.owner.name, 120, state, self.now+dt, events=[]))

    def test_reset_timeout_retries_same_generation_after_reconnect(self):
        payload = self.budget(self.aid, 1)
        self.inspect_at(92)
        vm = self.card_from_disk()
        self.assertEqual((vm["state"], vm["hold_from"]), ("reconcile_hold", "reset_timeout"))
        retry = []
        with patch.object(sessions, "_online_pool_agent_host", return_value={}):
            self.change_card(lambda db, state, vm: sessions._inspect_orphaned_and_idle_cards_in_tx(
                db, self.pid, self.owner.name, 120, state, self.now+93, events=[], pending_lease_resets=retry))
        self.assertEqual(self.card_from_disk()["state"], "resetting")
        self.assertEqual([(r["payload"]["gen"], r["payload"]["release"]) for r in retry], [(payload["gen"], False)])
        self.assertNotIn("stop_op_id", self.card_from_disk())

    def test_deadline_wait_reset_then_requeue(self):
        wait = dict(root=f"/tmp/labmon/leases/{self.aid}/work", project="proj-a", name="a", held="deadline")
        def inspect(dt, running=(), **changes):
            status = dict(t=self.now+dt, running=list(running), waiting=[dict(wait, **changes)])
            ephemeral.save_json(agent._state_file(self.hid), dict(last_sync=self.now+dt, status=status))
            self.inspect_at(dt)
            return self.card_from_disk()
        for dt in (1, 2, 40, 40):
            self.assertEqual(inspect(dt)["state"], "busy")
        self.assertEqual(inspect(50, [dict(attempt_id=self.aid, pid=321)])["state"], "busy")
        self.assertEqual(inspect(60, root="/other/work")["state"], "busy")
        self.assertEqual(inspect(70, held="pause")["state"], "busy")
        self.assertEqual(inspect(80)["state"], "busy")
        card = inspect(90)
        self.assertEqual(card["state"], "resetting")
        self.assertFalse(card["reset_release"])
        payload = leases.dispatch_pool_lease_reset(self.pid, self.hid, lease_id=self.lid, attempt_id=self.aid,
            instance_id=self.iid, gen=card["reset_gen"], release=False, dispatch_fn=lambda hid, op, data: data)
        self.assertTrue(payload["idle_only"])
        self.assertEqual(inspect(91)["reset_gen"], card["reset_gen"])
        def job():
            with store.colab_read_conn() as db:
                return tuple(db.execute("SELECT status,current_attempt_id FROM colab_jobs WHERE name='a'").fetchone())
        self.assertEqual(job(), ("stopping", self.aid))
        pl = dict(lease_id=self.lid, attempt_id=self.aid, lease_gen=card["reset_gen"],
                  warm_state="warm_idle", stage="cleaned", drained=False)
        rec = dict(self.heartbeat({}), pool_lease=pl, drained=False)
        pool.on_ephemeral_agent_synced(rec, t=self.now+92)
        self.assertEqual(job(), ("queued", None))
        self.assertEqual(self.card_from_disk()["state"], "warm_idle")

    def test_deadline_only_resets_waiting_slot(self):
        self.append_slot()
        self.start_running_second()
        waiting = dict(attempt_id=self.aid, project="proj-a", name="a", held="deadline")
        for dt in (50, 60):
            status = dict(t=self.now+dt, running=[dict(attempt_id="second")], waiting=[waiting])
            ephemeral.save_json(agent._state_file(self.hid), dict(last_sync=self.now+dt, status=status))
            self.inspect_at(dt)
        first, second = self.card_from_disk()["slot_states"]
        self.assertEqual(first["state"], "resetting")
        self.assertFalse(first["reset_release"])
        self.assertEqual(second["state"], "busy")
        self.assertEqual(second["attempt_id"], "second")
        # 邻槽先清理，剩余槽恢复为单槽后仍不得发送终止信号。
        vm = self.card_from_disk()
        model.remove_cleaned_slot(vm, vm["slot_states"][1])
        self.assertTrue(vm["reset_idle_only"])

    def test_old_agent_keeps_binding_and_tail(self):
        pl = self.heartbeat({})["pool_lease"]
        old = {k: v for k, v in pl.items() if k not in ("active_slots", "active_attempt_ids", "completed_slots", "slot_protocol")}
        self.save_agent(old)
        with self.assertRaisesRegex(model.ColabPoolError, "多槽协议"):
            self.append_slot()
        self.assertFalse(self.card_from_disk().get("slot_batch"))
        def upload(lease):
            mapping = leases.verified_slot_projects(self.pid, self.hid, self.iid, lease)
            row = dict(attempt_id=self.aid, project="proj-a")
            agent._validate_ephemeral_payload(self.hid, "proj-a", status=dict(running=[row]), events=[row],
                                              usage=[row], regs=[], slot_projects=mapping)
            with self.assertRaises(agent.U.Denied):
                agent._validate_ephemeral_payload(self.hid, "proj-a", status={}, events=[], regs=[],
                    usage=[dict(row, project="proj-b")], slot_projects=mapping)
        upload(old)
        self.save_agent(pl)
        start = self.start_request(self.append_slot())
        self.assertTrue(leases._reject_start_ack(start, self.now+2, self.refusal())["rolled_back"])
        self.assert_second_closed("queued")
        upload(pl)

    def test_root_and_slot_visibility(self):
        self.append_slot()
        def set_fields(db, state, vm):
            for card in [vm, *model.card_slots(vm)]:
                card.update(guard_state="active", guard_version=1, drive_stage="finalizing", drive_verified="proof",
                            guard_reason="result_unconfirmed", result_state="pending")
        self.change_card(set_fields)
        for viewer in (self.member, self.third):
            card = views.get_pool_host_view(self.pid, who=viewer, t=self.now)["warm_cards"][0]
            for obj in [card, *card["slots"]]:
                for key in ("drive_stage", "drive_verified", "guard_state", "guard_version", "guard_reason", "result_state"):
                    self.assertNotIn(key, obj)
                own = obj.get("owner") == viewer.name
                self.assertEqual("attempt_id" in obj, own)
                self.assertEqual("job_id" in obj, own)
        self.assertEqual(self.view()["drive_verified"], "proof")
        self.change_card(lambda db, state, vm: model.card_slots(vm)[0].update(result_state="confirmed"))
        self.start_running_second()
        self.finish(self.aid, self.first["gen"], False)
        self.change_card(set_fields)
        card = views.get_pool_host_view(self.pid, who=self.member, t=self.now)["warm_cards"][0]
        self.assertEqual(card["attempt_id"], "second")
        self.assertNotIn("drive_stage", card)
        self.assertNotIn("drive_verified", card)

    def start_running_second(self):
        slot = self.card_from_disk()["slot_states"][1]
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, warm_state="busy", stage="running")), t=self.now+1)

    def test_rescue_counts_vms_and_earliest_deadlines(self):
        self.append_slot()
        def rescue(db, state, vm):
            vm.update(guard_version=1)
            for i, slot in enumerate(model.card_slots(vm)):
                slot.update(sync_failed=True, rescue_until=50+i, rescue_hard_until=80-i)
        self.change_card(rescue)
        summary = views.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        self.assertEqual([summary[k] for k in ("managed_unconfirmed", "guarded_count", "rescue_count")], [1, 1, 1])
        self.assertEqual((summary["rescue_until"], summary["rescue_hard_until"]), (50, 79))

    def test_revoke_before_delivery(self):
        from labmon.colab_pool import revocation
        self.append_slot()
        revocation.remove_member(self.pid, self.member.name, who=self.owner, t=self.now+1)
        self.assert_second_closed("killed")
        self.assertEqual(self.view()["attempt_id"], self.aid)

    def test_cancel_before_prepare_blocks_late_delivery(self):
        root = self.root/"guard"/"vm"
        root.mkdir(parents=True)
        vm = dict(instance_id=self.iid, host_id=self.hid, worker_home=str(root), guard_version=1, board_seen=1,
                  vm_launch_op_id="launch", idle_release_s=0)
        guard._bind(vm, dict(attempt_id=self.aid, lease_id=self.lid, gen=1, ckpt_dir=str(root/"a")), 1)
        guard.publish_guard_state(root, vm)
        control = dict(vm, append_slot=True, next_gen=2)
        cancel = dict(control, drive_action="cancel_prepare", cancel_attempt_id="second")
        self.assertTrue(guard.update_control(root, cancel, 2))
        self.assertFalse(guard.update_control(root, dict(control, prepare="second"), 3))
        self.assertFalse(guard.update_control(root, dict(cancel, next_gen=3), 4))
        self.assertTrue(guard.update_control(root, cancel, 5))
        self.assertTrue(guard.update_control(root, dict(control, prepare="third"), 6))
        self.assertTrue(guard.update_control(root, cancel, 7))
        self.assertEqual(guard.read_guard_state(root)["prepare"], "third")

    def test_prepared_append_cancel_after_first_exits(self):
        from labmon.colab_pool import sync
        from tests.test_colab_auto_sync import _cancel_client, cancel_idle_sample
        self.change_card(lambda db, state, vm: vm.update(vm_launch_op_id="launch"))
        plan = dict(mode="auto", version=1, relative_dir="demo", binding_id="key", binding_generation=1, pull=True)
        with patch.object(leases.DP, "plan_for", return_value=plan):
            self.append_slot(prepared=True)
        root = self.root/"guard"/"vm"
        root.mkdir(parents=True)
        vm = dict(instance_id=self.iid, host_id=self.hid, worker_home=str(root), guard_version=1, board_seen=1,
                  vm_launch_op_id="launch", idle_release_s=0)
        guard._bind(vm, dict(attempt_id=self.aid, lease_id=self.lid, gen=1, ckpt_dir=str(root/"a")), 1)
        guard.publish_guard_state(root, vm)
        self.assertTrue(guard.update_control(root, dict(vm, append_slot=True, prepare="second", next_gen=2), 9))
        self.finish(self.aid, 1, True)
        self.assertIn("append_cancel", self.card_from_disk())
        vm = guard.read_guard_state(root)
        vm.update(cleaned=True, compute_state="ended", guard_state="idle", lease_gen=2)
        guard.publish_guard_state(root, vm)
        self.change_card(lambda db, state, card: card.update(guard_version=1, sync_protocol=1, guard_state="idle", result_state="not_required"))
        hb = cancel_idle_sample(self.pid, self.card_from_disk(), self.now+70)
        def exchange(receipts):
            jobs = []
            self.change_card(lambda db, state, card: sync.exchange(
                db, self.pid, state, hb, dict(sync_receipts=receipts), self.now+70, jobs))
            return jobs
        job, = exchange([])
        host, cancel = _cancel_client(self, job, root)
        def remote(name, current, *, deadline=None, **control):
            if not control.get("drive_action"):
                return dict(guard.read_guard_state(root), prepare_cancel_capability="native")
            accepted = guard.update_control(root, dict(current, **control), 71)
            state = guard.read_guard_state(root)
            return dict(state, accepted=accepted, **guard.prepare_summary(state))
        host._vm_status = remote
        host.auto_sync.step(cancel)
        receipt, = host.auto_sync.receipts()
        self.assertEqual(exchange([dict(receipt, lease_gen=7)]), [job])
        self.assertFalse(exchange([receipt]))
        self.assertNotIn("append_cancel", self.card_from_disk())
        self.assertNotIn("prepare", guard.read_guard_state(root))
        self.assertTrue(guard.claim_release(root, guard.identity(vm), now_mono=100, immediate=True,
                                            inspect=lambda _: ("ended", "not_required")))

    def test_release_retargets_after_primary_cleanup(self):
        self.start_request(self.append_slot())
        def expire(db, state, vm):
            vm.update(state="releasing", release_kind="manual", release_reason="明确释卡")
            for slot in model.card_slots(vm):
                attempts._mark_card_resetting_in_tx(db, slot, hid=self.hid, now=self.now)
                slot.update(compute_state="ended", result_state="not_required")
        self.change_card(expire)
        self.inspect_at(120)
        first = self.card_from_disk()
        self.assertEqual((first["state"], first["attempt_id"], first["lease_gen"]), ("releasing", self.aid, 2))
        clean = dict(instance_id=self.iid, lease_id=self.lid, attempt_id=self.aid, lease_gen=2,
                     stage="cleaned", warm_state="busy", result_state="not_required")
        with patch.object(leases, "flush_pool_side_effects"):
            leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid, dict(pool_lease=clean), self.now+122)
        for tick in (122, 185, 250):
            self.inspect_at(tick)
            card = self.card_from_disk()
            self.assertEqual((card["state"], card["attempt_id"], card["lease_gen"]), ("releasing", "second", 3))
            self.assertNotEqual(card["stop_op_id"], first["stop_op_id"])
            with store.colab_read_conn() as db:
                state = json.loads(model._provider_row(db, self.pid)[0])["grab"]
                cmd = next(x for x in state["pending_outbox"] if x["op_id"] == card["stop_op_id"])
                self.assertEqual(guard.identity(cmd["payload"]), guard.identity(card))

        self.verify_provider_stop(cmd["payload"], "second", 3)
        last = dict(clean, attempt_id="second", lease_gen=3, warm_state="warm_idle")
        leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid, dict(pool_lease=last), self.now+251)
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), set())
        self.assertEqual(self.view()["slots"], [])
        self.inspect_at(315)
        card = self.card_from_disk()
        self.assertEqual(card["state"], "releasing")
        self.assertEqual(model.project_vm_identity(card), dict(attempt_id="second", lease_id=self.lid, lease_gen=3))

    def test_manual_ack_after_exit_uses_receive_time(self):
        self.priced_pair()
        self.start_running_second()
        clock = fixtures.Clock(fixed=self.now+15).install(self)
        def dispatch(host, op, request):
            clock.advance(5)
            report = dict(request, lease_gen=request["gen"], stage="exited", warm_state="resetting")
            pool.on_ephemeral_agent_synced(self.heartbeat(report))
            store.close_all()
            clock.advance(2)
            return dict(ok=True, data=dict(stage="cleaned", warm_state="busy"))
        pool.queue_kill(self.member, "proj-b", self.pid, "b", dispatch_fn=dispatch, t=self.now+15)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row), ("killed", self.now+20))
        pool.save_provider_state(self.owner.name, dict(balance=.97, updated=self.now+27, active=1), t=self.now+27)
        self.worker_result(self.aid, "a", 27, 28)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 152, ("pool_job", self.member.name, "second"): 148}, 0, .97)

    def test_budget_ack_after_exit_uses_receive_time(self):
        from labmon.colab_pool import budgets
        slot = self.priced_pair()
        self.start_request(slot)
        payload = self.budget("second", 12)
        clock = fixtures.Clock(fixed=self.now+15).install(self)
        def dispatch(host, op, request):
            clock.advance(5)
            report = dict(slot, lease_gen=payload["gen"], stage="exited", warm_state="resetting")
            pool.on_ephemeral_agent_synced(self.heartbeat(report))
            store.close_all()
            clock.advance(2)
            return dict(ok=True, data=dict(stage="cleaned", warm_state="busy"))
        cand = dict(pool_id=self.pid, host_id=self.hid, instance_id=self.iid, attempt_id="second", est_cu=5, max_cu=5)
        result = budgets._dispatch_budget_stop(cand, self.now+15, self.lid, payload["gen"], dispatch, None)
        self.assertEqual(result[:2], (True, True))
        self.done_b(25)
        for t in (20, 18):
            if t == 18:
                job = dict(id="b", attempt_id="second", status="done", rc=0, end_ts=self.now+t)
                pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), jobs=[job]), t=self.now+26)
            with store.colab_read_conn() as db:
                for table in ("colab_jobs", "colab_attempts"):
                    self.assertEqual(tuple(db.execute("SELECT status,end_ts FROM "+table+" WHERE status='done'").fetchone()),
                                     ("done", self.now+t))

        pool.save_provider_state(self.owner.name, dict(balance=.97, updated=self.now+27, active=1), t=self.now+27)
        self.worker_result(self.aid, "a", 27, 28)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 167, ("pool_job", self.member.name, "second"): 133}, 0, .97)

    def priced_pair(self):
        slot = self.append_slot()
        pool.save_provider_state(self.owner.name, dict(balance=1., updated=self.now), t=self.now)
        with store.colab_write_tx("固定费率") as db:
            for table in ("colab_attempts", "colab_leases"):
                db.execute("UPDATE "+table+" SET meta_json=json_set(meta_json,'$.cu_rate',4,'$.rate_delta',4)")
        return slot

    def assert_bill(self, entries, provisional, available):
        store.close_all()
        with store.colab_read_conn() as db:
            rows = db.execute("SELECT kind,user,attempt_id,SUM(round(cu*10000)) FROM colab_cu_ledger GROUP BY 1,2,3")
            actual = {(k, user, aid): units for k, user, aid, units in rows}
            self.assertEqual(sum(actual.values()), sum(entries.values()))
            self.assertEqual(actual, entries)
            tails = {aid: json.loads(raw).get("provisional_cu", 0) for aid, raw in
                     db.execute("SELECT attempt_id,meta_json FROM colab_attempts")}
            self.assertEqual(tails, {self.aid: provisional, "second": 0})
            remaining = billing._pool_balance_cu_in_conn(db, self.pid)-billing._reserved_cu_in_conn(db, self.pid, self.now+100)
            self.assertAlmostEqual(remaining, available)
            self.assertFalse(billing._reserve_cu_check_in_conn(db, self.pid, available+.01, self.now+100)[0])
            self.assertTrue(billing._reserve_cu_check_in_conn(db, self.pid, available, self.now+100)[0])

    def worker_result(self, aid, name, end, dt):
        job = dict(id=name, attempt_id=aid, status="done", rc=0, end_ts=self.now+end)
        pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), jobs=[job]), t=self.now+dt)

    def check_replay(self, order):
        slot = self.priced_pair()
        report = dict(slot, lease_gen=3, autonomous_timeout=True, warm_state="resetting", stage="accepted")
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+2)
        self.worker_result(self.aid, "a", 10, 14)
        pool.save_provider_state(self.owner.name, dict(balance=.97, updated=self.now+27, active=1), t=self.now+27)
        if order == "late":
            pool.on_ephemeral_agent_synced(self.heartbeat(dict(report, stage="exited")), t=self.now+40)
            store.close_all()
            with store.colab_read_conn() as db:
                row = db.execute("SELECT state,released_at FROM colab_leases WHERE lease_id=?", (self.lid,)).fetchone()
                self.assertEqual(tuple(row), ("released", self.now+40))
        if order == "frozen":
            self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        self.worker_result("second", "b", 10, 45 if order == "late" else 40)
        if order == "frozen":
            store.close_all()
            self.change_card(lambda db, state, vm: state.update(lease_frozen=False))
            self.inspect_at(42)
        self.worker_result("second", "b", 10, 46)
        # 首槽退出后物理租约已移交仍在占卡的 member，重算空转归属 member（#1516）
        self.assert_bill({("pool_job", self.owner.name, self.aid): 37, ("pool_job", self.member.name, "second"): 74,
                          ("pool_idle", self.member.name, None): 189}, 0, .97)

    def test_billing_worker_first(self):
        self.check_replay("early")

    def test_billing_worker_after_release(self):
        self.check_replay("late")

    def test_billing_worker_frozen(self):
        self.check_replay("frozen")

    def test_unreported_neighbor_reprices_before_admission(self):
        self.priced_pair()
        self.worker_result(self.aid, "a", 90, 90)
        self.assert_second_closed("queued")
        self.assert_bill({}, .1, .9)
        with store.colab_read_conn() as db:
            self.assertEqual(billing._shared_seconds(db, self.pid, self.now, self.now+100), {self.aid: 90})
            self.assertFalse(billing._reserve_cu_check_in_conn(db, self.pid, .95, self.now+100)[0])

    def test_partial_sample_and_late_neighbor_end(self):
        self.priced_pair()
        pool.save_provider_state(self.owner.name, dict(balance=.97, updated=self.now+27, active=1), t=self.now+27)
        self.worker_result(self.aid, "a", 90, 90)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 300}, .07, .9)
        self.worker_result(self.aid, "a", 81, 91)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 300}, .06, .91)

    def test_unsent_timeout_then_first_exit(self):
        self.append_slot()
        self.inspect_at(140)
        self.assert_second_closed("queued")
        store.close_all()
        self.finish(self.aid, self.first["gen"], True)
        self.assertEqual(self.view()["state"], "warm_idle")

    def test_first_timeout_already_cleaned(self):
        self.append_slot()
        pl = dict(instance_id=self.iid, attempt_id=self.aid, lease_id=self.lid, lease_gen=2,
                  warm_state="warm_idle", stage="cleaned", autonomous_timeout=True)
        pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), pool_lease=pl), t=self.now+15)
        self.assert_second_closed("queued")
        self.assertEqual(self.view()["state"], "warm_idle")

    def test_stop_before_dispatch_is_local(self):
        self.append_slot()
        pool.queue_kill(self.member, "proj-b", self.pid, "b", dispatch_fn=lambda *_: self.fail("不应发重置"), t=self.now+5)
        self.assert_second_closed("killed")
        self.assertEqual(self.view()["attempt_id"], self.aid)

    def test_expire_before_dispatch(self):
        self.append_slot()
        pool.release_lease(self.lid, state="expired", t=self.now+5)
        self.assert_second_closed("killed")
        self.assertEqual(self.card_from_disk()["reset_attempt_id"], self.aid)

    def test_late_refusal_after_budget_stop(self):
        start = self.start_request(self.append_slot())
        self.assertEqual(self.budget("second", 12)["gen"], 3)
        self.assertEqual(self.card_from_disk()["slot_states"][1]["start_binding"]["gen"], 2)
        self.assertTrue(leases._reject_start_ack(start, self.now+13, self.refusal())["rolled_back"])
        self.assert_second_closed("killed")

    def test_offline_then_rejected(self):
        slot = self.append_slot()
        res = dict(slot, payload=slot)
        with patch.object(leases, "_online_pool_agent_host", return_value=None):
            self.assertEqual(leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now)["reason"], "offline")
        out = leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now+1, dispatch_fn=lambda *_: self.refusal())
        self.assertTrue(out["rolled_back"])
        self.assert_second_closed("queued")

    def test_one_unknown_remains_held(self):
        slot = self.append_slot()
        one, two = self.start_request(slot), self.start_request(slot, "other")
        leases._reject_start_ack(one, self.now+2, self.refusal())
        leases._reject_start_ack(two, self.now+3, dict(ok=False, rc=255))
        store.close_all()
        self.inspect_at(140)
        self.assertEqual(self.view()["slots"][1]["state"], "reconcile_hold")
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], "running")

    def check_instance_order(self, late):
        slot = self.priced_pair()
        pl = dict(slot, lease_gen=3, autonomous_timeout=True, warm_state="resetting", stage="accepted")
        pool.on_ephemeral_agent_synced(self.heartbeat(pl), t=self.now+12)
        if not late:
            self.worker_result("second", "b", 15, 15)
        attempts.confirm_instance_stopped(self.hid, self.iid, t=self.now+15)
        store.close_all()
        if late:
            job = dict(id="b", attempt_id="second", status="done", rc=0, end_ts=self.now+14)
            for iid in ("wrong", None):
                pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), instance_id=iid, jobs=[job]), t=self.now+16)
            with store.colab_read_conn() as db:
                row = db.execute("SELECT status,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
                self.assertEqual((row[0], json.loads(row[1])["inferred_source"]), ("killed", "instance_stopped"))
        self.worker_result("second", "b", 15, 16)
        with store.colab_read_conn() as db:
            for table in ("colab_attempts", "colab_jobs"):
                row = db.execute("SELECT status,rc,end_ts FROM "+table+" WHERE status='done'").fetchone()
                self.assertEqual(tuple(row), ("done", 0, self.now+15))
            self.assertEqual(db.execute("SELECT released_at FROM colab_leases").fetchone()[0], self.now+15)
        pool.save_provider_state(self.owner.name, dict(balance=.97, updated=self.now+15), t=self.now+17)
        self.assert_bill({("pool_job", self.owner.name, self.aid): 100, ("pool_job", self.member.name, "second"): 200}, 0, .97)

    def test_instance_before_real_result(self):
        self.check_instance_order(True)

    def test_instance_after_real_result(self):
        self.check_instance_order(False)

    def timeout_start(self, slot):
        ok, why = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+110, "first")
        self.assertTrue(ok, why)
        self.change_card(lambda db, state, vm: sessions._inspect_orphaned_and_idle_cards_in_tx(
            db, self.pid, self.owner.name, 120, state, self.now+131, events=[]))
        self.assertEqual(self.view()["slots"][1]["state"], "reconcile_hold")
        return self.start_identity(slot)

    def test_late_rejection_after_timeout_only_for_matching_dispatch(self):
        from dataclasses import replace
        start = self.timeout_start(self.append_slot())
        for identity in (replace(start, lease_gen=1), replace(start, iid="old"), replace(start, lid="other")):
            self.assertFalse(leases._reject_start_ack(identity, self.now+132, self.refusal())["rolled_back"])
        wrong = self.refusal()
        wrong["data"]["attempt_id"] = self.aid
        self.assertFalse(leases._reject_start_ack(start, self.now+132, wrong)["rolled_back"])
        self.assertTrue(leases._reject_start_ack(start, self.now+132, self.refusal())["rolled_back"])
        self.assertEqual(len(self.view()["slots"]), 1)
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "running", "b": "queued"})

    def test_late_acceptance_prevents_timeout_rollback(self):
        start = self.timeout_start(self.append_slot())
        leases._accept_start_ack(start, self.now+132, dict(data=dict(stage="accepted")), "b", "proj-b")
        self.assertFalse(leases._reject_start_ack(start, self.now+133, self.refusal())["rolled_back"])
        self.assertEqual(len(self.view()["slots"]), 2)

    def test_first_exit_cancels_only_unsent_reservation(self):
        slot = self.append_slot()
        self.finish(self.aid, self.first["gen"], True)
        ok, _ = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+65, "first")
        self.assertFalse(ok)
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "done", "b": "queued"})
            self.assertEqual(db.execute("SELECT state FROM colab_leases").fetchone()[0], "released")
        self.assertEqual(self.view()["state"], "warm_idle")

    def test_first_exit_does_not_revoke_inflight(self):
        slot = self.append_slot()
        ok, _ = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+1, "first")
        self.assertTrue(ok)
        self.finish(self.aid, self.first["gen"], False)
        self.assertNotIn("attempt_id", self.view())
        self.assertEqual(self.card_from_disk()["attempt_id"], "second")
        self.assertTrue(leases._reject_start_ack(self.start_identity(slot), self.now+70, self.refusal())["rolled_back"])

    def test_refused_last_append_does_not_pin_previous_vm_identity(self):
        start = self.start_request(self.append_slot())
        self.finish(self.aid, self.first["gen"], True)
        self.assertTrue(leases._reject_start_ack(start, self.now+70, self.refusal())["rolled_back"])
        vm = self.card_from_disk()
        self.assertEqual(model.project_vm_identity(vm)["attempt_id"], self.aid)
        next_job = pool.dispatch_pool_lease_start(self.pid, self.hid, self.second, t=self.now+71,
            dispatch_fn=lambda *_: dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy")))
        self.assertTrue(next_job["ok"], next_job)
        identity = model.project_vm_identity(self.card_from_disk())
        self.assertEqual(identity, dict(attempt_id=next_job["attempt_id"], lease_id=next_job["lease_id"],
                                        lease_gen=next_job["gen"]))

    def test_auto_append_refusal_never_counts_against_running_neighbor(self):
        from labmon.colab_pool import sync
        self.change_card(lambda db, state, vm: vm.update(vm_launch_op_id="launch", start_fail_count=2))
        plan = dict(mode="auto", version=1, relative_dir="demo", binding_id="key", binding_generation=1, pull=True)
        with patch.object(leases.DP, "plan_for", return_value=plan), patch.object(leases.DP, "valid_start", return_value=True):
            start = self.start_request(self.append_slot(prepared=True))
        self.assertTrue(leases._reject_start_ack(start, self.now+2, self.refusal())["rolled_back"])
        self.assertFalse(leases._reject_start_ack(start, self.now+3, self.refusal())["rolled_back"])
        def cancel(db, state, vm):
            from tests.test_colab_auto_sync import cancel_receipt
            ack = cancel_receipt(vm["append_cancel"])
            self.assertNotIn("release_after_cancel", vm)
            sync.exchange(db, self.pid, state, dict(sync_protocol=1), dict(sync_receipts=[ack]), self.now+4, [])
            self.assertNotIn("append_cancel", vm)
            self.assertEqual((vm["state"], vm["attempt_id"], vm["start_fail_count"]), ("busy", self.aid, 2))
            self.assertNotIn("stop_op_id", vm)
        self.change_card(cancel)

    def test_last_append_release_waits_for_cancel_after_refusal(self):
        from labmon.colab_pool import sync
        self.change_card(lambda db, state, vm: vm.update(vm_launch_op_id="launch"))
        plan = dict(mode="auto", version=1, relative_dir="demo", binding_id="key", binding_generation=1, pull=True)
        with patch.object(leases.DP, "plan_for", return_value=plan):
            with patch.object(leases.DP, "valid_start", return_value=True):
                start = self.start_request(self.append_slot(prepared=True))
        self.finish(self.aid, self.first["gen"], True)
        pool.queue_kill(self.owner, "proj-b", self.pid, "b", release=True, t=self.now+65,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        self.assertTrue(leases._reject_start_ack(start, self.now+70, self.refusal())["rolled_back"])
        vm = self.card_from_disk()
        self.assertNotIn("stop_op_id", vm)
        self.assertTrue(vm["release_after_cancel"])
        from tests.test_colab_auto_sync import cancel_receipt
        ack = cancel_receipt(vm["append_cancel"])
        def exchange(db, state, card):
            from tests.test_colab_auto_sync import cancel_idle_sample
            card.update(guard_version=1, sync_protocol=1, guard_state="idle", result_state="not_required")
            hb = cancel_idle_sample(self.pid, card, self.now+71)
            jobs = []
            self.assertFalse(sync.exchange(db, self.pid, state, hb, {}, self.now+71, jobs))
            self.assertEqual(len(jobs), 1)
            sync.exchange(db, self.pid, state, hb, dict(sync_receipts=[ack]), self.now+72, [])
            self.assertEqual(card["state"], "releasing")
            self.assertNotIn("append_cancel", card)
            self.assertEqual(model.project_vm_identity(card)["attempt_id"], self.aid)
        self.change_card(exchange)

    def test_timeout_inference_replaced_by_real_success_once(self):
        slot = self.append_slot()
        report = dict(slot, lease_gen=slot["gen"]+1, autonomous_timeout=True, warm_state="resetting", stage="accepted")
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+12)
        report.update(stage="exited")
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+15)
        for status, rc in (("done", 0), ("failed", 1)):
            rec = dict(self.heartbeat(report), jobs=[dict(id="b", attempt_id="second", status=status, rc=rc)])
            pool.on_ephemeral_agent_synced(rec, t=self.now+16)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,rc,end_ts,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:3]), ("done", 0, self.now+15))
            self.assertEqual(json.loads(row[3])["timeout_requested_at"], self.now+12)
            self.assertEqual(tuple(db.execute("SELECT status,rc,end_ts FROM colab_jobs WHERE name='b'").fetchone()), tuple(row[:3]))

    def verify_provider_stop(self, payload, aid, gen):
        from labmon import colab_host
        from unittest.mock import Mock
        daemon = Mock(colab_config=None, colab_auth=None, idle_release_s=None)
        daemon._stop_needs_review = lambda p: colab_host.ColabHostDaemon._stop_needs_review(daemon, p)
        daemon.state.managed_sessions.return_value = {self.hid: dict(endpoint="demo", guard_version=1)}
        daemon._session_cards.return_value = daemon.state.managed_sessions.return_value
        daemon._vm_status.return_value = dict(attempt_id=aid, lease_gen=gen, lease_id=self.lid, release_claimed=True)
        live = [dict(name=self.hid, endpoint="demo")]
        with patch.object(colab_host.CC, "session_guard"), patch.object(colab_host, "list_colab_sessions", return_value=(live, None, None)), \
                patch.object(colab_host, "stop_colab_session", return_value=dict(ok=True)) as stop:
            self.assertTrue(colab_host.ColabHostDaemon._verified_stop(daemon, self.hid, payload)["ok"])
            stop.assert_called_once()

    def check_shared_release(self, expired):
        self.start_request(self.append_slot())
        def inspect(db, state, vm):
            a, b = model.card_slots(vm)
            for slot in (a, b):
                attempts._mark_card_resetting_in_tx(db, slot, hid=self.hid, now=self.now)
                slot.update(compute_state="ended", result_state="not_required")
                if expired:
                    slot.update(sync_failed=True, rescue_started_at=self.now, rescue_hard_until=self.now+10)
            for dt in (89, 10000, 10061):
                sessions._inspect_orphaned_and_idle_cards_in_tx(db, self.pid, self.owner.name, 120, state, self.now+dt, events=[])
                if expired:
                    self.assertEqual(vm["state"], "reconcile_hold")
                    self.assertFalse(any(c["op"] == "stop" for c in state["pending_outbox"]))
                    continue
                if dt == 89:
                    self.assertNotEqual(vm["state"], "releasing")
                    continue
                self.assertTrue(all(slot.get("hold_from") == "reset_timeout" for slot in model.card_slots(vm)))
                self.assertFalse(any(x["op"] == "stop" for x in state["pending_outbox"]))
        self.change_card(inspect)

    def test_expired_rescue_keeps_both_slots(self):
        self.check_shared_release(True)

    def report_reset(self, slot, dt, **fields):
        identity = dict(attempt_id=slot["reset_attempt_id"], lease_id=slot["reset_lease_id"], lease_gen=slot["reset_gen"])
        return leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid,
            dict(pool_lease=dict(identity, **fields)), self.now+dt)

    def expire_legacy_reset(self, *, release=False):
        self.change_card(lambda db, state, vm: vm.update(sync_mode="legacy", require_drive_sync=True))
        if release:
            pool.queue_kill(self.owner, "proj-a", self.pid, "a", release=True, t=self.now+5,
                            dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        else:
            self.budget(self.aid, 5)
        self.report_reset(self.card_from_disk(), 6, warm_state="reset_blocked", stage="sync_failed",
                          guard_version=1, result_state="failed", rescue_hard_rem_s=0)
        card = self.card_from_disk()
        self.assertEqual((card["state"], card["hold_from"]), ("reconcile_hold", "result_unconfirmed"))
        return card

    def test_legacy_expired_delivery_accepts_only_current_confirmed_cleanup(self):
        card = self.expire_legacy_reset()
        clean = dict(warm_state="warm_idle", stage="cleaned", result_state="confirmed")
        for fields in (dict(clean, lease_gen=card["reset_gen"]-1), dict(clean, lease_id="old")):
            self.assertTrue(self.report_reset(card, 7, **fields)["ignored_identity_mismatch"])
        self.assertTrue(self.report_reset(card, 8, **dict(clean, result_state="pending"))["sync_failed_held"])
        self.assertEqual(self.card_from_disk()["state"], "reconcile_hold")
        out = self.report_reset(card, 9, **clean)
        self.assertFalse(out.get("sync_failed_held"))
        self.assertEqual(out["settled_stopping"], [self.aid])
        card = self.card_from_disk()
        self.assertEqual(card["state"], "warm_idle")
        self.assertNotIn("hold_from", card)
        self.assertNotIn("reconcile_reason", card)
        with store.colab_read_conn() as db:
            meta, = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (self.aid,)).fetchone()
            self.assertEqual(json.loads(meta)["kill_stage"], "cleaned")

    def test_expired_delivery_preserves_requested_release_until_drained(self):
        card = self.expire_legacy_reset(release=True)
        with patch.object(leases, "flush_pool_side_effects"):
            self.report_reset(card, 7, warm_state="releasing", stage="cleaned", result_state="confirmed")
            self.assertEqual(self.card_from_disk()["state"], "reconcile_hold")
            self.report_reset(card, 8, warm_state="releasing", stage="cleaned", drained=True)
        card = self.card_from_disk()
        self.assertEqual(card["state"], "releasing")
        self.assertNotIn("hold_from", card)

    def test_expired_slots_accept_last_cleanup_first(self):
        self.check_shared_release(True)
        first, last = model.card_slots(self.card_from_disk())

        self.report_reset(last, 10062, warm_state="warm_idle", stage="cleaned", result_state="confirmed")
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-a"})
        out = self.report_reset(first, 10063, warm_state="busy", stage="cleaned", result_state="not_required")
        self.assertTrue(out["sync_failed_held"])
        self.assertEqual(self.card_from_disk()["state"], "reconcile_hold")
        self.report_reset(first, 10064, warm_state="busy", stage="cleaned", result_state="confirmed")
        vm = self.card_from_disk()
        self.assertEqual((vm["state"], vm["cleaned_attempt_id"]), ("warm_idle", last["attempt_id"]))

    def test_aggregate_reset_timeout_matches_guard(self):
        self.check_shared_release(False)

    def test_freeze_keeps_one_off_neighbor_result_until_thaw(self):
        ag = self.connected_agent()
        self.assertEqual(ag.sync_once(), (True, 200))
        self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        usage = dict(name="b", attempt_id="second", project="proj-b", t0=self.now, t1=self.now+2, rc=0)
        write_atomic(Path(ag._host_dir())/"usage.jsonl", json.dumps(usage)+"\n")
        with patch.object(leases, "_hold_terminals", side_effect=OSError("写入失败")):
            with self.assertRaises(OSError):
                ag.sync_once()
        self.assertEqual(ag._usage_offset, 0)
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertGreater(ag._usage_offset, 0)
        with store.colab_read_conn() as db:
            status, raw = db.execute("SELECT status,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(status, "running")
            self.assertEqual(json.loads(raw)["pending_terminal"]["status"], "done")
        self.change_card(lambda db, state, vm: state.update(lease_frozen=False))
        for _ in range(2):
            self.assertEqual(ag.sync_once(), (True, 200))
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "running", "b": "done"})
            self.assertNotIn("pending_terminal", db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()[0])
        self.assertEqual(self.view()["slots"][1]["state"], "resetting")

    def test_thaw_by_inspection_preserves_terminal_time_and_reset_generation(self):
        slot = self.append_slot()
        job = dict(id="b", attempt_id="second", status="done", rc=0)
        rec = dict(self.heartbeat(dict(slot, stage="running", warm_state="busy")), jobs=[job])
        self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        for dt in (5, 10):
            pool.on_ephemeral_agent_synced(rec, t=self.now+dt)

        def inspect(db, state, vm):
            state["lease_frozen"] = False
            for dt in (20, 30):
                sessions._inspect_orphaned_and_idle_cards_in_tx(
                    db, self.pid, self.owner.name, 120, state, self.now+dt, events=[])
                self.assertEqual(model.card_slots(vm)[1]["reset_gen"], slot["gen"]+1)
            row = db.execute("SELECT status,end_ts FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row), ("done", self.now+5))

        self.change_card(inspect)

    def test_timeout_acceptance_keeps_billing_until_real_exit(self):
        slot = self.append_slot()
        report = dict(slot, lease_gen=slot["gen"]+1, autonomous_timeout=True, warm_state="resetting", stage="accepted")
        for dt in (100, 110):
            pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+dt)
            report.update(warm_state="reset_blocked", stage="reset_blocked")
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,rc,end_ts,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:3]), ("stopping", None, None))
            self.assertEqual(json.loads(row[3])["timeout_requested_at"], self.now+100)
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='b'").fetchone()[0], "stopping")
            seconds = billing._shared_seconds(db, self.pid, self.now+100, self.now+200)
            self.assertAlmostEqual(seconds["second"], 200/3)
            self.assertAlmostEqual(seconds[self.aid], 100/3)
            self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now+200), 5)
        rec = dict(self.heartbeat(report), jobs=[dict(id="b", attempt_id="second", status="failed", rc=137)])
        pool.on_ephemeral_agent_synced(rec, t=self.now+200)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT rc,end_ts,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:2]), (137, self.now+200))
            self.assertEqual(json.loads(row[2])["timeout_requested_at"], self.now+100)

    def test_timeout_exit_before_usage_preserves_first_exit_time(self):
        slot = self.append_slot()
        report = dict(slot, lease_gen=slot["gen"]+1, autonomous_timeout=True, warm_state="resetting", stage="accepted")
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+10)
        report.update(stage="exited", autonomous_timeout=False)
        pool.on_ephemeral_agent_synced(self.heartbeat(report), t=self.now+20)
        rec = dict(self.heartbeat(report), jobs=[dict(id="b", attempt_id="second", status="failed", rc=137)])
        for dt in (30, 40):
            pool.on_ephemeral_agent_synced(rec, t=self.now+dt)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT rc,end_ts,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:2]), (137, self.now+20))
            self.assertEqual(json.loads(row[2])["timeout_requested_at"], self.now+10)
            self.assertEqual(billing._shared_seconds(db, self.pid, self.now+20, self.now+40), {self.aid: 20})

    def test_first_timeout_report_with_final_usage_keeps_both(self):
        slot = self.append_slot()
        report = dict(slot, lease_gen=slot["gen"]+1, autonomous_timeout=True, warm_state="resetting", stage="exited")
        rec = dict(self.heartbeat(report), jobs=[dict(id="b", attempt_id="second", status="done", rc=0)])
        pool.on_ephemeral_agent_synced(rec, t=self.now+10)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT status,rc,meta_json FROM colab_attempts WHERE attempt_id='second'").fetchone()
            self.assertEqual(tuple(row[:2]), ("done", 0))
            self.assertEqual(json.loads(row[2])["timeout_requested_at"], self.now+10)

    def test_reset_upgrade_accepts_inflight_upload_but_not_stale_cleanup(self):
        self.append_slot()
        self.finish("second", self.first["gen"]+1, False)
        args = self.owner, "proj-a", self.pid, "a"
        for release in (False, True):
            pool.queue_kill(*args, release=release, t=self.now+80, dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
        gen = self.first["gen"]
        for version in range(gen-1, gen+4):
            rep = dict(instance_id=self.iid, project="proj-a", lease_id=self.lid, attempt_id=self.aid,
                       lease_gen=version, warm_state="warm_idle", stage="cleaned")
            pl = dict(rep, active_slots=[rep])
            verified = leases.verified_slot_projects(self.pid, self.hid, self.iid, pl)
            self.assertEqual(self.aid in verified, gen <= version <= gen+2)
            if version == gen+1:
                result = leases._reconcile_pool_lease_sync(self.pid, self.hid, self.iid, dict(pool_lease=rep), self.now+81)
                self.assertTrue(result["ignored_identity_mismatch"])
        self.assertEqual(self.view()["state"], "draining_release")

    def test_uncertain_heartbeat_only_notifies_on_change(self):
        slot = dict(self.append_slot(), warm_state="start_uncertain", stage="start_uncertain", start_safe=False)
        with patch.object(leases, "_notify_colab_grab") as notify, patch.object(
                leases, "_save_grab_in_tx", wraps=model._save_grab_in_tx) as save:
            for error in ("启动中断", "启动中断", "启动中断", "探活失败"):
                pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, reset_error=error)), t=self.now+1)
            self.assertEqual((notify.call_count, save.call_count), (2, 2))

    def test_lost_cli_name_preserves_running_neighbor_and_physical_lease(self):
        self.start_request(self.append_slot())

        def observe(db, state, vm):
            vm.update(adopted=True, attach_by="name", endpoint="ep-live", missing_count=1)
            state["adopted_sessions"][self.hid].update(attach_by="name", endpoint="ep-live")
            before = [(s["attempt_id"], s["lease_gen"], s["state"]) for s in model.card_slots(vm)]
            self.assertEqual(len(before), 2)
            rows = [dict(name="?", endpoint="ep-live", instance_id=self.iid, accel=vm["accel"]),
                    dict(name="?", endpoint="unknown")]
            for seq in (1, 2):
                live, _, gone = sessions._sync_warm_cards_from_sessions(
                    state, rows, self.now+seq, pid=self.pid, conn=db, sessions_ambiguous=True,
                    provider_id="p1", sample_key=f"probe-{seq}", observed_at=self.now+seq, sample_seq=seq, boot_id="boot",
                    orphan_context=(frozenset({"new"}), []))
                self.assertEqual([c["name"] for c in live], [self.hid])
                self.assertFalse(gone or state["orphan_candidates"] or vm.get("missing_count"))
                self.assertEqual(before, [(s["attempt_id"], s["lease_gen"], s["state"]) for s in model.card_slots(vm)])
                self.assertFalse(any(c["op"] == "stop" for c in state["pending_outbox"]))
            lease, = db.execute("SELECT lease_id,instance_id,state FROM colab_leases WHERE pool_id=?", (self.pid,))
            self.assertEqual(tuple(lease), (self.lid, self.iid, "active"))

        self.change_card(observe)
        self.assertEqual(len(model.card_slots(self.card_from_disk())), 2)

    def test_recovery_inspects_each_slot_and_protects_live_neighbor(self):
        self.start_request(self.append_slot())
        retry = []

        def inspect(db, state, vm):
            a, b = model.card_slots(vm)
            for s in (b, a):
                attempts._mark_card_resetting_in_tx(db, s, hid=self.hid, now=self.now)
                s.update(sync_mode="auto", drive_stage="rescuing", sync_failed=True, rescue_started_at=self.now-1790,
                         rescue_hard_until=self.now+10, delivery_until=self.now+10)
                self.assertTrue(sessions._inspect_orphaned_and_idle_cards_in_tx(
                    db, self.pid, self.owner.name, 120, state, self.now+11, events=[], pending_lease_resets=retry))
                self.assertEqual(s["drive_stage"], "expired")
                self.assertEqual(s["state"], "reconcile_hold")
                self.assertEqual(vm["state"], "busy")
            a["compute_state"] = "ended"
            for compute in ("running", "unknown", "ended"):
                b["compute_state"] = compute
                sessions._inspect_orphaned_and_idle_cards_in_tx(db, self.pid, self.owner.name, 120, state, self.now+12, events=[])
                self.assertEqual(vm["state"], "reconcile_hold" if compute == "ended" else "busy")
            self.assertFalse(any(c["op"] == "stop" for c in state["pending_outbox"]))
            self.assertFalse(retry)

        self.change_card(inspect)
        with patch.object(pool, "_notify_colab_grab") as notify:
            for dt in (12, 13):
                pool.colab_provider_health_tick(t=self.now+dt)
            self.assertEqual(notify.call_count, 2)

    def test_stop_confirmation_preserves_frozen_result_and_settles_neighbor(self):
        self.start_request(self.append_slot())
        self.change_card(lambda db, state, vm: state.update(lease_frozen=True))
        job = dict(id="a", attempt_id=self.aid, status="done", rc=0)
        pool.on_ephemeral_agent_synced(dict(self.heartbeat({}), jobs=[job]), t=self.now+4)
        self.change_card(lambda db, state, vm: vm.update(state="releasing", stop_op_id="stop-test"))
        body = dict(session_name=self.hid, host_id=self.hid, instance_id=self.iid, ok=True, confirmed=True)
        grab._handle_stop_ack(self.pid, "stop-test", body, self.now+20, None)
        with store.colab_read_conn() as db:
            rows = db.execute("SELECT job_name,status,end_ts FROM colab_attempts ORDER BY job_name").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("a", "done", self.now+4), ("b", "killed", self.now+20)])
            self.assertEqual(db.execute("SELECT state FROM colab_leases").fetchone()[0], "released")

    def test_append_restart_dispatch_and_explicit_refusal(self):
        expected = self.append_slot()
        pending = []

        def inspect(db, state, vm):
            sessions._inspect_orphaned_and_idle_cards_in_tx(db, self.pid, self.owner.name, 120, state, self.now+2,
                                                           events=[], pending_lease_starts=pending)

        self.change_card(inspect)
        self.assertEqual([x["payload"] for x in pending], [expected])
        refused = dict(ok=False, rc=2, data=dict(unexecuted=True))
        result = leases._dispatch_reserved_pool_lease_start(self.pid, pending[0], self.now+3, dispatch_fn=lambda *_: refused)
        self.assertTrue(result["rolled_back"])
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "running", "b": "queued"})
            self.assertEqual(tuple(db.execute("SELECT state,attempt_id FROM colab_leases").fetchone()), ("active", self.aid))
            self.assertEqual(billing._shared_seconds(db, self.pid, self.now, self.now+3), {self.aid: 3})
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_expired_physical_lease_blocks_reserved_append(self):
        slot = self.append_slot()
        with store.colab_write_tx("派发前租约到期") as db:
            db.execute("UPDATE colab_leases SET expires_at=? WHERE lease_id=?", (self.now+1, self.lid))
        ok, why = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now+2, "first")
        self.assertEqual((ok, why), (False, "stale_lease"))

    def test_append_accepted_stays_pending_until_timeout_then_recovers(self):
        slot = self.append_slot()
        start = self.start_request(slot)
        leases._accept_start_ack(start, self.now+1, dict(data=dict(stage="accepted")), "b", "proj-b")
        self.assertEqual(self.view()["slots"][1]["state"], "start_pending")
        self.change_card(lambda db, state, vm: sessions._inspect_orphaned_and_idle_cards_in_tx(
            db, self.pid, self.owner.name, 120, state, self.now+121, events=[]))
        self.assertEqual(self.view()["slots"][1]["state"], "reconcile_hold")
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, stage="running", warm_state="busy")), t=self.now+125)
        self.assertEqual(self.view()["slots"][1]["state"], "running")

    def test_worker_policy_uses_bound_slots_before_next_registration(self):
        slot = self.append_slot()
        h = ephemeral.active_agent_host(self.hid, t=self.now)
        pids = ["proj-a", "proj-b", "proj-c"]
        projects = [dict(id=p, running=[dict(id="train", eta_ts=self.now+60, eta_source="进度", eta_verified=True)]) for p in pids]
        sw, pm, fcfg, _ = overview._build_sched_ctx(projects, self.now)
        sw.update(weight=dict(zip(pids, [1, 2, 3])), pause=dict.fromkeys(pids, True))
        snap = dict(regs=[dict(host=self.hid, queues=[dict(project="proj-a")])])
        for pid in pids:
            agent.register_probe_spec(self.hid, pid, dict(mounts=[pid]))
        overview._keep_usage(overview.state_dir(), "other", [
            dict(project=p, name="prep", t0=self.now-120, t1=self.now-60, rc="0", min=1, kind="queue",
                 root="/tmp/"+p, queue="jobs.txt", gpu="A100") for p in pids], self.now, {})
        _, put = overview._to_worker(projects, self.now, sw, snap, pool_map=pm, fcfg=fcfg)
        expected = set(pids[:2])
        self.assertEqual(overview._host_allowed_projects(h), expected)
        hosts, _ = ephemeral.overview_hosts(projects, {}, {}, self.now)
        self.assertEqual(overview._host_allowed_projects(hosts[0]), expected)
        docs = put(h)
        self.assertEqual(docs["sched.json"]["allowed_projects"], pids[:2])
        self.assertEqual(docs["sched.json"]["weight"], {"proj-a": 1, "proj-b": 2})
        self.assertEqual(docs["sched.json"]["pause"], dict.fromkeys(pids[:2], True))
        self.assertEqual(set(docs["eta.json"]["jobs"]), {p+"|train" for p in expected})
        self.assertEqual(set(docs["deps_board.json"]["jobs"]), expected)
        self.assertEqual({r["project"] for r in docs["hist_shared.json"]["rows"]}, expected)
        self.assertEqual(set(agent._merged_probe_spec(self.hid, h)["mounts"]), expected)
        self.assertEqual(overview._host_allowed_projects(dict(h, instance_id="other")), {"proj-a"})
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(slot, warm_state="busy", stage="running")), t=self.now+1)
        self.finish(self.aid, self.first["gen"], False)
        self.assertEqual(put(h)["sched.json"]["allowed_projects"], ["proj-b"])
        self.assertEqual(ephemeral.active_agent_host(self.hid, t=self.now+61)["project"], "proj-b")

    def connected_agent(self):
        ag = labmon_agent.EphemeralAgent(
            urls=["http://127.0.0.1:1"], project="proj-a", host_id=self.hid, instance_id=self.iid,
            token="", agent_token="test", worker_dir=str(self.root/"vm"), leases_root=str(self.root/"leases"),
            colab_pool=self.pid, jobs_file="jobs.txt", lease_id=self.lid, attempt_id=self.aid,
            lease_gen=self.first["gen"], work_dir=str(self.root/"leases"/self.aid/"work"))
        self.addCleanup(ag.stop)
        wh = Path(ag.worker_home)
        wh.mkdir(parents=True, exist_ok=True)
        (wh/"labmon_worker.py").touch()
        with patch.object(ag, "_worker_running", return_value=True), patch.object(
                labmon_agent, "_run_child", return_value=subprocess.CompletedProcess([], 0)):
            slot = self.append_slot()
            self.start_request(slot)
            ack = ag.execute_op("pool_lease_start", dict(slot, sync_wait=True))
        self.assertEqual(ack["data"]["stage"], "running", ack)
        (wh/"labmon_worker.py").unlink()
        write_atomic(Path(ag._host_dir())/"status.json", '{"running":[],"waiting":[]}')
        self.batches = []
        self.responses = []

        def request(method, path, *, body, **kwargs):
            pl = body["ephemeral_meta"]["pool_lease"]
            self.batches.append((len(body["events"]), len(body["usage"]), bool(pl["completed_slots"])))
            try:
                resp = agent.sync(self.hid, body, t=self.now+3, instance_id=self.iid)[0]
                self.responses.append(resp)
                return 200, resp
            except agent.U.Denied as exc:
                return exc.code, {}

        ag.http.request = request
        self.enterContext(patch.object(ag, "_run_probe_spec", return_value=None))
        return ag

    def test_idle_policy_follows_pool_on_sync_and_reset(self):
        ag = self.connected_agent()
        for seconds in (600, 86400):
            pool.update_pool_config(self.pid, {"idle_release_s": seconds}, who=self.owner, t=self.now)
            self.assertEqual(ag.sync_once(), (True, 200))
            self.assertEqual(self.responses[-1]["idle_release_s"], seconds)
            self.assertEqual(ag.idle_release_s, seconds)
        self.assertFalse(ag._want_unassign)

    def test_reset_retry_refreshes_policy_and_rejects_legacy_drain(self):
        pool.update_pool_config(self.pid, {"idle_release_s": 600}, who=self.owner, t=self.now)
        sent = []
        pool.queue_kill(self.owner, "proj-a", self.pid, "a", t=self.now+1,
                        dispatch_fn=lambda h, op, p: sent.append(p) or dict(ok=True, data=dict(stage="accepted")))
        self.assertEqual(sent[0]["idle_release_s"], 600)
        card = self.card_from_disk()
        pool.update_pool_config(self.pid, {"idle_release_s": 86400}, who=self.owner, t=self.now+2)
        again = leases.dispatch_pool_lease_reset(self.pid, self.hid, attempt_id=self.aid,
            lease_id=self.lid, gen=card["reset_gen"], dispatch_fn=lambda h, op, p: p)
        self.assertEqual(again["idle_release_s"], 86400)
        self.change_card(lambda db, state, vm: vm.update(reset_release=True, release_reason="历史排空"))
        retry = leases.dispatch_pool_lease_reset(self.pid, self.hid, attempt_id=self.aid,
            lease_id=self.lid, gen=card["reset_gen"], dispatch_fn=lambda h, op, p: p)
        self.assertFalse(retry["release"])
        self.report_reset(card, 3, warm_state="releasing", stage="cleaned", drained=True)
        self.assertNotIn("stop_op_id", self.card_from_disk())
        self.assertNotEqual(self.card_from_disk()["state"], "releasing")
        self.report_reset(card, 4, warm_state="warm_idle", stage="cleaned")
        vm = self.card_from_disk()
        self.assertEqual((vm["state"], vm["idle_since"]), ("warm_idle", self.now+4))
        self.assertFalse(vm.get("reset_release"))

    def policy_agent(self):
        ag = self.connected_agent()
        pids = ["proj-a", "proj-b"]
        for pid in pids:
            agent.register_probe_spec(self.hid, pid, dict(mounts=[pid]))
        projects = [dict(id=p, running=[dict(id="train", eta_ts=self.now+60, eta_source="进度", eta_verified=True)]) for p in pids]
        sw, pm, cfg, _ = overview._build_sched_ctx(projects, self.now)
        sw.update(weight=dict.fromkeys(pids, 1))
        _, put = overview._to_worker(projects, self.now, sw, pool_map=pm, fcfg=cfg)
        files = put(ephemeral.active_agent_host(self.hid, t=self.now))
        files["hist_shared.json"] = dict(rows=[dict(project=p) for p in pids])
        agent.set_put(self.hid, files)
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(self.responses[-1]["put"]["sched.json"]["allowed_projects"], pids)
        ag._op_override = lambda p: dict(ok=True)
        ag._vram_check_fn = lambda: (True, "")
        return ag

    def clean_and_sync(self, ag, key, expected):
        calls = []
        actor = self.owner if key == "a" else self.member
        pool.queue_kill(actor, "proj-"+key, self.pid, key, t=self.now+2,
                        dispatch_fn=lambda h, op, p: calls.append(p) or dict(ok=True, data=dict(stage="accepted")))
        ack = ag.execute_op("pool_lease_reset", dict(calls[0], sync_wait=True))
        self.assertEqual(ack["data"]["stage"], "cleaned", ack)
        self.assertEqual(ag.sync_once(), (True, 200))
        response = self.responses[-1]
        self.assertEqual(set(response["probe_spec"]["mounts"]), set(expected))
        files = response["put"]
        self.assertEqual(files["sched.json"]["allowed_projects"], expected)
        self.assertEqual(set(files["sched.json"].get("weight", {})) - set(expected), set())
        keys = [p+"|train" for p in expected]
        eta = files["eta.json"]
        self.assertEqual(eta["jobs"], dict.fromkeys(keys, round((self.now+60)/60)*60))
        self.assertEqual(eta["prog"], keys)
        self.assertEqual(eta.get("verified", []), keys)
        self.assertTrue(all(r["project"] in expected for r in files["hist_shared.json"]["rows"]))
        self.assertTrue(set(files["deps_board.json"]["jobs"]) <= set(expected))
        self.assertEqual(agent._load_put(self.hid), (files, response["put_sig"]))
        sched = json.loads((Path(ag._host_dir())/"sched.json").read_text(encoding="utf-8"))
        self.assertEqual(sched["allowed_projects"], expected)
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertIsNone(self.responses[-1]["put"])

    def test_sync_revokes_first_slot(self):
        self.clean_and_sync(self.policy_agent(), "a", ["proj-b"])

    def test_sync_revokes_second_slot(self):
        self.clean_and_sync(self.policy_agent(), "b", ["proj-a"])

    def test_sync_revokes_last_slot_without_single_project_fallback(self):
        ag = self.policy_agent()
        self.clean_and_sync(ag, "b", ["proj-a"])
        self.clean_and_sync(ag, "a", [])
        host = ephemeral.active_agent_host(self.hid, t=self.now+4)
        self.assertEqual(overview._host_allowed_projects(host), set())
        self.assertEqual(overview._host_allowed_projects(dict(host, instance_id="other")), {"proj-a"})
        with self.assertRaises(agent.U.Denied) as exc:
            agent.sync(self.hid, dict(usage=[dict(project="proj-a", attempt_id=self.aid)]),
                       t=self.now+5, instance_id=self.iid)
        self.assertEqual(exc.exception.code, 403)

    def test_next_lease_after_two_cleanups_restores_only_new_project(self):
        ag = self.policy_agent()
        self.clean_and_sync(ag, "a", ["proj-b"])
        self.clean_and_sync(ag, "b", [])
        jid = pool.queue_add(self.member, "proj-b", self.pid, "jobs.txt", ["next|echo ok # vram=1"],
                             t=self.now+4)["job_ids"]["next"]
        (Path(ag.worker_home)/"labmon_worker.py").touch()
        def dispatch(host, op, p):
            return ag.execute_op(op, dict(p, sync_wait=True))
        with patch.object(ag, "_worker_running", return_value=True), patch.object(
                ag, "_register_lease_queue", return_value=subprocess.CompletedProcess([], 0)):
            result = pool.dispatch_pool_lease_start(self.pid, self.hid, jid, t=self.now+5, dispatch_fn=dispatch)
        self.assertTrue(result["confirmed_running"], result)
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-b"})
        sched = json.loads((Path(ag._host_dir())/"sched.json").read_text(encoding="utf-8"))
        self.assertEqual(sched["allowed_projects"], ["proj-b"])
        self.assertEqual(self.card_from_disk()["state"], "busy")

    def request_second_reset(self):
        resets = []

        def dispatch(host, op, payload):
            resets.append(payload)
            return dict(ok=True, data=dict(stage="accepted"))

        pool.queue_kill(self.member, "proj-b", self.pid, "b", dispatch_fn=dispatch, t=self.now+2)
        return dict(resets[0], sync_wait=True)

    def test_inflight_heartbeat_before_reset_delivery(self):
        ag = self.connected_agent()
        self.assertEqual(ag.sync_once(), (True, 200))
        meta = ag._build_ephemeral_meta()
        rows = [dict(project="proj-"+key, name=key, attempt_id=aid)
                for key, aid in (("a", self.aid), ("b", "second"))]
        reset = self.request_second_reset()
        for both in (False, True):
            if both:
                pool.queue_kill(self.owner, "proj-a", self.pid, "a", t=self.now+2,
                                dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
            payload = dict(ephemeral_meta=meta, status=dict(running=rows), usage=[dict(r, t0=1, t1=2, rc=0, requeued=True) for r in rows])
            with patch.object(agent, "dispatch", return_value=dict(ok=True)):
                agent.sync(self.hid, payload, t=self.now+3, instance_id=self.iid)
            with store.colab_read_conn() as db:
                ps = json.loads(model._provider_row(db, self.pid)[0])
                slots = model.card_slots(ps["grab"]["warm_cards"][self.hid])
                self.assertEqual(slots[1]["state"], "resetting")
        self.assertEqual(ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "cleaned")
        self.assertEqual(ag.sync_once(), (True, 200))
        with self.assertRaises(agent.U.Denied):
            agent.sync(self.hid, dict(ephemeral_meta=meta, usage=rows[1:]), t=self.now+4, instance_id=self.iid)
        for slot in meta["pool_lease"]["active_slots"]:
            slot["lease_id"] = "other"
        meta["pool_lease"]["lease_id"] = "other"
        for row in rows:
            with self.assertRaises(agent.U.Denied):
                agent.sync(self.hid, dict(ephemeral_meta=meta, usage=[row]), t=self.now+4, instance_id=self.iid)

    def test_lost_vm_settles_all_drive_attempts(self):
        for normal in (True, False):
            with store.colab_write_tx("核对交付") as db:
                slots = []
                for i, state in enumerate(("running", "finalizing", "confirmed", "preparing")):
                    aid = f"lost-{normal}-{i}"
                    meta = dict(drive_result=dict(state=state))
                    db.execute("""INSERT INTO colab_attempts
                        (pool_id,attempt_id,job_name,project,host_id,instance_id,start_ts,submitted_by,meta_json)
                        VALUES (?,?,?,'demo','vm','one',1,'demo',?)""", (self.pid, aid, aid, json.dumps(meta)))
                    slots.append(dict(attempt_id=aid, sync_mode="auto", drive_stage=state))
                card = dict(slots[0], slot_states=slots, state="busy", missing_count=1)
                vm = model._norm_colab_grab(dict(warm_cards={"vm": card}))
                if normal:
                    # 旧计数没有实例证据，先按当前身份重建，再用独立的新采样确认。
                    for seq in (1, 2):
                        _, _, gone = sessions._sync_warm_cards_from_sessions(
                            vm, [], self.now+seq, conn=db, sample_key=f"gone-{seq}",
                            observed_at=self.now+seq, sample_seq=seq, boot_id="boot")
                        self.assertEqual(len(gone), seq-1)
                else:
                    grab._remove_warm_card(db, vm, "vm", self.now)
                self.assertFalse(vm["warm_cards"])
                rows = db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id LIKE ? ORDER BY attempt_id",
                                  (f"lost-{normal}-%",))
                self.assertEqual([json.loads(r[0])["drive_result"]["state"] for r in rows],
                                 ["expired", "expired", "confirmed", "not_started"])

    def test_shared_slot_retries_lost_ack_without_revoking_or_deleting(self):
        ag = self.connected_agent()
        reset = self.request_second_reset()
        event = dict(project="proj-b", t=self.now, kind="wait", msg="待确认")
        write_atomic(Path(ag._host_dir())/"events.jsonl", json.dumps(event)+"\n")
        send = ag.http.request

        def lose_ack(*args, **kwargs):
            send(*args, **kwargs)
            return 503, {}

        with patch.object(ag.http, "request", lose_ack), patch.object(ag, "_schedule_slot_retry") as retry:
            ack = ag.execute_op("pool_lease_reset", reset)
        self.assertEqual(ack["data"]["stage"], "exited")
        self.assertTrue(ag._has_pending_tail())
        self.assertTrue((self.root/"leases/second/work").exists())
        self.assertEqual(len(self.view()["slots"]), 2)
        self.assertEqual(ag.sync_once(), (True, 200))
        ag._retry_slot_delivery(retry.call_args.args[0])
        with ag._lease_cv:
            self.assertTrue(ag._lease_cv.wait_for(lambda: "second" not in ag._active_slots, timeout=3))
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(len(self.view()["slots"]), 1)
        self.assertEqual(len([h for _, h, _ in store.iter_records_merged(host=self.hid, include_hostlog=True) if h]), 1)

    def test_neighbor_can_keep_appending_during_shared_drain(self):
        ag = self.connected_agent()
        reset = self.request_second_reset()
        path = Path(ag._host_dir())/"events.jsonl"
        write_atomic(path, json.dumps(dict(project="proj-b", t=self.now, kind="wait", msg="末条"))+"\n")
        send = ag.http.request

        def append_after_send(*args, **kwargs):
            reply = send(*args, **kwargs)
            neighbor = dict(project="proj-a", t=self.now, kind="wait", msg=f"新事件 {len(self.batches)}")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(neighbor)+"\n")
            return reply

        with patch.object(ag.http, "request", append_after_send):
            ack = ag.execute_op("pool_lease_reset", reset)
        self.assertEqual(ack["data"]["stage"], "cleaned")
        self.assertEqual(self.batches, [(1, 0, False)])
        self.assertTrue(ag._has_pending_tail())
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertFalse(ag._has_pending_tail())
        self.assertEqual(self.batches[-1], (1, 0, True))
        self.assertEqual(len(self.view()["slots"]), 1)

    def test_real_qend_between_terminal_usage_and_next_complete_tick(self):
        ag = self.connected_agent()
        ag._worker_running = lambda: True
        ag.worker_tick_s = .01
        module = fixtures.load_worker(dict(fixtures.no_host(self.root), LABMON_HOME=ag.worker_home,
                                           KA_BIN=str(self.root/"noka"), LABMON_SLOTS=str(self.root/"slots"),
                                           LABMON_GPUS="GPU-aaa:40000", LABMON_GPU_APPS=""))
        worker = module.Worker(self.hid)
        worker.tick(worker.registry(), True)
        q = dict(root=ag._active_slots["second"]["work_dir"], state=str(self.root), jobs="jobs.txt",
                 key="b", project="proj-b")
        worker.active.add(q["key"])
        worker.usage_add(dict(name="b", attempt_id="second", t0=self.now, t1=self.now+1, rc=0,
                              root=q["root"], queue=q["jobs"], project="proj-b"))
        reset = self.request_second_reset()
        self.assertEqual(ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "reset_blocked")
        self.assertIn("second", ag._active_slots)
        self.assertEqual(ag._usage_offset, 0)
        self.assertTrue(worker._emit_qend(q))
        original = ag._withdraw_slot

        def withdraw(path, previous=None):
            stamp = original(path, previous)
            worker.tick(worker.registry(), False)
            return stamp

        ag._withdraw_slot = withdraw
        with patch.object(agent, "dispatch", return_value=dict(ok=True)):
            self.assertEqual(ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "cleaned")
        self.assertEqual(ag._ev_offset, Path(worker.p.events).stat().st_size)
        self.assertEqual(ag._usage_offset, Path(worker.p.usage).stat().st_size)
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertTrue(self.batches[-1][2])
        self.assertEqual(self.responses[-1]["completed_slot_acks"], [dict(
            instance_id=self.iid, lease_id=self.lid, attempt_id="second", lease_gen=reset["gen"])])
        worker.event("wait", "邻槽", project="proj-a")
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(self.batches[-1], (1, 0, False))

    def test_lost_completion_response_retries_after_commit(self):
        ag = self.connected_agent()
        reset = self.request_second_reset()
        self.assertEqual(ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "cleaned")
        send = ag.http.request

        def lose_response(*args, **kwargs):
            self.assertEqual(send(*args, **kwargs)[0], 200)
            return 503, {}

        with patch.object(ag.http, "request", lose_response):
            self.assertEqual(ag.sync_once(), (False, 503))
        self.assertEqual(leases.slot_projects(self.pid, self.hid, self.iid), {"proj-a"})
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(self.responses[-1]["completed_slot_acks"], self.responses[-2]["completed_slot_acks"])
        self.assertFalse(ag._build_ephemeral_meta()["pool_lease"]["completed_slots"])
        self.assertEqual(ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "cleaned")
        self.assertIn("second", ag._completed_slots)
        status = dict(voided=[dict(project="proj-b")], running=[dict(project="proj-a", attempt_id="second")])
        ag._extra_sync_fields(status=status)
        self.assertEqual(status, dict(voided=[], running=[]))

    def test_shared_slot_drains_before_revocation(self):
        ag = self.connected_agent()
        folder = Path(ag._host_dir())
        status = dict(running=[dict(project="proj-a", attempt_id=self.aid, name="a")], queues=[],
                      storage=dict(projects={"a": "proj-a", "b": "proj-b"}), voided=[dict(project="proj-b")],
                      overrides=[dict(kind="pause", target="proj-b")])
        write_atomic(folder/"status.json", json.dumps(status))
        self.assertEqual(ag.sync_once(), (True, 200))
        self.batches.clear()
        slot = dict(project="proj-b", attempt_id="second")
        events = [dict(slot, t=self.now-i, kind="wait", msg=f"等待 {i}") for i in range(405)]
        events[0].update(kind="override", okind="pause", target="proj-b")
        events.append(dict(project="proj-a", t=self.now, kind="wait", msg="邻槽"))
        usage = [dict(slot, name=f"b-{i}" if i else "b", t0=self.now-i-2, t1=self.now-i-1, rc="0", root="/tmp/b", queue="jobs.txt")
                 for i in range(245)]
        for file, rows in (("events.jsonl", events), ("usage.jsonl", usage)):
            write_atomic(folder/file, "".join(json.dumps(r)+"\n" for r in rows))
        reset = self.request_second_reset()
        with patch.object(agent, "dispatch", return_value=dict(ok=True, data=dict(stage="accepted"))):
            ack = ag.execute_op("pool_lease_reset", reset)
        self.assertEqual(ack["data"]["stage"], "cleaned", ack)
        self.assertGreater(len(self.batches), 1)
        self.assertFalse(any(done for _, _, done in self.batches))
        self.assertFalse(ag._has_pending_tail())
        self.assertEqual(len(store.query_usage(hosts=[self.hid])), len(usage))
        self.assertEqual(len([h for _, h, _ in store.iter_records_merged(host=self.hid, include_hostlog=True) if h]), len(events))
        self.assertEqual(ag.sync_once(), (True, 200))
        self.assertEqual(self.batches[-1], (0, 0, True))
        self.assertEqual([s["attempt_id"] for s in self.view()["slots"]], [self.aid])
        self.assertEqual(ag.sync_once(), (True, 200))
        for forged in (dict(usage=usage[-1:]), dict(status=status)):
            with self.assertRaises(agent.U.Denied) as exc:
                agent.sync(self.hid, dict(forged, ephemeral_meta=ag._build_ephemeral_meta()), t=self.now+4, instance_id=self.iid)
            self.assertEqual(exc.exception.code, 403)
        with (folder/"events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(events[0])+"\n")
        self.assertEqual(ag.sync_once(), (False, 403))

    def test_binding_and_incremental_reservation(self):
        with self.assertRaises(model.ColabPoolError):
            pool.dispatch_pool_lease_start(self.pid, self.hid, self.second, t=self.now, dispatch_fn=lambda *_: {})
        self.assertTrue(self.append_slot()["append_slot"])
        card = self.view()
        self.assertEqual([s["owner"] for s in card["slots"]], [self.owner.name, self.member.name])
        self.assertEqual((card["reserved_vram_gb"], card["reserved_ram_gb"], card["reserved_cpus"]), (12, 6, 4))
        other = views.get_pool_host_view(self.pid, who=self.member, t=self.now)["warm_cards"][0]
        self.assertNotIn("attempt_id", other["slots"][0])
        self.assertNotIn("slot_states", other)
        with store.colab_read_conn() as db:
            self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now), 5)
            for limit, ok, increment in ((5, True, 0), (6, True, 1), (7, False, 0)):
                result = billing._reserve_cu_check_in_conn(db, self.pid, limit, self.now, lease_id=self.lid, balance_cu=6)
                self.assertEqual(result[:2], (ok, increment))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM colab_leases").fetchone()[0], 1)

    def finish(self, aid, gen, last):
        rec = dict(host_id=self.hid, instance_id=self.iid, colab_pool=self.pid)
        pool.record_attempt_finish(aid, status="done", rc=0, t=self.now + 60)
        with store.colab_write_tx("确认终态") as db:
            ps = json.loads(model._provider_row(db, self.pid)[0])
            grab = model._norm_colab_grab(ps["grab"])
            card = grab["warm_cards"][self.hid]
            slot = next(c for c in model.card_slots(card) if c["attempt_id"] == aid)
            leases._mark_card_resetting_in_tx(db, slot, hid=self.hid, now=self.now+60)
            model._save_grab_in_tx(db, self.pid, ps, grab, self.now+60)
        report = dict(warm_state="warm_idle" if last else "busy", stage="cleaned", lease_id=self.lid,
                      attempt_id=aid, lease_gen=gen+1, instance_id=self.iid)
        pool.on_ephemeral_agent_synced(dict(rec, pool_lease=report), t=self.now+61)

    def test_first_cleanup_preserves_neighbor_last_goes_idle(self):
        second = self.append_slot()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(second, warm_state="busy", stage="running")), t=self.now+1)
        self.finish(self.aid, self.first["gen"], False)
        self.assertEqual(self.view()["state"], "busy")
        self.assertEqual(self.view()["reserved_vram_gb"], 8)
        with store.colab_read_conn() as db:
            row = db.execute("SELECT attempt_id,state FROM colab_leases").fetchone()
            self.assertEqual(tuple(row), ("second", "active"))
        self.finish("second", second["gen"], True)
        self.assertEqual((self.view()["state"], self.view()["slots"]), ("warm_idle", []))

    def test_cancel_second_slot_via_queue_and_repeat_heartbeat(self):
        second = self.append_slot()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(second, warm_state="busy", stage="running")), t=self.now)
        args = self.member, "proj-b", self.pid, "b"
        calls = []

        def dispatch(host, op, payload):
            calls.append(payload)
            return dict(ok=True, data=dict(stage="accepted"))

        with self.assertRaises(model.ColabPoolError):
            pool.queue_kill(*args, release=True, dispatch_fn=dispatch, t=self.now+1)
        pool.queue_kill(*args, dispatch_fn=dispatch, t=self.now+2)
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0]["attempt_id"], calls[0]["lease_id"]), ("second", self.lid))
        self.assertEqual(calls[0]["gen"], second["gen"]+1)
        rec = self.heartbeat(dict(second, lease_gen=calls[0]["gen"], warm_state="busy", stage="cleaned"))
        for t in (3, 4):
            pool.on_ephemeral_agent_synced(rec, t=self.now+t)
        self.assertEqual([x["attempt_id"] for x in self.view()["slots"]], [self.aid])
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT state FROM colab_leases").fetchone()[0], "active")
            self.assertEqual(db.execute("SELECT status FROM colab_attempts WHERE attempt_id='second'").fetchone()[0], "killed")

    def test_failed_append_requeues_only_unstarted_job(self):
        slot = self.append_slot()
        rec = self.heartbeat(dict(slot, warm_state="start_failed", stage="start_failed", start_safe=True))
        pool.on_ephemeral_agent_synced(rec, t=self.now+1)
        self.assertEqual(self.view()["reserved_vram_gb"], 4)
        with store.colab_read_conn() as db:
            self.assertEqual(dict(db.execute("SELECT name,status FROM colab_jobs")), {"a": "running", "b": "queued"})

    def test_short_usage_project_is_bound_before_primary_merge(self):
        self.append_slot()
        rec = self.heartbeat(dict(self.card_from_disk()["slot_states"][1], warm_state="busy", stage="running"))
        projects = leases.verified_slot_projects(self.pid, self.hid, self.iid, rec["pool_lease"])
        for fields in (dict(p="proj-b"), dict(project=" proj-b "), dict(project="proj-b", p=" proj-b ")):
            body = dict(usage=[dict(fields, name="b", attempt_id="second", t0=1, t1=2, rc=0, tail=["邻槽日志"])])
            rows = agent._AgentSync(self.hid, body, self.iid, self.now).usage
            agent._validate_ephemeral_payload(self.hid, "proj-a", status={}, events=[], regs=[], usage=rows, slot_projects=projects)
            self.assertEqual(ephemeral._merge_agent_usage("proj-a", rec, [], [], rows, {}, 0), [])
            self.assertEqual(ephemeral._merge_agent_usage("proj-b", rec, [], [], rows, {}, 0)[0]["log_tail"], "邻槽日志")

    def test_only_verified_projects_can_merge_same_name_jobs(self):
        slot = self.append_slot()
        rec = self.heartbeat(dict(slot, warm_state="busy", stage="running"))
        pl = rec["pool_lease"]
        projects = leases.verified_slot_projects(self.pid, self.hid, self.iid, pl)
        self.assertEqual(projects, {self.aid: "proj-a", "second": "proj-b"})
        rec.update(project="proj-a", jobs=[])
        status = dict(running=[dict(project="proj-b", name="same", attempt_id="second")])
        usage = [dict(project="proj-b", name="same", attempt_id="second", t0=1, t1=2, rc=0)]
        agent._validate_ephemeral_payload(self.hid, "proj-a", status=status, usage=usage, regs=[], events=[], slot_projects=projects)
        ephemeral.merge_slot_jobs(rec, projects, None, usage, {}, self.now)
        self.assertEqual([j["attempt_id"] for j in rec["jobs"]], ["second"])
        both = dict(running=[dict(project="proj-b", name="same", attempt_id=a) for a in ("one", "two")])
        jobs = ephemeral._agent_worker_status(self.hid, "proj-b", {}, both, {}, 0, self.now)[-1]
        self.assertEqual({j["attempt_id"] for j in jobs}, {"one", "two"})
        pl["completed_slots"][0]["lease_gen"] += 1
        scoped = leases.verified_slot_projects(self.pid, self.hid, self.iid, pl)
        self.assertNotIn("second", scoped)
        with self.assertRaises(agent.U.Denied):
            agent._validate_ephemeral_payload(self.hid, "proj-a", status=status, usage=usage, regs=[], events=[], slot_projects=scoped)

    def test_three_slots_handover_and_resource_totals(self):
        args = self.third, "proj-c", self.pid, "jobs.txt"
        pool.queue_new(*args, t=self.now)
        pool.queue_add(*args, ["c|echo ok # vram=3 max_cu=6"], t=self.now)
        with store.colab_read_conn() as db:
            job = db.execute("SELECT job_id FROM colab_jobs WHERE name='c'").fetchone()[0]
        second = self.append_slot()
        with self.assertRaises(model.ColabPoolError):
            self.append_slot(job, "third")
        rec = self.heartbeat(dict(second, warm_state="busy", stage="running"))
        pl = rec["pool_lease"]
        pl["active_slots"].extend(pl.pop("completed_slots"))
        pool.on_ephemeral_agent_synced(rec, t=self.now)
        self.save_agent(pl)
        third = self.append_slot(job, "third")
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(third, warm_state="busy", stage="running")), t=self.now+1)
        self.assertEqual(self.view()["reserved_vram_gb"], 15)
        self.finish(self.aid, self.first["gen"], False)
        self.assertNotIn("attempt_id", self.view())
        card = views.get_pool_host_view(self.pid, who=self.member, t=self.now)["warm_cards"][0]
        self.assertEqual(card["attempt_id"], "second")
        self.assertEqual([s.get("attempt_id") for s in card["slots"]], ["second", None])
        self.assertEqual([s["attempt_id"] for s in model.card_slots(self.card_from_disk())], ["second", "third"])
        self.finish("second", second["gen"], False)
        self.assertEqual(self.view()["reserved_vram_gb"], 3)
        self.finish("third", third["gen"], True)
        self.assertEqual(self.view()["state"], "warm_idle")

    def test_finishing_all_attempts_still_counts_one_vm_until_cleanup(self):
        self.append_slot()
        for aid in (self.aid, "second"):
            pool.record_attempt_finish(aid, status="done", rc=0, t=self.now+20)
        with store.colab_read_conn() as db:
            ps = json.loads(model._provider_row(db, self.pid)[0])
            self.assertEqual(attempts._occupied_pool_slots_in_conn(db, self.pid, ps["grab"], self.now+21), 1)

    def test_expiry_inspection_dispatch_and_cleaned_receipts(self):
        self.check_expiry(False)

    def test_expiry_stops_uncertain_append_without_restarting(self):
        self.check_expiry(True)

    def check_expiry(self, uncertain):
        ag = self.connected_agent()
        ag._op_override = lambda p: dict(ok=True)
        ag._vram_check_fn = lambda: (True, "")
        self.assertEqual(ag.sync_once(), (True, 200))
        if uncertain:
            ag._active_slots["second"].update(warm_state="start_uncertain", stage="start_uncertain", start_safe=False)
            self.assertEqual(ag.sync_once(), (True, 200))
            self.assertEqual(self.view()["slots"][1]["state"], "reconcile_hold")
        with store.colab_write_tx("租约过期") as db:
            db.execute("UPDATE colab_leases SET expires_at=?", (self.now+1,))
        batches = []
        for tick in (3, 4, 5):
            with patch.object(agent, "dispatch", return_value=dict(ok=tick != 3)) as send:
                pool.colab_grab_tick(self.pid, t=self.now+tick)
            self.assertNotIn("pool_lease_start", [c.args[1] for c in send.call_args_list])
            batches.append([c.args[2] for c in send.call_args_list if c.args[1] == "pool_lease_reset"])
        self.assertEqual({p["attempt_id"] for p in batches[0]}, {self.aid, "second"})
        self.assertEqual(batches[0], batches[1])
        self.assertEqual(batches[2], [])
        for i, payload in enumerate(batches[1]):
            self.assertFalse(payload["release"])
            ack = ag.execute_op("pool_lease_reset", dict(payload, sync_wait=True))
            self.assertEqual(ack["data"]["stage"], "cleaned", ack)
            self.assertEqual(ag.sync_once(), (True, 200))
            with store.colab_read_conn() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM colab_attempts WHERE status='stopping'").fetchone()[0], 1-i)
        self.assertEqual((self.view()["state"], self.view()["slots"]), ("warm_idle", []))
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT state FROM colab_leases").fetchone()[0], "expired")
            ps = json.loads(model._provider_row(db, self.pid)[0])
            self.assertEqual(attempts._occupied_pool_slots_in_conn(db, self.pid, ps["grab"], self.now+8), 0)
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM colab_jobs")], ["killed"] * 2)

    def test_physical_expiry_stops_every_slot(self):
        second = self.append_slot()
        pool.on_ephemeral_agent_synced(self.heartbeat(dict(second, warm_state="busy", stage="running")), t=self.now)
        self.assertTrue(pool.release_lease(self.lid, state="expired", t=self.now + 20))
        with store.colab_read_conn() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM colab_attempts")], ["stopping"] * 2)
            ps = json.loads(model._provider_row(db, self.pid)[0])
            slots = model.card_slots(ps["grab"]["warm_cards"][self.hid])
            self.assertEqual([s["state"] for s in slots], ["resetting"] * 2)
            self.assertEqual(attempts._occupied_pool_slots_in_conn(db, self.pid, {}, self.now+21), 1)


class SlotGuard(SmallTest):
    def test_every_slot_checked_and_rescued_before_vm_release(self):
        root = fixtures.isolated(self)
        vm = dict(instance_id="vm", host_id="demo", worker_home=str(root), guard_version=1, board_seen=1,
                  vm_launch_op_id="launch", idle_release_s=0)
        for i, aid in enumerate("ab", 1):
            payload = dict(attempt_id=aid, lease_id="lease", gen=i, ckpt_dir=str(root / aid))
            (guard._bind if i == 1 else guard._append_slot)(vm, payload, 1)
        guard.publish_guard_state(root, vm)
        seen = []

        def inspect(slot):
            seen.append(slot["attempt_id"])
            return "ended", "failed"

        self.assertFalse(guard.claim_release(root, guard.identity(vm), now_mono=10, inspect=inspect))
        self.assertEqual(seen, ["a", "b"])
        for slot in guard.guard_slots(guard.read_guard_state(root)):
            self.assertEqual(slot["guard_state"], "rescuing")
            self.assertTrue(guard.update_control(root, dict(slot, takeover=True), 20))
        self.assertFalse(guard.claim_release(root, guard.identity(vm), now_mono=2000, inspect=lambda s:
                         ("running", "unknown") if s["attempt_id"] == "b" else ("ended", "confirmed")))
        state = guard.read_guard_state(root)
        self.assertTrue(guard.claim_release(root, guard.identity(state), now_mono=2010, immediate=True,
                        inspect=lambda _: ("ended", "confirmed")))

    def test_prepare_and_delivery_are_attempt_scoped(self):
        root = fixtures.isolated(self)
        vm = dict(instance_id="vm", host_id="demo", worker_home=str(root), guard_version=1, board_seen=1,
                  vm_launch_op_id="launch", idle_release_s=0)
        guard._bind(vm, dict(attempt_id="a", lease_id="lease", gen=1, ckpt_dir=str(root/"a")), 1)
        guard.publish_guard_state(root, vm)
        req = dict(vm, append_slot=True, prepare="b", next_gen=2)
        self.assertFalse(guard.update_control(root, dict(req, lease_id="wrong"), 2))
        self.assertTrue(guard.update_control(root, req, 2))
        vm = guard.read_guard_state(root)
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(root/"b")), 3)
        self.assertNotIn("prepare", vm)
        reader = object.__new__(labmon_agent.EphemeralAgent)
        reader.instance_id, reader.sync_wait, reader.interval = "vm", 0, 1
        for slot in guard.guard_slots(vm):
            reader.ckpt_dir = slot["ckpt_dir"]
            folder = Path(reader.ckpt_dir)
            folder.mkdir()
            sync = dict(stage="ok", run_id="vm", attempt_id="a", final_gen="done", final_ok=True)
            path = folder / ".sync_state.json"
            write_atomic(path, json.dumps(sync))
            if slot["attempt_id"] == "b":
                self.assertEqual(guard.delivery(slot, reader), "pending")
                write_atomic(path, json.dumps(dict(sync, attempt_id="b")))
            self.assertEqual(guard.delivery(slot, reader), "confirmed")


class AgentSlots(LargeTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.checks = []
        self.ag, _ = warm.TestEphemeralAgentWarmReuse._mk_agent(
            self, str(self.root), settle=False, vram_check_fn=lambda: (self.checks.append(1) is None, ""))
        self.addCleanup(self.ag.stop)
        withdraw = self.ag._withdraw_slot

        def advance(path, previous=None):
            start = withdraw(path, previous)
            status = self.ag._read_status_local()
            if status and "t" not in status and not status.get("running"):
                write_atomic(self.hdir/"status.json", json.dumps(dict(status, t=time.time(), settled_through=time.monotonic())))
            return start

        self.ag._withdraw_slot = advance
        self.hdir = Path(self.ag._host_dir())
        self.dirs = self.root / "leases"
        self.common = dict(instance_id=self.ag.instance_id, lease_id="lease", sync_wait=True)

    def start(self):
        for i, aid in enumerate("ab", 1):
            cmd = dict(self.common, attempt_id=aid, gen=i, project="demo", job_name=aid,
                       line=aid+"|echo ok", append_slot=i > 1)
            ack = self.ag.execute_op("pool_lease_start", cmd)
            self.assertTrue(ack["ok"], ack)
            self.assertEqual(ack["data"]["stage"], "running")
        meta = ephemeral._norm_pool_lease_meta(self.ag._build_ephemeral_meta()["pool_lease"])
        self.assertEqual(meta["active_attempt_ids"], ["a", "b"])

    def stop_slot(self, aid, gen):
        ack = self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id=aid, gen=gen))
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["data"]["stage"], "cleaned", ack)

    def test_partial_out_of_order_ack_survives_restart_and_new_lease(self):
        self.start()
        self.launch_task("c", 3, append=True)
        self.ag._worker_running = lambda: False
        for key in ("events", "usage"):
            write_atomic(self.hdir/(key+".jsonl"), "{}\n")
        self.ag._ev_offset = self.ag._usage_offset = 3
        self.stop_slot("b", 4)
        earlier = self.ag._build_ephemeral_meta()["pool_lease"]["completed_slots"][0]
        self.stop_slot("c", 5)
        later = self.ag._build_ephemeral_meta()["pool_lease"]["completed_slots"][1]

        def pending(ag):
            return {s["attempt_id"] for s in ag._build_ephemeral_meta()["pool_lease"]["completed_slots"]}

        self.ag._on_sync_response(dict(ok=True))
        self.ag._on_sync_response(dict(ok=False, completed_slot_acks=[earlier]))
        self.assertEqual(pending(self.ag), {"b", "c"})
        partial = [later, later, dict(earlier, instance_id="other"), dict(earlier, lease_id="other"),
                   dict(earlier, lease_gen=5), dict(earlier, lease_gen=4.0)]
        self.ag._on_sync_response(dict(ok=True, completed_slot_acks=partial))
        self.assertEqual(pending(self.ag), {"b"})
        self.assertEqual(set(self.ag._completed_slots), {"b", "c"})
        self.stop_slot("a", 6)
        self.ag._worker_running = lambda: True
        self.launch_task("d", 7)
        self.assertEqual(pending(self.ag), {"b"})
        self.ag.stop()
        write_atomic(self.hdir/"usage.jsonl", "{}\n{}\n")
        restored, _ = warm.TestEphemeralAgentWarmReuse._mk_agent(self, str(self.root), settle=False)
        self.addCleanup(restored.stop)
        self.assertEqual((restored._ev_offset, restored._usage_offset), (3, 0))
        self.assertEqual(pending(restored), {"b"})
        restored._on_sync_response(dict(ok=True, completed_slot_acks=[later]))
        self.assertEqual(pending(restored), {"b"})
        restored._on_sync_response(dict(ok=True, completed_slot_acks=[earlier]))
        self.assertFalse(pending(restored))

    def test_completion_retries_local_write_and_ack_rename(self):
        self.start()
        self.ag._worker_running = lambda: False
        write = labmon_agent._write_atomic

        def fail_pending(path, *args, **kwargs):
            if str(path).endswith(".pending"):
                raise OSError("暂时写入失败")
            write(path, *args, **kwargs)

        with patch.object(labmon_agent, "_write_atomic", side_effect=fail_pending):
            self.stop_slot("b", 3)
        pending = self.ag._build_ephemeral_meta()["pool_lease"]["completed_slots"]
        self.assertEqual([s["attempt_id"] for s in pending], ["b"])
        ack = dict(ok=True, completed_slot_acks=pending)
        with patch.object(os, "replace", side_effect=OSError("暂时无法改名")):
            self.ag._on_sync_response(ack)
        self.assertEqual(self.ag._build_ephemeral_meta()["pool_lease"]["completed_slots"], pending)
        self.ag._on_sync_response(ack)
        self.assertFalse(self.ag._build_ephemeral_meta()["pool_lease"]["completed_slots"])
        self.ag.stop()
        restored, _ = warm.TestEphemeralAgentWarmReuse._mk_agent(self, str(self.root), settle=False)
        self.addCleanup(restored.stop)
        self.assertFalse(restored._build_ephemeral_meta()["pool_lease"]["completed_slots"])
        self.assertEqual(restored._slot_ack_state("b")["stage"], "cleaned")

    def launch_task(self, aid, gen, *, owner="alice", project="demo", append=False, cmd="echo ok"):
        ack = self.ag.execute_op("pool_lease_start", dict(self.common, attempt_id=aid, gen=gen,
            submitted_by=owner, project=project, job_name="same", line="same|"+cmd, append_slot=append))
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["data"]["stage"], "running", ack)
        return Path(self.ag._active_slots[aid]["env"]["LABMON_WORK_DIR"])

    def test_workspace_rejects_redirect_and_keeps_manual_drain(self):
        if os.name != "posix":
            self.skipTest("需要 POSIX 符号链接")
        base = self.root/"workspaces"
        base.mkdir()
        (base/"alice").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            labmon_agent.project_work_dir("alice", "demo", str(self.dirs))
        path = self.hdir/"overrides.json"
        manual = dict(kind="drain", by="admin", until=None)
        write_atomic(path, json.dumps([manual]))
        with self.assertRaises(RuntimeError):
            self.ag._clear_pool_drain()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [manual])

    def test_cold_queue_keeps_control_files_and_shares_inputs(self):
        queue = self.dirs/"cold/work"
        queue.mkdir(parents=True)
        (queue/"source.py").touch()
        (queue/"jobs.txt").write_text("same|echo cold", encoding="utf-8")
        (queue/"jobs.env").write_text("QUEUE_STATE=./.state\nQUEUE_LOGS=./.logs\n", encoding="utf-8")
        with patch.dict(os.environ, LABMON_WORKSPACE_OWNER="alice"):
            ag = labmon_agent.EphemeralAgent(
                urls=["http://127.0.0.1:1"], project="demo", host_id=self.ag.host_id, instance_id=self.ag.instance_id,
                token="", agent_token="test", worker_dir=str(self.root/"wdir"), worker_home=self.ag.worker_home,
                leases_root=str(self.dirs), colab_pool=self.ag.colab_pool, jobs_file="jobs.txt", lease_id="lease",
                attempt_id="cold", lease_gen=1, work_dir=str(queue), root_dir=str(queue), lease_dir=str(queue.parent))
        self.addCleanup(ag.stop)
        self.ag = ag
        ag._worker_running = lambda: True
        ag._prepare_initial_queue()
        env = (queue/"jobs.env").read_text(encoding="utf-8")
        self.assertIn("LABMON_ATTEMPT_ID=cold", env)
        self.assertTrue((queue/"jobs.txt").exists())
        work = self.launch_task("b", 2, append=True)
        self.assertEqual(str(work), ag._lease_env["LABMON_WORK_DIR"])
        self.assertTrue((work/"source.py").exists())
        self.assertFalse((work/"jobs.txt").exists())
        self.assertFalse((work/"jobs.env").exists())
        self.assertIn("LABMON_WORK_DIR="+str(work), env)

    def test_workspace_scope_and_references(self):
        warm._settle_on_withdraw(self.ag)
        self.ag._flush_pending_tails = lambda **_: True
        work = self.launch_task("a", 1)
        self.assertEqual(work, self.launch_task("b", 2, append=True))
        other = self.launch_task("c", 3, project="other", append=True)
        member = self.launch_task("d", 4, owner="bob", append=True)
        self.assertEqual(len({work, other, member}), 3)
        (work / "cache").touch()
        self.stop_slot("a", 5)
        self.assertTrue((work / "cache").exists())
        self.assertFalse((self.dirs / "a").exists())
        self.stop_slot("b", 6)
        self.assertFalse(work.exists())
        self.assertTrue(other.is_dir() and member.is_dir())
        for key in ("..", "../bad", "bad/path", "."):
            with self.assertRaises(ValueError):
                labmon_agent.project_work_dir(key, "demo", str(self.dirs))
            with self.assertRaises(ValueError):
                labmon_agent.project_work_dir("alice", key, str(self.dirs))
        self.stop_slot("c", 7)
        self.stop_slot("d", 8)
        self.ag.request_remote_stop()
        ack = self.ag.execute_op("pool_lease_start", dict(self.common, attempt_id="e", gen=9,
            submitted_by="alice", project="demo", job_name="same", line="same|echo ok"))
        self.assertEqual(ack["data"]["reason"], "releasing")

    def run_task(self, aid, cmd):
        queues, bad = self.w.registry(str(self.hdir / "queues"))
        self.assertFalse(bad)
        q, = [q for q in queues if Path(q["root"]).parent.name == aid]
        self.worker.ovr = self.worker.load_overrides()
        self.assertIsNone(self.worker.override_hit(dict(project="demo", name="same", q=q)))
        self.assertIsNone(self.worker.start(q, self.w.job_of("same", cmd), []))
        return q, list(self.worker._procs.values())[-1]

    def check_exit(self, aid, q, proc, rc):
        proc.wait(timeout=10)
        log = (Path(q["logs"]) / "same.log").read_text(encoding="utf-8")
        self.assertIn("task-"+aid, log)
        self.assertEqual(Path(self.w.rc_path(q["state"], "same")).read_text(encoding="utf-8").strip(), str(rc))
        self.worker.finish(self.w.run_key(q, "same"))

    def test_real_worker_same_name_then_reuse_after_old_drain(self):
        if os.name != "posix":
            self.skipTest("需要 POSIX 子进程")
        import shutil
        warm._settle_on_withdraw(self.ag)
        self.ag._flush_pending_tails = lambda **_: True
        home = Path(self.ag.worker_home)
        shutil.copyfile(fixtures.WORKER_PKG.parent / "labmon_worker.py", home / "labmon_worker.py")
        (home / "worker").symlink_to(fixtures.WORKER_PKG, target_is_directory=True)
        self.w = fixtures.load_worker(dict(fixtures.no_host(self.root), LABMON_HOME=str(home)))
        self.worker = self.w.Worker(self.ag.host_id)
        self.worker.cpus_for = lambda *_: 1
        self.worker._pick_cpu_affinity = lambda *_: (None, None)
        self.worker.info = {}
        from labmon.colab_pool import drive_plan
        payload = dict(line="same|echo ok", cmd='test "$PWD" = "$LABMON_PROJ/atlas" && '
                       'test "$LABMON_PROJ" = "$LABMON_WORK_DIR" && test "$LABMON_CACHE" = "$LABMON_PROJ/.cache" && '
                       'test "$LABMON_SCRATCH" = "$QUEUE_ROOT/.scratch" && echo "task-$LABMON_ATTEMPT_ID"')
        drive_plan.materialize(payload, "atlas")
        cmd = payload["cmd"]
        path = self.launch_task("a", 1, cmd=cmd)
        (path / "atlas").mkdir()
        second = cmd + ' && for i in {1..200}; do [ -f done-a ] && exit 7; sleep 0.02; done'
        self.assertEqual(path, self.launch_task("b", 2, append=True, cmd=second))
        qa, pa = self.run_task("a", cmd)
        qb, pb = self.run_task("b", second)
        self.assertNotEqual(qa["logs"], qb["logs"])
        self.assertNotEqual(qa["state"], qb["state"])
        self.check_exit("a", qa, pa, 0)
        self.stop_slot("a", 3)
        self.assertTrue(path.is_dir())
        self.assertIsNone(pb.poll())
        (path/"atlas/done-a").touch()
        self.check_exit("b", qb, pb, 7)
        with patch.object(self.ag, "_op_override") as override:
            self.stop_slot("b", 4)
            override.assert_not_called()
        self.assertFalse(path.exists())
        pause = dict(kind="pause", target="other", by="admin")
        write_atomic(self.hdir/"overrides.json", json.dumps([dict(kind="drain", until=None), pause]))
        self.common["lease_id"] = "next"
        cmd = 'test "$PWD" = "$LABMON_WORK_DIR" && echo "task-$LABMON_ATTEMPT_ID"'
        self.launch_task("c", 5, cmd=cmd)
        qc, pc = self.run_task("c", cmd)
        self.assertEqual([o for o in self.worker.ovr if o["kind"] != "deadline"], [pause])
        self.check_exit("c", qc, pc, 0)
        self.stop_slot("c", 6)
        self.assertEqual(self.ag._warm_state, "warm_idle")

    def test_guarded_agent_keeps_each_delivery_until_last_cleanup(self):
        if os.name != "posix":
            self.skipTest("需要文件锁")
        self.enterContext(patch.dict(sys.modules, labmon_agent=labmon_agent))
        self.ag.__class__ = guard.guarded_class(labmon_agent.EphemeralAgent, self.root)
        vm = dict(instance_id=self.ag.instance_id, host_id=self.ag.host_id, worker_home=self.ag.worker_home,
                  vm_launch_op_id="launch", guard_version=1, board_seen=0, idle_release_s=120,
                  lease_gen=self.ag._lease_gen, attempt_id="old", lease_id="old", cleaned=True)
        guard.publish_guard_state(self.root, vm)
        for gen, aid in enumerate("ab", 1):
            cmd = dict(self.common, attempt_id=aid, gen=gen, project="demo", job_name=aid, sync_mode="legacy",
                       line=aid+"|echo ok", append_slot=gen > 1, require_drive_sync=True)
            ack = self.ag.execute_op("pool_lease_start", cmd)
            self.assertTrue(ack["ok"], ack)
            with self.ag._lease_cv:
                self.assertTrue(self.ag._lease_cv.wait_for(
                    lambda: self.ag._active_slots.get(aid, {}).get("stage") == "running", timeout=3))
            sync = dict(stage="ok", run_id=self.ag.instance_id, attempt_id=aid, final_gen="done", final_ok=True)
            write_atomic(self.dirs / aid / "ckpt/.sync_state.json", json.dumps(sync))
        self.ag._worker_running = lambda: False
        vm = guard.read_guard_state(self.root)
        for slot in guard.guard_slots(vm):
            slot.update(stop_requested=True, forced_end=True)
        guard.publish_guard_state(self.root, vm)
        for gen, aid in enumerate("ab", 2):
            ack = self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id=aid, gen=gen))
            self.assertTrue(ack["ok"], ack)
            with self.ag._lease_cv:
                self.assertTrue(self.ag._lease_cv.wait_for(lambda: aid not in self.ag._active_slots, timeout=3))
            vm = guard.read_guard_state(self.root)
            self.assertEqual(guard.guard_slot(vm, aid)["result_state"], "confirmed")
            self.assertNotIn("stop_requested", guard.guard_slot(vm, aid))
            if aid == "a":
                self.assertEqual(vm["attempt_id"], "b")
                self.assertTrue((self.dirs / "b/ckpt/.sync_state.json").exists())
                self.assertFalse(self.checks)
        self.assertNotIn("slot_states", vm)
        self.assertEqual(self.checks, [1])
        self.assertEqual(self.ag._warm_state, "warm_idle")
        self.ag._worker_running = lambda: True
        next_job = dict(self.common, gen=4, lease_id="next", attempt_id="c", project="demo", job_name="c", line="c|echo ok")
        self.assertTrue(self.ag.execute_op("pool_lease_start", next_job)["ok"])
        with self.ag._lease_cv:
            self.assertTrue(self.ag._lease_cv.wait_for(
                lambda: self.ag._active_slots.get("c", {}).get("stage") == "running", timeout=3))

    def test_autonomous_timeout_is_per_attempt(self):
        self.start()
        self.ag._worker_running = lambda: False
        slot = self.ag._active_slots["b"]
        slot["deadline"] = self.ag._mono()-1
        self.assertFalse(self.ag._check_pool_deadlines())
        with self.ag._lease_cv:
            self.ag._lease_cv.wait_for(lambda: "b" not in self.ag._active_slots, timeout=1)
        pl = self.ag._build_ephemeral_meta()["pool_lease"]
        self.assertEqual(pl["active_attempt_ids"], ["a"])
        self.assertTrue(pl["completed_slots"][0]["autonomous_timeout"])
        self.assertTrue((self.dirs / "a/work/jobs.txt").exists())
        self.assertFalse(self.checks)

    def test_new_append_after_second_slot_stops(self):
        self.start()
        self.ag._worker_running = lambda: False
        self.stop_slot("b", 3)
        self.ag._worker_running = lambda: True
        cmd = dict(self.common, attempt_id="c", gen=2, append_slot=True, job_name="c", project="demo", line="c|echo ok")
        ack = self.ag.execute_op("pool_lease_start", cmd)
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["data"]["stage"], "running")
        self.assertEqual(set(self.ag._active_slots), {"a", "c"})
        self.assertFalse(self.checks)

    def test_stale_snapshot_needs_worker_settlement_before_tail_flush(self):
        self.start()
        self.ag.worker_tick_s = .01
        job = dict(attempt_id="a", pid=42, pstart=7)
        write_atomic(self.hdir/"status.json", json.dumps(dict(t=1, running=[job])))
        with patch.object(labmon_agent, "_kill_pgrp", return_value=True), patch.object(common, "pstart", return_value=7), \
                patch.object(osutil, "is_pgrp_alive", return_value=False), patch.object(self.ag, "_flush_pending_tails") as flush:
            self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
            self.assertIn("a", self.ag._active_slots)
            self.assertTrue((self.dirs/"a/work").exists())
            flush.assert_not_called()
            write_atomic(self.hdir/"usage.jsonl", json.dumps(dict(attempt_id="a", t1=2, rc=1))+"\n")
            self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
            flush.assert_not_called()
            self.ag._read_status_local = lambda: dict(t=time.time(), settled_through=time.monotonic(), running=[])
            self.stop_slot("a", 2)
            flush.assert_called_once()

    def test_last_drain_ignores_only_own_held_job(self):
        self.start()
        self.ag._worker_running = lambda: False
        self.stop_slot("a", 2)
        self.ag._worker_running = lambda: True
        self.ag.worker_tick_s = .01
        waiting = dict(root=str(self.dirs/"b/work"), held="drain")
        self.ag._read_status_local = lambda: dict(t=time.time(), settled_through=time.monotonic(), running=[], waiting=[waiting])
        self.stop_slot("b", 3)
        self.assertEqual(self.ag._warm_state, "warm_idle")
        self.assertFalse(self.ag._want_unassign)

    def test_missing_process_identity_and_worker_query_error_block_cleanup(self):
        self.start()
        self.ag.worker_tick_s = .01
        self.ag._worker_running = lambda: False
        self.ag._read_status_local = lambda: dict(t=1, running=[dict(attempt_id="a", pid=42)])
        with patch.object(labmon_agent, "_kill_pgrp") as stop:
            self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
            stop.assert_not_called()
        del self.ag._worker_running
        self.ag._read_status_local = lambda: dict(t=1, running=[])
        with patch.object(common, "alive", side_effect=subprocess.TimeoutExpired("查询", 1)), \
                patch.object(labmon_agent, "_run_child", side_effect=subprocess.TimeoutExpired("查询", 1)):
            self.assertIsNone(self.ag._worker_running())
            self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
            self.assertIn("a", self.ag._active_slots)

    def test_unverified_original_pid_survives_empty_retry(self):
        self.start()
        self.ag._worker_running = lambda: False
        status = dict(running=[dict(attempt_id="a", pid=42)])
        self.ag._read_status_local = lambda: status
        reset = dict(self.common, attempt_id="a", gen=2)
        with patch.object(labmon_agent, "_kill_pgrp") as stop, patch.object(osutil, "is_pgrp_alive", return_value=True) as live:
            for _ in range(2):
                self.assertEqual(self.ag.execute_op("pool_lease_reset", reset)["data"]["stage"], "reset_blocked")
                status["running"] = []
            live.assert_called_with(42)
            live.return_value = False
            self.stop_slot("a", 2)
            stop.assert_not_called()

    def test_old_waiting_never_proves_online_exit(self):
        self.start()
        self.ag.worker_tick_s = .01
        slot = self.ag._active_slots["a"]
        for age in (3600, 8000, 16000):
            status = dict(t=time.time()-age, running=[], waiting=[dict(root=slot["work_dir"])])
            self.ag._read_status_local = lambda: status
            self.assertFalse(self.ag._stop_slot_compute({}, slot, "a", True)[0])

    def test_retry_same_reset_with_static_snapshot_after_worker_exit(self):
        self.start()
        self.ag._worker_running = lambda: False
        self.ag.worker_tick_s = 0.05
        job = dict(attempt_id="a", pid=42, pstart=7)
        write_atomic(self.hdir/"status.json", json.dumps(dict(t=1, running=[job])))
        payload = dict(self.common, attempt_id="a", gen=2)
        with patch.object(labmon_agent, "_kill_pgrp", side_effect=[False, True]) as stop, \
                patch.object(common, "pstart", return_value=7), patch.object(osutil, "is_pgrp_alive", return_value=False):
            ack = self.ag.execute_op("pool_lease_reset", payload)
            self.assertEqual(ack["data"]["stage"], "reset_blocked")
            self.assertTrue((self.dirs/"a/work").exists())
            bad = self.ag.execute_op("pool_lease_reset", dict(payload, release=True))
            self.assertFalse(bad["ok"])
            self.stop_slot("a", 2)
            self.assertEqual(stop.call_count, 2)
            self.assertTrue(self.ag.execute_op("pool_lease_reset", payload)["data"]["idempotent"])
        self.assertEqual(set(self.ag._active_slots), {"b"})
        self.assertFalse((self.dirs/"a").exists())

    def test_deadline_reset_does_not_signal_late_start(self):
        self.start()
        job = dict(attempt_id="a", pid=42, pstart=7)
        write_atomic(self.hdir/"status.json", json.dumps(dict(t=time.time(), running=[job])))
        payload = dict(self.common, attempt_id="a", gen=2, idle_only=True)
        with patch.object(labmon_agent, "_kill_pgrp") as kill:
            ack = self.ag.execute_op("pool_lease_reset", payload)
            self.assertEqual(ack["data"]["stage"], "reset_blocked")
            kill.assert_not_called()
        self.assertTrue((self.dirs/"a/work").exists())

    def test_retry_rechecks_remembered_group_after_worker_restart(self):
        self.start()
        self.ag._worker_running = lambda: False
        job = dict(attempt_id="a", pid=42, pstart=7)
        write_atomic(self.hdir/"status.json", json.dumps(dict(t=1, running=[job])))
        payload = dict(self.common, attempt_id="a", gen=2)
        with patch.object(labmon_agent, "_kill_pgrp", return_value=True), \
                patch.object(common, "pstart", return_value=7), patch.object(osutil, "is_pgrp_alive", return_value=True) as live:
            for _ in range(2):
                ack = self.ag.execute_op("pool_lease_reset", payload)
                self.assertEqual(ack["data"]["stage"], "reset_blocked")
                self.assertTrue((self.dirs/"a/work").exists())
                write_atomic(self.hdir/"status.json", '{"running":[]}')
            live.return_value = False
            self.stop_slot("a", 2)

    def test_reset_keeps_other_process_group_and_registration(self):
        if os.name != "posix":
            self.skipTest("需要 POSIX 进程组")
        self.start()
        qdir = self.hdir / "queues"
        qdir.mkdir(exist_ok=True)
        procs = {}
        for aid in "ab":
            write_atomic(qdir / (aid+".json"), json.dumps(dict(root=str(self.dirs / aid / "work"))))
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            procs[aid] = proc
            self.addCleanup(proc.kill)
            threading.Thread(target=proc.wait, daemon=True).start()
        self.ag._worker_running = lambda: False
        # 沙箱可能不允许 ps，出生时钟用独立的合成值，进程组仍为真实子进程。
        births = {proc.pid: index for index, proc in enumerate(procs.values(), 1)}
        self.enterContext(patch.object(common, "pstart", side_effect=births.get))
        self.ag._read_status_local = lambda: dict(running=[dict(pid=p.pid, attempt_id=a, pstart=births[p.pid])
                                                           for a, p in procs.items() if p.returncode is None])
        self.stop_slot("a", 2)
        self.assertIsNotNone(procs["a"].returncode)
        self.assertIsNone(procs["b"].returncode)
        self.assertTrue((qdir / "b.json").exists())
        self.assertTrue((self.dirs / "b/work/jobs.txt").exists())
        self.assertFalse((self.dirs / "a").exists())
        self.assertFalse(self.checks)
        self.assertEqual(self.ag._warm_state, "busy")
        self.stop_slot("b", 3)
        self.assertEqual(self.checks, [1])
        self.assertEqual(self.ag._warm_state, "warm_idle")

    def guarded(self, aids):
        self.enterContext(patch.dict(sys.modules, labmon_agent=labmon_agent))
        self.ag.__class__ = guard.guarded_class(labmon_agent.EphemeralAgent, self.root)
        self.ag._managed_release = True
        vm = dict(instance_id=self.ag.instance_id, host_id=self.ag.host_id, worker_home=self.ag.worker_home,
                  vm_launch_op_id="launch", guard_version=1, board_seen=0, idle_release_s=120,
                  lease_gen=self.ag._lease_gen, attempt_id="old", lease_id="old", cleaned=True)
        guard.publish_guard_state(self.root, vm)
        for gen, aid in enumerate(aids, 1):
            cmd = dict(self.common, attempt_id=aid, gen=gen, project="demo", job_name=aid,
                       line=aid+"|echo ok", append_slot=gen > 1)
            self.assertTrue(self.ag.execute_op("pool_lease_start", cmd)["ok"])
            with self.ag._lease_cv:
                self.assertTrue(self.ag._lease_cv.wait_for(
                    lambda: self.ag._active_slots.get(aid, {}).get("stage") == "running", timeout=3))
        self.ag._worker_running = lambda: False

    def test_worker_failure_keeps_slot_identity_in_mixed_usage(self):
        worker = fixtures.worker_module(self.root).Worker("demo")
        worker.info = {}
        rows = [dict(project="proj-a", attempt_id="a")]
        worker.usage_add = rows.append
        worker.event = lambda *_args, **_kw: None
        worker.qenv = lambda _: dict(LABMON_ATTEMPT_ID="b")
        q = dict(root=str(self.root), state=str(self.root/"missing"), project="proj-b", jobs="jobs.txt", env="env")
        worker.fail_unstarted(q, dict(name="demo"), "启动失败")
        agent._validate_ephemeral_payload("demo", "proj-a", status={}, events=[], regs=[], usage=rows,
                                          slot_projects={"a": "proj-a", "b": "proj-b"})
        self.assertEqual(rows[-1]["attempt_id"], "b")

    def test_online_retry_withdrawal(self):
        self.start()
        self.ag.worker_tick_s = .01
        status = dict(t=time.time(), running=[], waiting=[], settled_through=time.monotonic())
        with patch.object(self.ag, "_worker_running", return_value=True), patch.object(self.ag, "_read_status_local", return_value=status):
            self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
            self.assertIn("a", self.ag._active_slots)
            status["settled_through"] = time.monotonic()
            self.stop_slot("a", 2)

    def test_runtime_guard_retries_preserve_withdrawal_until_reregistered(self):
        self.guarded("ab")
        state = guard.read_guard_state(self.root)
        for slot in guard.guard_slots(state):
            slot["task_limit"] = 1
        guard.publish_guard_state(self.root, state)
        status = dict(t=time.time(), running=[], waiting=[], settled_through=time.monotonic())
        with patch.object(labmon_agent.EphemeralAgent, "_worker_running", return_value=True), \
                patch.object(labmon_agent.EphemeralAgent, "_read_status_local", return_value=status):
            guard._check_runtime_limit(self.root, 10)
            self.assertFalse(guard.claim_release(self.root, guard.identity(state), now_mono=10, immediate=True))
            status["settled_through"] = time.monotonic()
            # 新登记只使本槽重新等待下一轮，另一槽的首次撤登记时刻保持不变。
            path = self.hdir/"queues"/"return.json"
            write_atomic(path, json.dumps(dict(root=self.ag._active_slots["a"]["work_dir"])))
            guard._check_runtime_limit(self.root, 11)
            self.assertFalse(guard.claim_release(self.root, guard.identity(state), now_mono=11, immediate=True))
            current = guard.read_guard_state(self.root)
            self.assertGreater(guard.guard_slot(current, "a")["withdrawn_at"], status["settled_through"])
            self.assertLess(guard.guard_slot(current, "b")["withdrawn_at"], status["settled_through"])
            status["settled_through"] = time.monotonic()
            guard._check_runtime_limit(self.root, 12)
            self.assertTrue(guard.claim_release(self.root, guard.identity(state), now_mono=12, immediate=True))

    def test_duplicate_reset_reports_original_cleanup_state(self):
        self.start()
        self.ag._worker_running = lambda: False
        self.stop_slot("a", 2)
        self.stop_slot("b", 3)
        ack = self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))
        self.assertEqual(ack["data"]["warm_state"], "busy")

    def test_crash_between_spawn_and_current_preserves_directory(self):
        from unittest.mock import Mock, PropertyMock
        from labmon.worker import queue
        self.guarded("ab")
        worker = fixtures.worker_module(self.root).Worker("demo")
        Path(worker.p.scratch_lock).parent.mkdir(parents=True, exist_ok=True)
        worker.info = {}
        worker._claim_for_start = lambda *_: (None, None)
        worker._pick_cpu_affinity = lambda *_: (None, None)
        worker.cpus_for = lambda *_: 1
        worker.qenv = lambda *_: dict(LABMON_ATTEMPT_ID="a")
        slot = self.ag._active_slots["a"]
        work = Path(slot["work_dir"])
        state = work/".state"
        state.mkdir(exist_ok=True)
        q = dict(root=str(work), env="", logs=str(work), state=str(state), project="demo", key="a", jobs="jobs.txt")
        job = dict(name="a", cmd="echo ok", ngpu=0)
        worker.active.add("a")
        marker = Path(queue.launch_intent(work))
        for fault in ("spawn", "scratch", "confirm"):
            with self.subTest(fault=fault):
                worker._note_scratch = Mock(side_effect=OSError("写入中断") if fault == "scratch" else None)
                worker._confirm_start = Mock(side_effect=RuntimeError("确认前中断"))
                child = Mock(pid=42)
                if fault == "spawn":
                    # Popen 已成功返回，首次把子进程登记到内存时崩溃。
                    type(child).pid = PropertyMock(side_effect=RuntimeError("创建后中断"))
                with patch.object(subprocess, "Popen", return_value=child) as create:
                    with self.assertRaises((RuntimeError, OSError)) as raised:
                        worker.start(q, job, [])
                    self.assertEqual(str(raised.exception), {"spawn": "创建后中断", "scratch": "写入中断", "confirm": "确认前中断"}[fault])
                    self.assertEqual(worker._note_scratch.called, fault != "spawn")
                    self.assertEqual(worker._confirm_start.called, fault == "confirm")
                    self.assertEqual(marker.read_text(encoding="utf-8"), "a")
                    self.assertIn("未确认", worker.start(q, job, [])[0])
                    create.assert_called_once()
                with patch.object(self.ag, "_cleanup_lease_dir") as clean:
                    reset = dict(self.common, attempt_id="a", gen=2)
                    self.assertTrue(self.ag._enqueue_pool_op("pool_lease_reset", reset)["ok"])
                    with self.ag._lease_cv:
                        self.assertTrue(self.ag._lease_cv.wait_for(
                            lambda: self.ag._active_slots["a"]["stage"] == "reset_blocked", timeout=3))
                    clean.assert_not_called()
                    self.assertTrue(work.exists())
                marker.unlink()

    def test_upgrade_after_completed_cleanup(self):
        self.guarded("a")
        with patch.object(self.ag, "_cleanup_lease_dir", wraps=self.ag._cleanup_lease_dir) as clean:
            self.assertTrue(self.ag.execute_op("pool_lease_reset", dict(self.common, attempt_id="a", gen=2))["ok"])
            with self.ag._lease_cv:
                self.assertTrue(self.ag._lease_cv.wait_for(lambda: self.ag._warm_state == "warm_idle", timeout=4))
            self.assertTrue(guard.read_guard_state(self.root)["cleaned"])
            up = dict(self.common, attempt_id="a", gen=3, release=True)
            for bad in (dict(up, lease_id="other"), dict(up, attempt_id="b"), dict(up, gen=4)):
                self.assertFalse(self.ag.execute_op("pool_lease_reset", bad)["ok"])
            for _ in range(2):
                self.assertTrue(self.ag.execute_op("pool_lease_reset", up)["ok"])
                self.assertEqual(self.ag._warm_state, "releasing")
                self.assertEqual(guard.read_guard_state(self.root)["lease_gen"], 3)
            self.assertFalse(self.ag.execute_op("pool_lease_reset", dict(up, gen=2))["ok"])
            clean.assert_called_once()

    def test_shutdown_waits_for_each_delivery(self):
        self.guarded("ab")
        vm = guard.read_guard_state(self.root)
        for aid, slot in self.ag._active_slots.items():
            slot.update(require_drive_sync=True, sync_mode="auto")
            state = guard.guard_slot(vm, aid)
            state.update(require_drive_sync=True, sync_mode="auto")
            if aid == "a":
                state.update(result_state="confirmed")
        guard.publish_guard_state(self.root, vm)
        self.ag._op_override = lambda *_: dict(ok=True)
        self.ag._op_worker_stop = lambda *_: dict(ok=True, out="worker 未安装")
        self.ag._sync_closing = lambda: True
        self.ag._flush_pending_tails = lambda **kw: True
        self.ag._read_status_local = lambda: dict(running=[], waiting=[], t=time.time())
        self.ag._shutdown(remote_stop=True)
        self.assertFalse(self.ag._drained)
        self.assertIn("b 同步未完成", self.ag._release_reason)
        self.assertNotIn("a 同步未完成", self.ag._release_reason)

    def test_crash_after_current_before_status_survives_restart(self):
        from types import SimpleNamespace
        from labmon.worker.core import Worker
        self.guarded("ab")
        slot = self.ag._active_slots["a"]
        state = Path(slot["work_dir"])/".state"
        Worker._confirm_start(SimpleNamespace(host=self.ag.host_id), {}, dict(name="a"), str(state),
                              None, SimpleNamespace(pid=42), time.time())
        status = dict(waiting=[dict(attempt_id="a")], running=[], t=1)
        with patch.object(labmon_agent.EphemeralAgent, "_read_status_local", return_value=status), \
                patch.object(osutil, "is_pgrp_alive", return_value=True) as live, patch.object(labmon_agent, "_kill_pgrp") as kill:
            self.assertFalse(self.ag._stop_slot_compute({}, slot, "a", True)[0])
            saved = guard.guard_slot(guard.read_guard_state(self.root), "a")
            self.assertEqual(saved["stop_groups"], [dict(attempt_id="a", pid=42, pstart=None)])
            (state/"current").unlink()
            slot.pop("stop_groups")
            status.update(t=time.time(), waiting=[])
            self.assertFalse(self.ag._stop_slot_compute({}, slot, "a", True)[0])
            live.assert_called_with(42)
            kill.assert_not_called()
            live.return_value = False
            self.assertTrue(self.ag._stop_slot_compute({}, slot, "a", True)[0])

    def test_release_upgrade_during_flush_fences_cleanup(self):
        self.guarded("a")
        self.ag._stop.set()
        self.ag._lease_thread.join(2)
        newer = dict(self.common, attempt_id="a", gen=3, release=True)
        old = dict(self.common, attempt_id="a", gen=2)
        with patch.object(self.ag, "_ensure_lease_executor"), patch.object(self.ag, "_stop_slot_compute", return_value=(True, "")):
            self.assertTrue(self.ag._enqueue_pool_op("pool_lease_reset", old)["ok"])
            def upgrade(**kwargs):
                self.assertTrue(self.ag._enqueue_pool_op("pool_lease_reset", newer)["ok"])
                return True
            with patch.object(self.ag, "_flush_pending_tails", side_effect=upgrade), \
                    patch.object(self.ag, "_cleanup_lease_dir", return_value=(True, "")) as clean:
                self.ag._run_pool_lease_reset(old)
                clean.assert_not_called()
            state = guard.read_guard_state(self.root)
            self.assertEqual(state["lease_gen"], 3)
            self.assertFalse(state.get("cleaned"))
            self.assertTrue((self.dirs/"a/work").exists())
            with patch.object(self.ag, "_flush_pending_tails", return_value=True):
                self.ag._run_pool_lease_reset(newer)
            self.assertTrue(guard.read_guard_state(self.root)["cleaned"])
            self.assertEqual(self.ag._warm_state, "releasing")

    def check_shutdown(self, aids):
        self.guarded(aids)
        jobs = [dict(attempt_id=aid, pid=i, pstart=i+1) for i, aid in enumerate(aids, 42)]
        self.ag._op_override = lambda *_: dict(ok=True)
        self.ag._op_worker_stop = lambda *_: dict(ok=True, out="worker 未安装")
        self.ag._sync_closing = lambda: True
        self.ag._flush_pending_tails = lambda **kw: True
        self.ag._wait_drive_sync_converged = lambda: (True, "")
        self.ag._read_status_local = lambda: dict(running=[j for j in jobs if j["pid"] not in stopped])
        stopped = []
        with patch.object(labmon_agent, "_kill_pgrp", side_effect=lambda pid, **kw: stopped.append(pid) is None), \
                patch.object(osutil, "is_pgrp_alive", return_value=False):
            self.ag._shutdown(remote_stop=True)
        self.assertEqual(stopped, [j["pid"] for j in jobs])
        vm = guard.read_guard_state(self.root)
        for job in jobs:
            self.assertEqual(guard.guard_slot(vm, job["attempt_id"])["stop_groups"], [job])
        self.assertTrue(self.ag._drained)

    def test_managed_shutdown_single(self):
        self.check_shutdown("a")

    def test_managed_shutdown_shared(self):
        self.check_shutdown("ab")


class WarmQueueRound(MediumTest):
    """同一写事务内比较共享候选与逐卡独立选单。"""

    def setUp(self):
        self.now = 1796000000.
        _, self.owner, self.member, self.third, _ = warm._setup_pool_env(self, now=self.now)
        self.pid = "colab:" + self.owner.name
        pool.update_pool_config(self.pid, dict(max_concurrent=12, member_weights={self.member.name: 3}),
                                who=self.owner, t=self.now)

    def cards(self, *models):
        for i, accel in enumerate(models):
            warm._register_online_pool_card(f"colab-demo-{i}", f"inst-{i}", accel=accel,
                                            high_mem=accel == "A100", now=self.now)
        db = self.enterContext(store.colab_write_tx("合成热卡吸收"))
        state = model._norm_colab_grab(json.loads(model._provider_row(db, self.pid)[0])["grab"])
        for i, card in enumerate(state["warm_cards"].values()):
            card["warm_agent_ready"] = i % 2 == 0
        return db, state

    def absorb(self, db, state):
        result = {}
        grab._absorb_waiting_jobs_in_tx(db, self.pid, state, self.now, True, state["targets"], {}, [], result)
        return result.get("absorbed", [])

    def test_one_scan_for_many_cards(self):
        pool.queue_new(self.owner, "proj-a", self.pid, "jobs.txt", par=8, t=self.now)
        pool.save_provider_state(self.owner.name, dict(balance=50., updated=self.now), t=self.now)
        db, state = self.cards(*(["A100", "T4"] * 4))
        db.executemany("""INSERT INTO colab_jobs(queue_id,pool_id,project,name,line,cmd,pos,status,submitted_by,created_at)
            SELECT queue_id,pool_id,project,?,?, 'echo ok',?,?,created_by,? FROM colab_queues""",
            ((f"batch{i}", f"batch{i}|echo ok", i, "done" if i < 1000 else "queued", self.now) for i in range(1300)))
        with patch.object(attempts, "_pool_dep_status_maps_in_conn", wraps=attempts._pool_dep_status_maps_in_conn) as deps, \
                patch.object(attempts, "_row_to_sched_job", wraps=attempts._row_to_sched_job) as parse, \
                patch.object(attempts, "_reserved_cu_in_conn", wraps=attempts._reserved_cu_in_conn) as reserved, \
                patch.object(attempts, "_queue_busy_counts_in_conn", wraps=attempts._queue_busy_counts_in_conn) as busy:
            absorbed = self.absorb(db, state)
        self.assertEqual(len(absorbed), 8)
        self.assertEqual(len({r["job_id"] for r in absorbed}), 8)
        self.assertEqual(deps.call_count, 1)
        self.assertEqual(busy.call_count, 1)
        self.assertEqual(reserved.call_count, 1)
        self.assertLessEqual(parse.call_count, 300 + len(absorbed))

    def test_matches_independent_selection(self):
        import copy
        for actor, project, par, lines in (
            (self.owner, "proj-a", 3, ["a|echo ok # gpu=T4 max_cu=2", "b|echo ok # gpu=A100 max_cu=2",
                                      "c|echo ok # after=a max_cu=1", "d|echo ok # max_cu=5"]),
            (self.member, "proj-b", 1, ["e|echo ok # gpu=A100 max_cu=2", "f|echo ok # max_cu=1"]),
            (self.third, "proj-c", 2, ["g|echo ok # max_cu=4", "h|echo ok # max_cu=1", "i|echo ok # max_cu=1"]),
        ):
            args = actor, project, self.pid, "jobs.txt"
            pool.queue_new(*args, par=par, t=self.now)
            pool.queue_add(*args, lines, t=self.now)
        pool.save_provider_state(self.owner.name, dict(balance=7., updated=self.now), t=self.now)
        db, state = self.cards("A100", "T4", "A100", "T4", "A100", "T4")
        db.executemany("INSERT INTO colab_cu_ledger(pool_id,t0,t1,kind,user,cu) VALUES (?,?,?,'pool_job',?,?)",
                       [(self.pid, self.now-20, self.now-10, actor.name, cu)
                        for actor, cu in ((self.owner, 1), (self.member, 2), (self.third, 4))])
        names = dict(db.execute("SELECT job_id,name FROM colab_jobs"))
        db.execute("SAVEPOINT independent")
        expected = []
        reference = copy.deepcopy(state)
        for name, card in reference["warm_cards"].items():
            job = attempts._next_queued_job_in_conn(db, self.pid, grab=reference, include_inflight_grabs=False,
                                                    card=card, now=self.now)
            if not job:
                continue
            if card["warm_agent_ready"]:
                bound = leases._reserve_online_warm_card_reuse_in_tx(db, self.pid, card, job, reference, self.now)
            else:
                bound = leases._reserve_warm_card_launch_in_tx(db, self.pid, card, job, reference, self.now)
            self.assertTrue(bound["bound"])
            expected.append((name, job["job_name"], card["state"]))
        db.execute("ROLLBACK TO independent")
        db.execute("RELEASE independent")
        self.assertEqual([r[1] for r in expected], ["e", "a", "b", "h"])
        actual = [(r["session_name"], names[r["job_id"]], state["warm_cards"][r["session_name"]]["state"])
                  for r in self.absorb(db, state)]
        self.assertEqual(actual, expected)
        self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now, grab=state), 7)

    def test_short_lifetime_and_released_reservation_restore_skipped_heads(self):
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        pool.queue_new(*args, par=3, t=self.now)
        jobs = pool.queue_add(*args, ["long|echo ok # est_min=240 max_cu=2", "costly|echo ok # max_cu=3",
                                     "small|echo ok # max_cu=1"], t=self.now)["job_ids"]
        pool.save_provider_state(self.owner.name, dict(balance=6., updated=self.now), t=self.now)
        db, state = self.cards("A100", "A100", "A100")
        cards = list(state["warm_cards"].values())
        cards[0]["born_at"] = self.now - 21*3600
        state["tasks"].append(dict(id="intent", status="submitting", job_id=jobs["small"],
                                   attempt=dict(reserved_cu=6., op_id="pending")))
        self.assertEqual([r["job_id"] for r in self.absorb(db, state)], [jobs[k] for k in ("small", "long", "costly")])
        self.assertEqual(state["tasks"][0]["status"], "cancelled")
        self.assertEqual(billing._reserved_cu_in_conn(db, self.pid, self.now, grab=state), 6.)

    def test_tick_shares_scan_with_inspection_and_new_request(self):
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        pool.queue_new(*args, par=3, t=self.now)
        pool.queue_add(*args, ["one|echo ok", "two|echo ok", "three|echo ok"], t=self.now)
        cards = []
        for i in range(2):
            hid = f"colab-demo-{i}"
            warm._register_online_pool_card(hid, f"inst-{i}", now=self.now)
            cards.append(dict(name=hid, accel="A100", high_mem=True, status="ACTIVE"))
        agent.provider_record_heartbeat(self.pid, dict(sessions=cards, sample_id="存在", observed_at=self.now+1),
                                        provider_id="p1", t=self.now+1)
        with patch.object(attempts, "_pool_dep_status_maps_in_conn", wraps=attempts._pool_dep_status_maps_in_conn) as deps:
            result = pool.colab_grab_tick(self.pid, t=self.now+1)["pools"][self.pid]
        self.assertEqual(len(result["absorbed"]), 2)
        self.assertEqual(len(result["dispatched"]), 1)
        self.assertEqual(deps.call_count, 1)

    def test_exhausted_budget_skips_repeated_prefix_checks(self):
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        pool.queue_new(*args, par=8, t=self.now)
        lines = [f"job{i}|echo ok # max_cu=1" for i in range(80)]
        pool.queue_add(*args, lines, t=self.now)
        pool.save_provider_state(self.owner.name, dict(balance=1., updated=self.now), t=self.now)
        db, state = self.cards(*(["A100"] * 8))
        with patch.object(billing, "_reserve_cu_check_in_conn", wraps=billing._reserve_cu_check_in_conn) as check:
            result = self.absorb(db, state)
        self.assertEqual(len(result), 1)
        self.assertLessEqual(check.call_count, len(lines) + 2)

    def test_failed_reservation_keeps_the_job_and_budget(self):
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        pool.queue_new(*args, par=1, t=self.now)
        first = pool.queue_add(*args, ["first|echo ok # max_cu=2", "next|echo ok"], t=self.now)["job_ids"]["first"]
        pool.save_provider_state(self.owner.name, dict(balance=2., updated=self.now), t=self.now)
        db, state = self.cards("T4", "T4", "T4")
        cards = list(state["warm_cards"].values())
        cards[0]["append_cancel"] = True
        result = self.absorb(db, state)
        self.assertEqual([(r["session_name"], r["job_id"]) for r in result], [(cards[1]["session_name"], first)])
        self.assertEqual([card["state"] for card in cards], ["warm_idle", "launching", "warm_idle"])
