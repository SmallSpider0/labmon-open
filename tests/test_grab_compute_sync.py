"""Issue #1593：SCM 自用受管机换机退役后自动同步项目可用算力范围并提醒实验会话。"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import isolated  # noqa: E402
from test_fleetgrab import POOL_A, POOL_B, GrabPlat, T0  # noqa: E402
from tests.sizes import MediumTest  # noqa: E402

from labmon import config as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetboot as FB  # noqa: E402
from labmon import fleetgrab as FG  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as WT  # noqa: E402
from labmon.records import records, told  # noqa: E402
from labmon.state import save_json, state_dir, write_atomic  # noqa: E402


_PINNED_NS = 1_700_000_000 * 10**9


def _write_hosts(hf: Path, text: str) -> None:
    write_atomic(hf, text)
    os.utime(hf, ns=(_PINNED_NS, _PINNED_NS))


def _seed_project(pid: str, *, owner: str | None, compute: list[str] | None, archived: bool = False) -> None:
    pdir = PJ.root() / pid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "monitor.toml").write_text(f'id = "{pid}"\ntitle = "{pid}"\n', encoding="utf-8")
    meta: dict = {"since": 100, "owner": owner, "by": "test"}
    if compute is not None:
        meta["compute"] = list(compute)
    save_json(pdir / "meta.json", meta)
    if archived:
        save_json(state_dir() / "projects.json", {"archived": {pid: {"id": pid, "title": pid, "t": 200}}})


class ReplaceComputeHostTest(MediumTest):
    """验证 projects.replace_compute_host 的保序去重、权限边界、归档/租约跳过与通知。"""

    def setUp(self) -> None:
        self.d = isolated(self, lan="on").resolve()
        self.hf = C.hosts_file()
        for p in ("BOSS", "AMY", "BOB"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "test", person="BOSS")
        U.add("amy", "user", "test", person="AMY")
        U.add("bob", "user", "test", person="BOB")
        self.hosts_txt = """
[[hosts]]
id = "old-a"
ssh = "root@198.51.100.22"
port = 15151
platform_holder = "AMY"
platform_job = "AMY"
platform_pool = "pool-pub-b"
users = ["amy", "bob"]

[[hosts]]
id = "new-a"
ssh = "root@198.51.100.23"
port = 15151
platform_holder = "AMY"
platform_job = "AMY-2"
platform_pool = "pool-pub-a"
users = ["amy"]

[[hosts]]
id = "keep-h"
ssh = "root@198.51.100.24"
port = 15152
users = ["amy", "bob"]

[[hosts]]
id = "ret-h"
ssh = "root@198.51.100.26"
port = 15154
returned = "2026-11-01 10:00"
users = ["amy"]

[[hosts]]
id = "pool-m"
ssh = "root@198.51.100.27"
port = 15155
users = ["amy"]

[[hosts]]
id = "priv-new"
ssh = "root@198.51.100.28"
port = 15156
standalone = true
platform_kind = "none"
share = "private"
owner = "amy"
users = ["amy"]

[pools.shared1]
label = "共享池"
hosts = ["pool-m"]
members = ["amy"]
exclusive = true

[fleet]
interval = 60

