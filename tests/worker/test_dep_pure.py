"""跨主机依赖纯函数收敛（概念 A/B/C/D/E/F/G/H/I）、probe.py 镜像等价与 deps_board v:1 编解码往返测试（Part of #897 5①/5②/5③/5④）。"""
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
from tests import fixtures as FX
from tests.scenario import World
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
        self.assertIs(worker.clean_dep_lane, P.clean_dep_lane)
        self.assertIs(worker.filter_todo_lanes, P.filter_todo_lanes)
        self.assertIs(worker.peer_dep_view, P.peer_dep_view)
        self.assertIs(worker.terminal_supersedes, P.terminal_supersedes)
        self.assertIs(worker.pick_newer_pending, P.pick_newer_pending)
        self.assertIs(worker.lane_file_key, P.lane_file_key)
        self.assertIs(worker.lane_authority_rank, P.lane_authority_rank)
        self.assertIs(worker.dedup_lane_replicas, P.dedup_lane_replicas)
        self.assertEqual(worker.DEP_STALE_S, P.DEP_STALE_S)
        self.assertEqual(WC.DEP_STALE_S, P.DEP_STALE_S)
        self.assertIs(worker.encode_deps_board, P.encode_deps_board)
        self.assertIs(worker.DEPS_BOARD_ST_ENCODE, P.DEPS_BOARD_ST_ENCODE)
        self.assertIs(worker.DEPS_BOARD_ST_DECODE, P.DEPS_BOARD_ST_DECODE)
        self.assertEqual(P.DEPS_BOARD_ST_ENCODE, {"done": "d", "failed": "f", "pending": "p"})
        for st, short in P.DEPS_BOARD_ST_ENCODE.items():
            self.assertEqual(P.DEPS_BOARD_ST_DECODE[short], st)
            self.assertEqual(P.DEPS_BOARD_ST_DECODE[st], st)
        self.assertFalse(hasattr(WOPS, "dep_keys_full"))
        self.assertFalse(hasattr(worker, "dep_keys_full"))
        self.assertFalse(hasattr(collect, "_cmd_deps"))
        self.assertFalse(hasattr(WD, "_lane_file_key"))
        self.assertFalse(hasattr(WD, "_dedup_dep_lanes"))
        self.assertNotIn("lane_groups", Path(waits.__file__).read_text(encoding="utf-8"))

    def test_clean_dep_lane_table(self):
        cases = [
            ("wire_short_keys", ({"p": "pa", "h": "h1", "jobs": ["a", "", 1, "b"], "deps": {"b": [["pa", "a"], ["", "x"]], "": [["pa", "a"]], "bad": "xy"}, "deps_any": {"b": [["pb", "z"], None]}, "par": 3, "held": "drain", "da": 1}, {}),
             {"project": "pa", "host": "h1", "jobs": ["a", "b"], "deps": {"b": [["pa", "a"]]}, "deps_any": {"b": [["pb", "z"]]}, "par": 3, "held": "drain", "deps_typed": True}),
            ("long_keys_and_overrides", ({"project": "old", "jobs": ("j1",), "deps": {"j1": [("pb", "u")]}, "par": True, "held": ""}, {"project": "pa", "host": "h2", "home": ("local", "h2"), "deps_typed": False}),
             {"project": "pa", "host": "h2", "home": ("local", "h2"), "jobs": ["j1"], "deps": {"j1": [["pb", "u"]]}, "par": 1, "held": None, "deps_typed": False}),
            ("deps_any_key_implies_typed", ({"p": "pa", "jobs": ["j1"], "deps_any": {}, "par": 0, "held": 99}, {}),
             {"project": "pa", "host": "", "jobs": ["j1"], "deps": {}, "par": 1, "held": None, "deps_typed": True}),
            ("invalid_non_dict", (None, {}), None),
            ("invalid_empty_proj", ({"p": "", "jobs": ["a"]}, {}), None),
            ("invalid_str_jobs", ({"p": "pa", "jobs": "ab"}, {}), None),
            ("invalid_empty_clean_jobs", ({"p": "pa", "jobs": ["", None, 42]}, {}), None),
        ]
        for label, (raw, kw), want in cases:
            with self.subTest(label):
                got = P.clean_dep_lane(raw, **kw)
                self.assertEqual(got, want)
                if got is not None and not kw:
                    self.assertEqual(P.clean_dep_lane(got), got)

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
            {"dep": "cycle", "name": "j1", "win_deadlock": True, "why": f"阻塞：{P.PAR_WIN_DEADLOCK_MARK}"},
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
        FX.isolated(self)  # 账号库是否为空影响独立主机可见项目，不能依赖同片其他测试的状态。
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

    def test_encode_parse_roundtrip_statuses_timestamps_and_invalid(self):
        now = 1700000400.0
        jobs = {
            ("pa", "j_done_ts"): {"st": "done", "host": "h1", "t1": now - 120},
            ("pa", "j_done_nots"): {"st": "done", "host": "h1", "t1": None},
            ("pa", "j_fail_ts"): {"st": "failed", "host": "h2", "t1": now - 60},
            ("pa", "j_fail_nots"): {"st": "failed", "host": "", "t1": True},
            ("pa", "j_pend_full"): {"st": "pending", "host": "h1", "eta": now + 180, "held": "paused", "st_t": now - 30},
            ("pa", "j_pend_min"): {"st": "pending", "host": "h2", "eta": None, "held": "", "st_t": None},
            ("pa", "j_pend_round"): {"st": "pending", "host": "h1", "eta": now + 145},
            ("pa", "drop_ok"): {"st": "ok", "host": "h1"},
            ("pa", "drop_fail"): {"st": "fail", "host": "h1"},
            ("pa", "drop_dead"): {"st": "dead", "host": "h1"},
            ("pa", "drop_wait"): {"st": "wait", "host": "h1"},
            ("pa", "drop_run"): {"st": "run", "host": "h1"},
            ("pa", "drop_nan"): {"st": "done", "host": "h1", "t1": float("nan")},
        }
        wire = P.encode_deps_board(jobs, [], now, skew_s=120, refresh_bucket=42)
        self.assertEqual(wire["t"], round(now + 120))
        self.assertEqual(wire["r"], 42)
        self.assertEqual(wire["jobs"]["pa"]["j_done_ts"]["s"], "d")
        self.assertEqual(wire["jobs"]["pa"]["j_fail_ts"]["s"], "f")
        self.assertEqual(wire["jobs"]["pa"]["j_pend_full"]["s"], "p")
        self.assertEqual(wire["jobs"]["pa"]["j_pend_round"]["e"], round((now + 145 + 120) / 60) * 60)
        self.assertNotIn("t1", wire["jobs"]["pa"]["drop_nan"])
        for bad in ("drop_ok", "drop_fail", "drop_dead", "drop_wait", "drop_run"):
            self.assertNotIn(bad, wire["jobs"]["pa"])
        parsed = P.parse_deps_board(json.loads(json.dumps(wire)), now + 130)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["jobs"][("pa", "j_done_ts")], {"st": "done", "host": "h1", "t1": now, "eta": None, "held": None, "st_t": None})
        self.assertEqual(parsed["jobs"][("pa", "j_done_nots")], {"st": "done", "host": "h1", "t1": None, "eta": None, "held": None, "st_t": None})
        self.assertEqual(parsed["jobs"][("pa", "j_fail_ts")], {"st": "failed", "host": "h2", "t1": now + 60, "eta": None, "held": None, "st_t": None})
        self.assertEqual(parsed["jobs"][("pa", "j_fail_nots")], {"st": "failed", "host": "", "t1": None, "eta": None, "held": None, "st_t": None})
        self.assertEqual(parsed["jobs"][("pa", "j_pend_full")], {"st": "pending", "host": "h1", "t1": None, "eta": now + 300, "held": "paused", "st_t": now + 90})
        self.assertEqual(parsed["jobs"][("pa", "j_pend_min")], {"st": "pending", "host": "h2", "t1": None, "eta": None, "held": None, "st_t": None})
        # 解码器同时兼容全名状态码
        long_raw = {"v": 1, "t": now, "jobs": {"pa": {"d1": {"s": "done"}, "f1": {"s": "failed"}, "p1": {"s": "pending"}, "x1": {"s": "run"}}}}
        long_p = P.parse_deps_board(long_raw, now)
        self.assertEqual({k[1]: v["st"] for k, v in long_p["jobs"].items()}, {"d1": "done", "f1": "failed", "p1": "pending"})

    def test_encode_deps_board_truncation_order_and_multi_lanes(self):
        now = 1700001000.0
        jobs = {
            ("pa", "p1"): {"st": "pending", "host": "h1"},
            ("pb", "p2"): {"st": "pending", "host": "h2"},
            ("pa", "ref_old"): {"st": "done", "host": "h1", "t1": 10.0, "from_snap": False},
            ("pa", "snap_new"): {"st": "done", "host": "h1", "t1": 500.0, "from_snap": True},
            ("pa", "snap_old"): {"st": "failed", "host": "h1", "t1": 100.0, "from_snap": True},
            ("pa", "nosnap_newer"): {"st": "done", "host": "h1", "t1": 900.0, "from_snap": False},
        }
        lanes = [
            {"project": "pb", "host": "h2", "jobs": ["p2", "p3"], "deps": {"p3": [["pb", "p2"]]}, "par": 1, "held": None, "deps_typed": False},
            {"project": "pa", "host": "h1", "jobs": ["p1", "p4"], "deps": {"p4": [["pa", "p1"]]}, "deps_any": {"p4": [["pa", "p1"]]}, "par": 4, "held": "drain", "deps_typed": True},
            {"project": "pa", "host": "h3", "jobs": ["p1"], "deps_any": {}},
            {"project": "pa", "host": "h1", "jobs": ["only_done"], "deps": {"only_done": [["pa", "p1"]]}, "deps_typed": True},
        ]
        wire = P.encode_deps_board(jobs, lanes, now, ref_keys={("pa", "ref_old")}, max_jobs=4)
        kept = {(p, n) for p, pm in wire["jobs"].items() for n in pm}
        self.assertEqual(kept, {("pa", "p1"), ("pb", "p2"), ("pa", "ref_old"), ("pa", "snap_new")})
        self.assertEqual([(ln["p"], ln["h"]) for ln in wire["lanes"]], [("pa", "h1"), ("pa", "h3"), ("pb", "h2")])
        self.assertEqual(wire["lanes"][0]["da"], 1)
        self.assertEqual(wire["lanes"][1]["da"], 1)
        self.assertNotIn("da", wire["lanes"][2])
        self.assertNotIn("par", wire["lanes"][2])
        parsed = P.parse_deps_board(json.loads(json.dumps(wire)), now)
        self.assertEqual(parsed["lanes"], [
            {"project": "pa", "host": "h1", "jobs": ["p1", "p4"], "deps": {"p4": [["pa", "p1"]]}, "deps_any": {"p4": [["pa", "p1"]]}, "par": 4, "held": "drain", "deps_typed": True},
            {"project": "pa", "host": "h3", "jobs": ["p1"], "deps": {}, "par": 1, "held": None, "deps_typed": True},
            {"project": "pb", "host": "h2", "jobs": ["p2", "p3"], "deps": {"p3": [["pb", "p2"]]}, "par": 1, "held": None, "deps_typed": False},
        ])

    def test_encode_parse_empty_and_overview_permission_boundary(self):
        now = 1700002000.0
        empty_wire = P.encode_deps_board({}, [], now, skew_s=-60, refresh_bucket=99)
        self.assertEqual(empty_wire, {"v": 1, "t": round(now - 60), "jobs": {}, "lanes": []})
        self.assertNotIn("r", empty_wire)
        parsed = P.parse_deps_board(empty_wire, now)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["jobs"], {})
        self.assertEqual(parsed["lanes"], [])

        target = {"id": "ext1", "host": "10.0.0.2", "standalone": True, "data_root": "/work", "allowed_projects": ["pa"]}
        bd = {
            "t": now,
            "jobs": {
                ("pa", "ok"): {"st": "done", "host": "h1", "home": ("shared", "/s/h"), "t1": now - 10, "from_snap": True},
                ("secret", "x"): {"st": "done", "host": "h1", "home": ("shared", "/s/h"), "t1": now - 10, "from_snap": True},
                ("pa", "same_home"): {"st": "done", "host": "ext1", "home": ("local", "ext1"), "t1": now - 10, "from_snap": True},
            },
            "lanes": [],
        }
        with mock.patch.object(overview, "_host_allowed_projects", return_value={"pa"}):
            p1 = overview._deps_board_payload(target, bd, [{"id": "pa", "lanes": []}, {"id": "secret", "lanes": []}], now, {"hosts": [], "regs": []})
            self.assertEqual(list(p1["jobs"].keys()), ["pa"])
            self.assertEqual(list(p1["jobs"]["pa"].keys()), ["ok"])
            self.assertEqual(p1["r"], int(now // P.DEPS_BOARD_REFRESH_S))
            p_none = overview._deps_board_payload(target, {"t": now, "jobs": {}, "lanes": []}, [{"id": "pa", "lanes": []}], now, {"hosts": [], "regs": []})
            self.assertIsNone(p_none)

    def test_waits_and_parse_deps_board_lane_cleaning_equivalence(self):
        now = 1700003000.0
        todo_lane = {
            "project": "pa", "root": "/work/pa", "queue": "q.txt",
            "jobs": ["j1", "", "j2"],
            "deps": {"j2": [["pa", "j1"], ["", "bad"], ["pb", "u", "extra"]], "drop": "bad"},
            "deps_any": {"j2": [["pb", "u"], [None, "z"]]},
            "par": 3, "held": "drain",
        }
        snap = {"generated": now, "hosts": [{"id": "h1", "host": "10.0.0.1", "standalone": True, "data_root": "/work", "clock_skew": 0.0, "status": {"t": now - 5, "caps": [WC.DEPS_ANY_CAP], "todo": [todo_lane]}}]}
        with mock.patch.object(waits.DB, "query_usage", return_value=[]), mock.patch.object(waits.PJ, "registered", return_value=[]):
            bd = waits.board_deps_snapshot(snap, ephemeral_recs=[], projects={"pa"}, t=now)
        wire = P.encode_deps_board(bd["jobs"], bd["lanes"], now)
        parsed = P.parse_deps_board(wire, now)
        lane_keys = ("project", "host", "jobs", "deps", "deps_any", "par", "held", "deps_typed")
        self.assertEqual({k: bd["lanes"][0][k] for k in lane_keys}, {k: parsed["lanes"][0][k] for k in lane_keys})


class DepPureEFGTest(SmallTest):
    """概念 E/F/G 纯函数全边界与跨模块集成等价测试（Part of #897 5③）。"""

    def test_peer_dep_view_table(self):
        now = 1700000000.0
        todo_raw = [{"project": "pa", "jobs": ["a"]}, {"project": "", "jobs": ["bad"]}, "bad"]
        plan_raw = {"lanes": [{"project": "pa", "jobs": [{"name": "a", "t1": now + 120}, {"name": "b", "t1": None}, {"name": ""}]}]}
        st = lambda dt, **kw: {"t": now - dt, "todo": todo_raw, "caps": ["deps2", 1], "plan": plan_raw, **kw}
        cases = [
            ("fresh_with_skew", (st(10.0), now, {"skew_s": 20.0}),
             (30.0, now - 30.0, True, False, True, {("pa", "a"): now + 100.0, ("pa", "b"): None}, {"deps2"})),
            ("exact_stale_boundary_fresh", (st(P.STALE_S), now, {}),
             (float(P.STALE_S), now - P.STALE_S, True, False, True, {("pa", "a"): now + 120.0, ("pa", "b"): None}, {"deps2"})),
            ("just_over_stale_drops_plan", (st(P.STALE_S + 0.5), now, {}),
             (P.STALE_S + 0.5, now - P.STALE_S - 0.5, False, True, True, {}, {"deps2"})),
            ("exact_dep_stale_kept", (st(P.DEP_STALE_S), now, {}),
             (float(P.DEP_STALE_S), now - P.DEP_STALE_S, False, True, True, {}, {"deps2"})),
            ("over_dep_stale_none", (st(P.DEP_STALE_S + 0.5), now, {}), None),
            ("stopped_returns_none", (st(5.0), now, {"stopped": True}), None),
            ("future_clock_clamped_zero", (st(-15.0), now, {}),
             (0.0, now + 15.0, True, False, True, {("pa", "a"): now + 120.0, ("pa", "b"): None}, {"deps2"})),
            ("explicit_age_override", (st(50.0), now, {"age": 120.0, "skew_s": 10.0}),
             (120.0, now - 120.0, True, False, True, {("pa", "a"): now + 110.0, ("pa", "b"): None}, {"deps2"})),
            ("dep_last_fresh_no_plan", (None, now, {"dep_last": {"st_t": now - 40.0, "todo": todo_raw, "caps": ["deps2"]}}),
             (40.0, now - 40.0, True, False, False, {}, {"deps2"})),
            ("dep_last_stale_within_grace", (None, now, {"dep_last": {"st_t": now - 600.0, "todo": todo_raw}}),
             (600.0, now - 600.0, False, True, False, {}, set())),
            ("dep_last_expired_none", (None, now, {"dep_last": {"st_t": now - P.DEP_STALE_S - 1.0, "todo": todo_raw}}), None),
            ("dep_last_empty_todo_none", (None, now, {"dep_last": {"st_t": now - 10.0, "todo": [{"project": "", "jobs": ["x"]}]}}), None),
            ("invalid_t_bool_or_zero", ({"t": True, "todo": todo_raw}, now, {}), None),
            ("invalid_t_zero", ({"t": 0, "todo": todo_raw}, now, {}), None),
        ]
        for label, (s_in, t_in, kw), want in cases:
            with self.subTest(label):
                got = P.peer_dep_view(s_in, t_in, **kw)
                if want is None:
                    self.assertIsNone(got)
                else:
                    age_w, st_w, fresh_w, stale_w, from_w, plan_w, caps_w = want
                    self.assertAlmostEqual(got["age"], age_w)
                    self.assertAlmostEqual(got["st_t"], st_w)
                    self.assertEqual((got["fresh"], got["stale"], got["from_status"]), (fresh_w, stale_w, from_w))
                    self.assertEqual(got["plan_ends"], plan_w)
                    self.assertEqual(got["caps"], caps_w)
                    self.assertEqual(got["todo"], [{"project": "pa", "jobs": ["a"]}])

    def test_terminal_supersedes_table(self):
        pt = 1700000100.0
        cases = [
            ("slack0_eq_false", (pt, pt, 0.0, False), False),
            ("slack0_gt_true", (pt + 0.001, pt, 0.0, False), True),
            ("slack0_lt_false", (pt - 0.001, pt, 0.0, False), False),
            ("slack5_eq_false", (pt + 5.0, pt, 5.0, False), False),
            ("slack5_gt_true", (pt + 5.001, pt, 5.0, False), True),
            ("slack5_lt_false", (pt + 4.999, pt, 5.0, False), False),
            ("slack5_zero_pend_t_true", (pt, 0.0, 5.0, False), True),
            ("slack_m60_incl_eq_true", (pt - 60.0, pt, -60.0, True), True),
            ("slack_m60_incl_lt_false", (pt - 60.001, pt, -60.0, True), False),
            ("slack_m60_incl_gt_true", (pt, pt, -60.0, True), True),
            ("slack_m60_strict_eq_false", (pt - 60.0, pt, -60.0, False), False),
            ("slack_m60_strict_gt_true", (pt - 59.999, pt, -60.0, False), True),
            ("none_t1", (None, pt, 0.0, False), False),
            ("zero_t1", (0.0, 0.0, -60.0, True), False),
            ("neg_t1", (-1.0, -100.0, 0.0, False), False),
            ("bool_t1", (True, 0.0, -60.0, True), False),
            ("nan_t1", (float("nan"), pt, 0.0, False), False),
            ("none_pend_t", (pt, None, 5.0, False), False),
            ("bool_pend_t", (pt, False, 0.0, False), False),
            ("nan_pend_t", (pt, float("nan"), 0.0, False), False),
        ]
        for label, (t1, pend_t, slack, incl), want in cases:
            with self.subTest(label):
                self.assertEqual(P.terminal_supersedes(t1, pend_t, slack, inclusive=incl), want)

    def test_pick_newer_pending_table(self):
        cases = [
            ("none_cur_takes_cand", None, ("h1", 30.0, None), ("h1", 30.0, None)),
            ("none_cand_keeps_cur", ("h1", 30.0, None), None, ("h1", 30.0, None)),
            ("local_beats_peer_even_older", (None, 5.0, "a"), ("h1", 0.0, "b"), (None, 5.0, "a")),
            ("local_cand_beats_peer_cur", ("h1", 0.0, "b"), (None, 5.0, "a"), (None, 5.0, "a")),
            ("fresher_peer_wins", ("h1", 20.0, "a"), ("h2", 10.0, "b"), ("h2", 10.0, "b")),
            ("older_peer_loses", ("h1", 10.0, "a"), ("h2", 20.0, "b"), ("h1", 10.0, "a")),
            ("equal_age_keeps_cur_tiebreak", ("h2", 10.0, "a"), ("h1", 10.0, "b"), ("h2", 10.0, "a")),
            ("nan_cand_keeps_cur", ("h1", 10.0), ("h2", float("nan")), ("h1", 10.0)),
            ("nan_cur_takes_cand", ("h1", float("nan")), ("h2", 10.0), ("h2", 10.0)),
        ]
        for label, cur, cand, want in cases:
            with self.subTest(label):
                self.assertEqual(P.pick_newer_pending(cur, cand), want)

    def test_efg_board_and_overview_integration(self):
        now = 1700001000.0
        # 1) _carry_dep_last 严守 DEP_STALE_S 边界
        e_ok, e_exp = {"id": "h1", "status": None, "stopped": False}, {"id": "h1", "status": None, "stopped": False}
        prev_ok = {"id": "h1", "stopped": False, "clock_skew": 0.0, "status": {"t": now - P.DEP_STALE_S, "todo": [{"project": "pa", "jobs": ["j1"]}]}}
        prev_exp = {"id": "h1", "stopped": False, "clock_skew": 0.0, "status": {"t": now - P.DEP_STALE_S - 1, "todo": [{"project": "pa", "jobs": ["j1"]}]}}
        overview._carry_dep_last(e_ok, prev_ok, now)
        overview._carry_dep_last(e_exp, prev_exp, now)
        self.assertIn("dep_last", e_ok)
        self.assertNotIn("dep_last", e_exp)
        # 2) board_deps_snapshot：5s 容差临界，独立主机同名待办按最新归属，不借另一分量的预计结束
        snap = {
            "generated": now,
            "hosts": [
                {"id": "h_old", "host": "10.0.0.1", "standalone": True, "data_root": "/w", "clock_skew": 0.0,
                 "status": {"t": now - 60, "caps": [WC.DEPS_ANY_CAP],
                            "todo": [{"project": "pa", "jobs": ["shared_p", "tol_eq", "tol_gt"]}],
                            "plan": {"lanes": [{"project": "pa", "jobs": [{"name": "shared_p", "t1": now + 300}]}]}}},
                {"id": "h_new", "host": "10.0.0.2", "standalone": True, "data_root": "/w", "clock_skew": 0.0,
                 "status": {"t": now - 10, "caps": [WC.DEPS_ANY_CAP],
                            "todo": [{"project": "pa", "jobs": ["shared_p"]}], "plan": {"lanes": []}}},
            ],
        }
        usage = [
            ("h_old", {"p": "pa", "n": "tol_eq", "st": "done", "t": now - 55.0}),   # == st_t + 5 -> 不覆盖 pending
            ("h_old", {"p": "pa", "n": "tol_gt", "st": "done", "t": now - 54.5}),   # > st_t + 5 -> 终态胜出
        ]
        with mock.patch.object(waits.DB, "query_usage", return_value=usage), mock.patch.object(waits.PJ, "registered", return_value=[]):
            bd = waits.board_deps_snapshot(snap, ephemeral_recs=[], projects={"pa"}, t=now)
        self.assertEqual(bd["jobs"][("pa", "shared_p")]["host"], "h_new")
        self.assertIsNone(bd["jobs"][("pa", "shared_p")]["eta"])
        self.assertEqual(bd["jobs"][("pa", "tol_eq")]["st"], "pending")
        self.assertEqual(bd["jobs"][("pa", "tol_gt")]["st"], "done")

    def test_efg_slack_boundaries_integration(self):
        now = 1700002000.0
        # 1) merge_dep_state 0s 容差临界：== board_t 被外部 pending 覆盖，> board_t 保留本机终态
        bj = {("pa", "eq0"): {"st": "pending", "host": "ext1"}, ("pa", "gt0"): {"st": "pending", "host": "ext1"}}
        idx = P.merge_dep_state(
            None, None, None, [("pa", "eq0"), ("pa", "gt0")], [], [],
            board_jobs=bj, board_t=now - 10.0, board_stale=False,
            local_ts={("pa", "eq0"): now - 10.0, ("pa", "gt0"): now - 9.9},
        )
        self.assertEqual(idx[("pa", "eq0")], "pending")
        self.assertEqual(idx[("pa", "gt0")], "done")
        # 2) board_deps_snapshot：ephemeral 5s 容差 & 项目快照滞后 -60s (>=) 容差临界
        snap = {"generated": now, "hosts": [{"id": "h1", "host": "10.0.0.1", "standalone": True, "data_root": "/w",
                                             "clock_skew": 0.0, "status": {"t": now - 5, "todo": []}}]}
        psnap = {
            "id": "pa", "generated": now - 20.0,
            "hosts": [{"id": "h1", "label": "h1"}],
            "lanes": [{"id": "l1", "host": "h1", "par": 1}],
            "jobs": [
                {"id": "m60_eq", "lane": "l1", "status": "queued"},
                {"id": "m60_lt", "lane": "l1", "status": "queued"},
            ],
        }
        eph = [{"host_id": "eph1", "project": "pa", "state": "online", "last_seen": now - 30.0,
                "jobs": [{"id": "eph_eq", "status": "running"}, {"id": "eph_gt", "status": "running"}]}]
        usage = [
            ("h1", {"p": "pa", "n": "m60_eq", "st": "done", "t": now - 80.0}),   # == psnap_gen - 60 -> 终态胜出
            ("h1", {"p": "pa", "n": "m60_lt", "st": "done", "t": now - 80.1}),   # < psnap_gen - 60 -> 维持 pending
            ("h1", {"p": "pa", "n": "eph_eq", "st": "done", "t": now - 25.0}),   # == last_seen + 5 -> pending 胜出
            ("h1", {"p": "pa", "n": "eph_gt", "st": "done", "t": now - 24.9}),   # > last_seen + 5 -> 终态胜出
        ]
        with mock.patch.object(waits.DB, "query_usage", return_value=usage), \
             mock.patch.object(waits.PJ, "registered", return_value=["pa"]), \
             mock.patch.object(waits.PJ, "out_dir", return_value=Path("/fake")), \
             mock.patch.object(waits, "cached_json", return_value=psnap):
            bd = waits.board_deps_snapshot(snap, ephemeral_recs=eph, projects={"pa"}, t=now)
        self.assertEqual(bd["jobs"][("pa", "m60_eq")]["st"], "done")
        self.assertEqual(bd["jobs"][("pa", "m60_lt")]["st"], "pending")
        self.assertEqual(bd["jobs"][("pa", "eph_eq")]["st"], "pending")
        self.assertEqual(bd["jobs"][("pa", "eph_gt")]["st"], "done")


class DepPureITest(SmallTest):
    """概念 I（同盘同一清单多主机 todo 副本选权威）全边界、同规则等价与差异策略测试（Part of #897 5④）。"""

    def test_lane_file_key_table(self):
        h_sh = ("shared", "/srv/data1/labmon")
        cases = [
            ("single_shared_disk", ({"project": "pa", "root": "/srv/data1/p", "queue": "jobs/q.txt"}, "/srv/data1", {}),
             ("pa", P.path_key("/srv/data1/p/jobs/q.txt"))),
            ("single_rel_path_norm", ({"project": "pa", "root": "/srv/data1/p/sub", "queue": "../jobs/q.txt"}, "/srv/data1", {}),
             ("pa", P.path_key("/srv/data1/p/jobs/q.txt"))),
            ("single_shared_flag_no_dr", ({"project": "pa", "root": "/any/p", "queue": "q.txt", "shared": "demo"}, "", {}),
             ("pa", P.path_key("/any/p/q.txt"))),
            ("single_queue_kw_override", ({"project": "pa", "root": "/srv/data1/p", "jobs": "q.txt"}, "/srv/data1", {"queue": "q.txt"}),
             ("pa", P.path_key("/srv/data1/p/q.txt"))),
            ("queue_outside_mount", ({"project": "pa", "root": "/data/shared/p", "queue": "../../local/q.txt"}, "/data/shared", {}), None),
            ("queue_inside_mount", ({"project": "pa", "root": "/data/local", "queue": "/data/shared/p/q.txt"}, "/data/shared", {}),
             ("pa", "/data/shared/p/q.txt")),
            ("single_local_container_none", ({"project": "pa", "root": "/workspace/p", "queue": "q.txt"}, "/srv/data1", {}), None),
            ("single_standalone_none", ({"project": "pa", "root": "/srv/data1/p", "queue": "q.txt"}, "", {}), None),
            ("missing_or_bool_fields", ({"project": True, "root": "/srv/data1/p", "queue": "q.txt"}, "/srv/data1", {}), None),
            ("win_path_casefold", ({"project": "pa", "root": r"C:\Data\Proj", "queue": r"jobs\Q.txt"}, r"c:/data", {}),
             ("pa", "c:/data/proj/jobs/q.txt")),
            ("board_shared_home", ({"project": "pa", "root": "/srv/data1/p", "queue": "q.txt"}, "", {"home": h_sh}),
             (h_sh, "pa", P.path_key("/srv/data1/p/q.txt"))),
            ("board_shared_home_trailing_slash", ({"project": "pa", "root": "/srv/data1/p", "queue": "q.txt"}, "", {"home": ("shared", "/srv/data1/labmon/")}),
             (("shared", "/srv/data1/labmon/"), "pa", P.path_key("/srv/data1/p/q.txt"))),
            ("board_container_local_none", ({"project": "pa", "root": "/workspace/p", "queue": "q.txt"}, "", {"home": h_sh}), None),
            ("board_root_home_safe_none", ({"project": "pa", "root": "/workspace/p", "queue": "q.txt"}, "", {"home": ("shared", "/labmon")}), None),
            ("board_no_slash_home_safe_none", ({"project": "pa", "root": "/workspace/p", "queue": "q.txt"}, "", {"home": ("shared", "labmon")}), None),
            ("board_root_home_with_shared", ({"project": "pa", "root": "/workspace/p", "queue": "q.txt", "shared": "pool"}, "", {"home": ("shared", "/labmon")}),
             (("shared", "/labmon"), "pa", P.path_key("/workspace/p/q.txt"))),
            ("board_local_or_eph_home_none", ({"project": "pa", "root": "/srv/data1/p", "queue": "q.txt", "shared": "demo"}, "", {"home": ("local", "h1")}), None),
            ("board_ephemeral_home_none", ({"project": "pa", "root": "/srv/data1/p", "queue": "q.txt"}, "", {"home": ("ephemeral", "e1")}), None),
        ]
        for label, (ln, dr, kw), want in cases:
            with self.subTest(label):
                self.assertEqual(P.lane_file_key(ln, dr, **kw), want)

    def test_rank_and_same_rule_worker_board_equivalence(self):
        peers = [
            ("h_old", 30.0, True),
            ("h_b", 10.0, True),
            ("h_a", 10.0, True),
            ("h_untyped", 10.0, False),
            ("h_nan", float("nan"), True),
            ("h_none_age", None, True),
        ]
        ord_w = sorted(peers, key=lambda x: P.lane_authority_rank(x[0], x[1], x[2], prefer_local=True))
        ord_b = sorted(peers, key=lambda x: P.lane_authority_rank(x[0], x[1], x[2], prefer_local=False))
        self.assertEqual([x[0] for x in ord_w], ["h_a", "h_b", "h_untyped", "h_old", "h_nan", "h_none_age"])
        self.assertEqual(ord_w, ord_b)
        # 同输入且均为有拓扑远端副本时，worker 策略与看板策略选出完全同一份权威副本
        fk = ("pa", "/srv/data1/p/q.txt")
        mk = lambda h, age, dt, deps: (fk, h, age, dt, {"project": "pa", "host": h, "jobs": ["j1", "j2"], "deps": deps}, True, age)
        cases = [
            ("fresher_wins", [mk("m2", 20.0, True, {"j2": [["pa", "j1"]]}), mk("m1", 5.0, False, {"j2": [["pa", "x"]]})], "m1"),
            ("typed_breaks_age_tie", [mk("m1", 10.0, False, {"j2": [["pa", "j1"]]}), mk("m2", 10.0, True, {"j2": [["pa", "j1"]]})], "m2"),
            ("host_breaks_full_tie", [mk("m2", 10.0, True, {"j2": [["pa", "j1"]]}), mk("m1", 10.0, True, {"j2": [["pa", "j1"]]})], "m1"),
        ]
        for label, reps, want_host in cases:
            with self.subTest(label):
                w_res = P.dedup_lane_replicas(reps, prefer_local=True, require_topology=False, merge_gang=True)
                b_res = P.dedup_lane_replicas(reps, prefer_local=False, require_topology=True)
                self.assertEqual(len(w_res), 1)
                self.assertEqual(w_res, b_res)
                self.assertEqual(w_res[0][0], want_host)

    def test_dedup_lane_replicas_worker_vs_board_policies(self):
        fk = ("pa", "/srv/data1/p/q.txt")
        ln_loc = {"project": "pa", "jobs": ["a"], "deps": {}, "gang": {"a": ["g1", 2]}}
        ln_p1 = {"project": "pa", "jobs": ["a", "b"], "deps": {"b": [["pa", "a"]]}, "deps_any": {"b": [["pa", "a"]]}, "gang": {"c": ["g1", 2], "b": ["g2", 2]}}
        # 1) worker：本机优先 + 合并非权威无 deps 的运行中 gang（跳过带 deps 的 b）
        w1 = P.dedup_lane_replicas([(fk, "m1", 0.0, True, ln_p1, True, 100), (fk, None, 999.0, True, ln_loc, False, 100)],
                                   prefer_local=True, require_topology=False, merge_gang=True)
        self.assertEqual((w1[0][0], w1[0][3]["gang"]), (None, {"a": ["g1", 2], "c": ["g1", 2]}))
        self.assertEqual(ln_loc["gang"], {"a": ["g1", 2]})  # 不原地改写输入
        # 2) worker：local_qkeys 命中且权威为同伴 -> 剥离旧 deps/deps_any，不合入同伴 gang
        w2 = P.dedup_lane_replicas([(fk, "m1", 5.0, True, ln_p1, True, 90), (fk, "m2", 10.0, True, {"project": "pa", "jobs": ["x"], "deps": {}, "gang": {"x": ["g3", 2]}}, False, 80)],
                                   prefer_local=True, require_topology=False, local_qkeys={fk}, merge_gang=True)
        self.assertEqual((w2[0][3]["deps"], "deps_any" in w2[0][3], "x" in w2[0][3]["gang"]), ({}, False, False))
        self.assertEqual(ln_p1["deps"], {"b": [["pa", "a"]]})
        # 3) 看板：require_topology=True 跳过更新鲜无拓扑单行副本，选有拓扑副本并剥离 fresher 已覆盖任务的旧依赖
        ln_fresh_single = {"project": "pa", "jobs": ["b"], "deps": {}}
        ln_topo = {"project": "pa", "jobs": ["a", "b", "c"], "deps": {"b": [["pa", "a"]], "c": [["pa", "b"]]}, "deps_any": {"b": [["pa", "a"]]}}
        b1 = P.dedup_lane_replicas([(fk, "m2", 10.0, True, ln_topo, True, None), (fk, "m1", 1.0, True, ln_fresh_single, False, None),
                                    (None, "m3", 2.0, True, {"project": "pa", "jobs": ["solo"], "deps": {}}, False, None)],
                                   prefer_local=False, require_topology=True)
        self.assertEqual(len(b1), 1)
        self.assertEqual((b1[0][0], b1[0][3]["deps"], "deps_any" in b1[0][3]), ("m2", {"c": [["pa", "b"]]}, False))
        # 4) 看板：全组无拓扑不输出；不同 fk（不同共享盘）互不合并
        b2 = P.dedup_lane_replicas([(fk, "m1", 1.0, True, ln_fresh_single, False, None)], prefer_local=False, require_topology=True)
        self.assertEqual(b2, [])
        b3 = P.dedup_lane_replicas([(fk, "m1", 1.0, True, ln_topo, True, None), (("pb", "/srv/data2/p/q.txt"), "m2", 2.0, True, ln_topo, True, None)],
                                   prefer_local=False, require_topology=True)
        self.assertEqual([x[0] for x in b3], ["m1", "m2"])

    def test_worker_and_board_integration_equivalence_and_diff(self):
        w = World(self)
        t, m1, m2 = w.host("t").shared(), w.host("m1").shared(), w.host("m2").shared()
        sh_root = str(Path(t.worker.shared_root()) / "proj_sh")
        loc_root = str(Path(t.worker.shared_root()).parent / "local_only")
        q_t = w.queue("pa", "qt", ["watch|true # gpus=0 after=s2"], on=t, register=False)
        sh_ln1 = {"project": "pa", "root": sh_root, "queue": "q.txt", "shared": "demo", "jobs": ["s1", "s2"], "deps": {"s2": [["pa", "s1"]]}, "gang": {}, "held": None}
        sh_ln2 = {"project": "pa", "root": sh_root, "queue": "q.txt", "shared": "demo", "jobs": ["s1", "s2"], "deps": {"s2": [["pa", "old"]]}, "gang": {}, "held": None}
        loc_ln1 = {"project": "pa", "root": loc_root, "queue": "q.txt", "jobs": ["l1", "l2"], "deps": {"l2": [["pa", "l1"]]}, "gang": {}, "held": None}
        loc_ln2 = {"project": "pa", "root": loc_root, "queue": "q.txt", "jobs": ["r1", "r2"], "deps": {"r2": [["pa", "r1"]]}, "gang": {}, "held": None}
        m1.write_status(t=w.now - 5, todo=[sh_ln1, loc_ln1], caps=list(t.m.CAPS))
        m2.write_status(t=w.now - 20, todo=[sh_ln2, loc_ln2], caps=list(t.m.CAPS))
        w.tick(t, queues=[q_t])
        w_sh = [(h, ln["jobs"], ln["deps"]) for h, _, _, ln in t.worker.dep_lanes if ln.get("shared") == "demo"]
        w_loc = sorted((h, ln["jobs"]) for h, _, _, ln in t.worker.dep_lanes if ln.get("root") == loc_root)
        home = ("shared", str(Path(t.worker.shared_root()) / "labmon"))
        snap = {"generated": w.now, "hosts": [
            {"id": "m1", "clock_skew": 0.0, "status": {"t": w.now - 5, "caps": list(t.m.CAPS), "todo": [sh_ln1, loc_ln1]}},
            {"id": "m2", "clock_skew": 0.0, "status": {"t": w.now - 20, "caps": list(t.m.CAPS), "todo": [sh_ln2, loc_ln2]}},
        ]}
        with mock.patch.object(waits.DB, "query_usage", return_value=[]), mock.patch.object(waits.PJ, "registered", return_value=[]):
            bd = waits.board_deps_snapshot(snap, ephemeral_recs=[], projects={"pa"}, t=w.now, host_homes={"m1": home, "m2": home})
        b_sh = [(ln["host"], ln["jobs"], ln["deps"]) for ln in bd["lanes"] if ln["jobs"] == ["s1", "s2"]]
        b_loc = sorted((ln["host"], ln["jobs"]) for ln in bd["lanes"] if ln["jobs"][0] in ("l1", "r1"))
        self.assertEqual(w_sh, [("m1", ["s1", "s2"], {"s2": [["pa", "s1"]]})])
        self.assertEqual(b_sh, w_sh)
        self.assertEqual(w_loc, [("m1", ["l1", "l2"]), ("m2", ["r1", "r2"])])
        self.assertEqual(b_loc, w_loc)
        # 差异验证：m1 更新鲜但仅列单行无依赖在跑，看板跳过占位选 m2 并剥离 s2 旧依赖
        snap["hosts"][0]["status"]["todo"] = [dict(sh_ln1, jobs=["s2"], deps={})]
        with mock.patch.object(waits.DB, "query_usage", return_value=[]), mock.patch.object(waits.PJ, "registered", return_value=[]):
            bd_diff = waits.board_deps_snapshot(snap, ephemeral_recs=[], projects={"pa"}, t=w.now, host_homes={"m1": home, "m2": home})
        self.assertEqual([(ln["host"], ln["deps"]) for ln in bd_diff["lanes"] if ln["jobs"] == ["s1", "s2"]], [("m2", {})])


class DepStateSplitTest(SmallTest):
    """Worker.dep_state 就地拆分后 5 个私有子方法与空快路径单元边界测试（Part of #897 6b）。"""

    def test_dep_disk_state_and_reach_closure(self):
        w = World(self)
        t = w.host("t").shared()
        now = w.now
        wk = t.worker
        wk.hist = [
            {"project": "pa", "name": "amb_ok", "rc": "0", "t1": now - 20},
            {"project": "pa", "name": "sup_gt", "rc": "0", "t1": now - 9.5},
            {"project": "pa", "name": "sup_eq", "rc": "0", "t1": now - 10.0},
        ]
        wk.marks = {("pa", "amb_ok"): "?", ("pa", "amb_miss"): "?"}
        wk.todo = [{"project": "pa", "root": "/loc", "queue": "q.txt", "jobs": ["a"], "deps": {"a": [["pa", "mid"]]}, "gang": {}, "held": None}]
        wk.peer_todo = [("m1", 10.0, now - 10.0, {"project": "pa", "root": "/p1", "queue": "q.txt", "jobs": ["mid", "sup_gt", "sup_eq"], "deps": {"mid": [["pb", "far1"]]}, "gang": {}, "held": "drain"})]
        wk.peer_caps = {"m1": {WC.DEPS_ANY_CAP}}
        last, loc_idx, where, lanes = wk._dep_disk_state([], now)
        self.assertEqual((loc_idx[("pa", "amb_ok")], loc_idx[("pa", "amb_miss")]), ("done", "failed"))
        self.assertNotIn(("pa", "sup_gt"), where)
        self.assertEqual(where[("pa", "sup_eq")], ("m1", 10.0, "drain"))
        self.assertIn(("pa", "amb_ok"), last)

        bd_fresh = {
            "valid": True, "expired": False, "stale": False, "age": 5.0, "t": now - 5.0, "jobs": {},
            "lanes": [
                {"project": "pa", "host": "t", "jobs": ["skip_self"], "deps": {}},
                {"project": "pa", "host": "m1", "jobs": ["skip_peer"], "deps": {}},
                {"project": "pb", "host": "ext1", "jobs": ["far1"], "deps": {"far1": [["pc", "leaf"]]}},
            ],
        }
        reqs = [{"kind": "slot", "project": "pa", "name": "s0", "deps": ["pd/slot_up"]}]
        want, closure, want_p, blns = wk._dep_reach_closure(lanes, bd_fresh, reqs, {"m1"})
        self.assertEqual(want, {("pa", "mid"), ("pd", "slot_up")})
        self.assertEqual(closure, {("pa", "mid"), ("pb", "far1"), ("pc", "leaf"), ("pd", "slot_up")})
        self.assertEqual(want_p, {"pa", "pb", "pc", "pd"})
        self.assertEqual([ln["host"] for ln in blns], ["ext1"])
        # 陈旧看板 fail-closed：保留 board_lanes，但不沿跨盘边展开闭包
        _, closure_st, want_p_st, blns_st = wk._dep_reach_closure(lanes, dict(bd_fresh, stale=True), reqs, {"m1"})
        self.assertNotIn(("pc", "leaf"), closure_st)
        self.assertNotIn("pc", want_p_st)
        self.assertEqual([ln["host"] for ln in blns_st], ["ext1"])

    def test_load_sleep_dep_marks_and_merge_board_deps(self):
        w = World(self)
        t = w.host("t").shared()
        now = w.now
        wk = t.worker
        q_sl = w.queue("ps", "sl", ["s1|true # gpus=0", "s2|true # gpus=0"], on=t, register=False).done("s1").done("s2")
        q_sleep = dict(q_sl.q, sleeping=True, _reg={"_slug": "sl", "root": str(q_sl.root), "jobs": "jobs/q.txt", "project": "ps"})
        wk.sleep_marks, wk.marks = {}, {("ps", "s2"): "failed"}
        loc_idx, where = {}, {("ps", "s2"): (None, 0.0, None)}
        with mock.patch.object(wk, "_mark_snapshot", return_value=None):
            wk._load_sleep_dep_marks([q_sleep], {"ps"}, {}, where, loc_idx)
        self.assertNotIn(q_sleep["key"], wk.sleep_marks)
        wk._load_sleep_dep_marks([q_sleep], {"ps"}, {}, where, loc_idx)
        self.assertEqual(wk.sleep_marks[q_sleep["key"]], {"s1": "done", "s2": "done"})
        self.assertEqual((wk.marks[("ps", "s1")], wk.marks[("ps", "s2")]), ("done", "?"))
        self.assertEqual(loc_idx.get(("ps", "s1")), "done")
        self.assertNotIn(("ps", "s2"), loc_idx)

        bd = {
            "valid": True, "expired": False, "stale": False, "age": 30.0, "t": now - 30.0,
            "jobs": {("pb", "p1"): {"st": "pending", "host": "ext1", "eta": now + 120, "held": "pause", "st_t": now - 15}},
            "lanes": [],
        }
        bln = {"project": "pb", "host": "ext1", "jobs": ["p1"], "deps": {}}
        lanes_ok, where_ok = [], {}
        idx_ok, ends_ok, stale_ok = wk._merge_board_deps(loc_idx, {}, where_ok, lanes_ok, bd, [bln], set(), now)
        self.assertEqual((idx_ok[("pb", "p1")], ends_ok[("pb", "p1")], stale_ok), ("pending", now + 120, {}))
        self.assertEqual(where_ok[("pb", "p1")], ("ext1", 15.0, "pause"))
        self.assertEqual(len(lanes_ok), 1)
        bd_st = dict(bd, stale=True, age=1000.0, jobs={
            ("pb", "p1"): {"st": "pending", "host": "ext1", "eta": now + 120, "held": None, "st_t": None},
            ("pb", "f1"): {"st": "failed", "host": "ext1", "t1": now - 50},
            ("pb", "d1"): {"st": "done", "host": "ext1", "t1": now - 50},
        })
        idx_st, ends_st, stale_st = wk._merge_board_deps({}, {}, {}, [], bd_st, [], set(), now)
        self.assertEqual(ends_st, {})
        self.assertEqual((idx_st[("pb", "d1")], idx_st[("pb", "f1")]), ("stale", "failed"))
        self.assertEqual(set(stale_st), {("pb", "p1"), ("pb", "f1"), ("pb", "d1")})

    def test_update_dep_miss_and_empty_fast_path(self):
        w = World(self)
        t = w.host("t").shared()
        now = w.now
        wk = t.worker
        wk.peer_st = {"m1": {"t": now - 10, "dep_miss": [["pa", "loc_m", now - 210], ["pa", "far_m", now - 110]]}}
        wk.dep_miss = {("pa", "loc_m"): now - 50, ("pa", "gone_ok"): now - 100}
        bd_ok = {"valid": True, "stale": False}
        wk._update_dep_miss({("pa", "loc_m")}, {("pa", "loc_m"), ("pa", "far_m"), ("pa", "far_none"), ("pa", "done_k")}, {("pa", "done_k"): "done"}, bd_ok, now)
        self.assertAlmostEqual(wk.dep_miss[("pa", "loc_m")], now - 200.0)
        self.assertAlmostEqual(wk.dep_miss[("pa", "far_m")], now - 100.0)
        self.assertEqual(wk.dep_miss_far, {("pa", "far_m")})
        self.assertNotIn(("pa", "gone_ok"), wk.dep_miss)
        self.assertNotIn(("pa", "far_none"), wk.dep_miss)
        # 陈旧看板时不采纳同伴加速计时，也不合入远端多跳缺失
        wk.dep_miss = {("pa", "loc_m"): now - 50}
        wk._update_dep_miss({("pa", "loc_m")}, {("pa", "loc_m"), ("pa", "far_m")}, {}, {"valid": True, "stale": True}, now)
        self.assertAlmostEqual(wk.dep_miss[("pa", "loc_m")], now - 50.0)
        self.assertEqual(wk.dep_miss_far, set())
        # 空依赖与无成组快路径：直接清空 14 项状态，不进入 _dep_disk_state
        wk.dep_idx, wk.dead, wk.dep_board_stale = {("pa", "x"): "done"}, {("pa", "y")}, {("pa", "z"): 99.0}
        with mock.patch.object(wk, "_dep_disk_state", side_effect=AssertionError("should short-circuit")):
            wk.dep_state([], now)
        self.assertEqual((wk.dep_idx, wk.dead, wk.dep_where, wk.dep_lanes, wk.dep_miss, wk.dep_miss_far), ({}, set(), {}, [], {}, set()))
        self.assertEqual((wk.dep_board_ends, wk.dep_board_stale, wk.dep_board_lanes, wk.dead_deps, wk._dead_deps_now), ({}, {}, [], {}, now))


class SharedComponentsPureTest(SmallTest):
    """Issue #920 P2b：worker.pure.shared_components 物理机-共享来源二分图确定性连通分量测试。"""

    def test_shared_components_disjoint_chain_cycle_and_order_invariance(self):
        self.assertEqual(P.shared_components({}), [])
        self.assertEqual(P.shared_components({"pool": ["h2", "h1", "h1"]}), [(["pool"], ["h1", "h2"])])
        # 不重叠两组严格分离；空主机集组保持独立不误合并
        disjoint = P.shared_components({"b": ["h3", "h4"], "a": ["h1", "h2"], "empty": []})
        self.assertEqual(disjoint, [(["a"], ["h1", "h2"]), (["b"], ["h3", "h4"]), (["empty"], [])])
        # 链式重叠：a={h1,h2}, b={h2,h3}, c={h3,h4} 合为单分量；d={h5} 独立
        e1 = {"c": ["h4", "h3"], "d": ["h5"], "a": ["h2", "h1"], "b": ["h3", "h2"]}
        e2 = {"a": ["h1", "h2"], "b": ["h2", "h3"], "c": ["h3", "h4"], "d": ["h5"]}
        want = [(["a", "b", "c"], ["h1", "h2", "h3", "h4"]), (["d"], ["h5"])]
        self.assertEqual(P.shared_components(e1), want)
        self.assertEqual(P.shared_components(e2), want)
        # 环状重叠与混合 pool/domain 分组键
        cyc = P.shared_components({"domain/p1": ["h2", "h1"], "pool:x": ["h3", "h2"], "domain/p2": ["h1", "h3"]})
        self.assertEqual(cyc, [(["domain/p1", "domain/p2", "pool:x"], ["h1", "h2", "h3"])])
