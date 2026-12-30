"""共享盘默认公共资源与系统目录归属、显式覆盖、whose 与成员目录围栏单测（#912）。"""
from __future__ import annotations

import copy
import json
import re
import unittest
from pathlib import Path
from unittest import mock

from labmon import config as CF
from labmon import disk as DK
from labmon import queuectl as QCTL
from labmon import users as U
from labmon import workerctl as W
from labmon.state import save_json
from tests.fixtures import isolated
from tests.sizes import LargeTest, MediumTest, SmallTest


GIB = 2 ** 30


def _unit(gb: float, t: int) -> dict:
    return {"b": int(gb * GIB), "n": 4, "m": t, "age": [int(gb * GIB), 0, 0, 0, 0], "t": t, "s": 2}


class _DiskFixture:
    def setUp(self):
        root = isolated(self)
        self.td = root / "state"
        self.hf = root / "hosts.toml"
        (self.td / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}})


class WorkerPublicDirsTest(_DiskFixture, LargeTest):
    def test_public_res_dirs_constant_and_workerctl_reuse(self):
        self.assertEqual(DK.PUBLIC_RES_DIRS, ("envs", "datasets", "weights"))
        self.assertEqual(DK.DEFAULT_WORKER_HOME_DIR, "labmon")
        self.hf.write_text(
            '[[hosts]]\n'
            'id = "h1"\n'
            'ssh = "u@192.0.2.10"\n'
            'data_root = "/r/alice"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/labmon"\n',
            encoding="utf-8",
        )
        seen_cmds: list[str] = []
        with mock.patch.object(W, "ssh", side_effect=lambda h, cmd, inp=None: (seen_cmds.append(cmd) or (0, "ok"))):
            rc, _ = W.project_init("h1", "demo")
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_cmds), 1)
        for d in DK.PUBLIC_RES_DIRS:
            self.assertIn(d, seen_cmds[0])


class DiskPublicDirsTest(_DiskFixture, SmallTest):
    def test_member_totals_require_the_same_shared_mount(self):
        disk = {"root": "/shared", "names": ["BOB"],
                "owners": [{"name": "BOB", "b": 2 * GIB, "dirs": ["secret-project"], "person": True},
                           {"name": "secret-dir", "b": GIB, "person": False}]}
        snap = {"disk": disk, "hosts": [{"id": "node", "shared": ["/shared"]}]}
        base = {"id": "node", "shared": ["/shared/"]}
        for change in ({"shared": ["/other"]}, {"shared": []}, {"standalone": True}, {"returned": True}, {}):
            with self.subTest(change=change), mock.patch.object(DK, "active_hosts", return_value=[{**base, **change}]):
                self.assertEqual(DK.member_totals(snap, {"node"}), [] if change else [{"name": "BOB", "b": 2 * GIB}])
                self.assertEqual(DK.member_totals(snap, set()), [])

    def test_default_public_dirs_dynamic_worker_home_extraction(self):
        self.hf.write_text(
            '[[hosts]]\n'
            'id = "h1"\n'
            'ssh = "u@192.0.2.10"\n'
            'data_root = "/r/alice"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/sys_wk"\n\n'
            '[[hosts]]\n'
            'id = "h2"\n'
            'ssh = "u@192.0.2.11"\n'
            'data_root = "/r/bob"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/bob/labmon"\n\n'
            '[[hosts]]\n'
            'id = "loc1"\n'
            'ssh = "u@192.0.2.12"\n'
            'standalone = true\n'
            'data_root = "/r/local_only"\n'
            'worker_home = "/r/local_wk"\n\n'
            '[[hosts]]\n'
            'id = "h_other"\n'
            'ssh = "u@192.0.2.13"\n'
            'data_root = "/other/u"\n'
            'shared = ["/other"]\n'
            'worker_home = "/other/other_wk"\n\n'
            '[[hosts]]\n'
            'id = "h_pool"\n'
            'ssh = "u@192.0.2.14"\n'
            'data_root = "/r/pool_data"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/pool_wk"\n\n'
            '[pools.gpu]\n'
            'hosts = ["h_pool"]\n'
            'members = ["*"]\n',
            encoding="utf-8",
        )
        pubs = DK.default_public_dirs("/r")
        for expected in ("envs", "datasets", "weights", "labmon", "sys_wk", "pool_wk"):
            self.assertIn(expected, pubs)
        # 位于个人子目录 /r/bob/labmon 下的 bob 绝不能误纳入公共目录
        self.assertNotIn("bob", pubs)
        # 独立主机 worker_home 与其他共享盘根下的 worker_home 绝不混入 /r
        self.assertNotIn("local_wk", pubs)
        self.assertNotIn("other_wk", pubs)

    def test_default_public_dirs_entry_standalone_and_order_independence(self):
        """回归 #912 预审 B2：独立主机快照条目合并配置态不串台，且 root=None 不依赖遍历顺序。"""
        self.hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/labmon"\n\n'
            '[[hosts]]\nid = "loc1"\nssh = "u@192.0.2.12"\nstandalone = true\ndata_root = "/r/local_only"\nworker_home = "/r/loc_wk"\n',
            encoding="utf-8",
        )
        # 1. 传入缺 caps 的独立主机快照条目，必须合并 hosts.toml 配置态判定为独立机，绝不串入 loc_wk
        pubs_fixed = DK.default_public_dirs("/r", [{"id": "loc1", "status": {}, "worker_home": "/r/loc_wk"}])
        self.assertNotIn("loc_wk", pubs_fixed)
        # 2. root=None 且参数 hosts 在前（无 shared 字段）、hosts.toml 在后（含 shared=["/r"]），不因遍历顺序漏提 wk_from_arg
        pubs_none = DK.default_public_dirs(None, [{"id": "hx", "worker_home": "/r/wk_from_arg"}])
        self.assertIn("wk_from_arg", pubs_none)
        self.assertNotIn("loc_wk", pubs_none)


