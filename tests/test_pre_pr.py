"""本地开 PR 前一键预检入口（tests/run.py pre-pr）单元测试（Issue #1313）。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Mapping, Sequence
from unittest import mock

from tests import run as runner
from tests.sizes import MediumTest, SmallTest


def _touch_fake_exe(bin_dir: Path, name: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".cmd" if os.name == "nt" else ""
    exe = bin_dir / f"{name}{suffix}"
    exe.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        exe.chmod(0o755)
    return exe


def _setup_fake_toolchain(root: Path) -> tuple[Path, Path, dict[str, str]]:
    home = root / "home"
    sys_bin = root / "sys_bin"
    _touch_fake_exe(home / ".local" / "bin", "flake8")
    _touch_fake_exe(home / ".npm" / "_npx" / "hash_py" / "node_modules" / ".bin", "pyright")
    _touch_fake_exe(home / ".npm" / "_npx" / "hash_ts" / "node_modules" / ".bin", "tsc")
    _touch_fake_exe(sys_bin, "python3.8")
    base_env = {"PATH": str(sys_bin)}
    return home, sys_bin, base_env


class PrePrCheckSmallTest(SmallTest):
    """验证 pre-pr 动态棘轮发现、安全隔离环境、命令拼装、工具缺失提示与失败短路行为。"""

    def test_discover_ratchet_targets_covers_all_repo_and_future_ratchets(self) -> None:
        actual = runner.discover_ratchet_targets()
        expected_core = {
            "tests/test_web_dist_ratchet.py",
            "tests/test_arch_ratchet.py",
            "tests/test_artifact_smoke.py",
            "tests/test_caps_ratchet.py",
            "tests/test_help_docs_ratchet.py",
            "tests/test_suite_ratchet.py",
            "tests/test_utf8_encoding.py",
        }
        self.assertTrue(expected_core.issubset(set(actual)), f"漏掉存量棘轮：{expected_core - set(actual)}")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            tdir = repo / "tests"
            tdir.mkdir()
            for fname in ("test_z_ratchet.py", "test_a_ratchet_extra.py", "test_utf8_encoding.py", "test_other.py"):
                (tdir / fname).write_text("# synthetic\n", encoding="utf-8")
            discovered = runner.discover_ratchet_targets(tdir, repo_root=repo)
            self.assertEqual(
                discovered,
                [
                    "tests/test_a_ratchet_extra.py",
                    "tests/test_z_ratchet.py",
                    "tests/test_utf8_encoding.py",
                ],
            )
            self.assertEqual(runner.discover_ratchet_targets(repo / "empty_tests", repo_root=repo), [])

    def test_build_pre_pr_env_injects_isolation_and_fallback_tool_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, sys_bin, base_env = _setup_fake_toolchain(root)
            env = runner.build_pre_pr_env(
                base_env,
                state_dir=root / "st",
                hosts_path=root / "hosts.toml",
                home_dir=home,
            )
            self.assertEqual(env["LABMON_FAKE_DISK_FREE_GB"], "200")
            self.assertEqual(env["LABMON_NO_NOTIFY"], "1")
            self.assertEqual(env["LABMON_NO_KEYCHAIN"], "1")
            self.assertEqual(env["LABMON_LAN"], "off")
            self.assertEqual(env["LABMON_REQUIRE_TSC"], "1")
            self.assertEqual(env["LABMON_NO_HOSTCHECK"], "1")
            path_parts = env["PATH"].split(os.pathsep)
            self.assertEqual(path_parts[0], str(sys_bin))
            self.assertIn(str(home / ".local" / "bin"), path_parts)
            self.assertTrue(any("hash_py" in p for p in path_parts))
            self.assertTrue(any("hash_ts" in p for p in path_parts))

    def test_pre_pr_extends_shared_isolation_only_with_tool_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, _, base = _setup_fake_toolchain(root)
            base["LABMON_FAKE_DISK_FREE_GB"] = ""
            paths = {"state_dir": root / "state", "hosts_path": root / "hosts.toml"}
            expected = runner._make_isolated_env(base, **paths)
            with mock.patch.object(runner, "_make_isolated_env", wraps=runner._make_isolated_env) as build:
                actual = runner.build_pre_pr_env(base, **paths, home_dir=home)
            build.assert_called_once()
            self.assertEqual(actual, {**expected, "LABMON_REQUIRE_TSC": "1", "PATH": actual["PATH"]})
            self.assertEqual(actual["LABMON_FAKE_DISK_FREE_GB"], "")
            self.assertEqual(actual["PYTHONUNBUFFERED"], "1")
            self.assertEqual(actual["LABMON_STATE"], str(paths["state_dir"]))
            self.assertEqual(actual["LABMON_HOSTS"], str(paths["hosts_path"]))

    def test_build_pre_pr_steps_modes_and_command_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, _sys_bin, base_env = _setup_fake_toolchain(root)
            env = runner.build_pre_pr_env(
                base_env, state_dir=root / "st", hosts_path=root / "h.toml", home_dir=home,
            )
            cases = [
                ("default_full", False, (), 1, ["git-diff-check", "ratchets", "flake8", "type-gate", "py38-smoke", "fast-tests"]),
                ("ratchets_only", True, (), 1, ["git-diff-check", "ratchets", "flake8", "type-gate", "py38-smoke"]),
                ("with_extra_target", True, ("tests.test_pure",), 1, ["git-diff-check", "ratchets", "flake8", "type-gate", "py38-smoke", "extra-targets"]),
                ("parallel_fast", False, (), 4, ["git-diff-check", "ratchets", "flake8", "type-gate", "py38-smoke", "fast-tests"]),
            ]
            for label, ratchets_only, extra, workers, exp_keys in cases:
                with self.subTest(mode=label):
                    steps = runner.build_pre_pr_steps(
                        repo_root=root, tests_dir=runner.TESTS_DIR, env=env, ratchets_only=ratchets_only, extra_targets=extra,
                        workers=workers, python_exe="/usr/bin/python3.11", home_dir=home,
                    )
                    self.assertEqual([s.key for s in steps], exp_keys)
                    self.assertTrue(all(s.missing_error is None for s in steps))
                    self.assertEqual(steps[0].commands, (["git", "diff", "--check"], ["git", "diff", "--cached", "--check"]))
                    self.assertIn(str(runner.TESTS_DIR / "test_help_docs_ratchet.py"), steps[1].commands[0])
                    self.assertEqual(steps[2].commands[0][-4:], ["--select=F", "--max-line-length=200", "labmon", "tools"])
                    gate = str((root / "tools" / "type_gate.py").resolve())
                    self.assertEqual([cmd[-2:] for cmd in steps[3].commands], [[gate, "pyright"], [gate, "checkjs"]])
                    self.assertEqual(steps[4].commands[0][1:], ["-IBS", str((root / "tools" / "py38_smoke.py").resolve())])
                    if label == "parallel_fast":
                        self.assertEqual(steps[5].commands[0][-2:], ["--workers", "4"])

    def test_ruff_and_precise_ratchet_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, sys_bin, env = _setup_fake_toolchain(root)
            exe = _touch_fake_exe(sys_bin, "ruff")
            steps = runner.build_pre_pr_steps(env=env, home_dir=home, workers=2)
            self.assertEqual(steps[2].commands[0], [str(exe), "check", "--select", "F", "labmon", "tools"])
            first, last = steps[1].commands[0], steps[-1].commands[0]
            self.assertEqual(first[first.index("--report")+1], last[last.index("--_passed-ratchets")+1])
            receipt = root / "result.json"
            suite = runner.discover_tests(["tests.test_pre_pr.PrePrCheckSmallTest"])
            ids = [c.id() for c in runner._iter_cases(suite)]
            data = dict(ok=True, selected_total=2, selected_ids=ids[:2],
                        tests=[dict(id=ids[0], status="passed"), dict(id=ids[1], status="skipped")])
            receipt.write_text(json.dumps(data), encoding="utf-8")
            rest = runner._exclude_passed(suite, receipt)
            self.assertEqual([c.id() for c in rest], ids[1:])
            self.assertEqual(suite.countTestCases(), len(ids))
            for invalid in (dict(data, ok=False), dict(data, selected_ids=["missing"])):
                receipt.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaises(ValueError):
                    runner._exclude_passed(suite, receipt)

    def test_web_gates_with_local_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, _, env = _setup_fake_toolchain(root)
            (root / "web/node_modules").mkdir(parents=True)
            steps = runner.build_pre_pr_steps(repo_root=root, tests_dir=runner.TESTS_DIR, env=env, home_dir=home)
            self.assertEqual([step.key for step in steps[-3:]], ["py38-smoke", "web-gates", "fast-tests"])
            self.assertEqual(steps[-2].commands, (
                ["npm", "--prefix", "web", "run", "typecheck"],
                ["npm", "--prefix", "web", "run", "test"],
                ["npm", "--prefix", "web", "run", "build"],
                ["git", "diff", "--exit-code", "--", "labmon/web_dist"],
            ))


class PrePrExecutionTest(MediumTest):
    """执行阶段会启动真实线程，所有外部命令均使用桩。"""

    def test_run_pre_pr_cli_short_circuits_on_failure_and_passes_when_green(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, _sys_bin, base_env = _setup_fake_toolchain(root)
            cases = [
                ("all_green", [], None, 0, 8, "PASS: 全部 6 项门禁通过"),
                ("fail_step2_ratchets", [], "--size", 1, 7, "已执行 5/6 项，1 项失败"),
                ("fail_step1_cached_diff", [], "--cached", 3, 2, "FAIL(rc=3)"),
            ]
            for label, argv, fail_arg, fail_rc, exp_calls, exp_text in cases:
                with self.subTest(case=label):
                    called: list[list[str]] = []

                    def _fake_runner(cmd: Sequence[str], *, cwd: Path, env: Mapping[str, str], stream: object) -> int:
                        called.append(list(cmd))
                        self.assertEqual(env.get("LABMON_REQUIRE_TSC"), "1")
                        if fail_arg in cmd:
                            return fail_rc
                        return 0

                    buf = io.StringIO()
                    rc = runner.run_pre_pr_cli(
                        argv, repo_root=root, tests_dir=runner.TESTS_DIR, stream=buf, base_env=base_env, home_dir=home, cmd_runner=_fake_runner,
                    )
                    self.assertEqual(rc, fail_rc)
                    self.assertEqual(len(called), exp_calls)
                    self.assertIn(exp_text, buf.getvalue())
            with mock.patch.object(runner, "run_pre_pr_cli", return_value=0) as m_cli:
                self.assertEqual(runner.main(["pre-pr", "--ratchets-only"]), 0)
                m_cli.assert_called_once_with(["--ratchets-only"], stream=None)

    def test_parallel_commands_start_together_and_failures_print_in_order(self) -> None:
        barrier = threading.Barrier(5, timeout=5)

        def run(cmd, *, stream, **kwargs):
            if cmd[0] == "git":
                return 0
            barrier.wait()
            if cmd[-1] in ("pyright", "checkjs"):
                stream.write(f"{cmd[-1]} 出错\n")
                return 7 if cmd[-1] == "pyright" else 8
            return 0

        with tempfile.TemporaryDirectory() as td:
            home, _, base = _setup_fake_toolchain(Path(td))
            buf = io.StringIO()
            rc = runner.run_pre_pr_cli(["--ratchets-only"], repo_root=Path(td), tests_dir=runner.TESTS_DIR, stream=buf, base_env=base, home_dir=home, cmd_runner=run)
            self.assertEqual(rc, 7)
            text = buf.getvalue()
            self.assertLess(text.index("pyright 出错"), text.index("checkjs 出错"))
            self.assertIn("rc=8", text)
            self.assertIn("[PASS] 5/5", text)

    def test_missing_flake8_or_py38_reports_clear_error_without_silent_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_home = root / "empty_home"
            only_flake8_home = root / "only_flake8"
            _touch_fake_exe(only_flake8_home / ".local" / "bin", "flake8")
            cases = [
                ("missing_flake8", empty_home, 3, "未找到 flake8"),
                ("missing_py38", only_flake8_home, 5, "未找到 python3.8"),
            ]
            for label, home, exp_step_no, exp_err in cases:
                with self.subTest(case=label):
                    buf = io.StringIO()
                    rc = runner.run_pre_pr_cli(
                        ["--ratchets-only"],
                        repo_root=root, tests_dir=runner.TESTS_DIR, stream=buf,
                        base_env={"PATH": str(root / "no_bin")},
                        home_dir=home,
                        allow_py_flake8_module=False,
                        cmd_runner=lambda cmd, **kw: 0,
                    )
                    self.assertEqual(rc, 2)
                    out = buf.getvalue()
                    self.assertIn(exp_err, out)
                    self.assertIn(f"[FAIL(rc=2)] {exp_step_no}/5", out)


if __name__ == "__main__":
    unittest.main()
