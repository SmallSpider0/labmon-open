"""检查测试运行器与夹具能否及时释放对象。"""
import contextlib
import gc
import io
import json
import sys
import tempfile
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

from tests import _repo_scan, fixtures, run
from tests.sizes import MediumTest, SmallTest


class RunnerLifetimeTest(SmallTest):
    def setUp(self):
        super().setUp()
        refs = []

        class Probe(SmallTest):
            def test_first(self):
                refs.append(weakref.ref(self))

            def test_second(self):
                gc.collect()
                self.assertIsNone(refs[0]())

        def discover(targets):
            return unittest.defaultTestLoader.loadTestsFromTestCase(Probe)

        self.enterContext(mock.patch.object(run, "discover_tests", discover))
        self.ids = [case.id() for case in discover([])]

    def test_serial_releases_passed_case(self):
        output = io.StringIO()
        rc, report = run.run_tests(workers=1, stream=output)
        self.assertEqual(rc, 0, output.getvalue())
        self.assertEqual(report["passed"], 2)

    def test_shard_releases_passed_case(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            report_path = Path(directory) / "report.json"
            manifest.write_text(json.dumps({"shard_index": 0, "allowed_ids": self.ids}), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as output:
                rc = run._run_worker_manifest(manifest, report_path)
            self.assertEqual(rc, 0, output.getvalue())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["passed"], 2)
            self.assertEqual(report["discovered_total"], 2)


class WorkerLifetimeTest(MediumTest):
    def test_discarded_worker_packages_are_collected(self):
        packages = {fixtures.load_worker({}).__name__ for _ in range(5)}
        self.assertEqual(len(packages), 5)
        gc.collect()
        self.assertFalse([name for name in sys.modules if name.partition(".")[0] in packages])
        live = [obj.__name__ for obj in gc.get_objects()
                if isinstance(obj, types.ModuleType) and obj.__name__.partition(".")[0] in packages]
        self.assertEqual(live, [])

    def test_worker_types_in_other_generic_caches_are_collected(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fixtures, "WORKER_PKG", Path(d)):
            (Path(d) / "__init__.py").write_text(
                "from typing import Callable, Protocol, Sequence, TypeVar\n"
                "T = TypeVar('T')\n"
                "class Solver(Protocol[T]): pass\n"
                "class Job: pass\n"
                "jobs: Sequence[Job]\n"
                "run: Callable[[Job], Job]\n"
                "solver: Solver[Job]\n", encoding="utf-8")
            ref = weakref.ref(fixtures.load_worker({}).Job)
        gc.collect()
        self.assertIsNone(ref())

    def test_missing_and_plain_typing_callbacks(self):
        calls = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fixtures, "WORKER_PKG", Path(d)):
            (Path(d) / "__init__.py").touch()
            with mock.patch.object(fixtures, "typing", types.SimpleNamespace()) as stub:
                fixtures.load_worker({})
                stub._cleanups = [lambda: calls.append(True)]
                fixtures.load_worker({})
        self.assertEqual(calls, [True])


class ScanLifetimeTest(SmallTest):
    def test_ast_shared_only_while_in_use(self):
        root, rel = fixtures.ROOT / "tests" / "..", "tests/_repo_scan.py"
        key = (_repo_scan._norm_root(root), rel)
        tree = _repo_scan.parse_ast(root, rel)
        self.assertIs(tree, _repo_scan._AST_CACHE[key])
        self.assertIs(tree, _repo_scan.parse_ast(fixtures.ROOT, rel))
        ref = weakref.ref(tree)
        del tree
        self.assertIsNone(ref())
        self.assertNotIn(key, _repo_scan._AST_CACHE)

    def test_parse_error_restores_gc_state(self):
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        for enabled in (True, False):
            (gc.enable if enabled else gc.disable)()
            with mock.patch.object(_repo_scan, "read_text", return_value="("), self.assertRaises(SyntaxError):
                _repo_scan.parse_ast(fixtures.ROOT, "invalid.py")
            self.assertEqual(gc.isenabled(), enabled)
