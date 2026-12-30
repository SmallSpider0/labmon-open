"""Issue #321 平台异常停机自动核对并重新开机保卡的离线测试。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 python3.11 -m unittest tests.test_auto_recover -v
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, isolated, make_token, memory_request, probe_out  # noqa: E402
from test_fleetops import FleetPlat, PRIV, PUB, cfg as plat_fleet_cfg  # noqa: E402
from tests.sizes import MediumTest  # noqa: E402

from labmon import config as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import save_json  # noqa: E402


def _jwt_with_exp(exp: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps({"exp": round(exp)}).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


def _clone_cfg(job_name: str, port: int, pool_id: str = "p1") -> dict:
    return {
        "taskName": job_name,
        "poolId": pool_id,
        "machineAmount": 1,
        "envMap": {},
        "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/team"}],
        "cloneTaskRoleVOList": [{
            "taskRoleName": "taskRole1",
            "imageName": "reg/ubuntu:aa",
            "specificationId": "s",
            "runCmd": "/etc/init.d/ssh restart && sleep infinity",
            "cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": port}],
        }],
    }


class AutoRecoverTest(MediumTest):
    def test_recover_cached_state(self):
        path = F.state_file("auto_recover.json")
        save_json(path, {"policies": {"slot": {"values": [1]}}})
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            self.assertIsNone(FO.next_recover_due_at(10))
            FO.auto_recover_state()["policies"]["slot"]["values"].append(2)
            self.assertEqual(FO.auto_recover_state()["policies"]["slot"]["values"], [1])
            self.assertIsNone(FO.next_recover_due_at(10))
            self.assertEqual(loads.call_count, 1)
            F.edit_state(path.name, lambda d: d.update(lease_owner="old", retry={"slot": {}}), strict=True)
            loads.reset_mock()
            with mock.patch.object(LS, "ident", return_value="new"):
                self.assertEqual(FO.next_recover_due_at(20), 20)
            self.assertIn("slot", FO.auto_recover_state()["retry"])
            self.assertEqual(loads.call_count, 1)

    def test_recover_invalid_state(self):
        path = F.state_file("auto_recover.json")
        save_json(path, [])
        with self.assertRaises(AttributeError):
            FO.auto_recover_state()
        FO.write_atomic(path, "{")
        self.assertEqual(FO.auto_recover_state()["retry"], {})
        path.unlink()
        self.assertEqual(FO.auto_recover_state()["retry"], {})

    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"LABMON_SECRETS": str(self.d / "secrets")}))
        self.plat = FleetPlat(lag=0, submit_return_id=True, memory=True)
        FO.SESS.update(cli=None, at=None, user=None, tried=True)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, tried=False))

    def _cfg(self, **extra) -> dict:
        c = plat_fleet_cfg(self.plat.url)
        c.update(auto_recover=True, auto_recover_min=3, auto_recover_cool_min=30)
        c.update(extra)
        return c

    def _login_sess(self, now: float, ttl_s: float = 40 * 3600) -> P.Client:
        cli = P.Client(self.plat.url)
        def transport(req, timeout):
            u = urlsplit(req.full_url)
            query = {k: v[0] for k, v in parse_qs(u.query).items()}
            result = self.plat.api(req.method, u.path.removeprefix("/api"), query,
                                   json.loads(req.data) if req.data else None, req.headers)
            return io.BytesIO(json.dumps(result).encode())
        cli._open = transport
        tok = _jwt_with_exp(now + ttl_s)
        self.plat.tokens.add(tok)
        cli.token = tok
        FO.SESS.update(cli=cli, at=round(now), user="u", pending=None, tried=True)
        P.save_session(cli, "u", now)
        FO._mark_session_ok(now)
        return cli

    def _save_boot(self, sid: str, job: str, port: int, *, pool: str = PRIV, dropped: dict | None = None):
        b = FO.boot()
        e = {"holder": job, "job": job, "pool": pool, "ports": {"22": str(port)}, "clone": _clone_cfg(job, port)}
        if dropped is not None:
            e["dropped"] = dropped
        b[sid] = e
        save_json(F.state_file("boot.json"), b)

    def _set_fleet_down(self, sid: str, *, fails: int, since: float | None, down: str | None = "连不上"):
        sts = F._load_state()
        sts[sid] = {
            "started": (since or 1_800_000_000) - 86400,
            "last": (since or 1_800_000_000) - 60,
            "fails": fails,
            "since": since,
            "down": down,
            "sample": {"state": "keepalive", "work": []},
        }
        F._save_state(sts)

    def _set_fleet_online(self, sid: str, now: float):
        sts = F._load_state()
        sts[sid] = {
            "started": now - 86400,
            "last": now - 10,
            "fails": 0,
            "since": None,
            "down": None,
            "sample": {"state": "keepalive", "work": []},
        }
        F._save_state(sts)

    def test_single_blip_and_threshold_not_triggered(self):
        """单次瞬断（fails=1）或失联不足门槛（< 3m）绝不触发、不查平台。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0

        # fails=1 即使时间够也不触发
        self._set_fleet_down("a", fails=1, since=now - 600, down=None)
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

        # fails=2 但持续仅 120s (< 180s) 不触发
        self._set_fleet_down("a", fails=2, since=now - 120, down=None)
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

    def test_platform_still_running_enters_fast_recheck_and_respects_cooldown(self):
        """开启自动拉起且有有效克隆时，首次确认作业仍在运行/排队标故障待修并走 15s 轻巡检，冷却期内不重查。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 1
        self._set_fleet_down("a", fails=3, since=now - 300)

        started = []
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(started, [])
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])
        ar = FO.auto_recover_state()
        self.assertIn("a", ar["platform_fault"])
        self.assertEqual(ar["cooldown"]["a"]["until"], round(now + FO.FAULT_RECHECK_S))

        # 15s 轻巡检冷却期内（10 秒后）不再查平台
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now + 10, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(self.plat.calls, [])

        # 15s 到期且平台返回排队中（runningCount=0, status="pending"）同样视为活跃、不动平台
        self.plat.jobs[0]["runningCount"] = 0
        self.plat.jobs[0]["status"] = "pending"
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now + FO.FAULT_RECHECK_S, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(started, [])
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])

    def test_platform_stopped_recovers_fleet_and_keeps_alive(self):
        """平台确认已停机：自动按 boot.json 克隆配置提交新作业，组内他人机只拉起保活并通知持有人与管理员。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cli = self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 绑定人员 AA → 账号 alice 以便校验持有人通知
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
        U.add("boss", "admin", "init", person="BB")
        U.add("alice", "user", by="boss", person="AA")
        called = []
        notices = FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=lambda kind, c, **kw: called.append((kind, kw)))
        self.assertEqual([msg.severity for msg in notices], ["info"])
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], "recover")
        self.assertEqual(called[0][1]["ids"], ["a"])

        # 执行 run_recover 完整提交流程（用假 ssh 与 ka_start）
        save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "ids": ["a"], "servers": {"a": {}},
                                            "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of("recover", cfg, ["a"])]})
        notified = []
        ka_called = []
        with mock.patch.object(FO, "notify", side_effect=lambda msgs, **kw: notified.append((msgs, kw))), \
             mock.patch.object(F, "ka_start", side_effect=lambda s, c, who, fn: (ka_called.append(s["id"]), ("ok", "started"))[1]):
            FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, ssh_poll=0.01,
                           probe=lambda sid: ("keepalive", ""), ssh_fn=lambda s, cmd, timeout=60: (0, "", ""),
                           forget_fn=lambda s: None, t=now, down_since=round(now - 300))
        op = FO.op()
        self.assertFalse(op.get("active"))
        self.assertIsNone(op.get("error"), op)
        self.assertEqual(ka_called, ["a"])
        # 管理员通知 + 持有人 alice 通知
        self.assertTrue(any(not kw.get("to") for _, kw in notified))
        self.assertTrue(any(kw.get("to") == ["alice"] for _, kw in notified))
        self.assertEqual({msg.severity for msgs, _ in notified for msg in msgs}, {"info"})
        # boot.json 已更新为新作业，src="自动拉起"
        b = FO.boot()["a"]
        self.assertEqual(b["src"], "自动拉起")
        # 审计事件记入 auto_recover
        evs = [e for e in records(host="a", cat="op") if e.get("kind") == "auto_recover"]
        self.assertTrue(any("自动拉起" in e["msg"] for e in evs))

    def test_mine_host_recover_launches_worker(self):
        """自用主机异常停机：自动拉起后走 mine_up 拉起 worker（不走 keepalive）。"""
        now = 1_800_000_000.0
        hf = self.d / "hosts.toml"
        hf.write_text(f"""
[[hosts]]
id = "29"
label = "29（自用）"
ssh = "root@192.0.2.29"
port = 15155
platform = "{self.plat.url}"
platform_user = "u"
platform_job = "ALICE"
platform_holder = "ALICE"
platform_pool = "{PRIV}"
lease_days = 7

[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
auto_recover = true
auto_recover_min = 3
auto_recover_cool_min = 30
""")
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            cfg = F.conf()
            cli = self._login_sess(now)
            self._save_boot("29", "ALICE", 15155)
            for j in self.plat.jobs:
                if j["taskName"] == "ALICE":
                    j["runningCount"] = 0
            hosts = [{"id": "29", "health": {"state": "down", "fails": 3, "since": now - 300}}]
            called = []
            FO.auto_recover_tick(cfg, hosts=hosts, t=now, start_fn=lambda kind, c, **kw: called.append((kind, kw)))
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][1]["ids"], ["29"])

            save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "ids": ["29"], "servers": {"29": {}},
                                                "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of("recover", cfg, ["29"])]})
            worker_started = []
            with mock.patch.object(FO, "notify"), \
                 mock.patch.object(FO.R, "begin"), \
                 mock.patch.object(FO.R, "after", side_effect=lambda hid, label, end, **kw: (worker_started.append(hid), "worker 已拉起")[1]):
                FO.run_recover(cfg, cli, ["29"], pace=0, poll=0.01, ssh_poll=0.01,
                               ssh_fn=lambda s, cmd, timeout=60: (0, "", ""), forget_fn=lambda s: None,
                               t=now, down_since=round(now - 300))
            self.assertEqual(worker_started, ["29"])
            self.assertIsNone(FO.op().get("error"))

    def test_circuit_breaker_and_reset_after_online(self):
        """同一次掉线失败即熔断绝不重试；重新上线后再次掉线可触发新一轮。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 第一次启动失败 -> 立刻熔断
        def boom(*a, **kw):
            raise P.PlatformError("卡位已满")
        msgs = FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=boom)
        self.assertTrue(any("不再重试" in m for m in msgs))
        self.assertIs(FO.auto_recover_state()["tried"]["a"]["ok"], False)

        # 同一次掉线（since 不变）再次 tick：绝不再查平台、绝不重试
        self.plat.calls.clear()
        called = []
        FO.auto_recover_tick(cfg, hosts=[], t=now + 600, start_fn=lambda *a, **kw: called.append(a))
        self.assertEqual(self.plat.calls, [])
        self.assertEqual(called, [])

        # 主机重新上线 -> 清除旧熔断记录
        self._set_fleet_online("a", now + 1200)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 1200, start_fn=lambda *a, **kw: called.append(a))
        self.assertNotIn("a", FO.auto_recover_state()["tried"])

        # 再次发生新掉线 -> 允许触发新一轮
        self._set_fleet_down("a", fails=3, since=now + 1800)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 2100, start_fn=lambda *a, **kw: called.append(a))
        self.assertEqual(len(called), 1)

    def test_auth_lost_never_logs_in_and_dedupes_alert(self):
        """登录态失效或核对遇 AuthError：绝不尝试登录，按掉线事件去重推 1 次紧急告警，且并发核对 SESS['cli']。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._save_boot("a", "AA", 15001)
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 未登录状态：不调平台，发 1 次紧急告警
        self.plat.calls.clear()
        msgs1 = FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])
        self.assertEqual(len(msgs1), 1)
        self.assertIn("自动续登", msgs1[0])

        # 同次掉线再次 tick：去重不再刷屏
        msgs2 = FO.auto_recover_tick(cfg, hosts=[], t=now + 120)
        self.assertEqual(msgs2, [])

        # 已登录但服务端令牌被顶掉 -> 查 jobs 遇 AuthError -> logout + 发 1 次紧急告警
        self._set_fleet_online("a", now + 300)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 300)
        self._set_fleet_down("a", fails=3, since=now + 600)
        self._login_sess(now + 600)
        self.plat.tokens.clear()
        self.plat.calls.clear()
        msgs3 = FO.auto_recover_tick(cfg, hosts=[], t=now + 900)
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])
        self.assertEqual(len(msgs3), 1)
        self.assertIsNone(FO.SESS["cli"])
        self.assertEqual(FO.session(now + 900)["state"], "expired")

        # 并发保护：核对途中 SESS["cli"] 已被首页补登换成新会话，绝不误清它
        self._set_fleet_online("a", now + 1200)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 1200)
        self._set_fleet_down("a", fails=3, since=now + 1500)
        old_cli = self._login_sess(now + 1500)
        new_cli = P.Client(self.plat.url)
        new_cli.token = _jwt_with_exp(now + 40 * 3600)

        def swap_and_raise(name=""):
            FO.SESS["cli"] = new_cli
            raise P.AuthError("旧令牌失效")

        with mock.patch.object(old_cli, "jobs", side_effect=swap_and_raise):
            FO.auto_recover_tick(cfg, hosts=[], t=now + 1800)
        self.assertIs(FO.SESS["cli"], new_cli)

    def test_skip_recover_and_off_and_standby_and_route_auth(self):
        """豁免主机只读核对，已关机主机和备用节点跳过；豁免接口需要管理员平台操作权限。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cfg["servers"] = [s for s in cfg["servers"] if s["id"] != "b"]
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self._save_boot("b", "BB", 15002, pool=PUB, dropped={"t": round(now - 600), "holder": "BB", "port": 15002, "pool": PUB})
        self.plat.jobs[0]["runningCount"] = 0
        self.plat.jobs[5]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)
        self._set_fleet_down("b", fails=3, since=now - 300)

        # 豁免的 a 只做一次按名核对，已删登记的 b 不参与。
        FO.set_skip_recover("a", True, cfg=cfg, account="boss", t=now)
        self.plat.calls.clear()
        start = mock.Mock()
        FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=start)
        self.assertEqual([(path, body["taskName"]) for path, _, body in self.plat.calls], [("/workManage/list", "AA")])
        start.assert_not_called()
        self.plat.calls.clear()

        # b 关了机、登记还没删成（dropped.pending，finish_drops 下一轮再删；#638 审查）：还登记着也不当异常停机拉起
        self._save_boot("b", "BB", 15002, pool=PUB, dropped={"t": round(now - 600), "holder": "BB", "port": 15002, "pool": PUB, "pending": True})
        FO.auto_recover_tick(self._cfg(), hosts=[], t=now, start_fn=start)
        self.assertEqual(self.plat.calls, [])

        # 取消豁免且冷却到期，备用节点仍跳过。
        FO.set_skip_recover("a", False, cfg=cfg, account="boss", t=now)
        with mock.patch.object(LS, "primary", return_value=False):
            FO.auto_recover_tick(cfg, hosts=[], t=now + 1800, start_fn=start)
            self.assertEqual(self.plat.calls, [])

        # HTTP 路由鉴权校验：普通用户 403，管理员+ops 200
        hf = self.d / "hosts.toml"
        hf.write_text(f"""
