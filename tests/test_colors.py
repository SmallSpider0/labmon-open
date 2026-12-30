"""时间线 24 色纯彩调色板、活跃优先占前 12 主色、旧灰迁移、防撞色与项目主色衔接单测。"""
from __future__ import annotations

import json
import tempfile
import threading
import urllib.request
from pathlib import Path

from labmon import collect as C
from labmon import config as K
from labmon import disk as DK
from labmon import overview as O
from labmon import projects as PJ
from labmon import users as U
from labmon.serve import Overview, Project, Server
from labmon.state import save_json, state_dir
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class TestColors(SmallTest):
    def test_palette_24_pure_colors_and_no_gray(self) -> None:
        self.assertEqual(len(K.PALETTE), 24)
        self.assertEqual(K.PRIMARY_PALETTE_SIZE, 12)
        self.assertEqual(
            K.PALETTE[:12],
            [
                "#2563EB", "#E86A17", "#7C4DFF", "#139C6E", "#D83A84", "#C8920A",
                "#0694B3", "#8D5524", "#B832C9", "#3B5298", "#E07A9A", "#6B8E23",
            ],
        )
        self.assertNotIn(K.LEGACY_GRAY_COLOR, [c.upper() for c in K.PALETTE])
        self.assertEqual(len({c.upper() for c in K.PALETTE}), 24)
        self.assertFalse(set(K.PALETTE) & set(K.LEGACY_PALETTE_MAP))
        for col in K.PALETTE:
            self.assertEqual(K.validate_project_color(col), col.upper())
            for bad_red in ("#DC2626", "#EF4444", "#E24B4A"):
                self.assertGreaterEqual(K.color_lab_distance(col, bad_red), 28.0, f"{col} 与警示红 {bad_red} 过近")
        # 前 12 黄金色两两 ΔE >= 26.6、前 8 色 >= 30.8；全 24 色两两 ΔE >= 23.0（高于 COLOR_NEAR_DE=20）
        for i, c1 in enumerate(K.PALETTE):
            for j in range(i + 1, len(K.PALETTE)):
                d = K.color_lab_distance(c1, K.PALETTE[j])
                self.assertGreaterEqual(d, 23.0, f"24 色近色对：[{i}]{c1} vs [{j}]{K.PALETTE[j]} dE={d:.1f}")
                if i < 12 and j < 12:
                    self.assertGreaterEqual(d, 26.6, f"前 12 色近色对：[{i}]{c1} vs [{j}]{K.PALETTE[j]} dE={d:.1f}")
                if i < 8 and j < 8:
                    self.assertGreaterEqual(d, 30.7, f"前 8 色近色对：[{i}]{c1} vs [{j}]{K.PALETTE[j]} dE={d:.1f}")

    def test_palette_matches_common_js_member_palette(self) -> None:
        import re
        js_path = Path(__file__).resolve().parent.parent / "labmon" / "common.js"
        text = js_path.read_text(encoding="utf-8")
        m = re.search(r"const MEMBER_PALETTE\s*=\s*\[(.*?)\];", text, re.S)
        self.assertIsNotNone(m, "common.js 必须声明 MEMBER_PALETTE")
        js_colors = [c.upper() for c in re.findall(r"#[0-9a-fA-F]{6}", m.group(1))]
        self.assertEqual(js_colors, [c.upper() for c in K.PALETTE])

    def test_resolve_person_colors_distinct_conflict_alias_and_whitelist(self) -> None:
        people_12 = [f"Mem{i:02d}" for i in range(1, 13)]
        existing = {"Mem01": "#1D9E75", "Mem02": "#139C6E", "Mem03": "#888780", "Mem04": "#D85A30", "公共": "#999999"}
        full = K.resolve_person_colors(people_12, people_12, existing_colors=existing)
        self.assertEqual(len(full), 12)
        # 旧色板 #1D9E75 迁移为新 #139C6E，Mem02 同色冲突自动迁入未用色；#D85A30 迁入新 #E86A17
        self.assertEqual(full["Mem01"], "#139C6E")
        self.assertNotEqual(full["Mem02"], "#139C6E")
        self.assertEqual(full["Mem04"], "#E86A17")
        self.assertNotEqual(full["Mem03"], K.LEGACY_GRAY_COLOR)
        self.assertEqual(len(set(full.values())), 12)
        # 严格按 visible_people 白名单裁剪，且与基线全集颜色一致、输入顺序无关
        sub = K.resolve_person_colors(reversed(people_12), ["Mem05", "Mem02"], existing_colors=existing)
        self.assertEqual(set(sub.keys()), {"Mem02", "Mem05"})
        self.assertEqual(sub["Mem02"], full["Mem02"])
        self.assertEqual(sub["Mem05"], full["Mem05"])
        # 别名（账号→人员）共享同色且不双占槽位；24 人内严格 0 碰撞
        aliased = K.resolve_person_colors(
            people_12, ["Mem01", "acct_m1", "Mem13"], existing_colors=existing, aliases={"acct_m1": "Mem01"}
        )
        self.assertEqual(aliased["acct_m1"], aliased["Mem01"])
        self.assertIn(aliased["Mem13"], K.PALETTE)

    def test_resolve_person_colors_active_priority_18_and_24_distinct(self) -> None:
        dormant = [f"A_Dorm{i:02d}" for i in range(1, 13)]
        active = [f"Z_Act{i:02d}" for i in range(1, 7)]
        people_18 = dormant + active
        primary = set(K.PALETTE[:12])
        # 历史落盘：字典序前 12 名休眠成员占满前 12 黄金色，6 名活跃成员或撞色或落在扩展色
        existing = {p: K.PALETTE[i] for i, p in enumerate(dormant)}
        existing[active[0]] = K.PALETTE[0]
        existing[active[1]] = K.PALETTE[12]
        res18 = K.resolve_person_colors(people_18, people_18, existing_colors=existing, priority_people=active)
        self.assertEqual(len(set(res18.values())), 18)
        act_cols = [res18[p] for p in active]
        self.assertEqual(len(set(act_cols)), 6)
        self.assertTrue(all(c in primary for c in act_cols), f"6 活跃成员应全部占据前 12 黄金色：{act_cols}")
        # 落盘后二次解析保持 100% 稳定不跳色
        res18_next = K.resolve_person_colors(people_18, people_18, existing_colors=res18, priority_people=active)
        self.assertEqual(res18_next, res18)
        # 24 人全组严格 0 碰撞
        people_24 = [f"P{i:02d}" for i in range(1, 25)]
        res24 = K.resolve_person_colors(people_24, people_24, priority_people=people_24[18:])
        self.assertEqual(len(set(res24.values())), 24)
        self.assertTrue(all(res24[p] in primary for p in people_24[18:]))

    def test_resolve_person_colors_over_24_only_dormant_reused(self) -> None:
        dormant = [f"A_Dorm{i:02d}" for i in range(1, 19)]
        active = [f"Z_Act{i:02d}" for i in range(1, 13)]
        people_30 = dormant + active
        primary = set(K.PALETTE[:12])
        ext = set(K.PALETTE[12:])
        existing = {p: K.PALETTE[i % 12] for i, p in enumerate(dormant)}
        res30 = K.resolve_person_colors(people_30, people_30, existing_colors=existing, priority_people=active)
        act_cols = {res30[p] for p in active}
        dorm_cols = {res30[p] for p in dormant}
        self.assertEqual(len(act_cols), 12)
        self.assertEqual(act_cols, primary)
        self.assertTrue(dorm_cols <= ext, f"超 24 人时休眠成员应仅复用扩展色，绝不撞活跃成员色：{dorm_cols & primary}")
        self.assertTrue(act_cols.isdisjoint(dorm_cols))
        # 若前 12 色仍有未占用空位，活跃成员优先避开休眠已有前 12 色以减少休眠成员跳色
        keep_res = K.resolve_person_colors(
            ["Dorm01", "Dorm02", "Act01"], ["Dorm01", "Dorm02", "Act01"],
            existing_colors={"Dorm01": K.PALETTE[0], "Dorm02": K.PALETTE[1]},
            priority_people=["Act01"],
        )
        self.assertEqual(keep_res["Dorm01"], K.PALETTE[0])
        self.assertEqual(keep_res["Dorm02"], K.PALETTE[1])
        self.assertEqual(keep_res["Act01"], K.PALETTE[2])

    def test_resolve_project_colors_anchors_owner_and_avoids_manual_and_near(self) -> None:
        # 手填自定义色保留并计入已占色，后续成员主色与默认项目色均主动避开手填色及其近色
        manual_col = "#2260E0"  # 接近 PALETTE[0] #2563EB（Lab dE < 10）
        people = ["Alice", "Bob", "Carol"]
        pcols = K.resolve_person_colors(people, people, reserved_colors=[manual_col])
        for nm, col in pcols.items():
            self.assertGreaterEqual(K.color_lab_distance(col, manual_col), K.COLOR_NEAR_DE, f"{nm} 应避开手填色近色")
        projs = [
            {"id": "p_manual", "color": manual_col},
            {"id": "p_alice_1", "color": None},
            {"id": "p_alice_2", "color": None},
            {"id": "p_bob_1", "color": None},
            {"id": "p_carol_1", "color": None},
            {"id": "p_unowned", "color": None},
        ]
        proj_people = {"p_alice_1": "Alice", "p_alice_2": "Alice", "p_bob_1": "Bob", "p_carol_1": "Carol"}
        res = K.resolve_project_colors(projs, pcols, project_people=proj_people)
        self.assertEqual(res["p_manual"], manual_col)
        # 每人首个默认色项目严格继承该人主色
        self.assertEqual(res["p_alice_1"], pcols["Alice"])
        self.assertEqual(res["p_bob_1"], pcols["Bob"])
        self.assertEqual(res["p_carol_1"], pcols["Carol"])
        # Alice 第 2 个项目与无主项目既不撞任何成员主色，也不与同屏项目撞色/近色
        all_active = [res[p["id"]] for p in projs]
        self.assertEqual(len(set(all_active)), len(projs))
        self.assertNotIn(res["p_alice_2"], pcols.values())
        self.assertNotIn(res["p_unowned"], pcols.values())
        for i, c1 in enumerate(all_active):
            for j in range(i + 1, len(all_active)):
                self.assertGreaterEqual(K.color_lab_distance(c1, all_active[j]), K.COLOR_NEAR_DE)

    def test_resolve_person_colors_canonical_person_never_aliased_to_other(self) -> None:
        # PR #1256 R1 Codex P2 回归：规范人员 Alice 与另一人账号 alice->Bob 忽略大小写重名时，绝不可把 Alice 转义成 Bob
        aliases = {"alice": "Bob", "other": "Alice"}
        pair = K.resolve_person_colors(["Alice", "Bob"], ["Alice", "Bob"], aliases=aliases)
        self.assertEqual(set(pair), {"Alice", "Bob"})
        self.assertNotEqual(pair["Alice"], pair["Bob"])
        # 共享盘 existing_colors["Alice"] 归规范人员 Alice，绝不误归给 Bob
        with_disk = K.resolve_person_colors(
            ["Alice", "Bob"], ["Alice", "Bob"], existing_colors={"Alice": "#139C6E"},
            aliases=aliases, visible_accounts=["alice", "other"],
        )
        self.assertEqual(with_disk["Alice"], "#139C6E")
        self.assertNotEqual(with_disk["Bob"], "#139C6E")
        self.assertEqual(with_disk["other"], with_disk["Alice"])
        self.assertEqual(with_disk["alice"], with_disk["Bob"])
        # 极端同名（规范人员就是全小写 alice，账号 alice 绑 Bob）：规范人员键永远优先，绝不被同名账号覆盖
        exact_same = K.resolve_person_colors(
            ["alice", "Bob"], ["alice", "Bob"], aliases={"alice": "Bob", "other": "alice"},
            visible_accounts=["alice", "other"],
        )
        self.assertNotEqual(exact_same["alice"], exact_same["Bob"])
        self.assertEqual(exact_same["other"], exact_same["alice"])
        # 同模式核查 resolve_project_colors：精确键 Alice 优先，不被小写账号键 alice 覆盖
        proj_res = K.resolve_project_colors(
            [{"id": "p_alice", "color": None}],
            {"Alice": with_disk["Alice"], "alice": with_disk["alice"]},
            project_people={"p_alice": "Alice"},
        )
        self.assertEqual(proj_res["p_alice"], with_disk["Alice"])

    def test_validate_project_color_valid_and_reject_gray(self) -> None:
        self.assertEqual(K.validate_project_color("#1d9e75"), "#1D9E75")
        self.assertEqual(K.validate_project_color("  #2563eb "), "#2563EB")
        for bad in ("", "red", "#fff", "#12345g", 123):
            with self.assertRaises(K.ConfigError):
                K.validate_project_color(bad)
        for gray in ("#888780", "#808080", "#7a807d", "#909a95", "#222524"):
            with self.assertRaises(K.ConfigError) as cm:
                K.validate_project_color(gray)
            self.assertIn("中性灰", str(cm.exception))

    def test_pick_color_migrates_legacy_gray_and_avoids_active_collision(self) -> None:
        colors = {"p_old": "#888780", "p_low": "#888780".lower(), "p_keep": "#1D9E75"}
        c1 = K.pick_color(colors, "p_old")
        self.assertNotEqual(c1.upper(), K.LEGACY_GRAY_COLOR)
        self.assertEqual(colors["p_keep"], "#1D9E75")
        c2 = K.pick_color(colors, "p_low")
        self.assertNotEqual(c2.upper(), K.LEGACY_GRAY_COLOR)
        self.assertNotEqual(c1, c2)
        # 12 色全部被历史项目用过时，优先挑活跃集合中出现次数最少的色（同次数按 PALETTE 顺序）
        hist = {f"h{i}": c for i, c in enumerate(K.PALETTE)}
        active_list = list(K.PALETTE[:3]) + [K.PALETTE[0]]
        picked = K.pick_color(hist, "p_new", active=active_list)
        self.assertEqual(picked, K.PALETTE[3])
        # 支持 Mapping 计数入参：除第 5 色计数为 0 外其余均 ≥ 1
        counts = {c: 2 for c in K.PALETTE}
        counts[K.PALETTE[5]] = 0
        self.assertEqual(K.pick_color(hist, "p_map", active=counts), K.PALETTE[5])

    def test_overview_sync_project_colors_custom_and_migrate(self) -> None:
        colors = {f"arch{i}": c for i, c in enumerate(K.PALETTE)}
        colors["p_gray"] = "#888780"
        colors["arch_gray"] = "#888780"
        projects = [
            {"id": "p_custom", "color": "#E05A6D"},
            {"id": "p_gray", "color": None},
            {"id": "p_new", "color": None},
        ]
        active_ids = O._sync_project_colors(colors, projects)
        self.assertEqual(active_ids, ["p_custom", "p_gray", "p_new"])
        self.assertEqual(colors["p_custom"], "#E05A6D")
        self.assertNotEqual(colors["p_gray"].upper(), K.LEGACY_GRAY_COLOR)
        self.assertNotEqual(colors["arch_gray"].upper(), K.LEGACY_GRAY_COLOR)
        # 三个活跃项目互不撞色
        self.assertEqual(len({colors["p_custom"], colors["p_gray"], colors["p_new"]}), 3)

    def test_collect_syncs_project_colors_after_first_disk_init_with_manual_color(self) -> None:
        root = fixtures.isolated(self, lan="on")
        t0 = 1_770_000_000
        gib = 2 ** 30
        save_json(root / "state" / "overview" / "fleet" / "people.json", {"Alice": {}, "Bob": {}})
        save_json(DK._f("index.json"), {
            "root": "/r", "t": t0,
            "df": {"total": 100 * gib, "free": 60 * gib, "used": 40 * gib, "t": t0},
            "units": {
                "Alice": {"b": 10 * gib, "n": 2, "m": t0, "age": [10 * gib, 0, 0, 0, 0], "t": t0, "s": 2},
                "Bob": {"b": 10 * gib, "n": 2, "m": t0, "age": [10 * gib, 0, 0, 0, 0], "t": t0, "s": 2},
            },
        })
        save_json(DK._f("owners.json"), {"owners": {"Alice": "Alice", "Bob": "Bob"}, "limits": {}})
        U.add("alice", "admin", "cli", person="Alice")
        U.add("bob", "user", "cli", person="Bob")
        PJ.put_config("p_alice", 'id = "p_alice"\n', owner="alice")
        PJ.put_config("p_bob", 'id = "p_bob"\n', owner="bob")
        projs = [
            {"id": "p_manual", "title": "手填蓝", "color": "#2563EB", "lanes": []},
            {"id": "p_alice", "title": "A实验", "color": None, "lanes": []},
            {"id": "p_bob", "title": "B实验", "color": None, "lanes": []},
        ]
        admin = U.Ident("alice", "admin", scopes=U.ROLE_SCOPES["admin"] | {U.ACCOUNT}, via="session", key="k")
        snap1 = O.collect(projs, use_ssh=False, write_html=False)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        uv1 = U.view(admin, snap1)
        vd1 = U.view_disk(admin, snap1)
        self.assertEqual(snap1["colors"]["p_manual"], "#2563EB")
        for person, pid in (("Alice", "p_alice"), ("Bob", "p_bob")):
            c = snap1["colors"][pid]
            self.assertNotEqual(c, "#2563EB")
            self.assertEqual(c, uv1["person_colors"][person])
            self.assertEqual(c, snap1["disk"]["colors"][person])
            self.assertEqual(c, vd1["colors"][person])
        self.assertNotEqual(snap1["colors"]["p_alice"], snap1["colors"]["p_bob"])
        # 下一轮采集与视图颜色必须保持 100% 稳定不跳变
        snap2 = O.collect(projs, use_ssh=False, write_html=False)
        assert snap2 is not None
        uv2 = U.view(admin, snap2)
        self.assertEqual(snap2["colors"], snap1["colors"])
        self.assertEqual(uv2["person_colors"]["Alice"], uv1["person_colors"]["Alice"])
        self.assertEqual(uv2["person_colors"]["Bob"], uv1["person_colors"]["Bob"])

    def test_collect_18_people_6_active_anchors_first_projects_and_syncs_disk(self) -> None:
        root = fixtures.isolated(self, lan="on")
        t0, gib = 1_770_000_000, 2 ** 30
        dormant = [f"A_Dorm{i:02d}" for i in range(1, 13)]
        active = [f"Z_Act{i:02d}" for i in range(1, 7)]
        all_people = dormant + active
        save_json(root / "state" / "overview" / "fleet" / "people.json", {p: {} for p in all_people})
        save_json(DK._f("index.json"), {
            "root": "/r", "t": t0,
            "df": {"total": 500 * gib, "free": 300 * gib, "used": 200 * gib, "t": t0},
            "units": {p: {"b": 5 * gib, "n": 1, "m": t0, "age": [5 * gib, 0, 0, 0, 0], "t": t0, "s": 1} for p in all_people},
        })
        save_json(DK._f("owners.json"), {"owners": {p: p for p in all_people}, "limits": {}})
        # 预置历史 12 色撞色落盘：12 名休眠者占前 12 色，6 名活跃者回绕撞色
        save_json(DK._f("state.json"), {"colors": {p: K.PALETTE[i % 12] for i, p in enumerate(all_people)}})
        U.add("boss", "admin", "cli", person=active[0])
        for idx, person in enumerate(active[1:], start=2):
            U.add(f"u_act{idx}", "user", "cli", person=person)
        projs = []
        for idx, person in enumerate(active, start=1):
            owner = "boss" if idx == 1 else f"u_act{idx}"
            pid = f"p_act{idx}"
            PJ.put_config(pid, f'id = "{pid}"\n', owner=owner)
            projs.append({"id": pid, "title": f"实验{idx}", "color": None, "lanes": []})
        admin = U.Ident("boss", "admin", scopes=U.ROLE_SCOPES["admin"] | {U.ACCOUNT}, via="session", key="k")
        snap1 = O.collect(projs, use_ssh=False, write_html=False)
        assert snap1 is not None
        av1 = U.view(admin, snap1)
        primary = set(K.PALETTE[:12])
        self.assertEqual(len({av1["person_colors"][p] for p in all_people}), 18)
        for idx, person in enumerate(active, start=1):
            col = av1["person_colors"][person]
            self.assertIn(col, primary)
            self.assertEqual(snap1["colors"][f"p_act{idx}"], col)
            self.assertEqual(snap1["disk"]["colors"][person], col)
        snap2 = O.collect(projs, use_ssh=False, write_html=False)
        assert snap2 is not None
        self.assertEqual(snap2["colors"], snap1["colors"])
        self.assertEqual(snap2["disk"]["colors"], snap1["disk"]["colors"])

    def test_collect_project_color_and_single_group_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "monitor.toml"
            # 顶层中性灰应被 load 拦截
            with self.assertRaises(K.ConfigError):
                K.load(p, text='id = "demo"\ncolor = "#888780"\n')
            # 单显式组未写 color → 沿用项目主色
            cfg1 = K.load(p, text='id = "demo"\ncolor = "#0F9D9A"\n[[groups]]\nid = "g1"\nprefix = "g1_"\n')
            snap1 = C.build(cfg1, {}, Path(td) / "out1", glob_snap={"colors": {"demo": "#378ADD"}})
            self.assertEqual(snap1["project_color"], "#0F9D9A")
            self.assertEqual(snap1["groups"][0]["color"], "#0F9D9A")
            # 单显式组显式写了 color → 保留组色
            cfg2 = K.load(p, text='id = "demo"\ncolor = "#0F9D9A"\n[[groups]]\nid = "g1"\nprefix = "g1_"\ncolor = "#D85A30"\n')
            snap2 = C.build(cfg2, {}, Path(td) / "out2", glob_snap={})
            self.assertEqual(snap2["groups"][0]["color"], "#D85A30")
            # 未写顶层 color 时回退 glob_snap["colors"][pid]，且单自动组沿用项目主色
            cfg3 = K.load(p, text='id = "demo"\n')
            snap3 = {"jobs": [{"id": "a_1", "group": "a_", "status": "done"}], "groups": [], "project_color": "#2563EB"}
            C._groups(cfg3, snap3, {}, {})
            self.assertEqual(snap3["groups"][0]["color"], "#2563EB")
            # 多组实验各自保留各自组色
            cfg4 = K.load(p, text='id = "demo"\ncolor = "#0F9D9A"\n[[groups]]\nid = "g1"\nprefix = "g1_"\n[[groups]]\nid = "g2"\nprefix = "g2_"\n')
            snap4 = C.build(cfg4, {}, Path(td) / "out4", glob_snap={})
            self.assertEqual([g["color"] for g in snap4["groups"]], [K.PALETTE[0], K.PALETTE[1]])

    def test_single_group_inherited_color_synced_and_explicit_purple(self) -> None:
        fixtures.isolated(self, lan="on")
        p = PJ.cfg_file("demo")
        p.parent.mkdir(parents=True)
        p.write_text('id = "demo"\ntitle = "示例"\ncolor = "#378ADD"\n[[groups]]\nid = "g1"\nlabel = "主实验"\nprefix = "g1_"\n', encoding="utf-8")
        proj = Project("demo")
        snap = C.build(proj.cfg, {}, p.parent / "out", glob_snap={})
        info = Overview.cfg_info(proj, snap=snap, glob={})
        self.assertEqual(snap["groups"][0]["color"], "#378ADD")
        self.assertEqual(info["groups"][0]["color"], "#378ADD")
        # 存在自动组共存（共 2 组）时，cfg_info 与快照一致不继承主色
        snap_two = {**snap, "groups": [snap["groups"][0], {"id": "auto_", "label": "auto_*", "color": "#1D9E75", "auto": True}]}
        self.assertEqual(Overview.cfg_info(proj, snap=snap_two, glob={})["groups"][0]["color"], K.PALETTE[0])
        # 修改无关字段或提交与继承色相同的颜色时，不会把继承色误写入 monitor.toml
        self.assertEqual(K.set_project(p, {"title": "新标题", "groups": [{"id": "g1", "label": "核心实验"}]}), ["标题 示例 → 新标题", "计划项 g1 改名 主实验 → 核心实验"])
        self.assertNotIn('color = "#378ADD"\n\n', p.read_text(encoding="utf-8"))
        self.assertTrue(K.load(p)["groups"][0].get("_color_default"))
        self.assertEqual(K.set_project(p, {"groups": [{"id": "g1", "label": "核心实验", "color": "#378add"}]}), [])
        self.assertTrue(K.load(p)["groups"][0].get("_color_default"))
        # 显式改为默认紫 #7F77DD 时必须写入 monitor.toml，重读后不再回退继承主色
        said = K.set_project(p, {"groups": [{"id": "g1", "label": "核心实验", "color": K.PALETTE[0]}]})
        self.assertEqual(said, [f"计划项 核心实验 换色 #378ADD → {K.PALETTE[0]}"])
        self.assertIn(f'color = "{K.PALETTE[0]}"', p.read_text(encoding="utf-8"))
        proj._reload()
        self.assertFalse(proj.cfg["groups"][0].get("_color_default"))
        snap_after = C.build(proj.cfg, {}, p.parent / "out", glob_snap={})
        self.assertEqual(snap_after["groups"][0]["color"], K.PALETTE[0])
        self.assertEqual(Overview.cfg_info(proj, snap=snap_after, glob={})["groups"][0]["color"], K.PALETTE[0])

    def test_set_project_compat_multi_group_and_auto_coexist(self) -> None:
        fixtures.isolated(self, lan="on")
        p = PJ.cfg_file("demo2")
        p.parent.mkdir(parents=True)
        # 1 个显式组 + 另有 1 个自动组（total_groups=2）时，该组当前色为 PALETTE[0]，可显式改成项目主色 #378ADD
        p.write_text('id = "demo2"\ncolor = "#378ADD"\n[[groups]]\nid = "g1"\nlabel = "主实验"\nprefix = "g1_"\n', encoding="utf-8")
        said = K.set_project(p, {"groups": [{"id": "g1", "label": "主实验", "color": "#378ADD"}]}, total_groups=2)
        self.assertEqual(said, [f"计划项 主实验 换色 {K.PALETTE[0]} → #378ADD"])
        self.assertFalse(K.load(p)["groups"][0].get("_color_default"))
        # 单组且项目主色本身就是 #7F77DD 时，提交 #7F77DD 保持无改动、不误固化
        p.write_text(f'id = "demo2"\ncolor = "{K.PALETTE[0]}"\n[[groups]]\nid = "g1"\nlabel = "主实验"\nprefix = "g1_"\n', encoding="utf-8")
        self.assertEqual(K.set_project(p, {"groups": [{"id": "g1", "label": "主实验", "color": K.PALETTE[0]}]}), [])
        self.assertTrue(K.load(p)["groups"][0].get("_color_default"))