[[fleet.servers]]
id = "borrow-h"
holder = "BOB"
ssh = "root@198.51.100.25"
port = 15153
borrow_since = "2026-11-01 00:00"
borrow_until = "2099-01-01 00:00"
"""
        _write_hosts(self.hf, self.hosts_txt)

    def test_replace_order_dedup_scope_permissions_and_tell(self) -> None:
        _seed_project("p-order", owner="amy", compute=["keep-h", "old-a", "new-a"])
        _seed_project("p-front", owner="amy", compute=["new-a", "old-a", "keep-h"])
        _seed_project("p-unlim", owner="amy", compute=None)
        _seed_project("p-empty", owner="amy", compute=[])
        _seed_project("p-bob", owner="bob", compute=["old-a", "keep-h"])
        _seed_project("p-arch", owner="amy", compute=["old-a"], archived=True)
        # 无 meta.json 的目录也必须跳过，不凭空创建
        no_meta = PJ.root() / "p-nometa"
        no_meta.mkdir(parents=True, exist_ok=True)
        (no_meta / "monitor.toml").write_text('id = "p-nometa"\ntitle = "p-nometa"\n', encoding="utf-8")

        changed = PJ.replace_compute_host("old-a", "new-a", by="自动抢卡", reason="跨池迁移", t=T0)
        self.assertEqual(changed, ["p-front", "p-order"])
        self.assertEqual(PJ.compute("p-order"), ["keep-h", "new-a"])
        self.assertEqual(PJ.compute("p-front"), ["new-a", "keep-h"])
        self.assertIsNone(PJ.compute("p-unlim"))
        self.assertEqual(PJ.compute("p-empty"), [])
        self.assertEqual(PJ.compute("p-bob"), ["old-a", "keep-h"])
        self.assertEqual(PJ.compute("p-arch"), ["old-a"])
        self.assertFalse((no_meta / "meta.json").exists())

        tells = told(T0 + 5)
        keys = [x["key"] for x in tells if x["projects"] in (["p-order"], ["p-front"])]
        self.assertEqual(len(keys), 2)
        self.assertTrue(all(k.startswith("page:compute:") and not WT.is_quiet_wake(k) for k in keys))
        self.assertTrue(all("old-a" in x["msg"] and "new-a" in x["msg"] for x in tells))
        cfg_evs = [e for e in records(limit=10) if e.get("kind") == "config" and e.get("project") in ("p-order", "p-front")]
        self.assertEqual(len(cfg_evs), 2)

        # 重入幂等：不再修改或重复发通知
        self.assertEqual(PJ.replace_compute_host("old-a", "new-a", by="自动抢卡", reason="跨池迁移", t=T0 + 10), [])
        self.assertEqual(len(told(T0 + 15)), 2)

    def test_replace_guards_and_standby(self) -> None:
        _seed_project("p1", owner="amy", compute=["old-a"])
        _seed_project("p-ownerless", owner=None, compute=["old-a"])
        for bad_new in ("old-a", "missing-h", "ret-h", "borrow-h", "pool-m", "pool:shared1"):
            self.assertEqual(PJ.replace_compute_host("old-a", bad_new, t=T0), [])
        # 无主项目（管理员视角）绝不自动塞入普通用户的个人私有主机
        self.assertEqual(PJ.replace_compute_host("old-a", "priv-new", t=T0), ["p1"])
        self.assertEqual(PJ.compute("p-ownerless"), ["old-a"])
        self.assertEqual(PJ.compute("p1"), ["priv-new"])
        with mock.patch.object(LS, "primary", return_value=False):
            self.assertEqual(PJ.replace_compute_host("priv-new", "new-a", t=T0), [])
        self.assertEqual(PJ.compute("p1"), ["priv-new"])


class FleetOpsComputeSyncTest(MediumTest):
    """使用真实 hosts.toml 与上游构造器验证 run_grab / run_grab_resolve / recovery / move / merge。"""

    def setUp(self) -> None:
        self.d = isolated(self, lan="on").resolve()
        self.hf = C.hosts_file()
        self.plat = GrabPlat()
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.plat.srv.shutdown)
        self.plat.pool_ip[POOL_B] = "198.51.100.22"
        self.plat.pool_ip[POOL_A] = "198.51.100.23"
        self.plat.jobs[0]["ip"] = "198.51.100.22"
        FO.SESS.update(cli=None, at=None, user=None, tried=True)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, tried=False))
        for p in ("BOSS", "ALICE", "CAROL"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "test", person="BOSS")
        U.add("alice", "user", "test", person="ALICE")
        self.enterContext(mock.patch.object(LS, "primary", return_value=True))
        self.enterContext(mock.patch.object(FO, "notify", return_value=None))
        _write_hosts(self.hf, f"""
[[hosts]]
id = "22-15151"
label = "22-15151（自用）"
ssh = "root@198.51.100.22"
port = 15151
platform_holder = "ALICE"
platform_job = "ALICE"
platform_pool = "{POOL_B}"
worker_home = "/data/wh"

[[hosts]]
id = "24-15159"
label = "24-15159（自用）"
ssh = "root@198.51.100.24"
port = 15159
platform_holder = "ALICE"
platform_job = "ALICE-EXTRA"
platform_pool = "{POOL_B}"
worker_home = "/data/wh"

