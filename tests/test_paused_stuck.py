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
          shared_lists: list[dict] | None = None, pool_id: str | None = "gpu",
          worker_up: bool = True, with_share: bool = False,
          shared_pools: list[str] | None = None,
          shared_scope: dict[str, list[str] | None] | None = None,
          lan_off: bool = False) -> dict:
    st: dict = {"t": NOW, "plan": {"t": NOW, "lanes": lanes}, "overrides": overrides or []}
    if shared_lists is not None:
        st["shared_lists"] = shared_lists
    if shared_pools is not None:
        st["shared_pools"] = shared_pools
    if shared_scope is not None:
        st["shared_scope"] = shared_scope
    if with_share:
        st["share"] = {"pool": pool_id, "weight": {}, "use": {}, "wait_cap_min": 30, "half_life_h": 24}
    elif pool_id:
        st["share"] = {"pool": pool_id}
    return {
        "id": hid, "label": hid, "worker_up": worker_up,
        **({"lan_off": True} if lan_off else {}),
        **({"pool_id": pool_id} if pool_id else {}),
        "status": st,
    }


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

    def test_real_sched_view_once_pause_not_treated_as_indefinite(self):
        """P2 #1：真实 sched_view() 为 once=True 生成 paused={until:None,hosts:[h],by:{}} 时，不误清 once 暂停的 stuck。"""
        sl = [{"pool": "gpu", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs/a.txt"}]
        h1 = _host("h1", lanes=[_lane("proj-a", "jobs/a.txt", PAUSED_WHY)],
                   overrides=[{"kind": "pause", "target": "proj-a", "until": None, "once": True}],
                   shared_lists=sl, with_share=True)
        h2 = _host("h2", lanes=[], overrides=[{"kind": "pause", "target": "proj-a", "until": NOW + 3600}],
                   shared_lists=sl, with_share=True)
        projs = [{"id": "proj-a", "title": "项目 A"}]
        sv_single = OV.sched_view([h1], projs, NOW, sw={"pause": {}}, people={"proj-a": None}, pool_map={}, fcfg={})
        assert sv_single is not None
        self.assertEqual(sv_single["projects"][0]["paused"], {"until": None, "hosts": ["h1"], "by": {}})
        # 即使目标主机未携带 overrides，仅凭真实 sched_view() 摘要也不应将 once 主机回填进无期限暂停
        h1_no_ovr = _host("h1", lanes=[_lane("proj-a", "jobs/a.txt", PAUSED_WHY)], overrides=[], shared_lists=sl, with_share=True)
        for hosts_arg in ([h1], [h1_no_ovr]):
            out_hs, _ = OV.strip_paused_stuck(hosts_arg, sched_data=sv_single)
            self.assertEqual(out_hs[0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        # 经过真实 U.view（管理员与普通用户）同样保留 once 暂停的 stuck
        snap = {"generated": NOW, "hosts": [h1], "projects": projs, "sched": sv_single,
                "pool": {"pools": [{"id": "gpu", "label": "共享池", "queue": {"items": [
                    {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/a.txt", "stuck": PAUSED_WHY},
                ]}}]}}
        acc = U.Access({"proj-a"}, {"h1"}, {"h1"})
        for view in (U.view(BOSS, snap, lite=True), U.view(AMY, snap, acc, lite=True)):
            self.assertEqual(view["hosts"][0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
            if view.get("pool") and view["pool"].get("pools"):
                self.assertEqual(view["pool"]["pools"][0]["queue"]["items"][0].get("stuck"), PAUSED_WHY)
        # 混合场景：h1 仅 once=True、h2 仅限时暂停，真实 sched_view 仍产出 until=None，但两者均不应误清
        sv_mix = OV.sched_view([h1, h2], projs, NOW, sw={"pause": {}}, people={"proj-a": None}, pool_map={}, fcfg={})
        assert sv_mix is not None
        self.assertIsNone(sv_mix["projects"][0]["paused"]["until"])
        out_mix, _ = OV.strip_paused_stuck([h1, h2], sched_data=sv_mix)
        self.assertEqual(out_mix[0]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)

    def test_same_project_distinct_lists_match_by_same_list_only(self):
        """P2 #2：同项目同池双清单（h1 领 a.txt 已无期限暂停、h2 领 b.txt 未暂停），仅按 same_list 精确匹配消费者。"""
        sl_a = [{"pool": "gpu", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs/a.txt"}]
        sl_b = [{"pool": "gpu", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs/b.txt"}]
        h1 = _host("h1", lanes=[_lane("proj-a", "./jobs/a.txt", PAUSED_WHY)],
                   overrides=[{"kind": "pause", "target": "proj-a", "until": None}],
                   shared_lists=sl_a, with_share=True)
        h2 = _host("h2", lanes=[_lane("proj-a", "jobs/b.txt", PAUSED_WHY)],
                   overrides=[], shared_lists=sl_b, with_share=True)
        pool = {"pools": [{"id": "gpu", "label": "共享池", "queue": {"items": [
            {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/a.txt", "stuck": PAUSED_WHY},
            {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/b.txt", "stuck": PAUSED_WHY},
        ]}}]}
        projs = [{"id": "proj-a", "title": "项目 A"}]
        sv = OV.sched_view([h1, h2], projs, NOW, sw={"pause": {}}, people={"proj-a": None}, pool_map={}, fcfg={})
        out_hs, out_pool = OV.strip_paused_stuck([h1, h2], sw={"pause": {}}, pool_data=pool)
        self.assertIsNone(out_hs[0]["status"]["plan"]["lanes"][0]["stuck"])
        self.assertEqual(out_hs[1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        assert out_pool is not None
        items = out_pool["pools"][0]["queue"]["items"]
        self.assertNotIn("stuck", items[0])
        self.assertEqual(items[1]["stuck"], PAUSED_WHY)
        # 经真实 sched_view + U.view 验证同口径
        snap = {"generated": NOW, "hosts": [h1, h2], "projects": projs, "sched": sv, "pool": pool}
        acc = U.Access({"proj-a"}, {"h1", "h2"}, {"h1", "h2"})
        for view in (U.view(BOSS, snap, lite=True), U.view(AMY, snap, acc, lite=True)):
            self.assertIsNone(view["hosts"][0]["status"]["plan"]["lanes"][0]["stuck"])
            self.assertEqual(view["hosts"][1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)

    def test_offline_stale_global_pause_does_not_suppress_online_stuck(self):
        """P2 #3：离线旧 worker 残留 global=True 且项目已恢复时，绝不重新声明全局暂停误清在线主机真实 stuck。"""
        sl = [{"pool": "gpu", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs/a.txt"}]
        h_off = _host("h1", lanes=[], overrides=[{"kind": "pause", "target": "proj-a", "until": None, "global": True}],
                      shared_lists=sl, worker_up=False, with_share=True)
        h_on = _host("h2", lanes=[_lane("proj-a", "jobs/a.txt", PAUSED_WHY)],
                     overrides=[], shared_lists=sl, worker_up=True, with_share=True)
        pool = {"pools": [{"id": "gpu", "label": "共享池", "queue": {"items": [
            {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs/a.txt", "stuck": PAUSED_WHY},
        ]}}]}
        # 路径 1：显式传入已恢复的 sw={"pause": {}}
        hs_sw, pool_sw = OV.strip_paused_stuck([h_off, h_on], sw={"pause": {}}, pool_data=pool)
        self.assertEqual(hs_sw[1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        assert pool_sw is not None
        self.assertEqual(pool_sw["pools"][0]["queue"]["items"][0]["stuck"], PAUSED_WHY)
        # 路径 2：未传 sw（如单用快照）也不得从 worker_up=False 主机提升 global_paused
        hs_nosw, pool_nosw = OV.strip_paused_stuck([h_off, h_on], pool_data=pool)
        self.assertEqual(hs_nosw[1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        assert pool_nosw is not None
        self.assertEqual(pool_nosw["pools"][0]["queue"]["items"][0]["stuck"], PAUSED_WHY)
        # 路径 3：真实 sched_view（已恢复）+ U.view 同样保留在线主机真实 stuck
        projs = [{"id": "proj-a", "title": "项目 A"}]
        sv = OV.sched_view([h_off, h_on], projs, NOW, sw={"pause": {}}, people={"proj-a": None}, pool_map={}, fcfg={})
        snap = {"generated": NOW, "hosts": [h_off, h_on], "projects": projs, "sched": sv, "pool": pool}
        acc = U.Access({"proj-a"}, {"h1", "h2"}, {"h1", "h2"})
        for view in (U.view(BOSS, snap, lite=True), U.view(AMY, snap, acc, lite=True)):
            self.assertEqual(view["hosts"][1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
            if view.get("pool") and view["pool"].get("pools"):
                self.assertEqual(view["pool"]["pools"][0]["queue"]["items"][0].get("stuck"), PAUSED_WHY)
        # 路径 4：lan_off=True 沿用的旧快照同样不得提升 global_paused
        h_lan_off = _host("h1", lanes=[], overrides=[{"kind": "pause", "target": "proj-a", "until": None, "global": True}],
                          shared_lists=sl, worker_up=True, lan_off=True, with_share=True)
        hs_lan, pool_lan = OV.strip_paused_stuck([h_lan_off, h_on], pool_data=pool)
        self.assertEqual(hs_lan[1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        assert pool_lan is not None
        self.assertEqual(pool_lan["pools"][0]["queue"]["items"][0]["stuck"], PAUSED_WHY)

    def test_distinct_pools_same_list_path_isolated_by_consumes(self):
        """R2 P2：双独立池消费相同清单绝对路径 /data/proj-a/jobs.txt 时，先限定消费池再匹配 same_list。"""
        sl_a = [{"pool": "pool-a", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs.txt"}]
        sl_b = [{"pool": "pool-b", "project": "proj-a", "root": "/data/proj-a", "jobs": "jobs.txt"}]
        h1 = _host("h1", lanes=[_lane("proj-a", "jobs.txt", PAUSED_WHY, shared="pool-a")],
                   overrides=[{"kind": "pause", "target": "proj-a", "until": None}],
                   shared_lists=sl_a, pool_id="pool-a", with_share=True,
                   shared_pools=["pool-a"], shared_scope={"pool-a": None})
        h2 = _host("h2", lanes=[_lane("proj-a", "jobs.txt", PAUSED_WHY, shared="pool-b")],
                   overrides=[], shared_lists=sl_b, pool_id="pool-b", with_share=True,
                   shared_pools=["pool-b"], shared_scope={"pool-b": None})
        pool = {"pools": [
            {"id": "pool-a", "label": "池 A", "queue": {"items": [
                {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs.txt", "stuck": PAUSED_WHY},
            ]}},
            {"id": "pool-b", "label": "池 B", "queue": {"items": [
                {"project": "proj-a", "root": "/data/proj-a", "queue": "jobs.txt", "stuck": PAUSED_WHY},
            ]}},
        ]}
        out_hs, out_pool = OV.strip_paused_stuck([h1, h2], sw={"pause": {}}, pool_data=pool)
        self.assertIsNone(out_hs[0]["status"]["plan"]["lanes"][0]["stuck"])
        self.assertEqual(out_hs[1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        assert out_pool is not None
        self.assertNotIn("stuck", out_pool["pools"][0]["queue"]["items"][0])
        self.assertEqual(out_pool["pools"][1]["queue"]["items"][0]["stuck"], PAUSED_WHY)
        # 经真实 sched_view + users.view（管理员与普通用户）验证同样严格按池隔离
        projs = [{"id": "proj-a", "title": "项目 A"}]
        sv = OV.sched_view([h1, h2], projs, NOW, sw={"pause": {}}, people={"proj-a": None}, pool_map={}, fcfg={})
        snap = {"generated": NOW, "hosts": [h1, h2], "projects": projs, "sched": sv, "pool": pool}
        acc = U.Access({"proj-a"}, {"h1", "h2"}, {"h1", "h2"})
        for view in (U.view(BOSS, snap, lite=True), U.view(AMY, snap, acc, lite=True)):
            self.assertIsNone(view["hosts"][0]["status"]["plan"]["lanes"][0]["stuck"])
            self.assertEqual(view["hosts"][1]["status"]["plan"]["lanes"][0]["stuck"], PAUSED_WHY)
        # 同主机借用仅领 pool-a 的 proj-b（consumes(st, "pool-a", "proj-a")=False）不阻挡 pool-a 清除 proj-a 假 stuck
        h2_borrow = _host("h2", lanes=[], overrides=[], shared_lists=sl_b, pool_id="pool-b",
                          shared_pools=["pool-a", "pool-b"], shared_scope={"pool-a": ["proj-b"], "pool-b": None})
        hs_b, _ = OV.strip_paused_stuck([h1, h2_borrow], sw={"pause": {}})
        self.assertIsNone(hs_b[0]["status"]["plan"]["lanes"][0]["stuck"])
