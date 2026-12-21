"""Issue #1508 回归测试：同物理节点多台单卡一键极速合并为多卡机（预览拦截、并发双停、0 休眠直发、单卡保底与安全红线）。"""
from __future__ import annotations

import copy
import json
import threading
import urllib.request
from unittest.mock import Mock, patch

from labmon import config as C
from labmon import fleet as F
from labmon import fleetboot as FB
from labmon import fleetops as FO
from labmon import i18n
from labmon import lease as LS
from labmon import platform as P
from labmon import records as REC
from labmon import serve as S
from labmon import util as UT
from labmon.state import save_json
from tests.fixtures import NO_HOSTS, add_account, board, isolated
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
        isolated(self, lan="on", primary=True, hosts_toml=NO_HOSTS)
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
        self.assertIn(("全部停下", FO.MERGE_STOP_POLL_S), until_polls)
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
                cfg, p1, p2 = _seed_merge_env(self.now)
                ids = [f"10-{p1}", f"10-{p2}"]
                self._init_op(ids)
                events: list[str] = []
                cli, payloads = self._make_cli(p1, p2, events, submit_effects=effects)
                hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
                with patch.object(FO, "_until", side_effect=_poll_fast), \
                     patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
                     patch.object(FO, "person_of", return_value=("ADMIN", None)):
                    FO.run_merge(cfg, cli, ids=ids, fallback_single=fb_on, pace=0, poll=0, fast=0,
                                 retry_interval_s=0.0, wait_s=0.6, probe=lambda _: ("keepalive", ""),
                                 ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                                 tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
                op = FO.op()
                self.assertIsNotNone(op.get("error"))
                self.assertEqual(any(FB.gpus_of_clone(p) == 1 for p in payloads), want_sub_1)
                self.assertEqual({c.args[0] for c in hosts_stub["remove"].call_args_list}, set(ids))

    def test_transient_and_non_capacity_refused_never_trigger_fallback(self) -> None:
        for err, want_sent in ((P.TransientError("read timed out"), True), (P.Refused("配额已满"), False)):
            with self.subTest(err=type(err).__name__):
                cfg, p1, p2 = _seed_merge_env(self.now)
                ids = [f"10-{p1}", f"10-{p2}"]
                self._init_op(ids)
                events: list[str] = []
                cli, payloads = self._make_cli(p1, p2, events, submit_effects=[err, {"id": "must-not-submit"}])
                hosts_stub = {"holder": Mock(), "add": Mock(), "remove": Mock(), "add_mine": Mock(), "return_mine": Mock()}
                with patch.object(FO, "_until", side_effect=_poll_fast), \
                     patch.object(FB, "check", return_value=[{"item": "规格", "ok": True, "note": "Node-A，可用"}]), \
                     patch.object(FO, "person_of", return_value=("ADMIN", None)):
                    FO.run_merge(cfg, cli, ids=ids, fallback_single=True, pace=0, poll=0, fast=0,
                                 retry_interval_s=0.0, wait_s=0.6, probe=lambda _: ("keepalive", ""),
                                 ssh_fn=lambda *a, **k: (0, "", ""), forget_fn=lambda _: None,
                                 tcp=lambda *_: False, hosts=hosts_stub, clear_ovr=lambda *a, **k: (True, ""))
                op = FO.op()
                self.assertIsNotNone(op.get("error"))
                self.assertEqual(len(payloads), 1)
                self.assertEqual(payloads[0]["cloneTaskRoleVOList"][0]["allocatedQuantity"], 2)
                self.assertEqual(bool(op["servers"][ids[0]].get("submit_sent")), want_sent)
                self.assertEqual({c.args[0] for c in hosts_stub["remove"].call_args_list}, set(ids))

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

    def _post(self, url: str, body: dict, tok: str, lang: str = "zh-CN") -> tuple[int, dict]:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "X-Labmon-Lang": lang},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_routes_auth_preview_standby_and_en_i18n(self) -> None:
        r_prev = S.route_of("POST", "/fleet/merge/preview")
        r_op = S.route_of("POST", "/fleet/op/merge")
        self.assertEqual((r_prev.admin, r_prev.ops, r_op.admin, r_op.ops), (True, True, True, True))
        srv = board(self, scopes=("admin",))
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        code_u, _ = self._post(url + "/fleet/merge/preview", {"ids": self.ids}, self.user_tok)
        self.assertEqual(code_u, 403)
        with patch.object(FB, "tcp_open", return_value=False):
            code_ok, data = self._post(url + "/fleet/merge/preview", {"ids": self.ids}, self.admin_tok)
        self.assertEqual(code_ok, 200)
        self.assertEqual((data["gpus"], data["spec"], data["can_merge"]), (2, "sp-node1", True))
        code_en, err_en = self._post(url + "/fleet/merge/preview", {"ids": [self.ids[0]]}, self.admin_tok, lang="en")
        self.assertEqual(code_en, 409)
        self.assertIn("at least 2 servers", err_en["error"])
        with patch.object(LS, "primary", return_value=False):
            code_sb, _ = self._post(url + "/fleet/op/merge", {"ids": self.ids}, self.admin_tok)
        self.assertEqual(code_sb, 409)
        self.assertEqual(i18n.t("common.fop_merge", "en"), "Merge GPUs")