[fleet]
interval = 60
me = "ALICE"
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["pool-priv"]
public_max = 6
private_max = 4
keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"
""")
        self.cfg = F.conf()
        assert self.cfg is not None
        save_json(F.state_file("boot.json"), {
            "22-15151": {
                "holder": "ALICE", "job": "ALICE", "job_id": "j-alice", "pool": POOL_B,
                "ip": "198.51.100.22", "ports": {"22": "15151"}, "created": "2026-11-05 10:00:00",
                "clone": {"taskName": "ALICE", "poolId": "p-pub-b", "machineAmount": 1, "envMap": {},
                          "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
                          "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "specificationId": "sp-b2",
                                                   "imageName": "reg/ubuntu:aa", "runCmd": "sleep infinity",
                                                   "allocatedQuantity": 2,
                                                   "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15151"}]}]},
            },
        })
        save_json(F.state_file("platform.json"), {"t": T0, "running": [], "unlisted": [], "issues": []})
        save_json(F.state_file("pools.json"), {
            "t": round(T0),
            "pools": {
                "pool-priv": {"id": "p-priv", "hosts": ["198.51.100.21"], "specs": self.plat.specs["p-priv"]},
                POOL_B: {"id": "p-pub-b", "hosts": ["198.51.100.22"], "specs": self.plat.specs["p-pub-b"]},
                POOL_A: {"id": "p-pub-a", "hosts": ["198.51.100.23"], "specs": self.plat.specs["p-pub-a"]},
            },
            "volumes": [{"path": "/nfs/x", "name": "x"}],
            "images": {"grp/ubuntu": ["reg/ubuntu:aa", "reg/ubuntu:bb"]},
        })
        self.cli = FO.login(FO._Run(0), None, self.cfg, password=lambda _: "pw", account="boss")

    def _init_op(self, kind: str, ids: list[str]) -> None:
        save_json(F.state_file("op.json"), {"active": True, "kind": kind, "ids": ids, "steps": [],
                                            "servers": {i: {} for i in ids}})

    def _mine_cfg(self) -> dict:
        c = F.conf()
        assert c is not None
        return c

    def test_run_grab_cleanup_failed_then_retry_stop_old_syncs_compute(self) -> None:
        _seed_project("p-grab", owner="boss", compute=["22-15151", "24-15159"])
        _seed_project("p-unlim", owner="boss", compute=None)
        task, _ = FG.create_task(self._mine_cfg(), {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A},
                                 account="boss", t=T0)
        self.plat.fail["/workManage/stop"] = "stop error"
        self._init_op("grab", ["22-15151"])
        with (mock.patch.object(FO, "_restore_worker", return_value="worker ok"),
              mock.patch.object(FO.R, "lock_drain", return_value=(True, "ok")),
              mock.patch.object(FO.R, "unlock_idle_drain", return_value=True),
              mock.patch.object(FO.R, "forget_stopped_grab", return_value=None)):
            FO.run_grab(self._mine_cfg(), self.cli, task["id"], pace=0, poll=0, ssh_poll=0,
                        probe_mine=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, notify_fn=lambda m, **kw: None, t=T0 + 10)
        st = next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])
        self.assertEqual(st["status"], "cleanup_failed")
        new_id = st["attempt"]["new_sid"]
        # 双机并存期间绝不提前移除 old_id
        self.assertEqual(PJ.compute("p-grab"), ["22-15151", "24-15159"])
        self.assertEqual(told(T0 + 15), [])

        self.plat.fail.pop("/workManage/stop")
        self._init_op("grab_resolve", ["22-15151"])
        with (mock.patch.object(FO.R, "lock_drain", return_value=(True, "ok")),
              mock.patch.object(FO.R, "unlock_idle_drain", return_value=True),
              mock.patch.object(FO.R, "forget_stopped_grab", return_value=None)):
            FO.run_grab_resolve(self._mine_cfg(), self.cli, task["id"], "retry_stop_old", pace=0, poll=0,
                                probe_mine=lambda sid, **kw: ("idle", ""),
                                ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), t=T0 + 30)
        self.assertEqual(PJ.compute("p-grab"), [new_id, "24-15159"])
        self.assertIsNone(PJ.compute("p-unlim"))
        self.assertTrue(any("22-15151" in x["msg"] and new_id in x["msg"] for x in told(T0 + 35)))

    def test_run_grab_success_and_retire_old_resolve(self) -> None:
        _seed_project("p-ok", owner="boss", compute=["22-15151"])
        task, _ = FG.create_task(self._mine_cfg(), {"mode": "migrate", "sid": "22-15151", "target_pool": POOL_A},
                                 account="boss", t=T0)
        self._init_op("grab", ["22-15151"])
        with (mock.patch.object(FO, "_restore_worker", return_value="worker ok"),
              mock.patch.object(FO.R, "lock_drain", return_value=(True, "ok")),
              mock.patch.object(FO.R, "forget_stopped_grab", return_value=None)):
            FO.run_grab(self._mine_cfg(), self.cli, task["id"], pace=0, poll=0, ssh_poll=0,
                        probe_mine=lambda sid, **kw: ("idle", ""),
                        ssh_fn=lambda s, cmd, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                        tcp=lambda n, p: False, notify_fn=lambda m, **kw: None, t=T0 + 10)
        st = next(x for x in FG.load_state()["tasks"] if x["id"] == task["id"])
        self.assertEqual(st["status"], "done")
        new_id = st["attempt"]["new_sid"]
        self.assertEqual(PJ.compute("p-ok"), [new_id])
        self.assertEqual(len(told(T0 + 15)), 1)

        # 验证 retire_old 与 mark_cleaned（准备已登记的第三台主机与清理态任务）
        C.add_mine_host("25-15151", "ALICE-3", "root@198.51.100.25", 15151, POOL_A, "25-15151（自用）", "ALICE")
        _seed_project("p-ret", owner="boss", compute=["24-15159"])
        self.plat.jobs.append({"id": "j-extra", "taskName": "ALICE-EXTRA", "poolName": POOL_B,
                               "createTime": "2026-11-05 10:00:00", "runningCount": 0, "status": "4",
                               "port": "15159", "image": "reg/ubuntu:aa", "spec": "sp-b2", "gpu": 2, "ip": "198.51.100.24"})
        save_json(F.state_file("boot.json"), {**FO.boot(), "24-15159": {"holder": "ALICE", "job": "ALICE-EXTRA", "job_id": "j-extra",
                                                                         "pool": POOL_B, "ip": "198.51.100.24", "ports": {"22": "15159"}}})
        t_ret, _ = FG.create_task(self._mine_cfg(), {"mode": "migrate", "sid": "24-15159", "target_pool": POOL_A},
                                  account="boss", t=T0 + 20)
        FG.update_task(t_ret["id"], lambda x: x.update(
            status="cleanup_failed", attempt={"old_stopped": True, "new_sid": "25-15151", "new_mine": True},
        ), now=T0 + 20)
        self._init_op("grab_resolve", ["24-15159"])
        FO.run_grab_resolve(self._mine_cfg(), self.cli, t_ret["id"], "retire_old", pace=0, t=T0 + 25)
        self.assertEqual(PJ.compute("p-ret"), ["25-15151"])

    def test_retire_recovery_origin_and_mark_cleaned_no_replace(self) -> None:
        C.add_mine_host("23-15151", "ALICE-R", "root@198.51.100.23", 15151, POOL_A, "23-15151（自用）", "ALICE")
        _seed_project("p-rec", owner="boss", compute=["22-15151"])
        self.plat.jobs[0].update(runningCount=0, status="4")
        task = {"id": "g-rec", "sid": "23-15151", "holder": "ALICE",
                "recovery": {"sid": "22-15151", "original_job_id": "j-alice", "original_pool": POOL_B,
                             "original_source": FG.source_identity(next(s for s in FB.slots(self._mine_cfg()) if s["id"] == "22-15151"))}}
        ok = FO._retire_recovery_origin(self._mine_cfg(), self.cli, task, T0 + 10)
        self.assertTrue(ok)
        self.assertEqual(PJ.compute("p-rec"), ["23-15151"])
        self.assertTrue(any("跨池恢复迁移" in x["msg"] for x in told(T0 + 15)))

        # mark_cleaned 不自动替换
        _seed_project("p-mc", owner="boss", compute=["24-15159"])
        t_mc, _ = FG.create_task(self._mine_cfg(), {"mode": "migrate", "sid": "24-15159", "target_pool": POOL_A},
                                 account="boss", t=T0 + 20)
        FG.update_task(t_mc["id"], lambda x: x.update(
            status="cleanup_failed", attempt={"new_sid": "23-15151", "new_mine": True},
        ), now=T0 + 20)
        self._init_op("grab_resolve", ["24-15159"])
        FO.run_grab_resolve(self._mine_cfg(), self.cli, t_mc["id"], "mark_cleaned", account="boss", pace=0, t=T0 + 25)
        self.assertEqual(PJ.compute("p-mc"), ["24-15159"])

    def test_run_swap_move_and_merge_sync_and_different_holder_skips(self) -> None:
        _seed_project("p-mv", owner="boss", compute=["22-15151", "24-15159"])
        _seed_project("p-sw", owner="boss", compute=["22-15151"])
        C.add_mine_host("23-15151", "ALICE-M", "root@198.51.100.23", 15151, POOL_A, "23-15151（自用）", "ALICE")
        old_a = next(s for s in FB.slots(self._mine_cfg()) if s["id"] == "22-15151")
        old_b = next(s for s in FB.slots(self._mine_cfg()) if s["id"] == "24-15159")
        # 不同持有人即使 mine=True 也绝不替换（以真实 hosts.toml 归属为准）
        C.add_mine_host("29-15151", "CAROL-M", "root@198.51.100.29", 15151, POOL_A, "29-15151（自用）", "CAROL")
        self.assertEqual(FO._sync_mine_compute_host(self._mine_cfg(), old_a, "29-15151", by="平台操作", reason="换人", now=T0), [])
        self.assertFalse(FO._is_same_mine_holder(old_a, {**old_b, "id": "29-15151", "holder": "CAROL"}))
        # 同持有人换节点/合并多卡走同一 helper 完成保序去重
        r = FO._Run(0)
        self._init_op("move", ["22-15151"])
        with mock.patch.object(FO, "_adopt", return_value=({"id": "23-15151", "holder": "ALICE"}, {"mine": True, "cmd": "ssh", "gpus": 2})), \
             mock.patch.object(FO, "_old_job", return_value=(self.plat.jobs[0], [{"ipAddress": "198.51.100.22"}], "idle")), \
             mock.patch.object(FO, "_new_job", return_value={"job": "ALICE-M", "pool": POOL_A, "port": 15151, "c": {}, "note": "n"}), \
             mock.patch.object(FO, "stop_job", return_value=None), \
             mock.patch.object(FO, "submit_job", return_value={"id": "n-mv", "createTime": "2026-11-06 01:00:00"}), \
             mock.patch.object(FO, "keepalive", return_value="ok"), \
             mock.patch.object(FO, "clear_overrides", return_value=(True, "ok")):
            FO.run_swap(self._mine_cfg(), self.cli, ["22-15151"], kind="move", pace=0, ssh_fn=lambda s, c, **kw: (0, "ok", ""),
                        forget_fn=lambda s: None, tcp=lambda n, p: False, t=T0 + 10)
        self.assertEqual(PJ.compute("p-mv"), ["23-15151", "24-15159"])
        self.assertEqual(PJ.compute("p-sw"), ["23-15151"])
        # merge：把 24-15159 也并到 23-15151，p-mv 去重收敛到 ["23-15151"]
        with mock.patch.object(FO, "_adopt", return_value=({"id": "23-15151", "holder": "ALICE"}, {"mine": True, "cmd": "ssh", "gpus": 2})), \
             mock.patch.object(FO, "keepalive", return_value="ok"), \
             mock.patch.object(FO, "clear_overrides", return_value=(True, "ok")):
            FO._merge_finalize(
                r, self.cli, self._mine_cfg(), [(old_a, {}, [], None), (old_b, {}, [], None)],
                {"job": "ALICE-M", "pool": POOL_A, "port": 15151, "c": {}}, {"id": "n-mg", "createTime": "2026-11-06 02:00:00"},
                name="ALICE", to_me=True, target_gpus=2, fallback_reason=None, hosts=FO._host_edits(lambda: T0 + 20),
                t1=T0 + 20, ssh_fn=lambda s, c, **kw: (0, "ok", ""), forget_fn=lambda s: None,
                ssh_poll=0, ssh_wait_s=0, probe=lambda *a, **kw: ("idle", ""), ovr_fn=lambda *a, **kw: (True, "ok"),
                ovr_run=None, start_worker=None, ovr=None, track=lambda f: f, adopted_sids=set(), dropped_sids=set(),
            )
        self.assertEqual(PJ.compute("p-mv"), ["23-15151"])