class DiskOwnerTest(_DiskFixture, MediumTest):
    def test_admin_cooldown_and_hysteresis(self):
        v = {"df": {"free": 99 * GIB, "total": 2000 * GIB}, "warn_gb": 100, "eta": 1.99,
             "soon_days": 2, "burst_gb": 100, "owners": [{"name": "A", "d24": 101 * GIB, "over": False}]}
        self.assertEqual(len(DK._alerts(v, 100)), 3)
        v["df"]["free"], v["eta"], v["owners"][0]["d24"] = 102 * GIB, 2.01, 99 * GIB
        self.assertFalse(DK._alerts(v, 200))
        self.assertEqual(len(v["alerts"]), 3)
        for t, count in ((300, 0), (300 + DK.USER_ALERT_COOL_S, 3)):
            v["df"]["free"], v["eta"], v["owners"][0]["d24"] = 150 * GIB, 3, 0
            self.assertFalse(DK._alerts(v, t))
            self.assertFalse(v["alerts"])
            v["df"]["free"], v["eta"], v["owners"][0]["d24"] = 99 * GIB, 1, 101 * GIB
            self.assertEqual(len(DK._alerts(v, t + 1)), count)

    def test_project_disk_hysteresis(self):
        from labmon import collect as C
        h = {"id": "h", "label": "H", "mounts": [{"path": "/data", "label": "盘", "min_gb": 100}]}
        hs = {}
        for free, low in ((99, True), (101, True), (105, False), (101, False)):
            alerts = []
            p = {"mounts": {"/data": {"avail": GIB * free, "total": 200 * GIB, "used": (200 - free) * GIB}}}
            C._probe_mounts(h, C.host_caps(h), p, {"ok": True, "mounts": []}, {}, alerts, hs)
            self.assertEqual(bool(alerts), low)
        md = {"path": "/reserved", "avail_gb": 2, "used_pct": 80, "total_gb": 100}
        self.assertFalse(C._mount_low(hs, md, 90))
        self.assertTrue(C._mount_low(hs, dict(md, used_pct=91), 90))
        self.assertTrue(C._mount_low(hs, dict(md, used_pct=89.8), 90))

    def _seed_public_dirs(self):
        self.hf.write_text(
            '[[hosts]]\n'
            'id = "h1"\n'
            'ssh = "u@192.0.2.10"\n'
            'data_root = "/r/alice"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/sys_wk"\n',
            encoding="utf-8",
        )
        t0 = 1_800_000_000
        ix = {
            "root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
            "units": {
                "/r/alice/proj": _unit(80, t0),
                "/r/weights/llama": _unit(40, t0),
                "/r/datasets/img": _unit(30, t0),
                "/r/envs/pt": _unit(20, t0),
                "/r/labmon/state": _unit(5, t0),
                "/r/sys_wk/hosts": _unit(3, t0),
                "/r/.": _unit(1, t0),
                "/r/stray_dir/x": _unit(10, t0),
            },
        }
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
        cfg = {"servers": [], "disk": {}}

        return hosts, t0, cfg

    def test_default_public_classification_and_explicit_override_priority(self):
        hosts, t0, cfg = self._seed_public_dirs()
        # 1. 默认情况下 weights/datasets/envs/labmon/sys_wk/. 全部归入公共；不占成员配色
        v, _ = DK.update(hosts, t0, cfg)
        by = {o["name"]: o for o in v["owners"]}
        self.assertIn(DK.PUBLIC, by)
        pub = by[DK.PUBLIC]
        self.assertTrue(pub["public"])
        self.assertFalse(pub["person"])
        self.assertEqual(pub["dirs"], [".", "datasets", "envs", "labmon", "sys_wk", "weights"])
        self.assertEqual(round(pub["b"] / GIB), 99)
        self.assertNotIn(DK.PUBLIC, v["colors"])
        self.assertIn("stray_dir", by)
        self.assertFalse(by["stray_dir"]["public"])
        self.assertIn("sys_wk", v["public_dirs"])

        # 普通用户投影返回本人与脱敏公共分组（屏蔽 public_dirs / stray_dir / 他人目录）
        priv = DK.person_storage("ALICE", {"disk": v}, user="alice")
        self.assertEqual([o["name"] for o in priv["owners"]], ["ALICE", DK.PUBLIC])
        self.assertNotIn("public_dirs", priv)

        # 2. 管理员显式覆盖：weights 归给 ALICE，datasets 单独拆出不归公共
        DK.set_owner("weights", "ALICE")
        DK.set_owner("datasets", "datasets")
        v2 = DK.view(hosts, t0 + 10, cfg)
        by2 = {o["name"]: o for o in v2["owners"]}
        self.assertIn("weights", by2["ALICE"]["dirs"])
        self.assertEqual(round(by2["ALICE"]["b"] / GIB), 120)
        self.assertIn("datasets", by2)
        self.assertFalse(by2["datasets"]["public"])
        self.assertFalse(by2["datasets"]["person"])
        self.assertEqual(by2["datasets"]["dirs"], ["datasets"])
        self.assertEqual(by2[DK.PUBLIC]["dirs"], [".", "envs", "labmon", "sys_wk"])

        # 3. 清除显式覆盖后恢复默认归入公共
        DK.set_owner("weights", None)
        DK.set_owner("datasets", None)
        v3 = DK.view(hosts, t0 + 20, cfg)
        by3 = {o["name"]: o for o in v3["owners"]}
        self.assertEqual(by3[DK.PUBLIC]["dirs"], [".", "datasets", "envs", "labmon", "sys_wk", "weights"])
        self.assertNotIn("datasets", by3)

    def test_whose_never_assigns_public_dirs_to_person(self):
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}, "ENVS": {}})
        hosts = [{"id": "m", "shared": ["/r"], "worker_home": "/r/sys_wk"}]
        cfg = {"servers": []}
        who = DK.whose(cfg, hosts)
        # 公共目录即使与人名撞名，在未显式 owners.json 覆盖前也不会误归给人
        self.assertIsNone(who(["/r/weights/model.pt"]))
        self.assertIsNone(who(["/r/datasets/coco/train"]))
        self.assertIsNone(who(["/r/envs/pt2/bin/python"]))
        self.assertIsNone(who(["/r/labmon/hosts/m/status.json"]))
        self.assertIsNone(who(["/r/sys_wk/hosts/m/status.json"]))
        # 先出现公共环境路径，后出现成员代码路径：跳过公共目录准确归给 BOB
        self.assertEqual(who(["/r/envs/pt2/bin/python /r/bob/exp/run.py"]), "BOB")

        # owners.json 显式归给 ALICE 时优先生效；显式拆出为 weights 时不归任何人
        DK.set_owner("weights", "ALICE")
        self.assertEqual(DK.whose(cfg, hosts)(["/r/weights/x.pt"]), "ALICE")
        DK.set_owner("weights", "weights")
        self.assertIsNone(DK.whose(cfg, hosts)(["/r/weights/x.pt"]))

    def test_person_disk_dir_and_user_root_fence_exclude_public_dirs(self):
        self.hf.write_text(
            '[[hosts]]\n'
            'id = "h1"\n'
            'ssh = "u@192.0.2.10"\n'
            'data_root = "/r/alice"\n'
            'shared = ["/r"]\n'
            'worker_home = "/r/sys_wk"\n\n'
            '[pools.gpu]\n'
            'hosts = ["h1"]\n'
            'members = ["alice"]\n'
            'user_root_prefix = "/r/{disk_dir}"\n',
            encoding="utf-8",
        )
        snap = {
            "disk": {
                "root": "/r",
                "public_dirs": ["datasets", "envs", "labmon", "sys_wk", "weights"],
                "owners": [
                    {"name": "ALICE", "person": True, "public": False, "dirs": ["alice_space"]},
                    {"name": DK.PUBLIC, "person": False, "public": True, "dirs": ["datasets", "envs", "labmon", "sys_wk", "weights"]},
                    # 模拟旧快照里尚未刷新的同名非 public 条目，验证仍被防御排除
                    {"name": "weights", "person": False, "public": False, "dirs": ["weights"]},
                ],
                "names": ["ALICE"],
                "owners_set": {},
            }
        }
        self.assertEqual(DK.person_disk_dir("alice", "ALICE", snap=snap), "alice_space")
        # 即便人名撞公共目录，也不会把旧快照中未显式归给本人的公共目录当作个人目录返回（无其他候选时回退 user.lower()）
        self.assertEqual(DK.person_disk_dir("charlie", "weights", snap=snap), "charlie")
        # 管理员显式在 owners.json 把 weights 归给 charlie 时，最高优先级覆盖照常生效
        DK.set_owner("weights", "charlie")
        self.assertEqual(DK.person_disk_dir("charlie", None, snap=snap), "weights")
        DK.set_owner("weights", None)
        # 端到端验证 user_root_prefix 的 {disk_dir} 解析只落到成员目录
        pm = CF.pools()
        who = U.Ident("alice", "user", frozenset({"read", "project"}), "token", "k")
        with mock.patch.object(DK, "snapshot", return_value=snap), mock.patch.object(U, "person_of", return_value=("ALICE", None)):
            pref, _, _ = QCTL.user_root_prefix_for(who, pool_cfg=pm["gpu"])
        self.assertEqual(pref, "/r/alice_space")

    def test_split_public_dir_cannot_be_claimed_by_person_or_user(self):
        """回归 #912 预审 B1：管理员将默认公共目录单独拆出（owners.json: {d: d}）时，撞名成员与同名普通账号均不得认领该目录。"""
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "ENVS": {}})
        self.hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/labmon"\n',
            encoding="utf-8",
        )
        t0 = 1_800_000_000
        ix = {
            "root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
            "units": {
                "/r/envs/pt": _unit(20, t0),
                "/r/envs_personal/code": _unit(12, t0),
                "/r/weights/m1": _unit(40, t0),
                "/r/weights_home/code": _unit(6, t0),
            },
        }
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
        cfg = {"servers": [], "disk": {}}

        # 管理员拆出 envs 与 weights（owner == dir），同时把 envs_personal 归给 ENVS、weights_home 归给普通账号 weights
        DK.set_owner("envs", "envs")
        DK.set_owner("envs_personal", "ENVS")
        DK.set_owner("weights", "weights")
        DK.set_owner("weights_home", "weights")
        v, _ = DK.update(hosts, t0, cfg)
        snap = {"disk": v}

        # 1. 撞名成员 ENVS：person_disk_dir 不得返回拆出的 envs；person_storage 不得合并非人条目 envs
        self.assertEqual(DK.person_disk_dir("charlie", "ENVS", snap=snap), "envs_personal")
        ps_envs = DK.person_storage("ENVS", snap, user="charlie")
        self.assertEqual([o["name"] for o in ps_envs["owners"]], ["ENVS"])
        self.assertEqual(ps_envs["owners"][0]["dirs"], ["envs_personal"])

        # 无个人目录时回退 charlie，绝不认领拆出的 envs
        DK.set_owner("envs_personal", None)
        v_no_p = DK.view(hosts, t0 + 5, cfg)
        self.assertEqual(DK.person_disk_dir("charlie", "ENVS", snap={"disk": v_no_p}), "charlie")
        self.assertEqual(DK.person_storage("ENVS", {"disk": v_no_p}, user="charlie")["owners"], [])

        # 2. 同名普通账号 user="weights"（不在 names）：不得认领拆出的 weights，只认显式归自己的 weights_home
        self.assertEqual(DK.person_disk_dir("weights", None, snap=snap), "weights_home")
        DK.set_owner("weights_home", None)
        v_no_wh = DK.view(hosts, t0 + 10, cfg)
        self.assertEqual(DK.person_storage(None, {"disk": v_no_wh}, user="weights")["owners"], [])

        # 3. 管理员显式把 envs 归给成员 ENVS（owners["envs"] = "ENVS"）时，最高优先级覆盖正常生效
        DK.set_owner("envs", "ENVS")
        v_asg = DK.view(hosts, t0 + 15, cfg)
        self.assertEqual(DK.person_disk_dir("charlie", "ENVS", snap={"disk": v_asg}), "envs")
        ps_asg = DK.person_storage("ENVS", {"disk": v_asg}, user="charlie")
        self.assertEqual(ps_asg["owners"][0]["dirs"], ["envs"])