class TestColorsRoute(MediumTest):
    def test_route_inherits_global_color_and_overrides_default_purple(self) -> None:
        fixtures.isolated(self, lan="on")
        p = PJ.cfg_file("pc_col")
        p.parent.mkdir(parents=True)
        p.write_text('id = "pc_col"\ntitle = "单组实验"\n[[groups]]\nid = "g1"\nlabel = "主实验"\nprefix = "g1_"\n', encoding="utf-8")
        save_json(state_dir() / "snapshot.json", {"colors": {"pc_col": "#378ADD"}})
        proj = Project("pc_col")
        srv = Server(("127.0.0.1", 0), [proj])
        fixtures.login(self)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        post = lambda b: json.loads(urllib.request.urlopen(fixtures.post_req(f"{base}/project/config", json.dumps(b).encode())).read())  # noqa: E731
        try:
            self.assertEqual(srv.overview.cfg_info(proj)["groups"][0]["color"], "#378ADD")
            self.assertEqual(post({"project": "pc_col", "set": {"title": "改标题"}})["msg"], "改了 pc_col 的 monitor.toml：标题 单组实验 → 改标题")
            self.assertTrue(K.load(p)["groups"][0].get("_color_default"))
            res = post({"project": "pc_col", "set": {"groups": [{"id": "g1", "label": "主实验", "color": K.PALETTE[0]}]}})
            self.assertIn(f"计划项 主实验 换色 #378ADD → {K.PALETTE[0]}", res["msg"])
            self.assertIn(f'color = "{K.PALETTE[0]}"', p.read_text(encoding="utf-8"))
            self.assertEqual(srv.overview.cfg_info(proj)["groups"][0]["color"], K.PALETTE[0])
            snap = C.build(proj.cfg, {}, p.parent / "out", glob_snap={"colors": {"pc_col": "#378ADD"}})
            self.assertEqual(snap["groups"][0]["color"], K.PALETTE[0])
        finally:
            srv.shutdown()
            srv.server_close()
