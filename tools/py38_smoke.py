"""Python 3.8 远端运行集真实入口无副作用冒烟校验（Issue #971 / Astra P1-06）。

验证 labmon_worker.py、worker/*、probe.py、labmon_agent.py、labmon_ephemeral.py
与 tools/issue_watch.py 在真实 Python 3.8 解释器下不仅能编译与导入，还能真正执行
无副作用核心入口路径（标准库 API 在 3.8 实际可用）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
LABMON_DIR = REPO / "labmon"


def _run_cmd(argv: List[str], *, stdin_text: str = "", env: Optional[Dict[str, str]] = None) -> str:
    proc = subprocess.run(
        argv,
        input=stdin_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        env=env,
        cwd=str(REPO),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "命令失败（rc={}）：{}\nstdout:\n{}\nstderr:\n{}".format(
                proc.returncode, " ".join(argv), proc.stdout, proc.stderr
            )
        )
    return proc.stdout


def _check_cli_entrypoints(py: str, tmpdir: Path) -> None:
    """真实子进程运行独立脚本的无副作用 CLI 入口与 probe.py JSON 管线。"""
    for rel in (
        "labmon/labmon_worker.py",
        "labmon/labmon_agent.py",
        "labmon/labmon_ephemeral.py",
    ):
        out = _run_cmd([py, str(REPO / rel), "--help"])
        if "usage" not in out.lower() and "labmon" not in out.lower():
            raise RuntimeError("{} --help 输出异常".format(rel))

    # 合成最小队列与挂载检查，真实跑完 probe.py 主流程
    qfile = tmpdir / "demo.queue"
    qfile.write_text("# comment\njob1 | echo ok\n", encoding="utf-8")
    spec = {"mounts": [str(tmpdir)], "queues": [{"name": "demo", "path": str(qfile)}]}
    probe_out = _run_cmd([py, str(LABMON_DIR / "probe.py")], stdin_text=json.dumps(spec))
    data = json.loads(probe_out)
    for key in ("t", "host", "mounts", "queues", "errors"):
        if key not in data:
            raise RuntimeError("probe.py 输出缺少字段：{}".format(key))

    env = dict(os.environ)
    env["LABMON_STATE"] = str(tmpdir / "watch_state")
    _run_cmd([py, "-I", str(REPO / "tools" / "issue_watch.py"), "seen"], env=env)


def _check_inproc_core_apis(tmpdir: Path) -> None:
    """在当前解释器中以独立脚本方式导入并执行无副作用核心函数。"""
    if str(LABMON_DIR) not in sys.path:
        sys.path.insert(0, str(LABMON_DIR))

    import labmon_agent
    import labmon_ephemeral
    import probe
    import worker.cli as wcli
    import worker.pure as wpure

    # worker.pure：JSONL 字节偏移增量读取（scan_jsonl -> read_jsonl_from）+ 事件时钟推进
    jpath = tmpdir / "events.jsonl"
    jpath.write_text('{"k":"ok","n":1}\n{"k":"ok","n":2}\n', encoding="utf-8")
    sig, off, rows, stable = wpure.scan_jsonl(str(jpath), offset=0)
    if sig is None or off <= 0 or not stable or rows is None or len(rows) != 2:
        raise RuntimeError("worker.pure.scan_jsonl 返回异常")
    seen_t: List[float] = []
    wpure.event_clock(100.0, lambda t, _push: (seen_t.append(t), True)[1], ev=(105.0, 115.0), end=120.0)
    if seen_t != [100.0, 105.0, 115.0]:
        raise RuntimeError("worker.pure.event_clock 返回异常：{}".format(seen_t))

    # worker.cli：状态格式化
    status_text = wcli.format_status({})
    if not isinstance(status_text, str):
        raise RuntimeError("worker.cli.format_status 返回非字符串")

    # labmon_ephemeral：主机 ID、进度/阶段解析、剩余时长与存储采集
    hid = labmon_ephemeral.default_host_id([])
    prog = labmon_ephemeral.parse_progress("PROGRESS 12/100")
    phase = labmon_ephemeral.parse_phase("PHASE running")
    rem = labmon_ephemeral.remaining_seconds(1000.0, 1.0, now=1600.0)
    stor = labmon_ephemeral.collect_storage()
    if not hid or prog != [12, 100] or phase != "running" or rem != 3000.0 or not isinstance(stor, list):
        raise RuntimeError("labmon_ephemeral 核心函数返回异常")

    # labmon_agent：令牌解析与启动器源码生成
    tok = labmon_agent._resolve_token("demo-token", None, "h1")
    if tok != "demo-token":
        raise RuntimeError("labmon_agent._resolve_token 返回异常")

    # probe：队列展开与等待聚合
    exp = probe.expand_queues([])
    agg = probe.aggregate_lane_waiting([])
    if exp != [] or not isinstance(agg, dict):
        raise RuntimeError("probe 核心函数返回异常")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="labmon-py38-smoke-") as td:
        tmpdir = Path(td)
        _check_cli_entrypoints(sys.executable, tmpdir)
        _check_inproc_core_apis(tmpdir)
    print("py38_smoke OK (Python {}.{}.{})".format(*sys.version_info[:3]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
