"""平台已停机服务器一键「移除登记」、状态/配额区分展示与清理过期拉起提示测试（#1102）。"""
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from labmon import borrow as B  # noqa: E402
from labmon import config as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetboot as FB  # noqa: E402
from labmon import fleetgrab as FG  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import fleetview as FV  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.state import load_json, save_json  # noqa: E402
from tests.fixtures import add_account, board, isolated, make_token, post_req  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402

NOW = 1_795_000_000.0

HOSTS_TOML = """
[fleet]
platform = "https://scm.example"
platform_user = "lab"
private_pools = ["pool-priv"]
private_max = 4
public_max = 2
port_range = [15151, 15199]

[[hosts]]
id = "srv-mine"
label = "自用主机"
ssh = "root@192.0.2.1"
port = 15151
worker_home = "/data/worker"
platform_job = "ME"
platform_pool = "pool-priv"

[[fleet.servers]]
id = "srv-run"
holder = "ALICE"
job = "ALICE"
ssh = "root@192.0.2.2"
port = 15152
pool = "pool-pub"

[[fleet.servers]]
id = "srv-stop1"
holder = "BOB"
job = "BOB"
ssh = "root@192.0.2.2"
port = 15153
pool = "pool-pub"

[[fleet.servers]]
id = "srv-stop2"
holder = "CAROL"
job = "CAROL"
ssh = "root@192.0.2.2"
port = 15154
pool = "pool-pub"
"""


def _write_hosts(root: Path, text: str = HOSTS_TOML) -> Path:
    hf = root / "hosts.toml"
    hf.write_text(text.strip() + "\n", encoding="utf-8")
    return hf


def _seed_stopped(sid: str = "srv-stop1", holder: str = "BOB", jid: str = "jid-stop1", *,
                  down: str | None = "连不上：Connection refused", since: float = NOW - 3600,
                  plat_t: float = NOW - 600, identity_ok: bool | None = True,
                  with_ev: bool = True, boot_jid: str | None = None, boot_t: float = NOW - 7200) -> None:
    sts = F._load_state()
    sts[sid] = ({"fails": 4, "down": down, "since": since, "last": since}
                if down else {"fails": 0, "down": None, "last": NOW - 30, "sample": {"state": "idle", "gpus": [{"i": 0}]}})
    F._save_state(sts)
    boots = FO.boot()
    boots[sid] = {"holder": holder, "job": holder, "pool": "pool-pub", "ports": {"22": "15153"},
                  "gpu": 1, "job_id": jid if boot_jid is None else boot_jid, "t": round(boot_t),
                  "clone": {"taskName": holder, "poolName": "pool-pub",
                            "cloneTaskRoleVOList": [{"gpuTotal": 1, "specificationId": "s1",
                                                     "cloneTaskHostPortDTOList": [{"hostPort": 15153, "containerPort": 22}]}]}}
    save_json(F.state_file("boot.json"), boots)
    plat = FO.platform_state() or {"running": [], "stopped": [], "stopped_evidence": {}, "issues": []}
    plat["t"] = round(plat_t)
    if sid not in plat.setdefault("stopped", []):
        plat["stopped"].append(sid)
    if with_ev:
        ev = {"source": "roles", "confirmed_at": round(plat_t), "job_id": jid}
        if identity_ok is not None:
            ev["identity_ok"] = identity_ok
        plat.setdefault("stopped_evidence", {})[sid] = ev
    issue = f"{holder}（{sid}）：平台上没有运行中的 {holder}（pool-pub）"
    if issue not in plat.setdefault("issues", []):
        plat["issues"].append(issue)
    save_json(F.state_file("platform.json"), plat)


