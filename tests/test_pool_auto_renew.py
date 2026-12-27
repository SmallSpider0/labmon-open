"""Issue #908 算力池 SCM 主机全自动优雅续租闭环离线与真实上游集成测试。

覆盖全部 6 项核心验收场景及边界回归：
1. 开关解耦（pool_auto_renew 默认开启且与 [fleet].auto_renew 彻底解耦，池级/单机/本期不续显式关闭）；
2. S1 软截止控流：deadline 锚定到 end - drain_h（默认 2h，可配置）；单卡 late 超长任务仅预警、绝不提前整机 drain；
3. S1→S2→S3 先锁 drain 防竞态：温和续租前必先落盘 drain 锁住 worker；续租后自动撤 drain/deadline、刷新 started 并发 renew_ready；
   自然空闲快车道若因登录失效未能发起且尚早于 drain_h 则自动解挂 drain 避免永久锁死；
4. 本地盘缓存策略：算力池 SCM 主机无 loss.fatal 时默认忽略 lw.risk >= 1 GiB 正常温和续租；存在 loss.fatal 时拦截并保持保护；
5. S4 撞红线兜底：T-60m 预警、T-40m 仅向 --stop term / --stop file:<path> 发优雅停（同 lease_end 幂等、走 stop_job 不落 .verify）
   且绝不打断 boundary 任务；宽限内清空转 S3 温和续租，T-30m 仍占机走 force 强续保卡；
6. 多机池 max_draining = 1 滚动错峰（按 lease_end 最早优先）+ 临期红线豁免 + forecast.host_can_hold 过滤临期/过截止主机；
7. 权限与硬红线回归：未入池/未借用组内他人机绝不自动 deadline/drain/优雅停；非主租约节点零动作；登录失效零重试；
   普通用户视角双序脱敏防串缓存；最坏规模性能回归上限断言。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import fake_host, running_job  # noqa: E402
from tests.sizes import MediumTest  # noqa: E402
from test_fleetops import FleetPlat, PRIV, PUB  # noqa: E402

from labmon import config as CF  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import renew as R  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from labmon.worker import core as WK  # noqa: E402
from labmon.worker import forecast as FC  # noqa: E402


def _jwt_with_exp(exp: float) -> str:
    import base64
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps({"exp": round(exp)}).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


class TaskLeasePolicyTest(MediumTest):
    def test_pool_override_projection_and_promoted_alias(self):
        from tests.fixtures import isolated
        from labmon import overview
        root = isolated(self)
        t = time.time()
        (root / "hosts.toml").write_text("""
[[hosts]]
id = "node"
ssh = "root@192.0.2.11"
port = 15101
platform_kind = "scm"
fleet_server = "slot"
worker_home = "/data/labmon"
data_root = "/data"
share = "pool"

[pools.lab]
hosts = ["node"]
members = ["demo"]
auto_renew = true

[fleet]
platform = "https://example.invalid"
platform_user = "sample"
lease_days = 3
force_renew_min = 20
pool_auto_renew = false

[[fleet.servers]]
id = "slot"
holder = "sample"
job = "sample"
ssh = "root@192.0.2.11"
port = 15101
pool = "lab"
""", encoding="utf-8")
        h, cfg = CF.active_hosts()[0], F.conf()
        status = {"t": t, "info": {"started": t - 60}}
        e = overview._host_entry(h, {"status": status}, None, False, None, root, t)
        overview.health([e], {"node": h}, t, fleet_cfg=cfg)
        ops = FO.view(cfg, hosts=[e], t=t)
        self.assertTrue(ops["auto_renew"]["enabled_by_id"]["node"])
        board = {"hosts": [e], "fleet": {"ops": ops}}
        window = FO.task_lease_windows(board, t)["node"]
        self.assertEqual((window.period, window.force), (3 * 86400, 1200))
        ops["auto_renew"]["skip"]["slot"] = {"lease_end": window.end}
        self.assertEqual(FO.task_lease_windows(board, t)["node"].force, 0)


class PoolGracefulAutoRenewTest(MediumTest):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts_path = self.d / "hosts.toml"
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_SECRETS": str(self.d / "secrets"),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_LAN": "on",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.plat = FleetPlat(lag=0)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.enterContext(mock.patch.dict(FO.SESS, cli=None, at=None, user=None, tried=True))

    def _write_pool_hosts(self, *, fleet_extra: str = "", pool_extra: str = "", host1_extra: str = ""):
        self.hosts_path.write_text(f"""
[[hosts]]
id = "m1"
label = "池自用1"
ssh = "root@198.51.100.11"
port = 15101
worker_home = "/data/lab/labmon"
data_root = "/data/lab"
ka_bin = "/data/lab/ka/bin"
shared = ["/data/lab"]
platform = "{self.plat.url}"
platform_user = "u"
platform_job = "ME1"
platform_pool = "{PRIV}"
lease_days = 7
{host1_extra}

[[hosts]]
id = "p2"
label = "池升格2"
ssh = "root@198.51.100.12"
port = 15102
worker_home = "/data/lab/labmon"
data_root = "/data/lab"
ka_bin = "/data/lab/ka/bin"
shared = ["/data/lab"]
worker = "auto"
share = "pool"
platform_kind = "scm"
fleet_server = "p2"
lease_days = 7

[pools.shared_pool]
label = "共有算力池"
hosts = ["m1", "p2"]
members = ["alice"]
{pool_extra}

