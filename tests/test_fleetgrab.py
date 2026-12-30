"""Issue #1098 目标池自动抢卡（PR 1 后端状态机、共享轻巡检、先开后停与管理 API）离线测试。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 LABMON_LAN=on python3.11 -m unittest tests.test_fleetgrab -v
"""
from __future__ import annotations

import base64
import json
import random
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import fleet_cfg, isolated, make_token, post_req  # noqa: E402
from test_fleetops import FleetPlat, REG, RUN  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402

from labmon import caps as CAP  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetboot as FB  # noqa: E402
from labmon import fleetgrab as FG  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import save_json  # noqa: E402

POOL_A = "pool-pub-a"
POOL_B = "pool-pub-b"
POOL_PRIV = "pool-priv"
T0 = 1_800_000_000.0


def _jwt_with_exp(exp: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps({"exp": round(exp)}).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


def _clone(job: str, port: int, pool_id: str, *, gpus: int = 2, spec: str = "sp-2",
           image: str = REG + "ubuntu:aa", cmd: str = RUN, env: dict | None = None,
           multi_role: bool = False) -> dict:
    role = {
        "taskRoleName": "taskRole1", "specificationId": spec, "imageName": image,
        "runCmd": cmd, "allocatedQuantity": gpus,
        "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": str(port)}],
    }
    roles = [role, {**role, "taskRoleName": "taskRole2"}] if multi_role else [role]
    return {
        "taskName": job, "poolId": pool_id, "machineAmount": 1, "envMap": dict(env or {}),
        "minFail": None, "minSuccess": None,
        "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
        "cloneTaskRoleVOList": roles,
    }


def _http_json(url: str, *, token: str, body: dict | None = None) -> tuple[int, dict]:
    if body is None:
        req = urllib.request.Request(url, method="GET")
    else:
        req = post_req(url, json.dumps(body).encode())
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class GrabPlat(FleetPlat):
    """支持多公用池 + 专用池与故障注入的合成 SCM 平台。"""

    def __init__(self, **kw):
        self.pool_map = {POOL_PRIV: "p-priv", POOL_B: "p-pub-b", POOL_A: "p-pub-a"}
        self.pool_ip = {POOL_PRIV: "192.0.2.21", POOL_B: "192.0.2.22", POOL_A: "192.0.2.23"}
        super().__init__(lag=0, submit_return_id=True, **kw)
        self.jobs = [
            {"id": "j-alice", "taskName": "ALICE", "poolName": POOL_B, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15151", "image": REG + "ubuntu:aa", "spec": "sp-b2", "gpu": 2,
             "ip": self.pool_ip[POOL_B]},
            {"id": "j-priv", "taskName": "CAROL", "poolName": POOL_PRIV, "createTime": "2026-11-05 09:00:00",
             "runningCount": 1, "port": "15152", "image": REG + "ubuntu:bb", "spec": "sp-p2", "gpu": 2,
             "ip": self.pool_ip[POOL_PRIV]},
        ]
        self.specs = {
            "p-priv": [{"specificationId": "sp-p2", "specificationName": "2 卡", "quantityAvailable": 2,
                        "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
            "p-pub-b": [{"specificationId": "sp-b2", "specificationName": "2 卡", "quantityAvailable": 0,
                         "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
            "p-pub-a": [{"specificationId": "sp-a2", "specificationName": "2 卡", "quantityAvailable": 2,
                         "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}],
        }
        self.submit_drop_resp = False
        self.coarse_pools = False

    def api(self, method, path, q, body, hdr):
        if path == "/submitWork/getResourcePool/1":
            self.calls.append((path, q, body))
            if path in self.fail:
                return {"code": "-1", "msg": self.fail[path]}
            if hdr.get("Authorization") not in self.tokens:
                return {"code": "-2", "msg": "令牌失效"}
            rows = []
            for pname, pid in self.pool_map.items():
                for sp in self.specs.get(pid, []):
                    rows.append({**sp, "poolId": pid, "poolName": pname, "host": self.pool_ip[pname]})
                    if self.coarse_pools:
                        rows[-1].pop("queueNum", None)
            return {"code": "0", "data": rows}
        if path == "/submitWork/addWorkTask" and self.submit_drop_resp:
            self.calls.append((path, q, body))
            role = body["taskRoleAddDTOList"][0]
            self.n_new += 1
            pname = next(k for k, v in self.pool_map.items() if v == body["poolId"])
            new = {"id": f"n{self.n_new}", "taskName": body["taskName"], "poolName": pname,
                   "createTime": "2026-11-06 01:00:00", "runningCount": 1, "status": "1",
                   "port": str(role["taskHostPortAddDTOList"][0]["hostPort"]), "image": role["imageName"],
                   "spec": role.get("specificationId") or "sp-a2", "gpu": role.get("allocatedQuantity", 2),
                   "ip": self.pool_ip[pname]}
            self.jobs.insert(0, new)
            return {"code": "-1", "msg": "网关响应超时"}
        if path == "/submitWork/addWorkTask":
            self.calls.append((path, q, body))
            if path in self.fail:
                return {"code": "-1", "msg": self.fail[path]}
            if hdr.get("Authorization") not in self.tokens:
                return {"code": "-2", "msg": "令牌失效"}
            role = body["taskRoleAddDTOList"][0]
            self.n_new += 1
            pname = next(k for k, v in self.pool_map.items() if v == body["poolId"])
            new = {"id": f"n{self.n_new}", "taskName": body["taskName"], "poolName": pname,
                   "createTime": f"2026-11-06 0{self.n_new}:00:00", "runningCount": 0,
                   "port": str(role["taskHostPortAddDTOList"][0]["hostPort"]), "image": role["imageName"],
                   "spec": role.get("specificationId") or "sp-a2", "gpu": role.get("allocatedQuantity", 2),
                   "ip": self.pool_ip[pname]}
            self.jobs.insert(0, new)
            self.pending.append([1, new, 1])
            return {"code": "0", "data": {"id": new["id"]}}
        if path == "/workManage/clone":
            self.calls.append((path, q, body))
            if hdr.get("Authorization") not in self.tokens:
                return {"code": "-2", "msg": "令牌失效"}
            j = next(x for x in self.jobs if x["id"] == q.get("id"))
            return {"code": "0", "data": _clone(j["taskName"], int(j["port"]), self.pool_map[j["poolName"]],
                                                gpus=j.get("gpu", 2), spec=j.get("spec", "sp-b2"), image=j["image"])}
        if path.startswith("/workManage/getWorkTaskInfo/"):
            self.calls.append((path, q, body))
            if path in self.fail:
                return {"code": "-1", "msg": self.fail[path]}
            if hdr.get("Authorization") not in self.tokens:
                return {"code": "-2", "msg": "令牌失效"}
            self._advance_pending()
            jid = path.rsplit("/", 1)[1]
            j = next((x for x in self.jobs if x["id"] == jid), None)
            if j is None:
                return {"code": "0", "data": {"workTaskRoleVOList": []}}
            st = j.get("status") or ("1" if int(j.get("runningCount") or 0) >= 1 else "5")
            return {"code": "0", "data": {"workTaskRoleVOList": [{
                "id": "r-" + j["id"], "imageName": j["image"], "ipAddress": j.get("ip") or self.pool_ip[j["poolName"]],
                "portMap": {"22": str(j["port"])}, "port": "8081", "cpuCoreNumber": 16, "memory": 120,
                "hardDisk": 500, "gpuTotal": j.get("gpu", 2), "status": st, "containerId": "c-" + j["id"],
            }]}}
        return super().api(method, path, q, body, hdr)


class GrabSchedulerClockTest(SmallTest):
    def setUp(self):
        from labmon import util

        self.clock = self.enterContext(util.freeze_clock(T0))
        self.enterContext(mock.patch.object(SV.LS, "primary", return_value=True))

    def test_scm_streak_still_trips_and_honors_pause(self):
        task = dict(status="waiting")
        for i, delay in enumerate((120, 300), 1):
            self.assertEqual(FG.apply_task_error_streak(task, "提交失败", T0), (False, i))
            self.assertEqual(task["next_retry_at"], T0 + delay)
        self.assertEqual(FG.apply_task_error_streak(task, "暂时失败", T0, count_error=False), (False, 2))
        paused = dict(task, pause_requested=True)
        self.assertEqual(FG.apply_task_error_streak(paused, "提交失败", T0), (False, 3))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(FG.apply_task_error_streak(task, "提交失败", T0), (True, 3))
        self.assertEqual((task["status"], task["next_retry_at"]), ("tripped", None))

    def test_slow_scm_checks_colab_with_current_time(self):
        import threading

        for elapsed, next_scm, ticks, wait in (
            (20, T0 + 60, [T0 + 20], 40),
            (10, T0 + 60, [], 5),
            (20, T0, [T0 + 20], 5),
            (13, T0, [], 2),
        ):
            with self.subTest(elapsed=elapsed, next_scm=next_scm):
                self.clock.set(T0)
                calls = []

                def scm_tick(now):
                    self.clock.advance(elapsed)
                    return []

                sched = SV._GrabScheduler(
                    threading.Event(), now_fn=self.clock.time,
                    scm_due_fn=mock.Mock(side_effect=[T0, next_scm]), scm_tick_fn=scm_tick,
                    colab_due_fn=lambda now: None if calls else T0 + 15, colab_tick_fn=calls.append,
                )
                remaining = sched.step()
                self.assertEqual(calls, ticks)
                self.assertAlmostEqual(remaining, wait)

    def test_colab_time_counts_toward_scm_deadline_and_retry(self):
        import threading

        for due, elapsed, wait in ((T0 + 15, 10, 5), (T0, 3, 2), (T0, 6, SV._GrabScheduler.MIN_WAIT_S)):
            with self.subTest(due=due, elapsed=elapsed):
                self.clock.set(T0)
                sched = SV._GrabScheduler(
                    threading.Event(), now_fn=self.clock.time,
                    scm_due_fn=lambda now: due, scm_tick_fn=lambda now: [],
                    colab_due_fn=mock.Mock(side_effect=[T0, None]),
                    colab_tick_fn=lambda now: self.clock.advance(elapsed),
                )
                self.assertAlmostEqual(sched.step(), wait)

    def test_grab_notifications_not_forwarded_twice(self):
        for name in ("probe_session", "session_notices", "auto_relogin_tick", "auto_renew_tick", "auto_recover_tick"):
            self.enterContext(mock.patch.object(FO, name, return_value=[]))
        for obj, name, result in (
            (FO, "op", {}), (FO.DP, "restarting", False), (FO.LS, "ident", "board"),
            (FO, "log_events", None), (FO, "_recover_orphaned_grab", []), (FO.FG, "expire_due_tasks", []),
            (FO, "_grab_ready_cands", None),
        ):
            self.enterContext(mock.patch.object(obj, name, return_value=result))
        send = self.enterContext(mock.patch.object(FO, "notify"))
        with mock.patch.object(FG, "check_lease_owner", return_value=(True, [{}])):
            forwarded = FO.auto_tick(cfg={"enabled": True})
        self.assertFalse(forwarded)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["cat"], "fleet_ops")
        self.assertIn("主备切换", send.call_args.args[0][0])

    def test_grab_pool_failure_only_notifies_once(self):
        for name in ("probe_session", "session_notices", "auto_relogin_tick", "auto_renew_tick", "auto_recover_tick"):
            self.enterContext(mock.patch.object(FO, name, return_value=[]))
        task = {"id": "demo", "status": "waiting"}
        st = {"tasks": [task], "settings": {}, "error_streak": FG.MAX_ERR_STREAK - 1}
        cli = mock.Mock()
        cli.pools.side_effect = OSError("/synthetic/private")
        self.enterContext(mock.patch.dict(FO.SESS, cli=cli, at=T0))
        self.enterContext(mock.patch.object(FG, "edit_state", side_effect=lambda fn: fn(st)))
        for obj, name, result in (
            (FO, "op", {}), (FO.DP, "restarting", False), (FO.LS, "ident", "board"),
            (FO, "log_events", None), (FO, "_recover_orphaned_grab", []), (FG, "expire_due_tasks", []),
            (FG, "check_lease_owner", (False, [])), (FO, "_grab_ready_cands", (st, [task], {})),
            (FO, "session", {"logged_in": True, "state": "ok"}), (FO, "_active_slots", ([], {}, {})),
            (FO, "boot", {}), (FO, "busy", {}), (P, "token_exp", None), (FG, "next_check_at", T0 + 60),
            (FG, "apply_poll_next_check", None),
        ):
            self.enterContext(mock.patch.object(obj, name, return_value=result))
        with mock.patch.object(FO, "notify") as send:
            self.assertFalse(FO.auto_tick(cfg={"enabled": True}))
        self.assertEqual(task["status"], "tripped")
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["cat"], "fleet_ops")
        self.assertIn("已自动暂停 1 项", send.call_args.args[0][0])
        self.assertNotIn("private", str(send.call_args))

    def test_both_schedulers_recover_before_grab(self):
        import threading
        calls = []
        for name in ("probe_session", "session_notices", "auto_relogin_tick", "auto_renew_tick"):
            self.enterContext(mock.patch.object(FO, name, return_value=[]))
        self.enterContext(mock.patch.object(SV, "snapshot", return_value={}))
        self.enterContext(mock.patch.object(FO, "next_recover_due_at", return_value=T0))
        for name in ("auto_grab_tick", "auto_recover_tick"):
            def capture(*args, tick=name, **kwargs):
                calls.append(tick)
                return []
            self.enterContext(mock.patch.object(FO, name, side_effect=capture))
        FO.auto_tick(cfg={"auto_recover": True})
        SV._GrabScheduler(threading.Event(), now_fn=lambda: T0, scm_due_fn=lambda _: T0,
                          colab_due_fn=lambda _: None).step()
        self.assertEqual(calls, ["auto_recover_tick", "auto_grab_tick"] * 2)

    def test_auto_tick_resamples_after_relogin_unless_time_is_explicit(self):
        for name in ("probe_session", "session_notices", "auto_renew_tick", "auto_recover_tick"):
            self.enterContext(mock.patch.object(FO, name, return_value=[]))
        self.enterContext(mock.patch.object(FO, "auto_relogin_tick", side_effect=lambda *a, **kw: self.clock.advance(20)))
        with mock.patch.object(FO, "auto_grab_tick", return_value=[]) as grab:
            FO.auto_tick(cfg={"enabled": True})
            self.assertIsNone(grab.call_args.kwargs["t"])
            FO.auto_tick(cfg={"enabled": True}, t=T0)
            self.assertEqual(grab.call_args.kwargs["t"], T0)


class _GrabBase(MediumTest):
    def setUp(self):
        self.d = isolated(self, lan="on").resolve()
        self.plat = GrabPlat()
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        FO.SESS.update(cli=None, at=None, user=None, tried=True)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, tried=False))
        self._seed_local_state()

    def _cfg(self, *, public_max: int | None = 2, private_max: int | None = 4, extra_servers: list[dict] | None = None) -> dict:
        srvs = [
            {"id": "22-15151", "holder": "ALICE", "job": "ALICE", "ssh": "root@198.51.100.22", "port": 15151, "pool": POOL_B},
            {"id": "21-15152", "holder": "CAROL", "job": "CAROL", "ssh": "root@198.51.100.21", "port": 15152, "pool": POOL_PRIV},
        ]
        if extra_servers:
            srvs.extend(extra_servers)
        return fleet_cfg(
            private_pools=[POOL_PRIV], public_max=public_max, private_max=private_max,
            platform=self.plat.url, platform_user="u",
            keepalive_cmd="KA_CALLER=labmon-fleet bash /x/ka.sh",
            servers=srvs,
        )

    def _seed_local_state(self):
        save_json(F.state_file("people.json"), {
            "ALICE": {"image": REG + "ubuntu:aa", "run_cmd": RUN, "src": "manual"},
            "BOB": {"image": REG + "ubuntu:bb", "run_cmd": RUN, "src": "manual"},
            "CAROL": {"image": REG + "ubuntu:bb", "run_cmd": RUN, "src": "manual"},
        })
        save_json(F.state_file("boot.json"), {
            "22-15151": {
                "holder": "ALICE", "job": "ALICE", "job_id": "j-alice", "pool": POOL_B,
                "ip": "192.0.2.22", "ports": {"22": "15151"}, "gpu": 2,
                "clone": _clone("ALICE", 15151, "p-pub-b", gpus=2, spec="sp-b2"), "clone_job": "j-alice",
            },
            "21-15152": {
                "holder": "CAROL", "job": "CAROL", "job_id": "j-priv", "pool": POOL_PRIV,
                "ip": "192.0.2.21", "ports": {"22": "15152"}, "gpu": 2,
                "clone": _clone("CAROL", 15152, "p-priv", gpus=2, spec="sp-p2"), "clone_job": "j-priv",
            },
        })
        save_json(F.state_file("pools.json"), {
            "t": round(T0),
            "pools": {
                POOL_PRIV: {"id": "p-priv", "hosts": ["192.0.2.21"], "specs": self.plat.specs["p-priv"]},
                POOL_B: {"id": "p-pub-b", "hosts": ["192.0.2.22"], "specs": self.plat.specs["p-pub-b"]},
                POOL_A: {"id": "p-pub-a", "hosts": ["192.0.2.23"], "specs": self.plat.specs["p-pub-a"]},
            },
            "volumes": [{"path": "/nfs/x", "name": "x"}],
            "images": {"grp/ubuntu": [REG + "ubuntu:aa", REG + "ubuntu:bb"]},
        })

    def _seed_pool_a_tpl(self, holder: str = "BOB") -> None:
        b = FO.boot()
        b["23-tpl"] = {"holder": holder, "job": holder, "pool": POOL_A,
                       "clone": _clone(holder, 15160, "p-pub-a", gpus=2, spec="sp-a2")}
        save_json(F.state_file("boot.json"), b)

    def _login(self, now: float = T0) -> P.Client:
        cli = P.Client(self.plat.url)
        cli.token = _jwt_with_exp(now + 40 * 3600)
        cli.user_id = "u1"
        self.plat.tokens.add(cli.token)
        FO.SESS.update(cli=cli, at=round(now), user="u", tried=True)
        FO._mark_session_ok(now)
        return cli

    def _init_op(self, cfg: dict, kind: str = "grab", ids: list[str] | None = None):
        save_json(F.state_file("op.json"), {
            "kind": kind, "active": True, "ids": ids or [], "servers": {},
            "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of(kind, cfg, ids or [])],
        })

    def _fake_hosts(self, timeline: list[str], *, cfg: dict | None = None) -> tuple[dict, dict]:
        state = {"added": [], "removed": [], "mine_added": [], "returned": []}

        def _add(sid, holder, node, port, pool, job):
            timeline.append(f"register:{sid}")
            state["added"].append(sid)
            if cfg is not None and not any(x["id"] == sid for x in cfg["servers"]):
                cfg["servers"].append({"id": sid, "holder": holder, "job": job, "ssh": node, "port": port, "pool": pool})

        hosts = {
            "holder": lambda *a: None,
            "add": _add,
            "remove": lambda sid: (timeline.append(f"retire:{sid}"), state["removed"].append(sid)),
            "add_mine": lambda sid, *a: (timeline.append(f"register_mine:{sid}"), state["mine_added"].append(sid), sid)[-1],
            "return_mine": lambda sid: (timeline.append(f"return_mine:{sid}"), state["returned"].append(sid)),
        }
        return hosts, state


class FleetGrabValidationTest(_GrabBase):
    """1. 创建、预览、幂等去重、设置边界与准入校验。"""

    def test_settings_validation_and_create_when_pool_full(self):
        cfg = self._cfg()
        self.plat.specs["p-pub-a"][0]["quantityAvailable"] = 0
        save_json(F.state_file("pools.json"), {
            "t": round(T0),
            "pools": {POOL_A: {"id": "p-pub-a", "hosts": ["192.0.2.23"], "specs": self.plat.specs["p-pub-a"]}},
        })
        task, created = FG.create_task(cfg, {"request_id": "req-1", "mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self.assertTrue(created)
        self.assertEqual(task["status"], "waiting")
        # 相同 request_id + 同意图幂等返回原任务；不同意图报 409
        same, created2 = FG.create_task(cfg, {"request_id": "req-1", "mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0 + 5)
        self.assertFalse(created2)
        self.assertEqual(same["id"], task["id"])
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"request_id": "req-1", "mode": "migrate", "sid": "22-15151", "target_pool": POOL_PRIV}, account="boss", t=T0 + 6)
        # 设置边界校验：默认 60s、15s 通过、14s/3601s/bool 拒收、固定步进无随机、历史 min_min 只读兼容
        self.assertEqual(FG.DEFAULT_SETTINGS, {"interval_s": 60, "default_wait_h": 48})
        for bad in ({"interval_s": 14}, {"interval_s": 3601}, {"interval_s": True}, {"interval_s": 15.5}):
            with self.assertRaises(FG.GrabError):
                FG.update_settings(bad, t=T0)
        saved_min = FG.update_settings({"interval_s": 15}, account="boss", t=T0)
        self.assertEqual(saved_min, {"interval_s": 15, "default_wait_h": 48})
        saved = FG.update_settings({"interval_s": 120, "default_wait_h": 0}, account="boss", t=T0)
        self.assertEqual(saved, {"interval_s": 120, "default_wait_h": None})
        self.assertEqual(FG.next_check_at(T0, saved), round(T0 + 120))
        self.assertEqual(FG.normalize_grab_settings({"min_min": 3, "max_min": 7, "default_wait_h": 24}), {"interval_s": 180, "default_wait_h": 24})
        self.assertEqual(FG.normalize_grab_settings({"min_min": 0.1}), {"interval_s": 15, "default_wait_h": 48})

    def test_reject_ineligible_sources_and_multi_role_and_dup_sid(self):
        cfg = self._cfg(extra_servers=[
            {"id": "22-15159", "holder": "BOB", "job": "BOB", "ssh": "root@198.51.100.22", "port": 15159,
             "pool": POOL_B, "borrow_since": "2026-11-05 10:00", "borrow_until": "2026-11-07 10:00"},
        ])
        # 同池拒绝
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_B}, t=T0)
        # 借用中拒绝
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15159", "target_pool": POOL_A}, t=T0)
        # 空位补开拒绝 force_ack
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "force_ack": True}, t=T0)
        # 多角色模板拒绝
        b = FO.boot()
        b["22-15151"]["clone"] = _clone("ALICE", 15151, "p-pub-b", gpus=2, multi_role=True)
        save_json(F.state_file("boot.json"), b)
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, t=T0)
        # 恢复单角色后创建并拦截同 sid 重复挂起
        b["22-15151"]["clone"] = _clone("ALICE", 15151, "p-pub-b", gpus=2, multi_role=False)
        save_json(F.state_file("boot.json"), b)
        FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, t=T0)
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_PRIV}, t=T0)

    def test_reject_promoted_or_shared_pool_member_and_preview_quota(self):
        (self.d / "hosts.toml").write_text(
            '[[hosts]]\nid = "22-15151"\nssh = "root@198.51.100.22"\nport = 15151\nplatform_kind = "scm"\n'
            'data_root = "/data/labmon"\nworker_home = "/data/labmon/labmon"\n\n'
            '[pools.main]\nlabel = "共有池"\nhosts = ["22-15151"]\nmembers = ["*"]\n',
            encoding="utf-8",
        )
        cfg = self._cfg()
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, t=T0)
        # 普通专用机预览迁公用池：跨配额类别绝不扣旧
        pv = FG.preview_task(cfg, {"mode": "migrate", "sid": "21-15152", "target_pool": POOL_A}, t=T0)
        self.assertEqual(pv["quota"]["deduct"], 0)
        self.assertFalse(pv["quota"]["ok"])
        self.assertEqual(pv["template_source"], "source_clone")


