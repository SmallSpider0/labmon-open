"""Python 3.8 远端运行集真实入口无副作用冒烟校验（Issue #971 / Astra P1-06）。

验证 labmon_worker.py、worker/*、probe.py、labmon_agent.py、labmon_ephemeral.py
与 tools/issue_watch.py 在真实 Python 3.8 解释器下不仅能编译与导入，还能真正执行
无副作用核心入口路径并产出预期结果（标准库 API 在 3.8 实际可用）。
"""
from __future__ import annotations

import base64
import importlib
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


def _check_cli_entrypoints(py: str, tmpdir: Path) -> Path:
    """真实子进程运行独立脚本的无副作用 CLI 入口与 probe.py base64 位置参数协议。"""
    for rel, expected_kw in (
        ("labmon/labmon_worker.py", "--host"),
        ("labmon/labmon_agent.py", "install"),
        ("labmon/labmon_ephemeral.py", "attach"),
    ):
        out = _run_cmd([py, str(REPO / rel), "--help"])
        low = out.lower()
        if "usage" not in low or expected_kw not in low:
            raise RuntimeError("{} --help 输出缺少关键参数 {}".format(rel, expected_kw))

    # 合成真实 gpu_queue 目录、清单与完成标记，按 probe.main() 实际协议通过 sys.argv[1] 传 base64 JSON
    qroot = tmpdir / "proj_demo"
    qstate = qroot / "results" / "_queue"
    qstate.mkdir(parents=True)
    (qroot / "jobs.txt").write_text("# comment\njob1|echo ok\njob2|echo ok2\n", encoding="utf-8")
    (qstate / "job1.done").write_text("0\n", encoding="utf-8")
    mount_path = str(tmpdir)
    spec = {
        "host": "smoke-h1",
        "mounts": [mount_path],
        "queues": [
            {"id": "demo", "type": "gpu_queue", "root": str(qroot), "jobs": "jobs.txt"},
        ],
    }
    spec_b64 = base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")
    probe_out = _run_cmd([py, str(LABMON_DIR / "probe.py"), spec_b64])
    data = json.loads(probe_out)
    # 旧位置参数与大规格标准输入都交给同一份远端脚本。
    spec["padding"] = "x" * 220000
    large = _run_cmd([py, str(LABMON_DIR / "probe.py"), "--stdin"], stdin_text=json.dumps(spec))
    if json.loads(large)["queues"]["demo"]["jobs"] != data["queues"]["demo"]["jobs"]:
        raise RuntimeError("探针两种入口的任务不一致")
    for key in ("t", "host", "mounts", "queues", "errors"):
        if key not in data:
            raise RuntimeError("probe.py 输出缺少字段：{}".format(key))
    if data["errors"]:
        raise RuntimeError("probe.py 采集返回错误：{}".format(data["errors"]))
    mnt = data["mounts"].get(mount_path)
    if not isinstance(mnt, dict) or not mnt.get("total"):
        raise RuntimeError("probe.py 未采集到合成挂载目录：{}".format(data["mounts"]))
    qres = data["queues"].get("demo")
    if not isinstance(qres, dict):
        raise RuntimeError("probe.py 未采集到合成队列 demo：{}".format(data["queues"]))
    job_names = [j.get("name") for j in qres.get("jobs", [])]
    if job_names != ["job1", "job2"] or "job1.done" not in qres.get("marks", {}):
        raise RuntimeError("probe.py 合成队列采集结果异常：{}".format(qres))

    env = dict(os.environ)
    env["LABMON_STATE"] = str(tmpdir / "watch_state")
    watch_out = _run_cmd([py, "-I", str(REPO / "tools" / "issue_watch.py"), "seen"], env=env)
    if not isinstance(watch_out, str):
        raise RuntimeError("tools/issue_watch.py seen 输出异常")
    return qroot


