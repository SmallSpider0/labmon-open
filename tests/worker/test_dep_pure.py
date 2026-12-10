"""跨主机依赖纯函数收敛（概念 A/C/D）、probe.py 镜像等价与 deps_board v:1 线上格式回归测试（Part of #897 5①）。"""
from __future__ import annotations

import ast
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from labmon import collect, overview, probe, state, waits, worker
from labmon.worker import common as WC
from labmon.worker import deps as WD
from labmon.worker import ops as WOPS
from labmon.worker import pure as P
from tests.sizes import SmallTest


class DepPureConvergeTest(SmallTest):
    """worker.pure 依赖键提取、依赖对清洗、todo 车道过滤与旧实现清理校验。"""

    def test_dep_keys_table(self):
        cases = [
            ("dict_single_arg", ({"project": "pa", "deps": ["a", "pb/b"], "deps_any": ["c", "pc/d"]},),
             [("pa", "a", False), ("pb", "b", False), ("pa", "c", True), ("pc", "d", True)]),
            ("dict_project_override", ({"project": "old", "deps": ["a"], "deps_any": ["pb/b"]}, "pa"),
             [("pa", "a", False), ("pb", "b", True)]),
            ("dict_dedup_keep_order", ({"project": "pa", "deps": ["a", "b", "a", "pa/a"], "deps_any": ["a", "a", "c"]},),
             [("pa", "a", False), ("pa", "b", False), ("pa", "a", True), ("pa", "c", True)]),
            ("dict_empty_without_project", ({"name": "only"},), []),
            ("str_cmd_full", ("python t.py --after=fake # gpus=1 after=a,pb/x,a afterany=b,pb/sub/y,b", "pa"),
             [("pa", "a", False), ("pb", "x", False), ("pa", "b", True), ("pb", "sub/y", True)]),
            ("str_cmd_no_deps", ("python t.py # gpus=2 est_min=10", "pa"), []),
            ("invalid_src_none", (None, "pa"), []),
            ("invalid_src_list", (["a"], "pa"), []),
        ]
        for label, args, want in cases:
            with self.subTest(label):
                self.assertEqual(P.dep_keys(*args), want)

    def test_single_implementation_and_old_removed(self):
        self.assertIs(worker.dep_keys, P.dep_keys)
        self.assertIs(WD.dep_keys, P.dep_keys)
        self.assertIs(worker.clean_dep_pairs, P.clean_dep_pairs)
        self.assertIs(worker.filter_todo_lanes, P.filter_todo_lanes)
        self.assertFalse(hasattr(WOPS, "dep_keys_full"))
        self.assertFalse(hasattr(worker, "dep_keys_full"))
        self.assertFalse(hasattr(collect, "_cmd_deps"))

    def test_clean_dep_pairs_table(self):
        cases = [
            ("valid_mixed", [["pa", "a"], ("pb", "b"), ["pc", "c", "any"], [1, 2]],
             [["pa", "a"], ["pb", "b"], ["pc", "c"], ["1", "2"]]),
            ("filter_malformed", [["", "a"], ["pa", ""], [None, "a"], ["pa"], "ab", {"p": "a"}, 123, None, ["pa", "ok"]],
             [["pa", "ok"]]),
            ("tuple_input", (("pa", "a"), ("pb", "b")), [["pa", "a"], ["pb", "b"]]),
            ("empty_and_invalid_top", None, []),
            ("str_top_not_iterated", "ab", []),
            ("dict_top_ignored", {"a": "b"}, []),
        ]
        for label, raw, want in cases:
            with self.subTest(label):
                self.assertEqual(P.clean_dep_pairs(raw), want)

    def test_filter_todo_lanes_table(self):
        good1 = {"project": "pa", "jobs": ["a"]}
        good2 = {"project": "pb", "jobs": ["b", "c"], "deps": {"c": [["pb", "b"]]}}
        cases = [
            ("mixed_entries",
             [good1, {"project": "", "jobs": ["a"]}, {"project": "pa", "jobs": []},
              {"project": "pa"}, {"jobs": ["a"]}, "bad", None, 42, good2],
             [good1, good2]),
            ("tuple_input", (good1, {"project": "pa", "jobs": []}), [good1]),
            ("none_input", None, []),
            ("dict_input", {"project": "pa", "jobs": ["a"]}, []),
            ("str_input", "todo", []),
        ]
        for label, raw, want in cases:
            with self.subTest(label):
                self.assertEqual(P.filter_todo_lanes(raw), want)

    def test_collect_and_board_helpers_use_pure_convergence(self):
        now = 1700000000.0
        raw = {
            "jobs": [{"name": "j1", "est_min": 5.0, "cmd": "run # after=a,pb/b,a afterany=c,c"}],
            "marks": {"j1.done": now - 10}, "current": [], "log_tail": [],
        }
        _, jobs = collect.parse_gpu_queue(raw, now)
        work = {"ratios": {}, "susp": {}, "prog": {}, "segs": {}}
        j = dict(jobs[0], group="g", hold=False, lane="l1")
        collect._job_times(j, "l1", "pa", {}, work, [], now, "h1")
        self.assertEqual(j["deps"], [["pa", "a"], ["pb", "b"], ["pa", "c", "any"]])
        self.assertNotIn("_raw_deps", j)

        entry = {"id": "h1", "status": None, "stopped": False}
        prev = {
            "id": "h1", "stopped": False, "clock_skew": 0.0,
            "status": {"t": now - 30, "todo": [{"project": "", "jobs": ["x"]}, {"project": "pa", "jobs": ["j2"]}]},
        }
        overview._carry_dep_last(entry, prev, now)
        self.assertEqual(entry["dep_last"]["todo"], [{"project": "pa", "jobs": ["j2"]}])

    def test_waits_board_deps_snapshot_filters_todo_and_cleans_deps(self):
        now = 1700000100.0
        snap = {
            "generated": now,
            "hosts": [{
                "id": "h1", "host": "10.0.0.1", "standalone": True, "data_root": "/work",
                "clock_skew": 0.0,
                "status": {
                    "t": now - 10, "caps": [WC.DEPS_ANY_CAP],
                    "todo": [
                        {"project": "", "jobs": ["drop1"]},
                        {"project": "pa", "jobs": []},
                        "bad_item",
                        {
                            "project": "pa", "root": "/work/pa", "queue": "q.txt",
                            "jobs": ["j1", "j2"],
                            "deps": {"j2": [["pa", "j1"], ["", "bad"], "xy", ["pb", "u", "extra"]]},
                            "deps_any": {"j2": [["pb", "u"], [None, "z"]]},
                        },
                    ],
                },
            }],
        }
        with mock.patch.object(waits.DB, "query_usage", return_value=[]), \
             mock.patch.object(waits.PJ, "registered", return_value=[]):
            bd = waits.board_deps_snapshot(snap, ephemeral_recs=[], projects={"pa"}, t=now)
        self.assertEqual(len(bd["lanes"]), 1)
        self.assertEqual(bd["lanes"][0]["deps"], {"j2": [["pa", "j1"], ["pb", "u"]]})
        self.assertEqual(bd["lanes"][0]["deps_any"], {"j2": [["pb", "u"]]})
        self.assertIn(("pa", "j1"), bd["jobs"])
        self.assertNotIn(("", "drop1"), bd["jobs"])


