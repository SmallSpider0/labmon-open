"""离线合成 CLI，验证单文件、旧包目录与 zipapp 解包后探针。"""
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest import mock
import zipfile

from labmon import collect, exthost, labmon_agent, probe_source, workerctl
from labmon.state import write_atomic
from tests.sizes import LargeTest
from tests.worker.test_amd_sampling import payloads, proc


class AmdProbeTest(LargeTest):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, PATH=str(self.root)))
        self.data = payloads([1])
        self.data["process"]["gpu_data"][0]["process_list"] = [proc(909090, "N/A")]
        self.install()

    def install(self):
        path = self.root / "amd-smi"
        path.write_text("#!" + sys.executable + "\nimport json,sys\nprint(json.dumps(%r[sys.argv[1]]))\n" % self.data)
        path.chmod(0o755)

    def check(self, out):
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["gpu"][0]["backend"], "rocm")
        self.assertEqual(out["gpu"][0]["mem_used"], 1024)
        self.assertIsNone(out["gpu"][0]["util"])
        self.assertTrue(out["gpu_procs_ok"])
        self.assertIsNone(out["gpu_procs"][0]["mem"])
        self.assertEqual(out["gpu_procs"][0]["gpu_uuid"], "rocm-test-1")

    def test_collect_and_committed_probe(self):
        out, err = collect._run_probe({"ssh": ""}, {})
        self.assertIsNone(err)
        self.check(out)
        legacy = self.root / "worker"
        legacy.mkdir()
        (legacy / "__init__.py").write_text("raise AssertionError('不可使用旧包')")
        with mock.patch.object(workerctl, "committed", lambda name: (workerctl.HERE / name).read_text()):
            src = workerctl.committed_probe()
        self.assertEqual(src, probe_source.standalone("probe.py"))
        ast.parse(src, feature_version=(3, 8))
        r = subprocess.run([sys.executable, "-"], cwd=self.root, input=src, text=True, capture_output=True, check=True)
        self.check(json.loads(r.stdout))

    def test_zipapp(self):
        blob = workerctl.worker_zipapp_bytes()
        self.assertLess(len(blob), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            zf.extractall(self.root)
            self.assertIn("worker/amd.py", zf.namelist())
            for name in ("worker/amd.py", "probe.py", "_ephemeral_runtime.py"):
                ast.parse(zf.read(name), feature_version=(3, 8))
        r = subprocess.run([sys.executable, "-I", str(self.root / "probe.py")], text=True, capture_output=True, check=True)
        self.check(json.loads(r.stdout))

    def test_meta(self):
        cmd = [sys.executable, "-c", exthost._test_py(), str(self.root)]
        r = subprocess.run(cmd, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(r.stdout)["gpus"], ["AMD GPU 1, 24576 MiB"])
        agent = labmon_agent.LabmonAgent(["https://example.invalid"], "demo", "", data_root=str(self.root))
        self.assertEqual(agent._collect_meta()["gpus"], json.loads(r.stdout)["gpus"])
        src = probe_source.standalone("labmon_agent.py")
        ast.parse(src, feature_version=(3, 8))
        self.assertIn("class Sampler", src)

    def test_process_failure_and_worker_reuse(self):
        self.data["process"] = {"gpu_data": [{"gpu": 1, "process_list": "NOT_SUPPORTED"}]}
        self.install()
        out, err = collect._run_probe({"ssh": ""}, {})
        self.assertIsNone(err)
        self.assertFalse(out["gpu_procs_ok"])
        self.assertEqual(out["gpu_error"], "process_unavailable")
        self.assertTrue(out["gpu"])
        (self.root / "amd-smi").unlink()
        status = self.root / "status.json"
        card = dict(i=1, uuid="rocm-test-1", name="AMD GPU 1", backend="rocm", used=1024, total=24576)
        st = dict(t=time.time(), info=dict(gpu_backend="rocm", gpus=[card]), gpu_procs_ok=True,
                  gpu_procs=[dict(hpid=909090, uuid=card["uuid"], mb=None)])
        write_atomic(status, json.dumps(st))
        spec = {"worker_status": str(status)}
        out, err = collect._run_probe({"ssh": ""}, spec)
        self.assertIsNone(err)
        self.check(out)
        st.update(gpu_procs_ok=False)
        st["info"]["gpu_error"] = "timeout"
        write_atomic(status, json.dumps(st))
        out, err = collect._run_probe({"ssh": ""}, spec)
        self.assertIsNone(err)
        self.assertEqual(out["gpu"][0]["mem_used"], 1024)
        self.assertEqual(out["gpu_error"], "timeout")
        self.assertFalse(out["gpu_procs_ok"])
        self.assertEqual(out["gpu_procs"], [])
