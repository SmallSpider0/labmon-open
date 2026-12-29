"""Issue #917/#934 平台自动续登（定期探活、临期无感续登、单飞锁、防互踢冷却、按失败类型二分退避自愈与硬熔断）离线测试。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 python3.11 -m unittest tests.test_auto_relogin -v
"""
from __future__ import annotations

import base64
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, make_token, post_req  # noqa: E402
from sizes import MediumTest  # noqa: E402
from test_fleetops import FleetPlat, PRIV, cfg as plat_fleet_cfg  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_NO_NOTIFY"] = "1"
os.environ["LABMON_NO_KEYCHAIN"] = "1"

from labmon import config as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402


def _post(url: str, body: dict, token: str) -> tuple[int, dict]:
    import urllib.error
    import urllib.request
    req = post_req(url, json.dumps(body).encode("utf-8"))
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _jwt_with_exp(exp: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps({"exp": round(exp)}).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


class AutoReloginTest(MediumTest):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.plat = FleetPlat(lag=0)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_SECRETS": str(self.d / "secrets"),
            "LABMON_HOSTS": NO_HOSTS,
            "LABMON_LAN": "on",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, tried=False, manual_out_dir=None))

    def _cfg(self, **extra) -> dict:
        c = plat_fleet_cfg(self.plat.url)
        c.update(extra)
        return c

    def _reset_plat(self) -> None:
        self.plat.fail.clear()
        self.plat.tokens.clear()
        self.plat.calls.clear()
        FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)

    def _seed_session(self, now: float, ttl_s: float = 40 * 3600, life_s: float = 48 * 3600) -> P.Client:
        cli = P.Client(self.plat.url)
        code = cli.captcha()
        cli.login("u", "pw", code)
        tok = _jwt_with_exp(now + ttl_s)
        self.plat.tokens.add(tok)
        cli.token = tok
        issued = min(now, now + ttl_s - life_s)
        FO.SESS.update(cli=cli, at=round(issued), user="u", tried=True, manual_out_dir=None)
        P.save_session(cli, "u", issued)
        FO._mark_session_ok(now)
        return cli

    def _login_calls(self, start: int = 0) -> list[str]:
        return [c[0] for c in self.plat.calls[start:] if c[0] in ("/user/captchaImage", "/user/login")]

    def test_expiring_silent_relogin_and_min_gap(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_relogin_lead_h=12)
        P.set_secret("platform", "u", "pw")
        self._seed_session(now, ttl_s=6 * 3600)
        mark = len(self.plat.calls)
        res = FO.auto_relogin_tick(cfg, t=now + 60)
        self.assertEqual(res, {"action": "ok", "reason": "expiring"})
        self.assertEqual(self._login_calls(mark), ["/user/captchaImage", "/user/login"])
        sess = FO.session(now + 60, cfg)
        self.assertEqual((sess["state"], sess["relogin_state"], sess["relogin_reason"]), ("ok", "ok", "expiring"))
        self.assertIsNotNone(P.secret("platform-token", "u"))
        # 审计与状态中绝不出现密码与验证码原文
        evs = records(cat="op")
        self.assertTrue(any(e["kind"] == "login" and "临期自动续登" in e["msg"] for e in evs))
        dump = json.dumps(evs, ensure_ascii=False)
        self.assertNotIn("q7Wz", dump)
        # 短间隔保护：即使会话再进入临期，RELOGIN_MIN_GAP_S 内绝不二次续登
        FO.SESS["at"] = round(now - 45 * 3600)
        FO.SESS["cli"].token = _jwt_with_exp(now + 3 * 3600)
        mark2 = len(self.plat.calls)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 600), {"action": "skip", "reason": "min_gap"})
        self.assertEqual(self._login_calls(mark2), [])

    def test_probe_kicked_then_auto_tick_recovers_silently(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_renew=True)
        P.set_secret("platform", "u", "pw")
        self._seed_session(now, ttl_s=40 * 3600)
        self.plat.kick()
        mark = len(self.plat.calls)
        msgs = FO.auto_tick({"hosts": []}, cfg=cfg, t=now + FO.PROBE_INTERVAL_S + 10)
        self.assertEqual(msgs, [])
        paths = [c[0] for c in self.plat.calls[mark:]]
        self.assertEqual(paths, ["/submitWork/getResourcePool/1", "/user/captchaImage", "/user/login"])
        sess = FO.session(now + FO.PROBE_INTERVAL_S + 10, cfg)
        self.assertTrue(sess["logged_in"])
        self.assertEqual((sess["state"], sess["relogin_state"], sess["relogin_reason"]), ("ok", "ok", "expired"))

    def test_init_login_manual_logout_and_reconnect(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now), {"action": "ok", "reason": "init"})
        self.assertEqual(FO.session(now, cfg)["relogin_reason"], "init")
        # 管理员手动退出：后台不再自动抢登
        FO.logout("管理员手动退出", manual=True, account="boss", t=now + 60)
        sess = FO.session(now + 60, cfg)
        self.assertTrue(sess["manual_logout"])
        self.assertEqual(sess["relogin_state"], "manual_logout")
        mark = len(self.plat.calls)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3600), {"action": "skip", "reason": "manual_logout"})
        self.assertEqual(self._login_calls(mark), [])
        # 无验证码一键重连恢复在线并清 manual_logout
        v = FO.reconnect(cfg, account="boss", t=now + 3700)
        self.assertTrue(v["session"]["logged_in"])
        self.assertFalse(v["session"]["manual_logout"])
        self.assertEqual(v["session"]["relogin_reason"], "manual")

    def test_on_demand_login_in_refresh_pools_and_sync(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        # 1. 无会话直接刷新资源池：自动无感登录并拉取池余量
        out = FO.refresh_pools(cfg, t=now)
        self.assertIn("pools", out)
        self.assertTrue(FO.session(now, cfg)["logged_in"])
        # 2. 退出后直接发起 sync（不传任何 code/tok）：第一步自动无感登录完成核对
        FO.logout("测按需登录", manual=True, t=now + 60)
        mark = len(self.plat.calls)
        with mock.patch.object(FO._Run, "human", lambda self: None):
            FO.start("sync", cfg)
            for th in threading.enumerate():
                if th.name == "fleet-sync":
                    th.join(timeout=5)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self._login_calls(mark), ["/user/captchaImage", "/user/login"])
        self.assertTrue(FO.session(now + 120, cfg)["logged_in"])

    def test_single_failure_trips_circuit_no_retry_table(self):
        now = 1_800_000_000.0
        cases = [
            ("no_password", None, None, "no_password", 0),
            ("login_fail", "pw", "login_fail", "auth_refused", 2),
            ("auth_err", "pw", "auth_err", "auth_error", 0),
            ("http_403", "pw", "http_403", "error", 0),
            ("short_token", "pw", "short_jwt", "short_token", 2),
        ]
        for name, pw, mode, exp_kind, exp_calls in cases:
            with self.subTest(case=name), mock.patch.dict(os.environ, {
                "LABMON_STATE": str(self.d / f"st_{name}"),
                "LABMON_SECRETS": str(self.d / f"sec_{name}"),
            }):
                self._reset_plat()
                cfg = self._cfg(auto_relogin=True, auto_renew=True)
                if pw:
                    P.set_secret("platform", "u", pw)
                factory = self._deterministic_fail_factory(mode, now)
                r1 = FO.auto_relogin_tick(cfg, t=now, client_factory=factory)
                self.assertEqual(r1["action"], "failed")
                self.assertEqual(len(self._login_calls()), exp_calls)
                sess = FO.session(now, cfg)
                self.assertEqual((sess["tripped"], sess["relogin_state"], sess["tripped_kind"]), (True, "tripped", exp_kind))
                self.assertIsNone(sess["backoff"])
                mark2 = len(self.plat.calls)
                for step in (60, 3600, 7200):
                    self.assertEqual(FO.auto_relogin_tick(cfg, t=now + step, client_factory=factory), {"action": "skip", "reason": "tripped"})
                self.assertEqual(self._login_calls(mark2), [])
                m1 = FO.session_notices(cfg, hosts=[], t=now + 60)
                self.assertEqual(len(m1), 1)
                self.assertIn("已暂停", m1[0])
                self.assertNotIn("q7Wz", m1[0])
                self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 600), [])

    def _deterministic_fail_factory(self, mode: str | None, now: float):
        if mode == "login_fail":
            self.plat.fail["/user/login"] = "密码错误或账号锁定"
            return None
        if mode == "auth_err":
            def factory(url):
                c = P.Client(url)
                c.captcha = mock.Mock(side_effect=P.AuthError("认证拒绝"))
                return c
            return factory
        if mode == "http_403":
            def factory(url):
                c = P.Client(url)
                c.captcha = mock.Mock(side_effect=urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"")))
                return c
            return factory
        if mode == "short_jwt":
            def factory(url):
                c = P.Client(url)
                orig_login = c.login
                def _short_login(u, p, code):
                    orig_login(u, p, code)
                    c.token = _jwt_with_exp(now + 120)
                c.login = _short_login
                return c
            return factory
        return None

    def test_kick_storm_cooldown_then_trip(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_relogin_cool_min=30)
        P.set_secret("platform", "u", "pw")
        # 第 1 次掉线：自动续登恢复并记录 kick_ts
        FO.logout("被踢1", mark_expired=True, lost_why="令牌失效", t=now)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 10), {"action": "ok", "reason": "expired"})
        # 10 分钟后（< 30 分钟冷却期）再次被踢：进入 cooldown，不发登录请求，告警去重 1 条
        FO.logout("被踢2", mark_expired=True, lost_why="令牌失效", t=now + 600)
        mark = len(self.plat.calls)
        rc = FO.auto_relogin_tick(cfg, t=now + 610)
        self.assertEqual(rc["action"], "cooldown")
        self.assertEqual(self._login_calls(mark), [])
        self.assertEqual(FO.session(now + 610, cfg)["relogin_state"], "cooldown")
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 900), {"action": "skip", "reason": "cooldown"})
        m_cool = FO.session_notices(cfg, hosts=[], t=now + 620)
        self.assertEqual(len(m_cool), 1)
        self.assertIn("冷却", m_cool[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 900), [])
        # 冷却结束后第 2 次自动恢复成功；再被踢第 3 次（2h 窗口满 2 次）升级 kick_storm 熔断
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 2500), {"action": "ok", "reason": "expired"})
        FO.logout("被踢3", mark_expired=True, lost_why="令牌失效", t=now + 4500)
        mark3 = len(self.plat.calls)
        rt = FO.auto_relogin_tick(cfg, t=now + 4510)
        self.assertEqual((rt["action"], rt["kind"]), ("tripped", "kick_storm"))
        self.assertEqual(self._login_calls(mark3), [])
        self.assertEqual(FO.session(now + 4510, cfg)["tripped_kind"], "kick_storm")

    def test_guards_standby_disabled_active_op_and_singleflight(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cases = [
            ("standby", {"auto_relogin": True}, "standby"),
            ("disabled", {"auto_relogin": False}, "disabled"),
            ("op_active", {"auto_relogin": True}, "op_active"),
            ("singleflight", {"auto_relogin": True}, "busy"),
        ]
        for name, extra, exp_reason in cases:
            with self.subTest(guard=name):
                cfg = self._cfg(**extra)
                mark = len(self.plat.calls)
                if name == "standby":
                    with mock.patch.object(LS, "primary", return_value=False):
                        res = FO.auto_relogin_tick(cfg, t=now)
                elif name == "op_active":
                    with mock.patch.object(FO, "op", return_value={"active": True}):
                        res = FO.auto_relogin_tick(cfg, t=now)
                elif name == "singleflight":
                    self.assertTrue(FO._RELOGIN_LOCK.acquire(blocking=False))
                    try:
                        res = FO.auto_relogin_tick(cfg, t=now)
                    finally:
                        FO._RELOGIN_LOCK.release()
                else:
                    res = FO.auto_relogin_tick(cfg, t=now)
                    self.assertEqual(FO.session(now, cfg)["relogin_state"], "off")
                self.assertEqual(res, {"action": "skip", "reason": exp_reason})
                self.assertEqual(self._login_calls(mark), [])

    def test_config_validation_and_real_upstream_view_privacy(self):
        hosts_toml = self.d / "hosts.toml"
        hosts_toml.write_text(
            f'[fleet]\nplatform = "{self.plat.url}"\nplatform_user = "u"\nprivate_pools = ["{PRIV}"]\n'
            f'[[fleet.servers]]\nid = "s1"\nholder = "AA"\nssh = "root@192.0.2.31"\nport = 15001\npool = "{PRIV}"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_toml)}):
            C.set_fleet_auto({"auto_relogin": False, "auto_relogin_lead_h": 8, "auto_relogin_cool_min": 45})
            fc = F.conf()
            self.assertEqual((fc["auto_relogin"], fc["auto_relogin_lead_h"], fc["auto_relogin_cool_min"]), (False, 8, 45))
            for bad in ({"auto_relogin_lead_h": 0}, {"auto_relogin_lead_h": 25}, {"auto_relogin_cool_min": 4}, {"auto_relogin_cool_min": 300}):
                with self.assertRaises(C.ConfigError):
                    C.set_fleet_auto(bad)
            # 真实上游 FO.view + users.view 同进程管理员↔普通用户双序隔离校验
            ov = {"generated": 1_800_000_000, "hosts": [], "projects": [], "fleet": {"ops": FO.view(fc), "servers": []}}
            adm_id = U.Ident(name="boss", role="admin", scopes=frozenset(("admin", "read", "project")), via="token", key="k-adm")
            usr_id = U.Ident(name="amy", role="user", scopes=frozenset(("read", "project")), via="token", key="k-usr")
            admin_v = U.view(adm_id, ov)
            user_v = U.view(usr_id, ov)
            admin_v2 = U.view(adm_id, ov)
            self.assertIn("auto_relogin", admin_v["fleet"]["ops"])
            self.assertEqual(admin_v["fleet"]["ops"]["session"]["relogin_state"], "off")
            self.assertEqual(admin_v["fleet"]["ops"], admin_v2["fleet"]["ops"])
            self.assertNotIn("ops", user_v.get("fleet") or {})

    def test_routes_removed_and_reconnect_auto_config_permissions(self):
        hosts_toml = self.d / "hosts.toml"
        hosts_toml.write_text(
            f'[fleet]\nplatform = "{self.plat.url}"\nplatform_user = "u"\nprivate_pools = ["{PRIV}"]\n'
            f'[[fleet.servers]]\nid = "s1"\nholder = "AA"\nssh = "root@192.0.2.32"\nport = 15001\npool = "{PRIV}"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_toml)}):
            P.set_secret("platform", "u", "pw")
            srv = board(self, scopes=("admin",))
            pub = SV.Listener(("127.0.0.1", 0), srv)
            threading.Thread(target=pub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(pub.server_close)
            self.addCleanup(pub.shutdown)
            lan = f"http://127.0.0.1:{srv.server_address[1]}"
            pub_u = f"http://127.0.0.1:{pub.server_address[1]}"
            adm = os.environ["LABMON_TOKEN"]
            usr = make_token("amy", "user", ("read", "project"))
            # 1. 已移除路由返回 404
            for dead in ("captcha", "login"):
                self.assertEqual(_post(f"{lan}/fleet/op/{dead}", {}, adm)[0], 404)
            # 2. 权限矩阵：普通用户 403、公网无 public_ops 403
            for ep, payload in (("reconnect", {}), ("auto_config", {"auto_relogin": False})):
                self.assertEqual(_post(f"{lan}/fleet/op/{ep}", payload, usr)[0], 403)
                self.assertEqual(_post(f"{pub_u}/fleet/op/{ep}", payload, adm)[0], 403)
            # 3. 内网管理员 logout → manual_logout → reconnect 恢复 → auto_config 落盘
            st, res = _post(f"{lan}/fleet/op/logout", {}, adm)
            self.assertEqual((st, res["session"]["manual_logout"]), (200, True))
            st, res = _post(f"{lan}/fleet/op/reconnect", {}, adm)
            self.assertEqual((st, res["session"]["logged_in"], res["session"]["manual_logout"]), (200, True, False))
            st, res = _post(f"{lan}/fleet/op/auto_config", {"auto_relogin": False, "auto_relogin_lead_h": 6, "auto_relogin_cool_min": 20}, adm)
            self.assertEqual((st, res["auto_relogin"]["enabled"], res["auto_relogin"]["lead_h"], res["auto_relogin"]["cool_min"]), (200, False, 6, 20))

    def test_short_ttl_clamps_lead_h_no_relogin_loop(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_relogin_lead_h=12)
        P.set_secret("platform", "u", "pw")

        def short_ttl_factory(url, ttl_s=10 * 3600):
            c = P.Client(url)
            orig = c.login
            def _login(u, p, code):
                orig(u, p, code)
                tok = _jwt_with_exp(now + ttl_s)
                self.plat.tokens.add(tok)
                c.token = tok
            c.login = _login
            return c

        self.assertEqual(FO.auto_relogin_tick(cfg, t=now, client_factory=short_ttl_factory), {"action": "ok", "reason": "init"})
        mark = len(self.plat.calls)
        # 10h 令牌配 lead_h=12：临期窗口钳位到 5h（过半 TTL），35m/70m/2h 内保持 ok 零重登
        for dt in (35 * 60, 70 * 60, 2 * 3600):
            self.assertEqual(FO.session(now + dt, cfg)["state"], "ok")
            self.assertEqual(FO.auto_relogin_tick(cfg, t=now + dt, client_factory=short_ttl_factory), {"action": "skip", "reason": "ok"})
        self.assertEqual(self._login_calls(mark), [])
        # 过半 TTL（剩 4.5h <= 5h）才进入 expiring 并完成 1 次续登
        self.assertEqual(FO.session(now + 5.5 * 3600, cfg)["state"], "expiring")
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 5.5 * 3600), {"action": "ok", "reason": "expiring"})

    def test_natural_ttl_expiry_not_counted_as_kick(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_relogin_cool_min=60)
        P.set_secret("platform", "u", "pw")
        # 1. 先经历 1 次真实异地被踢恢复，kick_ts 已有 1 条记录
        FO.logout("真实异地被踢", mark_expired=True, lost_why="令牌失效", lost_kind="kicked", t=now)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 10), {"action": "ok", "reason": "expired"})
        # 2. 35 分钟后（> 30m 最小登录间隔，但仍在 60m 异地互踢冷却期内）自然到期：走平滑换新，不进互踢冷却、不增 kick_ts
        FO.SESS["cli"].token = _jwt_with_exp(now + 2400)
        self.assertEqual(FO.probe_session(cfg, t=now + 2000)["action"], "expired")
        mark = len(self.plat.calls)
        res = FO.auto_relogin_tick(cfg, t=now + 2005)
        self.assertEqual(res, {"action": "ok", "reason": "expiring"})
        self.assertEqual(self._login_calls(mark), ["/user/captchaImage", "/user/login"])
        sess = FO.session(now + 2005, cfg)
        self.assertEqual((sess["state"], sess["relogin_state"]), ("ok", "ok"))
        self.assertEqual(len((FO._probe_state().get("relogin") or {}).get("kick_ts") or []), 1)

    def test_relogin_and_start_op_atomic_mutex_and_stale_auth_guard(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        old_cli = self._seed_session(now, ttl_s=6 * 3600)
        entered, release = threading.Event(), threading.Event()

        def slow_factory(url):
            c = P.Client(url)
            orig = c.login
            def _slow_login(u, p, code):
                entered.set()
                release.wait(timeout=5)
                orig(u, p, code)
            c.login = _slow_login
            return c

        out = {}
        t_rl = threading.Thread(target=lambda: out.update(FO.auto_relogin_tick(cfg, t=now + 60, client_factory=slow_factory)))
        t_rl.start()
        self.assertTrue(entered.wait(timeout=5))
        # 后台续登进行中：start() 绝不拿旧会话启动操作，probe_session/refresh_pools 同样原子让路
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("sync", cfg)
        self.assertIn("正在自动续登平台", str(cm.exception))
        self.assertEqual(FO.probe_session(cfg, t=now + 65), {"action": "skip", "reason": "busy"})
        self.assertTrue(FO.refresh_pools(cfg, t=now + 65, human=lambda: None)["cached"])
        release.set()
        t_rl.join(timeout=5)
        self.assertEqual(out, {"action": "ok", "reason": "expiring"})
        new_cli = FO.SESS["cli"]
        self.assertIsNot(new_cli, old_cli)
        # 旧会话令牌报 AuthError 清理：按对象+令牌比对，绝不误清已换上的新会话
        self.assertFalse(FO.logout("旧操作失效", mark_expired=True, expect_cli=old_cli))
        self.assertIs(FO.SESS["cli"], new_cli)
        # 反向互斥：操作已占位时 _auto_login(trigger="auto") 二次检查直接让路且不熔断
        with mock.patch.object(FO, "op", return_value={"active": True}):
            with self.assertRaises(P.PlatformError) as cm2:
                FO._auto_login(cfg, reason="expiring", trigger="auto", t=now + 3600)
        self.assertIn("跳过续登", str(cm2.exception))
        self.assertFalse(FO.session(now + 3600, cfg)["tripped"])

    def test_short_lived_15min_jwt_blocked_by_min_gap_and_trips(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_renew=True)
        P.set_secret("platform", "u", "pw")
        issued_at = [now]

        def short15_factory(url):
            c = P.Client(url)
            orig = c.login
            def _login(u, p, code):
                orig(u, p, code)
                tok = _jwt_with_exp(issued_at[0] + 15 * 60)
                self.plat.tokens.add(tok)
                c.token = tok
            c.login = _login
            return c

        # t0 首登拿到 15 分钟 JWT；5 分钟后剩 600s，probe_session 判自然到期
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now, client_factory=short15_factory), {"action": "ok", "reason": "init"})
        self.assertEqual(FO.probe_session(cfg, t=now + 300)["action"], "expired")
        mark = len(self.plat.calls)
        # 距上次登录不足 1800s 即自然到期：立即熔断 short_token，严禁绕过最小间隔连登
        r2 = FO.auto_relogin_tick(cfg, t=now + 305, client_factory=short15_factory)
        self.assertEqual((r2["action"], r2["kind"]), ("tripped", "short_token"))
        for dt in (600, 1200, 3600):
            issued_at[0] = now + dt
            self.assertEqual(FO.auto_relogin_tick(cfg, t=now + dt, client_factory=short15_factory), {"action": "skip", "reason": "tripped"})
        self.assertEqual(self._login_calls(mark), [])
        msgs = FO.session_notices(cfg, hosts=[], t=now + 310)
        self.assertEqual(len(msgs), 1)
        self.assertIn("已暂停", msgs[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 900), [])

    def test_start_on_demand_login_waits_for_start_release_no_self_lock(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        main_th = threading.current_thread()
        worker_entered = threading.Event()
        orig_auto_login = FO._auto_login
        orig_edit_state = F.edit_state

        def _spy_auto_login(*a, **kw):
            worker_entered.set()
            return orig_auto_login(*a, **kw)

        def _slow_edit_state(name, fn, *a, **kw):
            res = orig_edit_state(name, fn, *a, **kw)
            if name == "op.json" and threading.current_thread() is main_th and not worker_entered.is_set():
                worker_entered.wait(timeout=5)
            return res

        with mock.patch.object(FO._Run, "human", lambda self: None), \
             mock.patch.object(FO, "_auto_login", side_effect=_spy_auto_login), \
             mock.patch.object(F, "edit_state", side_effect=_slow_edit_state):
            FO.start("sync", cfg)
            for th in threading.enumerate():
                if th.name == "fleet-sync":
                    th.join(timeout=5)
        self.assertTrue(worker_entered.is_set())
        self.assertIsNone(FO.op()["error"], FO.op())
        self.assertTrue(FO.session(now + 60, cfg)["logged_in"])

    def test_manual_logout_during_inflight_relogin_discards_result_and_keeps_logged_out(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        self._seed_session(now, ttl_s=6 * 3600)
        entered, release = threading.Event(), threading.Event()

        def slow_factory(url):
            c = P.Client(url)
            orig = c.login
            def _slow_login(u, p, code):
                entered.set()
                release.wait(timeout=5)
                orig(u, p, code)
            c.login = _slow_login
            return c

        out = {}
        th = threading.Thread(target=lambda: out.update(FO.auto_relogin_tick(cfg, t=now + 60, client_factory=slow_factory)))
        th.start()
        self.assertTrue(entered.wait(timeout=5))
        # 在途自动续登等待网络响应期间，管理员主动退出：立即生效且不阻塞
        self.assertTrue(FO.logout("管理员手动退出", manual=True, account="boss", t=now + 65))
        release.set()
        th.join(timeout=5)
        self.assertEqual(out, {"action": "skip", "reason": "manual_logout"})
        sess = FO.session(now + 70, cfg)
        self.assertEqual((sess["logged_in"], sess["manual_logout"], sess["relogin_state"], sess["tripped"]), (False, True, "manual_logout", False))
        self.assertIsNone(FO.SESS["cli"])
        self.assertIsNone(P.secret("platform-token", "u"))
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3600), {"action": "skip", "reason": "manual_logout"})

    def test_auto_renew_gentle_and_force_defer_when_relogin_lock_busy(self):
        now = 1_800_000_000.0
        for mode, left_s, state in (("gentle", 10 * 3600, "keepalive"), ("force", 20 * 60, "job")):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {
                "LABMON_STATE": str(self.d / f"st_busy_{mode}"),
                "LABMON_SECRETS": str(self.d / f"sec_busy_{mode}"),
            }):
                self._reset_plat()
                cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
                self._seed_session(now, ttl_s=40 * 3600)
                end = now + left_s
                F.edit_state("state.json", lambda d, end=end, state=state: d.__setitem__("a", {
                    "started": round(end - 7 * 86400), "fails": 0, "down": False,
                    "sample": {"t": round(now), "state": state, "work": []},
                }))
                # 1) 真实 _RELOGIN_LOCK 被占用（如 refresh_pools 进行中）：暂缓本轮，不记 ok=False，不消耗本期机会
                self.assertTrue(FO._RELOGIN_LOCK.acquire(blocking=False))
                try:
                    msgs1 = FO.auto_renew_tick(cfg, hosts=[], t=now)
                finally:
                    FO._RELOGIN_LOCK.release()
                self.assertEqual(msgs1, [])
                self.assertNotIn("a", FO.auto_renew_state()["tried"])
                # 2) start_fn 抛出瞬态锁忙异常：同样撤回尝试占位不消耗本期机会
                def _busy_start(*a, **kw):
                    raise FO.TransientBusyError("正在自动续登平台，请稍候重试")
                self.assertEqual(FO.auto_renew_tick(cfg, hosts=[], t=now + 30, start_fn=_busy_start), [])
                self.assertNotIn("a", FO.auto_renew_state()["tried"])
                # 3) 释锁后下一轮立刻正常执行自动续租 / 强续
                started = []
                FO.auto_renew_tick(cfg, hosts=[], t=now + 60, start_fn=lambda *a, **kw: started.append((a, kw)))
                self.assertEqual(len(started), 1)
                self.assertEqual(started[0][1]["auto_mode"], mode)

    def test_auto_recover_defers_when_relogin_lock_or_start_busy(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_recover=True, auto_recover_min=3, auto_recover_cool_min=30)
        self._seed_session(now, ttl_s=40 * 3600)
        self.plat.jobs[0]["runningCount"] = 0
        F.edit_state("boot.json", lambda b: b.__setitem__("a", {
            "holder": "AA", "job": "AA",
            "clone": {"taskName": "AA", "cloneTaskRoleVOList": [{"cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": 15001}]}]},
        }))
        F.edit_state("state.json", lambda d: d.__setitem__("a", {"fails": 3, "down": True, "since": round(now - 300)}))
        # 1) 核对前 _RELOGIN_LOCK 被占用：安全暂缓，不记 tried/cooldown
        self.assertTrue(FO._RELOGIN_LOCK.acquire(blocking=False))
        try:
            self.assertEqual(FO.auto_recover_tick(cfg, hosts=[], t=now), [])
        finally:
            FO._RELOGIN_LOCK.release()
        self.assertEqual((FO.auto_recover_state()["tried"], FO.auto_recover_state()["cooldown"]), ({}, {}))
        # 2) 核对后 start 遇瞬态锁忙：撤回尝试占位，不写 cooldown 不发失败告警
        def _busy_start(*a, **kw):
            raise FO.TransientBusyError("正在自动续登平台，请稍候重试")
        self.assertEqual(FO.auto_recover_tick(cfg, hosts=[], t=now + 10, start_fn=_busy_start), [])
        self.assertEqual((FO.auto_recover_state()["tried"], FO.auto_recover_state()["cooldown"]), ({}, {}))
        # 3) 下一轮恢复正常后立刻拉起
        started = []
        FO.auto_recover_tick(cfg, hosts=[], t=now + 20, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0][0], "recover")

    def test_auto_ops_toctou_never_stealth_login_and_recover_drops_stale_cli(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=False, auto_renew=True, auto_recover=True, auto_recover_min=3)
        P.set_secret("platform", "u", "pw")
        # 1) P1-1：手动退出且关闭自动续登后，后台 auto_mode / recover 调 start() 绝不借 trigger="op" 偷登
        FO.logout("手动退出", manual=True, account="boss", t=now)
        mark = len(self.plat.calls)
        for kind, kw in (("renew", {"ids": ["a"], "ack": [], "auto_mode": "gentle"}), ("recover", {"ids": ["a"]})):
            with self.assertRaises(FO.TransientBusyError):
                FO.start(kind, cfg, **kw)
        self.assertEqual(self._login_calls(mark), [])
        self.assertTrue(FO.session(now + 10, cfg)["manual_logout"])
        # 2) P1-2：auto_recover_tick 锁前有会话、进 _RELOGIN_LOCK 前并发 logout(manual=True)，绝不回退旧 cli 打平台
        self._seed_session(now, ttl_s=40 * 3600)
        self.plat.jobs[0]["runningCount"] = 0
        F.edit_state("boot.json", lambda b: b.__setitem__("a", {
            "holder": "AA", "job": "AA",
            "clone": {"taskName": "AA", "cloneTaskRoleVOList": [{"cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": 15001}]}]},
        }))
        F.edit_state("state.json", lambda d: d.__setitem__("a", {"fails": 3, "down": True, "since": round(now - 300)}))
        orig_lock = FO._RELOGIN_LOCK
        class _LogoutOnAcquire:
            def acquire(self, blocking=True, timeout=-1):
                FO.logout("并发退出", manual=True, account="boss", t=now + 20)
                return orig_lock.acquire(blocking=blocking)
            def release(self):
                orig_lock.release()
        mark2 = len(self.plat.calls)
        started = []
        with mock.patch.object(FO, "_RELOGIN_LOCK", _LogoutOnAcquire()):
            FO.auto_recover_tick(cfg, hosts=[], t=now + 20, start_fn=lambda *a, **kw: started.append(a))
        self.assertEqual((self.plat.calls[mark2:], started), ([], []))
        self.assertTrue(FO.session(now + 25, cfg)["manual_logout"])

    def test_relogin_tick_cooldown_trip_and_reconnect_fail_respect_gen_cas(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True, auto_relogin_cool_min=30)
        P.set_secret("platform", "u", "pw")
        # 1) P1-3：auto_relogin_tick 落盘 cooldown 前并发 logout(manual=True)，CAS 放弃脏覆写
        FO.logout("被踢1", mark_expired=True, lost_why="令牌失效", t=now)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 10), {"action": "ok", "reason": "expired"})
        FO.logout("被踢2", mark_expired=True, lost_why="令牌失效", t=now + 600)
        orig_edit = F.edit_state
        fired = [False]
        def _logout_before_cool(name, fn, *a, **kw):
            if name == "session_probe.json" and not fired[0]:
                fired[0] = True
                FO.logout("并发退出", manual=True, account="boss", t=now + 610)
            return orig_edit(name, fn, *a, **kw)
        with mock.patch.object(F, "edit_state", side_effect=_logout_before_cool):
            res = FO.auto_relogin_tick(cfg, t=now + 610)
        self.assertEqual(res, {"action": "skip", "reason": "manual_logout"})
        self.assertEqual(FO.session(now + 615, cfg)["relogin_state"], "manual_logout")
        # 2) P1-4：reconnect() 登录抛 AuthError 期间并发 logout(manual=True)，绝不把 manual_logout 覆盖为 tripped
        entered, release = threading.Event(), threading.Event()
        def fail_factory(url):
            c = P.Client(url)
            def _fail_login(u, p, code):
                entered.set()
                release.wait(timeout=5)
                raise P.AuthError("密码错")
            c.login = _fail_login
            return c
        err_box = []
        th = threading.Thread(target=lambda: err_box.append(self._catch_reconnect(cfg, fail_factory, now + 700)))
        th.start()
        self.assertTrue(entered.wait(timeout=5))
        FO.logout("重连中退出", manual=True, account="boss", t=now + 705)
        release.set()
        th.join(timeout=5)
        self.assertTrue(err_box and isinstance(err_box[0], P.AuthError))
        sess = FO.session(now + 710, cfg)
        self.assertEqual((sess["relogin_state"], sess["tripped"], sess["manual_logout"]), ("manual_logout", False, True))

    def _catch_reconnect(self, cfg, factory, t):
        try:
            FO.reconnect(cfg, client_factory=factory, account="boss", t=t)
        except Exception as exc:
            return exc
        return None

    def test_auto_relogin_rechecks_tripped_after_concurrent_reconnect_failure(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_relogin=True)
        P.set_secret("platform", "u", "pw")
        self._seed_session(now, ttl_s=6 * 3600)
        # 1) auto_relogin_tick 即将获取 _RELOGIN_LOCK 前，并发执行一次失败的 reconnect() 写入 tripped=True
        orig_lock = FO._RELOGIN_LOCK
        ran = [False]
        class _FailReconnectBeforeLock:
            def acquire(self, blocking=True, timeout=-1):
                if not ran[0]:
                    ran[0] = True
                    self.plat_fail_once()
                return orig_lock.acquire(blocking=blocking)
            def release(self):
                orig_lock.release()
            def plat_fail_once(inner):
                self.plat.fail["/user/login"] = "密码已改"
                try:
                    with mock.patch.object(FO, "_RELOGIN_LOCK", orig_lock):
                        try:
                            FO.reconnect(cfg, account="boss", t=now + 30)
                        except P.PlatformError:
                            pass
                finally:
                    self.plat.fail.pop("/user/login", None)
        with mock.patch.object(FO, "_RELOGIN_LOCK", _FailReconnectBeforeLock()):
            mark = len(self.plat.calls)
            res = FO.auto_relogin_tick(cfg, t=now + 60)
        self.assertEqual(res, {"action": "skip", "reason": "tripped"})
        # reconnect 的 1 次失败后，auto_relogin_tick 绝不再发起二次登录且严格保持 tripped=True
        self.assertEqual(self._login_calls(mark), ["/user/captchaImage", "/user/login"])
        self.assertTrue(FO.session(now + 65, cfg)["tripped"])
        # 2) 直调 _auto_login(trigger="auto") 在 tripped=True 时同样防御性拒登不抹熔断
        mark2 = len(self.plat.calls)
        with self.assertRaises(P.PlatformError) as cm:
            FO._auto_login(cfg, reason="expiring", trigger="auto", t=now + 70)
        self.assertIn("已熔断", str(cm.exception))
        self.assertEqual(self._login_calls(mark2), [])
        self.assertTrue(FO.session(now + 75, cfg)["tripped"])


