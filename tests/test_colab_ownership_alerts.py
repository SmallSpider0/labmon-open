"""合成临时实例与供给采样，核对计费归属和漏监控告警。"""
from unittest import mock

from labmon import colabpool as pool, collect, ephemeral as ep, projects, store
from labmon.colab_pool import grab
from tests import fixtures
from tests.sizes import MediumTest


T = 1_800_000_000.


class OwnershipAlerts(MediumTest):
    def setUp(self):
        root = fixtures.isolated(self, primary=True)
        (root / "hosts.toml").write_text("")
        fixtures.add_account("admin-test", "admin", t=T)
        for user in ("buyer", "member"):
            fixtures.add_account(user, "user", t=T)
            pid = "test-" + user
            projects.put_config(pid, f'id = "{pid}"\ntitle = "合成"\n', owner=user)
        pool.ensure_pool("buyer", t=T)

    def register(self, **extra):
        body = dict(project="test-buyer", host_id="tmp-1", instance_id="i-1", ttl_s=600)
        body.update(extra)
        ep.register_agent(body, who="buyer", t=T)

    def beat(self, at, n, rate=3):
        result = grab._save_heartbeat_metrics("colab:buyer", "buyer", T + 900, {
            "usage": dict(active=n, rate=rate), "usage_sampled_at": at,
        })
        self.assertEqual(result, (True, None))

    def alerts(self):
        snap = dict(hosts=[], lanes=[], jobs=[], alerts=[])
        collect._ephemeral_alerts(dict(id="test-buyer"), snap, {}, T + 901)
        return [a["key"] for a in snap["alerts"] if a["key"].startswith("ephemeral_unmonitored:")]

    def test_generic_agent_neither_counts_nor_gets_rate(self):
        self.register(kind="generic", accel="L4")
        first = ep.save_colab("buyer", dict(active=1, rate=3), t=T)
        self.assertEqual(first["online_count"], 0)
        rec, = ep._load_all_cached()
        self.assertIsNone(rec["cu_rate"])
        self.assertNotIn("personal_pool", rec)
        self.beat(T + 900, 1)
        self.assertEqual(self.alerts(), [f"ephemeral_unmonitored:buyer:{int(T)}"])

    def test_late_zero_and_conflicting_replay(self):
        self.beat(T, 1)
        self.beat(T + 900, 2)
        for at in (T + 30, T + 900):
            self.beat(at, 0, 0)
            d = pool.get_provider_state("buyer")
            self.assertEqual([d.get(k) for k in ("active", "active_at", "over_since", "over_project", "rate")],
                             [2, T + 900, T, "test-buyer", 3])
            self.assertEqual(self.alerts(), [f"ephemeral_unmonitored:buyer:{int(T)}"])
        wake = []
        ep.save_colab("buyer", dict(updated=T + 5, active=0), t=T + 901, wake=wake)
        self.assertEqual(wake, [])
        ep.save_colab("buyer", dict(active=0), t=T + 902, wake=wake)
        self.assertEqual(wake, ["test-buyer"])
        self.beat(T + 899, 1)
        self.assertEqual(self.alerts(), [])
        self.assertIsNone(ep.get_colab("buyer")["over_since"])

    def test_ephemeral_lock_released_before_settlement(self):
        self.register(kind="generic")
        tx = store.colab_write_tx

        def checked(*args, **kwargs):
            self.assertFalse(ep._LOCK.locked())
            return tx(*args, **kwargs)

        with mock.patch.object(store, "colab_write_tx", checked):
            ep.save_colab("buyer", dict(balance=10, active=1), t=T)

    def test_generic_registration_and_snapshot(self):
        from labmon import agent, caps, overview
        self.register(kind="generic", label="Colab", accel="L4")
        ep.sync_agent_state("tmp-1", meta={"accel": "L4"}, t=T + 1)
        rec, = ep._load_all_cached()
        cfg = ep._agent_host_cfg(rec)
        entry = overview._host_entry(cfg, None, "等待心跳", False, None, ep.state_dir(), T + 2)
        ep._attach_colab_pool(entry, rec)
        self.assertEqual(caps.host_caps(cfg), caps.caps_of_entry(entry))
        self.assertFalse(entry["colab_instance"])
        self.assertNotIn("personal_pool", entry)
        project = projects.load_cfg("test-buyer")
        project["hosts"].append(cfg)
        probe = agent.probe_for_project(project, cfg, T + 2)
        snap = collect.build(project, {"tmp-1": probe}, projects.out_dir("test-buyer"), t=T + 2)
        self.assertFalse(snap["hosts"][0]["colab_instance"])
        self.assertIsNone(ep.colab_budget("test-buyer", snap, T + 2))
        self.assertIsNone(ep.colab_view("buyer"))

    def test_lease_rechecked_inside_settlement(self):
        from labmon.colab_pool import billing
        fixtures.join_colab_pool("colab:buyer", "member", who="buyer", t=T)
        self.register(kind="colab", project="test-member")
        rec, = ep._load_all_cached()
        self.assertEqual(rec["personal_pool"], "colab:member")
        self.assertNotIn("colab_pool", rec)
        original = billing.save_provider_state
        leases = []

        def acquire(*args, **kwargs):
            self.assertFalse(ep._LOCK.locked())
            leases.append(pool.acquire_lease("colab:buyer", "test-member", "tmp-1", holder="member", instance_id="i-1", t=T))
            return original(*args, **kwargs)

        with mock.patch.object(billing, "save_provider_state", acquire):
            got = ep.save_colab("buyer", dict(active=1, rate=4), t=T + 1)
        self.assertEqual(got["online_count"], 1)
        self.assertIsNone(got["over_since"])
        self.assertEqual(ep.save_colab("member", dict(active=1), t=T + 2)["online_count"], 0)
        pool.release_lease(leases[0]["lease_id"], state="released", t=T + 3)
        self.assertEqual(ep.save_colab("member", dict(active=1), t=T + 4)["online_count"], 1)
        self.assertEqual(ep.save_colab("buyer", dict(active=1), t=T + 4)["online_count"], 0)

    def test_replacement_after_commit_does_not_take_rate(self):
        from labmon.colab_pool import billing
        self.register(kind="colab")
        original = billing.save_provider_state

        def replace(*args, **kwargs):
            saved = original(*args, **kwargs)
            ep.register_agent(dict(host_id="tmp-1", instance_id="i-2", project="test-buyer", kind="generic"),
                              who="buyer", t=T + 2)
            return saved

        with mock.patch.object(billing, "save_provider_state", replace):
            ep.save_colab("buyer", dict(active=1, rate=4), t=T + 1)
        rec, = ep._load_all_cached()
        self.assertEqual(rec["instance_id"], "i-2")
        self.assertIsNone(rec["cu_rate"])
        self.assertNotIn("personal_pool", rec)

    def test_generic_machine_never_enters_ledger(self):
        self.register(kind="generic", accel="L4")
        ep.save_colab("buyer", dict(active=1, balance=10), t=T)
        ep.sync_agent_state("tmp-1", meta={"closing": True, "released": True}, t=T + 20)
        state = pool.get_provider_state("buyer")
        self.assertNotIn("pending_inst_spans", state)
        self.assertIsNone(state.get("last_ended_at"))
        ep.save_colab("buyer", dict(active=1, balance=9), t=T + 30)
        with store.colab_read_conn() as conn:
            rows = conn.execute("SELECT kind, cu FROM colab_cu_ledger WHERE pool_id=?", ("colab:buyer",)).fetchall()
        self.assertEqual(rows, [("external", 1.0)])

    def test_late_heartbeat_does_not_repeat_notification(self):
        from labmon import serve
        project = serve.Project("test-buyer")
        project.push_owner([], T)
        self.beat(T, 1)
        self.beat(T + 900, 1)
        with mock.patch.object(serve, "notify") as send:
            for offset, count in ((900, 1), (850, 0), (900, 0), (300, 2)):
                self.beat(T + offset, count)
                snap = dict(hosts=[], lanes=[], jobs=[], alerts=[])
                collect._ephemeral_alerts(dict(id=project.id), snap, {}, T + 901)
                project.push_owner(snap["alerts"], T + 901)
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["to"], ["buyer"])

    def test_registration_route_and_sync(self):
        import json
        from types import SimpleNamespace
        from threading import Event
        token = fixtures.make_token("buyer", "user", ("project", "read"))
        board = SimpleNamespace(projects={}, shutdown_ev=Event(), min_client_commit=None, ephemeral_urls=[], secure=False)

        def post(path, body):
            code, _, raw = fixtures.memory_request("/api/ephemeral/" + path, token, body=body, board=board)
            return code, json.loads(raw)

        body = dict(project="test-buyer", host_id="colab-label", instance_id="i-http", accel="L4", kind="ephemeral")
        self.assertEqual(post("register", dict(body, kind="colab"))[0], 410)
        self.assertEqual(post("register", body)[0], 200)
        code, data = post("colab", dict(active=1, rate=3))
        self.assertEqual((code, data["online_count"]), (200, 0))
        self.assertIsNone(ep._load_all_cached()[0]["cu_rate"])

    def test_new_provider_sequence_with_old_usage(self):
        fixtures.issue_test_provider("colab:buyer", "buyer", t=T)
        for seq, (offset, sampled, n) in enumerate(((0, 0, 1), (900, 900, 2), (901, 1, 0)), 1):
            body = dict(sample_id=f"sample-{seq}", observed_at=T + offset, sessions=[], reconciled=True,
                        sample_seq=seq, usage=dict(active=n, rate=3, updated=None), usage_sampled_at=T + sampled)
            grab.handle_provider_heartbeat("colab:buyer", body, provider_id="p1", t=T + offset)
        state = pool.get_provider_state("buyer")
        self.assertEqual((state["active"], state["active_at"], state["over_since"]), (2, T + 900, T))
        self.assertEqual(self.alerts(), [f"ephemeral_unmonitored:buyer:{int(T)}"])

    def test_live_session_gets_time_to_attach_before_push(self):
        from labmon import serve
        project = serve.Project("test-buyer")
        project.push_owner([], T)
        self.beat(T, 1)
        self.beat(T + 900, 1)
        snap = dict(hosts=[], lanes=[], jobs=[], alerts=[])
        collect._ephemeral_alerts(dict(id=project.id), snap, {}, T + 901)
        state, _ = serve.WT.read_wait_snapshot(project.id, project.out)
        with mock.patch.object(serve.WT, "read_wait_snapshot", return_value=(state, True)), mock.patch.object(serve, "notify") as send:
            project.push_owner(snap["alerts"], T + 901)
            send.assert_not_called()
            project.push_owner(snap["alerts"], T + 901 + serve.WT.WAIT_ALERT_GRACE_S)
            send.assert_called_once()

    def test_only_colab_push_gets_rate_with_same_gpu(self):
        for kind in ("generic", "colab"):
            ep.push(dict(project="test-buyer", host_id="tmp-" + kind, instance_id="i-" + kind,
                         kind=kind, accel="L4", jobs=[]), who="buyer", t=T)
        result = ep.save_colab("buyer", dict(active=1, rate=3), t=T + 1)
        self.assertEqual(result["online_count"], 1)
        rates = {r["host_id"]: r["cu_rate"] for r in ep._load_all_cached()}
        self.assertEqual(rates, {"tmp-generic": None, "tmp-colab": 3})

    def test_migration_uses_active_time_not_balance_time(self):
        from labmon.colab_pool import pools, ownership
        current = dict(active=2, active_at=T + 900, updated=T + 900, over_since=T, over_project="test-buyer")
        legacy = dict(updated=T + 901, active_at=T + 30, active=0, balance=80)
        saved = pools._merge_legacy_provider_state(current, legacy, had_existing_state=True)
        self.assertEqual(saved["balance"], 80)
        self.assertEqual({k: saved[k] for k in ownership.ACTIVE_FIELDS}, {k: current[k] for k in ownership.ACTIVE_FIELDS})
        newer = pools._merge_legacy_provider_state(saved, dict(legacy, active_at=T + 902), had_existing_state=True)
        self.assertEqual((newer["active"], newer["over_since"], newer["over_project"]), (0, None, None))

    def test_project_transfer_keeps_personal_binding(self):
        self.register(kind="colab")
        projects.set_owner("test-buyer", "member", "admin-test")
        self.assertEqual(ep.save_colab("member", dict(active=1, rate=5), t=T + 1)["online_count"], 0)
        self.assertEqual(ep.save_colab("buyer", dict(active=1, rate=3), t=T + 2)["online_count"], 1)
        rec, = ep._load_all_cached()
        self.assertEqual((rec["personal_pool"], rec["cu_rate"]), ("colab:buyer", 3))
        snap = dict(id="test-buyer", hosts=[dict(id="tmp-1", ephemeral=True)], lanes=[], jobs=[])
        ep._attach_colab_pool(snap["hosts"][0], rec)
        self.assertNotIn("personal_pool", pool.filter_project_snapshot_for_viewer(snap, "member")["hosts"][0])