class FleetGrabPollAndSpecTest(_GrabBase):
    """2. 共享随机轻巡检与严格零排队规格校验。"""

    def test_zero_tasks_zero_calls_and_shared_single_pools_for_10_tasks(self):
        cfg = self._cfg()
        self._seed_pool_a_tpl()
        self._login(T0)
        self.plat.calls.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0, human=lambda: None)
        self.assertEqual(self.plat.calls, [])

        # 创建 10 个 open 任务等待 POOL_A 与 POOL_B（都满卡）
        self.plat.specs["p-pub-a"][0]["quantityAvailable"] = 0
        for i in range(10):
            FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A if i % 2 == 0 else POOL_B, "gpus": 2},
                           t=T0, rng=random.Random(1))
        st0 = FG.load_state()
        due_t = float(st0["next_check_at"])
        # 未到 next_check_at 时刷新/重跑绝不连刷
        FO.auto_grab_tick(cfg, hosts=[], t=due_t - 5, human=lambda: None)
        self.assertEqual(self.plat.calls, [])
        # 到时仅发 1 次 pools()，0 次 specs()
        FO.auto_grab_tick(cfg, hosts=[], t=due_t, human=lambda: None, rng=random.Random(2))
        paths = [c[0] for c in self.plat.calls]
        self.assertEqual(paths, ["/submitWork/getResourcePool/1"])
        self.assertGreater(FG.load_state()["next_check_at"], due_t)

    def test_strict_spec_queue_num_and_multi_spec_no_sum_and_no_refetch(self):
        cfg = self._cfg(public_max=6)
        self._seed_pool_a_tpl()
        self._login(T0)
        # 两个规格各空 2 卡，申请 4 卡绝不提交
        self.plat.specs["p-pub-a"] = [
            {"specificationId": "s1", "specificationName": "2 卡 A", "quantityAvailable": 2, "specificationAmount": 2, "isSchedule": 0, "queueNum": 0},
            {"specificationId": "s2", "specificationName": "2 卡 B", "quantityAvailable": 2, "specificationAmount": 2, "isSchedule": 0, "queueNum": 0},
        ]
        t4, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 4}, t=T0, rng=random.Random(1))
        due = float(FG.load_state()["next_check_at"])
        started = []
        self.plat.calls.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=due, start_fn=lambda *a, **kw: started.append((a, kw)), human=lambda: None, rng=random.Random(3))
        self.assertEqual(started, [])
        self.assertEqual([c[0] for c in self.plat.calls], ["/submitWork/getResourcePool/1"])

        # 单规格空 4 卡但 queueNum=1 或缺失 queueNum 或 isSchedule=False 均拒绝
        for bad_sp in (
            {"specificationId": "s4", "quantityAvailable": 4, "specificationAmount": 4, "isSchedule": 0, "queueNum": 1},
            {"specificationId": "s4", "quantityAvailable": 4, "specificationAmount": 4, "isSchedule": 0},
            {"specificationId": "s4", "quantityAvailable": 4, "specificationAmount": 4, "isSchedule": False, "queueNum": 0},
        ):
            ok, _ = FB.check_spec([bad_sp], "s4", gpus=4, strict=True, require_zero_queue=True)
            self.assertFalse(ok)
        # specs() 返回空列表时也不允许二次调 pools()
        self.plat.specs["p-pub-a"] = [{"specificationId": "s4", "quantityAvailable": 4, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]
        self.plat.specs_raw = []
        self.plat.calls.clear()
        FG.edit_state(lambda d: d.update(next_check_at=round(due + 100), pool_cool={}))
        FO.auto_grab_tick(cfg, hosts=[], t=due + 100, start_fn=lambda *a, **kw: started.append((a, kw)), human=lambda: None)
        self.assertEqual([c[0] for c in self.plat.calls].count("/submitWork/getResourcePool/1"), 1)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][1]["task_id"], t4["id"])


class FleetGrabTemplateAndQuotaTest(_GrabBase):
    """3. 跨池模板重建与配额净增量隔离。"""

    def test_resolve_target_base_without_template_and_no_other_holder_leak(self):
        cfg = self._cfg()
        src = _clone("ALICE", 15151, "p-pub-b", gpus=2, spec="sp-b2", image=REG + "ubuntu:aa", env={"ALICE_KEY": "1"})
        # 场景 A：目标池无 boot.json 模板，从源机重建并覆写 poolId
        base, src_kind, err = FB.resolve_target_base(cfg, target_pool=POOL_A, target_pool_id="p-pub-a",
                                                     source_clone=src, holder="ALICE", target_spec="sp-a2")
        self.assertIsNone(err)
        self.assertEqual(src_kind, "source_clone")
        self.assertEqual(base["poolId"], "p-pub-a")
        body = P.submit_body(FB.compose(base, "ALICE-2", REG + "ubuntu:aa", RUN, 15155, spec="sp-a2", gpus=2, pool_id="p-pub-a"))
        self.assertEqual(body["poolId"], "p-pub-a")
        self.assertEqual(body["taskRoleAddDTOList"][0]["poolId"], "p-pub-a")
        self.assertEqual(body["taskRoleAddDTOList"][0]["allocatedQuantity"], 2)

        # 场景 B：目标池已有 BOB 模板，迁移 ALICE 绝不继承 BOB 镜像与私有环境
        b = FO.boot()
        b["23-15160"] = {"holder": "BOB", "job": "BOB", "pool": POOL_A,
                         "clone": _clone("BOB", 15160, "p-pub-a", gpus=1, spec="sp-a2", image=REG + "ubuntu:bb", env={"BOB_SECRET": "x"})}
        save_json(F.state_file("boot.json"), b)
        base2, src_kind2, err2 = FB.resolve_target_base(cfg, target_pool=POOL_A, target_pool_id="p-pub-a",
                                                        source_clone=src, holder="ALICE", target_spec="sp-a2")
        self.assertIsNone(err2)
        self.assertEqual(src_kind2, "target_pool")
        self.assertEqual(FB.image_of({"clone": base2}), REG + "ubuntu:aa")
        self.assertEqual(base2.get("envMap"), {"ALICE_KEY": "1"})

    def test_quota_net_delta_same_class_only_and_no_fallback_deduct(self):
        cfg = self._cfg(public_max=2)
        cli = self._login(T0)
        inv = P.job_inventory(cli, max_pages=2)
        # 同配额类别（POOL_B -> POOL_A，公用上限 2 卡，旧机 j-alice 占 2 卡）放行
        FO._enforce_pool_quota(cli, cfg, POOL_A, 2, jobs=inv,
                               replacement={"old_jid": "j-alice", "old_pool": POOL_B, "old_gpus": 2})
        # 跨配额类别（POOL_PRIV -> POOL_A，公用上限已满 2 卡）绝不扣旧直接拒绝
        with self.assertRaises(P.PlatformError):
            FO._enforce_pool_quota(cli, cfg, POOL_A, 2, jobs=inv,
                                   replacement={"old_jid": "j-priv", "old_pool": POOL_PRIV, "old_gpus": 2})
        # 旧作业不在活跃集时绝不用兜底扣旧
        with self.assertRaises(P.PlatformError):
            FO._enforce_pool_quota(cli, cfg, POOL_A, 2, jobs=inv,
                                   replacement={"old_jid": "j-missing", "old_pool": POOL_B, "old_gpus": 2})


