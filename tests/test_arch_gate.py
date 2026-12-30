"""全量循环、四层依赖和文件增长提示的仓库与合成回归。"""
import io
import json
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.sizes import LargeTest, SmallTest
from tools import arch_gate as gate


class ArchGateTest(SmallTest):
    TEST_DEADLINE_S = 15.0

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "tools/arch_baseline.json"
        self.path.parent.mkdir()
        self.baseline()

    def baseline(self, cycles=()) -> None:
        data = {"cycles": cycles}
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
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["cycles"], [["labmon.a", "labmon.b"]])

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

    def test_growth_never_blocks_or_writes_caps(self) -> None:
        old = "work()\n" * 800
        self.source("old.py", old + "fix()\nsave()\n")
        self.source("new.py", "work()\n" * 601)
        with redirect_stdout(io.StringIO()) as out:
            errors = gate.check(self.root, update=True, previous={"labmon/old.py": old, "labmon/new.py": None})
        self.assertEqual(errors, [])
        self.assertNotIn("old.py", out.getvalue())
        self.assertIn("new.py", out.getvalue())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"cycles": []})

    def test_growth_thresholds(self) -> None:
        for before, after, warn in [(600, 680, False), (600, 681, True), (1800, 1890, False),
                                    (1800, 1891, True), (1499, 1500, True), (2999, 3000, True),
                                    (4999, 5000, True), (5001, 5000, False)]:
            with self.subTest(before=before, after=after):
                self.assertEqual(bool(gate.size_hint("a.py", before, after)), warn)

    def test_expanding_existing_cycle_fails(self) -> None:
        self.baseline([["labmon.a", "labmon.b"]])
        self.source("a.py", "import labmon.b")
        self.source("b.py", "import labmon.a, labmon.c")
        self.source("c.py", "import labmon.b")
        self.assertEqual(gate.check(self.root), ["新增循环模块：labmon.c"])

    def test_enlarging_baseline_cannot_approve_a_cycle(self) -> None:
        self.source("a.py", "import labmon.b")
        self.source("b.py", "import labmon.a")
        self.baseline([["labmon.a", "labmon.b"]])
        with patch.object(gate, "resolve_base", return_value="base"), \
                patch.object(gate, "base_text", return_value='{"cycles": []}'), \
                patch.object(gate, "changed_sources", return_value={}):
            self.assertIn("新增循环模块", gate.check(self.root, base_ref="base")[0])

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


class RepositoryArchTest(LargeTest):
    def test_repository(self) -> None:
        errors = gate.check()
        self.assertEqual(errors, [], "\n".join(errors))
