"""按实际下发字节验收远端 Python 产物。子进程不加载仓库、用户配置或第三方包。"""
import ast
import base64
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import zipfile
import zlib
from unittest import mock

from labmon import colab_drive, colab_launch, colab_relay as relay, exthost, labmon_agent, link, probe_source
from labmon import workerctl as W
from tests import _repo_scan, fixtures, run
from tests._artifact_check import check_source, missing_globals
from tests.sizes import LargeTest, SmallTest


class SymbolTest(SmallTest):
    def test_bindings(self):
        check_source("""
from __future__ import annotations
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from typing import Any
try:
    import math as maths
except ImportError as exc:
    print(exc)
    maths = None

class A:
    value = __name__, __file__, __builtins__, __doc__, __package__, __spec__, __annotations__
    alias = value
    def method(self, arg: Any):
        def inner():
            return [maths.ceil(x) for x in arg if x]
        return inner
""", "bindings.py")

    def test_missing_in_every_scope(self):
        source = """
print(module_missing)
class A:
    local = class_missing
    def method(self):
        global declared_only
        def inner():
            return [lost(x) for x in items()] + [declared_only, local]
        return inner, method_missing
"""
        self.assertEqual(missing_globals(source, "broken.py"),
                         {"module_missing", "class_missing", "local", "lost", "items", "declared_only", "method_missing"})
        with self.assertRaisesRegex(AssertionError, "broken.py.*lost"):
            check_source(source, "broken.py")

    def test_syntax_and_compiler(self):
        for source in ("match x:\n case _: pass", "return 1"):
            with self.subTest(source=source), self.assertRaises(SyntaxError):
                check_source(source, "broken.py")


# 执行原封装与内层加载，只在分派前替换操作，避免采样、发信号或拉起进程。
_LOAD_RELAY = """
import runpy, sys
def load(code, ns):
    exec(code, ns)
    assert callable(ns[entry])
    ns[entry] = lambda args: {'loaded': entry}
for entry in sys.argv[1:]:
    runpy.run_path(entry + '.py', init_globals={'exec': load})
"""
_IMPORT_ALL = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
for name in json.loads(sys.argv[2]):
    module = importlib.import_module(name)
    assert module.__file__.startswith(sys.argv[1]), name