class FleetGrabExecutionAndFaultTest(_GrabBase):
    """4/5/6. 先开后停完整闭环、实验风险保护与异常故障注入。"""

    def test_make_before_break_migrate_and_open_complete_order(self):
        cfg = self._cfg(public_max=2)
        cli = self._login(T0)
        task, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self._init_op(cfg, "grab", ["22-15151"])
        timeline: list[str] = []
        hosts, hst = self._fake_hosts(timeline)
        orig_submit, orig_stop = cli.submit, cli.stop
        cli.submit = lambda c: (timeline.append("submit_new"), orig_submit(c))[-1]
        cli.stop = lambda jid: (timeline.append(f"stop_old:{jid}"), orig_stop(jid))[-1]

        def fake_ssh(s, cmd, **kw):
            timeline.append(f"ssh:{s['id']}:{'ka' if 'ka' in cmd else 'ping'}")
            return (0, "ok", "")

        with mock.patch.object(F, "ka_start", side_effect=lambda s, *a: (timeline.append(f"service:{s['id']}"), ("ok", "started"))[-1]):
            FO.run_grab(cfg, cli, task["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("keepalive", ""),
                        ssh_fn=fake_ssh, forget_fn=lambda s: None, tcp=lambda n, p: False, hosts=hosts,
                        notify_fn=lambda msgs, **kw: None, t=T0 + 60)

        after = next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])
        self.assertEqual(after["status"], "done")
        self.assertEqual(hst["added"], ["23-15151"])
        self.assertEqual(hst["removed"], ["22-15151"])
        # 严格校验调用顺序：submit < ssh < register < service < stop_old < retire
        idx = {k: next(i for i, v in enumerate(timeline) if v.startswith(k)) for k in ("submit_new", "ssh:23-15151", "register:23-15151", "service:23-15151", "stop_old:j-alice", "retire:22-15151")}
        self.assertTrue(idx["submit_new"] < idx["ssh:23-15151"] < idx["register:23-15151"] < idx["service:23-15151"] < idx["stop_old:j-alice"] < idx["retire:22-15151"])
        self.assertTrue((FO.boot().get("22-15151") or {}).get("dropped"))

        # 空位补开模式闭环
        cfg2 = self._cfg(public_max=6)
        t_open, _ = FG.create_task(cfg2, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 100)
        self._init_op(cfg2, "grab", [])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg2, cli, t_open["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=fake_ssh, forget_fn=lambda s: None, tcp=lambda n, p: False, hosts=hosts,
                        notify_fn=lambda msgs, **kw: None, t=T0 + 120)
        after_open = next(x for x in FG.load_state()["tasks"] if x["id"] == t_open["id"])
        self.assertEqual(after_open["status"], "done")

    def test_busy_experiment_skips_once_and_force_ack_audits_and_proceeds(self):
        cfg = self._cfg(public_max=2)
        cli = self._login(T0)
        t_safe, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "force_ack": False}, account="boss", t=T0)
        notified: list[list[str]] = []
        for step in range(2):
            self._init_op(cfg, "grab", ["22-15151"])
            FO.run_grab(cfg, cli, t_safe["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("job", "train.py"),
                        tcp=lambda n, p: False, notify_fn=lambda msgs, **kw: notified.append(msgs), t=T0 + step * 60)
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t_safe["id"])
        self.assertEqual(cur["status"], "waiting")
        self.assertEqual(cur["err_count"], 0)
        self.assertEqual(len(notified), 1)

        # 取消后改用 force_ack=True 放行强停并写审计事件
        FG.cancel_task(t_safe["id"], account="boss", t=T0 + 130)
        t_force, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "force_ack": True}, account="boss", t=T0 + 140)
        self._init_op(cfg, "grab", ["22-15151"])
        hosts, _ = self._fake_hosts([])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, t_force["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("job", "train.py"),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None, tcp=lambda n, p: False,
                        hosts=hosts, notify_fn=lambda msgs, **kw: None, t=T0 + 150)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_force["id"])["status"], "done")
        evs = records()
        self.assertTrue(any(e.get("kind") == "grab_force_ack" for e in evs))

    def test_fault_injection_ssh_fail_and_submit_lost_and_stop_old_fail_resolve(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        hosts, hst = self._fake_hosts([])

        # 故障 A：新机 SSH 超时 → 绝不停旧，进 needs_reconcile 硬熔断，拒绝草率 cancel
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self._init_op(cfg, "grab", ["22-15151"])
        FO.run_grab(cfg, cli, t1["id"], pace=0, poll=0, ssh_poll=0, ssh_wait_s=0, probe=lambda sid, **kw: ("idle", ""),
                    ssh_fn=lambda s, cmd, **kw: (255, "", "refused"), forget_fn=lambda s: None,
                    tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda msgs, **kw: None, t=T0 + 10)
        st1 = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        self.assertEqual(st1["status"], "needs_reconcile")
        self.assertEqual(hst["removed"], [])
        self.assertEqual(next(j for j in self.plat.jobs if j["id"] == "j-alice")["runningCount"], 1)
        with self.assertRaises(FG.GrabError):
            FG.cancel_task(t1["id"], account="boss", t=T0 + 15)
        # 只读核对并手工关闭
        self._init_op(cfg, "grab_reconcile", ["22-15151"])
        FO.run_grab_reconcile(cfg, cli, t1["id"], pace=0, t=T0 + 20)
        FO.start_grab_resolve(cfg, t1["id"], "mark_cleaned", account="boss")
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])["status"], "cancelled")

        # 故障 B：停旧失败 → 进 cleanup_failed 保留双机，通过 resolve(retry_stop_old) 完成善后
        self.plat.fail["/workManage/stop"] = "平台停机接口报错"
        hosts_b, hst_b = self._fake_hosts([], cfg=cfg)
        t2, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0 + 30)
        self._init_op(cfg, "grab", ["22-15151"])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, t2["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts_b, notify_fn=lambda msgs, **kw: None, t=T0 + 40)
        st2 = next(x for x in FG.load_state()["tasks"] if x["id"] == t2["id"])
        self.assertEqual(st2["status"], "cleanup_failed")
        self.assertEqual(hst_b["removed"], [])
        self.plat.fail.pop("/workManage/stop")
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, t2["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                            hosts=hosts_b, t=T0 + 50)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t2["id"])["status"], "done")
        self.assertEqual(hst_b["removed"], ["22-15151"])

    def test_submit_response_lost_no_resubmit_and_recheck_busy_keeps_both(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        hosts, hst = self._fake_hosts([])

        # 故障 C：提交已发出但网络响应丢失 → submit_sent=True 进 needs_reconcile，再次调 run_grab 绝不重提
        t_lost, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self._init_op(cfg, "grab", ["22-15151"])
        orig_submit = cli.submit
        submits = []

        def _drop_submit(c):
            submits.append(c)
            orig_submit(c)
            raise P.TransientError("响应丢失")

        cli.submit = _drop_submit
        FO.run_grab(cfg, cli, t_lost["id"], pace=0, poll=0, probe=lambda sid, **kw: ("idle", ""),
                    tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 10)
        st_lost = next(x for x in FG.load_state()["tasks"] if x["id"] == t_lost["id"])
        self.assertEqual(st_lost["status"], "needs_reconcile")
        self.assertTrue(st_lost["attempt"]["submit_sent"])
        self._init_op(cfg, "grab", ["22-15151"])
        FO.run_grab(cfg, cli, t_lost["id"], pace=0, poll=0, probe=lambda sid, **kw: ("idle", ""),
                    tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 20)
        self.assertEqual(len(submits), 1)
        cli.submit = orig_submit
        FO.start_grab_resolve(cfg, t_lost["id"], "mark_cleaned", account="boss")

        # 故障 D：提交前旧机空闲，停旧前第二次复核发现旧机新跑起实验且无强停授权 → 绝不停旧，转 cleanup_failed
        t_rc, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "force_ack": False}, account="boss", t=T0 + 30)
        self._init_op(cfg, "grab", ["22-15151"])
        probe_seq = iter([("idle", ""), ("idle", ""), ("job", "new_exp.py")])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, t_rc["id"], pace=0, poll=0, ssh_poll=0,
                        probe=lambda sid, **kw: next(probe_seq, ("job", "new_exp.py")),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 40)
        st_rc = next(x for x in FG.load_state()["tasks"] if x["id"] == t_rc["id"])
        self.assertEqual(st_rc["status"], "cleanup_failed")
        self.assertEqual(hst["removed"], [])

    def test_trip_after_3_errors_expire_and_lease_failover_pause(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        b = FO.boot()
        b["23-tpl"] = {"holder": "BOB", "job": "BOB", "pool": POOL_A, "clone": _clone("BOB", 15160, "p-pub-a", gpus=2, spec="sp-a2")}
        save_json(F.state_file("boot.json"), b)
        # 连续 3 次非满卡 Refused 熔断为 tripped
        self.plat.fail["/submitWork/addWorkTask"] = "临时拒绝"
        t_err, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0)
        for i in range(3):
            self._init_op(cfg, "grab", [])
            FO.run_grab(cfg, cli, t_err["id"], pace=0, poll=0, tcp=lambda n, p: False, notify_fn=lambda m, **kw: None, t=T0 + i * 10)
        st_err = next(x for x in FG.load_state()["tasks"] if x["id"] == t_err["id"])
        self.assertEqual(st_err["status"], "tripped")
        self.assertEqual(st_err["err_count"], 3)
        self.plat.fail.pop("/submitWork/addWorkTask")

        # 守候超时自动置 expired
        t_exp, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "wait_h": 1}, account="boss", t=T0)
        msgs = FO.auto_grab_tick(cfg, hosts=[], t=T0 + 3601, notify_fn=lambda m, **kw: None)
        self.assertTrue(any(t_exp["id"] in m for m in msgs))
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_exp["id"])["status"], "expired")

        # 主备切换检测到 lease_owner 变更自动暂停活跃任务并告警
        t_sw, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 4000)
        FG.edit_state(lambda d: d.update(lease_owner="old-primary-node"))
        sw_msgs = FO.auto_grab_tick(cfg, hosts=[], t=T0 + 4010, notify_fn=lambda m, **kw: None)
        self.assertTrue(any("主备切换" in m for m in sw_msgs))
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_sw["id"])["status"], "paused")

        # grab.json 损坏时拒绝覆盖并停止巡检
        F.state_file(FG.STATE_FILE).write_text("{corrupt", encoding="utf-8")
        bad_msgs = FO.auto_grab_tick(cfg, hosts=[], t=T0 + 4020, notify_fn=lambda m, **kw: None)
        self.assertTrue(any("损坏" in m for m in bad_msgs))
        self.assertEqual(F.state_file(FG.STATE_FILE).read_text(encoding="utf-8"), "{corrupt")


class FleetGrabReviewRegressionsTest(_GrabBase):
    """8. PR #1101 首轮审查 6 项回归测试（P1×2 + P2×4）。"""

    def test_retry_stop_old_enforces_full_safety_checks(self):
        from labmon import borrow as B
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        hosts, hst = self._fake_hosts([], cfg=cfg)
        self.plat.fail["/workManage/stop"] = "停机接口临时报错"
        task, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "force_ack": False}, account="boss", t=T0)
        self._init_op(cfg, "grab", ["22-15151"])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, task["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 10)
        self.plat.fail.pop("/workManage/stop")
        stops = []
        orig_stop = cli.stop
        cli.stop = lambda jid: (stops.append(jid), orig_stop(jid))[-1]
        # 1) 旧机此时正在跑实验且未授强停 → 阻断，保留 cleanup_failed，绝不调用 cli.stop
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, task["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("job", "train.py"), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                            hosts=hosts, t=T0 + 20)
        self.assertEqual(stops, [])
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])["status"], "cleanup_failed")
        # 2) 新机 SSH 不可达 → 阻断防双空
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, task["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (255, "", "down"),
                            hosts=hosts, t=T0 + 25)
        self.assertEqual(stops, [])
        # 3) 源机进入归还借用中 → 阻断
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        with mock.patch.object(B, "is_returning", return_value=True):
            FO.run_grab_resolve(cfg, cli, task["id"], "retry_stop_old", pace=0, poll=0,
                                probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                                hosts=hosts, t=T0 + 28)
        self.assertEqual(stops, [])
        # 4) 全部条件满足 → 正常停旧并闭环
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, task["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                            hosts=hosts, t=T0 + 30)
        self.assertEqual(stops, ["j-alice"])
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])["status"], "done")
        self.assertEqual(hst["removed"], ["22-15151"])

    def test_same_node_crash_recovers_orphaned_tasks(self):
        cfg = self._cfg(public_max=4)
        self._seed_pool_a_tpl()
        self._login(T0)
        # 两个同节点崩溃遗留任务：t_run 停在提交前 running；t_sub 已进入 submitting（均无 waiting 任务）
        t_run, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        t_sub, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 1)
        FG.mark_running(t_run["id"], now=T0 + 2)
        FG.mark_running(t_sub["id"], now=T0 + 2)
        FG.mark_submitting(t_sub["id"], now=T0 + 3)
        # 模拟同节点重启前遗留死掉的 op.json（lease_owner 保持同一节点 ID）
        save_json(F.state_file("op.json"), {"kind": "grab", "active": True, "pid": 999999, "ids": ["22-15151"],
                                            "task_id": t_run["id"], "steps": [{"name": "抢卡", "state": "run", "note": None}]})
        notes = []
        msgs = FO.auto_grab_tick(cfg, hosts=[], t=T0 + 100, notify_fn=lambda m, **kw: notes.extend(m))
        by_id = {x["id"]: x for x in FG.load_state()["tasks"]}
        self.assertEqual(by_id[t_run["id"]]["status"], "paused")
        self.assertEqual(by_id[t_sub["id"]]["status"], "needs_reconcile")
        self.assertIsNone(FG.grab_active_for("22-15151"))
        self.assertGreaterEqual(len(msgs), 2)
        self.assertTrue(any("已冻结待核对" in m for m in notes))

        # 验证经 FO.op() 清理死 grab op.json 也能立即恢复孤儿任务
        t_hand, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 110)
        FG.mark_running(t_hand["id"], now=T0 + 111)
        FG.update_task(t_hand["id"], lambda x: (x.update(status="handoff"), x["attempt"].update(submit_sent=True)), now=T0 + 112)
        save_json(F.state_file("op.json"), {"kind": "grab", "active": True, "pid": 999999, "ids": [],
                                            "task_id": t_hand["id"], "steps": [{"name": "抢卡", "state": "run", "note": None}]})
        FO.op()
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_hand["id"])["status"], "needs_reconcile")

    def test_pause_requested_mid_preflight_blocks_submit_atomically(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        hosts, _ = self._fake_hosts([], cfg=cfg)
        task, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self._init_op(cfg, "grab", ["22-15151"])
        submits = []
        F.edit_state("boot.json", lambda b: b[task["sid"]].pop("clone"))
        orig_submit, orig_clone = cli.submit, cli.clone

        def _clone_and_pause(jid):
            # 模拟预检中途管理员点击暂停
            FG.pause_task(task["id"], account="boss", reason="手工紧急暂停", t=T0 + 5)
            return orig_clone(jid)

        cli.clone = _clone_and_pause
        cli.submit = lambda c: (submits.append(c), orig_submit(c))[-1]
        FO.run_grab(cfg, cli, task["id"], pace=0, poll=0, probe=lambda sid, **kw: ("idle", ""),
                    tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 10)
        after = next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])
        self.assertEqual(submits, [])
        self.assertEqual(after["status"], "paused")
        self.assertFalse(after["attempt"]["submit_sent"])
        self.assertFalse(after.get("pause_requested", False))

    def test_auto_grab_passes_created_by_for_self_open_to_me(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        U.add("boss", "admin", "init", person="ALICE")
        b = FO.boot()
        b["23-tpl"] = {"holder": "ALICE", "job": "ALICE", "pool": POOL_A, "clone": _clone("ALICE", 15160, "p-pub-a", gpus=2, spec="sp-a2")}
        save_json(F.state_file("boot.json"), b)
        task, _ = FG.create_task(cfg, {"mode": "open", "holder": "ALICE", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0)
        started = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda kind, c, **kw: started.append((kind, kw)),
                          notify_fn=lambda m, **kw: None, rng=random.Random(1), human=lambda: None)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][1].get("account"), "boss")
        # 即使直接调 run_grab 未显式传 account，也能从 task.created_by 兜底判定 to_me=True 并登记自用主机
        hosts, hst = self._fake_hosts([], cfg=cfg)
        self._init_op(cfg, "grab", [])
        with mock.patch.object(FO, "_restore_worker", return_value="worker 已拉起"):
            FO.run_grab(cfg, cli, task["id"], pace=0, poll=0, ssh_poll=0,
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 410)
        after = next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])
        self.assertEqual(after["status"], "done")
        self.assertEqual(len(hst["mine_added"]), 1)
        self.assertEqual(hst["added"], [])

    def test_priority_zero_ranks_highest_in_sorted_waiting_and_view(self):
        cfg = self._cfg(public_max=4)
        self._seed_pool_a_tpl()
        cli = self._login(T0)
        t10, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "priority": 10}, account="boss", t=T0)
        t0, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "priority": 0}, account="boss", t=T0 + 1)
        t50, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "priority": 50}, account="boss", t=T0 + 2)
        st = FG.load_state()
        self.assertEqual([x["id"] for x in FG.sorted_waiting(st)], [t0["id"], t10["id"], t50["id"]])
        self.assertEqual([x["id"] for x in FG.view(cfg, t=T0 + 5)["tasks"]], [t0["id"], t10["id"], t50["id"]])
        picked = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda kind, c, **kw: picked.append(kw["task_id"]),
                          notify_fn=lambda m, **kw: None, rng=random.Random(1), human=lambda: None)
        self.assertEqual(picked, [t0["id"]])

    def test_specs_and_start_errors_notify_on_tripped(self):
        self.plat.coarse_pools = True  # 缺排队字段时才需要规格接口
        cfg = self._cfg(public_max=4)
        self._seed_pool_a_tpl()
        cli = self._login(T0)
        # 1) 目标池 specs() 连续 3 次失败触发 tripped 时发送告警通知
        t_sp, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0)
        self.plat.fail["/submitWork/getResourceSpecification/p-pub-a"] = "规格接口 502"
        notes_sp = []
        for i in range(3):
            FG.edit_state(lambda d: d.update(next_check_at=T0 + i * 1000))
            FG.update_task(t_sp["id"], lambda x: x.update(next_retry_at=None), now=T0 + i * 1000)
            FO.auto_grab_tick(cfg, hosts=[], t=T0 + i * 1000 + 1, client=cli,
                              notify_fn=lambda m, **kw: notes_sp.extend(m), rng=random.Random(i), human=lambda: None)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_sp["id"])["status"], "tripped")
        self.assertTrue(any("已自动暂停" in m and t_sp["id"] in m for m in notes_sp))
        self.plat.fail.pop("/submitWork/getResourceSpecification/p-pub-a")

        # 2) start_fn 连续 3 次非瞬态异常触发 tripped 同样发送告警通知
        t_st, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 4000)
        notes_st = []

        def _boom(*a, **kw):
            raise RuntimeError("非瞬态启动错误")

        for i in range(3):
            FG.edit_state(lambda d: d.update(next_check_at=T0 + 4500 + i * 1000))
            FG.update_task(t_st["id"], lambda x: x.update(next_retry_at=None), now=T0 + 4500 + i * 1000)
            FO.auto_grab_tick(cfg, hosts=[], t=T0 + 4500 + i * 1000 + 1, client=cli, start_fn=_boom,
                              notify_fn=lambda m, **kw: notes_st.extend(m), rng=random.Random(i), human=lambda: None)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_st["id"])["status"], "tripped")
        self.assertTrue(any("已自动暂停" in m and t_st["id"] in m for m in notes_st))