class DiskPublicReadonlyProjectionTest(_DiskFixture, MediumTest):
    """#938 普通用户共享盘公共资源白名单只读投影、worker_home 折叠脱敏与 lite/CLI 兼容单测。"""

    def setUp(self):
        super().setUp()
        self.hf.write_text("", encoding="utf-8")
        DK._VIEW_CACHE.clear()
        self.addCleanup(DK._VIEW_CACHE.clear)

    def _build_public_privacy_snap(self, t0: int) -> tuple[list[dict], dict, dict]:
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}})
        self.hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/sys_wk"\n',
            encoding="utf-8",
        )
        u = lambda gb, top=None, err=None: {
            "b": int(gb * GIB), "n": 4, "m": t0 - 600, "age": [int(gb * GIB), 0, 0, 0, 0],
            "t": t0 - 300, "s": 2, "top": top or [], **({"err": err} if err else {}),
        }
        ix = {
            "root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
            "units": {
                "/r/alice/exp": u(40, [["ckpt.pt", 20 * GIB, t0]]),
                "/r/bob/secret_proj": u(80, [["secret_w.pt", 50 * GIB, t0]]),
                "/r/datasets/coco": u(30, [["train.tar", 25 * GIB, t0]]),
                "/r/weights/llama": u(20, [["model.bin", 18 * GIB, t0]]),
                "/r/envs/pt24": u(10, [["lib", 8 * GIB, t0]]),
                "/r/labmon/hosts": u(3, [["secret-h99", 2 * GIB, t0], ["bob-queue", GIB, t0]]),
                "/r/labmon/hosts/secret-h99": u(2, [["bob_job.log", GIB, t0]], err="PermissionError('/r/labmon/hosts/secret-h99')"),
                "/r/sys_wk/hosts": u(4, [["priv-node-07", 3 * GIB, t0]]),
                "/r/.": u(1, [["stray_root_file.bin", GIB, t0]]),
                "/r/stray_dir/x": u(6, [["leak.dat", 5 * GIB, t0]]),
            },
        }
        DK.absorb("1\n" + json.dumps(ix), t0)
        DK.set_limit("BOB", 10)
        DK.set_limit(DK.PUBLIC, 20)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
        cfg = {"servers": [], "disk": {}}
        v, _ = DK.update(hosts, t0, cfg)
        return hosts, cfg, {"disk": v}

    def test_person_storage_public_whitelist_and_worker_home_sanitize(self):
        """#938 真实上游集成断言：公共白名单投影、worker_home 折叠剥离 top、根目录剥离 top、拆出/未认领/他人告警排除与旧快照滞后防御。"""
        t0 = 1_800_000_000
        hosts, cfg, snap = self._build_public_privacy_snap(t0)
        orig_snap = copy.deepcopy(snap)
        priv = DK.person_storage("ALICE", snap, user="alice")
        self.assertEqual(snap, orig_snap)
        self.assertEqual([o["name"] for o in priv["owners"]], ["ALICE", DK.PUBLIC])
        pub = next(o for o in priv["owners"] if o.get("public"))
        self.assertIsNone(pub["limit"])
        self.assertFalse(pub["over"])
        by_u = {x["u"]: x for x in pub["units"]}
        self.assertIn("datasets/coco", by_u)
        self.assertEqual(by_u["datasets/coco"]["top"], [["train.tar", 25 * GIB, t0]])
        self.assertEqual(round(by_u["labmon"]["b"] / GIB), 5)
        self.assertEqual(by_u["labmon"]["top"], [])
        self.assertEqual(by_u["labmon"]["err"], "部分子目录扫描出错")
        self.assertEqual(round(by_u["sys_wk"]["b"] / GIB), 4)
        self.assertEqual(by_u["sys_wk"]["top"], [])
        self.assertEqual(by_u["."]["top"], [])
        raw = json.dumps(priv, ensure_ascii=False)
        for secret in ("secret-h99", "priv-node-07", "bob-queue", "bob_job.log", "stray_root_file", "stray_dir", "BOB", "secret_proj", "over:BOB", "over:公共"):
            self.assertNotIn(secret, raw)
        for forbidden in ("names", "owners_set", "public_dirs", "now"):
            self.assertNotIn(forbidden, priv)
        # 管理员拆出 datasets（_is_split_public）后重新计算视图与滞后快照均不得向普通用户暴露 datasets
        DK.set_owner("datasets", "datasets")
        DK.set_owner("weights", "BOB")
        priv_stale = DK.person_storage("ALICE", snap, user="alice")
        pub_stale = next(o for o in priv_stale["owners"] if o.get("public"))
        self.assertNotIn("datasets", pub_stale["dirs"])
        self.assertNotIn("weights", pub_stale["dirs"])
        self.assertEqual(round(pub_stale["b"] / GIB), 20)
        v2 = DK.view(hosts, t0 + 10, cfg)
        priv2 = DK.person_storage("ALICE", {"disk": v2}, user="alice")
        self.assertEqual([o["name"] for o in priv2["owners"]], ["ALICE", DK.PUBLIC])
        self.assertNotIn("datasets", json.dumps(priv2, ensure_ascii=False))

    def test_person_storage_lite_strips_public_units_and_api_my_disk(self):
        """#938：lite=True 同步剥离公共分组 units（含仅公共无本人场景），api.my_disk 按 public 区分不误将公共当作本人。"""
        from labmon import api as API
        t0 = 1_800_000_000
        _, _, snap = self._build_public_privacy_snap(t0)
        carol = U.Ident("carol", "user", frozenset({"read"}), "token", "k")
        with mock.patch.object(U, "person_of", return_value=(None, None)), \
                mock.patch.object(U, "access", return_value=U.Access(set(), set(), set())):
            lite_c = U.view_disk(carol, snap, lite=True)
            full_c = U.view_disk(carol, snap, lite=False)
            cli_c = API.my_disk(carol, snap)
        self.assertTrue(lite_c["detail_omitted"])
        self.assertEqual([o["name"] for o in lite_c["owners"]], [DK.PUBLIC])
        self.assertNotIn("units", lite_c["owners"][0])
        self.assertNotIn("hist", lite_c)
        self.assertNotIn("detail_omitted", full_c)
        self.assertEqual([o["name"] for o in full_c["owners"]], [DK.PUBLIC])
        self.assertTrue(any(u["u"] == "datasets/coco" for u in full_c["owners"][0]["units"]))
        self.assertIn("暂无与账号 carol 匹配的目录", cli_c["out"])
        self.assertNotIn("本人（公共）", cli_c["out"])
        self.assertIn("公共资源（只读）", cli_c["out"])
        self.assertIn("datasets/coco", cli_c["out"])
        self.assertNotIn("secret-h99", cli_c["out"])

    def test_worker_home_colliding_with_public_res_or_nested_is_sanitized(self):
        """#938 审查回归（4883480304）：worker_home 与 PUBLIC_RES_DIRS 重名（/r/datasets）或位于公共目录多级子路径（/r/weights/sys_wk）时仍优先折叠脱敏。"""
        t0 = 1_800_000_000
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}})
        self.hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/datasets"\n\n'
            '[[hosts]]\nid = "h2"\nssh = "u@192.0.2.11"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/weights/sys_wk"\n\n'
            '[[hosts]]\nid = "loc1"\nssh = "u@192.0.2.12"\nstandalone = true\ndata_root = "/r/loc"\nworker_home = "/r/envs"\n',
            encoding="utf-8",
        )
        u = lambda gb, top=None: {"b": int(gb * GIB), "n": 2, "m": t0 - 60, "age": [int(gb * GIB), 0, 0, 0, 0], "t": t0 - 30, "s": 1, "top": top or []}
        ix = {
            "root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
            "units": {
                "/r/alice/p1": u(10),
                "/r/datasets/hosts": u(3, [["secret-node-1", 2 * GIB, t0]]),
                "/r/datasets/hosts/secret-node-1": u(2, [["bob_q.txt", GIB, t0]]),
                "/r/weights/sys_wk/hosts": u(4, [["secret-pool-node", 3 * GIB, t0]]),
                "/r/envs/pt24": u(12, [["bin", 8 * GIB, t0]]),
            },
        }
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
        v, _ = DK.update(hosts, t0, {"servers": [], "disk": {}})
        priv = DK.person_storage("ALICE", {"disk": v, "hosts": hosts}, user="alice")
        self.assertNotIn("worker_home_dirs", priv)
        pub = next(o for o in priv["owners"] if o.get("public"))
        by_u = {x["u"]: x for x in pub["units"]}
        self.assertEqual(round(by_u["datasets"]["b"] / GIB), 5)
        self.assertEqual(by_u["datasets"]["top"], [])
        self.assertEqual(round(by_u["weights"]["b"] / GIB), 4)
        self.assertEqual(by_u["weights"]["top"], [])
        # 独立机 worker_home=/r/envs 不误伤共享盘公共 envs/
        self.assertIn("envs/pt24", by_u)
        self.assertEqual(by_u["envs/pt24"]["top"], [["bin", 8 * GIB, t0]])
        raw = json.dumps(priv, ensure_ascii=False)
        for secret in ("secret-node-1", "bob_q.txt", "secret-pool-node", "datasets/hosts", "sys_wk/hosts"):
            self.assertNotIn(secret, raw)


