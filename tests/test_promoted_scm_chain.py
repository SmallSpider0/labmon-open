"""#907 升格入池的组内 SCM 常驻主机全链路真实上游集成测试。

覆盖：
1. pool.promote_fleet_server() 新升格与历史未补 platform_kind 的旧 hosts.toml（同 id、异名同 ssh:port）
   在 config.host_platform / caps.host_caps / overview._host_entry 配置态与快照态严格等价；
2. renew.check() 自动预备、本地盘依赖 loss 采集与严格红线隔离（未入池/未借用他人机、member_auto、直接借用 guest、外租 other 不误入）；
3. fleetops._host_lease_and_state()、_host_down_info()、fleet.guard_state()、fleetview.view() 与 steps_of() 实时 worker 侧接入；
4. 模拟平台下 fleetops.run_renew() / run_recover() / run_ka() 走 R.begin + mine_up/R.after（含 loss.fatal 保护与 renew_ready 唤醒），
   以及未入池/未借用普通组内他人机仍严格走 keepalive、借用机与非 SCM 外租机零回归。
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import caps as CP
from labmon import config as CF
from labmon import fleet as F
from labmon import fleetboot as FB
from labmon import fleetops as FO
from labmon import fleetview as FV
from labmon import lease as LS
from labmon import overview as O
from labmon import platform as P
from labmon import pool as PO
from labmon import renew as R
from labmon import users as U
from labmon.state import save_json
from tests.test_fleetops import FleetPlat, PRIV, PUB


class PromotedScmChainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.hosts_path = self.d / "hosts.toml"
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "on",
        })
        self.env.start()
        self.plat = FleetPlat(lag=0)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.plat.jobs = [
            {"id": "j_new", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15001", "image": "reg/ubuntu:aa"},
            {"id": "j_old", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15002", "image": "reg/ubuntu:bb"},
            {"id": "j_addr", "taskName": "CC", "poolName": PUB, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15003", "image": "reg/ubuntu:cc"},
            {"id": "j_plain", "taskName": "DD", "poolName": PUB, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15004", "image": "reg/ubuntu:dd"},
            {"id": "j_br", "taskName": "EE", "poolName": PRIV, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15005", "image": "reg/ubuntu:ee"},
        ]

    def _write_base_hosts(self):
        self.hosts_path.write_text(f"""
[[hosts]]
id = "mine1"
label = "自用机"
ssh = "root@198.51.100.10"
port = 15100
worker_home = "/data/lab/labmon"
data_root = "/data/lab"
ka_bin = "/data/lab/ka/bin"
shared = ["/data/lab"]
platform = "{self.plat.url}"
platform_user = "u"
platform_job = "ME"
platform_pool = "{PRIV}"
lease_days = 10

[[hosts]]
id = "fsrv_old"
label = "旧升格同ID"
ssh = "root@198.51.100.22"
port = 15002
worker_home = "/data/lab/labmon"
data_root = "/data/lab"
ka_bin = "/data/lab/ka/bin"
shared = ["/data/lab"]
worker = "auto"
share = "pool"
lease_days = 10

[[hosts]]
id = "h_legacy_addr"
label = "旧升格同地址"
ssh = "root@198.51.100.23"
port = 15003
worker_home = "/data/lab/labmon"
data_root = "/data/lab"
ka_bin = "/data/lab/ka/bin"
shared = ["/data/lab"]
worker = "auto"
share = "pool"
lease_days = 10

[[hosts]]
id = "rent_ext"
label = "外租机"
ssh = "ubuntu@203.0.113.10"
port = 22
worker_home = "/work/labmon"
data_root = "/work"
standalone = true
lease_until = "2026-12-31 00:00"

[[hosts]]
id = "own_box"
label = "自有主机"
ssh = "ubuntu@203.0.113.11"
port = 22
worker_home = "/work/labmon"
data_root = "/work"
standalone = true

[pools.shared_pool]
label = "共有算力池"
hosts = ["mine1", "fsrv_old", "h_legacy_addr"]
members = ["alice"]