class RecoveryPriorityTest(_GrabBase):
    def setUp(self):
        super().setUp()
        self.cfg = dict(self._cfg(public_max=8, private_max=8), auto_recover=True)
        self._login()
        self.sid = "21-15152"
        FO._check_recover_owner(T0)
        self.starts = []
        F._save_state({self.sid: {"fails": 3, "since": T0 - 300, "down": "offline"}})
        FO._record_recover_backoff(self.sid, T0 - 300, T0 + 59, kind="pool_full", reason="full")

    def tick(self, t=T0 + 60):
        FO.auto_grab_tick(self.cfg, hosts=[], t=t, pace=0,
                          start_fn=lambda *a, **kw: self.starts.append(kw))

    def create(self, *pools, migrate=False):
        spec = {"mode": "migrate", "sid": "22-15151"} if migrate else {"mode": "open", "holder": "BOB", "gpus": 2}
        task, _ = FG.create_task(self.cfg, {**spec, "targets": [{"pool": p} for p in pools]}, t=T0, account="boss")
        return task

    def test_watching_yields_without_polling_or_charging_errors(self):
        self.create(POOL_PRIV, migrate=True)
        self.create(POOL_PRIV)
        FG.edit_state(lambda st: [x.update(err_count=2) for x in st["tasks"]])
        self.tick()
        self.assertFalse(self.starts)
        self.assertFalse(self.plat.calls)
        st = FG.load_state()
        self.assertGreater(st["next_check_at"], T0 + 60)
        for task in st["tasks"]:
            self.assertEqual((task["status"], task["err_count"]), ("waiting", 2))
            self.assertIn("原池", task["last_reason"])

    def test_fault_during_cooldown_skips_only_conflicting_tier(self):
        self.create(POOL_PRIV, POOL_A, migrate=True)
        FO._mark_host_fault(self.sid, T0 - 300, T0)
        FO._cool_recover(self.sid, T0 + 59, 15, "fault")
        F.edit_state("auto_recover.json", lambda d: d.pop("retry"))
        self.tick()
        self.assertEqual([(x["target_pool"], x["matched_tier"]) for x in self.starts], [(POOL_A, 2)])
        self.assertEqual(len(self.plat.calls), 1)

    def test_recovery_return_before_priority_zero_but_after_in_place_recovery(self):
        self.create(POOL_PRIV)
        FG.edit_state(lambda d: d["tasks"][0].update(priority=0))
        task, _ = FG.create_task(self.cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_PRIV},
                                 recovery={"sid": "retired", "original_pool": POOL_PRIV, "job_id": "j-alice"},
                                 t=T0, account="boss")
        self.tick()
        self.assertFalse(self.starts)
        self.assertEqual(FG.view(self.cfg)["tasks"][0]["id"], task["id"])
        FO._clear_recover_host(self.sid)
        self.tick(T0 + 120)
        self.assertEqual([x["task_id"] for x in self.starts], [task["id"]])

    def test_unrelated_poll_failure_does_not_trip_held_task(self):
        held = self.create(POOL_PRIV)
        self.create(POOL_A, migrate=True)
        FG.edit_state(lambda d: d.update(error_streak=FG.MAX_ERR_STREAK - 1))
        self.plat.fail["/submitWork/getResourcePool/1"] = "busy"
        self.tick()
        self.tick()
        self.assertEqual(len(self.plat.calls), 1)
        tasks = FG.load_state()["tasks"]
        self.assertEqual([x["id"] for x in tasks if x["status"] == "waiting"], [held["id"]])
        self.assertIn("原池", tasks[0]["last_reason"])
        self.assertEqual(tasks[1]["status"], "tripped")

    def test_preflight_blocks_until_recovered_or_hard_stopped(self):
        self.create(POOL_PRIV)
        save_json(F.state_file("auto_recover.json"), {})
        self.assertTrue(FO._mark_recover_try(self.sid, T0 - 300, T0))
        self.tick()
        self.assertFalse(self.plat.calls)
        self.assertFalse(self.starts)
        FO._mark_recover_submitting(self.sid, T0 - 300, T0 + 61)
        self.tick(T0 + 120)
        self.assertEqual([x["target_pool"] for x in self.starts], [POOL_PRIV])

    def test_source_down_shortcut_yields_without_polling(self):
        task = self.create(POOL_PRIV, migrate=True)
        ok = FO._try_grab_before_recover(self.cfg, self.cfg["servers"][0], task, FO.SESS["cli"], T0 + 60,
                                          start_fn=lambda *a, **kw: self.fail())
        self.assertFalse(ok)
        self.assertFalse(self.plat.calls)

    def test_released_slot_does_not_hold_pool(self):
        for reason in ("skip", "online", "tried", "paused", "removed", "disabled"):
            with self.subTest(reason=reason):
                self.starts.clear()
                save_json(F.state_file("grab.json"), {})
                self.create(POOL_PRIV)
                self.cfg["auto_recover"] = reason != "disabled"
                slots = self.cfg["servers"]
                if reason == "removed":
                    self.cfg["servers"] = slots[:1]
                save_json(F.state_file("auto_recover.json"), {
                    "retry": {self.sid: {"kind": "pool_full", "since": T0 - 300}},
                    reason: {self.sid: {"submit_sent": True, "since": T0 - 300}}})
                F._save_state({self.sid: {"last": T0} if reason == "online" else
                               {"fails": 3, "since": T0 - 300, "down": "offline"}})
                self.tick()
                self.assertEqual([x["target_pool"] for x in self.starts], [POOL_PRIV])
                self.cfg["servers"] = slots


class FleetGrabConflictAndCapsTest(_GrabBase):
    """7a. 与 auto_recover / auto_renew 冲突避让及真实 _host_entry 能力等价断言。"""

    def test_conflict_coordination_with_auto_renew_and_auto_recover(self):
        cfg = self._cfg(public_max=4)
        cfg.update(auto_recover=True, auto_recover_min=3, auto_renew=True, auto_renew_h=24)
        self._login(T0)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        FG.mark_running(t1["id"], now=T0)
        # 正在执行抢卡时 _check_start 拦截冲突操作，auto_renew 与 auto_recover 避让
        with self.assertRaises(P.PlatformError):
            FO._check_start("off", cfg, ["22-15151"], {})
        save_json(F.state_file("state.json"), {
            "22-15151": {"started": T0 - 6.8 * 86400, "last": T0 - 10, "fails": 0, "sample": {"state": "keepalive", "work": []}},
        })
        started = []
        FO.auto_renew_tick(cfg, hosts=[], t=T0, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(started, [])

        # waiting 状态源机异常停机时：目标池有卡优先抢目标池，无卡则交还 auto_recover 原池保卡
        FG.update_task(t1["id"], lambda x: x.update(status="waiting", attempt=None), now=T0 + 10)
        self.plat.jobs[0]["runningCount"] = 0
        self.plat.jobs[0]["status"] = "5"
        save_json(F.state_file("state.json"), {
            "22-15151": {"started": T0 - 86400, "last": T0 - 600, "fails": 3, "since": T0 - 300, "down": "连不上"},
        })
        FO.auto_recover_tick(cfg, hosts=[], t=T0 + 20, start_fn=lambda kind, c, **kw: started.append((kind, kw)), human=lambda: None)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0], "grab")

    def test_host_entry_upstream_caps_equivalence_for_platform_grab(self):
        from labmon import config as C
        for pname, prof in CAP.CAP_PROFILES.items():
            if prof.cfg.get("ephemeral"):
                continue
            h_cfg = C.host_defaults(dict(prof.cfg))
            c_cfg = CAP.host_caps(h_cfg, pool_map=prof.pool_map)
            entry = O._host_entry(h_cfg, None, None, False, None, self.d, T0, pool_map=prof.pool_map)
            c_snap = CAP.caps_of_entry(entry, pool_map=prof.pool_map)
            self.assertEqual(CAP.supports(c_cfg, "platform_grab"), CAP.supports(c_snap, "platform_grab"), pname)


