"""原生 Windows 供给端的计划任务与跨版本启动器。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import dist, labmon_agent as agent
from .state import write_atomic
from .worker import osutil

RELOAD = 75
SUPERVISED = "LABMON_COLAB_SUPERVISED"
_DESCRIPTION = "labmon Colab 供给端"
_HEADER = "# labmon 托管的 Colab 供给端\n"


def save_token(path: Path, token: str) -> None:
    """先限制空文件的 ACL，再写入令牌并在同目录原子替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
        tmp = Path(fh.name)
    try:
        agent._secure_win_file(str(tmp))
        tmp.write_text(token.strip() + "\n", encoding="utf-8")
        osutil.atomic_replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _launcher(args: list[str], log: Path) -> str:
    # 按 Agent 同一固定入口定位包目录。父进程只持有基础 Python，避免锁住固定 exe 或旧版本。
    prelude = agent._win_launcher_prelude(str(dist.fixed_entry().parent), agent.__file__)
    return _HEADER + prelude + f'''
ARGS = {json.dumps(args, ensure_ascii=False)}
def main(output):
    while True:
        target = _resolve_agent_script()
        if not target:
            raise RuntimeError("找不到 labmon，请重新安装客户端")
        root = os.path.dirname(os.path.dirname(target))
        if "labmon.colab_host_win" not in sys.modules:
            sys.path.insert(0, root)
        from labmon.colab_host_win import run_child
        rc = run_child(root, ARGS, output)
        if rc != {RELOAD}:
            raise SystemExit(rc)
with open({str(log)!r}, "a", encoding="utf-8") as output:
    try:
        main(output)
    except Exception:
        import traceback
        traceback.print_exc(file=output)
        raise SystemExit(1)
'''


def run_child(root: str, args: list[str], output: Any) -> int:
    """先绑定进程树再放行，任务被 /End 时随启动器句柄关闭一并回收。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    env.pop("LABMON_COLAB_HOST_TOKEN", None)
    env[SUPERVISED] = "1"
    cmd = [agent._prefer_console_python(sys.executable), "-u", "-m", "labmon", *args]
    job = osutil.WinJob()
    try:
        with subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=output, **osutil.job_popen_kwargs(suspended=True)) as proc:
            try:
                if not job.assign(pid=proc.pid) or not osutil.resume_process_threads(proc.pid):
                    raise RuntimeError("无法托管供给端进程树")
            except Exception:
                proc.kill()
                raise
            return proc.wait()
    finally:
        job.close()


def _args(path: Path) -> list[str]:
    if not path.exists():
        return []
    source = path.read_text(encoding="utf-8")
    if not source.startswith(_HEADER):
        raise RuntimeError("同名启动脚本不属于 labmon，已停止操作")
    return json.loads(next((line[7:] for line in source.splitlines() if line.startswith("ARGS = ")), "[]"))


def _query(info: dict[str, Any]) -> dict[str, Any] | None:
    # 调度器 COM 返回数字枚举，避开 schtasks 输出随系统语言变化的问题。仅文件不存在表示未安装。
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$s = New-Object -ComObject Schedule.Service
$s.Connect()
try { $t = $s.GetFolder('\').GetTask('TASK_NAME') }
catch { if ($_.Exception.GetBaseException().HResult -eq -2147024894) { exit 2 }; throw }
$d = $t.Definition
$a = $d.Actions.Item(1)
@{state=[int]$t.State; args=$a.Arguments; count=$d.Actions.Count; description=$d.RegistrationInfo.Description;
  autostart=($t.Enabled -and $d.Triggers.Item(1).Enabled -and $d.Triggers.Item(1).Type -eq 9)
} | ConvertTo-Json -Compress
""".replace("TASK_NAME", info["task_name"])
    rc, out, err = agent._run_win_cmd(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
    if rc == 2:
        return None
    if rc:
        raise RuntimeError(agent._win_task_error("查询 Windows 计划任务失败", rc, out, err))
    task = json.loads(out)
    if (task["count"] != 1 or task["description"] != _DESCRIPTION
            or task["args"] != subprocess.list2cmdline([str(info["launcher"])])):
        raise RuntimeError("同名计划任务不属于本池，已停止操作")
    return task


def _pid(info: dict[str, Any]) -> int | None:
    try:
        pid, start = json.loads(info["pid_file"].read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return pid if start and osutil.win_proc_start_ft(pid) == start and osutil.is_pid_alive(pid) else None


def status(info: dict[str, Any]) -> dict[str, Any]:
    task = _query(info)
    pid = _pid(info)
    state = ("unknown", "disabled", "queued", "ready", "running")[task["state"]] if task else "未安装"
    return dict(task_name=info["task_name"], installed=bool(task), state=state, pid=pid,
                autostart=bool(task and task["autostart"]), running=pid is not None)


def _operate(info: dict[str, Any], action: str, xml: str | None = None) -> None:
    rc, out, err = agent._win_task(info["task_name"], action, xml)
    if rc:
        raise RuntimeError(agent._win_task_error(f"计划任务 {action} 失败", rc, out, err))


def _stop(info: dict[str, Any]) -> bool:
    _args(info["launcher"])
    task = _query(info)
    if task and (task["state"] in (2, 4) or _pid(info)):
        _operate(info, "/End")
        for _ in range(10):
            if not _pid(info) and (_query(info) or {}).get("state") not in (2, 4):
                break
            time.sleep(.3)
        else:
            raise RuntimeError("原计划任务尚未停止，请稍后重试")
    if _pid(info):
        raise RuntimeError("旧守护仍在运行，请先检查计划任务")
    info["pid_file"].unlink(missing_ok=True)
    return bool(task)


def install(info: dict[str, Any], args: list[str], token_file: Path, token: str) -> dict[str, Any]:
    launcher = info["launcher"]
    python = agent._win_service_python(dist.installed())
    if Path(python).name.lower() != "pythonw.exe":
        raise RuntimeError("缺少 pythonw.exe，请安装支持无窗口运行的 Windows Python")
    account, sid = agent._win_current_user()
    if not (sid or account):
        raise RuntimeError("无法识别当前 Windows 用户")
    xml = agent._build_win_task_xml(info["task_name"], python, [str(launcher)], str(launcher.parent),
                                    user_id=sid or account, description=_DESCRIPTION)
    source = _launcher(args[args.index("colab"):], info["log"])
    _stop(info)
    save_token(token_file, token)
    write_atomic(launcher, source)
    _operate(info, "/Create", xml)
    _operate(info, "/Run")
    return dict(ok=True, manager=info["manager"], task_name=info["task_name"],
                config_path=str(launcher), token_file=str(token_file), log=str(info["log"]))


def uninstall(info: dict[str, Any]) -> dict[str, Any]:
    if _stop(info):
        _operate(info, "/Delete")
    info["launcher"].unlink(missing_ok=True)
    return dict(ok=True, manager=info["manager"], removed=str(info["launcher"]), task_name=info["task_name"])
