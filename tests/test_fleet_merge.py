"""Issue #1508 回归测试：同物理节点多台单卡一键极速合并为多卡机（预览拦截、并发双停、0 休眠直发、单卡保底与安全红线）。"""
from __future__ import annotations

import copy
import json
import threading
from functools import partial
from unittest.mock import Mock, patch

from labmon import config as C
from labmon import fleet as F
from labmon import fleetboot as FB
from labmon import fleetgrab as FG
from labmon import fleetops as FO
from labmon import i18n
from labmon import lease as LS
from labmon import platform as P
from labmon import records as REC
from labmon import serve as S
from labmon import util as UT
from labmon.state import load_json, save_json
from tests.fixtures import NO_HOSTS, add_account, isolated, memory_request
from tests.sizes import MediumTest, SmallTest


def _poll_fast(fn, what: str, wait_s: float, poll: float):
    for _ in range(10):
        v = fn()
        if v:
            return v
    raise P.PlatformError(f"等了 {wait_s / 60:.0f} 分钟还没{what}")


def _make_clone(name: str, port: int, spec: str = "sp-node1", gpus: int = 1) -> dict:
    return {
        "taskName": name,
        "poolId": "p1",
        "machineAmount": 1,
        "envMap": {},
        "cloneTaskRoleVOList": [{
            "specificationId": spec,
            "allocatedQuantity": gpus,
            "imageName": "reg.example.invalid/team/img:v1",
            "runCmd": "sleep infinity",
            "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": str(port)}],
        }],
    }


def _seed_merge_env(now: float, *, spec2: str = "sp-node1", pool2: str = "pool-a",
                    s2_state: str = "keepalive", spec_max: int = 4, public_max: int | None = 2) -> tuple[dict, int, int]:
    p1, p2 = P.PORTS[0] + 1, P.PORTS[0] + 2
    s1 = {"id": f"10-{p1}", "holder": "ALICE", "job": "ALICE", "ssh": "root@192.0.2.10", "port": p1, "pool": "pool-a"}
    s2 = {"id": f"10-{p2}", "holder": "BOB", "job": "BOB", "ssh": "root@192.0.2.10", "port": p2, "pool": pool2}
    cfg = {
        "platform": "https://example.invalid",
        "platform_user": "demo",
        "lease_days": 7,
        "private_pools": [],
        "public_max": public_max,
        "keepalive_cmd": "bash /x/ka.sh",
        "servers": [s1, s2],
    }
    boots = {
        s1["id"]: {"holder": "ALICE", "job": "ALICE", "job_id": "j-1", "pool": "pool-a", "ip": "10.0.0.10",
                   "gpu": 1, "clone": _make_clone("ALICE", p1, "sp-node1", 1), "t": round(now)},
        s2["id"]: {"holder": "BOB", "job": "BOB", "job_id": "j-2", "pool": pool2, "ip": "10.0.0.10",
                   "gpu": 1, "clone": _make_clone("BOB", p2, spec2, 1) if spec2 else {}, "t": round(now)},
    }
    if not spec2:
        boots[s2["id"]].pop("clone", None)
    save_json(F.state_file("boot.json"), boots)
    save_json(F.state_file("pools.json"), {
        "t": round(now),
        "pools": {
            "pool-a": {
                "id": "p1",
                "hosts": ["10.0.0.10"],
                "specs": [{"specificationId": "sp-node1", "specificationName": "Node-A",
                           "quantityAvailable": 0, "specificationAmount": spec_max, "isSchedule": 1, "queueNum": 0}],
            }
        },
    })
    save_json(F.state_file("state.json"), {
        s1["id"]: {"last": round(now), "sample": {"state": "keepalive", "gpus": [{}]}},
        s2["id"]: {"last": round(now), "sample": {
            "state": s2_state, "gpus": [{}],
            **({"work": [{"kind": "job", "label": "train.py", "mb": 8192}]} if s2_state == "job" else {}),
        }},
    })
    save_json(F.state_file("people.json"), {
        "ALICE": {"image": "reg.example.invalid/team/img:v1", "run_cmd": "sleep infinity", "src": "manual", "t": round(now)},
        "BOB": {"image": "reg.example.invalid/team/img:v1", "run_cmd": "sleep infinity", "src": "manual", "t": round(now)},
    })
    return cfg, p1, p2