class PublicDirsPolicyTest(SmallTest):
    """共享盘与独立机公共目录规范（#955、#1195）：区分静态资源防嵌套改名与环境最终路径新建，并含防撑爆规范。"""

    def test_readme_and_skill_public_dirs_append_policy(self):
        repo = Path(__file__).resolve().parent.parent
        core_files = {
            "readme": repo / "labmon" / "data_root_readme.md",
            "standalone_readme": repo / "labmon" / "data_root_standalone_readme.md",
            "skill": repo / "skills" / "lab-experiments" / "SKILL.md",
            "lists": repo / "skills" / "lab-experiments" / "lists.md",
            "worker_doc": repo / "docs" / "worker.md",
        }
        bare_mv_re = re.compile(r"\bmv\s+(?!-Tn\b)\S+\.tmp\s+\S+")
        for label, path in core_files.items():
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=label):
                for d in DK.PUBLIC_RES_DIRS:
                    self.assertIn(f"{d}/", text)
                tokens = ("已有子目录只读共用", ".tmp", "mv -Tn", "test ! -e", "mkdir envs/<名称>", "最终路径", "rm -rf envs/<名称>", "绝不覆盖已有目录")
                self.assertNotIn("公共只读", text)
                if label in ("skill", "lists"):
                    tokens = ("Existing subdirectories", "are shared read-only")
                    if label == "lists":
                        tokens += (".tmp", "mv -Tn", "test ! -e", "mkdir envs/<name>", "final path", "rm -rf envs/<name>")
                    else:
                        tokens += ("lists.md#where-files-go",)
                    self.assertRegex(text, r"never (?:modify, delete, or )?overwrite an existing directory")
                    self.assertNotIn("public read-only", text.lower())
                for token in tokens:
                    self.assertIn(token, text)
        all_files = {
            **core_files,
            "colab": repo / "skills" / "lab-experiments" / "colab.md",
            "workbench_doc": repo / "docs" / "workbench.md",
        }
        for label, path in all_files.items():
            text = path.read_text(encoding="utf-8")
            with self.subTest(no_bare_mv=label):
                self.assertNotIn("mv foo.tmp foo", text)
                self.assertNotIn("mv <名称>.tmp <名称>", text)
                self.assertIsNone(bare_mv_re.search(text))

    def test_skill_shared_disk_anti_burst_rules(self):
        repo = Path(__file__).resolve().parent.parent
        skill = (repo / "skills" / "lab-experiments" / "SKILL.md").read_text(encoding="utf-8")
        lists = (repo / "skills" / "lab-experiments" / "lists.md").read_text(encoding="utf-8")
        alerts = (repo / "skills" / "lab-experiments" / "alerts.md").read_text(encoding="utf-8")
        for text in (skill, lists, alerts):
            for tok in ("trace.csv", ".log", "results/", ".csv.gz", ".parquet", ".json.gz", "基线"):
                self.assertIn(tok, text)
        for tok in ("open-source pretrained base weights", "labmon project init", "$LABMON_SCRATCH", "15%", "disk_person:"):
            self.assertIn(tok, skill)
        for tok in ("open-source pretrained base weights", "$LABMON_SCRATCH", "15%"):
            self.assertIn(tok, lists)
        for tok in ("disk:<project>", "disk_person:<project>", "bigwrite:", "labmon disk --me", "$LABMON_SCRATCH", "never ignore these alerts"):
            self.assertIn(tok, alerts)


