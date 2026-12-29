"""全局快照的登记身份、字段所有权、缓存隔离与提交恢复。"""
import os
from pathlib import Path
from unittest import mock

from labmon import config, expand, lease, overview, projects, queuectl, serve, snapshot_owner as owner, state, util, workerctl
from tests.fixtures import isolated, make_token, memory_request
from tests.sizes import SmallTest


class SnapshotTest(SmallTest):
    def setUp(self):
        self.root = isolated(self, lan=os.environ.get("LABMON_LAN", "off"))
        self.meta = state.state_dir() / "snapshot.owner.json"
        self.path = state.state_dir() / "snapshot.json"
        self.target = dict(host="h", home="/disk", project="p", root="/r", jobs="q.txt")
        self.queue = dict(project="p", root="/r", jobs="q.txt", per_host=1)
        self.row = dict(host="h", home="/disk", queues=[self.queue])
        state.save_json(self.path, dict(generated=1, regs=[self.row], projects=[dict(id="p")]))

    def test_caller_and_cache(self):
        reader = state.snapshot()
        caller = state.snapshot()
        queuectl.record_reg(caller, **dict(self.target, jobs="new.txt"))
        self.assertEqual(len(caller["regs"][0]["queues"]), 2)
        self.assertEqual(reader["regs"], [self.row])

    def test_fallback_limits_do_not_mutate_cache(self):
        old = state.snapshot()["regs"][0]
        rows = [dict(old, stale=True)]
        hosts = [dict(id="h", status=dict(queues=[dict(self.queue, per_host=None)]))]
        overview._queue_limits(rows, hosts, {"h": old})
        self.assertIsNone(rows[0]["queues"][0].get("per_host"))
        self.assertEqual(state.snapshot()["regs"], [self.row])

    def test_limit_follows_registration(self):
        queuectl.record_reg(None, **self.target, per_host=1)
        for value in (3, None):
            queuectl._record_limit(self.target, value)
            new = queuectl.merge_recent_regs([])[0]["queues"][0]
            self.assertEqual(new["per_host"], value)

    def test_old_project_does_not_consume_registration(self):
        queuectl.record_reg(None, **self.target)
        rows = [dict(self.row, queues=[dict(self.queue, project="old")])]
        queuectl.merge_recent_regs(rows)
        self.assertEqual(rows[0]["queues"][0]["project"], "p")
        self.assertTrue(queuectl.merge_recent_regs([]))

    def test_legacy_health(self):
        os.utime(self.path, (1234, 1234))
        self.assertEqual(serve.health()["last_collect"], 1234)
        queuectl._record_limit(self.target, 5)
        self.assertEqual(serve.health()["last_collect"], 1234)

    def begin(self):
        return owner.begin_collect(is_primary=lease.primary)

    def publish(self, snap, base=None):
        return owner.publish(snap, base or self.begin(), grace=overview.REG_GONE_S, clock=util.now,
                             reg_key=config.reg_key, is_primary=lease.primary)

    def test_legacy_public_shape_and_health(self):
        before = state.snapshot()
        with util.freeze_clock(2000) as clock:
            self.assertEqual(self.publish(before), before)
            clock.advance(30)
            queuectl._record_limit(self.target, None)
            self.assertEqual(serve.health()["last_collect"], 2000)
        self.assertEqual(state.snapshot().keys(), before.keys())
        self.assertEqual(state.snapshot()["generated"], 1)
        self.assertNotIn("snapshot_rev", state.snapshot())

    def test_fresh_only_and_ttl(self):
        with util.freeze_clock(1000) as clock:
            queuectl.record_reg(None, **self.target)
            for row in (dict(self.row, stale=True), dict(self.row, queues=None),
                        dict(self.row, queues=[dict(self.queue, project="other")])):
                self.publish(dict(state.snapshot(), regs=[row]))
                self.assertTrue(owner.recent_regs_view())
            clock.advance(90)
            self.assertTrue(queuectl.merge_recent_regs([]))
            clock.advance(1)
            self.assertFalse(queuectl.merge_recent_regs([]))
            self.publish(state.snapshot())
            self.assertFalse(owner.recent_regs_view())
            queuectl.record_reg(None, **self.target)
            self.publish(state.snapshot())
            self.assertFalse(owner.recent_regs_view())

    def test_home_project_and_generation(self):
        for mismatch in (dict(project="other"), dict(home="/different"), dict(shared="pool"),
                         dict(joint={"id": "other"}), dict(added_t=10)):
            queuectl._record_limit(dict(self.target, **mismatch), 5)
            self.assertEqual(state.snapshot()["regs"], [self.row])
        for home in ("/a", "/b"):
            queuectl.record_reg(None, **dict(self.target, host="domain", home=home), is_pool=True, pool_id="domain")
        target = dict(self.target, host="domain", home="/a/", shared="domain")
        queuectl._record_limit(target, 7)
        a, b = state.snapshot()["regs"][1:]
        self.assertEqual(a["queues"][0]["per_host"], 7)
        self.assertNotIn("per_host", b["queues"][0])
        queuectl.forget_reg("domain", "/r", "q.txt", home="/a", remember_removal=True, prune_snapshot=True)
        self.assertEqual(state.snapshot()["regs"][1]["queues"], [])
        self.assertEqual(state.snapshot()["regs"][2], b)

    def test_remove_and_readd(self):
        base = self.begin()
        old = state.snapshot()
        queuectl.record_reg(None, **self.target)
        queuectl.forget_reg("h", "/r", "q.txt", home="/disk", remember_removal=True, prune_snapshot=True)
        self.assertEqual(state.snapshot()["regs"][0]["queues"], [])
        self.assertFalse(owner.recent_regs_view())
        queuectl.record_reg(None, **dict(self.target, project="new"))
        self.assertFalse(queuectl.removed_regs([], 0, grace=0)[1])
        self.assertEqual(self.publish(old, base)["regs"][0]["queues"][0]["project"], "new")

    def test_batch_staged_until_commit(self):
        view = state.snapshot()
        entries = [queuectl.record_reg(None, **dict(self.target, jobs=jobs, host="domain"),
                                       is_pool=True, pool_id="domain", source="h", persist=False)
                   for jobs in ("q.txt", "next.txt")]
        self.assertFalse(self.meta.exists())
        before = state.snapshot()
        with mock.patch.object(os, "replace", wraps=os.replace) as replace:
            expand._sync_regs(view, entries)
        self.assertEqual(sum(Path(c.args[1]) == self.path for c in replace.call_args_list), 1)
        self.assertEqual(before["regs"], [self.row])
        self.assertEqual(view, state.snapshot())
        self.assertEqual(view["regs"][0]["queues"], [])
        self.assertEqual(len(view["regs"][1]["queues"]), 2)

    def test_alert_group(self):
        project = dict(id="p", title="保留", **{k: ["旧值"] for k in owner._ALERTS})
        state.save_json(self.path, dict(state.snapshot(), projects=[project]))
        base = self.begin()
        old = state.snapshot()
        owner.replace_project_alerts("p", serve._project_alert_summary([]), is_primary=lease.primary)
        expected = [dict(id="p", title="保留", alerts=0, alert_msgs=[])]
        self.assertEqual(state.snapshot()["projects"], expected)
        self.assertEqual(self.publish(old, base)["projects"], expected)
        self.assertEqual(old["projects"], [project])

    def test_missing_and_broken_files(self):
        self.path.unlink()
        queuectl.record_reg(None, **self.target)
        self.assertFalse(self.path.exists())
        self.assertTrue(owner.recent_regs_view())
        self.publish(dict(regs=[], projects=[], generated=1))
        good = self.path.read_bytes()
        self.path.unlink()
        with self.assertRaises(ValueError):
            queuectl.record_reg(None, **self.target)
        self.assertFalse(self.path.exists())
        self.meta.unlink()
        for raw in (b"{", b"[]", b"null", b'{"regs":1}'):
            state.write_atomic(self.path, raw)
            with self.assertRaises(ValueError):
                queuectl.record_reg(None, **self.target)
            self.assertEqual(self.path.read_bytes(), raw)
        state.write_atomic(self.path, good)
        for raw in (b"{", b"{}", b"null"):
            state.write_atomic(self.meta, raw)
            with self.assertRaises(ValueError):
                queuectl._record_limit(self.target, 8)
            self.assertEqual(self.path.read_bytes(), good)

    def test_failed_prepare_preserves_caller_and_recent(self):
        view = state.snapshot()
        self.begin()
        with mock.patch.object(state, "save_json", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                queuectl.record_reg(view, **dict(self.target, jobs="new.txt"))
        self.assertFalse(owner.recent_regs_view())
        self.assertEqual(view, state.snapshot())
        self.assertEqual(view["regs"], [self.row])

    def fail_replace(self):
        real = os.replace

        def replace(src, dest):
            if dest == self.path:
                raise PermissionError
            return real(src, dest)
        return mock.patch.object(os, "replace", replace)

    def test_recover_before_replace_and_failed_confirmation(self):
        queuectl.record_reg(None, **self.target)
        old = state.snapshot()
        with self.fail_replace(), self.assertRaises(PermissionError):
            self.publish(old)
        self.assertTrue(state.load_json(self.meta, {})["pending"])
        self.assertTrue(owner.recent_regs_view())
        self.assertEqual(state.snapshot(), old)
        self.begin()
        self.assertIsNone(state.load_json(self.meta, {})["pending"])
        self.assertTrue(owner.recent_regs_view())

    def test_recover_after_replace_with_removal(self):
        queuectl.record_reg(None, **self.target)
        with mock.patch.object(owner, "_finish", side_effect=OSError), self.assertRaises(OSError):
            queuectl.forget_reg("h", "/r", "q.txt", home="/disk", remember_removal=True, prune_snapshot=True)
        self.assertEqual(state.snapshot()["regs"][0]["queues"], [])
        base = self.begin()
        self.assertEqual(self.begin(), base)
        self.assertFalse(owner.recent_regs_view())
        self.assertTrue(queuectl.removed_regs([], 0, grace=0)[1])
        self.assertIsNone(state.load_json(self.meta, {})["pending"])

    def test_reject_unknown_signature(self):
        with self.fail_replace(), self.assertRaises(PermissionError):
            queuectl._record_limit(self.target, 4)
        state.save_json(self.path, {"generated": 55})
        pending = self.meta.read_bytes()
        with self.assertRaises(ValueError):
            queuectl.record_reg(None, **self.target)
        with self.assertRaises(ValueError):
            self.begin()
        self.assertEqual(self.meta.read_bytes(), pending)
        self.assertEqual(state.snapshot(), {"generated": 55})

    def test_external_snapshot_resets_baseline(self):
        snap = state.snapshot()
        self.publish(snap)
        queuectl.record_reg(None, **self.target)
        base = self.begin()
        external = dict(snap, generated=55, regs=[])
        state.save_json(self.path, external)
        os.utime(self.path, (1234, 1234))
        with self.assertRaises(owner.Superseded):
            self.publish(snap, base)
        self.assertEqual(state.snapshot(), external)
        new = self.begin()
        self.assertNotEqual(new.epoch, base.epoch)
        self.assertEqual((new.rev, new.full_rev), (0, 0))
        self.assertFalse(state.load_json_strict(self.meta, {})["changes"])
        self.assertFalse(owner.recent_regs_view())
        queuectl.record_reg(None, **dict(self.target, jobs="next.txt"))
        self.assertEqual(serve.health()["last_collect"], 1234)
        self.assertEqual(self.begin().epoch, new.epoch)
        self.assertEqual(state.snapshot()["generated"], 55)

    def test_collect_after_external_deletion_but_not_corruption(self):
        snap = self.publish(state.snapshot())
        base = self.begin()
        before = self.meta.read_bytes()
        for raw in (b"{", b'{"projects":1}'):
            state.write_atomic(self.path, raw)
            with self.assertRaises(ValueError):
                self.begin()
            self.assertEqual(self.meta.read_bytes(), before)
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.unlink()
        new = self.begin()
        self.assertNotEqual(new.epoch, base.epoch)
        self.assertIsNone(state.load_json_strict(self.meta, {})["last_full_at"])
        with self.assertRaises(owner.Superseded):
            self.publish(snap, base)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.publish(snap, new), snap)

    def test_new_queue_single_write(self):
        (self.root / "hosts.toml").write_text(
            f'[[hosts]]\nid="h"\nssh="demo@h.invalid"\nworker_home="{self.root}/worker"\ndata_root="{self.root}"\n',
            encoding="utf-8")
        projects.put_config("p", 'id = "p"\n')
        root = str(self.root / "project")
        for name, injected in (("first.txt", None), ("second.txt", mock.Mock(return_value={"rc": 0}))):
            with mock.patch.object(queuectl, "_run_remote", return_value={}), \
                    mock.patch.object(workerctl, "run_out", return_value=(0, "")), \
                    mock.patch.object(os, "replace", wraps=os.replace) as replace:
                view = state.snapshot()
                queuectl.new_queue(None, "p", "h", name, root=root, worker_fn=injected, snap=view)
            self.assertEqual(sum(Path(c.args[1]) == self.path for c in replace.call_args_list), 1)
            self.assertEqual(state.snapshot()["regs"], view["regs"])
            self.assertEqual(view["regs"][0]["queues"][-1]["jobs"], name)
            if injected:
                injected.assert_called_once()

    def test_state_roots_are_independent(self):
        queuectl.record_reg(None, **self.target)
        base = self.begin()
        isolated(self)
        self.assertFalse(state.snapshot())
        self.assertFalse(owner.recent_regs_view())
        self.assertNotEqual(base.epoch, self.begin().epoch)
        with self.assertRaises(owner.Superseded):
            self.publish(dict(generated=5, projects=[], regs=[]), base)
        self.assertFalse(state.overview_snapshot_path().exists())

    def test_joint_generation_does_not_confirm_or_take_old_limit(self):
        joint = dict(version=1, id="a" * 32, pools=["A", "B"])
        target = dict(self.target, host="domain")
        queuectl.record_reg(None, **target, joint=joint, is_pool=True, pool_id="domain", per_host=2)
        other = dict(joint, id="b" * 32)
        queuectl._record_limit(dict(target, shared="domain", joint=other), 9)
        candidate = state.snapshot()
        row = candidate["regs"][-1]
        candidate["regs"] = [dict(row, queues=[dict(row["queues"][0], joint=other)])]
        self.assertEqual(self.publish(candidate)["regs"][0]["queues"][0]["joint"], joint)
        self.assertEqual(next(iter(owner.recent_regs_view().values()))["queue"]["per_host"], 2)

    def test_repeated_registration_does_not_erase_concurrent_clear(self):
        base = self.begin()
        old = state.snapshot()
        queuectl._record_limit(self.target, None)
        queuectl.record_reg(None, **self.target)
        candidate = dict(old, regs=[dict(self.row, queues=[dict(self.queue, empty=False, sleeping=True)])])
        result = self.publish(candidate, base)
        q = result["regs"][0]["queues"][0]
        self.assertEqual((q["per_host"], q["empty"], q["sleeping"]), (None, False, True))
        self.assertTrue(owner.recent_regs_view())

    def test_removal_confirmation_waits_for_publication(self):
        with util.freeze_clock(1000):
            queuectl.forget_reg("h", "/r", "q.txt", home="/disk", remember_removal=True)
            candidate = dict(state.snapshot(), generated=1001, regs=[dict(self.row, queues=[])])
            with self.fail_replace(), self.assertRaises(PermissionError):
                self.publish(candidate)
            path = self.path.with_name("removed_regs.json")
            self.assertNotIn("confirmed", next(iter(state.load_json(path, {}).values())))
            self.publish(candidate)
            self.assertEqual(next(iter(state.load_json(path, {}).values()))["confirmed"], 1001)
            self.publish(dict(candidate, generated=1360))
            self.assertTrue(state.load_json(path, {}))
            self.publish(dict(candidate, generated=1361))
            self.assertFalse(state.load_json(path, {}))

    def test_corrupt_pending_not_replayed(self):
        self.begin()
        before = self.path.read_bytes()
        meta = state.load_json(self.meta, {})
        meta["pending"] = dict(target={"sig": meta["sig"]}, removed={})
        state.save_json(self.meta, meta)
        with self.assertRaises(ValueError):
            queuectl.record_reg(None, **self.target)
        self.assertEqual(state.load_json(self.meta, {}), meta)
        self.assertEqual(self.path.read_bytes(), before)

    def test_shared_move_keeps_standalone(self):
        for host in ("h", "own"):
            queuectl.record_reg(None, **dict(self.target, host=host), standalone=host == "own")
        queuectl.forget_reg("peer", "/r", "q.txt", home="/disk/", peer_only=True)
        self.assertEqual([e["host"] for e in owner.recent_regs_view().values()], ["own"])

    def test_older_generation_and_unobserved_limits(self):
        with util.freeze_clock(500):
            queuectl.record_reg(None, **self.target, per_host=3)
            row = dict(self.row, queues=[dict(self.queue, added_t=400)])
            snap = self.publish(dict(state.snapshot(), regs=[row]))
            self.assertEqual(snap["regs"][0]["queues"][0]["per_host"], 3)
            self.assertTrue(owner.recent_regs_view())
        q = dict(project="p", root="/r", jobs="q.txt")
        regs = [dict(self.row, queues=[q])]
        overview._queue_limits(regs, [], {})
        self.assertNotIn("per_host", regs[0]["queues"][0])
        overview._queue_limits(regs, [], {"h": self.row})
        self.assertEqual(regs[0]["queues"][0]["per_host"], 1)
        overview._queue_limits(regs, [dict(id="h", status=dict(queues=[dict(q, per_host=None)]))], {"h": self.row})
        self.assertIsNone(regs[0]["queues"][0]["per_host"])

    def test_replaced_registration_is_not_target_of_old_limit(self):
        base = self.begin()
        queuectl._record_limit(self.target, 2)
        other = dict(self.row, queues=[dict(self.queue, project="other", per_host=4)])
        snap = self.publish(dict(state.snapshot(), regs=[other]), base)
        self.assertEqual(snap["regs"], [other])

    def test_http_version_and_health_are_independent(self):
        token = make_token("member", "user", ("read", "project"))
        other = make_token("other", "user", ("read", "project"))
        projects.put_config("p", 'id = "p"\n', owner="member")
        state.save_json(self.path, dict(state.snapshot(), hosts=[], projects=[], disk={}))
        os.utime(self.path, (1234, 1234))
        code, headers, _ = memory_request("/overview.json", token)
        self.assertEqual(code, 200)
        tag = headers["ETag"]
        hidden = memory_request("/overview.json", other)[1]["ETag"]
        self.assertEqual(memory_request("/overview.json", token, etag=tag)[0], 304)
        queuectl._record_limit(self.target, 5)
        code, headers, raw = memory_request("/overview.json", token, etag=tag)
        self.assertEqual(code, 200)
        self.assertNotEqual(headers["ETag"], tag)
        self.assertEqual(memory_request("/overview.json", other, etag=hidden)[0], 304)
        self.assertNotIn(b"full_rev", raw)
        self.assertNotIn(b"last_full_at", raw)
        self.assertEqual(memory_request("/overview.json", None, etag=headers["ETag"])[0], 401)
        self.assertEqual(serve.health()["last_collect"], 1234)
