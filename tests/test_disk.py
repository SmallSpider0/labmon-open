"""共享盘默认公共资源与系统目录归属、显式覆盖、whose 与成员目录围栏单测（#912）。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from labmon import config as CF
from labmon import disk as DK
from labmon import queuectl as QCTL
from labmon import users as U
from labmon import workerctl as W
from labmon.state import save_json


GIB = 2 ** 30


def _unit(gb: float, t: int) -> dict:
    return {"b": int(gb * GIB), "n": 4, "m": t, "age": [int(gb * GIB), 0, 0, 0, 0], "t": t, "s": 2}


class DiskPublicDirsTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.hf = self.td / "hosts.toml"
        self.env_patch = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.td),
            "LABMON_HOSTS": str(self.hf),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self.env_patch.start()
        (self.td / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
        save_json(self.td / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}})

    def tearDown(self):
        self.env_patch.stop()
        self._td.cleanup()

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

    def test_default_public_classification_and_explicit_override_priority(self):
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

        # 普通用户投影严格屏蔽公共目录与 public_dirs
        priv = DK.person_storage("ALICE", {"disk": v}, user="alice")
        self.assertEqual([o["name"] for o in priv["owners"]], ["ALICE"])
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
        t0 = 1_800_000_000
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


if __name__ == "__main__":
    unittest.main()