class MemberSharedProjectStorageTest(_DiskFixture, MediumTest):
    """#1195：非单人 data_root 共享盘项目根发现、跨目录个人 burst:<本人> 同步至活跃项目会话与边界隔离。"""

    def setUp(self):
        super().setUp()
        DK._VIEW_CACHE.clear()
        self.addCleanup(DK._VIEW_CACHE.clear)
        self.hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/labmon"\n\n'
            '[[hosts]]\nid = "loc1"\nssh = "u@192.0.2.11"\nstandalone = true\ndata_root = "/local/work"\nworker_home = "/local/wk"\n',
            encoding="utf-8",
        )
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}, "CHARLIE": {}})

    def _add_users_and_projects(self):
        from labmon import projects as PJ
        from tests.fixtures import add_account
        add_account("boss", "admin", person="BOSS")
        add_account("alice", "user", person="ALICE")
        add_account("bob", "user", person="BOB")
        PJ.put_config("alice_p", 'id = "alice_p"\ntitle = "Alice Proj"\n', owner="alice")
        PJ.put_config("bob_p", 'id = "bob_p"\ntitle = "Bob Proj"\n', owner="bob")
        PJ.put_config("bob_local", 'id = "bob_local"\ntitle = "Bob Local"\n', owner="bob")

    def test_shared_project_root_normalization(self):
        self.assertEqual(DK.shared_project_root("/r/bob/projects/p1", "/r"), "/r/bob/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/bob/projects/p1/sub/q", "/r"), "/r/bob/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/users/bob/projects/p1/run", "/r"), "/r/users/bob/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/projects/p1/run", "/r"), "/r/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/team/bob/projects/p1", "/r"), "/r/team/bob/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/team/bob/projects/p1/runs/exp1", "/r"), "/r/team/bob/projects/p1")
        self.assertEqual(DK.shared_project_root("/r/dept/team/bob/projects/p2/queues", "/r"), "/r/dept/team/bob/projects/p2")
        self.assertEqual(DK.shared_project_root("/r/team/bob/p1", "/r"), "/r/team/bob/p1")
        self.assertEqual(DK.shared_project_root("/r/bob/exp1/run", "/r"), "/r/bob/exp1/run")
        self.assertEqual(DK.shared_project_root("/r/team/bob/p1/queues", "/r", prefixes=("/r/team/{user}",)), "/r/team/bob/p1")
        self.assertIsNone(DK.shared_project_root("/r/team/bob", "/r", prefixes=("/r/team/{user}",)))
        self.assertEqual(DK.shared_project_root("/r/projects/bob/projects/p1/runs", "/r", prefixes=("/r/projects/{user}",)), "/r/projects/bob/projects/p1")
        self.assertIsNone(DK.shared_project_root("/r/projects/bob", "/r", prefixes=("/r/projects/{user}",)))
        # 纯通配 1 级前缀 /r/{user} 不得吞并多层未知路径
        self.assertEqual(DK.shared_project_root("/r/team/bob/p1", "/r", prefixes=("/r/{user}",)), "/r/team/bob/p1")
        for bad in ("/r", "/r/bob", "/r/bob/projects", "/r/team/bob/projects", "/r/projects", "/r/users/bob", "/r/users/bob/projects", "/r/users/projects/p1", "/local/bob/projects/p1", "/r/../etc/p1"):
            self.assertIsNone(DK.shared_project_root(bad, "/r"), bad)

    def test_registered_roots_override_truncated_worker_directory(self):
        from tests.fixtures import host_entry

        t = 1_800_000_000
        roots = {"p1": "/r/alice/projects/p1", "p2": "/r/alice/projects/p2", "p3": "/r/alice/p3"}
        units = {root + "/out": _unit(i, t) for i, root in enumerate(roots.values(), 1)}
        units["/r/alice/other"] = _unit(10, t)
        DK.absorb("1\n" + json.dumps(dict(root="/r", host="h1", t=t, listed=t, units=units)), t)
        queues = [dict(project=pid, root=root + "/jobs", jobs="q.txt") for pid, root in roots.items()]
        regs = [dict(host="h1", state="active", queues=queues)]
        # 滚动升级时，尚未刷新的 worker 快照可能把整个人的目录记在最后一个项目上。
        st = dict(t=t, storage=dict(projects={"/r/alice": "p2"}), info=dict(disk=[dict(path="/r", free=200, total=1000)]))
        entry = host_entry(CF.active_hosts()[0], st, now=t, pool_map={})
        view, _ = DK.update([entry], t, {"servers": []}, regs=regs)
        for i, (pid, root) in enumerate(roots.items(), 1):
            project = DK.project_storage(pid, dict(disk=view, hosts=[entry], regs=regs))
            self.assertEqual(project["roots"], [root])
            self.assertEqual(project["b"], i * GIB)

    def test_member_project_matched_via_regs_and_triggers_disk_and_bigwrite(self):
        from labmon import collect as C
        from labmon import store as DB
        self._add_users_and_projects()
        t0, t1 = 1_800_000_000, 1_800_003_600
        bp = "/r/bob/projects/bob_p"
        DK.absorb("1\n" + json.dumps({"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": ["/r/bob/projects", bp],
                                      "units": {f"{bp}/runs": _unit(5, t0), "/r/alice/projects/alice_p": _unit(10, t0)}}), t0)
        DB.keep_usage("h1", [{"t": t0 + 2400, "s": t0 + 100, "n": "j_bob", "p": "bob_p", "root": f"{bp}/run", "queue": "q.txt", "st": "done"}],
                      keep_s=30 * 86400, t=t0 + 2400)
        DK.absorb("2\n" + json.dumps({"root": "/r", "host": "h1", "t": t1, "listed": t1, "split": ["/r/bob/projects", bp],
                                      "units": {f"{bp}/runs": _unit(40, t1), "/r/alice/projects/alice_p": _unit(10, t1)}}), t1)
        # worker storage.projects 仅含管理员目录（复现线上单人 data_root 缺口），成员项目经 regs 补齐
        hosts = [{"id": "h1", "status": {"t": t1, "info": {"disk": [{"path": "/r/alice", "free": 200, "total": 1000}]},
                                         "storage": {"projects": {"/r/alice/projects/alice_p": "alice_p"}}, "running": []}}]
        regs = [{"host": "pool:gpu", "state": "pool", "standalone": False, "queues": [{"project": "bob_p", "root": f"{bp}/run", "jobs": "q.txt"}]}]
        v, _ = DK.update(hosts, t1, {"servers": [], "disk": {"burst_gb": 20}}, regs=regs)
        snap_g = {"generated": t1, "disk": v, "hosts": hosts, "regs": regs}
        st = DK.project_storage("bob_p", snap_g)
        self.assertEqual(st["roots"], [bp])
        self.assertEqual((round(st["b"] / GIB), round(st["d24"] / GIB), st["burst"]), (40, 35, True))
        self.assertEqual(len(st["jobs"]), 1)
        self.assertTrue(st["jobs"][0]["big"])
        psnap = {"alerts": [], "no_work_since": None}
        C._storage({"id": "bob_p"}, psnap, snap_g, t1 + 60)
        keys = {a["key"]: a for a in psnap["alerts"]}
        self.assertIn("disk:bob_p", keys)
        self.assertTrue(any(k.startswith("bigwrite:") for k in keys))
        # 单项目已触发 disk: 时绝不重复报 disk_person:
        self.assertNotIn("disk_person:bob_p", keys)

    def test_index_structure_matches_owner_and_blocks_cross_user_leak(self):
        self._add_users_and_projects()
        t0 = 1_800_010_000
        ix = {"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": ["/r/bob/projects", "/r/charlie/projects"],
              "units": {"/r/bob/projects/bob_p/ckpts": _unit(40, t0), "/r/charlie/projects/bob_p/ckpts": _unit(90, t0)}}
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]},
                                         "storage": {"projects": {}}, "running": []}}]
        v, _ = DK.update(hosts, t0, {"servers": [], "disk": {}})
        st = DK.project_storage("bob_p", {"generated": t0, "disk": v, "hosts": hosts, "regs": []})
        self.assertEqual(st["roots"], ["/r/bob/projects/bob_p"])
        self.assertEqual(round(st["b"] / GIB), 40)
        self.assertNotIn("charlie", json.dumps(st, ensure_ascii=False))

    def test_person_burst_syncs_to_active_shared_project_only_and_keeps_records_perm(self):
        from labmon import api as API
        from labmon import collect as C
        from labmon import projects as PJ
        from labmon import waits as WT
        self._add_users_and_projects()
        t0, t1 = 1_800_020_000, 1_800_023_600
        bp, ap = "/r/bob/projects/bob_p", "/r/alice/projects/alice_p"
        DK.absorb("1\n" + json.dumps({"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
                                      "units": {"/r/bob/hf_cache": _unit(10, t0), bp: _unit(2, t0), ap: _unit(2, t0)}}), t0)
        DK.absorb("2\n" + json.dumps({"root": "/r", "host": "h1", "t": t1, "listed": t1, "split": [],
                                      "units": {"/r/bob/hf_cache": _unit(60, t1), bp: _unit(2, t1), ap: _unit(2, t1)}}), t1)
        hosts = [{"id": "h1", "status": {"t": t1, "info": {"disk": [{"path": "/r/alice", "free": 200, "total": 1000}]},
                                         "storage": {"projects": {ap: "alice_p"}}, "running": []}}]
        regs = [
            {"host": "pool:gpu", "state": "pool", "standalone": False, "queues": [{"project": "bob_p", "root": bp, "jobs": "q.txt"}]},
            {"host": "loc1", "state": "active", "standalone": True, "queues": [{"project": "bob_local", "root": "/local/work/projects/bob_local", "jobs": "q.txt"}]},
        ]
        v, _ = DK.update(hosts, t1, {"servers": [], "disk": {"burst_gb": 30}}, regs=regs)
        snap_g = {"generated": t1, "disk": v, "hosts": hosts, "regs": regs}
        # 1. Bob 活跃共享盘项目：单项目未超线，收到去重 to="agent" 的 disk_person:bob_p，且 status/wait 可见
        p_act = {"id": "bob_p", "title": "Bob Proj", "generated": t1, "hosts": [], "lanes": [], "jobs": [], "groups": [], "alerts": [], "no_work_since": None}
        C._storage({"id": "bob_p"}, p_act, snap_g, t1 + 60)
        by_k = {a["key"]: a for a in p_act["alerts"]}
        self.assertIn("disk_person:bob_p", by_k)
        self.assertEqual(by_k["disk_person:bob_p"]["to"], "agent")
        self.assertEqual(C.user_alerts(p_act["alerts"]), [])
        for tok in ("+50 GiB", "200 GiB", "$LABMON_CACHE", "$LABMON_SCRATCH", "先问用户"):
            self.assertIn(tok, by_k["disk_person:bob_p"]["msg"])
        save_json(PJ.out_dir("bob_p") / "snapshot.json", p_act)
        self.assertIn("[disk_person:bob_p]", API.status("bob_p", now=t1 + 60)["out"])
        w_cfg = PJ.load_cfg("bob_p")
        w_sf = PJ.out_dir("bob_p") / "wait_state.json"
        self.assertIn("disk_person:bob_p", WT.wait_check(w_cfg, PJ.out_dir("bob_p"), w_sf))
        self.assertEqual(WT.wait_check(w_cfg, PJ.out_dir("bob_p"), w_sf), {})
        # 2. 空闲项目、非共享盘项目、他人项目均不触发；记录页 FLEET_CATS 权限不变
        for pid, nw in (("bob_p", t1 - 60), ("bob_local", None), ("alice_p", None)):
            ps = {"alerts": [], "no_work_since": nw}
            C._storage({"id": pid}, ps, snap_g, t1 + 60)
            self.assertFalse(any(a["key"].startswith("disk_person:") for a in ps["alerts"]), (pid, nw))
        self.assertIn("disk", U.FLEET_CATS)
        bob_id = U.Ident("bob", "user", frozenset({"read"}), "token", "k")
        self.assertFalse(U.visible(bob_id, U.Access(set(), set(), set()))({"kind": "disk", "who": "BOB", "msg": "BOB 共享盘暴涨"}))

    def test_index_owner_collision_blocks_account_name_matching_other_person(self):
        """P2 #1 回归：账号名 alice 绑定 person=BOB 且名单含 ALICE/BOB 时，绝不把 /r/alice/projects/demo 误关联到 demo。"""
        from labmon import projects as PJ
        from tests.fixtures import add_account
        add_account("boss", "admin", person="BOSS")
        add_account("alice", "user", person="BOB")
        PJ.put_config("demo", 'id = "demo"\ntitle = "Demo"\n', owner="alice")
        t0 = 1_800_030_000
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]},
                                         "storage": {"projects": {}}, "running": []}}]
        ix_only_alice = {"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": ["/r/alice/projects"],
                         "units": {"/r/alice/projects/demo/runs": _unit(90, t0)}}
        DK.absorb("1\n" + json.dumps(ix_only_alice), t0)
        v1, _ = DK.update(hosts, t0, {"servers": [], "disk": {}})
        st1 = DK.project_storage("demo", {"generated": t0, "disk": v1, "hosts": hosts, "regs": []})
        self.assertEqual((st1["roots"], st1["b"]), ([], 0))
        self.assertEqual(DK.person_disk_dir("alice", "BOB", snap={"disk": v1}, root="/r"), "bob")
        ix_both = {"root": "/r", "host": "h1", "t": t0 + 60, "listed": t0 + 60, "split": ["/r/alice/projects", "/r/bob/projects"],
                   "units": {"/r/alice/projects/demo/runs": _unit(90, t0 + 60), "/r/bob/projects/demo/runs": _unit(20, t0 + 60)}}
        DK.absorb("2\n" + json.dumps(ix_both), t0 + 60)
        v2, _ = DK.update(hosts, t0 + 60, {"servers": [], "disk": {}})
        st2 = DK.project_storage("demo", {"generated": t0 + 60, "disk": v2, "hosts": hosts, "regs": []})
        self.assertEqual(st2["roots"], ["/r/bob/projects/demo"])
        self.assertEqual(round(st2["b"] / GIB), 20)
        self.assertNotIn("/r/alice", json.dumps(st2, ensure_ascii=False))
        with mock.patch.object(DK, "snapshot", return_value={"disk": v2}):
            self.assertEqual(DK.person_disk_dir("alice", "BOB", root="/r"), "bob")
            self.assertEqual(DK.disk_dir_relation("/r/alice/projects/demo", "/r", "alice", "BOB"), "other")
            self.assertEqual(DK.disk_dir_relation("/r/bob/projects/demo", "/r", "alice", "BOB"), "self")

    def test_index_discovers_explicit_owner_override_on_default_public_dir(self):
        """P2 #2 回归：owners.json 将默认公共目录 envs 显式覆盖给 BOB 时，仅靠扫描索引即可发现 /r/envs/projects/bob_p。"""
        self._add_users_and_projects()
        DK.set_owner("envs", "BOB")
        DK.set_owner("datasets", "datasets")
        t0 = 1_800_040_000
        ix = {"root": "/r", "host": "h1", "t": t0, "listed": t0,
              "split": ["/r/envs/projects", "/r/weights/projects", "/r/datasets/projects"],
              "units": {
                  "/r/envs/projects/bob_p/runs": _unit(35, t0),
                  "/r/weights/projects/bob_p/runs": _unit(50, t0),
                  "/r/datasets/projects/bob_p/runs": _unit(45, t0),
              }}
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]},
                                         "storage": {"projects": {}}, "running": []}}]
        v, _ = DK.update(hosts, t0, {"servers": [], "disk": {}})
        st = DK.project_storage("bob_p", {"generated": t0, "disk": v, "hosts": hosts, "regs": []})
        self.assertEqual(st["roots"], ["/r/envs/projects/bob_p"])
        self.assertEqual(round(st["b"] / GIB), 35)

    def test_fallback_queues_exclude_standalone_and_ephemeral_hosts(self):
        """P2 #3 回归：project_storage 配置队列回退先按主机能力排除独立机与临时机，同名本地路径不进共享盘 roots 也不触发 disk_person:。"""
        from labmon import collect as C
        from labmon import projects as PJ
        self._add_users_and_projects()
        PJ.put_config("bob_eph", 'id = "bob_eph"\ntitle = "Bob Eph"\n', owner="bob")
        t0, t1 = 1_800_050_000, 1_800_053_600
        DK.absorb("1\n" + json.dumps({"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
                                      "units": {"/r/bob/hf_cache": _unit(10, t0)}}), t0)
        DK.absorb("2\n" + json.dumps({"root": "/r", "host": "h1", "t": t1, "listed": t1, "split": [],
                                      "units": {"/r/bob/hf_cache": _unit(60, t1)}}), t1)
        hosts = [
            {"id": "h1", "status": {"t": t1, "info": {"disk": [{"path": "/r/alice", "free": 200, "total": 1000}]},
                                    "storage": {"projects": {}}, "running": []}},
            {"id": "eph-1", "ephemeral": True, "status": {"t": t1}},
        ]
        v, _ = DK.update(hosts, t1, {"servers": [], "disk": {"burst_gb": 30}}, regs=[])
        snap_g = {"generated": t1, "disk": v, "hosts": hosts, "regs": []}
        # 1. 独立机 loc1 本地目录与共享盘路径同名：排除，不进 roots 且不报 disk_person:
        q_loc = [{"host": "loc1", "root": "/r/bob/projects/bob_local", "jobs": "q.txt"}]
        ps_loc = {"alerts": [], "no_work_since": None}
        C._storage({"id": "bob_local", "queues": q_loc}, ps_loc, snap_g, t1 + 60)
        self.assertEqual(ps_loc["storage"]["roots"], [])
        self.assertFalse(any(a["key"].startswith("disk_person:") for a in ps_loc["alerts"]))
        # 2. 临时实例（ephemeral 条目 / type=ephemeral / colab: 池）：均排除
        q_eph = [
            {"host": "eph-1", "root": "/r/bob/projects/bob_eph", "jobs": "q.txt"},
            {"host": "eph-gone", "type": "ephemeral", "root": "/r/bob/projects/bob_eph", "jobs": "q.txt"},
            {"host": "colab:bob", "root": "/r/bob/projects/bob_eph", "jobs": "q.txt"},
        ]
        ps_eph = {"alerts": [], "no_work_since": None}
        C._storage({"id": "bob_eph", "queues": q_eph}, ps_eph, snap_g, t1 + 60)
        self.assertEqual(ps_eph["storage"]["roots"], [])
        self.assertFalse(any(a["key"].startswith("disk_person:") for a in ps_eph["alerts"]))
        # 3. 共享盘主机 h1 与共有池 pool:gpu 队列回退仍正常识别共享盘根并同步 disk_person:
        for hid in ("h1", "pool:gpu"):
            ps_ok = {"alerts": [], "no_work_since": None}
            C._storage({"id": "bob_p", "queues": [{"host": hid, "root": "/r/bob/projects/bob_p", "jobs": "q.txt"}]},
                       ps_ok, snap_g, t1 + 60)
            self.assertEqual(ps_ok["storage"]["roots"], ["/r/bob/projects/bob_p"], hid)
            self.assertTrue(any(a["key"] == "disk_person:bob_p" for a in ps_ok["alerts"]), hid)

    def test_multilevel_user_root_prefix_isolates_projects_without_cross_counting(self):
        """第 2 轮 P2 回归：多层 user_root_prefix（/r/team/{user}）下 p1/p2 各得独立根与精确 10/20 GiB，绝不串算 30 GiB。"""
        self.hf.write_text(
            self.hf.read_text(encoding="utf-8")
            + '\n[pools.gpu]\nlabel = "GPU池"\nhosts = ["h1"]\nuser_root_prefix = "/r/team/{user}"\n',
            encoding="utf-8",
        )
        t0 = 1_800_060_000
        p1, p2 = "/r/team/bob/projects/p1", "/r/team/bob/projects/p2"
        p3, p4 = "/r/team/bob/p3", "/r/team/bob/p4"
        ix = {
            "root": "/r", "host": "h1", "t": t0, "listed": t0,
            "split": ["/r/team", "/r/team/bob", "/r/team/bob/projects", p1, p2, p3, p4],
            "units": {
                f"{p1}/runs": _unit(10, t0),
                f"{p2}/runs": _unit(20, t0),
                "/r/team/bob/other_cache": _unit(5, t0),
                f"{p3}/ckpts": _unit(7, t0),
                f"{p4}/ckpts": _unit(13, t0),
            },
        }
        DK.absorb("1\n" + json.dumps(ix), t0)
        hosts = [{"id": "h1", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]},
                                         "storage": {"projects": {}}, "running": []}}]
        regs = [{"host": "pool:gpu", "state": "pool", "standalone": False, "queues": [
            {"project": "p1", "root": f"{p1}/queues", "jobs": "q.txt"},
            {"project": "p2", "root": p2, "jobs": "q.txt"},
            {"project": "p3", "root": f"{p3}/queues", "jobs": "q.txt"},
            {"project": "p4", "root": f"{p4}/queues", "jobs": "q.txt"},
        ]}]
        # 1. 全局 _ours 路径：各项目独立根与精确字节，绝不截为 /r/team/bob 或混入相邻目录
        v, _ = DK.update(hosts, t0, {"servers": [], "disk": {}}, regs=regs)
        snap = {"generated": t0, "disk": v, "hosts": hosts, "regs": regs}
        for pid, root, want_gb in (("p1", p1, 10), ("p2", p2, 20), ("p3", p3, 7), ("p4", p4, 13)):
            st = DK.project_storage(pid, snap)
            self.assertEqual((st["roots"], round(st["b"] / GIB)), ([root], want_gb), pid)
        # 2. _fallback_project_storage 路径（ours 未收录时按配置 queues 回退）：同样独立精确，绝不串算 30 GiB
        v_empty, _ = DK.update(hosts, t0 + 60, {"servers": [], "disk": {}}, regs=[])
        snap_fb = {"generated": t0 + 60, "disk": v_empty, "hosts": hosts, "regs": []}
        for pid, qroot, root, want_gb in (("p1", f"{p1}/queues", p1, 10), ("p2", f"{p2}/runs", p2, 20)):
            st = DK.project_storage(pid, snap_fb, queues=[{"host": "pool:gpu", "root": qroot, "jobs": "q.txt"}])
            self.assertEqual((st["roots"], round(st["b"] / GIB)), ([root], want_gb), pid)