[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
public_max = 8
lease_days = 7
keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"
{fleet_extra}

[[fleet.servers]]
id = "p2"
holder = "BB"
job = "BB"
ssh = "root@198.51.100.12"
port = 15102
pool = "{PRIV}"

[[fleet.servers]]
id = "other1"
holder = "CC"
job = "CC"
ssh = "root@198.51.100.13"
port = 15103
pool = "{PUB}"

[[fleet.servers]]
id = "br1"
holder = "DD"
job = "DD"
ssh = "root@198.51.100.14"
port = 15104
pool = "{PRIV}"
borrow_since = "2026-11-05 12:00"
borrow_until = "2026-11-07 12:00"
borrow_by = "ME"
""", encoding="utf-8")

    def _login(self, now: float, ttl_s: float = 40 * 3600) -> P.Client:
        cli = P.Client(self.plat.url)
        code = cli.captcha()
        cli.login("u", "pw", code)
        tok = _jwt_with_exp(now + ttl_s)
        self.plat.tokens.add(tok)
        cli.token = tok
        FO.SESS.update(cli=cli, at=round(now), user="u", pending=None, tried=True)
        P.save_session(cli, "u", now)
        FO._mark_session_ok(now)
        return cli

    def _mk_host(self, hid: str, *, end: float, now: float, running=None, waiting=None,
                 overrides=None, lw=None, local=None, caps=None, pool_id: str | None = "shared_pool"):
        h = fake_host(
            hid,
            lease_end=end,
            status={
                "t": now,
                "running": running or [],
                "waiting": waiting or [],
                "overrides": overrides or [],
                "local": local,
                "caps": list(WC.CAPS) if caps is None else list(caps),
                "info": {"gpus": [{"i": 0, "procs": []}, {"i": 1, "procs": []}]},
            },
        )
        h["worker_up"] = True
        h["pool_id"] = pool_id
        if lw is not None:
            h["lw"] = lw
        return h

    def _set_fleet_other(self, sid: str, end: float, state: str = "keepalive"):
        sts = F._load_state()
        sts[sid] = {
            "started": end - 7 * 86400,
            "last": end - 3600,
            "down": None,
            "fails": 0,
            "sample": {"state": state, "work": [], "started": end - 7 * 86400, "share": True},
        }
        F._save_state(sts)

    # ---------- 验收 1：开关解耦 + 池级/单机显式关闭 ----------
    def _tick_renewal(self, cfg, hosts, now):
        called, ovrs = [], []
        FO.auto_renew_tick(
            cfg, hosts=hosts, t=now,
            start_fn=lambda *a, **kw: called.append(kw),
            ovr_fn=lambda act, kind, hid, until=None, at=None: ovrs.append((act, kind, hid)) or 0,
        )
        return called, ovrs

    def test_pool_auto_renew_decoupled_default_on_and_overrides(self):
        """pool_auto_renew 默认 True 且与 [fleet].auto_renew=False 解耦；池级/单机 auto_renew=false 可关闭；他人机不受影响。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        self.assertTrue(cfg["pool_auto_renew"])
        self.assertFalse(cfg["auto_renew"])
        self.assertEqual(cfg["auto_renew_drain_h"], 2)
        self.assertEqual(cfg["grace_stop_min"], 40)

        self._login(now)
        end = now + 10 * 3600
        self._set_fleet_other("other1", now + 20 * 60, state="keepalive")
        h_m1 = self._mk_host("m1", end=end, now=now)
        h_p2 = self._mk_host("p2", end=end + 4 * 3600, now=now)

        called, ovrs = self._tick_renewal(cfg, [h_m1, h_p2], now)
        # 仅池内 SCM 主机 m1 触发温和自动续租（先锁 drain 再续租），未入池他人机 other1（虽剩 20 分钟）绝不触发
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["m1"])
        self.assertEqual(called[0]["auto_mode"], "gentle")
        self.assertIn(("add", "drain", "m1"), ovrs)
        self.assertFalse(any(x[2] == "other1" for x in ovrs))

        # 池级显式关闭 [pools.shared_pool] auto_renew = false → 同池两台都不自动续租
        self._write_pool_hosts(pool_extra="auto_renew = false")
        cfg_pool_off = F.conf()
        called, ovrs = self._tick_renewal(cfg_pool_off, [
            self._mk_host("m1", end=end + 86400 * 7, now=now), self._mk_host("p2", end=end + 86400 * 7, now=now),
        ], now)
        self.assertEqual(called, [])
        self.assertEqual(ovrs, [])

        # 单机显式关闭 [[hosts]] auto_renew = false → m1 跳过，p2 照常触发（先撤除上一步模拟锁住 m1 的 drain，并推进到新租期 10h 窗口内）
        R.cancel("m1", ovr=lambda *a, **kw: 0)
        self._write_pool_hosts(host1_extra="auto_renew = false")
        cfg_h1_off = F.conf()
        t_next = now + 86400 * 14
        self._login(t_next)
        called, ovrs = self._tick_renewal(cfg_h1_off, [
            self._mk_host("m1", end=t_next + 10 * 3600, now=t_next), self._mk_host("p2", end=t_next + 11 * 3600, now=t_next),
        ], t_next)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["p2"])

    # ---------- 验收 2：S1 软截止控流（drain_h=2h，单卡 late 不整机 drain） ----------
    def test_s1_deadline_anchors_drain_h_and_late_job_does_not_drain_whole_host(self):
        """S1 锚定 deadline = end - drain_h（默认 2h）；单卡超长任务 eta > dl 仅记录预警不提前 23h 下整机 drain。"""
        now = 1_800_000_000.0
        self._write_pool_hosts(fleet_extra="auto_renew_drain_h = 2")
        self._login(now)
        end = now + 20 * 3600
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        ovrs = []

        def fake_ovr(action, kind, hid, until=None, at=None):
            ovrs.append((action, kind, hid, until, at))
            return 0

        # 单卡跑着超长任务（eta 晚于 end - 2h），另有一张空卡可继续跑短任务
        late_job = running_job("long_train", "p1", prog={"eta_ts": end - 1800})
        h_m1 = self._mk_host("m1", end=end, now=now, running=[late_job])
        msgs = R.check([h_m1], hcfg, now, ovr=fake_ovr)
        self.assertTrue(any("自动预备" in m for m in msgs))
        self.assertEqual(ovrs[0][:3], ("add", "deadline", "m1"))
        self.assertAlmostEqual(ovrs[0][4], end - 2 * 3600, delta=1)
        # 绝不对整机下 drain！
        self.assertFalse(any(x[1] == "drain" for x in ovrs), f"S1 单卡 late 不应整机 drain: {ovrs}")
        self.assertEqual(h_m1["renew"]["mode"], "deadline")
        self.assertEqual(h_m1["renew"]["stage"], "deadline")
        self.assertEqual(h_m1["renew"]["state"], "waiting")
        self.assertTrue(h_m1["renew"].get("late"))

        # 直到进入 T - drain_h（2h 硬排空点），才下整机 drain 进入 S2 排空等待
        t_drain = end - 90 * 60
        h_m1_s2 = self._mk_host("m1", end=end, now=t_drain, running=[late_job])
        R.check([h_m1_s2], hcfg, t_drain, ovr=fake_ovr)
        self.assertTrue(any(x[:3] == ("add", "drain", "m1") for x in ovrs))
        self.assertEqual(h_m1_s2["renew"]["mode"], "drain")
        self.assertEqual(h_m1_s2["renew"]["stage"], "draining")

    # ---------- 验收 3：S1→S2→S3 先锁 drain 防竞态 + 登录失效安全解挂 ----------
    def test_s1_s2_s3_atomic_drain_before_gentle_and_unlock_on_auth_loss(self):
        """温和续租发起前必先落盘 drain 锁住 worker；若因自然空闲提前锁了 drain 但未登录/启动失败且尚早于 drain_h，安全解挂回 deadline。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        end = now + 10 * 3600
        events_seq = []

        def fake_ovr(action, kind, hid, until=None, at=None):
            events_seq.append(("ovr", action, kind, hid))
            return 0

        # 1. 登录态失效 + 尚未到 drain_h：先假定此前自然空闲提前锁了 idle_fast drain，R.check 自动解挂回 deadline，不永久锁死空卡
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        R.reserve("m1", end, auto=True, ovr=fake_ovr, drain_s=2 * 3600)
        R.lock_drain("m1", end, reason="idle_fast", ovr=fake_ovr)
        events_seq.clear()
        h_idle = self._mk_host("m1", end=end, now=now)
        R.check([h_idle], hcfg, now, ovr=fake_ovr)
        self.assertIn(("ovr", "rm", "drain", "m1"), events_seq)
        self.assertEqual(R.state()["res"]["m1"]["mode"], "deadline")

        # 2. 登录态有效：auto_renew_tick 发起 gentle 续租前，必须先严格执行 ("ovr", "add", "drain", "m1")，再调用 start("renew", auto_mode="gentle")
        self._login(now)
        events_seq.clear()

        def fake_start(kind, *a, **kw):
            events_seq.append(("start", kind, kw.get("ids"), kw.get("auto_mode")))

        FO.auto_renew_tick(cfg, hosts=[self._mk_host("m1", end=end, now=now)], t=now, start_fn=fake_start, ovr_fn=fake_ovr)
        self.assertEqual(events_seq[0], ("ovr", "add", "drain", "m1"))
        self.assertEqual(events_seq[1], ("start", "renew", ["m1"], "gentle"))

        # 3. 若下发 drain 失败（rc != 0），绝不调用平台启动温和续租，也不永久熔断本期 gentle
        events_seq.clear()
        h_p2 = self._mk_host("p2", end=end + 86400 * 7, now=now)
        FO.auto_renew_tick(
            cfg,
            hosts=[h_p2],
            t=now,
            start_fn=fake_start,
            ovr_fn=lambda *a, **kw: 255,
        )
        self.assertEqual(events_seq, [])
        self.assertIsNone(FO._tried_mode(FO.auto_renew_state(), "p2", end + 86400 * 7, "gentle"))

    # ---------- 验收 4：本地盘缓存策略（无 loss.fatal 忽略 lw.risk；有 loss.fatal 拦截） ----------
    def test_pool_scm_lw_ignored_without_fatal_and_blocked_with_fatal(self):
        """算力池 SCM 主机无 loss.fatal 时默认忽略 lw.risk >= 1 GiB 正常温和续租；有 loss.fatal 时严格拦截。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        self._login(now)
        end = now + 10 * 3600
        lw_big = {"user": 6.8, "shm": 1.2, "ok": True, "risk": True, "scan": {"top": [["/tmp/hf_cache", 6.8]]}}

        # 1. m1 有 lw.risk 但无 loss.fatal（仅有可自愈 copy/heal）→ 放行温和续租且传 ignore_lw=True
        h_m1_ok = self._mk_host(
            "m1", end=end, now=now, lw=lw_big,
            local={"t": now, "jobs": [{"job": "j_heal", "files": ["/tmp/a.pt"], "heal": True}]},
        )
        # 2. p2 有 loss.fatal（不可自愈本地依赖）→ 严格拦截
        h_p2_fatal = self._mk_host(
            "p2", end=end - 3600, now=now, lw=None,
            local={"t": now, "jobs": [{"job": "j_fatal", "files": ["/tmp/must.bin"], "heal": False}]},
        )

        # view.blocked 中 p2 显示不可自愈本地依赖，m1 不被 lw.risk 拦住
        v = FO.view(cfg, hosts=[h_m1_ok, h_p2_fatal], t=now)["auto_renew"]
        self.assertNotIn("m1", v["blocked"])
        self.assertIn("p2", v["blocked"])
        self.assertIn("本地", v["blocked"]["p2"])

        called = []
        FO.auto_renew_tick(
            cfg,
            hosts=[h_m1_ok, h_p2_fatal],
            t=now,
            start_fn=lambda *a, **kw: called.append(kw),
            ovr_fn=lambda *a, **kw: 0,
        )
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["m1"])
        self.assertTrue(called[0]["ignore_lw"])

        # 升格常驻机 p2 在 _need_ack 中 ignore_lw=True 同样放行（而组内他人机 other1 与借用机 br1 严禁放行）
        slots = {s["id"]: s for s in FO.FB.slots(cfg)}
        FO._need_ack("renew", slots["p2"], "keepalive", "", ack=[], tail="哪台都没动", lw=lw_big, ignore_lw=True)
        for bad_sid in ("other1", "br1"):
            with self.assertRaises(P.PlatformError):
                FO._need_ack("renew", slots[bad_sid], "keepalive", "", ack=[], tail="哪台都没动", lw=lw_big, ignore_lw=True)

    # ---------- 验收 5：S4 T-40m 优雅停仅打断 term/file:、不打断 boundary，T-30m 强续保卡 ----------
    def test_s4_grace_stop_only_interruptible_and_worker_stop_job_requeues(self):
        """T-40m 仅向 --stop term 与 --stop file:<path> 发优雅停（同 lease_end 幂等），绝不打断 boundary；宽限清空转 S3，T-30m 仍占机走 force。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        self._login(now)
        end = now + 38 * 60  # 距到期 38 分钟：命中 T-40m 优雅停窗（未到 T-30m 强续窗）

        j_term = {**running_job("exp_term", "p1", pid=1001), "stop": "term", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        j_file = {**running_job("exp_file", "p1", pid=1002), "stop": "file:.stop_req", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        j_bnd = {**running_job("exp_bnd", "p2", pid=1003), "stop": "boundary", "t0": now - 600, "root": "/data/lab/p2", "queue": "jobs/q.txt"}
        h_m1 = self._mk_host("m1", end=end, now=now, running=[j_term, j_file, j_bnd])
        # 未入池组内他人机也处于 T-38m 跑着任务：绝不能收到优雅停
        self._set_fleet_other("other1", end, state="job")

        stopped_jobs, called, ovrs = [], [], []

        def tick(host, t):
            return FO.auto_renew_tick(
                cfg, hosts=[host], t=t,
                start_fn=lambda *a, **kw: called.append(kw),
                ovr_fn=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0,
                grace_stop_fn=fake_grace_stop,
            )

        def fake_grace_stop(hid, job, **kw):
            stopped_jobs.append((hid, job["name"], job.get("stop")))
            return {"ok": True, "host": hid, "job": job["name"]}

        msgs = tick(h_m1, now)
        self.assertEqual(called, [])
        self.assertEqual([(x[0], x[1]) for x in stopped_jobs], [("m1", "exp_term"), ("m1", "exp_file")])
        self.assertFalse(any(x[1] == "exp_bnd" for x in stopped_jobs))
        self.assertIn(("add", "drain", "m1"), ovrs)
        self.assertTrue(any("优雅停" in m for m in msgs))

        # 同 lease_end 期号幂等防重：下一分钟再次 tick 不重复发优雅停
        stopped_jobs.clear()
        tick(h_m1, now + 60)
        self.assertEqual(stopped_jobs, [])

        # 若在宽限期内全部优雅退出（主机变空闲）→ 立即转为 S3 温和自动续租（ack=[]）
        h_m1_empty = self._mk_host("m1", end=end, now=now + 180, running=[], overrides=[{"kind": "drain"}])
        tick(h_m1_empty, now + 180)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["auto_mode"], "gentle")
        self.assertEqual(called[0]["ack"], [])

        # 另测 T-30m 仍有 boundary 任务占机 → 走 force 强续保卡（ack=["p2"]）
        end2 = now + 25 * 60
        h_p2_bnd = self._mk_host("p2", end=end2, now=now + 200, running=[j_bnd], overrides=[{"kind": "drain"}])
        called.clear()
        tick(h_p2_bnd, now + 200)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["p2"])
        self.assertEqual(called[0]["auto_mode"], "force")
        self.assertEqual(called[0]["ack"], ["p2"])

    def test_worker_load_kills_grace_stop_mode_reuses_stop_job_and_rejects_boundary(self):
        """worker load_kills(mode="grace_stop") 复用 stop_job：file: 写停文件并设 stopping=True；boundary 二次拒绝。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            (root / "state").mkdir(parents=True)
            home = Path(td) / "home"
            local = Path(td) / "local"
            with mock.patch.object(WC, "HOME", str(home)), mock.patch.object(WC, "LOCAL", str(local)):
                w = WK.Worker("h1")
                os.makedirs(os.path.dirname(w.p.kills), exist_ok=True)
                now = time.time()
                q = {"root": str(root), "jobs": "jobs/q.txt", "state": str(root / "state"), "logs": str(root / "logs")}
                w.running = {
                    "k_file": {"name": "j_file", "project": "p1", "pid": 4242, "t0": now - 10, "stop": "file:.stop_flag", "q": q, "kind": "queue"},
                    "k_bnd": {"name": "j_bnd", "project": "p1", "pid": 4243, "t0": now - 10, "stop": "boundary", "q": q, "kind": "queue"},
                }
                reqs = [
                    {"id": "r1", "project": "p1", "name": "j_file", "pid": 4242, "t0": now - 10, "root": str(root), "queue": "jobs/q.txt",
                     "requeue": True, "mode": "grace_stop", "by": "auto_renew", "t": now},
                    {"id": "r2", "project": "p1", "name": "j_bnd", "pid": 4243, "t0": now - 10, "root": str(root), "queue": "jobs/q.txt",
                     "requeue": True, "mode": "grace_stop", "by": "auto_renew", "t": now},
                ]
                Path(w.p.kills).write_text(json.dumps(reqs), encoding="utf-8")
                with mock.patch.object(w, "alive_job", return_value=True):
                    handled = w.load_kills(now=now)
                self.assertTrue(handled)
                # file: 写了停止请求文件并标记 stopping=True，未直接发 SIGKILL
                self.assertTrue((root / ".stop_flag").exists())
                self.assertTrue(w.running["k_file"].get("stopping"))
                # boundary 被 worker 二次拒绝，未标记 stopping
                self.assertFalse(w.running["k_bnd"].get("stopping"))
                self.assertIn(WC.GRACE_STOP_CAP, WC.CAPS)

    # ---------- 验收 6：多机池 max_draining=1 滚动错峰 + 临期红线豁免 + host_can_hold ----------
    def test_pool_rolling_max_draining_one_and_deadline_exemption(self):
        """同池 max_draining=1 错峰：一台正在排空/续租时另一台常规 S1 延后；但逼近 drain_h 红线时豁免防掉卡。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        self._login(now)
        end_m1 = now + 8 * 3600
        end_p2 = now + 10 * 3600

        # 先让 m1 进入排空中（mode=drain），此时同池 p2 距到期还有 10h（常规 S1）→ 被 max_draining=1 错峰延后
        R.lock_drain("m1", end_m1, reason="idle_fast", ovr=lambda *a, **kw: 0)
        h_m1_busy = self._mk_host("m1", end=end_m1, now=now, running=[running_job("r1", "p1")], overrides=[{"kind": "drain"}])
        h_p2_idle = self._mk_host("p2", end=end_p2, now=now)
        called = []
        ovrs = []
        FO.auto_renew_tick(
            cfg,
            hosts=[h_m1_busy, h_p2_idle],
            t=now,
            start_fn=lambda *a, **kw: called.append(kw),
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0,
        )
        self.assertEqual(called, [])
        self.assertEqual(ovrs, [])
        # blocked 中明确透出错峰等待原因
        v = FO.view(cfg, hosts=[h_m1_busy, h_p2_idle], t=now)["auto_renew"]
        self.assertIn("p2", v["blocked"])
        self.assertIn("错峰", v["blocked"]["p2"])

        # 安全兜底例外：当 p2 进入 T <= drain_h（剩 90 分钟）时，即使 m1 仍在排空，p2 必须豁免 max_draining=1 立即锁 drain + 温和续租！
        end_p2_urgent = now + 90 * 60
        h_p2_urgent = self._mk_host("p2", end=end_p2_urgent, now=now)
        FO.auto_renew_tick(
            cfg,
            hosts=[h_m1_busy, h_p2_urgent],
            t=now,
            start_fn=lambda *a, **kw: called.append(kw),
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0,
        )
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["p2"])
        self.assertIn(("add", "drain", "p2"), ovrs)

    def test_forecast_host_can_hold_filters_past_or_insufficient_deadline(self):
        """forecast.host_can_hold 显式过滤已过截止与续租截止前跑不完/无估时的临期主机。"""
        now = 1_800_000_000.0
        base_st = {
            "t": now,
            "caps": list(WC.CAPS),
            "shared_pools": ["shared_pool"],
            "shared_scope": {"shared_pool": None},
            "shared_room": {"ng": 2, "cards": [{"i": 0, "uuid": "u0", "total": 24000, "used": 0}], "own": [], "nrun": 0},
            "overrides": [],
        }
        self.assertTrue(FC.host_can_hold(base_st, "shared_pool", "p1", now=now, dur_min=60))
        # 已过 deadline.at → 必须过滤
        past_dl = dict(base_st, overrides=[{"kind": "deadline", "at": now - 60}])
        self.assertFalse(FC.host_can_hold(past_dl, "shared_pool", "p1", now=now))
        # 续租 deadline 剩 30 分钟，任务估时 90 分钟 → 跑不完，过滤
        soon_dl = dict(base_st, overrides=[{"kind": "deadline", "at": now + 30 * 60}])
        self.assertFalse(FC.host_can_hold(soon_dl, "shared_pool", "p1", now=now, dur_min=90))
        # 续租 deadline 剩 30 分钟，无估时任务（dur_min=None）→ 续租不放无估时，过滤
        self.assertFalse(FC.host_can_hold(soon_dl, "shared_pool", "p1", now=now, dur_min=None))
        # 短任务估时 10 分钟，截止前跑得完 → 允许
        self.assertTrue(FC.host_can_hold(soon_dl, "shared_pool", "p1", now=now, dur_min=10))

    # ---------- 验收 7：硬红线隔离 + 双序脱敏防串缓存 + 性能上限 ----------
    def test_standby_noop_and_non_admin_renew_redaction_both_orders(self):
        """非主租约节点零动作；普通用户视图脱敏 renew 明细且同进程双序互不污染。"""
        now = 1_800_000_000.0
        self._write_pool_hosts()
        cfg = F.conf()
        self._login(now)
        end = now + 8 * 3600
        h_m1 = self._mk_host("m1", end=end, now=now)
        called = []
        with mock.patch.object(LS, "primary", return_value=False):
            FO.auto_renew_tick(cfg, hosts=[h_m1], t=now, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(called, [])

        # 双序防串缓存/防原地污染断言：管理员保留任务名与详情，普通用户仅见脱敏阶段不泄他人任务名
        raw_host = {
            "id": "m1",
            "label": "池自用1",
            "pool_id": "shared_pool",
            "renew": {
                "state": "waiting",
                "mode": "deadline",
                "stage": "deadline",
                "deadline": round(end - 7200),
                "end": round(end),
                "why": "截止前跑得完的照常放行（超长任务 secret_other_job 预计晚于截止）",
                "late": [{"name": "secret_other_job", "eta": round(end - 1800)}],
                "interrupt": ["secret_other_job"],
                "loss": {"fatal": ["secret_other_job"], "dirs": ["/tmp/secret_dir"]},
            },
            "status": {"running": [], "waiting": [], "overrides": []},
        }
        # 顺序 A：先管理员，再普通用户
        adm1 = U._clean_host(raw_host, {"p_admin"}, admin=True)
        usr1 = U._clean_host(raw_host, {"p_alice"}, admin=False)
        self.assertIn("secret_other_job", adm1["renew"]["why"])
        self.assertEqual(usr1["renew"]["stage"], "deadline")
        self.assertNotIn("secret_other_job", json.dumps(usr1["renew"], ensure_ascii=False))
        self.assertNotIn("secret_dir", json.dumps(usr1["renew"], ensure_ascii=False))
        # 顺序 B：先普通用户，再管理员（原 raw_host 未被原地修改）
        usr2 = U._clean_host(raw_host, {"p_alice"}, admin=False)
        adm2 = U._clean_host(raw_host, {"p_admin"}, admin=True)
        self.assertNotIn("secret_other_job", json.dumps(usr2["renew"], ensure_ascii=False))
        self.assertIn("secret_other_job", adm2["renew"]["why"])
        self.assertEqual(adm2["renew"]["interrupt"], ["secret_other_job"])

    def test_config_validation_and_worst_case_performance_budget(self):
        """配置原子写回校验（set_fleet_auto / save_pool auto_renew）与最坏规模 32 台池机性能上限回归。"""
        self._write_pool_hosts()
        # 1. set_fleet_auto 校验：pool_auto_renew / auto_renew_drain_h / grace_stop_min 正常落盘与越界拦截
        saved = CF.set_fleet_auto({"pool_auto_renew": False, "auto_renew_drain_h": 3, "grace_stop_min": 45})
        self.assertFalse(saved["pool_auto_renew"])
        self.assertEqual(saved["auto_renew_drain_h"], 3)
        self.assertEqual(saved["grace_stop_min"], 45)
        with self.assertRaises(CF.ConfigError):
            CF.set_fleet_auto({"grace_stop_min": 20, "force_renew_min": 30})
        with self.assertRaises(CF.ConfigError):
            CF.set_fleet_auto({"auto_renew_drain_h": 10, "auto_renew_h": 6})
        # 2. 最坏规模性能上限（32 台池机 R.check + 1000 次 host_can_hold < 1s）
        now = 1_800_000_000.0
        end = now + 10 * 3600
        hosts = [self._mk_host(f"h{i}", end=end + i * 600, now=now) for i in range(32)]
        hcfg = {h["id"]: {"id": h["id"], "platform": self.plat.url, "lease_days": 7} for h in hosts}
        t0 = time.process_time()
        R.check(hosts, hcfg, now, ovr=lambda *a, **kw: 0)
        st_dl = {
            "t": now, "caps": list(WC.CAPS), "shared_pools": ["shared_pool"],
            "shared_scope": {"shared_pool": None},
            "shared_room": {"ng": 4, "cards": [{"i": 0, "uuid": "u0", "total": 24000, "used": 0}], "own": [], "nrun": 0},
            "overrides": [{"kind": "deadline", "at": now + 3600}],
        }
        for _ in range(1000):
            FC.host_can_hold(st_dl, "shared_pool", "p1", now=now, dur_min=30)
        elapsed = time.process_time() - t0
        self.assertLess(elapsed, self.perf_limit(2.0), f"32 台池机 R.check + 1000 次 host_can_hold 耗时过长: {elapsed:.3f}s")

    # ---------- 预审清盘回归：人工 ready=True 保留、fail-closed、异 ID 错峰、解挂与配置/推演边界 ----------
    def test_manual_ready_when_pool_auto_renew_disabled(self):
        now = 1_800_000_000.0
        # 1) 关闭自动续租的池机与非池自用机在 t >= dl 与 late 保留人工 ready=True 通知
        self._write_pool_hosts(fleet_extra="pool_auto_renew = false\n")
        F.conf()
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        end_dl = now + 3600  # 剩 1h < drain_h=2h
        R.reserve("m1", end_dl, auto=True, ovr=lambda *a, **kw: 0, drain_s=7200)
        e_m1 = self._mk_host("m1", end=end_dl, now=now, running=[running_job("r_run", "p1")])
        msgs = R.check([e_m1], hcfg, now, ovr=lambda *a, **kw: 0)
        self.assertEqual(e_m1["renew"]["state"], "ready")
        self.assertTrue(any("可以续租了" in m for m in msgs))

    def test_grace_stop_rejects_missing_capability(self):
        from labmon import queuectl as QCTL

        # 2) queuectl.graceful_stop_job 对 caps=None 与缺 gstop1 的旧 worker（term / file:）一律 fail-closed
        for smode in ("term", "file:.stop"):
            for bad_caps in (None, ["shared1"]):
                res = QCTL.graceful_stop_job(
                    "m1", {"name": "j1", "project": "p1", "pid": 2000, "stop": smode},
                    home="/data/lab/labmon", caps=bad_caps,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res.get("skipped"), "old_worker")

    def test_grace_stop_retries_after_failure_and_skips_boundary(self):
        now = 1_800_000_000.0
        # 3) S4-b：lock_drain 失败直接跳过不发优雅停；全 boundary 不误展 stage=grace_stop；瞬时错误不写死幂等键
        self._write_pool_hosts(fleet_extra="pool_auto_renew = true\n")
        cfg = F.conf()
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        self._login(now)
        end_s4 = now + 38 * 60
        j_term = {**running_job("t1", "p1", pid=3001), "stop": "term", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        j_bnd = {**running_job("b1", "p1", pid=3002), "stop": "boundary", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        h_fail_dr = self._mk_host("m1", end=end_s4, now=now, running=[j_term])
        sent = []
        FO.auto_renew_tick(
            cfg, hosts=[h_fail_dr], t=now,
            ovr_fn=lambda *a, **kw: 1,  # drain 下发失败
            grace_stop_fn=lambda *a, **kw: sent.append(a) or {"ok": True},
        )
        self.assertEqual(sent, [])

        # 瞬时异常不写死幂等键，下轮可重试成功
        calls_n = {"n": 0}
        def flaky_stop(*a, **kw):
            calls_n["n"] += 1
            if calls_n["n"] == 1:
                raise RuntimeError("ssh timeout")
            return {"ok": True}
        FO.auto_renew_tick(
            cfg, hosts=[h_fail_dr], t=now,
            ovr_fn=lambda *a, **kw: 0,
            grace_stop_fn=flaky_stop,
        )
        self.assertNotIn("m1", FO.auto_renew_state().get("grace_stop") or {})
        FO.auto_renew_tick(
            cfg, hosts=[h_fail_dr], t=now + 30,
            ovr_fn=lambda *a, **kw: 0,
            grace_stop_fn=flaky_stop,
        )
        self.assertEqual(calls_n["n"], 2)
        self.assertEqual(FO.auto_renew_state()["grace_stop"]["m1"]["jobs"], ["t1"])

        # 全 boundary 跳过时 renew.check 绝不误展 stage="grace_stop"
        h_only_bnd = self._mk_host("p2", end=end_s4, now=now, running=[j_bnd])
        FO.auto_renew_tick(cfg, hosts=[h_only_bnd], t=now, ovr_fn=lambda *a, **kw: 0)
        self.assertEqual(FO.auto_renew_state()["grace_stop"]["p2"]["jobs"], [])
        R.check([h_only_bnd], hcfg, now, ovr=lambda *a, **kw: 0)
        self.assertEqual(h_only_bnd["renew"]["stage"], "draining")

    def test_unlock_idle_fast_after_failure_skip_or_disable(self):
        now = 1_800_000_000.0
        self._write_pool_hosts(fleet_extra="pool_auto_renew = true\n")
        cfg = F.conf()
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        self._login(now)
        # 4) gentle 失败熔断后 renew.check 在 t < dl 自动解挂 idle_fast drain 回 deadline
        end_far = now + 10 * 3600
        R.lock_drain("m1", end_far, reason="idle_fast", ovr=lambda *a, **kw: 0, drain_s=7200, t=now)
        FO._finish_auto_try("m1", round(end_far), "gentle", ok=False, err="boom", t=now)
        ovrs = []
        e_far = self._mk_host("m1", end=end_far, now=now + 60)
        R.check([e_far], hcfg, now + 60, ovr=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0)
        self.assertEqual(R.state()["res"]["m1"]["mode"], "deadline")
        self.assertIn(("rm", "drain", "m1"), ovrs)

        # 4b) 零乒乓不变式回归（C_unlock ∩ C_lock == ∅）：idle_fast + is_skipped / idle_fast + not auto_en 连续 2 轮零抖动
        # 清理前序子段在 m1 遗留的 gentle 熔断记录，确保场景 A/B 各自独立纯净
        F.save_json(F.state_file("auto_renew.json"), {})
        # 场景 A：idle_fast + 本期不续（is_skipped=True）→ 第 1 轮撤回 deadline 零重锁，第 2 轮零 SSH / 零通知
        R.cancel("m1", ovr=lambda *a, **kw: 0)
        R.lock_drain("m1", end_far, reason="idle_fast", ovr=lambda *a, **kw: 0, drain_s=7200, t=now)
        FO.set_skip_renew("m1", True, cfg=cfg, hosts=[self._mk_host("m1", end=end_far, now=now)], account="adm", t=now)
        ovrs_a1, ovrs_a2 = [], []
        m_a1 = R.check([self._mk_host("m1", end=end_far, now=now + 60)], hcfg, now + 60,
                       ovr=lambda act, kind, hid, *a, **kw: ovrs_a1.append((act, kind, hid)) or 0)
        self.assertEqual(R.state()["res"]["m1"]["mode"], "deadline")
        self.assertNotIn(("add", "drain", "m1"), ovrs_a1)
        self.assertEqual(m_a1, [])
        m_a2 = R.check([self._mk_host("m1", end=end_far, now=now + 120)], hcfg, now + 120,
                       ovr=lambda act, kind, hid, *a, **kw: ovrs_a2.append((act, kind, hid)) or 0)
        self.assertEqual(ovrs_a2, [])
        self.assertEqual(m_a2, [])
        FO.set_skip_renew("m1", False, cfg=cfg, hosts=[self._mk_host("m1", end=end_far, now=now)], account="adm", t=now)

        # 场景 B：idle_fast + 中途关闭自动续租开关（not auto_en）→ 原地转 manual_ready，零多余 rm/add 乒乓
        self._write_pool_hosts(fleet_extra="pool_auto_renew = false\n")
        hcfg_off = {h["id"]: h for h in CF.active_hosts()}
        R.cancel("m1", ovr=lambda *a, **kw: 0)
        R.lock_drain("m1", end_far, reason="idle_fast", ovr=lambda *a, **kw: 0, drain_s=7200, t=now)
        ovrs_b1, ovrs_b2 = [], []
        R.check([self._mk_host("m1", end=end_far, now=now + 60)], hcfg_off, now + 60,
                ovr=lambda act, kind, hid, *a, **kw: ovrs_b1.append((act, kind, hid)) or 0)
        self.assertEqual(ovrs_b1, [])
        self.assertEqual(R.state()["res"]["m1"]["drain_reason"], "manual_ready")
        m_b2 = R.check([self._mk_host("m1", end=end_far, now=now + 120)], hcfg_off, now + 120,
                       ovr=lambda act, kind, hid, *a, **kw: ovrs_b2.append((act, kind, hid)) or 0)
        self.assertEqual(ovrs_b2, [])
        self.assertEqual(m_b2, [])

    def test_pool_draining_matches_fleet_server_id(self):
        # 5) 异 ID 升格池机（hid="h_promo", fleet_server="srv_99"）在 busy_ids={"srv_99"} 命中 pool_draining_hosts
        pm = {"p_x": {"hosts": ["h_promo", "m1"]}}
        hc_map = {"h_promo": {"id": "h_promo", "fleet_server": "srv_99"}, "m1": {"id": "m1"}}
        dr_list = FO.pool_draining_hosts("p_x", renew_st={"res": {}}, busy_ids={"srv_99"}, pool_map=pm, hosts_cfg=hc_map)
        self.assertEqual(dr_list, ["h_promo"])

    def test_drain_window_must_fit_renew_window(self):
        # 6) fleet.conf() 校验显式 auto_renew_drain_h > auto_renew_h
        self._write_pool_hosts(fleet_extra="auto_renew_h = 4\nauto_renew_drain_h = 6\n")
        with self.assertRaises(CF.ConfigError):
            F.conf()

    def test_host_can_hold_invalid_deadlines_and_duration(self):
        now = 1_800_000_000.0
        # 7) host_can_hold 面对非法 overrides/dur_min 安全返回不崩溃
        st_bad = {
            "t": "bad_t", "caps": list(WC.CAPS), "shared_pools": ["shared_pool"],
            "shared_scope": {"shared_pool": None},
            "shared_room": {"ng": 4, "cards": [{"i": 0, "uuid": "u0", "total": 24000, "used": 0}], "own": [], "nrun": 0},
            "overrides": [
                {"kind": "deadline", "at": "not-a-number"},
                {"kind": "deadline", "at": True},
                {"kind": "deadline", "at": float("inf")},
                {"kind": "deadline", "at": now + 3600},
            ],
        }
        self.assertTrue(FC.host_can_hold(st_bad, "shared_pool", "p1", now=now, dur_min=30))
        self.assertFalse(FC.host_can_hold(st_bad, "shared_pool", "p1", now=now, dur_min=float("nan")))
        self.assertFalse(FC.host_can_hold(st_bad, "shared_pool", "p1", now=now, dur_min=True))

    def test_manual_kill_overrides_file_stopping(self):
        # 1) worker load_kills：file: 置 stopping=True 后，重复 grace_stop 去重，但普通人工 kill 必走 begin_kill()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            (root / "state").mkdir(parents=True)
            home = Path(td) / "home"
            local = Path(td) / "local"
            with mock.patch.object(WC, "HOME", str(home)), mock.patch.object(WC, "LOCAL", str(local)):
                w = WK.Worker("h1")
                os.makedirs(os.path.dirname(w.p.kills), exist_ok=True)
                now = time.time()
                q = {"root": str(root), "jobs": "jobs/q.txt", "state": str(root / "state"), "logs": str(root / "logs")}
                w.running = {
                    "k_file": {"name": "j_file", "project": "p1", "pid": 4242, "t0": now - 10,
                               "stop": "file:.stop_flag", "q": q, "kind": "queue"},
                }
                base_req = {
                    "id": "r1", "project": "p1", "name": "j_file", "pid": 4242, "t0": now - 10,
                    "root": str(root), "queue": "jobs/q.txt", "requeue": True, "by": "auto_renew", "t": now,
                }
                # 首次 grace_stop：写停文件、置 stopping=True，未设 killing
                Path(w.p.kills).write_text(json.dumps([{**base_req, "mode": "grace_stop"}]), encoding="utf-8")
                with mock.patch.object(w, "alive_job", return_value=True):
                    self.assertTrue(w.load_kills(now=now))
                self.assertTrue(w.running["k_file"].get("stopping"))
                self.assertFalse(w.running["k_file"].get("killing"))

                # 重复 grace_stop：幂等跳过
                Path(w.p.kills).write_text(json.dumps([{**base_req, "id": "r2", "mode": "grace_stop"}]), encoding="utf-8")
                with mock.patch.object(w, "alive_job", return_value=True):
                    self.assertFalse(w.load_kills(now=now + 5))

                # 普通人工 kill（无 mode="grace_stop"）：必须不被 stopping 拦截，正常进入 begin_kill() 发 SIGTERM
                sigs = []
                Path(w.p.kills).write_text(
                    json.dumps([{**base_req, "id": "r3", "requeue": False, "by": "alice"}]),
                    encoding="utf-8",
                )
                self.enterContext(mock.patch.object(WC, "pstart", return_value=now - 10))  # 合成 PID 不查询本机进程
                with mock.patch.object(w, "alive_job", return_value=True), \
                     mock.patch.object(w, "send_signal", side_effect=lambda j, sig: sigs.append((j["name"], sig))):
                    self.assertTrue(w.load_kills(now=now + 10))
                self.assertEqual(len(sigs), 1)
                self.assertEqual(sigs[0][0], "j_file")
                self.assertTrue(w.running["k_file"].get("killing"))

    def test_partial_grace_stop_retries_only_failed(self):
        # 2) auto_renew_tick S4-b：同机两可中断任务一成一败后，下轮仅补发失败任务，不重发已成功任务
        now2 = 1_800_000_000.0
        self._write_pool_hosts(fleet_extra="pool_auto_renew = true\n")
        cfg = F.conf()
        self._login(now2)
        end = now2 + 38 * 60
        j_ok = {**running_job("exp_ok", "p1", pid=5001), "stop": "term", "t0": now2 - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        j_retry = {**running_job("exp_retry", "p1", pid=5002), "stop": "file:.stop", "t0": now2 - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        j_bnd = {**running_job("exp_bnd", "p2", pid=5003), "stop": "boundary", "t0": now2 - 600, "root": "/data/lab/p2", "queue": "jobs/q.txt"}
        h_m1 = self._mk_host("m1", end=end, now=now2, running=[j_ok, j_retry, j_bnd])
        attempts = []
        round_no = {"n": 1}

        def partial_stop(hid, job, **kw):
            attempts.append((round_no["n"], job["name"]))
            if round_no["n"] == 1 and job["name"] == "exp_retry":
                raise RuntimeError("ssh transient error")
            return {"ok": True}

        msgs1 = FO.auto_renew_tick(cfg, hosts=[h_m1], t=now2, ovr_fn=lambda *a, **kw: 0, grace_stop_fn=partial_stop)
        self.assertEqual(attempts, [(1, "exp_ok"), (1, "exp_retry")])
        gs1 = FO.auto_renew_state()["grace_stop"]["m1"]
        self.assertEqual(gs1["jobs"], ["exp_ok"])
        self.assertEqual(len(gs1["sent_keys"]), 1)
        self.assertTrue(any("exp_ok" in m and "exp_retry" not in m for m in msgs1))

        # 第 2 轮：只向 exp_retry 补发，绝不对 exp_ok 重复发、也不打断 exp_bnd
        round_no["n"] = 2
        attempts.clear()
        msgs2 = FO.auto_renew_tick(cfg, hosts=[h_m1], t=now2 + 30, ovr_fn=lambda *a, **kw: 0, grace_stop_fn=partial_stop)
        self.assertEqual(attempts, [(2, "exp_retry")])
        gs2 = FO.auto_renew_state()["grace_stop"]["m1"]
        self.assertEqual(gs2["jobs"], ["exp_ok", "exp_retry"])
        self.assertEqual(len(gs2["sent_keys"]), 2)
        self.assertTrue(any("exp_retry" in m and "补发" in m for m in msgs2))

        # 第 3 轮：全部可中断任务均已发送，零调用、零通知
        round_no["n"] = 3
        attempts.clear()
        msgs3 = FO.auto_renew_tick(cfg, hosts=[h_m1], t=now2 + 60, ovr_fn=lambda *a, **kw: 0, grace_stop_fn=partial_stop)
        self.assertEqual(attempts, [])
        self.assertEqual(msgs3, [])

    def test_host_override_authoritative_view_and_session_notices(self):
        now = 1_800_000_000.0
        # 1a) 全局关 + 池关 + 单机 m1 显式 auto_renew = true（关闭自动续登时校验 session_notices 识别单机覆盖）
        self._write_pool_hosts(
            fleet_extra="auto_relogin = false\nauto_renew = false\npool_auto_renew = false\n",
            pool_extra="auto_renew = false\n",
            host1_extra="auto_renew = true\n",
        )
        cfg = F.conf()
        v = FO.view(cfg, t=now)["auto_renew"]
        self.assertTrue(v["any_enabled"])
        self.assertTrue(v["enabled_by_id"].get("m1"))
        self.assertFalse(v["enabled_by_id"].get("p2"))
        self.assertFalse(v["enabled_by_id"].get("other1"))
        # 未登录时 session_notices 经 _auto_renew_enabled_map 同样识别单机覆盖并推送提醒
        notices = FO.session_notices(cfg, hosts=[self._mk_host("m1", end=now + 10 * 3600, now=now)], t=now)
        self.assertTrue(any("未登录" in n or "失效" in n for n in notices), f"单机开启自动续租应触发登录提醒：{notices}")

        # 1b) 全局+池开 + 单机 m1 显式 auto_renew = false
        self._write_pool_hosts(
            fleet_extra="auto_renew = false\npool_auto_renew = true\n",
            host1_extra="auto_renew = false\n",
        )
        cfg_b = F.conf()
        v_b = FO.view(cfg_b, t=now)["auto_renew"]
        self.assertTrue(v_b["any_enabled"])
        self.assertFalse(v_b["enabled_by_id"].get("m1"))
        self.assertTrue(v_b["enabled_by_id"].get("p2"))

    def test_grace_stop_bounded_by_window(self):
        now = 1_800_000_000.0
        self._write_pool_hosts()
        # 2a) 配置校验：set_fleet_auto 与 fleet.conf 均拒绝 grace_stop_min > auto_renew_h * 60
        with self.assertRaises(CF.ConfigError):
            CF.set_fleet_auto({"auto_renew_h": 1, "auto_renew_drain_h": 0.5, "force_warn_min": 360, "grace_stop_min": 300, "force_renew_min": 30})
        self._write_pool_hosts(
            fleet_extra="auto_renew_h = 1\nauto_renew_drain_h = 0.5\nforce_warn_min = 360\ngrace_stop_min = 300\nforce_renew_min = 30\n",
        )
        with self.assertRaises(CF.ConfigError):
            F.conf()

        # 历史缺键 grace_stop_min 且 auto_renew_h = 0 时安全钳位为 0 不炸启动；force_warn_min = 0 时同样必得 0（绝不反向算成 1440）
        self._write_pool_hosts(fleet_extra="auto_renew_h = 0\nauto_renew_drain_h = 2\nforce_warn_min = 60\nforce_renew_min = 30\n")
        self.assertEqual(F.conf()["grace_stop_min"], 0)
        saved_zero_h = CF.set_fleet_auto({"auto_recover": True})
        self.assertEqual(saved_zero_h["grace_stop_min"], 0)
        self._write_pool_hosts(fleet_extra="auto_renew_h = 24\nforce_warn_min = 0\nforce_renew_min = 0\n")
        self.assertEqual(F.conf()["grace_stop_min"], 0)
        saved_zero_fw = CF.set_fleet_auto({"auto_recover": True})
        self.assertEqual(saved_zero_fw["grace_stop_min"], 0)

        # 2b) 运行期双保险：即使直接传入未校验 cfg（auto_renew_h=1, grace_stop_min=300），T-4h 绝不提前锁 drain 或发优雅停
        self._write_pool_hosts(fleet_extra="pool_auto_renew = true\n")
        self._login(now)
        raw_cfg = {**F.conf(), "auto_renew_h": 1, "auto_renew_drain_h": 0.5, "force_warn_min": 360, "grace_stop_min": 300, "force_renew_min": 30}
        end_4h = now + 4 * 3600
        j_term = {**running_job("j_term", "p1", pid=6001), "stop": "term", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}
        h_4h = self._mk_host("m1", end=end_4h, now=now, running=[j_term])
        ovrs, stops = [], []
        FO.auto_renew_tick(
            raw_cfg, hosts=[h_4h], t=now,
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0,
            grace_stop_fn=lambda hid, job, **kw: stops.append((hid, job["name"])) or {"ok": True},
        )
        self.assertEqual(ovrs, [], "T-4h 在 1h 温和续租窗口之外，绝不能提前锁 drain")
        self.assertEqual(stops, [], "T-4h 在 1h 温和续租窗口之外，绝不能提前发优雅停")

        # 进入 1h 温和续租窗口内（T-45m）正常触发锁 drain + 优雅停
        end_45m = now + 45 * 60
        h_45m = self._mk_host("m1", end=end_45m, now=now, running=[j_term])
        FO.auto_renew_tick(
            raw_cfg, hosts=[h_45m], t=now,
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs.append((act, kind, hid)) or 0,
            grace_stop_fn=lambda hid, job, **kw: stops.append((hid, job["name"])) or {"ok": True},
        )
        self.assertIn(("add", "drain", "m1"), ovrs)
        self.assertEqual(stops, [("m1", "j_term")])

    def test_grace_stop_never_leaves_premature_drain_on_old_worker_or_all_skipped(self):
        """终审第 3 轮 P2 回归（4858906682）：
        1) drain_h=2, grace_stop_min=300 且旧 worker 未报 gstop1 时，T-4h 绝不提前下发 drain，保持 deadline 可接短任务；
        2) 支持 gstop1 但全部可中断任务均被永久跳过（jobs=[]）且尚早于 drain_h（T-4h）时，立即回滚刚落的 grace_stop drain 退回 deadline。"""
        now = 1_800_000_000.0
        self._write_pool_hosts(
            fleet_extra="pool_auto_renew = true\nauto_renew_h = 24\nauto_renew_drain_h = 2\n"
                        "force_warn_min = 360\ngrace_stop_min = 300\nforce_renew_min = 30\n",
        )
        cfg = F.conf()
        self._login(now)
        end_4h = now + 4 * 3600
        j_term = {**running_job("j_old_wk", "p1", pid=7001), "stop": "term", "t0": now - 600, "root": "/data/lab/p1", "queue": "jobs/q.txt"}

        # 场景 1：旧 worker 缺 gstop1（caps=["shq1"]）→ 锁前直接拦截，0 drain，保持 deadline
        R.reserve("m1", end_4h, auto=True, ovr=lambda *a, **kw: 0, drain_s=7200)
        h_old = self._mk_host("m1", end=end_4h, now=now, running=[j_term], caps=["shq1"])
        ovrs_old, stops_old = [], []
        FO.auto_renew_tick(
            cfg, hosts=[h_old], t=now,
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs_old.append((act, kind, hid)) or 0,
            grace_stop_fn=lambda *a, **kw: stops_old.append(a) or {"ok": True},
        )
        self.assertEqual(ovrs_old, [], "旧 worker 缺 gstop1 时 T-4h 绝不能提前下发 drain")
        self.assertEqual(stops_old, [])
        self.assertEqual(R.state()["res"]["m1"]["mode"], "deadline")
        self.assertEqual(FO.auto_renew_state()["grace_stop"]["m1"]["jobs"], [])

        # 场景 2：支持 gstop1，但任务全部被永久跳过（如无有效 PID / no_pid）→ T-4h 立即回滚刚落的 grace_stop drain 回 deadline
        R.reserve("p2", end_4h, auto=True, ovr=lambda *a, **kw: 0, drain_s=7200)
        h_skip = self._mk_host("p2", end=end_4h, now=now, running=[j_term], caps=list(WC.CAPS))
        ovrs_sk = []
        FO.auto_renew_tick(
            cfg, hosts=[h_skip], t=now,
            ovr_fn=lambda act, kind, hid, *a, **kw: ovrs_sk.append((act, kind, hid)) or 0,
            grace_stop_fn=lambda *a, **kw: {"ok": False, "skipped": "no_pid", "reason": "缺少有效 PID"},
        )
        self.assertIn(("rm", "drain", "p2"), ovrs_sk)
        self.assertEqual(R.state()["res"]["p2"]["mode"], "deadline")
        self.assertEqual(FO.auto_renew_state()["grace_stop"]["p2"]["jobs"], [])

        self._check_stale_and_manual_drain(now, end_4h, j_term)

    def _check_stale_and_manual_drain(self, now, end_4h, j_term):
        # 场景 3：崩溃残留（gs_rec is None）或上一租期旧 grace_stop 记录下，R.check() 自动解挂 grace_stop 回 deadline（零乒乓）
        F.save_json(F.state_file("auto_renew.json"), {
            "grace_stop": {"m1": {"lease_end": round(end_4h - 7 * 86400), "jobs": ["old_job"], "sent_keys": ["k0"]}},
        })
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        R.cancel("m1", ovr=lambda *a, **kw: 0)
        R.reserve("m1", end_4h, auto=True, ovr=lambda *a, **kw: 0, drain_s=7200)
        R.lock_drain("m1", end_4h, reason="grace_stop", ovr=lambda *a, **kw: 0, drain_s=7200, t=now)
        ovrs_c1, ovrs_c2 = [], []
        h_c = self._mk_host("m1", end=end_4h, now=now + 30, running=[j_term])
        R.check([h_c], hcfg, now + 30, ovr=lambda act, kind, hid, *a, **kw: ovrs_c1.append((act, kind, hid)) or 0)
        self.assertIn(("rm", "drain", "m1"), ovrs_c1)
        self.assertEqual(R.state()["res"]["m1"]["mode"], "deadline")
        R.check([h_c], hcfg, now + 60, ovr=lambda act, kind, hid, *a, **kw: ovrs_c2.append((act, kind, hid)) or 0)
        self.assertEqual(ovrs_c2, [])

        # 场景 4：用户手动预备续租（auto=False, mode="drain"）绝不被 lock_drain(reason="grace_stop") + unlock_idle_drain 误撤
        R.cancel("p2", ovr=lambda *a, **kw: 0)
        R.reserve("p2", end_4h, auto=False, ovr=lambda *a, **kw: 0, drain_s=7200)
        R.lock_drain("p2", end_4h, reason="grace_stop", ovr=lambda *a, **kw: 0, drain_s=7200, t=now)
        self.assertNotEqual(R.state()["res"]["p2"].get("drain_reason"), "grace_stop")
        self.assertFalse(R.unlock_idle_drain("p2", end_4h, ovr=lambda *a, **kw: 0, drain_s=7200, t=now, reasons=("grace_stop",)))
        self.assertEqual(R.state()["res"]["p2"]["mode"], "drain")


if __name__ == "__main__":
    unittest.main()
