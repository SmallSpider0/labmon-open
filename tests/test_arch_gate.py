"""全量循环、四层依赖和行数预算的仓库与合成回归。"""
import json
import tempfile
from pathlib import Path

from tests.sizes import SmallTest
from tools import arch_gate as gate


class ArchGateTest(SmallTest):
    TEST_DEADLINE_S = 15.0

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "tools/arch_baseline.json"
        self.path.parent.mkdir()
        self.baseline()

    def baseline(self, cycles=(), **limits) -> None:
        data = {"cycles": cycles, "line_limits": limits}
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def source(self, name: str, text: str) -> None:
        path = self.root / "labmon" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_delayed_cycle_replaces_member(self) -> None:
        self.baseline([["labmon.a", "labmon.b"]])
        self.source("a.py", "from labmon import c as other")
        self.source("b.py", "")
        self.source("c.py", "async def load():\n    from . import a")
        before = self.path.read_bytes()
        self.assertEqual(gate.check(self.root, update=True), ["新增循环模块：labmon.c"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_merge_and_split(self) -> None:
        self.baseline([["labmon.a", "labmon.b"], ["labmon.c", "labmon.d"]])
        self.source("a.py", "import labmon.b")
        self.source("b.py", "import labmon.a, labmon.c")
        self.source("c.py", "from . import b")
        self.assertIn("合并", gate.check(self.root)[0])
        self.source("c.py", "")
        self.assertEqual(gate.check(self.root, update=True), [])
        self.assertEqual(json.loads(self.path.read_text())["cycles"], [["labmon.a", "labmon.b"]])

    def test_layers(self) -> None:
        self.source("api.py", "from . import serve")
        self.source("api/view.py", "from .. import app, domain, infra, api")
        self.source("app/job.py", "from labmon import collect, infra, app, domain")
        self.source("infra/db.py", "from ..domain import model\nimport labmon.infra")
        self.source("domain/__init__.py", "import pathlib\nfrom . import model")
        self.assertEqual(gate.check(self.root), [])
        self.source("domain/model.py", "def f():\n    from .. import infra, collect\nimport external")
        self.source("infra/db.py", "from labmon.app import job")
        self.source("app/job.py", "import labmon.api.view as view\nfrom ..serve import route")
        self.source("api/view.py", "from labmon import overview")
        self.assertCountEqual(gate.check(self.root), [
            "labmon/api/view.py:1 api 禁止依赖 labmon.overview",
            "labmon/app/job.py:1 app 禁止依赖 labmon.api.view",
            "labmon/app/job.py:2 app 禁止依赖 labmon.serve",
            "labmon/domain/model.py:3 domain 禁止依赖 external",
            "labmon/domain/model.py:2 domain 禁止依赖 labmon.infra",
            "labmon/domain/model.py:2 domain 禁止依赖 labmon.collect",
            "labmon/infra/db.py:1 infra 禁止依赖 labmon.app",
        ])

    def test_limits_never_increase(self) -> None:
        self.baseline(**{"labmon/old.py": 800})
        self.source("old.py", "\n" * 801)
        self.source("worker/new.py", "\n" * 601)
        self.assertEqual(gate.check(self.root, update=True), [
            "labmon/old.py 共 801 行，上限 800 行",
            "labmon/worker/new.py 共 601 行，上限 600 行",
        ])
        self.source("worker/new.py", "\n" * 600)
        for lines, cap in [(800, 800), (650, 730), (600, None)]:
            self.source("old.py", "\n" * lines)
            self.assertEqual(gate.check(self.root, update=True), [])
            limits = json.loads(self.path.read_text())["line_limits"]
            self.assertEqual(limits.get("labmon/old.py"), cap)

    def test_client_imports(self) -> None:
        self.source("serve.py", "")
        self.source("serve_tools.py", "")
        self.source("colab_pool/model.py", "")
        self.source("client.py", "import labmon.serve_tools\ndef delayed():\n    from . import serve\n"
                                 "async def later():\n    from .serve import serve")
        self.assertEqual(gate.check(self.root), [])
        before = self.path.read_bytes()
        for code in ("import labmon.serve", "from . import serve", "from .serve import serve",
                     "try:\n    from . import serve\nexcept ImportError: pass", "if False:\n    import labmon.serve"):
            with self.subTest(code=code):
                self.source("client.py", code)
                self.assertEqual(gate.check(self.root), ["客户端顶层导入服务端：labmon.client → labmon.serve"])
                self.assertEqual(self.path.read_bytes(), before)
        self.source("client.py", "from . import a, b")
        self.source("a.py", "from . import b")
        self.source("b.py", "from .colab_pool import model")
        self.assertEqual(gate.check(self.root), [
            "客户端顶层导入服务端：labmon.client → labmon.b → labmon.colab_pool.model"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_repository(self) -> None:
        errors = gate.check()
        self.assertEqual(errors, [], "\n".join(errors))