[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
public_max = 5
lease_days = 10
keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"

[[fleet.servers]]
id = "fsrv_new"
holder = "AA"
job = "AA"
ssh = "root@198.51.100.21"
port = 15001
pool = "{PRIV}"
worker_home = "/data/lab/labmon"
ka_bin = "/data/lab/ka/bin"

[[fleet.servers]]
id = "fsrv_old"
holder = "BB"
job = "BB"
ssh = "root@198.51.100.22"
port = 15002
pool = "{PUB}"

[[fleet.servers]]
id = "fsrv_addr"
holder = "CC"
job = "CC"
ssh = "root@198.51.100.23"
port = 15003
pool = "{PUB}"

[[fleet.servers]]
id = "fsrv_plain"
holder = "DD"
job = "DD"
ssh = "root@198.51.100.24"
port = 15004
pool = "{PUB}"

[[fleet.servers]]
id = "fsrv_br"
holder = "EE"
job = "EE"
ssh = "root@198.51.100.25"
port = 15005
pool = "{PRIV}"
borrow_since = "2026-11-05 12:00"
borrow_until = "2026-11-07 12:00"
borrow_by = "ME"

[[fleet.servers]]
id = "fsrv_ma"
holder = "FF"
job = "FF"
ssh = "root@198.51.100.26"
port = 15006
pool = "{PUB}"
""", encoding="utf-8")
        # 为 FF 绑定普通用户账号，使 fsrv_ma 经真实上游成为 member_auto
        with mock.patch.object(U, "_check_bind"):
            U.add("boss", "admin", "init", person="ME")
            U.add("alice", "user", "boss", person="FF")

    def _promote_new_into_pool(self):
        with mock.patch.object(LS, "primary", return_value=True):
            res = PO.promote_fleet_server("fsrv_new", confirmed=True, by="boss", snap={"hosts": [], "regs": []})
            self.assertEqual(res["id"], "fsrv_new")
            CF.save_pool("shared_pool", label="共有算力池",
                         hosts=["mine1", "fsrv_new", "fsrv_old", "h_legacy_addr"],
                         members=["alice"], create=False, by="boss")

    def _worker_status(self, *, t: float, started: float, running=None, waiting=None, local_jobs=None):
        return {
            "t": t,
            "info": {
                "started": started,
                "gpus": [{"i": 0, "name": "A100", "total": 80000, "used": 2000, "util": 0, "uuid": "GPU-0"}],
                "cpu_quota": 16, "nproc": 64,
                "mem": {"used": 4 * CF.GIB, "limit": 64 * CF.GIB},
            },
            "running": running or [],
            "waiting": waiting or [],
            "external": [],
            "queues": [],
            "local": {"jobs": local_jobs or []},
        }

    def test_promote_and_legacy_hosts_caps_equivalence(self):
        """新升格与旧配置升格主机在 raw 配置态、active_hosts 与 _host_entry 快照态严格等价，且对照组严格隔离。"""
        self._write_base_hosts()
        self._promote_new_into_pool()

        raw = CF._read_toml(self.hosts_path)
        raw_by_id = {h["id"]: h for h in raw["hosts"]}
        # 新升格写了 platform_kind="scm"，绝不写 platform_job/platform_pool 以免重复进 fleetboot.mine
        self.assertEqual(raw_by_id["fsrv_new"].get("platform_kind"), "scm")
        self.assertNotIn("platform_job", raw_by_id["fsrv_new"])
        self.assertNotIn("platform_pool", raw_by_id["fsrv_new"])
        # 旧配置未写 platform_kind，直接读 raw 块仍识别为 scm
        self.assertIsNone(raw_by_id["fsrv_old"].get("platform_kind"))
        self.assertIsNone(raw_by_id["h_legacy_addr"].get("platform_kind"))
        self.assertEqual(CF.host_platform(raw_by_id["fsrv_old"]), "scm")
        self.assertEqual(CF.host_platform(raw_by_id["h_legacy_addr"]), "scm")
        self.assertEqual(CF.host_platform(raw_by_id["rent_ext"]), "other")
        self.assertEqual(CF.host_platform(raw_by_id["own_box"]), "none")

        fcfg = F.conf()
        mine_ids = {x["id"] for x in FB.mine(fcfg)}
        self.assertEqual(mine_ids, {"mine1"})
        self.assertNotIn("fsrv_new", mine_ids)
        self.assertNotIn("fsrv_old", mine_ids)
        self.assertNotIn("h_legacy_addr", mine_ids)

        active = {h["id"]: h for h in CF.active_hosts()}
        now = 1_800_000_000.0
        for hid, exp_fid in (("fsrv_new", "fsrv_new"), ("fsrv_old", "fsrv_old"), ("h_legacy_addr", "fsrv_addr")):
            h = active[hid]
            self.assertEqual(CF.host_platform(h), "scm")
            self.assertTrue(CF.is_scm_managed_host(h))
            cfg_caps = CP.host_caps(h)
            self.assertEqual(cfg_caps.source, "hosts")
            self.assertEqual(cfg_caps.platform_ops, "scm")
            self.assertEqual(cfg_caps.keepalive, "own")
            self.assertTrue(CP.supports(cfg_caps, "platform_renew")[0])
            entry = O._host_entry(h, {"status": self._worker_status(t=now, started=now - 3600), "clock": int(now)}, None, False, None, self.d, now)
            self.assertEqual(CP.caps_of_entry(entry), cfg_caps)
            self.assertTrue(CF.is_scm_managed_host(entry))
            self.assertIsInstance(entry["platform"], dict)
            self.assertEqual(entry["platform"].get("fleet_id"), exp_fid)
            self.assertEqual(CP.host_caps(CF.host_defaults(dict(raw_by_id[hid]))), cfg_caps)

        # 对照组严格隔离：member_auto、直接借用 guest、外租 other、自有 none
        for hid, exp_src, exp_ops in (
            ("fsrv_ma", "member", "scm"),
            ("fsrv_br", "guest", "scm"),
            ("rent_ext", "hosts", "remind"),
            ("own_box", "hosts", "none"),
        ):
            h = active[hid]
            self.assertFalse(CF.is_scm_managed_host(h), hid)
            cfg_caps = CP.host_caps(h)
            self.assertEqual((cfg_caps.source, cfg_caps.platform_ops), (exp_src, exp_ops), hid)
            entry = O._host_entry(h, {"status": self._worker_status(t=now, started=now - 3600), "clock": int(now)}, None, False, None, self.d, now)
            self.assertEqual(CP.caps_of_entry(entry), cfg_caps, hid)
            self.assertFalse(CF.is_scm_managed_host(entry), hid)
            self.assertIsNone(entry["platform"], hid)

        # 普通组内他人机 fsrv_plain 不在 active_hosts，且 fleet 判定严格返回 False
        self.assertNotIn("fsrv_plain", active)
        srvs = {s["id"]: s for s in fcfg["servers"]}
        self.assertIsNone(CF.promoted_fleet_host(srvs["fsrv_plain"]))
        self.assertFalse(CF.is_promoted_fleet(srvs["fsrv_plain"]))
        self.assertFalse(CF.is_scm_slot(srvs["fsrv_plain"]))
        self.assertFalse(CF.is_fleet_worker_managed(srvs["fsrv_plain"]))
        self.assertFalse(CF.is_promoted_fleet(srvs["fsrv_ma"]))
        self.assertFalse(CF.is_fleet_worker_managed(srvs["fsrv_ma"]))
        self.assertFalse(CF.is_promoted_fleet(srvs["fsrv_br"]))
        self.assertTrue(CF.is_fleet_worker_managed(srvs["fsrv_br"]))
        for sid, exp_hid in (("fsrv_new", "fsrv_new"), ("fsrv_old", "fsrv_old"), ("fsrv_addr", "h_legacy_addr")):
            self.assertTrue(CF.is_promoted_fleet(srvs[sid]), sid)
            self.assertTrue(CF.is_scm_slot(srvs[sid]), sid)
            self.assertTrue(CF.is_fleet_worker_managed(srvs[sid]), sid)
            self.assertEqual(CF.fleet_host_id(srvs[sid]), exp_hid)

    def test_renew_check_and_redline_isolation(self):
        """升格入池主机（新升格 + 旧配置）自动进入 renew.check() 预备与 loss 采集；member_auto / guest / other 绝不误入。"""
        self._write_base_hosts()
        self._promote_new_into_pool()
        active = {h["id"]: h for h in CF.active_hosts()}
        now = 1_800_000_000.0
        soon_end = now + 10 * 3600
        entries = []
        for hid in ("fsrv_new", "fsrv_old", "h_legacy_addr", "fsrv_ma", "fsrv_br", "rent_ext"):
            e = O._host_entry(active[hid], {
                "status": self._worker_status(
                    t=now, started=now - 9 * 86400,
                    local_jobs=[{"project": "p1", "job": "j1", "heal": False, "bytes": 1000, "files": ["/tmp/a"]}],
                ),
                "clock": int(now),
            }, None, False, None, self.d, now)
            e["lease_end"] = soon_end
            entries.append(e)

        drains: list[tuple[str, str, str]] = []

        def fake_ovr(act, kind, hid, *a, **kw):
            drains.append((hid, kind, act))
            return 0

        msgs = R.check(
            entries, active, now,
            reserve_fn=lambda hid, end, auto=False: R.reserve(hid, end, auto=auto, ovr=fake_ovr),
            ovr=fake_ovr, busy=(),
        )
        by_id = {e["id"]: e for e in entries}
        # 三台升格常驻机全部自动进入 S1 软截止控流并采集本地盘依赖（因存在 loss.fatal 且未登录，#908 不会提前将三台全锁 drain）
        for hid in ("fsrv_new", "fsrv_old", "h_legacy_addr"):
            self.assertIsNotNone(by_id[hid]["auto_res"], hid)
            self.assertIsNotNone(by_id[hid]["renew"], hid)
            self.assertEqual(by_id[hid]["renew"]["stage"], "deadline", hid)
            self.assertIn(hid, R.state()["loss"])
            self.assertTrue(any(d[0] == hid and d[1] == "deadline" for d in drains), (hid, drains))
        self.assertEqual(len(msgs), 3)
        self.assertTrue(all(any(hid in m or active[hid]["label"] in m for hid in ("fsrv_new", "fsrv_old", "h_legacy_addr")) for m in msgs), msgs)
        self.assertFalse(any(hid in m for m in msgs for hid in ("fsrv_ma", "fsrv_br", "rent_ext")), msgs)
        # 红线隔离：member_auto / 借用 guest / 非 SCM 外租 other 绝不进入自动预备，也不下发 deadline/drain
        for hid in ("fsrv_ma", "fsrv_br", "rent_ext"):
            self.assertIsNone(by_id[hid]["auto_res"], hid)
            self.assertIsNone(by_id[hid]["renew"], hid)
            self.assertNotIn(hid, R.state()["loss"])
            self.assertFalse(any(d[0] == hid for d in drains), (hid, drains))

    def test_fleetops_realtime_worker_state_guard_and_fleetview(self):
        """升格主机在 _host_lease_and_state / _host_down_info / guard_state / fleetview / steps_of 走实时 worker 侧；未入池他人机严格维持只读探针侧。"""
        self._write_base_hosts()
        self._promote_new_into_pool()
        fcfg = F.conf()
        now = time.time()
        started = now - 9 * 86400
        # 故意把 fleet/state.json 写成 10 分钟前滞后的“在跑实验”，验证升格主机优先采用实时 worker 快照的“空闲”
        F.state_dir().mkdir(parents=True, exist_ok=True)
        stale_fleet = {
            sid: {
                "last": now - 600,
                "started": started,
                "sample": {"state": "job", "work": [{"kind": "job", "label": "old_probe.py"}]},
            }
            for sid in ("fsrv_new", "fsrv_old", "fsrv_addr", "fsrv_plain")
        }
        save_json(F.state_file("state.json"), stale_fleet)

        hosts_snap = []
        hosts_down_by_id = {}
        for hid in ("fsrv_new", "fsrv_old", "h_legacy_addr"):
            hosts_snap.append({
                "id": hid, "label": hid, "worker_up": True, "age": 5.0, "lan_off": False, "error": None,
                "lease_end": started + 10 * 86400,
                "health": {"state": "ok", "fails": 0, "since": None, "why": None},
                "lw": {"ok": True, "risk": False, "user": 0.1, "shm": 0.0, "used": 0.1},
                "status": self._worker_status(t=now, started=started, running=[]),
            })
            hosts_down_by_id[hid] = {
                "id": hid, "label": hid, "worker_up": False, "lan_off": False, "error": "timeout",
                "health": {"state": "down", "fails": 3, "since": now - 900, "why": "连接失败"},
            }
        hosts_by_id = {e["id"]: e for e in hosts_snap}
        srvs = {s["id"]: s for s in fcfg["servers"]}

        for sid in ("fsrv_new", "fsrv_old", "fsrv_addr"):
            end, is_idle, _, worker_side, why = FO._host_lease_and_state(srvs[sid], fcfg, hosts_by_id, stale_fleet, boots={})
            self.assertTrue(worker_side, sid)
            self.assertTrue(is_idle, (sid, why))
            self.assertIsNone(why)
            self.assertIsNotNone(end)
            # _host_down_info 也优先读实时 worker health
            online, fails, since = FO._host_down_info(srvs[sid], hosts_down_by_id, stale_fleet)
            self.assertFalse(online)
            self.assertEqual(fails, 3)
            self.assertEqual(since, now - 900)
            # 保活守护归 worker 管，不与常驻 worker 抢卡
            self.assertEqual(F.guard_state(srvs[sid], stale_fleet[sid], fcfg, now), {"on": False, "status": "worker"})
            # 续租步骤文案为“等 ssh、拉起 worker”
            steps = FO.steps_of("renew", fcfg, [sid])
            self.assertTrue(steps[-1].endswith(FO.TAIL_MINE), steps)

        # 红线对照：未入池、未借用的普通组内他人机 fsrv_plain 严格保持 worker_side=False，读探针旧状态，steps 走“开保活”
        _, is_idle_p, _, worker_side_p, why_p = FO._host_lease_and_state(srvs["fsrv_plain"], fcfg, hosts_by_id, stale_fleet, boots={})
        self.assertFalse(worker_side_p)
        self.assertFalse(is_idle_p)
        self.assertIn("在跑实验", why_p or "")
        self.assertNotEqual(F.guard_state(srvs["fsrv_plain"], stale_fleet["fsrv_plain"], fcfg, now)["status"], "worker")
        self.assertTrue(FO.steps_of("renew", fcfg, ["fsrv_plain"])[-1].endswith(FO.RENEW_EACH[-1]))

        # fleetview.view()：升格机带 promoted=True、实时 worker state=idle，且不给 reserve（不可借用）
        fv = FV.view(hosts=hosts_snap, t=now, cfg=fcfg)
        fv_by_id = {x["id"]: x for x in fv["servers"]}
        self.assertTrue(fv_by_id["fsrv_new"].get("promoted"))
        self.assertEqual(fv_by_id["fsrv_new"]["state"], "idle")
        self.assertIsNone(fv_by_id["fsrv_new"]["reserve"])
        self.assertTrue(fv_by_id["fsrv_addr"].get("promoted"))
        self.assertEqual(fv_by_id["fsrv_addr"].get("host_id"), "h_legacy_addr")
        self.assertEqual(fv_by_id["fsrv_addr"]["state"], "idle")
        self.assertFalse(fv_by_id["fsrv_plain"].get("promoted", False))
        self.assertEqual(fv_by_id["fsrv_plain"]["state"], "job")

    def test_run_renew_recover_ka_full_chain_with_fake_platform(self):
        """模拟平台端到端：升格机续租/自动拉起/继续走 R.begin + mine_up/R.after（含 loss.fatal 与 renew_ready）；未入池他人机走 keepalive；借用机零回归。"""
        self._write_base_hosts()
        self._promote_new_into_pool()
        fcfg = F.conf()
        cli = P.Client(self.plat.url)
        cli.login("u", "pw", cli.captcha())
        now = time.time()
        drains: list[tuple[str, str, str]] = []
        started_workers: list[str] = []
        ka_calls: list[str] = []

        def fake_ovr(act, kind, hid, *a, **kw):
            drains.append((hid, kind, act))
            return 0

        def fake_start_worker(hid):
            started_workers.append(hid)
            return 0, "started"

        def fake_ka(s, cfg, ssh_fn, poll, wait_s):
            ka_calls.append(s["id"])
            return "ssh 已连上，保活已开"

        def init_op(kind: str, ids: list[str]):
            save_json(F.state_file("op.json"), {
                "kind": kind, "t0": round(now), "active": True, "error": None, "ids": ids,
                "steps": [{"name": n, "state": "wait"} for n in FO.steps_of(kind, fcfg, ids)],
                "servers": {},
            })

        self._chain_promoted_renew(fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls)
        self._chain_promoted_ka_recover(fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls)
        self._chain_plain_and_borrowed(fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls)

    def _chain_promoted_renew(self, fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls):
        # 1. 升格新主机 fsrv_new 无 fatal 本地依赖：续租走 R.begin + mine_up/R.after，写 renew_ready 唤醒，绝不调 keepalive
        init_op("renew", ["fsrv_new"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka):
            FO.run_renew(
                fcfg, cli, ["fsrv_new"], password=lambda u: "pw",
                pace=0, poll=0, wait_s=5, ssh_poll=0, ssh_wait_s=5,
                probe_mine=lambda hid, **kw: ("idle", ""),
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
                t=now,
            )
        op = FO.op()
        self.assertIsNone(op.get("error"), op)
        self.assertEqual(started_workers, ["fsrv_new"])
        self.assertEqual(ka_calls, [])
        # R.after 已写 done 与 renew_ready 唤醒事件
        self.assertIn("fsrv_new", R.state()["done"])
        wakes = R.wakes(now + 10)
        self.assertTrue(any(w["key"].startswith("renew_ready:fsrv_new:") for w in wakes), wakes)

        # 2. 旧配置异名同地址 fsrv_addr（对应 [[hosts]] h_legacy_addr）带不可自愈本地依赖 loss.fatal：
        #    续租前 R.begin 冻结记录，R.after 拉起 worker 后保持 state="held"（不解除 drain）
        active = {h["id"]: h for h in CF.active_hosts()}
        e_addr = O._host_entry(active["h_legacy_addr"], {
            "status": self._worker_status(
                t=now, started=now - 5 * 86400,
                local_jobs=[{"project": "p1", "job": "j_fatal", "heal": False, "bytes": 2048, "files": ["/tmp/f.bin"]}],
            ),
            "clock": int(now),
        }, None, False, None, self.d, now)
        e_addr["lease_end"] = now + 5 * 86400
        R.check([e_addr], active, now, ovr=fake_ovr, busy=())
        self.assertTrue(R.state()["loss"]["h_legacy_addr"]["fatal"])
        started_workers.clear()
        init_op("renew", ["fsrv_addr"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka):
            FO.run_renew(
                fcfg, cli, ["fsrv_addr"], password=lambda u: "pw",
                pace=0, poll=0, wait_s=5, ssh_poll=0, ssh_wait_s=5,
                probe_mine=lambda hid, **kw: ("idle", ""),
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
                t=now + 60,
            )
        self.assertIsNone(FO.op().get("error"), FO.op())
        self.assertEqual(started_workers, ["h_legacy_addr"])
        self.assertEqual(ka_calls, [])
        res_addr = R.state()["res"].get("h_legacy_addr")
        self.assertIsNotNone(res_addr)
        self.assertEqual(res_addr["state"], "held")

    def _chain_promoted_ka_recover(self, fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls):
        # 3. 升格主机续租停在最后一步后点「继续」（run_ka）与异常停机自动拉起（run_recover）均走 mine_up 而非 keepalive
        started_workers.clear()
        init_op("ka", ["fsrv_old"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka):
            FO.run_ka(
                fcfg, cli, ["fsrv_old"], ssh_poll=0, ssh_wait_s=5,
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
            )
        self.assertIsNone(FO.op().get("error"), FO.op())
        self.assertEqual(started_workers, ["fsrv_old"])
        self.assertEqual(ka_calls, [])

        # 模拟步骤 1 续出的作业在平台异常停机，保留旧编号，再用已存克隆拉起。
        jid = FO.boot()["fsrv_new"]["job_id"]
        next(j for j in self.plat.jobs if j["id"] == jid)["runningCount"] = 0
        started_workers.clear()
        init_op("recover", ["fsrv_new"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka):
            FO.run_recover(
                fcfg, cli, ["fsrv_new"], password=lambda u: "pw",
                pace=0, poll=0, wait_s=5, ssh_poll=0, ssh_wait_s=5,
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
                t=now + 120,
                down_since=int(now + 100),
            )
        self.assertIsNone(FO.op().get("error"), FO.op())
        self.assertEqual(started_workers, ["fsrv_new"])
        self.assertEqual(ka_calls, [])

    def _chain_plain_and_borrowed(self, fcfg, cli, now, init_op, fake_ka, fake_start_worker, fake_ovr, started_workers, ka_calls):
        # 4. 红线回归：未入池、未借用的普通组内他人机 fsrv_plain 续租走 keepalive，绝不调 R.begin / start_worker
        started_workers.clear()
        ka_calls.clear()
        init_op("renew", ["fsrv_plain"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka), \
             mock.patch.object(R, "begin", wraps=R.begin) as m_begin:
            FO.run_renew(
                fcfg, cli, ["fsrv_plain"], password=lambda u: "pw",
                pace=0, poll=0, wait_s=5, ssh_poll=0, ssh_wait_s=5,
                probe=lambda sid: ("idle", ""),
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
                t=now + 180,
            )
        self.assertIsNone(FO.op().get("error"), FO.op())
        self.assertEqual(ka_calls, ["fsrv_plain"])
        self.assertEqual(started_workers, [])
        self.assertEqual(m_begin.call_count, 0)

        # 5. 借用中组内机 fsrv_br 续租仍走 mine_up，不调 R.begin（保持借用原逻辑）
        started_workers.clear()
        ka_calls.clear()
        init_op("renew", ["fsrv_br"])
        with mock.patch.object(FO, "keepalive", side_effect=fake_ka), \
             mock.patch.object(R, "begin", wraps=R.begin) as m_begin:
            FO.run_renew(
                fcfg, cli, ["fsrv_br"], password=lambda u: "pw",
                pace=0, poll=0, wait_s=5, ssh_poll=0, ssh_wait_s=5,
                probe_mine=lambda hid, **kw: ("idle", ""),
                ssh_fn=lambda s, cmd, timeout=60: (0, ""),
                forget_fn=lambda s: None,
                start_worker=fake_start_worker,
                ovr=fake_ovr,
                t=now + 240,
            )
        self.assertIsNone(FO.op().get("error"), FO.op())
        self.assertEqual(started_workers, ["fsrv_br"])
        self.assertEqual(ka_calls, [])
        self.assertEqual(m_begin.call_count, 0)

    def test_pre_review_regression_probes(self):
        """对抗预审回归：覆盖 health(fleet_ids) 平台探测、默认 lease_days=7 自动预备、host_platform(fleet_ids)、
        renew.check 异 ID busy 拦截、public_fixed 去重、holder_notify_accounts、quota_usage/_pool_running_gpus、_old_job 与 _guard_track。"""
        self._write_base_hosts()
        # 为 CC 绑定普通用户 carol，测试已入池异 ID 升格机 fsrv_addr（h_legacy_addr）绝不误推给普通持有人
        with mock.patch.object(U, "_check_bind"):
            U.add("carol", "user", "boss", person="CC")
        self._promote_new_into_pool()

        raw = CF._read_toml(self.hosts_path)
        raw_by_id = {h["id"]: h for h in raw["hosts"]}
        fcfg = F.conf()
        fids = {str(s["id"]) for s in fcfg["servers"]}
        srvs = {s["id"]: s for s in fcfg["servers"]}
        active = {h["id"]: h for h in CF.active_hosts()}
        now = time.time()

        # 1c. host_platform 传入非空 fleet_ids 时仍能经 (ssh, port) 识别异 ID 旧升格机为 scm
        self.assertEqual(CF.host_platform(raw_by_id["h_legacy_addr"], fleet_ids=fids), "scm")
        # 显式传空集 fleet_ids=set() 时不误判普通外租机
        self.assertEqual(CF.host_platform(raw_by_id["rent_ext"], fleet_ids=set()), "other")

        # 1a. O.health(..., fleet_ids=fids) 生产主路径对掉线升格机正确回退探测 [fleet].platform
        e_down = O._host_entry(active["fsrv_new"], None, "ssh timeout", False, None, self.d, now)
        probed_urls: list[str] = []
        # 连续失败满 DOWN_S 触发掉线与 platform probe
        O.health([e_down], active, now - 600, probe=lambda u: probed_urls.append(u) or True, fleet_ids=fids)
        O.health([e_down], active, now, probe=lambda u: probed_urls.append(u) or True, fleet_ids=fids)
        self.assertEqual(probed_urls, [self.plat.url])

        # 2. renew.check() 传入 busy={"fsrv_addr"} 时正确拦截异 ID 升格机 h_legacy_addr，不误发 deadline
        e_addr = O._host_entry(active["h_legacy_addr"], {
            "status": self._worker_status(t=now, started=now - 9 * 86400),
            "clock": int(now),
        }, None, False, None, self.d, now)
        e_addr["lease_end"] = now + 8 * 3600
        drains: list[str] = []
        R.check(
            [e_addr], active, now,
            reserve_fn=lambda hid, end, auto=False: drains.append(hid) or R.reserve(hid, end, auto=auto, ovr=lambda *a, **k: 0),
            ovr=lambda *a, **k: 0,
            busy={"fsrv_addr"},
        )
        self.assertEqual(drains, [])
        self.assertIsNone(e_addr.get("renew"))

        # 3. fleetboot.public_fixed() 严格排除异 ID 升格机 h_legacy_addr，防止使用记录双份重复写入
        pf_ids = [x["id"] for x in FB.public_fixed(fcfg, [])]
        self.assertNotIn("h_legacy_addr", pf_ids)
        self.assertNotIn("fsrv_new", pf_ids)
        self.assertNotIn("fsrv_old", pf_ids)

        # 4a. holder_notify_accounts 对已入池的异 ID 升格机 fsrv_addr 返回 []（不打扰普通持有人 carol）
        self.assertEqual(F.holder_notify_accounts(srvs["fsrv_addr"]), [])

        # 4b. quota_usage 与 _pool_running_gpus 对异 ID 升格机 h_legacy_addr 的 4 卡实时 worker 快照均准确记 4 卡
        gpus4 = [{"i": k, "name": "A100", "total": 80000, "used": 2000, "util": 0, "uuid": f"GPU-{k}"} for k in range(4)]
        st4 = self._worker_status(t=now, started=now - 3600)
        st4["info"]["gpus"] = gpus4
        e_addr_4g = {
            "id": "h_legacy_addr", "label": "旧升格同地址", "worker_up": True, "age": 5.0,
            "lan_off": False, "error": None, "health": {"state": "ok", "fails": 0, "since": None, "why": None},
            "status": st4,
        }
        q_res = FB.quota_usage(fcfg, hosts=[e_addr_4g], sts={}, boots={})
        self.assertEqual(q_res["by_id"]["fsrv_addr"], 4)
        with mock.patch.object(FO, "snapshot", return_value={"hosts": [e_addr_4g]}):
            tot, by_jid = FO._pool_running_gpus(
                [{"id": "j_addr", "taskName": "CC", "poolName": PUB, "runningCount": 1}],
                fcfg, priv=False,
            )
        self.assertEqual(by_jid["j_addr"], 4)
        self.assertEqual(tot, 4)

        # 4c. _old_job 对升格机 fsrv_new 调用 probe_mine(hid) 而非 probe(sid)
        called_probe: list[tuple[str, str]] = []
        cli = P.Client(self.plat.url)
        cli.login("u", "pw", cli.captcha())
        FO._old_job(
            FO._Run(0), cli, "renew", srvs["fsrv_new"], ack=[],
            probe=lambda sid: called_probe.append(("probe", sid)) or ("idle", ""),
            probe_mine=lambda hid, **kw: called_probe.append(("probe_mine", hid)) or ("idle", ""),
        )
        self.assertEqual(called_probe, [("probe_mine", "fsrv_new")])

        # 4d. _guard_track 对升格机清理残留 guard_gap 与 guard_zero
        gst = {"guard_gap": {"container": 123}, "guard_zero": {"identity": ["x"], "container": 123, "since": now - 900}}
        F._guard_track(srvs["fsrv_new"], gst, fcfg, now, {"state": "idle", "started": 123, "manual_guard": {"identity": ["x"], "target": ["x"], "at": 0}}, now - 600)
        self.assertNotIn("guard_gap", gst)
        self.assertNotIn("guard_zero", gst)

        # 1b. [fleet] 与模板均未显式写 lease_days（走默认 7 天）时，新升格机仍能算出 lease_end 并触发自动预备
        with tempfile.TemporaryDirectory() as td2:
            hf2 = Path(td2) / "hosts.toml"
            hf2.write_text(
                f'[fleet]\nplatform = "{self.plat.url}"\nplatform_user = "u"\nprivate_pools = ["{PRIV}"]\n'
                f'[[fleet.servers]]\nid = "fsrv_def7"\nholder = "GG"\njob = "GG"\n'
                f'ssh = "root@198.51.100.27"\nport = 15007\npool = "{PRIV}"\n'
                f'worker_home = "/data/lab/labmon"\nka_bin = "/data/lab/ka/bin"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(td2) / "st"), "LABMON_HOSTS": str(hf2), "LABMON_LAN": "on"}):
                with mock.patch.object(LS, "primary", return_value=True):
                    PO.promote_fleet_server("fsrv_def7", confirmed=True, by="boss", snap={"hosts": [], "regs": []})
                raw2 = CF._read_toml(hf2)
                self.assertEqual(raw2["hosts"][0].get("lease_days"), F.DEFAULT_LEASE_DAYS)
                act2 = {h["id"]: h for h in CF.active_hosts()}
                e7 = O._host_entry(act2["fsrv_def7"], {
                    "status": self._worker_status(t=now, started=now - 6.5 * 86400),
                    "clock": int(now),
                }, None, False, None, Path(td2), now)
                O.health([e7], act2, now, fleet_ids={"fsrv_def7"})
                self.assertIsNotNone(e7.get("lease_end"))
                res7: list[str] = []
                R.check(
                    [e7], act2, now,
                    reserve_fn=lambda hid, end, auto=False: res7.append(hid) or R.reserve(hid, end, auto=auto, ovr=lambda *a, **k: 0),
                    ovr=lambda *a, **k: 0,
                    busy=(),
                )
                self.assertEqual(res7, ["fsrv_def7"])
                self.assertIsNotNone(e7.get("auto_res"))

    def test_unified_host_fleet_matching_equivalence(self):
        """#907 P1 唯一实现回归：底层关联函数 host_for_fleet_server 在 include_returned=True/False 下
        与 member_manage_state / fleet_server_for_host / promoted_fleet_host 严格等价，且旧重复实现 _fleet_conflict_hosts 已删。"""
        self.assertFalse(hasattr(CF, "_fleet_conflict_hosts"))
        s_same_act = {"id": "s_act", "holder": "甲", "ssh": "root@198.51.100.41", "port": 15041, "pool": PRIV}
        s_same_ret = {"id": "s_ret", "holder": "乙", "ssh": "root@198.51.100.42", "port": 15042, "pool": PRIV}
        s_addr_act = {"id": "s_addr", "holder": "丙", "ssh": "root@198.51.100.43", "port": 15043, "pool": PRIV}
        s_addr_ret = {"id": "s_addr_ret", "holder": "丁", "ssh": "root@198.51.100.44", "port": 15044, "pool": PRIV}
        s_ptr = {"id": "s_ptr", "holder": "戊", "ssh": "root@198.51.100.45", "port": 15045, "pool": PRIV}
        s_none = {"id": "s_none", "holder": "己", "ssh": "root@198.51.100.46", "port": 15046, "pool": PRIV}
        s_mine = {"id": "s_act", "holder": "甲", "ssh": "root@198.51.100.41", "port": 15041, "pool": PRIV, "mine": True}
        srvs = [s_same_act, s_same_ret, s_addr_act, s_addr_ret, s_ptr, s_none]

        h_same_act = {"id": "s_act", "ssh": "root@198.51.100.41", "port": 15041}
        h_same_ret = {"id": "s_ret", "ssh": "root@198.51.100.42", "port": 15042, "returned": "2026-01-01 00:00"}
        h_addr_act = {"id": "h_renamed_43", "ssh": "ROOT@198.51.100.43", "port": 15043}
        h_addr_ret = {"id": "h_old_44", "ssh": "root@198.51.100.44", "port": 15044, "returned": "2026-01-01 00:00"}
        h_ptr = {"id": "h_ptr_45", "ssh": "root@198.51.100.99", "port": 15099, "fleet_server": "s_ptr"}
        h_ephem = {"id": "s_none", "ssh": "root@198.51.100.46", "port": 15046, "ephemeral": True}
        h_ma = {"id": "s_none", "ssh": "root@198.51.100.46", "port": 15046, "member_auto": True}
        h_guest = {"id": "s_none", "ssh": "root@198.51.100.46", "port": 15046, "borrow": {"holder": "己"}}
        raw_hosts = [h_same_act, h_same_ret, h_addr_act, h_addr_ret, h_ptr, h_ephem, h_ma, h_guest]
        links = {"u1": ("甲", None), "u2": ("乙", None), "u3": ("丙", None), "u4": ("丁", None), "u5": ("戊", None), "u6": ("己", None)}

        # 同 id 在用：include_returned=True/False 均命中，hosted=True，promoted 命中，反查命中
        self.assertIs(CF.host_for_fleet_server(s_same_act, raw_hosts, include_returned=True), h_same_act)
        self.assertIs(CF.host_for_fleet_server(s_same_act, raw_hosts, include_returned=False), h_same_act)
        self.assertIs(CF.promoted_fleet_host(s_same_act, raw_hosts), h_same_act)
        self.assertTrue(CF.member_manage_state(s_same_act, raw_hosts, links=links)["hosted"])
        self.assertIs(CF.fleet_server_for_host(h_same_act, srvs), s_same_act)

        # 同 id 已归还：include_returned=True 与 member_manage_state.hosted=True 保留 id 占位，但 promoted / include_returned=False 返回 None
        self.assertIs(CF.host_for_fleet_server(s_same_ret, raw_hosts, include_returned=True), h_same_ret)
        self.assertIsNone(CF.host_for_fleet_server(s_same_ret, raw_hosts, include_returned=False))
        self.assertIsNone(CF.promoted_fleet_host(s_same_ret, raw_hosts))
        self.assertTrue(CF.member_manage_state(s_same_ret, raw_hosts, links=links)["hosted"])
        self.assertIs(CF.fleet_server_for_host(h_same_ret, srvs), s_same_ret)
        self.assertIsNone(CF.fleet_server_for_host(h_same_ret, srvs, include_returned=False))

        # 异名同 (ssh, port) 在用：include_returned=True/False 均命中，hosted=True，promoted 命中，反查命中
        self.assertIs(CF.host_for_fleet_server(s_addr_act, raw_hosts, include_returned=True), h_addr_act)
        self.assertIs(CF.host_for_fleet_server(s_addr_act, raw_hosts, include_returned=False), h_addr_act)
        self.assertIs(CF.promoted_fleet_host(s_addr_act, raw_hosts), h_addr_act)
        self.assertTrue(CF.member_manage_state(s_addr_act, raw_hosts, links=links)["hosted"])
        self.assertIs(CF.fleet_server_for_host(h_addr_act, srvs), s_addr_act)

        # 异名同 (ssh, port) 已归还：不占位、不冲突（与原 _fleet_conflict_hosts 等价），新机复用同地址可正常接入
        self.assertIsNone(CF.host_for_fleet_server(s_addr_ret, raw_hosts, include_returned=True))
        self.assertIsNone(CF.host_for_fleet_server(s_addr_ret, raw_hosts, include_returned=False))
        self.assertIsNone(CF.promoted_fleet_host(s_addr_ret, raw_hosts))
        self.assertFalse(CF.member_manage_state(s_addr_ret, raw_hosts, links=links)["hosted"])
        self.assertIsNone(CF.fleet_server_for_host(h_addr_ret, srvs))

        # 显式 fleet_server 指向：优先于地址匹配
        self.assertIs(CF.host_for_fleet_server(s_ptr, raw_hosts, include_returned=False), h_ptr)
        self.assertIs(CF.fleet_server_for_host(h_ptr, srvs), s_ptr)

        # 虚拟/借用条目与 mine=True 槽位绝不误匹配
        self.assertIsNone(CF.host_for_fleet_server(s_none, raw_hosts, include_returned=True))
        self.assertIsNone(CF.host_for_fleet_server(s_mine, raw_hosts, include_returned=True))
        self.assertFalse(CF.member_manage_state(s_none, raw_hosts, links=links)["hosted"])
        for vh in (h_ephem, h_ma, h_guest):
            self.assertIsNone(CF.fleet_server_for_host(vh, srvs))

    def test_legacy_renamed_host_with_explicit_platform_preserves_fleet_id(self):
        """#907 P2 回归：历史异名升格主机即使已显式配置 platform 地址，_host_entry() 仍稳定在 platform 中保留 fleet_id。"""
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                f'[[hosts]]\nid = "mine_only"\nlabel = "纯自用"\nssh = "root@198.51.100.10"\nport = 15100\n'
                f'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
                f'shared = ["/data/lab"]\nplatform = "{self.plat.url}"\nplatform_job = "JOB_SELF"\nplatform_pool = "{PRIV}"\n'
                f'[[hosts]]\nid = "h_explicit_plat"\nlabel = "显式平台异名机"\nssh = "root@198.51.100.51"\nport = 15051\n'
                f'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
                f'shared = ["/data/lab"]\nplatform = "{self.plat.url}"\n'
                f'[[hosts]]\nid = "h_explicit_job"\nlabel = "显式平台带作业异名机"\nssh = "root@198.51.100.52"\nport = 15052\n'
                f'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
                f'shared = ["/data/lab"]\nplatform = "{self.plat.url}"\nplatform_job = "JOB_CUSTOM"\n'
                f'[fleet]\nplatform = "{self.plat.url}"\nplatform_user = "u"\nprivate_pools = ["{PRIV}"]\nlease_days = 10\n'
                f'[[fleet.servers]]\nid = "fsrv_exp_51"\nholder = "甲"\njob = "JOB_51"\n'
                f'ssh = "root@198.51.100.51"\nport = 15051\npool = "{PRIV}"\n'
                f'[[fleet.servers]]\nid = "fsrv_exp_52"\nholder = "乙"\njob = "JOB_52"\n'
                f'ssh = "root@198.51.100.52"\nport = 15052\npool = "{PRIV}"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(td) / "st"), "LABMON_HOSTS": str(hf), "LABMON_LAN": "on"}):
                active = {h["id"]: h for h in CF.active_hosts()}
                self.assertEqual(active["h_explicit_plat"].get("fleet_server"), "fsrv_exp_51")
                self.assertEqual(active["h_explicit_job"].get("fleet_server"), "fsrv_exp_52")
                now = 1_800_000_000.0
                e51 = O._host_entry(active["h_explicit_plat"], {"status": self._worker_status(t=now, started=now - 3600), "clock": int(now)}, None, False, None, Path(td), now)
                e52 = O._host_entry(active["h_explicit_job"], {"status": self._worker_status(t=now, started=now - 3600), "clock": int(now)}, None, False, None, Path(td), now)
                e_self = O._host_entry(active["mine_only"], {"status": self._worker_status(t=now, started=now - 3600), "clock": int(now)}, None, False, None, Path(td), now)
                self.assertEqual(e51["platform"], {"job": "JOB_51", "fleet_id": "fsrv_exp_51"})
                self.assertEqual(e52["platform"], {"job": "JOB_CUSTOM", "fleet_id": "fsrv_exp_52"})
                self.assertEqual(e_self["platform"], {"job": "JOB_SELF"})


if __name__ == "__main__":
    unittest.main()