class RemoveStoppedBackendTest(SmallTest):
    def setUp(self):
        self.root = isolated(self, lan="on")
        _write_hosts(self.root)

    def test_remove_stopped_happy_path_preserves_boot_and_clears_alerts(self):
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        _seed_stopped("srv-stop2", "CAROL", "jid-stop2")
        save_json(F.state_file("auto_recover.json"), {
            "skip": {"srv-stop1": {"by": "admin", "t": round(NOW)}},
            "tried": {"srv-stop1": {"ok": False, "submit_sent": False, "err": "截断"}},
            "retry": {"srv-stop1": {"kind": "pool_full", "pool_attempts": 1}},
        })
        save_json(F.state_file("auto_renew.json"), {"skip": {"srv-stop1": {"lease_end": round(NOW)}}})
        (F.state_dir() / "hours").mkdir(parents=True, exist_ok=True)
        (F.state_dir() / "series").mkdir(parents=True, exist_ok=True)
        h_file = F.state_dir() / "hours" / "srv-stop1.jsonl"
        s_file = F.state_dir() / "series" / "srv-stop1.jsonl"
        h_file.write_text('{"h":1,"n":1,"c":{"idle":1},"sh":1,"holder":"BOB"}\n', encoding="utf-8")
        s_file.write_text('{"t":1,"st":"idle"}\n', encoding="utf-8")
        with mock.patch.object(P, "Client", side_effect=AssertionError("不得请求 SCM 平台")):
            out = FO.remove_stopped_server("srv-stop1", account="boss", t=NOW)
        self.assertNotIn("srv-stop1", [s["id"] for s in (F.conf() or {})["servers"]])
        self.assertIn("srv-stop2", [s["id"] for s in (F.conf() or {})["servers"]])
        b = FO.boot()["srv-stop1"]
        self.assertEqual(b["dropped"]["reason"], "platform_stopped")
        self.assertNotIn("pending", b["dropped"])
        self.assertIn("clone", b)
        plat = out["platform"]
        self.assertNotIn("srv-stop1", plat["stopped"])
        self.assertNotIn("srv-stop1", plat.get("stopped_evidence") or {})
        self.assertFalse(any("（srv-stop1）：" in m for m in plat["issues"]))
        self.assertIn("srv-stop2", plat["stopped"])
        self.assertNotIn("srv-stop1", FO.auto_recover_state()["skip"])
        self.assertNotIn("srv-stop1", FO.auto_renew_state()["skip"])
        self.assertTrue(h_file.exists() and s_file.exists())
        evs = RC.records(host="srv-stop1", limit=5)
        self.assertTrue(any(e["kind"] == "fleet_off" and "移除登记" in e["msg"] for e in evs))

    def test_remove_stopped_rejects_online_borrowed_mine_hosted_pooled_and_guards(self):
        _seed_stopped("srv-run", "ALICE", "jid-run", down=None)
        with self.assertRaisesRegex(P.PlatformError, "在线"):
            FO.remove_stopped_server("srv-run", t=NOW)
        with self.assertRaisesRegex(P.PlatformError, "自用主机"):
            FO.remove_stopped_server("srv-mine", t=NOW)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        with mock.patch.object(LS, "primary", return_value=False):
            with self.assertRaises(C.ConfigError):
                FO.remove_stopped_server("srv-stop1", t=NOW)
        with mock.patch.object(FO, "op", return_value={"active": True}):
            with self.assertRaisesRegex(P.PlatformError, "正在做平台操作"):
                FO.remove_stopped_server("srv-stop1", t=NOW)
        FO._mark_host_fault("srv-stop1", NOW - 300, NOW)
        with self.assertRaisesRegex(P.PlatformError, "故障待修"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        FO.clear_host_fault("srv-stop1")
        with mock.patch.object(B, "is_returning", return_value=True):
            with self.assertRaisesRegex(P.PlatformError, "借用或归还中"):
                FO.remove_stopped_server("srv-stop1", t=NOW)
        _write_hosts(self.root, HOSTS_TOML + '\nborrow_since = "2026-11-05 10:00:00"\n')
        with self.assertRaisesRegex(P.PlatformError, "借用或归还中"):
            FO.remove_stopped_server("srv-stop2", t=NOW)

    def test_remove_stopped_rejects_hosted_and_pooled_servers(self):
        hosted_toml = HOSTS_TOML + """
[[hosts]]
id = "srv-stop1"
label = "升格常驻"
ssh = "root@192.0.2.2"
port = 15153
worker_home = "/data/worker"

[pools.p1]
label = "池 1"
hosts = ["srv-stop2"]
"""
        _write_hosts(self.root, hosted_toml)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        _seed_stopped("srv-stop2", "CAROL", "jid-stop2")
        with self.assertRaisesRegex(P.PlatformError, "常驻主机"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        with self.assertRaisesRegex(P.PlatformError, "算力池"):
            FO.remove_stopped_server("srv-stop2", t=NOW)

    def test_remove_stopped_rejects_missing_invalid_or_stale_evidence(self):
        _seed_stopped("srv-stop1", "BOB", "jid-stop1", with_ev=False)
        with self.assertRaisesRegex(P.PlatformError, "与平台核对"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1", identity_ok=False)
        with self.assertRaisesRegex(P.PlatformError, "与平台核对"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1", boot_jid="jid-new-999")
        with self.assertRaisesRegex(P.PlatformError, "与平台核对"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        _seed_stopped("srv-stop1", "BOB", None, boot_jid="jid-newer", boot_t=NOW - 100, plat_t=NOW - 600)
        with self.assertRaisesRegex(P.PlatformError, "与平台核对"):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1", since=NOW - 100, plat_t=NOW - 600)
        with self.assertRaisesRegex(P.PlatformError, "与平台核对"):
            FO.remove_stopped_server("srv-stop1", t=NOW)

    def test_fleetview_quota_usage_preview_and_users_view_integration(self):
        _seed_stopped("srv-run", "ALICE", "jid-run", down=None)
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        _seed_stopped("srv-stop2", "CAROL", "jid-stop2")
        cfg = F.conf()
        fv = FV.view(hosts=[], t=NOW, cfg=cfg)
        by_id = {x["id"]: x for x in fv["servers"]}
        self.assertFalse(by_id["srv-run"].get("platform_stopped"))
        self.assertFalse(by_id["srv-run"].get("can_remove"))
        for sid in ("srv-stop1", "srv-stop2"):
            self.assertTrue(by_id[sid]["platform_stopped"])
            self.assertTrue(by_id[sid]["can_remove"])
        self.assertEqual(fv["quota"]["public"], 1)
        self.assertEqual(fv["quota"]["public_servers"], 1)
        self.assertEqual(fv["quota"]["public_stopped"], 2)
        q_direct = FB.quota_usage(cfg, hosts=[])
        self.assertEqual((q_direct["public"], q_direct["public_servers"], q_direct["public_stopped"]), (1, 1, 2))
        self.assertEqual(q_direct["by_id"]["srv-stop1"], 0)
        with mock.patch.object(FB, "tcp_cached", return_value=False):
            pv = FB.preview(cfg, "open", pool="pool-pub", person="NEWUSER")
        q_item = next(i for i in pv["items"] if i["item"] == "配额")
        self.assertTrue(q_item["ok"], q_item)
        self.assertIn("2 卡", q_item["note"])
        # 普通持有人视角保留 platform_stopped，剥离管理员专属 can_remove
        add_account("boss", "admin", "test", person="ME")
        add_account("bob", "user", "test", person="BOB")
        who = U.Ident("bob", "user", frozenset({"read", "project"}), "session", False)
        snap = {"generated": NOW, "hosts": [], "projects": [], "fleet": fv}
        u_view = U.view(who, snap)
        bob_srv = u_view["fleet"]["servers"][0]
        self.assertTrue(bob_srv["platform_stopped"])
        self.assertNotIn("can_remove", bob_srv)

    def test_set_skip_recover_clears_pre_submit_errors_keeps_hard_trip(self):
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        _seed_stopped("srv-stop2", "CAROL", "jid-stop2")
        save_json(F.state_file("auto_recover.json"), {
            "skip": {},
            "tried": {
                "srv-stop1": {"since": round(NOW - 3600), "ok": False, "submit_sent": False, "err": "平台作业列表截断"},
                "srv-stop2": {"since": round(NOW - 3600), "ok": False, "submit_sent": True, "phase": "uncertain", "err": "轮询超时"},
            },
            "retry": {"srv-stop1": {"kind": "pool_full", "pool_attempts": 2}, "srv-stop2": {"kind": "transient", "attempts": 1}},
            "cooldown": {"srv-stop1": {"until": round(NOW + 300), "reason": "冷却"}, "srv-stop2": {"until": round(NOW + 300), "reason": "冷却"}},
            "wake": {"srv-stop1": round(NOW)},
            "checked": {"srv-stop1": round(NOW)},
        })
        FO.set_skip_recover("srv-stop1", True, account="boss", t=NOW)
        ar = FO.auto_recover_state()
        self.assertIn("srv-stop1", ar["skip"])
        self.assertNotIn("srv-stop1", ar["tried"])
        self.assertNotIn("srv-stop1", ar["retry"])
        self.assertNotIn("srv-stop1", ar["cooldown"])
        self.assertNotIn("srv-stop1", ar["wake"])
        self.assertNotIn("srv-stop1", ar["checked"])
        FO.set_skip_recover("srv-stop2", True, account="boss", t=NOW)
        ar2 = FO.auto_recover_state()
        self.assertIn("srv-stop2", ar2["skip"])
        self.assertTrue(ar2["tried"]["srv-stop2"]["submit_sent"])
        self.assertNotIn("srv-stop2", ar2["retry"])
        self.assertNotIn("srv-stop2", ar2["cooldown"])

    def test_remove_stopped_mutex_platform_slot_op_json_and_active_grab(self):
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        with mock.patch.object(C, "remove_fleet_server", wraps=C.remove_fleet_server) as rm_spy:
            # 1) _platform_slot 被占用时立即拒绝且不删登记
            with FO._platform_slot() as claimed:
                self.assertTrue(claimed)
                with self.assertRaises(FO.TransientBusyError):
                    FO.remove_stopped_server("srv-stop1", t=NOW)
            # 2) op.json 存在活跃操作时在锁内拦截且不删登记
            save_json(F.state_file("op.json"), {"active": True, "kind": "recover", "pid": 999999, "ids": ["srv-stop1"]})
            with mock.patch.object(FO, "_live", return_value=True):
                with self.assertRaisesRegex(P.PlatformError, "正在做平台操作"):
                    FO.remove_stopped_server("srv-stop1", t=NOW)
            save_json(F.state_file("op.json"), {})
            # 3) 存在活跃或待善后自动抢卡任务时，fleetview 与 remove_stopped_server 均拦截
            save_json(F.state_file(FG.STATE_FILE), {"tasks": [{"id": "g-1", "sid": "srv-stop1", "status": "running"}]})
            fv = FV.view(hosts=[], t=NOW, cfg=F.conf())
            by_id = {x["id"]: x for x in fv["servers"]}
            self.assertFalse(by_id["srv-stop1"].get("can_remove"))
            with self.assertRaisesRegex(P.PlatformError, "自动抢卡任务"):
                FO.remove_stopped_server("srv-stop1", t=NOW)
            rm_spy.assert_not_called()
        # 4) 执行移除期间 op.json 原子占位，结束后完整恢复原 op.json 回执
        save_json(F.state_file(FG.STATE_FILE), {"tasks": []})
        prev_receipt = {"kind": "sync", "active": False, "what": "核对完成"}
        save_json(F.state_file("op.json"), prev_receipt)
        seen_active = []
        orig_rm = C.remove_fleet_server
        def _spy_rm(sid):
            seen_active.append(load_json(F.state_file("op.json"), {}).get("active"))
            return orig_rm(sid)
        with mock.patch.object(C, "remove_fleet_server", side_effect=_spy_rm):
            FO.remove_stopped_server("srv-stop1", t=NOW)
        self.assertEqual(seen_active, [True])
        self.assertEqual(load_json(F.state_file("op.json"), {}), prev_receipt)

    def test_view_marks_legacy_tried_without_submit_sent_as_hard_tripped(self):
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        _seed_stopped("srv-stop2", "CAROL", "jid-stop2")
        save_json(F.state_file("auto_recover.json"), {
            "skip": {},
            "tried": {
                "srv-stop1": {"since": round(NOW - 3600), "ok": False, "err": "旧格式故障"},
                "srv-stop2": {"since": round(NOW - 3600), "ok": False, "submit_sent": False, "err": "列表截断"},
            },
        })
        v0 = FO.view(F.conf(), t=NOW)
        self.assertIs(v0["auto_recover"]["tried"]["srv-stop1"]["hard_tripped"], True)
        self.assertIs(v0["auto_recover"]["tried"]["srv-stop2"]["hard_tripped"], False)
        v1 = FO.set_skip_recover("srv-stop1", True, account="boss", t=NOW)
        self.assertIn("srv-stop1", v1["auto_recover"]["tried"])
        self.assertIs(v1["auto_recover"]["tried"]["srv-stop1"]["hard_tripped"], True)


class RemoveStoppedHttpRouteTest(MediumTest):
    def setUp(self):
        self.root = isolated(self, lan="on")
        _write_hosts(self.root)

    def _call(self, url: str, body: dict, token: str) -> tuple[int, str]:
        req = post_req(url, json.dumps(body).encode("utf-8"))
        req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_post_fleet_op_remove_route_auth_and_execution(self):
        r = SV.route_of("POST", "/fleet/op/remove")
        self.assertIsNotNone(r)
        self.assertTrue(r.admin and r.ops and r.scope == "admin")
        _seed_stopped("srv-stop1", "BOB", "jid-stop1")
        srv = board(self, scopes=("admin",))
        url = f"http://127.0.0.1:{srv.server_address[1]}/fleet/op/remove"
        a_tok = make_token("boss", "admin", ("admin",))
        u_tok = make_token("alice", "user", ("read", "project"))
        # 普通用户 403
        st_u, _ = self._call(url, {"id": "srv-stop1"}, u_tok)
        self.assertEqual(st_u, 403)
        # 公网无 public_ops 管理员 403
        with mock.patch.object(SV.Handler, "entry", "public"):
            st_pub, _ = self._call(url, {"id": "srv-stop1"}, a_tok)
            self.assertEqual(st_pub, 403)
        # 内网管理员 200 并成功删登记
        st_ok, body = self._call(url, {"id": "srv-stop1"}, a_tok)
        self.assertEqual(st_ok, 200, body)
        data = json.loads(body)
        self.assertNotIn("srv-stop1", (data.get("platform") or {}).get("stopped") or [])
        self.assertNotIn("srv-stop1", [s["id"] for s in (F.conf() or {})["servers"]])


if __name__ == "__main__":
    unittest.main()