[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
auto_recover = true

[[fleet.servers]]
id = "a"
holder = "AA"
ssh = "root@192.0.2.29"
port = 15001
pool = "{PRIV}"
""")
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
            path = "/fleet/op/skip_recover"
            body = {"id": "a", "skip": True}
            member = make_token("reader", "user", ("read", "project"))
            self.assertEqual(memory_request(path, member, body=body)[0], 403)
            code, _, data = memory_request(path, make_token(), body=body)
            self.assertEqual(code, 200)
            self.assertIn("a", json.loads(data)["auto_recover"]["skip"])

    def test_fleet_low_load_mem_limit_fallback_and_conf_validation(self):
        """顺带校验 _fleet_low_load 支持 mem.limit 与 mem_limit，以及 [fleet] 新配置边界校验。"""
        cfg = self._cfg()
        # mem.limit 嵌套结构高占用应被拦截
        self.assertFalse(FO._fleet_low_load({"mem_anon": 40, "mem": {"limit": 100}}, cfg))
        self.assertTrue(FO._fleet_low_load({"mem_anon": 10, "mem": {"limit": 100}}, cfg))
        self.assertFalse(FO._fleet_low_load({"mem_anon": 40, "mem_limit": 100}, cfg))

        bad = self.d / "bad.toml"
        bad.write_text("[fleet]\nauto_recover = 'yes'\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)
        bad.write_text("[fleet]\nauto_recover = true\nauto_recover_min = 0\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)
        bad.write_text("[fleet]\nauto_recover = true\nauto_recover_cool_min = 1\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)

    def test_admin_holder_dedup_on_auto_recover(self):
        """异常停机自动拉起通知：持有人即管理员不重推，已入池服务器不推普通成员，未入池普通持有人文案改写为联系管理员（#486）。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        hf = self.d / "hosts.toml"
        hf.write_text(
            '[fleet]\ninterval = 600\n\n'
            '[[hosts]]\nid = "c"\nssh = "root@198.51.100.27"\nport = 15003\n\n'
            '[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "c"\nholder = "CC"\nssh = "root@198.51.100.27"\nport = 15003\npool = "P"\n\n'
            '[pools.pool]\nlabel = "共有池"\nhosts = ["c"]\n'
        )
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}, "CC": {}})
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            with mock.patch.object(F, "conf", return_value=cfg):
                U.add("boss", "admin", "init", person="AA")        # a 的持有人本身是管理员
                U.add("bb_user", "user", by="boss", person="BB")   # b 未入池，普通持有人
                U.add("cc_user", "user", by="boss", person="CC")   # c 已入池，普通持有人
            self._save_boot("a", "AA", 15001)
            self._save_boot("b", "BB", 15002, pool=PUB)
            self._save_boot("c", "CC", 15003, pool=PUB)
            self._set_fleet_down("a", fails=3, since=now - 300)
            self._set_fleet_down("b", fails=3, since=now - 300)
            self._set_fleet_down("c", fails=3, since=now - 300)
            # 未登录时三台触发登录失效紧急告警：管理员只走全局 out，定向 notify_fn 只含未入池普通持有人 bb_user
            sent_to = []
            msgs = FO.auto_recover_tick(cfg, hosts=[], t=now, notify_fn=lambda ms, to=None: sent_to.append((ms, to)))
            self.assertEqual(len(msgs), 3)
            self.assertEqual([to for _, to in sent_to], [["bb_user"]])
            self.assertIn("联系管理员处理", sent_to[0][0][0])
            self.assertNotIn("自动续登", sent_to[0][0][0])
            self.assertTrue(any("自动续登" in m for m in msgs))

    def test_failed_followup_probe_still_needs_two_good_samples(self):
        now = 1_800_000_000.0
        cfg = self._cfg()
        F._save_state({"a": {"fails": 3, "since": now - 600, "down": "连不上"}})
        F.tick(now, fetch_fn=lambda s: (None, "超时"), cfg=cfg, force="a", suppress_up=True)
        self.assertEqual(F._load_state()["a"]["down"], "连不上")
        raw = probe_out(clock=now + 60, started=now - 60)
        F.tick(now + 60, fetch_fn=lambda s: (raw, None), cfg=cfg, force="a")
        self.assertEqual(F._load_state()["a"]["down"], "连不上")
        msgs = F.tick(now + 120, fetch_fn=lambda s: (raw, None), cfg=cfg, force="a")
        self.assertIsNone(F._load_state()["a"]["down"])
        self.assertEqual(sum("恢复连接" in m for m in msgs), 1)

    def test_probe_suppress_up_keeps_other_host_lease_and_fleet_ops(self):
        """#808：_probe(suppress_up=True) 仅抑制当前主机的恢复连接推送，仍记 fleet_up 并清 down，且不吞掉其他主机的租期提醒与保活异常。"""
        from labmon import records as RC
        now = 1_800_000_000.0
        cfg = self._cfg()
        # a 此前已掉线；b 正常在线但刚进入 6h 租期提醒窗
        F._save_state({
            "a": {"fails": 3, "since": now - 600, "down": "连不上", "started": now - 86400, "warned": []},
            "b": {"fails": 0, "down": None, "started": now - 7 * 86400 + 3 * 3600, "warned": []},
        })
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
        with mock.patch.object(F, "conf", return_value=cfg):
            U.add("boss", "admin", "init", person="AA")
            U.add("bb_user", "user", by="boss", person="BB")
        raw_a = probe_out(clock=now, started=now - 60)
        groups, per_user = {}, {}
        ret = F.tick(now, fetch_fn=lambda s: (raw_a, None), cfg=cfg, force="a",
                     groups=groups, per_user=per_user, suppress_up=True)
        # a 的恢复连接被抑制，但 b 的租期提醒完整保留在管理员与持有人通道
        self.assertFalse(any("恢复连接" in m for m in ret), ret)
        self.assertTrue(any("BB" in m and "租期将到" in m for m in groups.get("host_lease") or []), groups)
        self.assertIn("bb_user", per_user)
        self.assertTrue(any("租期将到" in m for m in per_user["bb_user"]), per_user)
        # a 的 down 状态已清除，且 fleet_up 事件仍落库
        st = F._load_state()["a"]
        self.assertIsNone(st.get("down"))
        self.assertEqual((st["fails"], st["link_recovered"]), (0, now))
        self.assertNotEqual(FO._probe_sample("a", None)[0], "down")
        again = F.tick(now + 60, fetch_fn=lambda s: (raw_a, None), cfg=cfg, force="a")
        self.assertFalse(any("恢复连接" in m for m in again), again)
        evs = [e for e in RC.records(since=now - 60) if e.get("kind") == "fleet_up" and e.get("host") == "a"]
        self.assertEqual(len(evs), 1)
        # _probe(suppress_up=True) 会把 suppress_up 透传给 F.tick 并照常调 notify_tick
        pushed = []
        with mock.patch.object(FO.F, "tick", side_effect=lambda **kw: (
            self.assertTrue(kw.get("suppress_up")),
            kw["groups"].setdefault("host_lease", []).append("租期将到：BB 剩 3 小时"),
            kw["per_user"].setdefault("bb_user", []).append("BB（b）租期将到：剩 3 小时"),
            [],
        )[-1]), mock.patch.object(FO.F, "notify_tick", side_effect=lambda g, u: pushed.append((g, u))):
            FO._probe("a", suppress_up=True)
        self.assertEqual(pushed, [({"host_lease": ["租期将到：BB 剩 3 小时"]}, {"bb_user": ["BB（b）租期将到：剩 3 小时"]})])

    def _init_recover_op(self, cfg: dict, sid: str) -> None:
        save_json(F.state_file("op.json"), {
            "kind": "recover", "active": True, "ids": [sid], "servers": {sid: {}},
            "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of("recover", cfg, [sid])],
        })

    def test_preflight_transient_backoff_recovers_and_exhausts(self):
        """提交前瞬态错误按 2m→5m→10m 退避并在恢复后拉起，超过 3 次转硬熔断且不残留 R.begin 状态。"""
        now = 1_800_000_000.0
        cfg = self._cfg(private_max=4)
        cli = self._login_sess(now)
        self._save_boot("a", "AA", 15001, pool=PRIV)
        since = round(now - 300)
        cur = now
        for i, delay in enumerate(FO.RECOVER_RETRY_DELAYS_S, 1):
            self._init_recover_op(cfg, "a")
            with mock.patch.object(FO, "notify"), \
                 mock.patch.object(FO.FB, "check", side_effect=P.TransientError("502")), \
                 mock.patch.object(FO.R, "begin") as r_begin:
                FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, t=cur, down_since=since)
            r_begin.assert_not_called()
            ar = FO.auto_recover_state()
            self.assertNotIn("a", ar["tried"])
            self.assertEqual(ar["retry"]["a"]["attempts"], i)
            self.assertEqual(ar["cooldown"]["a"]["until"], round(cur + delay))
            cur += delay
        # 第 4 次仍瞬态失败 -> 耗尽预算转硬熔断
        self._init_recover_op(cfg, "a")
        with mock.patch.object(FO, "notify") as ntf, \
             mock.patch.object(FO.FB, "check", side_effect=P.TransientError("502")):
            FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, t=cur, down_since=since)
        tr = FO.auto_recover_state()["tried"]["a"]
        self.assertIs(tr["ok"], False)
        self.assertIs(tr["submit_sent"], False)
        self.assertTrue(tr["final"])
        ntf.assert_called()

    def test_submit_intent_persisted_blocks_resubmit_and_refused_aborts_renew(self):
        """发出 submit 前落盘 submit_sent=True，提交后超时/崩溃重启绝不重提；Refused 撤回 submit_sent 并回滚 R.begin。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cli = self._login_sess(now)
        self._save_boot("a", "AA", 15001, pool=PRIV)
        self.plat.jobs[0]["runningCount"] = 0
        since = round(now - 300)
        self._set_fleet_down("a", fails=3, since=since)

        # 1) 提交后超时：submit 前已落盘 submit_sent=True，异常后保持绝对硬熔断
        self._init_recover_op(cfg, "a")
        seen_persisted = []

        def submit_boom(c):
            seen_persisted.append(FO.auto_recover_state()["tried"]["a"])
            raise OSError("连接中断")

        with mock.patch.object(FO, "notify"), mock.patch.object(cli, "submit", side_effect=submit_boom):
            FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, t=now, down_since=since)
        self.assertEqual(seen_persisted[0]["phase"], "submitting")
        self.assertIs(seen_persisted[0]["submit_sent"], True)
        tr = FO.auto_recover_state()["tried"]["a"]
        self.assertIs(tr["submit_sent"], True)
        self.assertIs(tr["ok"], False)
        self.assertEqual(tr["phase"], "uncertain")
        # 模拟重启后再次 tick：绝不重提
        start = mock.Mock()
        FO.auto_recover_tick(cfg, hosts=[], t=now + 600, start_fn=start)
        start.assert_not_called()

        # 2) 平台明确 Refused：撤回 submit_sent=False，撤销 R.begin
        save_json(F.state_file("auto_recover.json"), {})
        self._init_recover_op(cfg, "a")
        created_tok = {"t": now, "loss": None}
        with mock.patch.object(FO, "notify"), \
             mock.patch.object(FO.C, "is_scm_slot", return_value=True), \
             mock.patch.object(FO.R, "begin", return_value=created_tok), \
             mock.patch.object(FO.R, "abort") as r_abort, \
             mock.patch.object(cli, "submit", side_effect=P.Refused("规格拒绝")):
            FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, t=now, down_since=since)
        r_abort.assert_called_once_with("a", created_tok)
        tr2 = FO.auto_recover_state()["tried"]["a"]
        self.assertIs(tr2["submit_sent"], False)
        self.assertEqual(tr2["phase"], "refused")

    def test_public_pool_full_waits_dedupes_alert_and_recovers(self):
        """明确容量拒收后持续守候，恢复空卡后自动拉起。"""
        now = 1_800_000_000.0
        cfg = self._cfg(public_max=4)
        cli = self._login_sess(now)
        self._save_boot("b", "BB", 15002, pool=PUB)
        for j in self.plat.jobs:
            if j.get("poolName") == PUB:
                j["runningCount"] = 0
        b_boot = FO.boot()
        b_boot["b"]["clone"]["poolId"] = "p2"
        save_json(F.state_file("boot.json"), b_boot)
        original = cli.submit
        cli.submit = mock.Mock(side_effect=P.Refused("capacity"))
        since = round(now - 300)
        notified = []
        cur = now
        for i, delay in enumerate((15, 15, 15), 1):
            self._init_recover_op(cfg, "b")
            with mock.patch.object(FO, "notify", side_effect=lambda ms, **kw: notified.append(ms)):
                FO.run_recover(cfg, cli, ["b"], pace=0, poll=0.01, t=cur, down_since=since)
            ar = FO.auto_recover_state()
            self.assertNotIn("b", ar["tried"])
            self.assertEqual(ar["retry"]["b"]["kind"], "pool_full")
            self.assertEqual(ar["retry"]["b"]["pool_attempts"], i)
            self.assertEqual(ar["cooldown"]["b"]["until"], round(cur + delay))
            cur += delay
        # 满卡候补通知按事件去重只发 1 次
        self.assertEqual(len(notified), 1)
        self.assertIn("自动候补中", notified[0][0])
        self.assertEqual(notified[0][0].severity, "info")
        self._init_recover_op(cfg, "b")
        FO.run_recover(cfg, cli, ["b"], pace=0, t=now + 1810, down_since=since)
        self.assertEqual(FO.auto_recover_state()["retry"]["b"]["next_at"], now + 1825)
        cli.submit = original
        self.plat.avail["p2"] = 1
        self._init_recover_op(cfg, "b")
        with mock.patch.object(FO, "notify"), \
             mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_recover(cfg, cli, ["b"], pace=0, poll=0.01, ssh_poll=0.01,
                           probe=lambda sid: ("keepalive", ""), ssh_fn=lambda s, cmd, timeout=60: (0, "", ""),
                           forget_fn=lambda s: None, t=now + 4000, down_since=since)
        self.assertIs(FO.auto_recover_state()["tried"]["b"]["ok"], True)

    def test_run_recover_triggers_wake_hook_after_releasing_op(self):
        """run_recover 结束释放 op 锁后立即触发唤醒钩子，实现多台公用池无缝接力。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cli = self._login_sess(now)
        self._save_boot("a", "AA", 15001, pool=PRIV)
        self._init_recover_op(cfg, "a")
        states_at_wake = []
        wake = lambda: states_at_wake.append(FO.op().get("active"))  # noqa: E731
        FO.set_wake_hook(wake)
        self.addCleanup(FO.clear_wake_hook, wake)
        with mock.patch.object(FO, "notify"), \
             mock.patch.object(F, "ka_start", return_value=("ok", "started")):
            FO.run_recover(cfg, cli, ["a"], pace=0, poll=0.01, ssh_poll=0.01,
                           probe=lambda sid: ("keepalive", ""), ssh_fn=lambda s, cmd, timeout=60: (0, "", ""),
                           forget_fn=lambda s: None, t=now, down_since=round(now - 300))
        self.assertEqual(states_at_wake, [False])


if __name__ == "__main__":
    unittest.main()
