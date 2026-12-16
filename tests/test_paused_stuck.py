"""已被主动无期限暂停（pause）的项目不计入推演排不上假告警（#1200）。"""
from __future__ import annotations

import copy
import os
import tempfile
from pathlib import Path
from unittest import mock

from tests import fixtures  # noqa: F401
from tests.sizes import SmallTest  # noqa: E402
from labmon import collect as CO
from labmon import config as CF
from labmon import overview as OV
from labmon import projects as PJ
from labmon import users as U

NOW = 1.79e9
PAUSED_WHY = "领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）"
DEP_WHY = "agg_1 等的 fail_1 跑失败了"
BOSS = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k-boss")
AMY = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k-amy")


def _host(hid: str, *, lanes: list[dict], overrides: list[dict] | None = None,
          shared_lists: list[dict] | None = None, pool_id: str | None = "gpu") -> dict:
    st: dict = {"t": NOW, "plan": {"t": NOW, "lanes": lanes}, "overrides": overrides or []}
    if shared_lists is not None:
        st["shared_lists"] = shared_lists
    if pool_id:
        st["share"] = {"pool": pool_id}
    return {"id": hid, "label": hid, "worker_up": True, **({"pool_id": pool_id} if pool_id else {}), "status": st}


def _lane(pid: str, queue: str, stuck: str | None, *, shared: str | None = "gpu", stuck_dep: str | None = None) -> dict:
    return {"root": f"/data/{pid}", "queue": queue, "project": pid, "kind": "queue",
            "jobs": [], "stuck": stuck, "stuck_dep": stuck_dep, **({"shared": shared} if shared else {})}


