"""推演子包的 Python 3.8 语法和独立导入检查。"""
import ast
import os
import subprocess
import sys
from pathlib import Path

from tests.sizes import LargeTest


class ForecastSmoke(LargeTest):
    def test_process_import(self):
        root = Path(__file__).resolve().parents[1] / "labmon"
        path = root / "worker/forecast/process.py"
        ast.parse(path.read_text(), feature_version=(3, 8))
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from worker.forecast.process import FORECAST_PROCESS, ForecastProcess, _child; "
                "assert _child.__module__ == 'worker.forecast.process'; "
                "assert FORECAST_PROCESS == bool(int(sys.argv[2]))")
        for mode in ("0", "1"):
            env = dict(os.environ, LABMON_FORECAST_PROCESS=mode, LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1")
            subprocess.run([sys.executable, "-IBS", "-c", code, str(root), mode], env=env, check=True, timeout=15)
