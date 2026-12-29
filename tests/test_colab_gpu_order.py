"""Colab 池允许档位、队列默认值与任务选卡。"""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from labmon import __main__ as cli
from labmon import agent, colabpool as CP, queuectl, store
from tests.fixtures import join_colab_pool
from tests.sizes import MediumTest, SmallTest
from tests.test_colab_host import T0, _ident, _sample, _seed_pool_env


class ColabGpuHintsTest(SmallTest):
    def test_tail_and_conflicts(self):
        parse = CP.queue._parse_and_validate_line
        h = parse('run|echo " # gpu=T4 vram=1" # gpu=l4,A100,L4,high_mem=1 vram=24G')["hints"]
        self.assertEqual((h["gpu"], h["vram"], h["high_mem"]), ("L4,A100", 24, True))
        for bad in ("gpu=", "gpu=L4,", "gpu=L4,,T4", "gpu=unknown", "gpu=L4,CPU",
                    "gpu=L4,BAD", "gpu=L4 gpu=T4", "gpu=CPU gpus=1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(CP.ColabPoolError, "第 2 行"):
                parse("a|echo ok # " + bad, lineno=2)

    def test_resource_syntax(self):
        parse = CP.queue._parse_and_validate_line
        for bad in ("vram=-20", "vram=bad", "vram=", "vram=1e2", "vram=24MB", "gpu=L4 ,A100", "gpu=L4 ,CPU", "gpu=L4, A100"):
            with self.subTest(bad=bad), self.assertRaisesRegex(CP.ColabPoolError, "第 3 行") as exc:
                parse("a|echo ok # " + bad, lineno=3)
            self.assertEqual(exc.exception.code, 400)
        for good in ("24", "24G", "24GiB", "0", "1.5GiB"):
            h = parse(f"a|echo 'vram=90' # vram={good}")["hints"]
            self.assertEqual(h["vram"], float(good.split("G")[0]))

    def test_explicit_vram_matches_worker(self):
        from labmon.worker import queue, sched
        for accel, total, maximum in (("T4", 15360, 14), ("L4", 23034, 21), ("A100", 40536, 38)):
            card = dict(accel=accel, high_mem=False)
            gpu = dict(i=0, total=total)
            for vram in (maximum, maximum + 0.1, 20, 24, 40):
                with self.subTest(accel=accel, vram=vram):
                    line = f"a|echo 'vram=90' # gpu={accel} vram={vram}GiB"
                    hints = CP.queue._parse_and_validate_line(line)["hints"]
                    choices, _ = CP.model.job_targets(hints, [card])
                    req = dict(queue.job_of(*queue.parse_jobs(line)[0]), project="demo", allowed=None)
                    req.update(sched.estimate([], req))
                    need = sched.card_need(req, gpu)
                    self.assertEqual(need, (vram + 1) * 1024)
                    reason = sched.nofit(req, dict(cards=[gpu], room=None, cpu_room=None, brief=True))
                    self.assertEqual(bool(choices), vram <= maximum)
                    if choices:
                        self.assertLessEqual(need, total)
                        self.assertIsNone(reason)
                    if need > total:
                        self.assertTrue(reason)
                        self.assertFalse(choices)

    def test_tpu_excluded_from_gpu_jobs(self):
        gpu = dict(accel="L4", high_mem=False)
        for name in ("v5e1", "V6E1", "v2-8"):
            card = dict(accel=name, high_mem=False)
            with self.assertRaisesRegex(CP.ColabPoolError, "TPU") as exc:
                CP.queue._parse_and_validate_line(f"a|true # gpu=L4,{name}")
            self.assertEqual(exc.exception.code, 400)
            for hints in ({}, {"vram": 1}, {"ngpu": 1, "high_mem": True}):
                self.assertEqual(CP.model.job_targets(hints, [card, gpu])[0], [gpu])
                self.assertFalse(CP._job_matches_card({"hints": hints}, card))
            self.assertEqual(CP.model.job_targets({"high_mem": True}, [card, gpu])[0], [gpu])
            self.assertFalse(CP.model.job_targets({"gpu": name}, [card])[0])

    def test_hot_card(self):
        job = CP.queue._parse_and_validate_line("a|echo ok # gpu=l4,A100,T4 vram=20 high_mem=1")
        for accel, high, expected in (("L4", False, True), ("A100", True, True), ("T4", True, False),
                                      ("A100", False, False), ("H100", True, False), ("CPU", False, False)):
            card = dict(accel=accel, high_mem=high)
            self.assertEqual(CP._job_matches_card(job, card), expected)
            self.assertFalse(CP._job_matches_card(job, dict(card, born_at=T0), T0 + 86400))
        self.assertTrue(CP._job_matches_card(CP.queue._parse_and_validate_line("a|echo ok # gpu=L4"), {"accel": "L4"}))

    def test_cli_body_and_normal_hosts(self):
        with patch.object(cli, "_call", return_value={"ok": True, "out": ""}) as request, redirect_stdout(io.StringIO()):
            cli.cmd_queue(["new", "colab:alice", "jobs.txt", "--project", "proj-a", "--gpu", "L4,A100"])
        self.assertEqual(request.call_args.args[2]["gpu"], "L4,A100")
        with self.assertRaisesRegex(queuectl.QueueError, "Colab"):
            queuectl.new_queue(None, "proj-a", "host", "jobs.txt", gpu="L4")


class ColabGpuOrderTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, _ = _seed_pool_env(self)

    def add(self, *lines, gpu=None):
        queuectl.new_queue(self.owner, "proj-a", self.pid, "jobs.txt", gpu=gpu)
        return CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", list(lines), t=T0)

    def tick(self, delta=0):
        return CP.colab_grab_tick(self.pid, t=T0 + delta)["pools"][self.pid]["dispatched"]

    def tasks(self):
        return CP.get_provider_state("alice")["grab"]["tasks"]

    def test_default_override_and_move(self):
        self.add("a|echo ok", "b|echo ok # gpu=T4", "c|echo ok # gpus=0", gpu="l4,A100,L4")
        store.close_all()
        q = CP.queue_ls(self.owner, "proj-a", pool_id=self.pid)[0]
        self.assertEqual(q["gpu"], "L4,A100")
        self.assertEqual([r["gpu"] for r in q["rows"]], ["L4,A100", "T4", "CPU"])
        self.assertEqual(q["rows"][0]["line"], "a|echo ok")
        CP.queue_new(self.owner, "proj-a", self.pid, "dest.txt", gpu="A100")
        CP.queue_move(self.owner, "proj-a", self.pid, "jobs.txt", self.pid, "dest.txt", ["a", "b"])
        rows = CP.queue_ls(self.owner, "proj-a", pool_id=self.pid, jobs="dest.txt")[0]["rows"]
        self.assertEqual([r["gpu"] for r in rows], ["A100", "T4"])
        self.assertEqual(self.tick()[0]["accel"], "A100")

    def test_intersection_and_412(self):
        self.add("a|echo ok # gpu=H100,L4,A100,T4 vram=20", gpu="T4")
        first = self.tick()[0]
        self.assertEqual(first["accel"], "L4")
        self.assertEqual([t["accel"] for t in self.tasks()[0]["targets"]], ["L4", "A100"])
        reply = CP.handle_grab_new_result(self.pid, first["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        self.assertEqual(reply["next_tier"], 2)
        self.assertEqual(self.tick(2)[0]["accel"], "A100")

    def test_single_slot_can_replace_intent_after_target_change(self):
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner, t=T0)
        self.add("a|echo ok # gpu=A100", "b|echo ok # gpu=T4")
        first, = self.tick()
        CP.handle_grab_new_result(self.pid, first["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner, t=T0 + 2)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 2), T0 + 2)
        self.assertEqual(self.tick(2)[0]["accel"], "T4")
        self.assertCountEqual([t["status"] for t in self.tasks()], ["cancelled", "submitting"])

    def test_vram_and_refresh(self):
        self.add("a|echo ok # vram=20G")
        first = self.tick()[0]
        self.assertEqual(first["accel"], "A100")
        self.assertEqual([t["accel"] for t in self.tasks()[0]["targets"]], ["A100", "L4"])
        CP.handle_grab_new_result(self.pid, first["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner, t=T0 + 2)
        self.assertEqual(self.tasks()[0]["targets"], [])
        self.assertFalse(self.tick(3))
        CP.update_colab_grab_settings(self.pid, {"targets": ["T4", "L4"]}, who=self.owner, t=T0 + 4)
        self.assertEqual(self.tick(5)[0]["accel"], "L4")

    def test_block_reason_and_cpu(self):
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner)
        res = self.add("a|echo ok", "b|echo ok # gpu=T4 vram=20", gpu="A100")
        self.assertIn("未开启 A100", res["out"])
        self.assertIn("20", res["out"])
        self.assertFalse(self.tick())
        self.assertFalse(self.tasks())
        pool = CP.list_pools_for_user(self.owner, include_ledger=True)
        CP.attach_pool_waiting(pool, self.owner)
        rows = pool[0]["waiting"]
        self.assertTrue(all(j["eta_state"] == "blocked" and j["target_block_reason"] == j["why"] for j in rows))
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["c|echo ok # gpu=CPU"], t=T0 + 1)
        self.assertEqual(self.tick(2)[0]["accel"], "CPU")

    def test_recheck_before_provider_poll(self):
        self.add("a|echo ok # gpu=A100")
        op = self.tick()[0]
        self.assertEqual(op["accel"], "A100")
        for stale in ("H100", "T4"):
            cmd = {"op": "new", "op_id": op["op_id"], "payload": {"accel": stale, "high_mem": False}}
            self.assertIsNone(CP.materialize_provider_command(self.pid, cmd, t=T0 + 1))
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner, t=T0 + 1)
        cmds = agent.provider_poll(self.pid, timeout=0, t=T0 + 2)["commands"]
        self.assertFalse([c for c in cmds if c["op"] == "new"])
        self.assertEqual(self.tasks()[0]["status"], "waiting")
        self.assertEqual(self.tasks()[0]["targets"], [])

    def test_delivered_412_replans_after_policy_change(self):
        self.add("a|echo ok # gpu=L4,T4,A100")
        op = self.tick()[0]
        cmd = agent.provider_poll(self.pid, timeout=0, t=T0 + 1)["commands"][0]
        self.assertEqual(cmd["payload"]["accel"], "L4")
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner, t=T0 + 2)
        self.assertEqual(self.tasks()[0]["status"], "submitting")
        reply = CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": False, "http_code": 412}, t=T0 + 3)
        self.assertEqual(reply["next_tier"], 1)
        self.assertEqual(self.tasks()[0]["targets"], [{"accel": "T4", "high_mem": False}])
        self.assertEqual(self.tick(4)[0]["accel"], "T4")

    def test_moving_waiting_intent_changes_default(self):
        self.add("a|echo ok", gpu="L4")
        op = self.tick()[0]
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        CP.queue_new(self.owner, "proj-a", self.pid, "dest.txt", gpu="T4,A100")
        CP.queue_move(self.owner, "proj-a", self.pid, "jobs.txt", self.pid, "dest.txt", ["a"], t=T0 + 2)
        self.assertEqual([t["accel"] for t in self.tasks()[0]["targets"]], ["T4", "A100"])
        self.assertEqual(self.tick(32)[0]["accel"], "T4")

    def test_queue_new_api_and_legacy_pool_order(self):
        from labmon import serve
        from unittest.mock import Mock
        handler = Mock()
        handler._json.side_effect = lambda status, result: result
        body = dict(host=self.pid, jobs="jobs.txt", project="proj-a", gpu="a100,L4,A100")
        with patch.object(serve, "snapshot", return_value={}):
            new = serve.Handler._api_queue_new(handler, "new", body, self.owner)
        self.assertEqual(new["gpu"], "A100,L4")
        CP.update_colab_grab_settings(self.pid, {"targets": None}, who=self.owner)
        CP.update_pool_config(self.pid, {"gpu_order": ["t4", "l4"]}, who=self.owner)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["a|echo ok"], t=T0)
        self.assertEqual(self.tick()[0]["accel"], "L4")
        for bad in (["T4"], "G5", "T4,CPU"):
            with self.assertRaises(CP.ColabPoolError):
                CP.queue_new(self.owner, "proj-a", self.pid, "bad.txt", gpu=bad)

    def test_ngpu_zero_overrides_queue(self):
        self.add("cpu|echo ok # ngpu=0", gpu="L4")
        self.assertEqual(self.tick()[0]["accel"], "CPU")

    def test_member_cannot_see_other_job_preferences(self):
        member = _ident("bob")
        join_colab_pool(self.pid, member.name, who=self.owner)
        self.add("a|echo ok # gpu=L4,A100")
        self.tick()
        CP.update_pool_config(self.pid, {"targets": ["T4", "L4", "A100"]}, who=self.owner, t=T0)
        pool = CP.get_pool_host_view(self.pid, who=member, t=T0 + 1)
        task = pool["grab"]["tasks"][0]
        for key in ("job_id", "attempt_id", "project", "jobs_name", "job_name", "last_err", "last_note", "reason", "target_block_reason"):
            self.assertNotIn(key, task)
        self.assertEqual([x["accel"] for x in task["targets"]], ["L4", "A100"])
        self.assertNotIn("token", pool["provider"])
        self.assertNotIn("colab_cli", pool["provider"])
        overview = CP.overview_pools_for_user(member)
        ov_pool = next(p for p in overview if p["pool_id"] == self.pid)
        self.assertEqual([x["accel"] for x in ov_pool["grab_progress"]["tasks"][0]["targets"]], ["L4", "A100"])
        self.assertIsNone(ov_pool["grab_progress"]["tasks"][0]["project"])
        self.assertIsNone(ov_pool["grab_progress"]["tasks"][0]["job_name"])
        pools = CP.list_pools_for_user(member, include_ledger=True)
        CP.attach_pool_waiting(pools, member)
        row = next(p for p in pools if p["pool_id"] == self.pid)["waiting"][0]
        self.assertIsNone(row["project"])
        self.assertIsNone(row["name"])
        self.assertEqual([x["accel"] for x in row["targets"]], ["L4", "A100"])
        self.assertEqual(row["accel"], "L4,A100")

    def test_joined_admin_sees_pool_jobs_without_owner_internals(self):
        outsider = _ident("outsider", role="admin")
        with self.assertRaises(CP.ColabPoolError) as exc:
            CP.get_pool_host_view(self.pid, who=outsider, t=T0 + 1)
        self.assertEqual(exc.exception.code, 403)
        admin = _ident("boss", role="admin")
        join_colab_pool(self.pid, admin.name, who=self.owner)
        self.add("alpha|echo ok # gpu=L4,A100")
        self.tick()
        CP.update_pool_config(self.pid, {"targets": ["T4", "L4", "A100"]}, who=self.owner, t=T0)
        with store.colab_write_tx("注入供给端内部字段") as conn:
            raw = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0]
            ps = json.loads(raw)
            ps["grab"]["tasks"][0]["last_note"] = "正在试抢 L4"
            ps["grab"]["warm_cards"]["sess-a"] = {
                "host_id": "ep-a", "instance_id": "i-a", "session_name": "sess-a",
                "accel": "L4", "state": "busy", "submitted_by": self.owner.name,
                "project": "proj-a", "jobs_name": "jobs.txt", "job_name": "alpha",
                "origin_op_id": "op-secret", "guard_state": "ok",
            }
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))
        pool = CP.get_pool_host_view(self.pid, who=admin, t=T0 + 1)
        task = pool["grab"]["tasks"][0]
        self.assertEqual((task["project"], task["job_name"], task["last_note"]), ("proj-a", "alpha", "正在试抢 L4"))
        self.assertEqual([x["accel"] for x in task["targets"]], ["L4", "A100"])
        self.assertNotIn("token", pool["provider"])
        self.assertNotIn("colab_cli", pool["provider"])
        self.assertNotIn("sessions", pool["provider"])
        card = pool["warm_cards"][0]
        self.assertEqual((card["project"], card["job_name"]), ("proj-a", "alpha"))
        self.assertNotIn("origin_op_id", card)
        self.assertNotIn("guard_state", card)
        ov_pool = next(p for p in CP.overview_pools_for_user(admin) if p["pool_id"] == self.pid)
        ov_task = ov_pool["grab_progress"]["tasks"][0]
        self.assertEqual((ov_task["project"], ov_task["job_name"], ov_task["last_note"]), ("proj-a", "alpha", "正在试抢 L4"))
        ov_card = ov_pool["warm_cards"][0]
        self.assertEqual((ov_card["project"], ov_card["job_name"]), ("proj-a", "alpha"))
        self.assertNotIn("origin_op_id", ov_card)
        self.assertNotIn("guard_state", ov_card)
        row = ov_pool["waiting"][0]
        self.assertEqual((row["project"], row["name"], row["accel"]), ("proj-a", "alpha", "L4,A100"))
        self.assertEqual([x["accel"] for x in row["targets"]], ["L4", "A100"])

    def test_pools_json(self):
        pools = CP.list_pools_for_user(self.owner, include_ledger=True)
        out = io.StringIO()
        with patch.object(cli, "_call", return_value={"pools": pools}), redirect_stdout(out):
            cli._cmd_colab_pools(as_json=True, show_all=True)
        payload = json.loads(out.getvalue())
        p = payload["pools"][0]
        self.assertEqual([t["accel"] for t in p["effective_targets"]], ["A100", "L4", "T4"])
        self.assertNotIn("accel_specs", p)
        l4 = payload["accel_specs"]["L4"]
        self.assertEqual(l4["vram_gb"], 24)
        self.assertGreater(l4["cu_rate_ref"], 0)

    def test_poll_shrink_between_selection_and_claim(self):
        self.add("a|echo ok # gpu=A100,L4")
        op = self.tick()[0]
        materialize = CP.materialize_provider_command
        seen = []

        def shrink(pid, cmd, **kw):
            seen.append(agent.provider_op_was_delivered(pid, op["op_id"]))
            self.assertEqual(agent._provider_chan(pid).max_delivered_gen, 0)
            CP.update_pool_config(pid, {"targets": ["L4"]}, who=self.owner, t=T0 + 1)
            return materialize(pid, cmd, **kw)

        with patch.object(CP, "materialize_provider_command", side_effect=shrink):
            self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=T0 + 1)["commands"])
        self.assertEqual(seen, [False])
        self.assertEqual(self.tasks()[0]["status"], "waiting")
        self.assertEqual(self.tick(2)[0]["accel"], "L4")

    def shrink_after_poll(self):
        self.add("a|echo ok # gpu=A100,L4")
        op = self.tick()[0]
        cmd = agent.provider_poll(self.pid, timeout=0, t=T0 + 1)["commands"][0]
        self.assertEqual(cmd["op_id"], op["op_id"])
        CP.update_pool_config(self.pid, {"targets": ["L4"]}, who=self.owner, t=T0 + 2)
        return op

    def assert_unbound(self, op, expected):
        card = CP.get_provider_state("alice")["grab"]["warm_cards"][op["session_name"]]
        self.assertEqual(card["state"], expected)
        self.assertEqual(bool(card.get("stop_op_id")), expected == "releasing")
        self.assertNotIn("pending_job", card)
        with store.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT status FROM colab_jobs").fetchone()[0], "queued")
            self.assertEqual(conn.execute("SELECT count(*) FROM colab_attempts").fetchone()[0], 0)

    def test_late_success(self):
        op = self.shrink_after_poll()
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": True}, t=T0 + 3)
        self.assert_unbound(op, "warm_idle")

    def reconcile(self, op, sessions):
        rec = CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": False, "error_kind": "lost"}, t=T0 + 3)
        CP.handle_provider_ack(self.pid, {
            "op": "sessions", "op_id": rec["reconcile_op_id"], "ok": True, "sessions": sessions,
            "boot_id": "boot", "sample_seq": 2, "sample_id": "sample", "observed_at": T0 + 4,
        }, provider_id="p1", t=T0 + 4)

    def test_late_reconciled_success(self):
        op = self.shrink_after_poll()
        self.reconcile(op, [dict(name=op["session_name"], origin_op_id=op["op_id"], endpoint="ep-late",
                                 accel="A100", high_mem=True)])
        self.assert_unbound(op, "warm_idle")

    def test_late_reconcile_without_endpoint_requires_manual_check(self):
        op = self.shrink_after_poll()
        self.reconcile(op, [dict(name=op["session_name"], origin_op_id=op["op_id"], accel="A100", high_mem=True)])
        grab = CP.get_provider_state("alice")["grab"]
        self.assertNotIn(op["session_name"], grab["warm_cards"])
        task = grab["tasks"][0]
        self.assertEqual((task["status"], task["last_reason"]), ("needs_reconcile", "identity_conflict"))

    def test_reconcile_reparses_inflight_hints(self):
        op = self.shrink_after_poll()
        with store.colab_write_tx("模拟升级跳过的在途任务") as db:
            db.execute("UPDATE colab_jobs SET gpu_n=2,hints_json=?", (json.dumps({"ngpu": 2}),))
        self.reconcile(op, [])
        self.assertEqual(self.tasks()[0]["targets"], [dict(accel="L4", high_mem=False)])
        with store.colab_read_conn() as db:
            n, raw = db.execute("SELECT gpu_n,hints_json FROM colab_jobs").fetchone()
        self.assertEqual((n, json.loads(raw)["gpu"]), (1, "A100,L4"))

    def test_reconcile_absent_refreshes_targets_and_try_now(self):
        op = self.shrink_after_poll()
        self.reconcile(op, [])
        task = self.tasks()[0]
        self.assertEqual(task["status"], "waiting")
        self.assertEqual(task["targets"], [dict(accel="L4", high_mem=False)])
        res = CP.control_colab_grab_task(self.pid, "try_now", task["id"], who=self.owner, t=T0 + 5)
        self.assertEqual(res["dispatched"][0]["accel"], "L4")

    def test_launch_rechecks_pool(self):
        self.add("a|echo ok # gpu=A100,L4")
        op = self.tick()[0]
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": True}, t=T0 + 1)
        CP.update_pool_config(self.pid, {"targets": ["L4"]}, who=self.owner, t=T0 + 2)
        with patch("labmon.colab_pool.provider.log_events") as events:
            cmds = agent.provider_poll(self.pid, timeout=0, t=T0 + 3)["commands"]
        self.assertFalse([c for c in cmds if c["op"] == "launch_worker"])
        self.assert_unbound(op, "reconcile_hold")
        self.assertTrue(any("档位" in row["msg"] for call in events.call_args_list for row in call.args[0]))

    def test_disabled_hot_card_and_idle_release(self):
        from tests.test_colab_warm_reuse import _register_online_pool_card
        jid = self.add("a|echo ok # gpu=L4,A100")["job_ids"]["a"]
        _register_online_pool_card("colab-pool-demo", "inst-demo", now=T0)
        CP.update_pool_config(self.pid, {"targets": ["L4"], "idle_release_s": 0}, who=self.owner, t=T0)
        with self.assertRaises(CP.ColabPoolError):
            CP.dispatch_pool_lease_start(self.pid, "colab-pool-demo", jid, t=T0 + 1, dispatch_fn=lambda *_: self.fail())
        self.tick(2)
        # 首份平台列表没有该卡，先等新鲜心跳复核身份。
        self.assert_unbound({"session_name": "colab-pool-demo"}, "warm_idle")
        live = dict(name="colab-pool-demo", endpoint="ep-demo", accel="A100", high_mem=True)
        agent.provider_record_heartbeat(self.pid, dict(_sample(T0+3), reconciled=True, sessions=[live]), provider_id="p1", t=T0+3)
        self.tick(4)
        self.assert_unbound({"session_name": "colab-pool-demo"}, "releasing")

    def test_hot_high_mem_not_enabled(self):
        from tests.test_colab_warm_reuse import _register_online_pool_card
        self.add("a|echo ok # gpu=A100 high_mem=1")
        _register_online_pool_card("colab-pool-demo", "inst-demo", now=T0)
        CP.update_pool_config(self.pid, {"targets": ["A100"]}, who=self.owner, t=T0)
        self.assertFalse(self.tick())
        card = CP.get_provider_state("alice")["grab"]["warm_cards"]["colab-pool-demo"]
        self.assertEqual(card["state"], "warm_idle")

    def test_tpu_queue_default_rejected(self):
        with self.assertRaisesRegex(CP.ColabPoolError, "TPU") as exc:
            CP.queue_new(self.owner, "proj-a", self.pid, "jobs.txt", gpu="v5e1")
        self.assertEqual(exc.exception.code, 400)

    def test_execution_copy_ignores_quoted_arguments(self):
        from labmon.colab_pool import leases
        from labmon.worker import queue
        for gpu in (None, "L4", "CPU"):
            item = CP.queue._parse_and_validate_line("a|echo 'gpus=2 vram=90'")
            CP.model._apply_queue_gpu(item, gpu, 1)
            line = leases._execution_copy(item)["line"]
            job = queue.job_of(*queue.parse_jobs(line)[0])
            for h in (item["hints"], job):
                self.assertEqual((h["ngpu"], h["vram"]), (0 if gpu == "CPU" else 1, 0))

    def test_cpu_execution_copy(self):
        from labmon.worker import queue
        line = "a|echo 'gpus=2 vram=90'"
        self.add(line, gpu="CPU")
        op = self.tick()[0]
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": True}, t=T0 + 1)
        cmds = agent.provider_poll(self.pid, timeout=0, t=T0 + 2)["commands"]
        payload = next(c["payload"] for c in cmds if c["op"] == "launch_worker")
        from labmon.colab_pool import drive_plan
        drive_plan.materialize(payload, "src")
        job = queue.job_of(*queue.parse_jobs(payload["line"])[0])
        self.assertTrue(payload["is_cpu_only"])
        self.assertEqual((job["ngpu"], job["vram"]), (0, 0))
        self.assertEqual(CP.queue_ls(self.owner, "proj-a", pool_id=self.pid)[0]["rows"][0]["line"], line)
        for key in ("gpus", "ngpu"):
            with self.assertRaisesRegex(CP.ColabPoolError, "第 1 行"):
                CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", [f"b|echo ok # {key}=1"])

    def test_move_block_and_wake(self):
        self.add("a|echo ok", "b|echo ok # gpu=T4")
        CP.queue_new(self.owner, "proj-a", self.pid, "dest.txt", gpu="H100")
        with patch.object(CP.queue.FG, "notify_grab_wake") as wake:
            res = CP.queue_move(self.owner, "proj-a", self.pid, "jobs.txt", self.pid, "dest.txt", ["a", "b"])
        wake.assert_called_once()
        self.assertEqual(list(res["target_blocks"]), ["a"])
        self.assertIn("未开启 H100", res["out"])

    def test_retry_reparses_original_line(self):
        self.add("a|echo 'gpus=2' # gpu=L4,A100 vram=20", "b|echo ok", gpu="CPU")
        with store.colab_write_tx("合成旧失败任务") as db:
            db.execute("UPDATE colab_jobs SET status='failed', gpu_n=2, hints_json='{}'")
        CP.queue_retry(self.owner, "proj-a", self.pid, "jobs.txt", all_failed=True, t=T0 + 1)
        with store.colab_read_conn() as db:
            rows = db.execute("SELECT gpu_n,hints_json FROM colab_jobs ORDER BY job_id").fetchall()
        self.assertEqual([(n, json.loads(h)["gpu"]) for n, h in rows], [(1, "L4,A100"), (0, "CPU")])
        self.assertEqual(self.tick(2)[0]["accel"], "L4")

    def test_hot_cpu_default_and_worker(self):
        from labmon.worker import queue
        from tests.test_colab_warm_reuse import _register_online_pool_card
        _register_online_pool_card("colab-pool-demo", "inst-demo", accel="CPU", high_mem=False, now=T0)
        jid = self.add("a|echo 'gpus=2'", gpu="CPU")["job_ids"]["a"]
        sent = []

        def dispatch(hid, op, payload):
            sent.append(queue.job_of(*queue.parse_jobs(payload["line"])[0]))
            return dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy"))

        CP.dispatch_pool_lease_start(self.pid, "colab-pool-demo", jid, t=T0 + 1, dispatch_fn=dispatch)
        self.assertEqual(sent[0]["ngpu"], 0)

    def test_reconcile_absent_now_blocked(self):
        op = self.shrink_after_poll()
        CP.update_pool_config(self.pid, {"targets": ["T4"]}, who=self.owner, t=T0 + 2)
        self.reconcile(op, [])
        task = self.tasks()[0]
        self.assertEqual(task["targets"], [])
        self.assertIn("未开启", task["target_block_reason"])
        with self.assertRaisesRegex(CP.ColabPoolError, "未开启"):
            CP.control_colab_grab_task(self.pid, "try_now", task["id"], who=self.owner, t=T0 + 5)

    def test_try_now_rechecks_stale_waiting_targets(self):
        op = self.shrink_after_poll()
        self.reconcile(op, [])
        task = self.tasks()[0]
        with store.colab_write_tx("模拟等待期间池档位已变化") as db:
            ps = json.loads(CP.model._provider_row(db, self.pid)[0])
            ps["grab"]["targets"] = [{"accel": "T4", "high_mem": False}]
            CP.model._write_provider_state_in_tx(db, self.pid, ps)
        with self.assertRaisesRegex(CP.ColabPoolError, "未开启"):
            CP.control_colab_grab_task(self.pid, "try_now", task["id"], who=self.owner, t=T0 + 5)
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=T0 + 6)["commands"])

    def test_vram_24_cannot_fall_back_to_l4(self):
        res = self.add("a|echo ok # gpu=L4,A100 vram=24G", "b|echo ok # gpu=L4 vram=24")
        self.assertEqual(list(res["target_blocks"]), ["b"])
        op = self.tick()[0]
        self.assertEqual(op["accel"], "A100")
        self.assertEqual([c["accel"] for c in self.tasks()[0]["targets"]], ["A100"])
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": False, "http_code": 412}, t=T0 + 1)
        self.assertFalse(self.tick(2))

    def test_poll_denied_without_config_refresh(self):
        self.add("a|echo ok # gpu=A100,L4")
        op = self.tick()[0]
        with store.colab_write_tx("模拟预选后档位已变更") as db:
            ps = json.loads(CP.model._provider_row(db, self.pid)[0])
            ps["grab"]["targets"] = [{"accel": "L4", "high_mem": False}]
            CP.model._write_provider_state_in_tx(db, self.pid, ps)
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=T0 + 1)["commands"])
        self.assertFalse(agent.provider_op_was_delivered(self.pid, op["op_id"]))
        self.assertEqual(self.tasks()[0]["status"], "waiting")
        self.assertEqual(self.tick(2)[0]["accel"], "L4")

    def test_disabled_after_online_reservation(self):
        from labmon.colab_pool import leases
        from tests.test_colab_warm_reuse import _register_online_pool_card
        jid = self.add("a|echo ok # gpu=A100,L4")["job_ids"]["a"]
        _register_online_pool_card("colab-pool-demo", "inst-demo", now=T0)
        verify = leases._verify_start_dispatch_preconditions

        def shrink(*args):
            CP.update_pool_config(self.pid, {"targets": ["L4"]}, who=self.owner, t=T0 + 1)
            return verify(*args)

        with patch.object(leases, "_verify_start_dispatch_preconditions", side_effect=shrink):
            with self.assertRaisesRegex(CP.ColabPoolError, "档位已变更"):
                CP.dispatch_pool_lease_start(self.pid, "colab-pool-demo", jid, t=T0 + 1, dispatch_fn=lambda *_: self.fail())
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs").fetchone()[0], "queued")
            self.assertEqual(db.execute("SELECT end_ts-start_ts FROM colab_attempts").fetchone()[0], 0)

    def test_cli_add_json_reports_only_blocks(self):
        reply = self.add("a|echo ok # gpu=H100", "b|echo ok # gpu=L4")
        out = io.StringIO()
        with patch.object(cli, "_call", return_value=reply), redirect_stdout(out):
            cli.cmd_queue(["add", "--json", self.pid, "jobs.txt", "--project", "proj-a",
                           "--line", "a|echo ok # gpu=H100", "--line", "b|echo ok # gpu=L4"])
        self.assertEqual(list(json.loads(out.getvalue())["target_blocks"]), ["a"])