def _check_inproc_core_apis(tmpdir: Path, qroot: Path) -> None:
    """在当前解释器中以独立脚本方式导入并执行无副作用核心函数，校验实质输出。"""
    if str(LABMON_DIR) not in sys.path:
        sys.path.insert(0, str(LABMON_DIR))

    sys.path.insert(0, str(REPO))
    for path in sorted((LABMON_DIR / "worker").rglob("*.py")):
        compile(path.read_bytes(), str(path), "exec")
        parts = path.relative_to(LABMON_DIR).with_suffix("").parts
        importlib.import_module(".".join(parts[:-1] if path.stem == "__init__" else parts))
    from labmon import colab_vm_guard
    import labmon_agent
    import labmon_ephemeral
    import probe
    import worker.cli as wcli
    import worker.pure as wpure

    if colab_vm_guard.guard_report({"isolation_protocol": 1}, 0).get("isolation_protocol") != 1:
        raise RuntimeError("Colab 看门狗隔离协议回报异常")

    # worker.pure：JSONL 字节偏移增量读取（scan_jsonl -> read_jsonl_from）+ 事件时钟推进
    jpath = tmpdir / "events.jsonl"
    jpath.write_text('{"k":"ok","n":1}\n{"k":"ok","n":2}\n', encoding="utf-8")
    sig, off, rows, stable = wpure.scan_jsonl(str(jpath), offset=0)
    if sig is None or off <= 0 or not stable or rows is None:
        raise RuntimeError("worker.pure.scan_jsonl 返回异常")
    parsed_rows = [row for _at, row in rows]
    if parsed_rows != [{"k": "ok", "n": 1}, {"k": "ok", "n": 2}]:
        raise RuntimeError("worker.pure.scan_jsonl 行内容异常：{}".format(parsed_rows))
    seen_t: List[float] = []
    wpure.event_clock(100.0, lambda t, _push: (seen_t.append(t), True)[1], ev=(105.0, 115.0), end=120.0)
    if seen_t != [100.0, 105.0, 115.0]:
        raise RuntimeError("worker.pure.event_clock 返回异常：{}".format(seen_t))

    # worker.cli：状态格式化（校验实质非空输出）
    status_text = wcli.format_status({"queues": []}, up=False)
    if not isinstance(status_text, str) or not status_text.strip():
        raise RuntimeError("worker.cli.format_status 返回空输出")

    # labmon_ephemeral：主机 ID、进度/阶段解析、剩余时长与存储采集
    hid = labmon_ephemeral.default_host_id([])
    prog = labmon_ephemeral.parse_progress("PROGRESS 12/100")
    phase = labmon_ephemeral.parse_phase("PHASE running")
    rem = labmon_ephemeral.remaining_seconds(1000.0, 1.0, now=1600.0)
    stor = labmon_ephemeral.collect_storage()
    if not hid or prog != [12, 100] or phase != "running" or rem != 3000.0 or not isinstance(stor, list):
        raise RuntimeError("labmon_ephemeral 核心函数返回异常")

    # labmon_agent：令牌解析与启动器源码编译校验
    tok = labmon_agent._resolve_token("demo-token", None, "h1")
    launcher_src = labmon_agent._build_win_launcher_source("/tmp/bin", "/tmp/agent.py")
    compile(launcher_src, "<win_launcher>", "exec")
    # 只在临时用户目录验证清单与完成态，不调用真实平台服务。
    from unittest.mock import patch
    with patch.dict(os.environ, HOME=str(tmpdir), USERPROFILE=str(tmpdir)):
        manifest = labmon_agent._new_manifest("test-agent")
        with labmon_agent._install_lock("test-agent"):
            labmon_agent._save_manifest(manifest, uninstall_state="completed")
        if not labmon_agent._resume_uninstall("test-agent", manifest["install_id"]):
            raise RuntimeError("已卸载的 Agent 不应启动")
        if labmon_agent._read_manifest("test-agent") != manifest:
            raise RuntimeError("安装清单读写不一致")
    identity = dict(host_id="test-agent", host_gen=os.urandom(16).hex(), install_id=manifest["install_id"])
    key, nonce = os.urandom(32).hex(), os.urandom(16).hex()
    binding = labmon_agent._RevocationBinding(identity, key, "", {})
    fields = dict(identity, nonce=nonce, protocol=1, code="host_deleted", deletion_id=os.urandom(16).hex(),
                  issued_at=100, expires_at=400)
    receipt = dict(fields, proof=labmon_agent._revocation_proof(key, fields))
    if not binding.verify(410, receipt, nonce, now=100) or binding.verify(410, receipt, nonce, now=400):
        raise RuntimeError("删除回执验签或过期检查异常")
    labmon_agent._check_controller(labmon_agent.__file__)
    controller = labmon_agent._ControllerProcess(
        labmon_agent._installed_source(), labmon_agent.__file__, "smoke",
        dict(urls=["https://example.com"], host_id="host-a", token="lma_test",
             data_root=str(tmpdir), worker_home=str(tmpdir / "worker")), False)
    try:
        controller.expect("READY", 10, lambda: False)
    finally:
        controller.close()
    _run_cmd([sys.executable, "-I", "-B", labmon_agent.__file__, "ephemeral", "--help"])
    if tok != "demo-token" or not launcher_src.strip():
        raise RuntimeError("labmon_agent 核心函数返回异常")

    # probe：队列展开与等待聚合
    exp = probe.expand_queues([{"id": "demo", "type": "gpu_queue", "root": str(qroot), "jobs": "jobs.txt"}])
    if len(exp) != 1 or exp[0].get("id") != "demo":
        raise RuntimeError("probe.expand_queues 返回异常：{}".format(exp))
    agg = probe.aggregate_lane_waiting([{"wait": "gpu_busy", "hosts": ["h1"]}])
    if not isinstance(agg, dict):
        raise RuntimeError("probe.aggregate_lane_waiting 返回异常")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="labmon-py38-smoke-") as td:
        tmpdir = Path(td)
        qroot = _check_cli_entrypoints(sys.executable, tmpdir)
        _check_inproc_core_apis(tmpdir, qroot)
    print("py38_smoke OK (Python {}.{}.{})".format(*sys.version_info[:3]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