class FleetGrabRouteAuthTest(MediumTest):
    """7b. HTTP 路由权限隔离（普通用户 403、只读令牌 403、公网无 public_ops 403、内网管理员放行）。"""

    def _start_srv(self, entry: str = "lan") -> str:
        import threading
        srv = SV.Server(("127.0.0.1", 0))
        srv.entry = entry
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def test_http_routes_permissions_and_crud(self):
        d = isolated(self, lan="on")
        (d / "hosts.toml").write_text(
            '[fleet]\nprivate_pools = ["pool-priv"]\npublic_max = 4\n'
            'platform = "http://127.0.0.1:9/"\nplatform_user = "u"\n'
            '[[fleet.servers]]\nid = "22-15151"\nholder = "ALICE"\nssh = "root@198.51.100.22"\nport = 15151\npool = "pool-pub-b"\n',
            encoding="utf-8",
        )
        save_json(F.state_file("people.json"), {"ALICE": {"image": REG + "ubuntu:aa", "run_cmd": RUN}, "BOB": {"image": REG + "ubuntu:bb", "run_cmd": RUN}})
        save_json(F.state_file("boot.json"), {"22-15151": {"holder": "ALICE", "job": "ALICE", "job_id": "j1", "pool": POOL_B, "ip": "192.0.2.22",
                                                           "ports": {"22": "15151"}, "clone": _clone("ALICE", 15151, "p-pub-b")}})
        save_json(F.state_file("pools.json"), {"t": round(T0), "pools": {
            POOL_B: {"id": "p-pub-b", "hosts": ["192.0.2.22"], "specs": [{"specificationId": "s1", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
            POOL_A: {"id": "p-pub-a", "hosts": ["192.0.2.23"], "specs": [{"specificationId": "s2", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
        }})
        U.add("boss", "admin", "init", person="ALICE")
        U.add("member", "user", by="boss", person="BOB")
        tok_admin = make_token("boss", role="admin", scopes=["read", "admin"])
        tok_read = make_token("boss", role="admin", scopes=["read"])
        tok_user = make_token("member", role="user", scopes=["read", "project"])

        with mock.patch.object(SV, "log", lambda msg: None):
            url = self._start_srv("lan")
            self.assertEqual(_http_json(f"{url}/fleet/grab.json", token=tok_user)[0], 403)
            self.assertEqual(_http_json(f"{url}/fleet/grab/create", token=tok_user, body={"mode": "open"})[0], 403)
            self.assertEqual(_http_json(f"{url}/fleet/grab/create", token=tok_read, body={"mode": "open"})[0], 403)
            code, pv = _http_json(f"{url}/fleet/grab/preview", token=tok_admin, body={"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A})
            self.assertEqual(code, 200)
            self.assertEqual(pv["target_pool"], POOL_A)
            code, cr = _http_json(f"{url}/fleet/grab/create", token=tok_admin, body={"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A})
            self.assertEqual(code, 200)
            tid, rev = cr["task"]["id"], cr["task"]["rev"]
            self.assertEqual(_http_json(f"{url}/fleet/grab.json", token=tok_admin)[0], 200)
            self.assertEqual(_http_json(f"{url}/fleet/grab/pause", token=tok_admin, body={"id": tid, "rev": rev + 99})[0], 409)
            self.assertEqual(_http_json(f"{url}/fleet/grab/pause", token=tok_admin, body={"id": tid, "rev": rev})[0], 200)
            self.assertEqual(_http_json(f"{url}/fleet/grab/resume", token=tok_admin, body={"id": tid})[0], 200)
            self.assertEqual(_http_json(f"{url}/fleet/grab/cancel", token=tok_admin, body={"id": tid})[0], 200)

            pub_url = self._start_srv("public")
            self.assertEqual(_http_json(f"{pub_url}/fleet/grab/create", token=tok_admin,
                                        body={"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2})[0], 403)

    def test_http_edit_route_auth_and_standby(self):
        d = isolated(self, lan="on")
        (d / "hosts.toml").write_text(
            '[fleet]\nprivate_pools = ["pool-priv"]\npublic_max = 4\n'
            'platform = "http://127.0.0.1:9/"\nplatform_user = "u"\n'
            '[[fleet.servers]]\nid = "22-15151"\nholder = "ALICE"\nssh = "root@198.51.100.22"\nport = 15151\npool = "pool-pub-b"\n',
            encoding="utf-8",
        )
        save_json(F.state_file("people.json"), {"ALICE": {"image": REG + "ubuntu:aa", "run_cmd": RUN}, "BOB": {"image": REG + "ubuntu:bb", "run_cmd": RUN}})
        save_json(F.state_file("boot.json"), {"22-15151": {"holder": "ALICE", "job": "ALICE", "job_id": "j1", "pool": POOL_B, "ip": "192.0.2.22",
                                                           "ports": {"22": "15151"}, "clone": _clone("ALICE", 15151, "p-pub-b")}})
        save_json(F.state_file("pools.json"), {"t": round(T0), "pools": {
            POOL_B: {"id": "p-pub-b", "hosts": ["192.0.2.22"], "specs": [{"specificationId": "s1", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
            POOL_A: {"id": "p-pub-a", "hosts": ["192.0.2.23"], "specs": [{"specificationId": "s2", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
            POOL_PRIV: {"id": "p-priv", "hosts": ["192.0.2.21"], "specs": [{"specificationId": "s3", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
        }})
        U.add("boss", "admin", "init", person="ALICE")
        U.add("member", "user", by="boss", person="BOB")
        tok_admin = make_token("boss", role="admin", scopes=["read", "admin"])
        tok_read = make_token("boss", role="admin", scopes=["read"])
        tok_user = make_token("member", role="user", scopes=["read", "project"])
        with mock.patch.object(SV, "log", lambda msg: None):
            url, pub_url = self._start_srv("lan"), self._start_srv("public")
            code, cr = _http_json(f"{url}/fleet/grab/create", token=tok_admin, body={"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A})
            self.assertEqual(code, 200)
            tid, rev = cr["task"]["id"], cr["task"]["rev"]
            payload = {"id": tid, "rev": rev, "targets": [{"pool": POOL_PRIV, "spec": "s3"}, {"pool": POOL_A, "spec": ""}], "priority": 5, "force_stop": True}
            self.assertEqual(_http_json(f"{url}/fleet/grab/edit", token=tok_user, body=payload)[0], 403)
            self.assertEqual(_http_json(f"{url}/fleet/grab/edit", token=tok_read, body=payload)[0], 403)
            self.assertEqual(_http_json(f"{pub_url}/fleet/grab/edit", token=tok_admin, body=payload)[0], 403)
            with mock.patch.object(FG.LS, "primary", return_value=False):
                self.assertEqual(_http_json(f"{url}/fleet/grab/edit", token=tok_admin, body=payload)[0], 409)
            code_ok, edited = _http_json(f"{url}/fleet/grab/edit", token=tok_admin, body=payload)
            self.assertEqual((code_ok, edited["task"]["priority"], edited["task"]["force_ack"]), (200, 5, True))
            self.assertEqual([x["pool"] for x in edited["task"]["targets"]], [POOL_PRIV, POOL_A])
            self.assertIn("grab", edited)

    def test_grab_summary_in_fleetops_view_and_corrupt_guard(self):
        d = isolated(self, lan="on")
        (d / "hosts.toml").write_text(
            '[fleet]\nprivate_pools = ["pool-priv"]\npublic_max = 4\n'
            'platform = "http://127.0.0.1:9/"\nplatform_user = "u"\n'
            '[[fleet.servers]]\nid = "22-15151"\nholder = "ALICE"\nssh = "root@198.51.100.22"\nport = 15151\npool = "pool-pub-b"\n',
            encoding="utf-8",
        )
        cfg = F.conf()
        empty_sum = FG.summary()
        self.assertLess(len(json.dumps(empty_sum, ensure_ascii=False).encode("utf-8")), 200)
        self.assertEqual(FO.view(cfg)["grab"], empty_sum)
        save_json(F.state_file("boot.json"), {"22-15151": {"holder": "ALICE", "job": "ALICE", "job_id": "j1", "pool": POOL_B, "ip": "192.0.2.22",
                                                           "ports": {"22": "15151"}, "clone": _clone("ALICE", 15151, "p-pub-b")}})
        save_json(F.state_file("pools.json"), {"t": round(T0), "pools": {
            POOL_B: {"id": "p-pub-b", "hosts": ["192.0.2.22"], "specs": [{"specificationId": "s1", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
            POOL_A: {"id": "p-pub-a", "hosts": ["192.0.2.23"], "specs": [{"specificationId": "s2", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]},
        }})
        task, created = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "priority": 0}, account="boss", t=T0)
        self.assertTrue(created)
        self.assertEqual(task["priority"], 0)
        s = FO.view(cfg)["grab"]
        self.assertEqual(s["counts"]["waiting"], 1)
        self.assertEqual(s["by_sid"]["22-15151"]["id"], task["id"])
        self.assertEqual(s["by_sid"]["22-15151"]["target_pool"], POOL_A)
        F.state_file("grab.json").write_text("{broken json", encoding="utf-8")
        corrupt = FG.summary()
        self.assertIn("corrupt", corrupt)


class FleetGrabMultiTierTest(_GrabBase):
    """9. Issue #1108 多档位优先级目标池（按序探测、首命中即抢、兼容与崩溃恢复）。"""

    def test_validation_preview_and_compat_targets(self):
        cfg = self._cfg(public_max=2, private_max=4)
        # 1) 旧单池写法与单元素 targets 幂等等价
        t1, c1 = FG.create_task(cfg, {"request_id": "mt-1", "mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        t2, c2 = FG.create_task(cfg, {"request_id": "mt-1", "mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A, "spec": ""}]}, account="boss", t=T0 + 1)
        self.assertTrue(c1 and not c2)
        self.assertEqual(t1["id"], t2["id"])
        self.assertEqual(t1["targets"], [{"pool": POOL_A, "spec": ""}])
        self.assertIsNone(t1["matched_target"])
        # 2) 含源池拦截 / 重复池拦截 / 超 5 档拦截
        with self.assertRaises(FG.GrabError):
            FG.validate_task_spec(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_B}]})
        with self.assertRaises(FG.GrabError):
            FG.validate_task_spec(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_A}]})
        with self.assertRaises(FG.GrabError):
            FG.validate_task_spec(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": f"p{i}"} for i in range(6)]})
        # 3) 全档缺模板拦截 vs 至少 1 档有模板放行 + 逐档 target_checks（含跨类别/同类别独立净配额）
        pv_bad = FG.preview_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 2}, t=T0)
        self.assertFalse(pv_bad["can_create"])
        self.assertFalse(pv_bad["target_checks"][0]["template_ok"])
        with self.assertRaises(FG.GrabError):
            FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 2}, account="boss", t=T0)
        pv_mix = FG.preview_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, t=T0)
        self.assertTrue(pv_mix["can_create"])
        self.assertEqual(len(pv_mix["target_checks"]), 2)
        self.assertFalse(pv_mix["target_checks"][0]["template_ok"])
        self.assertTrue(pv_mix["target_checks"][1]["template_ok"] and pv_mix["target_checks"][1]["ok"])
        self.assertEqual(pv_mix["target_checks"][1]["resolved_spec"], "sp-p2")
        # 4) 迁移模式逐档配额独立核算：22-15151(公用2卡) -> [POOL_A(同类别扣旧), POOL_PRIV(跨类别不扣旧)]
        pv_mig = FG.preview_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, t=T0)
        self.assertEqual(pv_mig["target_checks"][0]["quota"]["deduct"], 2)
        self.assertEqual(pv_mig["target_checks"][1]["quota"]["deduct"], 0)
        self.assertTrue(pv_mig["target_checks"][0]["quota"]["ok"] and pv_mig["target_checks"][1]["quota"]["ok"])

    def test_tier_order_first_hit_and_fallback_when_tier1_full(self):
        cfg = self._cfg(public_max=2, private_max=4)
        cli = self._login(T0)
        # 两档均有空时严格命中第 1 档
        t_first, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0)
        picked = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_A, 1))
        cur1 = next(x for x in FG.load_state()["tasks"] if x["id"] == t_first["id"])
        self.assertEqual(cur1["matched_target"], {"pool": POOL_A, "spec": "sp-a2", "tier": 1})

        # 第 1 档满卡 → 自动顺延命中第 2 档，执行完结后不再抢第 1 档
        FG.update_task(t_first["id"], lambda x: (x.update(status="waiting", attempt=None), FG.reset_unsubmitted_match(x)), now=T0 + 410)
        self.plat.specs["p-pub-a"][0]["quantityAvailable"] = 0
        self.plat.calls.clear()
        picked.clear()
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 420), pool_cool={}))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 420, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(2))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_PRIV, 2))
        spec_calls = [c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")]
        self.assertEqual(spec_calls, [])  # 本轮池表已给出完整可用规格
        hosts, hst = self._fake_hosts([], cfg=cfg)
        self._init_op(cfg, "grab", ["22-15151"])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, t_first["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 430)
        done_t = next(x for x in FG.load_state()["tasks"] if x["id"] == t_first["id"])
        self.assertEqual(done_t["status"], "done")
        self.assertEqual(done_t["matched_target"], {"pool": POOL_PRIV, "spec": "sp-p2", "tier": 2})
        self.assertEqual(done_t["target_pool"], POOL_PRIV)
        self.assertIn("命中 #2", done_t["last_note"])

    def test_tier1_quota_exceeded_falls_back_to_tier2_and_all_blocked_summary(self):
        cfg = self._cfg(public_max=2, private_max=4)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # 场景 1：open BOB 配 [POOL_A(公用超配额), POOL_PRIV(专用有余量)] → 自动顺延命中第 2 档 POOL_PRIV
        t_q, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, account="boss", t=T0)
        picked = []
        self.plat.calls.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_PRIV, 2))
        spec_calls = [c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")]
        self.assertEqual(spec_calls, [])  # 本轮池表已给出完整可用规格

        # 场景 2：全档不可用（第 1 档满卡 + 第 2 档配额满）→ 汇总紧凑 last_reason
        FG.update_task(t_q["id"], lambda x: x.update(status="cancelled"), now=T0 + 410)
        self.plat.specs["p-pub-b"][0]["quantityAvailable"] = 0
        t_all, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_B}, {"pool": POOL_A}], "gpus": 2}, account="boss", t=T0 + 420)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 430), pool_cool={}))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 430, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(2))
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t_all["id"])
        self.assertEqual(cur["status"], "waiting")
        self.assertIn(f"第1档 {POOL_B} 满卡", cur["last_reason"])
        self.assertIn(f"第2档 {POOL_A} 配额满", cur["last_reason"])

    def test_shared_specs_single_call_and_spec_error_counts_once_per_round(self):
        self.plat.coarse_pools = True  # 缺排队字段时才需要规格接口
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # 1) 两任务共享 POOL_A（排队不可用），同轮 specs(p-pub-a) 仅查 1 次
        self.plat.specs["p-pub-a"][0]["queueNum"] = 1
        self.plat.specs["p-priv"][0]["quantityAvailable"] = 0
        t1, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, account="boss", t=T0)
        t2, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, account="boss", t=T0 + 1)
        self.plat.calls.clear()
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 100), pool_cool={}))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 100, client=cli, human=lambda: None, rng=random.Random(1))
        spec_calls = [c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")]
        self.assertEqual(spec_calls, ["/submitWork/getResourceSpecification/p-pub-a"])
        # 2) 两档 specs() 同轮均报错 → 每池只查 1 次，且每任务本轮 err_count 只加 1（绝不误熔断）
        self.plat.specs["p-priv"][0]["quantityAvailable"] = 2
        self.plat.fail["/submitWork/getResourceSpecification/p-pub-a"] = "502 A"
        self.plat.fail["/submitWork/getResourceSpecification/p-priv"] = "502 P"
        self.plat.calls.clear()
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 500), pool_cool={}))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 500, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None, rng=random.Random(2))
        spec_calls2 = [c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")]
        self.assertEqual(spec_calls2.count("/submitWork/getResourceSpecification/p-pub-a"), 1)
        self.assertEqual(spec_calls2.count("/submitWork/getResourceSpecification/p-priv"), 1)
        by_id = {x["id"]: x for x in FG.load_state()["tasks"]}
        self.assertEqual(by_id[t1["id"]]["err_count"], 1)
        self.assertEqual(by_id[t1["id"]]["status"], "waiting")
        self.assertEqual(by_id[t2["id"]]["err_count"], 1)

    def test_legacy_state_compat_and_crash_recovery_preserves_matched_target(self):
        cfg = self._cfg(public_max=4, private_max=6)
        cli = self._login(T0)
        # 1) 旧格式 grab.json（缺 targets 仅有 target_pool）加载自动归一化
        save_json(F.state_file(FG.STATE_FILE), {
            "schema": 1, "rev": 3, "settings": {"min_min": 1, "max_min": 5, "default_wait_h": 48},
            "tasks": [{
                "id": "g_legacy", "rev": 1, "mode": "migrate", "priority": 10, "status": "waiting",
                "sid": "22-15151", "holder": "ALICE", "source_pool": POOL_B,
                "target_pool": POOL_A, "target_spec": "sp-a2", "gpus": 2, "created_at": round(T0),
            }],
        })
        leg = FG.load_state(strict=True)["tasks"][0]
        self.assertEqual(leg["targets"], [{"pool": POOL_A, "spec": "sp-a2"}])
        self.assertIsNone(leg["matched_target"])
        # 2) 多档任务提交前崩溃复原 matched_target=None；提交后崩溃严格保留 matched_target
        t_pre, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "21-15152", "targets": [{"pool": POOL_A}, {"pool": POOL_B}]}, account="boss", t=T0 + 10)
        FG.mark_running(t_pre["id"], now=T0 + 11, target_pool=POOL_B, target_spec="sp-b2", matched_tier=2)
        FG.mark_running("g_legacy", now=T0 + 11, target_pool=POOL_A, target_spec="sp-a2", matched_tier=1)
        FG.mark_submitting("g_legacy", now=T0 + 12)
        FG.recover_orphaned_tasks(T0 + 20)
        by_id = {x["id"]: x for x in FG.load_state()["tasks"]}
        self.assertEqual((by_id[t_pre["id"]]["status"], by_id[t_pre["id"]]["matched_target"], by_id[t_pre["id"]]["target_pool"]), ("paused", None, POOL_A))
        self.assertEqual((by_id["g_legacy"]["status"], by_id["g_legacy"]["matched_target"]), ("needs_reconcile", {"pool": POOL_A, "spec": "sp-a2", "tier": 1}))
        # 3) cleanup_failed 的 retry_stop_old 严格沿用 matched_target（第 2 档 POOL_PRIV）
        FG.cancel_task(t_pre["id"], account="boss", t=T0 + 25)
        FO.start_grab_resolve(cfg, "g_legacy", "mark_cleaned", account="boss")
        self.plat.fail["/workManage/stop"] = "停旧失败"
        t_m, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0 + 30)
        FG.mark_running(t_m["id"], now=T0 + 31, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        hosts, hst = self._fake_hosts([], cfg=cfg)
        self._init_op(cfg, "grab", ["22-15151"])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, t_m["id"], pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=T0 + 35)
        self.plat.fail.pop("/workManage/stop")
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, t_m["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                            hosts=hosts, t=T0 + 40)
        fin = next(x for x in FG.load_state()["tasks"] if x["id"] == t_m["id"])
        self.assertEqual((fin["status"], fin["matched_target"], hst["removed"]), ("done", {"pool": POOL_PRIV, "spec": "sp-p2", "tier": 2}, ["22-15151"]))

    def _run_ok(self, cfg: dict, cli: P.Client, tid: str, hosts: dict, *, now: float) -> dict:
        self._init_op(cfg, "grab", [])
        with mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_grab(cfg, cli, tid, pace=0, poll=0, ssh_poll=0, probe=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, hosts=hosts, notify_fn=lambda m, **kw: None, t=now)
        return next(x for x in FG.load_state()["tasks"] if x["id"] == tid)

    def test_continue_upgrade_tier1_none_and_tier2_migrate_open_idempotent(self):
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        hosts, _ = self._fake_hosts([], cfg=cfg)
        # 1) 命中 #1 不续挂
        t1, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, account="boss", t=T0)
        FG.mark_running(t1["id"], now=T0 + 1, target_pool=POOL_A, target_spec="sp-a2", matched_tier=1)
        d1 = self._run_ok(cfg, cli, t1["id"], hosts, now=T0 + 5)
        self.assertEqual((d1["status"], d1["followup_task_id"]), ("done", None))
        # 2) open 模式命中 #2 → 自动续挂 [#1] 且转为 migrate、force_ack=False、幂等不重建
        t2, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2, "priority": 0, "wait_h": 24}, account="boss", t=T0 + 10)
        FG.mark_running(t2["id"], now=T0 + 11, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        d2 = self._run_ok(cfg, cli, t2["id"], hosts, now=T0 + 15)
        self.assertTrue(d2["followup_task_id"])
        child = next(x for x in FG.load_state()["tasks"] if x["id"] == d2["followup_task_id"])
        self.assertEqual((child["mode"], child["sid"], child["targets"], child["priority"], child["force_ack"], child["parent_task_id"]),
                         ("migrate", d2["attempt"]["new_sid"], [{"pool": POOL_A, "spec": ""}], 0, False, t2["id"]))
        self.assertEqual(child["expires_at"], d2["expires_at"])
        # 幂等重入绝不新建第二条
        again, _ = FG.spawn_upgrade_followup(cfg, t2["id"], now=T0 + 16)
        self.assertIsNone(again)
        # 3) migrate 模式带 force_ack=True 命中 #2 → P0：自动续挂强制 force_ack=False，绝不继承强停授权
        FG.cancel_task(child["id"], account="boss", t=T0 + 18)
        tm, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "force_ack": True, "priority": 7}, account="boss", t=T0 + 20)
        FG.mark_running(tm["id"], now=T0 + 21, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        dm = self._run_ok(cfg, cli, tm["id"], hosts, now=T0 + 25)
        cm = next(x for x in FG.load_state()["tasks"] if x["id"] == dm["followup_task_id"])
        self.assertEqual((cm["mode"], cm["sid"], cm["force_ack"], cm["force_ack_by"], cm["force_ack_at"], cm["priority"], cm["targets"]),
                         ("migrate", dm["attempt"]["new_sid"], False, None, None, 7, [{"pool": POOL_A, "spec": ""}]))

    def test_continue_upgrade_waits_for_cleanup_and_chains_three_tiers(self):
        # 扩展第 3 个池 POOL_C 测试 3 档阶梯：#3 -> #2 -> #1
        pool_c = "pool-pub-c"
        self.plat.pool_map[pool_c] = "p-pub-c"
        self.plat.pool_ip[pool_c] = "192.0.2.24"
        self.plat.specs["p-pub-c"] = [{"specificationId": "sp-c2", "specificationName": "2 卡", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}]
        pinfo = FB.pools_info()
        pinfo["pools"][pool_c] = {"id": "p-pub-c", "hosts": ["192.0.2.24"], "specs": self.plat.specs["p-pub-c"]}
        save_json(F.state_file("pools.json"), pinfo)
        cfg = self._cfg(public_max=8, private_max=8)
        cli = self._login(T0)
        hosts, _ = self._fake_hosts([], cfg=cfg)
        # 1) 命中 #3 且停旧失败进 cleanup_failed → 绝不续挂；retry_stop_old 成功后才续挂 [#1, #2]
        self.plat.fail["/workManage/stop"] = "停旧临时故障"
        t3, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}, {"pool": pool_c}]}, account="boss", t=T0)
        FG.mark_running(t3["id"], now=T0 + 1, target_pool=pool_c, target_spec="sp-c2", matched_tier=3)
        st_cf = self._run_ok(cfg, cli, t3["id"], hosts, now=T0 + 5)
        self.assertEqual((st_cf["status"], st_cf["followup_task_id"]), ("cleanup_failed", None))
        self.plat.fail.pop("/workManage/stop")
        self._init_op(cfg, "grab_resolve", ["22-15151"])
        FO.run_grab_resolve(cfg, cli, t3["id"], "retry_stop_old", pace=0, poll=0,
                            probe=lambda sid, **kw: ("idle", ""), ssh_fn=lambda s, cmd, **kw: (0, "ok", ""),
                            hosts=hosts, t=T0 + 10)
        d3 = next(x for x in FG.load_state()["tasks"] if x["id"] == t3["id"])
        c2 = next(x for x in FG.load_state()["tasks"] if x["id"] == d3["followup_task_id"])
        self.assertEqual([x["pool"] for x in c2["targets"]], [POOL_A, POOL_PRIV])
        # 2) c2 命中 #2 POOL_PRIV → 自动续挂 c1=[POOL_A]；c1 命中 #1 POOL_A → 完结不再续挂
        FG.mark_running(c2["id"], now=T0 + 15, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        d2 = self._run_ok(cfg, cli, c2["id"], hosts, now=T0 + 20)
        c1 = next(x for x in FG.load_state()["tasks"] if x["id"] == d2["followup_task_id"])
        self.assertEqual(([x["pool"] for x in c1["targets"]], c1["parent_task_id"]), ([POOL_A], c2["id"]))
        FG.mark_running(c1["id"], now=T0 + 25, target_pool=POOL_A, target_spec="sp-a2", matched_tier=1)
        d1 = self._run_ok(cfg, cli, c1["id"], hosts, now=T0 + 30)
        self.assertEqual((d1["status"], d1["followup_task_id"]), ("done", None))

    def test_continue_upgrade_disabled_or_expired_skips_followup(self):
        cfg = self._cfg(public_max=6, private_max=6)
        cli = self._login(T0)
        hosts, _ = self._fake_hosts([], cfg=cfg)
        # 1) continue_upgrade=False 命中 #2 不续挂
        t_off, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "continue_upgrade": False}, account="boss", t=T0)
        FG.mark_running(t_off["id"], now=T0 + 1, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        d_off = self._run_ok(cfg, cli, t_off["id"], hosts, now=T0 + 5)
        self.assertEqual((d_off["status"], d_off["followup_task_id"]), ("done", None))
        # 2a) 提交前已过 expires_at：mark_submitting 锁内原子拦截置 expired 且绝不发 cli.submit()
        t_pre_exp, _ = FG.create_task(cfg, {"mode": "migrate", "sid": d_off["attempt"]["new_sid"], "targets": [{"pool": POOL_B}, {"pool": POOL_A}], "wait_h": 1}, account="boss", t=T0 + 10)
        FG.mark_running(t_pre_exp["id"], now=T0 + 11, target_pool=POOL_A, target_spec="sp-a2", matched_tier=2)
        self.plat.calls.clear()
        d_pre = self._run_ok(cfg, cli, t_pre_exp["id"], hosts, now=T0 + 4000)
        self.assertEqual((d_pre["status"], d_pre["followup_task_id"]), ("expired", None))
        self.assertFalse(any(c[0] == "/submitWork/addWorkTask" for c in self.plat.calls))
        # 2b) 提交后闭环时已超 expires_at：done 不续挂并写明守候期已满
        t_exp, _ = FG.create_task(cfg, {"mode": "migrate", "sid": d_off["attempt"]["new_sid"], "targets": [{"pool": POOL_B}, {"pool": POOL_A}], "wait_h": 1}, account="boss", t=T0 + 20)
        FG.mark_running(t_exp["id"], now=T0 + 21, target_pool=POOL_A, target_spec="sp-a2", matched_tier=2)
        FG.mark_submitting(t_exp["id"], now=T0 + 22)
        FG.update_task(t_exp["id"], lambda x: x["attempt"].update(new_sid="23-15159", new_registered=True, service_ready=True), now=T0 + 25)
        done_t, child, _ = FG.complete_task_and_maybe_upgrade(cfg, t_exp["id"], now=T0 + 4000, done_note="抢卡成功")
        self.assertEqual((done_t["status"], done_t["followup_task_id"], child), ("done", None, None))
        self.assertIn("守候期已满，未继续等更优档", done_t["last_note"])


class FleetGrabRedTeamRegressionsTest(_GrabBase):
    """10. Issue #1108 红队审计回归（防复活、已停源机配额、身份就绪门禁、锁内过期、池冷却、单轮预算与未知余量）。"""

    def test_no_resurrect_cancelled_or_paused_on_specs_or_start_error(self):
        self.plat.coarse_pools = True  # 缺排队字段时才需要规格接口
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # 1) specs() 期间被用户 cancel：record_task_error 校验 rev/status 绝不复活
        t_c, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 2}, account="boss", t=T0)
        orig_specs = cli.specs

        def _specs_cancel(pid):
            FG.cancel_task(t_c["id"], account="boss", t=T0 + 10)
            raise P.PlatformError("502")

        cli.specs = _specs_cancel
        FG.edit_state(lambda d: d.update(next_check_at=T0 + 5))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 10, client=cli, notify_fn=lambda m, **kw: None, rng=random.Random(1), human=lambda: None)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_c["id"])["status"], "cancelled")
        cli.specs = orig_specs
        # 2) start_fn 期间被用户 pause_requested 后抛错：按 attempt_id 校验后落 paused 不复活为 waiting
        t_p, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 2}, account="boss", t=T0 + 20)

        def _start_pause(*a, **kw):
            FG.pause_task(t_p["id"], account="boss", t=T0 + 25)
            raise RuntimeError("启动异常")

        FG.edit_state(lambda d: d.update(next_check_at=T0 + 21))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 25, client=cli, start_fn=_start_pause, notify_fn=lambda m, **kw: None, rng=random.Random(2), human=lambda: None)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_p["id"])["status"], "paused")

    def test_stopped_source_zero_deduct_and_cross_class_fallback(self):
        cfg = self._cfg(public_max=2, private_max=4)
        # 追加一台活跃 2 卡公用机占满 public_max=2，同时源机 22-15151 经真实 platform_stopped 路径计 0 卡
        cfg["servers"].append({"id": "22-15160", "holder": "OTHER", "ssh": "root@198.51.100.22", "port": 15160, "pool": POOL_B, "gpus": 2})
        cli = self._login(T0)
        save_json(F.state_file("state.json"), {"22-15151": {"down": "连不上", "since": round(T0 - 60)}})
        save_json(F.state_file("platform.json"), {"t": round(T0), "stopped": ["22-15151"]})
        q_now = FB.quota_usage(cfg)
        self.assertEqual((q_now["public"], q_now["by_id"]["22-15151"]), (2, 0))
        pv = FG.preview_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, t=T0)
        self.assertEqual(pv["target_checks"][0]["quota"]["deduct"], 0)
        self.assertFalse(pv["target_checks"][0]["quota"]["ok"])
        self.assertTrue(pv["target_checks"][1]["quota"]["ok"])
        t, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0 + 1)
        picked = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_PRIV, 2))

    def test_upgrade_blocks_needs_reconcile_and_unverified_new_server(self):
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        # 1) needs_reconcile -> retire_old（即使新机未就绪/状态为 terminal）绝不续挂
        t_rec, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0)
        FG.mark_running(t_rec["id"], now=T0 + 1, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        FG.mark_submitting(t_rec["id"], now=T0 + 2)
        FG.update_task(t_rec["id"], lambda x: (x.update(status="needs_reconcile"), x["attempt"].update(
            new_sid="21-15152", new_registered=True, service_ready=False, reconcile_new_state="terminal")), now=T0 + 5)
        d_rec, c_rec, _ = FG.complete_task_and_maybe_upgrade(cfg, t_rec["id"], now=T0 + 10, done_note="人工退役旧机", allow_upgrade=True)
        self.assertEqual((d_rec["status"], d_rec["followup_task_id"], c_rec), ("done", None, None))
        # 2) 新机身份不一致（21-15152 持有人是 CAROL 而父任务是 ALICE）拦截续挂并写清原因
        t_id, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0 + 12)
        FG.mark_running(t_id["id"], now=T0 + 13, target_pool=POOL_PRIV, target_spec="sp-p2", matched_tier=2)
        FG.mark_submitting(t_id["id"], now=T0 + 14)
        FG.update_task(t_id["id"], lambda x: x["attempt"].update(
            new_sid="21-15152", new_job_id="j-wrong", new_port=15152, new_registered=True, service_ready=True), now=T0 + 15)
        d_id, c_id, why = FG.complete_task_and_maybe_upgrade(cfg, t_id["id"], now=T0 + 20, done_note="完成", allow_upgrade=True)
        self.assertEqual((d_id["status"], d_id["followup_task_id"], c_id), ("done", None, None))
        self.assertIn("持有人与任务不一致，未自动续挂更优档", why or d_id["last_note"])

    def test_lock_expiry_blocks_mark_running_and_before_recover(self):
        cfg = self._cfg(public_max=4)
        cli = self._login(T0)
        # 1) mark_running 在锁内检出已过期原子置 expired
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}], "wait_h": 1}, account="boss", t=T0)
        with self.assertRaises(FG.GrabExpiredError):
            FG.mark_running(t1["id"], now=T0 + 3601, target_pool=POOL_A, target_spec="sp-a2", matched_tier=1)
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])["status"], "expired")
        # 2) _try_grab_before_recover 遇已过期任务不启动抢卡、直接返回 False 交还 auto_recover
        t2, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}], "wait_h": 1}, account="boss", t=T0 + 10)
        started = []
        ok_grab = FO._try_grab_before_recover(
            cfg, FB.slots(cfg)[0], t2, cli, T0 + 4000, start_fn=lambda *a, **kw: started.append(a), human=lambda: None,
        )
        self.assertFalse(ok_grab)
        self.assertEqual(started, [])

    def test_pool_cool_only_when_pool_truly_full_and_effective_probe_clears_err(self):
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # POOL_A 有两规格：sp-a2(2卡) 满卡，sp-a1(1卡) 仍有零排队空卡
        self.plat.specs["p-pub-a"] = [
            {"specificationId": "sp-a2", "specificationName": "2 卡", "quantityAvailable": 0, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
            {"specificationId": "sp-a1", "specificationName": "1 卡", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
        ]
        # 任务 A 要指定满卡规格 sp-a2（带历史 err_count=2）；任务 B 要 1 卡不限规格
        t_a, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A, "spec": "sp-a2"}], "gpus": 2, "priority": 1}, account="boss", t=T0)
        FG.update_task(t_a["id"], lambda x: x.update(err_count=2), now=T0 + 1)
        t_b, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 1, "priority": 2}, account="boss", t=T0 + 2)
        picked = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        # 任务 A 正常探测未报错 → err_count 归零；POOL_A 仍有 1 卡空位 → 不冷却且任务 B 直接命中
        st = FG.load_state()
        self.assertEqual(next(x for x in st["tasks"] if x["id"] == t_a["id"])["err_count"], 0)
        self.assertNotIn(POOL_A, st.get("pool_cool") or {})
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["task_id"], picked[0]["target_spec"]), (t_b["id"], "sp-a1"))

    def test_multi_pool_merge_single_write_and_before_recover_fallback(self):
        cfg = self._cfg(public_max=6, private_max=6)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # 1) 同轮精查 POOL_A 和 POOL_PRIV（均排队不可用）→ merge_pool_rows 汇总写盘保留两池最新 specs
        self.plat.specs["p-pub-a"][0]["queueNum"] = 1
        self.plat.specs["p-priv"][0]["queueNum"] = 2
        FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "gpus": 2}, account="boss", t=T0)
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, human=lambda: None, rng=random.Random(1))
        pinfo = FB.pools_info()["pools"]
        self.assertEqual(pinfo[POOL_A]["specs"][0]["queueNum"], 1)
        self.assertEqual(pinfo[POOL_PRIV]["specs"][0]["queueNum"], 2)
        # 2) 冷却过后 _try_grab_before_recover 首档 specs() 报错自动顺延命中第 2 档 POOL_PRIV
        self.plat.specs["p-priv"][0]["queueNum"] = 0
        self.plat.fail["/submitWork/getResourceSpecification/p-pub-a"] = "502 首档故障"
        t_mig, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}]}, account="boss", t=T0 + 800)
        started = []
        ok_grab = FO._try_grab_before_recover(
            cfg, FB.slots(cfg)[0], t_mig, cli, T0 + 810, start_fn=lambda k, c, **kw: started.append(kw), human=lambda: None,
        )
        self.assertTrue(ok_grab)
        self.assertEqual((started[0]["task_id"], started[0]["target_pool"], started[0]["matched_tier"]), (t_mig["id"], POOL_PRIV, 2))

    def test_unknown_free_preview_and_specs_budget_cap(self):
        cfg = self._cfg(public_max=8, private_max=8)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        # 1) pools.json 缺时间戳 t=None → 预检标记 unknown_free=True / ok=False / 余量待查，仍允许创建
        pinfo = FB.pools_info()
        pinfo["t"] = None
        save_json(F.state_file("pools.json"), pinfo)
        pv = FG.preview_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": POOL_A}], "gpus": 2}, t=T0)
        self.assertTrue(pv["can_create"] and pv["target_checks"][0]["unknown_free"])
        self.assertFalse(pv["target_checks"][0]["ok"])
        self.assertTrue(any("余量待查" in r for r in pv["target_checks"][0]["reasons"]))
        # 2) 配置 4 个有粗筛余量但排队的池（同步写入 pools.json）→ 单轮 cli.specs() 最多调 MAX_SPECS_PROBES_PER_TICK (3) 次
        pinfo["t"] = round(T0)
        for idx, pn in enumerate(["pool-c", "pool-d"], 3):
            pid = f"p-ex-{idx}"
            self.plat.pool_map[pn] = pid
            self.plat.pool_ip[pn] = f"192.0.2.{23 + idx}"
            self.plat.specs[pid] = [{"specificationId": f"sp-{idx}", "specificationName": "2 卡", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": 1}]
            pinfo["pools"][pn] = {"id": pid, "hosts": [self.plat.pool_ip[pn]], "specs": self.plat.specs[pid]}
        save_json(F.state_file("pools.json"), pinfo)
        self.plat.specs["p-pub-a"][0]["queueNum"] = 1
        self.plat.specs["p-priv"][0]["queueNum"] = 1
        t4, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [
            {"pool": POOL_A}, {"pool": POOL_PRIV}, {"pool": "pool-c"}, {"pool": "pool-d"}]}, account="boss", t=T0 + 10)
        self.plat.calls.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 500, client=cli, human=lambda: None, rng=random.Random(1))
        spec_calls = [c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")]
        self.assertEqual(len(spec_calls), FG.MAX_SPECS_PROBES_PER_TICK)
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t4["id"])
        self.assertIn("本轮预算已满（下轮续查）", cur["last_reason"])

    def _setup_four_pools_1gpu_free_2gpu_queued(self, *, pool_d_2gpu_free: bool = True) -> None:
        self.plat.coarse_pools = True  # 缺排队字段时才需要规格接口
        pinfo = FB.pools_info()
        pinfo["t"] = round(T0)
        for pn, pid, ip in [(POOL_A, "p-pub-a", "192.0.2.23"), (POOL_PRIV, "p-priv", "192.0.2.21"),
                            ("pool-c", "p-ex-3", "192.0.2.26"), ("pool-d", "p-ex-4", "192.0.2.27")]:
            self.plat.pool_map[pn] = pid
            self.plat.pool_ip[pn] = ip
            q2 = 0 if (pn == "pool-d" and pool_d_2gpu_free) else 1
            self.plat.specs[pid] = [
                {"specificationId": f"{pid}-2", "specificationName": "2 卡", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 0, "queueNum": q2},
                {"specificationId": f"{pid}-1", "specificationName": "1 卡", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
            ]
            pinfo["pools"][pn] = {"id": pid, "hosts": [ip], "specs": self.plat.specs[pid]}
        save_json(F.state_file("pools.json"), pinfo)

    def test_lru_specs_budget_prevents_tier4_starvation_and_keeps_tier1_priority(self):
        cfg = self._cfg(public_max=8, private_max=8)
        cli = self._login(T0)
        self._setup_four_pools_1gpu_free_2gpu_queued(pool_d_2gpu_free=True)
        t4, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [
            {"pool": POOL_A}, {"pool": POOL_PRIV}, {"pool": "pool-c"}, {"pool": "pool-d"}]}, account="boss", t=T0)
        picked: list[dict] = []
        # 第 1 轮：精查前 3 档（均 1 卡空闲不冷却、2 卡排队），第 4 档本轮预算已满
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(picked, [])
        self.assertEqual(FG.load_state()["pool_cool"], {})
        self.assertIn("本轮预算已满（下轮续查）", next(x for x in FG.load_state()["tasks"] if x["id"] == t4["id"])["last_reason"])
        # 第 2 轮：LRU 优先纳入未查的第 4 档 pool-d → 命中第 4 档，不饥饿
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 600)))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 600, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(2))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), ("pool-d", 4))
        # 验证高档优先不被破坏：若第 1 档同时恢复可用，即便第 4 档在 LRU 预算内也严格先命中第 1 档且立即停查
        FG.update_task(t4["id"], lambda x: (x.update(status="waiting", attempt=None), FG.reset_unsubmitted_match(x)), now=T0 + 700)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 800), pool_probed_at={POOL_A: T0 + 400, POOL_PRIV: T0 + 400, "pool-c": T0 + 400}))
        self.plat.specs["p-pub-a"][0]["queueNum"] = 0
        self.plat.calls.clear()
        picked.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 800, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(3))
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_A, 1))
        self.assertEqual([c[0] for c in self.plat.calls if c[0].startswith("/submitWork/getResourceSpecification/")],
                         ["/submitWork/getResourceSpecification/p-pub-a"])

    def test_lru_specs_budget_prevents_second_task_starvation(self):
        cfg = self._cfg(public_max=8, private_max=8)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        self._setup_four_pools_1gpu_free_2gpu_queued(pool_d_2gpu_free=True)
        # 给 pool-d 种 BOB 的可用模板，使 open 任务 2 合法通过本地校验
        b = FO.boot()
        b["27-tpl"] = {"holder": "BOB", "job": "BOB", "pool": "pool-d", "clone": _clone("BOB", 15167, "p-ex-4", gpus=2, spec="p-ex-4-2")}
        save_json(F.state_file("boot.json"), b)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [
            {"pool": POOL_A}, {"pool": POOL_PRIV}, {"pool": "pool-c"}], "priority": 1}, account="boss", t=T0)
        t2, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": "pool-d"}], "gpus": 2, "priority": 2}, account="boss", t=T0 + 1)
        picked: list[dict] = []
        # 第 1 轮：任务 1 占满 3 池预算，任务 2 的 pool-d 提示预算已满
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(picked, [])
        self.assertIn("本轮预算已满（下轮续查）", next(x for x in FG.load_state()["tasks"] if x["id"] == t2["id"])["last_reason"])
        # 第 2 轮：LRU 公平将 pool-d 纳入预算 → 任务 2 成功命中 pool-d，不被任务 1 永久饿死
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 600)))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 600, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(2))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["task_id"], picked[0]["target_pool"]), (t2["id"], "pool-d"))

    def test_budget_skip_rechecks_higher_tier_before_committing_lower_tier(self):
        cfg = self._cfg(public_max=8, private_max=8)
        cli = self._login(T0)
        self._setup_four_pools_1gpu_free_2gpu_queued(pool_d_2gpu_free=True)
        for pid in ("p-pub-a", "p-priv", "p-ex-3", "p-ex-4"):
            self.plat.specs[pid][0]["queueNum"] = 0
        t4, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [
            {"pool": POOL_A}, {"pool": POOL_PRIV}, {"pool": "pool-c"}, {"pool": "pool-d"}]}, account="boss", t=T0)
        # 场景 A：仅第 1 档 POOL_A 上轮查过，本轮 LRU 将预算分给后 3 档，但拟命中 #2 前必须补查 #1 并改选 #1 POOL_A
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 400), pool_probed_at={POOL_A: T0 + 100}))
        picked: list[dict] = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_A, 1))
        # 场景 B：若 #1 POOL_A 实际 2 卡排队而 #2 POOL_PRIV 可用，补查 #1 后顺利放行命中 #2 POOL_PRIV
        FG.update_task(t4["id"], lambda x: (x.update(status="waiting", attempt=None), FG.reset_unsubmitted_match(x)), now=T0 + 500)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 600), pool_probed_at={POOL_A: T0 + 400}))
        self.plat.specs["p-pub-a"][0]["queueNum"] = 1
        picked.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 600, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(2))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["target_pool"], picked[0]["matched_tier"]), (POOL_PRIV, 2))

    def test_budget_skip_rechecks_higher_priority_task_before_lower_task(self):
        cfg = self._cfg(public_max=8, private_max=8)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        self._setup_four_pools_1gpu_free_2gpu_queued(pool_d_2gpu_free=True)
        for pid in ("p-pub-a", "p-priv", "p-ex-3", "p-ex-4"):
            self.plat.specs[pid][0]["queueNum"] = 0
        b = FO.boot()
        for pn, pid, pt in [(POOL_PRIV, "p-priv", 15165), ("pool-c", "p-ex-3", 15166), ("pool-d", "p-ex-4", 15167)]:
            b[f"tpl-{pid}"] = {"holder": "BOB", "job": "BOB", "pool": pn, "clone": _clone("BOB", pt, pid, gpus=2, spec=f"{pid}-2")}
        save_json(F.state_file("boot.json"), b)
        # P0 任务 1 目标 POOL_A（上轮已查，本轮不在 LRU 前 3）；P50 任务 2 目标后 3 池（均可用）
        t_hi, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}], "priority": 0}, account="boss", t=T0)
        FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [
            {"pool": POOL_PRIV}, {"pool": "pool-c"}, {"pool": "pool-d"}], "gpus": 2, "priority": 50}, account="boss", t=T0 + 1)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 400), pool_probed_at={POOL_A: T0 + 100}))
        picked: list[dict] = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["task_id"], picked[0]["target_pool"]), (t_hi["id"], POOL_A))

    def test_deferred_error_settlement_on_recheck_hit_and_recheck_error(self):
        cfg = self._cfg(public_max=8, private_max=8)
        self._seed_pool_a_tpl("BOB")
        cli = self._login(T0)
        self._setup_four_pools_1gpu_free_2gpu_queued(pool_d_2gpu_free=True)
        for pid in ("p-pub-a", "p-ex-3", "p-ex-4"):
            self.plat.specs[pid][0]["queueNum"] = 0
        b = FO.boot()
        for pn, pid, pt in [("pool-c", "p-ex-3", 15166), ("pool-d", "p-ex-4", 15167)]:
            b[f"tpl-{pid}"] = {"holder": "BOB", "job": "BOB", "pool": pn, "clone": _clone("BOB", pt, pid, gpus=2, spec=f"{pid}-2")}
        save_json(F.state_file("boot.json"), b)
        # 场景 1：高优 hi=[A(预算跳过), B(502报错)] + 低优 lo=[C(可用), D] → 补查 hi 的 A 命中，不因 B 提前记错增 rev 导致启动失败
        t_hi, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A}, {"pool": POOL_PRIV}], "priority": 0}, account="boss", t=T0)
        t_lo, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "targets": [{"pool": "pool-c"}, {"pool": "pool-d"}], "gpus": 2, "priority": 50}, account="boss", t=T0 + 1)
        self.plat.fail["/submitWork/getResourceSpecification/p-priv"] = "502 B"
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 400), pool_probed_at={POOL_A: T0 + 100}))
        picked: list[dict] = []
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 400, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), notify_fn=lambda m, **kw: None, human=lambda: None, rng=random.Random(1))
        self.assertEqual(len(picked), 1)
        self.assertEqual((picked[0]["task_id"], picked[0]["target_pool"]), (t_hi["id"], POOL_A))
        self.assertEqual(next(x for x in FG.load_state()["tasks"] if x["id"] == t_hi["id"])["status"], "running")

        # 场景 2：高优 hi=[A(预算跳过，补查502报错), B(排队)] 带 err_count=1；低优 lo 命中 C → hi 必须如实记错 err_count=2 且 last_reason 更新为规格查询失败（绝不清零）
        self.plat.fail.pop("/submitWork/getResourceSpecification/p-priv")
        self.plat.fail["/submitWork/getResourceSpecification/p-pub-a"] = "502 A"
        FG.update_task(t_hi["id"], lambda x: (x.update(status="waiting", attempt=None, err_count=1), FG.reset_unsubmitted_match(x)), now=T0 + 500)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 600), pool_probed_at={POOL_A: T0 + 400}, pool_cool={}))
        picked.clear()
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 600, client=cli, start_fn=lambda k, c, **kw: picked.append(kw), notify_fn=lambda m, **kw: None, human=lambda: None, rng=random.Random(2))
        self.assertEqual((picked[0]["task_id"], picked[0]["target_pool"]), (t_lo["id"], "pool-c"))
        hi_after = next(x for x in FG.load_state()["tasks"] if x["id"] == t_hi["id"])
        self.assertEqual(hi_after["err_count"], 2)
        self.assertIn(f"第1档 {POOL_A} 规格查询失败", hi_after["last_reason"])
        self.assertNotIn("本轮预算已满", hi_after["last_reason"])

        # 场景 3：前序任务遇普通 502 错后，后续任务触发 AuthError → 前序任务普通错仍须如实结算（不漏记 err_count/last_reason）
        FG.update_task(t_hi["id"], lambda x: x.update(status="waiting", err_count=0, last_reason=None, next_retry_at=None), now=T0 + 700)
        FG.update_task(t_lo["id"], lambda x: (x.update(status="waiting", attempt=None, next_retry_at=None), FG.reset_unsubmitted_match(x)), now=T0 + 700)
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 800), pool_probed_at={}, pool_cool={}))
        orig_specs = cli.specs
        cli.specs = lambda pid: (_ for _ in ()).throw(P.AuthError("401")) if pid == "p-ex-3" else orig_specs(pid)
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 800, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None, rng=random.Random(3))
        cli.specs = orig_specs
        hi_auth = next(x for x in FG.load_state()["tasks"] if x["id"] == t_hi["id"])
        self.assertEqual(hi_auth["err_count"], 1)
        self.assertIn(f"第1档 {POOL_A} 规格查询失败", hi_auth["last_reason"])