class ReloginBackoffTest(MediumTest):
    """Issue #934：B 类瞬态故障 1h→2h→4h 退避自愈、推送降噪、并发 CAS 与在线态重连。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.plat = FleetPlat(lag=0)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_SECRETS": str(self.d / "secrets"),
            "LABMON_HOSTS": NO_HOSTS,
            "LABMON_LAN": "on",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, tried=False, manual_out_dir=None))

    def _cfg(self, **extra) -> dict:
        c = plat_fleet_cfg(self.plat.url)
        c.update(extra)
        return c

    def _transient_factory(self, mode: str):
        def factory(url):
            c = P.Client(url)
            if mode == "network":
                c.captcha = mock.Mock(side_effect=TimeoutError("timed out"))
            elif mode == "http_502":
                err = urllib.error.HTTPError(url + "/api/user/captchaImage", 502, "Bad Gateway", {}, io.BytesIO(b""))
                c.http.open = mock.Mock(side_effect=err)
            elif mode == "html_maint":
                class _Resp(io.BytesIO):
                    def __enter__(self):
                        return self
                    def __exit__(self, *a):
                        return False
                c.http.open = mock.Mock(side_effect=lambda *a, **kw: _Resp(b"<html>maintenance</html>"))
            elif mode == "captcha_empty":
                c.call = mock.Mock(return_value={"verifyCode": ""})
            elif mode == "captcha_expired":
                c.captcha = mock.Mock(return_value="ab12")
                c.login = mock.Mock(side_effect=P.Refused("/user/login：验证码已过期"))
            return c
        return factory

    def test_b_class_transient_types_enter_backoff(self):
        now = 1_800_000_000.0
        for mode in ("network", "http_502", "html_maint", "captcha_empty", "captcha_expired"):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {
                "LABMON_STATE": str(self.d / f"st_{mode}"),
                "LABMON_SECRETS": str(self.d / f"sec_{mode}"),
            }):
                FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)
                P.set_secret("platform", "u", "pw")
                cfg = self._cfg(auto_relogin=True)
                res = FO.auto_relogin_tick(cfg, t=now, client_factory=self._transient_factory(mode))
                self.assertEqual(res["action"], "backoff")
                self.assertEqual((res["attempts"], res["next_retry_at"]), (1, round(now + 3600)))
                sess = FO.session(now, cfg)
                self.assertEqual((sess["relogin_state"], sess["tripped"]), ("backoff", False))
                self.assertEqual(sess["backoff"]["attempts"], 1)
                self.assertEqual(sess["backoff"]["max_attempts"], 3)
                # 退避窗口内不重复尝试
                skip = FO.auto_relogin_tick(cfg, t=now + 1800, client_factory=self._transient_factory(mode))
                self.assertEqual((skip["action"], skip["reason"]), ("skip", "backoff"))

    def test_backoff_1h_2h_4h_schedule_and_escalate_to_tripped(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        fac = self._transient_factory("http_502")
        # 初败 → 1h；第 1 次重试败 → +2h；第 2 次重试败 → +4h；第 3 次重试败 → 升级永久硬熔断
        r0 = FO.auto_relogin_tick(cfg, t=now, client_factory=fac)
        self.assertEqual((r0["action"], r0["attempts"], r0["next_retry_at"]), ("backoff", 1, round(now + 3600)))
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3599, client_factory=fac)["reason"], "backoff")
        r1 = FO.auto_relogin_tick(cfg, t=now + 3600, client_factory=fac)
        self.assertEqual((r1["action"], r1["attempts"], r1["next_retry_at"]), ("backoff", 2, round(now + 10800)))
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 10799, client_factory=fac)["reason"], "backoff")
        r2 = FO.auto_relogin_tick(cfg, t=now + 10800, client_factory=fac)
        self.assertEqual((r2["action"], r2["attempts"], r2["next_retry_at"]), ("backoff", 3, round(now + 25200)))
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 25199, client_factory=fac)["reason"], "backoff")
        r3 = FO.auto_relogin_tick(cfg, t=now + 25200, client_factory=fac)
        self.assertEqual(r3["action"], "failed")
        sess = FO.session(now + 25200, cfg)
        self.assertEqual((sess["relogin_state"], sess["tripped"], sess["tripped_kind"]), ("tripped", True, "backoff_exhausted"))
        self.assertIsNone(sess["backoff"])
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 50000, client_factory=fac), {"action": "skip", "reason": "tripped"})
        msgs = FO.session_notices(cfg, hosts=[], t=now + 25210)
        self.assertEqual(len(msgs), 1)
        self.assertIn("已暂停", msgs[0])

    def test_backoff_second_retry_succeeds_and_clears_state(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        fac = self._transient_factory("network")
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now, client_factory=fac)["attempts"], 1)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3600, client_factory=fac)["attempts"], 2)
        # 第 2 次重试（+3h）平台恢复：静默清零退避回到 ok
        ok = FO.auto_relogin_tick(cfg, t=now + 10800)
        self.assertEqual(ok, {"action": "ok", "reason": "init"})
        sess = FO.session(now + 10800, cfg)
        self.assertEqual((sess["logged_in"], sess["state"], sess["relogin_state"], sess["backoff"]), (True, "ok", "ok", None))
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 10810), [])

    def test_backoff_escalates_immediately_on_deterministic_error(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now, client_factory=self._transient_factory("http_502"))["attempts"], 1)
        self.plat.fail["/user/login"] = "账号已被锁定"
        r1 = FO.auto_relogin_tick(cfg, t=now + 3600)
        self.assertEqual(r1["action"], "failed")
        sess = FO.session(now + 3600, cfg)
        self.assertEqual((sess["relogin_state"], sess["tripped"], sess["tripped_kind"], sess["backoff"]), ("tripped", True, "auth_refused", None))

    def test_backoff_push_noise_reduction_first_due_and_second(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        fac = self._transient_factory("http_502")
        FO.auto_relogin_tick(cfg, t=now, client_factory=fac)
        # 首败无 24h 临期主机：静默不推
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 60), [])
        # 首败存在 24h 内临期主机：生成一次常规回执并去重
        F.edit_state("state.json", lambda d: d.__setitem__("a", {"started": round(now - 6.5 * 86400), "fails": 0, "down": False}))
        m_due = FO.session_notices(cfg, hosts=[], t=now + 120)
        self.assertEqual(len(m_due), 1)
        self.assertIn("瞬态故障", m_due[0])
        self.assertEqual(m_due[0].severity, "info")
        self.assertIn("临期主机", m_due[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 600), [])
        # 清临期主机后第 2 次瞬态失败：生成常规回执且同轮去重
        F.edit_state("state.json", lambda d: d.clear())
        FO.auto_relogin_tick(cfg, t=now + 3600, client_factory=fac)
        m2 = FO.session_notices(cfg, hosts=[], t=now + 3610)
        self.assertEqual(len(m2), 1)
        self.assertIn("第 2/3 次", m2[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 4000), [])

    def test_lock_busy_and_active_op_never_burn_backoff_attempts(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        FO.auto_relogin_tick(cfg, t=now, client_factory=self._transient_factory("network"))
        self.assertEqual(FO.session(now, cfg)["backoff"]["attempts"], 1)
        # 退避到期遇 _RELOGIN_LOCK 忙：不白烧重试次数
        self.assertTrue(FO._RELOGIN_LOCK.acquire(blocking=False))
        try:
            self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3600), {"action": "skip", "reason": "busy"})
            with self.assertRaises(FO.TransientBusyError):
                FO._auto_login(cfg, reason="init", trigger="auto", t=now + 3600)
        finally:
            FO._RELOGIN_LOCK.release()
        self.assertEqual(FO.session(now + 3600, cfg)["backoff"]["attempts"], 1)
        # 退避到期遇在途平台操作：同样不白烧次数
        with mock.patch.object(FO, "op", return_value={"active": True}):
            self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3610), {"action": "skip", "reason": "op_active"})
        self.assertEqual(FO.session(now + 3610, cfg)["backoff"]["attempts"], 1)

    def test_inflight_transient_fail_respects_manual_logout_gen_cas(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        entered, release = threading.Event(), threading.Event()
        def slow_fail_factory(url):
            c = P.Client(url)
            def _slow_cap():
                entered.set()
                release.wait(timeout=5)
                raise TimeoutError("slow timeout")
            c.captcha = _slow_cap
            return c
        out = {}
        th = threading.Thread(target=lambda: out.update(FO.auto_relogin_tick(cfg, t=now, client_factory=slow_fail_factory)))
        th.start()
        self.assertTrue(entered.wait(timeout=5))
        self.assertTrue(FO.logout("手动退出", manual=True, account="boss", t=now + 5))
        release.set()
        th.join(timeout=5)
        self.assertEqual(out, {"action": "skip", "reason": "manual_logout"})
        sess = FO.session(now + 10, cfg)
        self.assertEqual((sess["relogin_state"], sess["manual_logout"], sess["backoff"], sess["tripped"]), ("manual_logout", True, None, False))

    def test_standby_never_retries_and_expiring_preserves_live_cli(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True, auto_relogin_lead_h=12)
        cli = P.Client(self.plat.url)
        cli.token = _jwt_with_exp(now + 6 * 3600)
        FO.SESS.update(cli=cli, at=round(now - 42 * 3600), user="u", tried=True, manual_out_dir=None)
        r = FO.auto_relogin_tick(cfg, t=now, client_factory=self._transient_factory("http_502"))
        self.assertEqual((r["action"], r["attempts"]), ("backoff", 1))
        sess = FO.session(now + 60, cfg)
        self.assertEqual((sess["logged_in"], sess["state"], sess["relogin_state"]), (True, "expiring", "backoff"))
        self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 600)["reason"], "backoff")
        # 备节点在退避到期时绝不自动重试也不推送
        with mock.patch.object(LS, "primary", return_value=False):
            self.assertEqual(FO.auto_relogin_tick(cfg, t=now + 3700), {"action": "skip", "reason": "standby"})
            self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 3700), [])
        self.assertEqual(FO.session(now + 3700, cfg)["backoff"]["attempts"], 1)

    def test_online_and_backoff_reconnect_and_dual_order_view_isolation(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        # 1. backoff 态管理员点 reconnect 立即清零回到 ok
        FO.auto_relogin_tick(cfg, t=now, client_factory=self._transient_factory("http_502"))
        v1 = FO.reconnect(cfg, account="boss", t=now + 60)
        self.assertEqual((v1["session"]["logged_in"], v1["session"]["relogin_state"], v1["session"]["backoff"]), (True, "ok", None))
        tok1 = FO.SESS["cli"].token
        # 2. 在线 ok 态点 reconnect 遇瞬态 502 不破坏健康会话；平台恢复后点 reconnect 强制换新令牌
        with self.assertRaises(P.TransientError):
            FO.reconnect(cfg, client_factory=self._transient_factory("http_502"), account="boss", t=now + 120)
        self.assertEqual((FO.session(now + 120, cfg)["relogin_state"], FO.SESS["cli"].token), ("ok", tok1))
        v2 = FO.reconnect(cfg, account="boss", t=now + 180)
        self.assertEqual((v2["session"]["logged_in"], v2["session"]["relogin_state"]), (True, "ok"))
        # 3. 真实上游 FO.view() 含 backoff 时，管理员↔普通用户双序隔离零泄露零污染
        FO.logout("清会话", t=now + 200)
        FO.auto_relogin_tick(cfg, t=now + 2100, client_factory=self._transient_factory("network"))
        ov = {"generated": round(now + 2100), "hosts": [], "projects": [], "fleet": {"ops": FO.view(cfg, t=now + 2100), "servers": []}}
        adm = U.Ident(name="boss", role="admin", scopes=frozenset(("admin", "read", "project")), via="token", key="k-a")
        usr = U.Ident(name="amy", role="user", scopes=frozenset(("read", "project")), via="token", key="k-u")
        u_first = U.view(usr, ov)
        a_view = U.view(adm, ov)
        u_second = U.view(usr, ov)
        self.assertNotIn("ops", u_first.get("fleet") or {})
        self.assertNotIn("ops", u_second.get("fleet") or {})
        self.assertEqual(a_view["fleet"]["ops"]["session"]["relogin_state"], "backoff")
        self.assertEqual(a_view["fleet"]["ops"]["session"]["backoff"]["attempts"], 1)

    def test_manual_and_op_transient_fail_preserves_tripped_logout_cooldown(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True, auto_relogin_cool_min=120)
        fac502 = self._transient_factory("http_502")
        # 1. tripped（auth_refused）下 reconnect 与 refresh_pools 遇 502 绝不解熔断为 backoff
        self.plat.fail["/user/login"] = "密码错误"
        FO.auto_relogin_tick(cfg, t=now)
        self.plat.fail.pop("/user/login", None)
        with self.assertRaises(P.TransientError):
            FO.reconnect(cfg, client_factory=fac502, account="boss", t=now + 60)
        FO.refresh_pools(cfg, t=now + 120, client_factory=fac502, human=lambda: None)
        s_trip = FO.session(now + 120, cfg)
        self.assertEqual((s_trip["relogin_state"], s_trip["tripped"], s_trip["backoff"]), ("tripped", True, None))
        # 2. manual_logout 下 reconnect/refresh_pools 遇 502 不篡改磁盘，重启清空内存后仍为 manual_logout
        FO.logout("主动退出", manual=True, account="boss", t=now + 200)
        with self.assertRaises(P.TransientError):
            FO.reconnect(cfg, client_factory=fac502, account="boss", t=now + 260)
        FO.refresh_pools(cfg, t=now + 320, client_factory=fac502, human=lambda: None)
        FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)
        s_out = FO.session(now + 330, cfg)
        self.assertEqual((s_out["relogin_state"], s_out["manual_logout"], s_out["backoff"]), ("manual_logout", True, None))
        # 3. cooldown（120m）下 reconnect 遇 502 不缩短/覆写冷却
        FO.logout("被踢1", mark_expired=True, lost_why="k1", t=now + 400)
        FO.auto_relogin_tick(cfg, t=now + 410)
        FO.logout("被踢2", mark_expired=True, lost_why="k2", t=now + 500)
        rc = FO.auto_relogin_tick(cfg, t=now + 510)
        self.assertEqual(rc["action"], "cooldown")
        with self.assertRaises(P.TransientError):
            FO.reconnect(cfg, client_factory=fac502, account="boss", t=now + 600)
        s_cool = FO.session(now + 610, cfg)
        self.assertEqual((s_cool["relogin_state"], s_cool["cooldown_until"], s_cool["backoff"]), ("cooldown", rc["until"], None))

    def test_http_exception_bad_status_line_and_incomplete_read_enter_backoff(self):
        now = 1_800_000_000.0
        cases = [
            ("call_bad_status", "open", http.client.BadStatusLine("HTTP/1.1")),
            ("call_incomplete", "open", http.client.IncompleteRead(b"part")),
            ("direct_bad_status", "captcha", http.client.BadStatusLine("eof")),
        ]
        for name, where, exc in cases:
            with self.subTest(case=name), mock.patch.dict(os.environ, {
                "LABMON_STATE": str(self.d / f"st_http_{name}"),
                "LABMON_SECRETS": str(self.d / f"sec_http_{name}"),
            }):
                FO.SESS.update(cli=None, at=None, user=None, tried=True, manual_out_dir=None)
                P.set_secret("platform", "u", "pw")
                cfg = self._cfg(auto_relogin=True)
                def factory(url, where=where, exc=exc):
                    c = P.Client(url)
                    if where == "open":
                        c.http.open = mock.Mock(side_effect=exc)
                    else:
                        c.captcha = mock.Mock(side_effect=exc)
                    return c
                res = FO.auto_relogin_tick(cfg, t=now, client_factory=factory)
                self.assertEqual((res["action"], res["attempts"]), ("backoff", 1))
                self.assertEqual(FO.session(now, cfg)["relogin_state"], "backoff")

    def test_auto_login_session_to_gen0_toctou_never_overwrites_manual_logout(self):
        now = 1_800_000_000.0
        P.set_secret("platform", "u", "pw")
        cfg = self._cfg(auto_relogin=True)
        orig_session = FO.session
        fired = [False]
        def _logout_after_first_session(t_now=None, c=None):
            res = orig_session(t_now, c)
            if not fired[0]:
                fired[0] = True
                FO.logout("窗口内手动退出", manual=True, account="boss", t=now + 1)
            return res
        with mock.patch.object(FO, "session", side_effect=_logout_after_first_session):
            out = FO.auto_relogin_tick(cfg, t=now)
        self.assertEqual(out, {"action": "skip", "reason": "manual_logout"})
        sess = FO.session(now + 2, cfg)
        self.assertEqual((sess["logged_in"], sess["manual_logout"], sess["relogin_state"]), (False, True, "manual_logout"))
        self.assertIsNone(P.secret("platform-token", "u"))


if __name__ == "__main__":
    unittest.main()