"""


def _standalone_names():
    """按调用点收集文件名。带 script 的内联脚本须经过各自的真实生成函数。"""
    root = W.HERE.parent
    for _, rel in _repo_scan.iter_files(root, "labmon"):
        if "probe_source" not in _repo_scan.read_text(root, rel):
            continue
        tree = _repo_scan.parse_ast(root, rel)
        aliases = {item.asname or item.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                   and n.module == "probe_source" for item in n.names if item.name == "standalone"}
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            fn = call.func
            if ((isinstance(fn, ast.Name) and fn.id in aliases)
                    or (isinstance(fn, ast.Attribute) and fn.attr == "standalone")):
                yield ast.literal_eval(call.args[0])


def _unpack(encoded):
    return zlib.decompress(base64.b64decode(encoded))


class ArtifactSmokeTest(LargeTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = run._make_isolated_env(
            dict(fixtures.no_host(self.root), HOME=str(self.root), LABMON_HOME=str(self.home),
                 PATH=str(self.root), TMPDIR=str(self.root), **{k: os.environ[k] for k in ("SystemRoot",) if k in os.environ}),
            state_dir=self.root / "state", hosts_path=self.root / "hosts.toml")

    def _run(self, *args, stdin=""):
        proc = subprocess.run([sys.executable, "-IBS", *args], cwd=self.root, env=self.env,
                              input=stdin, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _write(self, name, source, **kwargs):
        tree = check_source(source, name, **kwargs)
        path = self.root / name
        path.write_bytes(source.encode())
        return tree

    def _import_all(self, directory, sources):
        modules = []
        for name, data in sources.items():
            if not name.endswith(".py"):
                continue
            check_source(data.decode(), name)
            if name != "__main__.py":
                modules.append(name[:-3].replace("/", ".").removesuffix(".__init__"))
        self.assertIn("worker", modules)
        self._run("-c", _IMPORT_ALL, str(directory), json.dumps(modules))

    def test_zipapp(self):
        path = self.root / "worker.pyz"
        path.write_bytes(W.worker_zipapp_bytes())
        with zipfile.ZipFile(path) as archive:
            sources = {name: archive.read(name) for name in archive.namelist()}
        required = {"_ephemeral_runtime.py", "__main__.py", "probe.py", "labmon_worker.py", *W.worker_tree_files()}
        self.assertFalse(required - sources.keys())
        self._import_all(path, sources)
        self.assertIn("--unassign", self._run(path, "ephemeral", "--help"))
        self.assertIn("--daemon", self._run(path, "worker", "--help"))

    def test_resident_worker(self):
        # 只替换 git 读源，确保分支上未提交的改动也走常驻 worker 的真实打包器。
        with mock.patch.object(W, "committed", probe_source._package_source), \
                mock.patch.object(W, "committed_tree", return_value=W.worker_tree_files()):
            encoded, _ = W.worker_bundle()
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(encoded)), mode="r:gz") as archive:
            sources = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
        self.assertFalse({"labmon_worker.py", *W.worker_tree_files()} - sources.keys())
        for name, data in sources.items():
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self._import_all(self.home, sources)
        self.assertIn("--daemon", self._run("-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                                             "import labmon_worker; sys.exit(labmon_worker.main())", str(self.home), "--help"))

    def test_single_files(self):
        names = set(_standalone_names())
        required = {"labmon_agent.py", "probe.py", "接入自检"}
        self.assertTrue(required <= names)
        for name in sorted(names):
            with self.subTest(name=name):
                source = exthost._test_py() if name == "接入自检" else probe_source.standalone(name)
                tree = self._write(name, source)
                # 独立文件通过 exec 在单独的模块内加载 AMD 解析器。
                inlines = [n.value.args[0] for n in tree.body if isinstance(n, ast.Expr)
                           and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                           and n.value.func.id == "exec"]
                if name in required:
                    self.assertTrue(inlines)
                for inline in inlines:
                    check_source(ast.literal_eval(inline), name + "/内联模块")
                if name not in required:
                    self._run("-c", "import runpy, sys; runpy.run_path(sys.argv[1])", name)
        self.assertIn("install", self._run("labmon_agent.py", "--help"))
        self.assertEqual(json.loads(self._run("接入自检", str(self.home)))["data_root"], str(self.home))
        self._write("launcher.py", labmon_agent._build_win_launcher_source(str(self.home), "labmon_agent.py"))
        self._run("-c", "import runpy; p = runpy.run_path('probe.py'); assert callable(p['main']) and p['_amd']; "
                          "assert callable(runpy.run_path('launcher.py')['_main'])")

    def test_ssh_ops(self):
        cmd, payload = link.build_ssh_ops_invocation({}, "queue_ls", with_bundle=True)
        self._write("ops.py", shlex.split(cmd)[-1])
        for name, source in json.loads(_unpack(json.loads(payload)["bundle"])).items():
            check_source(source, "worker/" + name + ".py")
        self.assertEqual(json.loads(self._run("ops.py", stdin=payload)), {"ok": True, "items": []})

    def test_relay(self):
        self._write("relay.py", relay.remote_source())
        self._run("-c", "import runpy; runpy.run_path('relay.py')")
        for entry in relay._REMOTE_ENTRIES:
            with self.subTest(entry=entry):
                name = entry + ".py"
                tree = self._write(name, relay.build_remote_py_source(entry, {}))
                call = tree.body[-2].value
                inner = ast.literal_eval(call.args[0])
                self.assertEqual(inner, relay.remote_source((entry,)))
                check_source(inner, name + "/stdin")
        output = self._run("-c", _LOAD_RELAY, *relay._REMOTE_ENTRIES)
        replies = output.split(relay._END_MARK)
        self.assertEqual([relay.parse_marked_json(item + relay._END_MARK)["loaded"] for item in replies[:-1]],
                         list(relay._REMOTE_ENTRIES))

    def test_relay_cleanup(self):
        # 模拟上传成功后执行失败，取 finally 实际送出的清理脚本。拦截删除，绝不访问远端路径。
        replies = [(0, "", ""), (1, "", "timeout"), (0, "", "")]
        with mock.patch.object(relay.CC, "session_guard"), mock.patch.object(relay.CC, "colab", side_effect=replies) as send:
            with self.assertRaises(relay.ProbeError):
                relay.exec_remote(mock.Mock(), "colab", "launch_detached", {"env": {"TEST": "1"}})
        self._write("cleanup.py", send.call_args.args[3])
        self._run("-c", "import runpy, unittest.mock as m\nwith m.patch('os.unlink') as unlink:\n"
                          " runpy.run_path('cleanup.py')\n unlink.assert_called_once()")

    def test_guard_and_launch(self):
        payload = relay.guard_payload({}, "smoke")
        raw = _unpack(payload["encoded"])
        self.assertEqual(raw, relay.guard_script_bytes())
        self.assertEqual(hashlib.sha256(raw).hexdigest(), payload["sha"])
        self._write("guard.py", raw.decode())
        self._write("labmon_ephemeral.py", _unpack(colab_launch._client_blob()).decode())
        self._write("pure.py", _unpack(colab_launch._pure_blob()).decode())
        self._run("-c", "import runpy; assert callable(runpy.run_path('guard.py')['start']); runpy.run_path('pure.py')")
        self.assertIn("attach", self._run("labmon_ephemeral.py", "--help"))

    def test_drive(self):
        data, sha = colab_drive.sync_script_info()
        path = self.root / "sync.py"
        source = colab_drive._build_remote_stub(env_path=None, payload={}, script_path=str(path),
                                                expected_sha=sha, script_zb64=base64.b64encode(zlib.compress(data)).decode())
        # 首行 exec 将安装器注入外层。无环境文件时只安装脚本，绝不启动同步。
        inner = ast.literal_eval(ast.parse(source).body[0].value.args[0])
        check_source(inner, "install.py")
        self._write("drive.py", source, injected={"install_verified_script"})
        self.assertTrue(relay.parse_marked_json(self._run("drive.py"))["ok"])
        self.assertEqual(path.read_bytes(), data)
        check_source(data.decode(), "sync.py")
        self._run("-c", "import runpy; assert callable(runpy.run_path('sync.py')['main'])")
