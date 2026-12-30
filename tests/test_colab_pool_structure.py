"""统一 Colab 池的导入边界与旧入口覆盖、恢复契约。"""
from __future__ import annotations

from graphlib import TopologicalSorter
from pathlib import Path
from unittest import mock

from labmon import colabpool as CLP
from labmon.colab_pool import attempts, billing, grab, leases, model, pools, provider, views
from tests.sizes import SmallTest
from tools import complexity_gate
from tools.import_graph import scan_context, scan_import_graphs


class ColabPoolStructureTest(SmallTest):
    TEST_DEADLINE_S = 15.0

    def test_submodules_have_no_cycle_or_facade_import(self) -> None:
        """函数内的延迟导入也不能绕回门面或其他上层模块形成环。"""
        graph = TopologicalSorter()
        top, delayed = scan_import_graphs()
        for src, dst in top | delayed:
            if src == "labmon.colab_pool" or src.startswith("labmon.colab_pool."):
                self.assertNotEqual(dst, "labmon.colabpool", src)
                if dst == "labmon.colab_pool" or dst.startswith("labmon.colab_pool."):
                    graph.add(src, dst)
        self.assertIn("labmon.colab_pool.model", tuple(graph.static_order()))

    def test_pool_uses_shared_function_metrics(self) -> None:
        """真实池函数只按增量管控，验证统一扫描涵盖池子包和新增逻辑。"""
        root = Path(__file__).resolve().parents[1]
        pool = root / "labmon/colab_pool"
        scanned = set(scan_context(root).files)
        self.assertFalse({p.relative_to(root).as_posix() for p in pool.rglob("*.py")} - scanned)
        rel = "labmon/colab_pool/model.py"
        source = (root / rel).read_text(encoding="utf-8")
        self.assertTrue(complexity_gate.measure(source, rel))
        padding = "\n" + "# 注释\n" * 151
        self.assertEqual(complexity_gate.compare({rel: source}, {rel: padding + source}), [])
        extra = "\ndef added(x):\n" + "    if x: return x\n" * 16
        errors = complexity_gate.compare({rel: source}, {rel: source + extra})
        self.assertIn(rel, errors[0])
        self.assertIn(":added ", errors[0])

    def test_facade_patches_and_restores_consumers(self) -> None:
        for name, consumers in (
            ("_rename_migrated_file", (pools,)),
            ("target_allowed", (model, views)),
            ("_notify_colab_grab", (model, provider, grab)),
            ("confirm_instance_stopped", (attempts, provider)),
            ("on_ephemeral_agent_synced", (leases,)),
            ("CU_UNIT_SCALE", (model, billing)),
        ):
            original = getattr(CLP, name)
            with self.subTest(name=name):
                with mock.patch("labmon.colabpool." + name) as replacement:
                    for consumer in consumers:
                        self.assertIs(getattr(consumer, name), replacement)
                for consumer in consumers:
                    self.assertIs(getattr(consumer, name), original)
        with mock.patch.object(CLP.util, "now", return_value=42):
            self.assertEqual(pools.util.now(), 42)