class FleetGrabEditTest(_GrabBase):
    """11. Issue #1138：在线编辑守候中/暂停/熔断任务配置与队列巡检间隔原子更新。"""

    def test_edit_waiting_paused_tripped_fields_and_no_self_conflict(self):
        cfg = self._cfg(public_max=4, private_max=4)
        self._seed_pool_a_tpl("ALICE")
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "targets": [{"pool": POOL_A, "spec": "sp-a2"}], "priority": 40, "wait_h": 12}, account="boss", t=T0)
        self.assertIn("edit", FG.task_actions(t1))
        self.assertIn("priority", FG.task_actions(t1))
        # 1. waiting 态：多档位增/调序/改规格、从 now 重算 expires_at、强停审计、续挂、P0、备注，且不与自身撞车（exclude_task_id）
        FG.update_task(t1["id"], lambda x: x.update(matched_target={"pool": POOL_A, "spec": "sp-a2", "tier": 1}, last_reason="旧满卡"), now=T0 + 60)
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        t_edit = T0 + 10 * 3600
        res1 = FG.edit_task(cfg, {
            "id": t1["id"], "rev": cur["rev"],
            "targets": [{"pool": POOL_PRIV, "spec": "sp-p2"}, {"pool": POOL_A, "spec": ""}],
            "max_wait_h": 24, "priority": 0, "force_stop": True, "continue_upgrade": True, "note": "优先切专池",
        }, account="boss", t=t_edit)
        tk1 = res1["task"]
        self.assertEqual([x["pool"] for x in tk1["targets"]], [POOL_PRIV, POOL_A])
        self.assertEqual((tk1["target_pool"], tk1["target_spec"], tk1["matched_target"], tk1["last_reason"]), (POOL_PRIV, "sp-p2", None, None))
        self.assertEqual((tk1["priority"], tk1["force_ack"], tk1["force_ack_by"], tk1["continue_upgrade"], tk1["note"]), (0, True, "boss", True, "优先切专池"))
        self.assertEqual(tk1["expires_at"], round(t_edit) + 24 * 3600)

        # 2. paused 态：max_wait_h=0 改为无限守候、关闭强停清审计
        p_tk = FG.pause_task(t1["id"], rev=tk1["rev"], account="boss", t=t_edit + 10)
        self.assertIn("edit", FG.task_actions(p_tk))
        res2 = FG.edit_task(cfg, {"id": t1["id"], "rev": p_tk["rev"], "max_wait_h": 0, "force_stop": False, "priority": 12}, account="boss", t=t_edit + 20)
        self.assertIsNone(res2["task"]["expires_at"])
        self.assertEqual((res2["task"]["force_ack"], res2["task"]["force_ack_by"], res2["task"]["priority"]), (False, None, 12))

        # 3. tripped 态：允许直接修改目标池与备注（open 模式兼容 target_pool/target_spec）
        t2, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=t_edit + 30)
        FG.update_task(t2["id"], lambda x: x.update(status="tripped", err_count=3, last_err="模板故障"), now=t_edit + 40)
        tr = next(x for x in FG.load_state()["tasks"] if x["id"] == t2["id"])
        self.assertIn("edit", FG.task_actions(tr))
        res3 = FG.edit_task(cfg, {"id": t2["id"], "rev": tr["rev"], "target_pool": POOL_PRIV, "target_spec": "sp-p2", "max_wait_h": None, "note": "改试专池"}, account="boss", t=t_edit + 50)
        self.assertEqual((res3["task"]["target_pool"], res3["task"]["target_spec"], res3["task"]["expires_at"], res3["task"]["note"]), (POOL_PRIV, "sp-p2", None, "改试专池"))

    def test_edit_atomic_poll_settings_and_next_check_recalc(self):
        cfg = self._cfg(public_max=4, private_max=4)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0, rng=random.Random(1))
        st0 = FG.load_state()
        old_next, old_set = st0["next_check_at"], dict(st0["settings"])
        # 1. 不传 interval_s 时不改动全局设置与 next_check_at
        r1 = FG.edit_task(cfg, {"id": t1["id"], "rev": t1["rev"], "priority": 8}, account="boss", t=T0 + 50, rng=random.Random(2))
        st1 = FG.load_state()
        self.assertEqual((st1["settings"], st1["next_check_at"]), (old_set, old_next))
        self.assertEqual(r1["rev"], st1["rev"])
        # 2. 同时修改 interval_s 原子更新 settings 并自 now 按固定间隔重算 next_check_at（零随机）
        t_adj = T0 + 120
        r2 = FG.edit_task(cfg, {"id": t1["id"], "rev": r1["task"]["rev"], "interval_s": 120, "note": "加速轮询"}, account="boss", t=t_adj, rng=random.Random(3))
        st2 = FG.load_state()
        self.assertEqual(r2["settings"]["interval_s"], 120)
        self.assertEqual(st2["settings"]["default_wait_h"], old_set["default_wait_h"])
        self.assertEqual(st2["next_check_at"], round(t_adj) + 120)
        self.assertIn("2 分钟", r2["msg"])
        # 3. 非法 interval_s (< 15s) 拒绝（400）且不落半写
        with self.assertRaises(FG.GrabError) as cm:
            FG.edit_task(cfg, {"id": t1["id"], "rev": r2["task"]["rev"], "priority": 99, "interval_s": 14}, account="boss", t=t_adj + 10)
        self.assertEqual(cm.exception.code, 400)
        st3 = FG.load_state()
        self.assertEqual(next(x for x in st3["tasks"] if x["id"] == t1["id"])["priority"], 8)
        self.assertEqual(st3["settings"]["interval_s"], 120)

    def test_edit_rejects_exec_attention_terminal_rev_and_invalid_spec(self):
        cfg = self._cfg(public_max=4, private_max=4)
        self._seed_pool_a_tpl("BOB")
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        # 1. rev 过期乐观锁冲突返回 409
        with self.assertRaises(FG.GrabError) as cm_rev:
            FG.edit_task(cfg, {"id": t1["id"], "rev": t1["rev"] + 5, "priority": 1}, account="boss", t=T0 + 5)
        self.assertEqual(cm_rev.exception.code, 409)
        # 2. 非法目标池、源池入目标池、空位补开强停均拒绝（400）
        for bad_body in (
            {"id": t1["id"], "rev": t1["rev"], "targets": [{"pool": "pool-unknown", "spec": ""}]},
            {"id": t1["id"], "rev": t1["rev"], "targets": [{"pool": POOL_B, "spec": ""}]},
        ):
            with self.assertRaises(FG.GrabError) as cm_bad:
                FG.edit_task(cfg, bad_body, account="boss", t=T0 + 10)
            self.assertEqual(cm_bad.exception.code, 400)
        t_open, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 15)
        with self.assertRaises(FG.GrabError) as cm_open:
            FG.edit_task(cfg, {"id": t_open["id"], "rev": t_open["rev"], "force_stop": True}, account="boss", t=T0 + 20)
        self.assertEqual(cm_open.exception.code, 400)
        # 3. 执行态与异常善后态、终态均拒绝编辑（409）且 task_actions 不含 edit
        for forbidden_st in ("running", "submitting", "handoff", "retiring", "cleanup_failed", "needs_reconcile", "done", "cancelled", "expired"):
            FG.update_task(t1["id"], lambda x, st=forbidden_st: x.update(status=st), now=T0 + 30)
            cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
            self.assertNotIn("edit", FG.task_actions(cur), forbidden_st)
            with self.assertRaises(FG.GrabError) as cm_st:
                FG.edit_task(cfg, {"id": t1["id"], "rev": cur["rev"], "priority": 2}, account="boss", t=T0 + 40)
            self.assertEqual(cm_st.exception.code, 409, forbidden_st)

    def test_strict_bool_parsing_and_alias_conflicts(self):
        cfg = self._cfg(public_max=4, private_max=4)
        for bad_bool in ("false", "true", 1, 0, [], {}):
            with self.assertRaises(FG.GrabError) as cm_c:
                FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "force_ack": bad_bool}, account="boss", t=T0)
            self.assertEqual(cm_c.exception.code, 400)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        for bad_body in (
            {"id": t1["id"], "rev": t1["rev"], "force_stop": "false"},
            {"id": t1["id"], "rev": t1["rev"], "continue_upgrade": "false"},
            {"id": t1["id"], "rev": t1["rev"], "force_stop": 1},
            {"id": t1["id"], "rev": t1["rev"], "continue_upgrade": {"a": 1}},
            {"id": t1["id"], "rev": t1["rev"], "force_stop": True, "force_ack": False},
            {"id": t1["id"], "rev": t1["rev"], "max_wait_h": 24, "wait_h": 48},
        ):
            with self.assertRaises(FG.GrabError) as cm:
                FG.edit_task(cfg, bad_body, account="boss", t=T0 + 10)
            self.assertEqual(cm.exception.code, 400, bad_body)
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        self.assertEqual((cur["force_ack"], cur["force_ack_by"]), (False, None))

    def test_required_rev_settings_rev_conflict_and_reverse_atomicity(self):
        cfg = self._cfg(public_max=4, private_max=4)
        self._seed_pool_a_tpl("BOB")
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        t2, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2}, account="boss", t=T0 + 1)
        # 1. edit_task 缺失/空/非整数 rev 一律 400
        for bad_rev in (None, "", "abc", True, -1):
            body = {"id": t1["id"], "priority": 5} if bad_rev is None else {"id": t1["id"], "rev": bad_rev, "priority": 5}
            with self.assertRaises(FG.GrabError) as cm_r:
                FG.edit_task(cfg, body, account="boss", t=T0 + 5)
            self.assertEqual(cm_r.exception.code, 400, bad_rev)
        # 2. 双编辑器共享 settings_rev 乐观锁防互盖 + update_settings 同步校验
        srev0 = FG.load_state()["settings_rev"]
        r1 = FG.edit_task(cfg, {"id": t1["id"], "rev": t1["rev"], "interval_s": 120, "settings_rev": srev0}, account="boss", t=T0 + 10)
        self.assertEqual(r1["settings_rev"], srev0 + 1)
        with self.assertRaises(FG.GrabError) as cm_s1:
            FG.edit_task(cfg, {"id": t2["id"], "rev": t2["rev"], "interval_s": 300, "settings_rev": srev0}, account="boss", t=T0 + 12)
        self.assertEqual(cm_s1.exception.code, 409)
        with self.assertRaises(FG.GrabError) as cm_s2:
            FG.update_settings({"interval_s": 180, "settings_rev": srev0}, account="boss", t=T0 + 14)
        self.assertEqual(cm_s2.exception.code, 409)
        # 3. 反向原子性：合法巡检间隔 + 非法任务目标池 -> 整笔回滚，settings/settings_rev/next_check_at 不变
        st_before = FG.load_state()
        with self.assertRaises(FG.GrabError) as cm_atom:
            FG.edit_task(cfg, {"id": t2["id"], "rev": t2["rev"], "target_pool": "pool-nope", "interval_s": 60, "settings_rev": st_before["settings_rev"]}, account="boss", t=T0 + 20)
        self.assertEqual(cm_atom.exception.code, 400)
        st_after = FG.load_state()
        self.assertEqual((st_after["settings"], st_after["settings_rev"], st_after["next_check_at"]),
                         (st_before["settings"], st_before["settings_rev"], st_before["next_check_at"]))

    def test_expire_due_tasks_rechecks_under_lock(self):
        cfg = self._cfg(public_max=4, private_max=4)
        self._seed_pool_a_tpl("BOB")
        t_ext, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "wait_h": 1}, account="boss", t=T0)
        t_inf, _ = FG.create_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "wait_h": 1}, account="boss", t=T0)
        t_run, _ = FG.create_task(cfg, {"mode": "open", "holder": "CAROL", "target_pool": POOL_PRIV, "gpus": 2, "wait_h": 1}, account="boss", t=T0)
        orig_edit = FG.edit_state
        injected = False

        def _racy_edit(fn):
            nonlocal injected
            if not injected:
                injected = True
                # 在 expire_due_tasks 锁外预判后、拿锁修改前，并发延长/改无限/切 running
                FG.edit_task(cfg, {"id": t_ext["id"], "rev": t_ext["rev"], "max_wait_h": 24}, account="boss", t=T0 + 3600)
                FG.edit_task(cfg, {"id": t_inf["id"], "rev": t_inf["rev"], "max_wait_h": 0}, account="boss", t=T0 + 3600)
                FG.update_task(t_run["id"], lambda x: x.update(status="running"), now=T0 + 3600)
            return orig_edit(fn)

        with mock.patch.object(FG, "edit_state", side_effect=_racy_edit):
            expired = FG.expire_due_tasks(T0 + 3605)
        self.assertEqual(expired, [])
        by_id = {x["id"]: x for x in FG.load_state()["tasks"]}
        self.assertEqual((by_id[t_ext["id"]]["status"], by_id[t_inf["id"]]["status"], by_id[t_run["id"]]["status"]),
                         ("waiting", "waiting", "running"))

    def test_poll_writeback_preserves_concurrent_settings_and_pause_resume_recalc(self):
        cfg = self._cfg(public_max=4, private_max=4)
        cli = self._login(T0)
        FG.update_settings({"interval_s": 1800}, account="boss", t=T0)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0, rng=random.Random(1))
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 2000)))
        orig_pools = cli.pools
        edited_next: list[int] = []

        def _pools_with_concurrent_edit():
            res = orig_pools()
            cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
            FG.edit_task(cfg, {"id": t1["id"], "rev": cur["rev"], "interval_s": 60, "settings_rev": FG.load_state()["settings_rev"]},
                         account="boss", t=T0 + 2001, rng=random.Random(2))
            edited_next.append(int(FG.load_state()["next_check_at"]))
            return res

        cli.pools = _pools_with_concurrent_edit
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 2000, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None, rng=random.Random(3))
        cli.pools = orig_pools
        self.assertEqual(FG.load_state()["next_check_at"], edited_next[0])

        # 全局错与全暂停改间隔后再恢复：暂停清空 next_check_at，恢复按新固定间隔 600s 重算
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        p1 = FG.pause_task(t1["id"], rev=cur["rev"], account="boss", t=T0 + 2100)
        self.assertIsNone(FG.load_state()["next_check_at"])
        FG.edit_task(cfg, {"id": t1["id"], "rev": p1["rev"], "interval_s": 600, "settings_rev": FG.load_state()["settings_rev"]}, account="boss", t=T0 + 2110)
        self.assertIsNone(FG.load_state()["next_check_at"])
        cur2 = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        FG.resume_task(cfg, t1["id"], rev=cur2["rev"], account="boss", t=T0 + 2120, rng=random.Random(4))
        self.assertEqual(FG.load_state()["next_check_at"], round(T0 + 2120) + 600)

    def test_target_change_clears_error_backoff_idempotent_running_and_preview_exclude(self):
        cfg = self._cfg(public_max=4, private_max=4)
        self._seed_pool_a_tpl("BOB")
        # 1. 目标变更清理非熔断任务错误计数与退避；tripped 保持熔断与熔断原因
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A, "request_id": "req_idem_1"}, account="boss", t=T0)
        FG.update_task(t1["id"], lambda x: x.update(err_count=2, last_err="临时错", next_retry_at=round(T0 + 300)), now=T0 + 10)
        cur = next(x for x in FG.load_state()["tasks"] if x["id"] == t1["id"])
        r1 = FG.edit_task(cfg, {"id": t1["id"], "rev": cur["rev"], "targets": [{"pool": POOL_PRIV, "spec": "sp-p2"}]}, account="boss", t=T0 + 20)
        self.assertEqual((r1["task"]["err_count"], r1["task"]["last_err"], r1["task"]["next_retry_at"]), (0, None, None))
        # 2. request_id 幂等创建在任务进入 running（占 claimed_source_job_ids）后仍返回 created=False 不误报 409
        t_run, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "21-15152", "target_pool": POOL_A, "request_id": "req_run_ok"}, account="boss", t=T0 + 25)
        FG.mark_running(t_run["id"], now=T0 + 30, target_pool=POOL_A, target_spec="sp-a2")
        same, created = FG.create_task(cfg, {"mode": "migrate", "sid": "21-15152", "target_pool": POOL_A, "request_id": "req_run_ok"}, account="boss", t=T0 + 35)
        self.assertEqual((created, same["id"]), (False, t_run["id"]))
        # 3. preview_task 传入 running 他任务 exclude_task_id 不得排除其 2 卡在途预留
        pv = FG.preview_task(cfg, {"mode": "open", "holder": "BOB", "target_pool": POOL_A, "gpus": 2, "exclude_task_id": t_run["id"]}, account="boss", t=T0 + 40)
        self.assertEqual(pv["quota"]["reserved"], 2)

    def test_summary_indexes_new_sid_for_blocking_statuses(self):
        cfg = self._cfg(public_max=4, private_max=4)
        t1, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        FG.update_task(t1["id"], lambda x: x.update(status="cleanup_failed", attempt={"new_sid": "23-15151"}), now=T0 + 5)
        t2, _ = FG.create_task(cfg, {"mode": "migrate", "sid": "21-15152", "target_pool": POOL_A}, account="boss", t=T0 + 6)
        FG.update_task(t2["id"], lambda x: x.update(status="waiting", attempt={"new_sid": "23-15999"}), now=T0 + 7)
        s = FG.summary()
        self.assertEqual(s["by_sid"]["22-15151"]["new_sid"], "23-15151")
        self.assertEqual(s["by_sid"]["23-15151"]["status"], "cleanup_failed")
        self.assertEqual(s["by_sid"]["23-15151"]["id"], t1["id"])
        self.assertNotIn("23-15999", s["by_sid"])

    def test_1254_grab_scheduler_wakes_at_15s_and_idle_standby_safe(self):
        """#1254 R2：SCM 抢卡设 15 秒时独立唤醒器精准到期执行，无任务/非主零请求，改配置立即重算且停机干净退出。"""
        import threading
        from labmon import serve as SV

        cfg = self._cfg(public_max=4, private_max=4)
        self.plat.specs["p-pub-a"][0]["quantityAvailable"] = 0
        cli = self._login(T0)
        ticks: list[float] = []
        clock = [T0]
        stop_ev = threading.Event()
        sched = SV._GrabScheduler(
            stop_ev,
            now_fn=lambda: clock[0],
            scm_tick_fn=lambda now: (ticks.append(now), FO.auto_grab_tick(cfg, hosts=[], t=now, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None))[1],
            colab_due_fn=lambda _now: None,
            idle_wait_s=30.0,
            min_retry_s=2.0,
        )
        # 1. 无活跃守候任务：返回 30s 空闲等待，零平台请求
        self.assertIsNone(FG.next_due_at(T0))
        self.assertEqual(sched.step(), 30.0)
        self.assertEqual(ticks, [])

        # 2. 注册唤醒钩子；创建任务并修改为 15s 均触发唤醒事件并把等待缩短为 15s（绝不拉频 Overview 60s）
        FG.set_grab_wake_hook(sched.wake.set)
        try:
            FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
            self.assertTrue(sched.wake.is_set())
            sched.wake.clear()
            self.assertAlmostEqual(sched.step(), 60.0, delta=0.5)
            FG.update_settings({"interval_s": 15}, account="boss", t=T0)
            self.assertTrue(sched.wake.is_set())
            self.assertAlmostEqual(sched.step(), 15.0, delta=0.5)

            # 3. 备节点（LS.primary=False）不执行巡检
            with mock.patch.object(SV.LS, "primary", return_value=False):
                clock[0] = T0 + 15
                self.assertEqual(sched.step(), 30.0)
                self.assertEqual(ticks, [])

            # 4. 主节点推进至 T0+15 到期精准触发 auto_grab_tick，并把下次等待推进至下一轮 15s
            wait_after = sched.step()
            self.assertEqual(len(ticks), 1)
            self.assertAlmostEqual(wait_after, 15.0, delta=0.5)
            self.assertEqual(FG.load_state()["next_check_at"], round(T0 + 30))

            # 5. 后台线程 loop 收到停机信号立即干净退出不泄漏
            th = threading.Thread(target=sched.loop, daemon=True)
            th.start()
            stop_ev.set()
            sched.wake.set()
            th.join(timeout=2.0)
            self.assertFalse(th.is_alive())
        finally:
            FG.clear_grab_wake_hook(sched.wake.set)

    def test_1254_r2_concurrent_auto_grab_tick_calls_pools_once(self):
        """#1254 R2 熔断回归：双线程在 T0+15 并发进入 auto_grab_tick，以及锁外读旧态后入锁前被推进，pools() 均严格最多 1 次。"""
        from contextlib import contextmanager
        import threading

        cfg = self._cfg(public_max=4, private_max=4)
        self.plat.specs["p-pub-a"][0]["quantityAvailable"] = 0
        cli = self._login(T0)
        FG.update_settings({"interval_s": 15}, account="boss", t=T0)
        FG.create_task(cfg, {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A}, account="boss", t=T0)
        self.assertEqual(FG.load_state()["next_check_at"], round(T0 + 15))

        # 场景 A：双线程并发进入 auto_grab_tick（线程 1 持锁调 pools 时放行线程 2 尝试并入）
        entered = threading.Event()
        release = threading.Event()
        pool_calls = 0
        orig_pools = cli.pools

        def _slow_pools():
            nonlocal pool_calls
            pool_calls += 1
            entered.set()
            release.wait(timeout=2.0)
            return orig_pools()

        cli.pools = _slow_pools
        t1 = threading.Thread(target=lambda: FO.auto_grab_tick(cfg, hosts=[], t=T0 + 15, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None))
        t1.start()
        self.assertTrue(entered.wait(timeout=2.0))
        FO.auto_grab_tick(cfg, hosts=[], t=T0 + 15, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None)
        release.set()
        t1.join(timeout=2.0)
        self.assertEqual(pool_calls, 1)
        self.assertEqual(FG.load_state()["next_check_at"], round(T0 + 30))

        # 场景 B：模拟锁外读完旧态后、进入 _platform_slot 前 next_check_at 已被推进至 T0+45，锁内二次校验必拦下
        FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 30)))
        orig_slot = FO._platform_slot
        advanced = False

        @contextmanager
        def _advancing_slot(*a, **kw):
            nonlocal advanced
            if not advanced:
                advanced = True
                FG.edit_state(lambda d: d.update(next_check_at=round(T0 + 45)))
            with orig_slot(*a, **kw) as c:
                yield c

        pool_calls = 0
        cli.pools = lambda: (_ for _ in ()).throw(AssertionError("锁内二次校验未拦截过期读态"))
        with mock.patch.object(FO, "_platform_slot", side_effect=_advancing_slot):
            FO.auto_grab_tick(cfg, hosts=[], t=T0 + 30, client=cli, notify_fn=lambda m, **kw: None, human=lambda: None)
        self.assertTrue(advanced)
        self.assertEqual(pool_calls, 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