class PausedNotStuckTest(SmallTest):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        cls.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(cls.td.name) / "state"),
            "LABMON_HOSTS": str(Path(cls.td.name) / "hosts.toml"),
        })
        cls.env.start()
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.1"\n\n'
            '[[hosts]]\nid = "h2"\nssh = "u@192.0.2.2"\n'
        )
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n')
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "项目 B"\n')

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.td.cleanup()

    def test_global_indefinite_pause_strips_plan_and_pool_stuck(self):
        """全主机无期限暂停的项目：剔除暂停 fallback 假 stuck，保留真实依赖/成组告警且不原地污染输入。"""
        h1 = _host("h1", lanes=[
            _lane("proj-a", "jobs/a.txt", PAUSED_WHY),
            _lane("proj-a", "jobs/dep.txt", DEP_WHY, stuck_dep="agg_1"),
            _lane("proj-b", "jobs/b.txt", PAUSED_WHY),
        ])
        pool = {"pools": [{"id": "gpu", "label": "共享池", "queue": {"items": [
            {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/a.txt", "stuck": PAUSED_WHY},
            {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/dep.txt", "stuck": DEP_WHY},
            {"project": "proj-b", "root": "/data/proj-b", "queue": "jobs/b.txt", "stuck": PAUSED_WHY},
        ]}}]}
        raw_h1 = copy.deepcopy(h1)
        out_hs, out_pool = OV.strip_paused_stuck([h1], sw={"pause": {"proj-a": None}}, pool_data=pool)
        self.assertEqual(h1, raw_h1)
        lanes = out_hs[0]["status"]["plan"]["lanes"]
        self.assertIsNone(lanes[0]["stuck"])
        self.assertEqual(lanes[1]["stuck"], DEP_WHY)
        self.assertEqual(lanes[2]["stuck"], PAUSED_WHY)
        assert out_pool is not None
        items = out_pool["pools"][0]["queue"]["items"]
        self.assertNotIn("stuck", items[0])
        self.assertEqual(items[1]["stuck"], DEP_WHY)
        self.assertEqual(items[2]["stuck"], PAUSED_WHY)

    def test_timed_pause_and_partial_host_pause_keep_stuck(self):
        """限时暂停（带 until）、单次暂停（once）与仅部分领清单主机暂停均保留告警不误删。"""
        sl = [{"pool": "gpu", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs/a.txt"}]
        h1 = _host("h1", lanes=[_lane("proj-a", "jobs/a.txt", PAUSED_WHY)],
                   overrides=[{"kind": "pause", "target": "proj-a", "until": None}], shared_lists=sl)
        h2 = _host("h2", lanes=[], overrides=[], shared_lists=sl)
        # 仅 h1 暂停、h2 未暂停：保留
        hs_part, _ = OV.strip_paused_stuck([h1, h2])
        self.assertEqual(hs_part[0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        # h1、h2 全部无期限暂停：剔除
        h2_paused = _host("h2", lanes=[], overrides=[{"kind": "pause", "target": "proj-a", "until": None}], shared_lists=sl)
        hs_all, _ = OV.strip_paused_stuck([h1, h2_paused])
        self.assertIsNone(hs_all[0]["status"]["plan"]["lanes"][0]["stuck"])
        # 带 until 的限时暂停或 once=True：保留
        hs_timed, _ = OV.strip_paused_stuck([h1, h2], sw={"pause": {"proj-a": NOW + 3600}})
        self.assertEqual(hs_timed[0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        h2_once = _host("h2", lanes=[], overrides=[{"kind": "pause", "target": "proj-a", "until": None, "once": True}], shared_lists=sl)
        hs_once, _ = OV.strip_paused_stuck([h1, h2_once])
        self.assertEqual(hs_once[0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)

    def test_users_view_filters_paused_stuck_for_admin_and_user(self):
        """users.view 管理员与普通用户两条路径均同步剔除无期限暂停假 stuck，保留真实告警。"""
        snap = {
            "generated": NOW,
            "hosts": [_host("h1", lanes=[
                _lane("proj-a", "jobs/a.txt", PAUSED_WHY),
                _lane("proj-a", "jobs/dep.txt", DEP_WHY, stuck_dep="agg_1"),
            ])],
            "projects": [{"id": "proj-a", "title": "项目 A"}],
            "sched": {"projects": [{"id": "proj-a", "paused": {"until": None, "hosts": None}}]},
            "pool": {"pools": [{"id": "gpu", "label": "共享池", "queue": {"items": [
                {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/a.txt", "stuck": PAUSED_WHY},
            ]}}]},
        }
        acc = U.Access({"proj-a"}, {"h1"}, {"h1"})
        for view in (U.view(BOSS, snap, lite=True), U.view(AMY, snap, acc, lite=True)):
            lanes = view["hosts"][0]["status"]["plan"]["lanes"]
            self.assertIsNone(lanes[0]["stuck"])
            self.assertEqual(lanes[1]["stuck"], DEP_WHY)
            if view.get("pool") and view["pool"].get("pools"):
                self.assertNotIn("stuck", view["pool"]["pools"][0]["queue"]["items"][0])

    def test_collect_apply_shared_view_clears_paused_stuck_only(self):
        """项目页共享车道已暂停时清空因暂停产生的假 stuck，保留真实依赖 stuck。"""
        q = {"id": "q1", "reg_shared": "gpu", "host": "pool:gpu"}
        sv_fake = {"up": True, "par": 1, "waiting": None, "dep": None, "head": None, "bad": {},
                   "cpu_wait": None, "stuck": PAUSED_WHY, "consumers": ["h1"], "cycles": []}
        lane_fake: dict = {"paused": "已暂停"}
        CO._apply_shared_view(q, lane_fake, [], sv_fake, {"id": "proj-a"}, {})
        self.assertIsNone(lane_fake["stuck"])
        lane_dep: dict = {"paused": "已暂停"}
        CO._apply_shared_view(q, lane_dep, [], {**sv_fake, "stuck": DEP_WHY}, {"id": "proj-a"}, {})
        self.assertEqual(lane_dep["stuck"], DEP_WHY)