class StorageTreeTest(_DiskFixture, SmallTest):
    def test_scan_calls_and_children(self):
        import os
        from labmon.worker import disk as worker
        base = self.td / "projects"
        folder = base / "aurora"
        folder.mkdir(parents=True)
        f = folder / "train"
        f.write_bytes(b"x" * 1024)
        os.utime(f, (1, 1))
        for i in range(35):
            (base / str(i)).mkdir()
        scan, stats = os.scandir, os.stat
        calls = []

        class Entry:
            def __init__(self, item):
                self.path, self.name, self.item = item.path, item.name, item

            def stat(self, **kw):
                calls.append("stat")
                return self.item.stat(**kw)

        def listing(path):
            calls.append("list")
            return [Entry(e) for e in scan(path)]

        def run():
            calls.clear()
            with mock.patch.object(os, "scandir", listing), mock.patch.object(os, "stat", wraps=stats) as other:
                result = worker.scan_unit(str(base), 1800000000, lambda: None)
            return result, (calls.count("list"), calls.count("stat"), other.call_count)

        result, count = run()
        base = base.rename(self.td / "misc")
        plain, baseline = run()
        self.assertEqual(count, baseline)
        self.assertEqual(count[:2], (37, 37))
        self.assertEqual(result["b"], plain["b"])
        self.assertEqual((len(result["children"]), result["omitted"]), (32, 4))
        item = next(c for c in result["children"] if c["name"] == "aurora")
        self.assertEqual((item["n"], item["m"], item["cold"], item["is_dir"]), (1, 1, sum(result["age"][3:]), True))

    def test_tree_counts_and_growth(self):
        now = 1800000000
        units = [{"u": "mira/projects/aurora/.", "b": 3, "t": now},
                 {"u": "mira/projects/aurora/runs", "b": 7, "top": [["out", 6, now]], "t": now}]
        d = {"domain_id": "bay", "owners": [{"name": "mira", "person": True, "dirs": ["mira"], "units": units}]}
        tree = DK.storage_tree(d, now)
        by = {n["name"]: n for n in tree["nodes"].values()}
        for name in ("全盘", "mira", "projects", "aurora"):
            self.assertEqual(by[name]["b"], 10)
            self.assertIsNone(by[name]["d7"])
        self.assertEqual(by["本层文件"]["b"], 3)
        self.assertEqual(by["其余占用"]["b"], 1)
        units[:] = [{"u": "mira/projects", "b": 12, "t": now, "history_since": now - 86400, "d24": 5, "d7": 5,
                     "children": [dict(name="aurora", b=10, n=2, m=now, cold=3, is_dir=True)], "omitted": 1}]
        by = {n["name"]: n for n in DK.storage_tree(d, now)["nodes"].values()}
        self.assertEqual((by["全盘"]["b"], by["全盘"]["d24"], by["全盘"]["d7"]), (12, 5, None))
        self.assertEqual((by["aurora"]["cold"], by["aurora"]["n"]), (3, 2))
        self.assertIsNone(by["aurora"]["d24"])
        self.assertEqual((by["其余占用"]["b"], by["projects"]["coverage"]), (2, "partial"))

    def test_domains_with_identical_mounts(self):
        from labmon import overview as ov, state
        self.hf.write_text('[storage.bay]\nroot="/vol"\n[storage.cove]\nroot="/vol"\n' +
                           ''.join(f'[[hosts]]\nid="{hid}"\nssh="{hid}"\nstorage="{key}"\n'
                                   for hid, key in (("oak", "bay"), ("elm", "bay"), ("ash", "cove"))))
        now = 1800000000
        def entry(h, size, when):
            status = {"t": when, "info": {"disk": [{"total": 300, "free": 100, "path": "/vol"}]}}
            ix = {"root": "/vol", "host": h["id"], "t": when, "units": {"/vol/mira/projects": _unit(size, when)}}
            raw = (ov.SEP + "\n").join([json.dumps(status), "", "", "", "", "", f"{when}\n{json.dumps(ix)}"])
            return ov._host_entry(h, raw, None, False, None, state.state_dir(), when)
        a, b, c = CF.active_hosts()
        entry(a, 1, now - 86400)
        entry(c, 90, now - 86400)
        DK.set_limit("mira", 80, domain_id="cove")
        hosts = [entry(c, 91, now), entry(b, 2, now), entry(a, 2, now)]
        disk, _ = DK.update(hosts, now)
        self.assertEqual([d["domain_id"] for d in disk["domains"]], ["bay", "cove"])
        for d, total, over in zip(DK.shared_views(disk), (2, 91), (False, True)):
            self.assertEqual((d["owners"][0]["b"], d["d24"]), (total * GIB, GIB))
            self.assertEqual(d["owners"][0]["over"], over)
            self.assertFalse(any(r["key"].startswith("burst:") for r in d["alerts"]))
        self.assertEqual(DK.seen("bay"), now)
        self.assertEqual(DK.seen("cove"), now)
        self.hf.write_text(self.hf.read_text().replace('[storage.cove]', '[storage.cove]\nworker_home="/vol/envs"'))
        self.assertIn("envs", DK._worker_home_dirs("/vol", domain_id="cove"))
        self.assertNotIn("envs", DK._worker_home_dirs("/vol", domain_id="bay"))

    def test_legacy_history_and_config_reorder(self):
        now = 1800000000
        ix = dict(root="/vol", host="oak", t=now-86400, units={"/vol/mira/projects": _unit(2, now-86400)},
                  df=dict(total=100 * GIB, used=2 * GIB, free=98 * GIB, t=now))
        DK.absorb("1\n" + json.dumps(ix), now-86400)
        DK.set_limit("mira", 1)
        domains = '[storage.bay]\nroot="/vol"\n[storage.cove]\nroot="/vol"\n'
        a = '[[hosts]]\nid="oak"\nssh="oak"\nstorage="bay"\n'
        b = '[[hosts]]\nid="elm"\nssh="elm"\nstorage="cove"\n'
        self.hf.write_text(domains + b + a)
        ix.update(t=now, units={"/vol/mira/projects": _unit(3, now)})
        DK.absorb("2\n" + json.dumps(ix), now, "bay")
        self.hf.write_text(domains + a + b)
        d = DK.view(CF.active_hosts(), now)
        self.assertEqual((d["domain_id"], d["d24"]), ("bay", GIB))
        self.assertEqual(DK.settings(domain_id="bay")["limits"], {"mira": 1})
        self.assertEqual(DK.settings(domain_id="cove")["limits"], {})

    def test_pending_and_stale(self):
        now = 1800000000
        unit = dict(u="weights/halo-7b-v1", b=None)
        d = {"owners": [dict(name=DK.PUBLIC, public=True, units=[unit])], "sampled_at": now}
        def resource(when):
            return DK.storage_tree(d, when)["resources"][0]
        self.assertEqual(resource(now)["coverage"], "pending")
        unit.update(b=2, t=now, history_since=now-86000, d24=1)
        self.assertIsNone(resource(now+864)["d24"])
        self.assertEqual(resource(now+8*86400)["coverage"], "stale")

    def test_work_disk_public_summary(self):
        from labmon.worker import disk as worker
        from tests import fixtures
        self.hf.write_text('[[hosts]]\nid="oak"\nssh="oak"\nstandalone=true\ndata_root="/vol"\nworker_home="/vol/envs"\n')
        wd = worker.WorkDisk("oak", "/vol")
        wd.ix = {"t": 100, "units": {"/vol/" + u: _unit(1, 100)
                                    for u in ("envs/private", "datasets/orbit-v1", "archive/old", "weights/halo-7b-v1")}}
        with mock.patch.object(worker.os, "scandir", side_effect=AssertionError):
            work, _ = wd.summary()
        cfg = CF.active_hosts()[0]
        h = fixtures.host_entry(cfg, {"storage": {"work": work}})
        disk, _ = DK.update([h], 100)
        self.assertEqual(disk["domains"][0]["domain_id"], "local:oak")
        d = DK.local_view(disk["domains"][0], h, cfg, set())
        paths = {r["relative_path"] for r in DK.storage_tree(d, 100)["resources"]}
        self.assertEqual(paths, {"datasets/orbit-v1", "weights/halo-7b-v1"})

    def test_attach_offline_storage_privacy_and_immutability(self):
        now = 1800000000
        raw_disk = {
            "domain_id": "bay", "root": "/vol", "df": {"total": 100 * GIB, "used": 10 * GIB, "free": 90 * GIB, "t": now},
            "public_dirs": ["datasets", "weights", "envs", "labmon"], "owners_set": {}, "names": ["mira"],
            "owners": [
                {"name": "mira", "person": True, "dirs": ["mira"], "units": [{"u": "mira/p1", "b": 4 * GIB, "t": now}]},
                {"name": DK.PUBLIC, "public": True, "dirs": ["datasets", "labmon"],
                 "units": [{"u": "datasets/orbit-v1", "b": 2 * GIB, "t": now}, {"u": "labmon/hosts", "b": GIB, "t": now}]},
            ],
        }
        snap = {"generated": now, "hosts": [], "disk": raw_disk}
        full_snap = DK.attach_offline_storage(snap, now=now)
        self.assertNotIn("tree", raw_disk)
        self.assertNotIn("public_resources", raw_disk)
        self.assertTrue(any(c["kind"] == "misc" for c in full_snap["disk"]["tree"]["children"][full_snap["disk"]["tree"]["root"]]))
        self.assertEqual([r["relative_path"] for r in full_snap["disk"]["public_resources"]], ["datasets/orbit-v1"])

        # 用户裁剪视图（不含 owners_set / names，或显式 full=False）严禁导出 misc / labmon
        user_disk = {k: v for k, v in raw_disk.items() if k not in ("owners_set", "names")}
        user_snap = DK.attach_offline_storage({"generated": now, "hosts": [], "disk": user_disk}, now=now)
        nodes = user_snap["disk"]["tree"]["nodes"].values()
        self.assertFalse(any(n["kind"] == "misc" or "labmon" in n["name"] for n in nodes))
        self.assertEqual([r["relative_path"] for r in user_snap["disk"]["public_resources"]], ["datasets/orbit-v1"])

    def test_real_offline_export_includes_tree_and_public_resources(self):
        from labmon import collect as C
        now = 1800000000
        self.hf.write_text('[[hosts]]\nid="oak"\nssh="oak"\n')
        ix = dict(root="/vol", host="oak", t=now, df=dict(total=100 * GIB, used=10 * GIB, free=90 * GIB, t=now),
                  units={"/vol/mira/p1": _unit(3, now), "/vol/datasets/orbit-v1": _unit(2, now),
                         "/vol/weights/halo-7b": _unit(4, now), "/vol/labmon/state": _unit(1, now)})
        DK.absorb("1\n" + json.dumps(ix), now)
        real_disk = DK.view(CF.active_hosts(), now)
        self.assertIsNotNone(real_disk)
        snap = {"generated": now, "hosts": [], "colors": {}, "notices": [], "lan": True,
                "fleet": {}, "disk": real_disk, "pool": {}, "occ": {}, "sched": {}, "regs": [],
                "projects": [], "archived": [], "hostcheck": None, "server": None}
        out = self.td / "index.html"
        C.write_page("overview.html", snap, out)
        # 在线快照不被污染
        self.assertNotIn("tree", snap["disk"])
        self.assertNotIn("public_resources", snap["disk"])
        html = out.read_text(encoding="utf-8")
        raw = html.split('<script id="labmon-offline-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        embedded = json.loads(raw)
        self.assertIn("tree", embedded["disk"])
        rels = {r["relative_path"] for r in embedded["disk"]["public_resources"]}
        self.assertEqual(rels, {"datasets/orbit-v1", "weights/halo-7b"})


if __name__ == "__main__":
    unittest.main()