class MergePreviewValidationTest(SmallTest):
    """合并预览前置硬约束与风险确认校验（不连平台）。"""

    def setUp(self) -> None:
        isolated(self, lan="on", primary=True, hosts_toml=NO_HOSTS)
        self.now = C.parse_time("2026-11-06 10:00:00")
        assert self.now is not None
        self.enterContext(UT.freeze_clock(self.now))

    def test_preview_blocks_invalid_topology_spec_and_locks(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        id1, id2 = f"10-{p1}", f"10-{p2}"
        with self.assertRaisesRegex(P.PlatformError, "至少需要选择 2 台"):
            FO.merge_preview(cfg, [id1], tcp=lambda *_: False)
        with self.assertRaisesRegex(P.PlatformError, "组内服务器里没有"):
            FO.merge_preview(cfg, [id1, "missing"], tcp=lambda *_: False)
        cfg_pool, _, _ = _seed_merge_env(self.now, pool2="pool-b")
        with self.assertRaisesRegex(P.PlatformError, "同一资源池"):
            FO.merge_preview(cfg_pool, [id1, id2], tcp=lambda *_: False)
        cfg_spec, _, _ = _seed_merge_env(self.now, spec2="sp-node2")
        with self.assertRaisesRegex(P.PlatformError, "同一物理节点规格"):
            FO.merge_preview(cfg_spec, [id1, id2], tcp=lambda *_: False)
        cfg_nospec, _, _ = _seed_merge_env(self.now, spec2="")
        with self.assertRaisesRegex(P.PlatformError, "缺少物理节点规格"):
            FO.merge_preview(cfg_nospec, [id1, id2], tcp=lambda *_: False)
        cfg_cap, _, _ = _seed_merge_env(self.now, spec_max=1)
        with self.assertRaisesRegex(P.PlatformError, "单节点上限 1 卡"):
            FO.merge_preview(cfg_cap, [id1, id2], tcp=lambda *_: False)
        cfg_ok, _, _ = _seed_merge_env(self.now)
        save_json(F.state_file("grab.json"), {"version": 1, "tasks": [{"id": "g1", "sid": id2, "status": "needs_reconcile"}]})
        with self.assertRaisesRegex(P.PlatformError, "正在执行自动抢卡或待善后"):
            FO.merge_preview(cfg_ok, [id1, id2], tcp=lambda *_: False)

    def test_preview_running_requires_ack_and_zero_net_quota(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now, s2_state="job", public_max=2)
        id1, id2 = f"10-{p1}", f"10-{p2}"
        res = FO.merge_preview(cfg, [id1, id2], tcp=lambda *_: False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["fallback_grab"])
        self.assertTrue(any("抢卡任务" in w and "目标 1 卡" in w for w in res["warnings"]))
        self.assertEqual((res["pool"], res["spec"], res["spec_name"], res["gpus"]), ("pool-a", "sp-node1", "Node-A", 2))
        self.assertEqual((res["holder"], res["port"], res["fallback_single"]), ("ALICE", p1, True))
        self.assertFalse(res["can_merge"])
        self.assertEqual(res["need_ack_ids"], [id2])
        self.assertEqual(res["unacked_ids"], [id2])
        res_ack = FO.merge_preview(cfg, [id1, id2], ack=[id2], tcp=lambda *_: False)
        self.assertTrue(res_ack["can_merge"])
        self.assertEqual(res_ack["unacked_ids"], [])
        quota_item = next(x for x in res_ack["items"] if x["item"] == "配额")
        self.assertTrue(quota_item["ok"])
        self.assertIn("净增 +0 卡", quota_item["note"])


class MergeFastExecutionTest(MediumTest):
    """极速合并执行路径：并发双停、高频侦测、0 休眠直发、单卡保底与安全红线。"""

    def setUp(self) -> None:
        self.tmp = isolated(self, lan="on", primary=True)
        self.now = C.parse_time("2026-11-06 10:00:00")
        assert self.now is not None
        self.enterContext(UT.freeze_clock(self.now))
        self.notify = self.enterContext(patch.object(FO, "notify"))

    def _make_cli(self, p1: int, p2: int, events: list[str], *, submit_effects: list[object],
                  barrier: threading.Barrier | None = None, stop_lock: threading.Lock | None = None) -> tuple[object, list[dict]]:
        old1 = {"id": "j-1", "taskName": "ALICE", "poolName": "pool-a", "runningCount": 1, "gpuTotal": 1, "createTime": "2026-11-01 08:00:00"}
        old2 = {"id": "j-2", "taskName": "BOB", "poolName": "pool-a", "runningCount": 1, "gpuTotal": 1, "createTime": "2026-11-01 08:00:00"}
        clones = {"j-1": _make_clone("ALICE", p1, "sp-node1", 1), "j-2": _make_clone("BOB", p2, "sp-node1", 1)}
        ports = {"j-1": p1, "j-2": p2}
        stopped: set[str] = set()
        submitted_payloads: list[dict] = []
        eff_iter = iter(submit_effects)
        ev_lock = stop_lock or threading.Lock()
        new_jobs: list[dict] = []

        class FakeCli:
            def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1, page_size: int = 50):
                with ev_lock:
                    events.append(f"jobs:{task_name}:{pool_name}")
                rows = [*new_jobs, old1, old2]
                if task_name:
                    rows = [r for r in rows if r["taskName"] == task_name]
                if pool_name:
                    rows = [r for r in rows if r["poolName"] == pool_name]
                return P.JobPage({"workManageVOList": rows, "total": len(rows)}, page_num=page_num)

            def roles(self, jid):
                with ev_lock:
                    events.append(f"roles:{jid}")
                if jid in ports:
                    st = "5" if jid in stopped else "1"
                    return [{"status": st, "ipAddress": "10.0.0.10", "portMap": {"22": ports[jid]}, "gpuTotal": 1}]
                gpus = FB.gpus_of_clone(submitted_payloads[-1]) if submitted_payloads else 2
                return [{"status": "1", "ipAddress": "10.0.0.10", "portMap": {"22": p1}, "gpuTotal": gpus}]

            def clone(self, jid):
                with ev_lock:
                    events.append(f"clone:{jid}")
                return copy.deepcopy(clones[jid])

            def stop(self, jid):
                with ev_lock:
                    events.append(f"stop:{jid}")
                if barrier is not None:
                    barrier.wait()
                stopped.add(jid)

            def submit(self, c):
                with ev_lock:
                    events.append(f"submit:{FB.gpus_of_clone(c)}")
                submitted_payloads.append(copy.deepcopy(c))
                res = next(eff_iter)
                if isinstance(res, BaseException):
                    raise res
                new_jobs.append({"id": res["id"], "taskName": c["taskName"], "poolName": "pool-a",
                                 "runningCount": 1, "gpuTotal": FB.gpus_of_clone(c), "createTime": "2026-11-06 10:00:02"})
                return res

        return FakeCli(), submitted_payloads

    def _init_op(self, ids: list[str]) -> None:
        save_json(F.state_file("op.json"), {
            "kind": "merge", "ids": ids, "active": True,
            "servers": {i: {} for i in ids},
            "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "双停", "提交", "善后")],
        })

    def _prepare(self, effects: list[object], *, mine: bool = False) -> None:
        self.cfg, p1, p2 = _seed_merge_env(self.now)
        self.ids = [s["id"] for s in self.cfg["servers"]]
        self._init_op(self.ids)
        self.events: list[str] = []
        self.cli, self.payloads = self._make_cli(p1, p2, self.events, submit_effects=effects)
        self.cli.specs = Mock(return_value=[])
        self.cli.volumes = Mock(return_value=[])
        self.cli.image_repos = Mock(return_value=[{"id": "repo", "depositoryName": "img"}])
        self.cli.image_tags = Mock(return_value=[{"tagName": "v1"}])
        self.edits = {k: Mock() for k in ("holder", "add", "remove", "add_mine", "return_mine")}
        if mine:
            first, second = self.cfg["servers"]
            (self.tmp / "hosts.toml").write_text(f"""
[[hosts]]
id = "{second['id']}"
ssh = "{second['ssh']}"
port = {p2}
platform_job = "{second['job']}"
platform_holder = "{second['holder']}"
platform_pool = "{second['pool']}"
[fleet]
public_max = 2
[[fleet.servers]]
id = "{first['id']}"
holder = "{first['holder']}"
job = "{first['job']}"
ssh = "{first['ssh']}"
port = {p1}
pool = "{first['pool']}"
""", encoding="utf-8")
            self.cfg["servers"] = [first]
            self.edits["return_mine"].side_effect = lambda sid: C.set_returned(sid, "2026-11-06")
            self.edits["remove"].side_effect = C.remove_fleet_server
        save_json(F.state_file("platform.json"), {"running": [{"id": "j-1"}, {"id": "j-2"}]})
        self.clock = UT.FrozenClock(0)
        self.sent: list[tuple[int, float]] = []
        submit = self.cli.submit

        def send(c):
            self.sent.append((FB.gpus_of_clone(c), self.clock.time()))
            return submit(c)

        self.cli.submit = send

    def _execute(self, *, partial_stop: bool = False, **opts) -> dict:
        send = partial(FO._send_submit_request, monotonic=self.clock.time, sleep=self.clock.advance)
        with patch.object(FO, "_send_submit_request", send), patch.object(FO, "_until", side_effect=_poll_fast), \
             patch.object(FO, "person_of", return_value=("TEST_ACTOR", None)), patch.object(FO, "logout"), \
             patch.object(FB, "fetch_pool_specs", return_value=FB.pool_specs("pool-a")), \
             patch.object(F, "ka_start", return_value=("ok", "started")), \
             patch.object(FO, "_mark_off", wraps=FO._mark_off) as off:
            FO.run_merge(self.cfg, self.cli, ids=self.ids, account="test-operator", pace=0, poll=0, ssh_poll=0,
                         probe=lambda _: ("keepalive", ""), probe_mine=lambda _: ("keepalive", ""),
                         ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                         tcp=lambda *_: False, hosts=self.edits, clear_ovr=lambda *a, **k: (True, ""), **opts)
        self.assertCountEqual([c.args[1]["id"] for c in off.call_args_list], self.ids[:1] if partial_stop else self.ids)
        self.assertEqual(FO.platform_state()["running"], [{"id": "j-2"}] if partial_stop else [])
        return FO.op()

    def test_atomic_guard_precedes_submit_and_cleanup_follows_receipt(self) -> None:
        self._prepare([{"id": "new-job"}], mine=True)
        states = []
        edit, submit = F.edit_state, self.cli.submit

        def record_edit(file, *args, **kwargs):
            result = edit(file, *args, **kwargs)
            if file == "op.json" and not self.sent:
                states.append(load_json(F.state_file(file), {}))
            return result

        def at_submit(c):
            self.edits["return_mine"].assert_not_called()
            self.assertEqual(len(FO.platform_state()["running"]), 2)
            self.assertNotIn("fleet_off", [row["kind"] for row in REC.records(limit=20)])
            return submit(c)

        self.cli.submit = at_submit
        with patch.object(F, "edit_state", side_effect=record_edit):
            op = self._execute()
        self.assertIsNone(op.get("error"), op)
        self.assertTrue(states[-1]["servers"][self.ids[0]]["submit_sent"])
        self.assertTrue(all(s["stopped"] for s in states[-1]["servers"].values()))
        self.assertTrue(all(s["stop_sent"] and "stopped" not in s for s in states[-2]["servers"].values()))
        self.assertEqual(sum(any(s.get("stop_sent") for s in st["servers"].values()) for st in states), 2)
        self.edits["return_mine"].assert_called_once_with(self.ids[1])
        self.assertEqual([row["kind"] for row in REC.records(limit=20)].count("fleet_off"), 2)

    def test_interrupted_before_response_preserves_guard(self) -> None:
        self._prepare([SystemExit()], mine=True)
        with self.assertRaises(SystemExit):
            self._execute()
        op = FO.op()
        self.assertFalse(op["active"])
        self.assertTrue(all(s["stopped"] for s in op["servers"].values()))
        self.assertTrue(op["servers"][self.ids[0]]["submit_sent"])
        self.assertEqual(self.sent, [(2, 0)])
        self.edits["return_mine"].assert_not_called()
        self.assertFalse(FG.load_state()["tasks"])

    def test_partial_stop_cleans_only_confirmed_job(self) -> None:
        self._prepare([])
        stop = self.cli.stop
        self.cli.stop = lambda jid: stop(jid) if jid == "j-1" else None
        op = self._execute(partial_stop=True)
        self.assertIn("还没全部停下", op["error"])
        self.assertTrue(op["servers"][self.ids[0]]["stopped"])
        self.assertNotIn("stopped", op["servers"][self.ids[1]])
        self.edits["remove"].assert_called_once_with(self.ids[0])
        self.assertFalse(self.sent)
        self.assertFalse(FG.load_state()["tasks"])

    def test_lost_lease_after_stops_or_refusal(self) -> None:
        for when in ("stopped", "refused"):
            with self.subTest(when=when):
                self._prepare([P.Refused("资源不足")])
                with patch.object(LS, "primary", return_value=True) as primary, patch.object(FG, "create_task") as create:
                    def lose_lease(*args, **kwargs):
                        try:
                            return original(*args, **kwargs)
                        finally:
                            primary.return_value = False

                    obj, key = (FO, "_merge_stop_concurrent") if when == "stopped" else (self.cli, "submit")
                    original = getattr(obj, key)
                    with patch.object(obj, key, side_effect=lose_lease):
                        op = self._execute(wait_s=0)
                self.assertTrue(all(s["stopped"] for s in op["servers"].values()))
                self.assertEqual(self.sent, [] if when == "stopped" else [(2, 0)])
                self.assertFalse(op["servers"][self.ids[0]].get("submit_sent"))
                create.assert_not_called()

    def test_partial_capacity_cuts_over_immediately(self) -> None:
        self._prepare([P.Refused("资源不足")] * 3 + [{"id": "new-single"}])
        self.cli.specs = Mock(return_value=[{"specificationId": "other", "quantityAvailable": 2},
                                            {"specificationId": "sp-node1", "quantityAvailable": 1}])
        op = self._execute()
        self.assertIsNone(op.get("error"), op)
        self.cli.specs.assert_called_once_with("p1", timeout=0.4)
        self.assertEqual(self.sent, [(2, 0), (2, 0.15), (2, 0.3), (1, 0.3)])
        self.assertTrue(op["conn"]["fallback_single_used"])
        self.assertFalse(FG.load_state()["tasks"])

    def test_probe_zero_full_or_unknown(self) -> None:
        for avail, expected in ((0, 0.45), (2, 0.3), (True, 0.45), (None, 0.45)):
            with self.subTest(avail=avail):
                self._prepare([P.Refused("资源不足")] * 3 + [{"id": "new-multi"}])
                self.cli.specs = Mock(return_value=[{"specificationId": "sp-node1", "quantityAvailable": avail}])
                if avail is None:
                    self.cli.specs.side_effect = TimeoutError()
                op = self._execute()
                self.assertIsNone(op.get("error"), op)
                self.assertEqual(op["conn"]["gpus"], 2)
                self.assertAlmostEqual(self.sent[-1][1], expected)
                self.cli.specs.assert_called_once_with("p1", timeout=0.4)

    def test_probe_exhausts_window_before_single(self) -> None:
        for transient in (False, True):
            with self.subTest(transient=transient):
                self._prepare([P.Refused("资源不足")] * 3 + [{"id": "new-single"}])

                def slow_specs(pool_id, *, timeout=None):
                    self.clock.advance(0.2)
                    if transient:
                        raise P.TransientError("规格查询超时")
                    return [{"specificationId": "sp-node1", "quantityAvailable": 2}]

                self.cli.specs = Mock(side_effect=slow_specs)
                op = self._execute(wait_s=0.5)
                self.cli.specs.assert_called_once_with("p1", timeout=0.5 - 0.3)
                self.assertIsNone(op.get("error"), op)
                self.assertEqual(self.sent, [(2, 0), (2, 0.15), (2, 0.3), (1, 0.5)])
                self.assertTrue(op["conn"]["fallback_single_used"])

    def test_skip_probe_and_late_retry_near_deadline(self) -> None:
        self._prepare([P.Refused("资源不足")] * 3 + [{"id": "new-single"}])
        op = self._execute(wait_s=0.34)
        self.cli.specs.assert_not_called()
        self.assertIsNone(op.get("error"), op)
        self.assertEqual(self.sent, [(2, 0), (2, 0.15), (2, 0.3), (1, 0.34)])
        self.assertTrue(op["conn"]["fallback_single_used"])

    def test_all_refused_queues_after_actual_release(self) -> None:
        self._prepare([P.Refused("资源不足")] * 50, mine=True)
        self.assertEqual(FG.grab_quota_usage(F.conf())["public"], 2)
        probes = []
        create = FG.create_task

        def check_release(cfg, body, **kwargs):
            self.assertEqual(FG.grab_quota_usage(cfg)["public"], 0)
            self.assertEqual(FG.grab_quota_usage(F.conf())["public"], 0)
            self.assertFalse(FB.used_ports(F.conf()))
            self.assertIn("dropped", FO.boot()[self.ids[0]])
            self.assertIs(load_json(F.state_file("op.json"), {})["servers"][self.ids[0]]["submit_sent"], False)
            return create(cfg, body, **kwargs)

        self.cli.specs = lambda _: probes.append(self.clock.time()) or [{"specificationId": "sp-node1", "quantityAvailable": 0}]
        with patch.object(FG, "create_task", side_effect=check_release) as created:
            op = self._execute()
        created.assert_called_once()
        self.assertIn("fallback_grab_task_id", op, op)
        self.assertEqual([s["state"] for s in op["steps"][2:4]], ["ok", "err"])
        self.assertEqual(len(probes), 3)
        self.assertTrue(all(b - a >= 0.3 for a, b in zip([0] + probes, probes)))
        first_single = next(t for g, t in self.sent if g == 1)
        self.assertAlmostEqual(first_single, 1.5)
        self.assertAlmostEqual(self.sent[-1][1] - first_single, 4.0)
        task, = FG.load_state()["tasks"]
        self.assertEqual(task["id"], op["fallback_grab_task_id"])
        self.assertEqual((task["mode"], task["priority"], task["gpus"], task["status"]), ("open", 0, 1, "waiting"))
        self.assertEqual((task["holder"], task["created_by"]), (self.cfg["servers"][0]["holder"], "test-operator"))
        self.assertEqual(task["targets"], [{"pool": "pool-a", "spec": "sp-node1"}])
        receipt = self.notify.call_args.args[0][0]
        self.assertEqual(receipt.key, "notify.merge_fail")
        for msg in (op["error"], receipt, receipt.render("en")):
            self.assertIn(task["id"], msg)
            self.assertIn("1 ", msg)
        self.assertNotIn("开新的", op["server"])

    def test_no_single_keeps_long_window_and_queues_target(self) -> None:
        self._prepare([P.Refused("资源不足")] * 40)
        self.cli.specs = Mock()
        op = self._execute(fallback_single=False)
        self.cli.specs.assert_not_called()
        self.assertAlmostEqual(self.sent[-1][1], 4.0)
        self.assertEqual({g for g, _ in self.sent}, {2})
        task, = FG.load_state()["tasks"]
        self.assertEqual((task["id"], task["gpus"]), (op["fallback_grab_task_id"], 2))

    def test_no_grab_if_disabled_or_cleanup_failed(self) -> None:
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self._prepare([P.Refused("资源不足")] * 2)
                if enabled:
                    self.edits["remove"].side_effect = OSError("清单写入失败")
                op = self._execute(fallback_grab=enabled, wait_s=0)
                self.assertIn("资源不足", op["error"])
                self.assertNotIn("fallback_grab_task_id", op)
                self.assertFalse(FG.load_state()["tasks"])

    def test_grab_error_keeps_both_refusals(self) -> None:
        self._prepare([P.Refused("资源不足"), P.Refused("库存不足")])
        with patch.object(FG, "create_task", side_effect=FG.GrabError("缺少开机模板")):
            op = self._execute(wait_s=0)
        self.assertNotIn("fallback_grab_task_id", op)
        for text in ("资源不足", "库存不足", "缺少开机模板", "自动抢卡", "手动补建"):
            self.assertIn(text, op["error"])
            self.assertIn(text, self.notify.call_args.args[0][0])

    def test_unknown_or_non_capacity_result_on_either_submit_never_queues(self) -> None:
        for err in (TimeoutError("超时"), P.AuthError("登录失效"), P.TransientError("断开"), P.Refused("配额已满")):
            for single in (False, True):
                with self.subTest(err=err, single=single):
                    self._prepare(([P.Refused("资源不足")] if single else []) + [err], mine=True)
                    op = self._execute(wait_s=0)
                    self.assertEqual([g for g, _ in self.sent], [2, 1] if single else [2])
                    self.assertIs(op["servers"][self.ids[0]]["submit_sent"], not isinstance(err, P.Refused))
                    self.edits["return_mine"].assert_called_once_with(self.ids[1])
                    self.assertNotIn("fallback_grab_task_id", op)
                    self.assertFalse(FG.load_state()["tasks"])

    def test_confirmation_refused_is_not_a_submit_refusal(self) -> None:
        self._prepare([{"id": "new-job"}])
        roles = self.cli.roles

        def check(jid):
            if jid == "new-job":
                raise P.Refused("资源不足")
            return roles(jid)

        self.cli.roles = check
        op = self._execute()
        self.assertIn("资源不足", op["error"])
        self.assertEqual(self.sent, [(2, 0)])
        self.assertTrue(op["servers"][self.ids[0]]["submit_sent"])
        self.assertFalse(FG.load_state()["tasks"])

    def test_concurrent_double_stop_zero_human_fast_retry_and_cleanup(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        ids = [f"10-{p1}", f"10-{p2}"]
        self._init_op(ids)
        events: list[str] = []
        until_polls: list[tuple[str, float]] = []
        barrier = threading.Barrier(2, timeout=2.0)
        cli, payloads = self._make_cli(p1, p2, events, submit_effects=[P.Refused("资源不足"), {"id": "j-new-2g"}], barrier=barrier)
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
        with patch.object(FO._Run, "human", side_effect=lambda: events.append("human")), \
             patch.object(FO, "_until", side_effect=lambda fn, w, ws, p: (until_polls.append((w, p)), _poll_fast(fn, w, ws, p))[1]), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
             patch.object(F, "ka_start", return_value=("ok", "started")), \
             patch.object(FO, "person_of", return_value=("ADMIN", None)):
            FO.run_merge(cfg, cli, ids=ids, pace=3, poll=20, retry_interval_s=0.0, ssh_poll=0,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""),
                         forget_fn=lambda _: None, tcp=lambda *_: False, hosts=hosts_stub,
                         clear_ovr=lambda *a, **k: (True, ""))
        op = FO.op()
        self.assertIsNone(op.get("error"), op)
        i_stops = [i for i, e in enumerate(events) if e.startswith("stop:")]
        i_sub = next(i for i, e in enumerate(events) if e.startswith("submit:"))
        self.assertEqual(len(i_stops), 2)
        self.assertEqual(i_stops[1] - i_stops[0], 1)  # 两次 stop 紧邻且在任何 roles 轮询前均已发出
        between = events[max(i_stops) + 1:i_sub]
        self.assertEqual(set(between), {"roles:j-1", "roles:j-2"})  # 停旧到提交零 jobs 翻页、零 human
        self.assertIn(("全部停下", 0.2), until_polls)
        self.assertEqual(payloads[0]["cloneTaskRoleVOList"][0]["allocatedQuantity"], 2)
        self.assertEqual(payloads[0]["machineAmount"], 1)
        self.assertEqual(len(payloads), 2)  # 首次容量拒绝后短窗重试成功
        self.assertEqual((op["conn"]["gpus"], op["conn"]["fallback_single_used"]), (2, False))
        hosts_stub["remove"].assert_called_once_with(ids[1])
        ev_kinds = [r["kind"] for r in REC.records(limit=20)]
        self.assertIn("fleet_merge", ev_kinds)
        self.assertEqual(self.notify.call_args[0][0][0].key, "notify.merge_done")

    def test_merge_fallback_single_on_capacity_refusal(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        ids = [f"10-{p1}", f"10-{p2}"]
        self._init_op(ids)
        events: list[str] = []
        # 2 卡持续明确容量拒绝（wait_s=0.6 时共尝试 3 次后耗尽短窗重试），立即 0 休眠抢回 1 卡保底成功
        effects: list[object] = [P.Refused("资源不足")] * 3 + [{"id": "j-fb-1g"}]
        cli, payloads = self._make_cli(p1, p2, events, submit_effects=effects)
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
        with patch.object(FO._Run, "human", side_effect=lambda: events.append("human")), \
             patch.object(FO, "_until", side_effect=_poll_fast), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
             patch.object(F, "ka_start", return_value=("ok", "started")), \
             patch.object(FO, "person_of", return_value=("ADMIN", None)):
            FO.run_merge(cfg, cli, ids=ids, fallback_single=True, pace=3, poll=0, fast=0, retry_interval_s=0.0,
                         wait_s=0.6, ssh_poll=0, probe=lambda _: ("keepalive", ""),
                         ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                         tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
        op = FO.op()
        self.assertIsNone(op.get("error"), op)
        self.assertEqual(payloads[-1]["cloneTaskRoleVOList"][0]["allocatedQuantity"], 1)
        self.assertTrue(op["conn"]["fallback_single_used"])
        self.assertEqual((op["conn"]["gpus"], op["conn"]["target_gpus"]), (1, 2))
        self.assertEqual(self.notify.call_args[0][0][0].key, "notify.merge_fallback")
        # 2 卡失败与 1 卡保底提交之间零 human、零 jobs 翻页
        i_last_2g = max(i for i, e in enumerate(events) if e == "submit:2")
        i_first_1g = next(i for i, e in enumerate(events) if e == "submit:1")
        self.assertEqual(events[i_last_2g + 1:i_first_1g], [])

    def test_merge_fallback_disabled_and_fallback_exhausted_drop_old_hosts(self) -> None:
        for fb_on, effects, want_sub_1 in (
            (False, [P.Refused("资源不足")] * 10, False),
            (True, [P.Refused("资源不足")] * 25, True),
        ):
            with self.subTest(fallback_single=fb_on):
                self._prepare(effects)
                op = self._execute(fallback_single=fb_on, retry_interval_s=0, wait_s=0.6)
                self.assertIsNotNone(op.get("error"))
                self.assertEqual(any(FB.gpus_of_clone(p) == 1 for p in self.payloads), want_sub_1)
                self.assertCountEqual([c.args[0] for c in self.edits["remove"].call_args_list], self.ids)

    def test_transient_and_non_capacity_refused_never_trigger_fallback(self) -> None:
        for err, want_sent in ((P.TransientError("read timed out"), True), (P.Refused("配额已满"), False)):
            with self.subTest(err=type(err).__name__):
                self._prepare([err, {"id": "must-not-submit"}])
                op = self._execute(wait_s=0.6)
                self.assertIsNotNone(op.get("error"))
                self.assertEqual(self.sent, [(2, 0)])
                self.assertIs(op["servers"][self.ids[0]]["submit_sent"], want_sent)
                self.assertCountEqual([c.args[0] for c in self.edits["remove"].call_args_list], self.ids)
                self.assertFalse(FG.load_state()["tasks"])

    def test_lease_loss_aborts_merge_without_stop(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        ids = [f"10-{p1}", f"10-{p2}"]
        with patch.object(LS, "primary", return_value=False):
            with self.assertRaisesRegex(P.PlatformError, "合并多卡没做"):
                FO.start("merge", cfg, ids=ids)
        self._init_op(ids)
        events: list[str] = []
        cli, payloads = self._make_cli(p1, p2, events, submit_effects=[{"id": "never"}])
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
        with patch.object(LS, "primary", return_value=False), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
             patch.object(FO, "person_of", return_value=("ADMIN", None)):
            FO.run_merge(cfg, cli, ids=ids, pace=0, poll=0, fast=0, probe=lambda _: ("keepalive", ""),
                         ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                         tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
        self.assertIn("停止作业中止", str(FO.op().get("error")))
        self.assertFalse(any(e.startswith(("stop:", "submit:")) for e in events))
        self.assertEqual(payloads, [])

    def test_merge_mine_slot_adopts_as_mine_and_starts_worker(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        ids = [f"10-{p1}", f"10-{p2}"]
        self._init_op(ids)
        events: list[str] = []
        cli, payloads = self._make_cli(p1, p2, events, submit_effects=[{"id": "j-mine-2g"}])
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(return_value="mine-2g"), "return_mine": Mock()}
        start_w = Mock(return_value=(0, "ok"))
        with patch.object(FO, "_until", side_effect=_poll_fast), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
             patch.object(FO, "person_of", return_value=("ALICE", None)):
            FO.run_merge(cfg, cli, ids=ids, pace=0, poll=0, fast=0, retry_interval_s=0.0, ssh_poll=0,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""),
                         forget_fn=lambda _: None, tcp=lambda *_: False, hosts=hosts_stub,
                         clear_ovr=lambda *a, **k: (True, ""), start_worker=start_w, ovr=lambda *a: 0)
        op = FO.op()
        self.assertIsNone(op.get("error"), op)
        self.assertTrue(op["conn"]["mine"])
        self.assertEqual(op["conn"]["sid"], "mine-2g")
        hosts_stub["add_mine"].assert_called_once()
        start_w.assert_called_once_with("mine-2g")
        self.assertEqual({c.args[0] for c in hosts_stub["remove"].call_args_list}, set(ids))

    def test_merge_keep_primary_record_when_keepalive_fails_after_adopt(self) -> None:
        cfg, p1, p2 = _seed_merge_env(self.now)
        ids = [f"10-{p1}", f"10-{p2}"]
        self._init_op(ids)
        events: list[str] = []
        cli, _ = self._make_cli(p1, p2, events, submit_effects=[{"id": "j-new-2g"}])
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
        with patch.object(FO, "_until", side_effect=_poll_fast), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]) as chk_mock, \
             patch.object(FO, "keepalive", side_effect=P.PlatformError("ssh timeout")), \
             patch.object(FO, "person_of", return_value=("ADMIN", None)):
            FO.run_merge(cfg, cli, ids=ids, pace=0, poll=0, fast=0, retry_interval_s=0.0, ssh_poll=0,
                         probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""),
                         forget_fn=lambda _: None, tcp=lambda *_: False, hosts=hosts_stub,
                         clear_ovr=lambda *a, **k: (True, ""))
        self.assertIn("ssh timeout", str(FO.op().get("error")))
        chk_mock.assert_called_once()
        self.assertEqual(chk_mock.call_args.kwargs.get("freed_gpus"), 2)
        hosts_stub["remove"].assert_called_once_with(ids[1])
        boot_rec = FO.boot()[ids[0]]
        self.assertEqual(boot_rec["job_id"], "j-new-2g")
        self.assertNotIn("dropped", boot_rec)

    def test_swap_move_keep_host_record_when_keepalive_fails_after_adopt(self) -> None:
        cfg, p1, _ = _seed_merge_env(self.now)
        id1 = f"10-{p1}"
        cfg["servers"] = [cfg["servers"][0]]
        save_json(F.state_file("op.json"), {
            "kind": "move", "ids": [id1], "active": True, "servers": {id1: {}},
            "steps": [{"name": n, "state": "wait", "note": None} for n in ("登录", "核对", "停旧", "提交", "善后")],
        })
        events: list[str] = []
        cli, _ = self._make_cli(p1, p1 + 1, events, submit_effects=[{"id": "j-new-move"}])
        hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
        with patch.object(FO, "_until", side_effect=_poll_fast), \
             patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
             patch.object(FO, "keepalive", side_effect=P.PlatformError("ssh timeout")), \
             patch.object(FO, "person_of", return_value=("ADMIN", None)):
            FO.run_swap(cfg, cli, ids=[id1], kind="move", spec="sp-node2", pace=0, poll=0, fast=0, ssh_poll=0,
                        probe=lambda _: ("keepalive", ""), ssh_fn=lambda *a, **k: (0, "", ""),
                        forget_fn=lambda _: None, tcp=lambda *_: False, hosts=hosts_stub,
                        clear_ovr=lambda *a, **k: (True, ""))
        self.assertIn("ssh timeout", str(FO.op().get("error")))
        hosts_stub["remove"].assert_not_called()
        boot_rec = FO.boot()[id1]
        self.assertEqual(boot_rec["job_id"], "j-new-move")
        self.assertNotIn("dropped", boot_rec)

    def test_merge_aborts_before_stop_when_secondary_clone_mismatches(self) -> None:
        cases = (
            ("spec_mismatch", _make_clone("BOB", P.PORTS[0] + 2, "sp-node2", 1), "与目标节点"),
            ("spec_missing", _make_clone("BOB", P.PORTS[0] + 2, "", 1), "缺少物理节点规格"),
            ("pool_mismatch", {**_make_clone("BOB", P.PORTS[0] + 2, "sp-node1", 1), "poolId": "p2"}, "所属池"),
        )
        for label, bad_clone, want_msg in cases:
            with self.subTest(case=label):
                cfg, p1, p2 = _seed_merge_env(self.now)
                ids = [f"10-{p1}", f"10-{p2}"]
                self._init_op(ids)
                events: list[str] = []
                cli, payloads = self._make_cli(p1, p2, events, submit_effects=[{"id": "never"}])
                orig_clone = cli.clone
                cli.clone = lambda jid, _orig=orig_clone, _bc=bad_clone: copy.deepcopy(_bc) if jid == "j-2" else _orig(jid)
                hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
                with patch.object(FB, "check", side_effect=AssertionError("should abort before FB.check")), \
                     patch.object(FO, "person_of", return_value=("ADMIN", None)):
                    FO.run_merge(cfg, cli, ids=ids, pace=0, poll=0, fast=0, probe=lambda _: ("keepalive", ""),
                                 ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                                 tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
                self.assertIn(want_msg, str(FO.op().get("error")))
                self.assertFalse(any(e.startswith(("stop:", "submit:")) for e in events))
                self.assertEqual(payloads, [])
                hosts_stub["remove"].assert_not_called()


class MergeRoutesAndI18nTest(MediumTest):
    """HTTP 路由鉴权、备节点拦截与双语错误翻译。"""

    def setUp(self) -> None:
        self.now = C.parse_time("2026-11-06 10:00:00")
        assert self.now is not None
        self.enterContext(UT.freeze_clock(self.now))
        p1, p2 = P.PORTS[0] + 1, P.PORTS[0] + 2
        self.ids = [f"10-{p1}", f"10-{p2}"]
        hosts_toml = f"""
[fleet]
platform = "https://example.invalid"
platform_user = "demo"
[[fleet.servers]]
id = "{self.ids[0]}"
holder = "ALICE"
job = "ALICE"
ssh = "root@192.0.2.10"
port = {p1}
pool = "pool-a"
[[fleet.servers]]
id = "{self.ids[1]}"
holder = "BOB"
job = "BOB"
ssh = "root@192.0.2.10"
port = {p2}
pool = "pool-a"
"""
        tmp = isolated(self, lan="on", primary=True)
        (tmp / "hosts.toml").write_text(hosts_toml, encoding="utf-8")
        _seed_merge_env(self.now)
        from labmon import users as U
        add_account("admin", role="admin")
        add_account("member", role="user")
        self.admin_tok = U.token_add("admin", "t-adm", ["admin"])[0]
        self.user_tok = U.token_add("member", "t-usr", ["project"])[0]

    def _post(self, path: str, body: dict, tok: str, lang: str = "zh-CN") -> tuple[int, dict]:
        code, _, raw = memory_request(path, tok, body=body, headers={"X-Labmon-Lang": lang})
        return code, json.loads(raw)

    def test_merge_flags_preview_and_start(self) -> None:
        for path in ("/fleet/merge/preview", "/fleet/op/merge"):
            for key in ("fallback_single", "fallback_grab"):
                code, data = self._post(path, {"ids": self.ids, key: "false"}, self.admin_tok)
                self.assertEqual(code, 400)
                self.assertIn(key, data["error"])
        for opts, expected in (({}, True), ({"fallback_grab": False}, False)):
            body = {"ids": self.ids, "fallback_single": False, **opts}
            with patch.object(FB, "tcp_cached", return_value=False):
                code, data = self._post("/fleet/merge/preview", body, self.admin_tok)
            self.assertEqual(code, 200, data)
            self.assertEqual((data["fallback_single"], data["fallback_grab"]), (False, expected))
            self.assertEqual(any("抢卡任务" in w and "目标 2 卡" in w for w in data["warnings"]), expected)
            with patch.object(FO, "_restore"), patch.object(threading.Thread, "start", autospec=True) as start, \
                 patch.object(FO, "_live", return_value=True):
                code, data = self._post("/fleet/op/merge", body, self.admin_tok)
                self.assertEqual(code, 200, data)
                self.assertEqual(start.call_args.args[0]._kwargs["fallback_grab"], expected)
                self.assertEqual((data["op"]["fallback_single"], data["op"]["fallback_grab"]), (False, expected))
            save_json(F.state_file("op.json"), {})

    def test_routes_auth_preview_standby_and_en_i18n(self) -> None:
        r_prev = S.route_of("POST", "/fleet/merge/preview")
        r_op = S.route_of("POST", "/fleet/op/merge")
        self.assertEqual((r_prev.admin, r_prev.ops, r_op.admin, r_op.ops), (True, True, True, True))
        code_u, _ = self._post("/fleet/merge/preview", {"ids": self.ids}, self.user_tok)
        self.assertEqual(code_u, 403)
        with patch.object(FB, "tcp_cached", return_value=False):
            code_ok, data = self._post("/fleet/merge/preview", {"ids": self.ids}, self.admin_tok)
        self.assertEqual(code_ok, 200)
        self.assertEqual((data["gpus"], data["spec"], data["can_merge"]), (2, "sp-node1", True))
        code_en, err_en = self._post("/fleet/merge/preview", {"ids": [self.ids[0]]}, self.admin_tok, lang="en")
        self.assertEqual(code_en, 409)
        self.assertIn("at least 2 servers", err_en["error"])
        with patch.object(LS, "primary", return_value=False):
            code_sb, _ = self._post("/fleet/op/merge", {"ids": self.ids}, self.admin_tok)
        self.assertEqual(code_sb, 409)
        self.assertEqual(i18n.t("common.fop_merge", "en"), "Merge GPUs")