class ProbeMirrorEquivalenceTest(SmallTest):
    """单文件 probe.py 的依赖常量、等待分级、窗口死锁文案、车道键与 worker.pure 逐项等价断言。"""

    def test_probe_constants_and_single_file_isolation(self):
        self.assertEqual(probe.DEAD_DEPS, P.DEAD_DEPS)
        self.assertEqual(probe.DEAD_DEPS, ("cycle", "failed", "missing"))
        self.assertEqual(probe.START_RE.pattern, P.LOG_START_RE.pattern)
        # 顶层绝不 import 本包或 worker.pure（保证单文件 SSH 下发零外部依赖）
        src = Path(probe.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
                self.assertFalse(any(n.startswith(("labmon", "worker")) for n in names), names)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertEqual(node.level, 0, f"顶层禁止相对导入: {mod}")
                self.assertFalse(mod.startswith(("labmon", "worker")), mod)
        self.assertNotIn("worker.pure", [
            f"{n.module or ''}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names
        ])

    def test_probe_par_win_deadlock_and_shared_wait_tier_mirror(self):
        agg = probe.aggregate_lane_waiting([
            {"dep": "cycle", "name": "j1", "why": f"阻塞：{P.PAR_WIN_DEADLOCK_MARK}"},
        ])
        self.assertTrue(agg["win_deadlock"])
        self.assertEqual(agg["dep"], "cycle")
        self.assertEqual(agg["cycles"], ["j1"])

        samples = [
            ("pos_norm", {"name": "a", "why": "等显存", "pos": {"n": 1}}),
            ("nopos_norm", {"name": "b", "why": "等显存"}),
            ("dep_wait", {"name": "c", "dep": "wait", "why": "等 x 跑完"}),
            ("held", {"name": "d", "held": "drain", "why": "主机 drain 中"}),
            ("miss", {"name": "e", "miss": ["f"], "why": "缺本地文件"}),
            ("why_nofit_1", {"name": "f", "why": "放不下：显存不足"}),
            ("why_nofit_2", {"name": "g", "why": "没有放得下的卡"}),
            ("why_nofit_3", {"name": "h", "why": "看不到 GPU"}),
            ("why_nofit_4", {"name": "i", "why": "本机无可用 GPU"}),
        ] + [(f"code_{c}", {"name": f"n_{c}", "code": c, "why": "规格不符"}) for c in sorted(P._NOFIT_CODES)]
        for i, (la, wa) in enumerate(samples):
            for lb, wb in samples[i + 1:]:
                if P.shared_wait_tier(wa) == P.shared_wait_tier(wb):
                    continue
                if wa.get("held") or wb.get("held"):
                    continue  # shared=True 隔离单机 held，由专项断言覆盖
                want_head = wa["name"] if P.shared_wait_tier(wa) < P.shared_wait_tier(wb) else wb["name"]
                got = probe.aggregate_lane_waiting([wb, wa], shared=True)
                with self.subTest(f"{la}_vs_{lb}"):
                    self.assertEqual(got["head"], want_head)

    def test_probe_worker_view_lane_key_matches_pure_same_list(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "proj")
            st_path = os.path.join(td, "status.json")
            variants = [
                (root, "jobs/q1.txt"),
                (root + os.sep, "./jobs/q1.txt"),
                (os.path.join(root, "sub"), os.path.join("..", "jobs", "q1.txt")),
                (os.path.join(root, "jobs"), "q1.txt"),
            ]
            base_q = {"root": variants[0][0], "jobs": variants[0][1]}
            for r2, j2 in variants:
                self.assertTrue(P.same_list(base_q, r2, j2))
            now = time.time()
            for idx, (vr, vj) in enumerate(variants):
                st = {
                    "t": now,
                    "queues": [{"root": variants[0][0], "jobs": variants[0][1], "par": 2, "dur": {}}],
                    "plan": {"lanes": [{"root": vr, "queue": vj, "jobs": [{"name": f"j{idx}", "t0": now}]}]},
                    "waiting": [{"root": vr, "queue": vj, "name": f"w{idx}", "why": "等显存"}],
                }
                state.write_atomic(Path(st_path), json.dumps(st))
                wv = probe.worker_view(st_path, 180)
                self.assertEqual(len(wv), 1)
                entry = next(iter(wv.values()))
                with self.subTest(f"variant_{idx}"):
                    self.assertIn(f"j{idx}", entry["plan"])
                    self.assertEqual(entry["head"], f"w{idx}")

    def test_probe_time_parsers_match_pure(self):
        for tok in ("t1700000000", "t999999999", "a1", "bad", ""):
            with self.subTest(tok=tok):
                self.assertEqual(probe._parse_epoch_tok(tok), P.parse_epoch_tok(tok))
        for ts in ("2026-12-09 10:20:30+08:00", "2026-12-09T10:20:30Z", "2026-12-09 10:20:30-0500", "invalid"):
            with self.subTest(ts=ts):
                self.assertEqual(probe._parse_ts(ts), P.parse_iso_time(ts))


class DepsBoardWireRegressionTest(SmallTest):
    """线上 deps_board v:1 wire 格式与能力位 DEPS_BOARD_CAP / DEPS_ANY_CAP 逐字节回归。"""

    def test_deps_board_v1_wire_format_and_cap_unchanged(self):
        self.assertEqual(WC.DEPS_BOARD_CAP, "deps1")
        self.assertEqual(WC.DEPS_ANY_CAP, "deps2")
        now = 1700000100.0
        target_host = {"id": "ext1", "host": "10.0.0.2", "standalone": True, "data_root": "/work"}
        board_deps = {
            "t": now,
            "jobs": {
                ("pa", "j_done"): {"st": "done", "host": "h1", "home": ("shared", "/s/h"), "t1": now - 60, "from_snap": True},
                ("pa", "j_fail"): {"st": "failed", "host": "h1", "home": ("shared", "/s/h"), "t1": now - 30, "from_snap": True},
                ("pa", "j_pend"): {"st": "pending", "host": "h1", "home": ("shared", "/s/h"),
                                   "t1": None, "eta": now + 120, "held": "drain", "st_t": now - 200, "from_snap": True},
            },
            "lanes": [{
                "project": "pa", "host": "h1", "home": ("shared", "/s/h"),
                "jobs": ["j_pend", "j_next"],
                "deps": {"j_next": [["pa", "j_pend"], ["pa", "j_fail"]]},
                "deps_any": {"j_next": [["pa", "j_fail"]]},
                "deps_typed": True, "par": 2, "held": "drain",
            }],
        }
        payload = overview._deps_board_payload(target_host, board_deps, [{"id": "pa", "lanes": []}], now, {"hosts": [], "regs": []})
        self.assertIsNotNone(payload)
        wire = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        expected = json.dumps({
            "v": 1, "t": 1700000100, "r": int(now // P.DEPS_BOARD_REFRESH_S),
            "jobs": {"pa": {
                "j_done": {"s": "d", "h": "h1", "t1": 1700000040},
                "j_fail": {"s": "f", "h": "h1", "t1": 1700000070},
                "j_pend": {"s": "p", "h": "h1", "e": 1700000220, "held": "drain", "st": 1699999900},
            }},
            "lanes": [{
                "p": "pa", "h": "h1", "jobs": ["j_pend", "j_next"],
                "deps": {"j_next": [["pa", "j_pend"], ["pa", "j_fail"]]},
                "deps_any": {"j_next": [["pa", "j_fail"]]},
                "da": 1, "par": 2, "held": "drain",
            }],
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(wire, expected)

        parsed = P.parse_deps_board(json.loads(wire), now + 10)
        self.assertTrue(parsed["valid"])
        self.assertFalse(parsed["stale"])
        self.assertEqual(parsed["jobs"][("pa", "j_done")]["st"], "done")
        self.assertEqual(parsed["jobs"][("pa", "j_fail")]["st"], "failed")
        self.assertEqual(parsed["jobs"][("pa", "j_pend")]["st"], "pending")
        self.assertEqual(parsed["lanes"][0]["deps"], {"j_next": [["pa", "j_pend"], ["pa", "j_fail"]]})
        self.assertEqual(parsed["lanes"][0]["deps_any"], {"j_next": [["pa", "j_fail"]]})
        self.assertTrue(parsed["lanes"][0]["deps_typed"])
