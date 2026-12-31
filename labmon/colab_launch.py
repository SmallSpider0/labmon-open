"""Colab 会话保活、停机与旧启动命令迁移。远端脚本和打包工具仍供托管链路与离线验证使用。"""
from __future__ import annotations

import argparse
import base64
import secrets
import shlex
import sys
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TypedDict

from . import util
from . import caps as CP
from . import client
from . import colab_cli as CC
from . import colab_relay as CR
from . import ephemeral as EP
from . import labmon_agent as LA
from . import labmon_ephemeral as LE
from . import workerctl as W

LAUNCH_SUBS = ("worker", "attach")
DEFAULT_WAIT_S = 180.0          # 等上线的上限
SPAWN_TIMEOUT_S = 60.0          # 启动那次 exec 要写客户端，给宽些
CHECK_TIMEOUT_S = 30.0
DEFAULT_KEEPALIVE_S = 300.0     # Colab 约 20 分钟判空闲，5 分钟一次足够
MIN_KEEPALIVE_S = 60.0          # 下限：不许高频刷 exec
KEEPALIVE_MAX_FAILS = 3
STOP_TIMEOUT_S = 60.0

Sleep = Callable[[float], None]

if TYPE_CHECKING:
    class _PreRegistration(TypedDict):
        host_id: str
        project: str
        instance_id: str
        agent_token: str
        cancel_unsynced: bool


def colab_flags(colab_config: str | None, server: str | None, colab_auth: str | None = None) -> str:
    """提示里要带的 colab 会话参数（多实例时各写各的），已按 shell 转义。"""
    out = ""
    if colab_config:
        out += " --colab-config " + shlex.quote(colab_config)
    auth = CR.normalize_colab_auth(colab_auth)
    if auth:
        out += " --colab-auth " + shlex.quote(auth)
    if server:
        out += " -s " + shlex.quote(server)
    return out


def stop_hint(colab_config: str | None, server: str | None, colab_auth: str | None = None) -> str:
    return "labmon colab stop" + colab_flags(colab_config, server, colab_auth)


def add_colab_args(ap: argparse.ArgumentParser) -> None:
    """keepalive、stop、relay 和 drive 共用的会话参数。"""
    ap.add_argument("--colab-bin", default=None, help="指定 google-colab-cli 可执行文件路径（默认按 PATH → ~/.local/bin/colab 查找）")
    ap.add_argument("--colab-config", default=None, help="透传给 `colab --config <PATH>`（多实例状态文件隔离）")
    ap.add_argument("--colab-auth", type=CR.normalize_colab_auth, default=None, metavar="{oauth2,adc}",
                    help="指定 google-colab-cli 认证方式（oauth2 或 adc，透传给 `colab --auth <MODE>`）")
    ap.add_argument("-s", "--session", "--server", dest="server", default=None, help="透传给 `colab exec/stop -s <SESSION>`（多实例会话隔离）")


def launch_parser() -> argparse.ArgumentParser:
    """保留旧版参数结构，供离线兼容测试解析历史命令。"""
    ap = argparse.ArgumentParser(
        prog="labmon colab launch",
        description=EP.COLAB_LAUNCH_RETIRED,
    )
    add_colab_args(ap)
    ap.add_argument("--client", default=None, help="用远端已有的 labmon_colab.pyz / labmon_ephemeral.py（缺省由本机自动下发到远端 {}/）".format(LE.LAUNCH_DIR))
    ap.add_argument("--log", default=None, help="远端启动日志路径（缺省 {}/<host-id>-<时刻>.log，容器本地盘）".format(LE.LAUNCH_DIR))
    ap.add_argument("--cwd", default=None, help="远端工作目录（缺省 kernel 的当前目录）")
    ap.add_argument("--wait", type=float, default=DEFAULT_WAIT_S, help="最多等多少秒确认上线（默认 180）")
    return ap


def split_launch_argv(argv: list[str]) -> tuple[list[str], str | None, list[str]]:
    """launch 自己的参数 | 远端子命令（worker/attach，裸启动为 None）| 交给远端的其余参数。
    哪些选项要吃掉下一个值直接从 launch_parser() 读（含 --session、--server 等别名），不另列一份。"""
    valued = {o for act in launch_parser()._actions if act.nargs != 0 for o in act.option_strings}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return argv[:i], None, argv[i + 1:]
        if tok in LAUNCH_SUBS:
            return argv[:i], tok, argv[i + 1:]
        i += 2 if tok in valued else 1
    return argv, None, []


def _client_blob() -> str:
    """本机安装的这份 labmon_ephemeral.py（与看板 /api/client/ephemeral.py 发的是同一个文件），压缩后 base64。"""
    return base64.b64encode(zlib.compress(Path(LE.__file__).read_bytes(), 9)).decode("ascii")


def _pure_blob() -> str:
    """本机安装的共用纯模块 labmon/worker/pure.py（供最薄 labmon_ephemeral.py 复用 detect_started_at，#739），压缩后 base64。"""
    pure_file = Path(LE.__file__).resolve().parent / "worker" / "pure.py"
    return base64.b64encode(zlib.compress(pure_file.read_bytes(), 9)).decode("ascii")


def _worker_zipapp_blob() -> str:
    """统一 worker/agent 轻量零依赖 zipapp（唯一实现 workerctl.worker_zipapp_bytes，#690 C4 / #739 / #968）；
    zipapp 内部已显式启用 DEFLATE 9 压缩，直接 base64 传输，不再冗余二次 zlib.compress。"""
    return base64.b64encode(W.worker_zipapp_bytes()).decode("ascii")


def _strip_secret_opts(
    argv: list[str],
    opts: tuple[str, ...],
    *,
    parser: argparse.ArgumentParser | None = None,
) -> list[str]:
    """从透传给远端的命令行参数中剥离显式令牌选项（含解析器允许的无歧义前缀缩写与 --opt=val 写法），
    确保明文令牌绝不会出现在远端进程命令行中。"""
    out: list[str] = []
    opt_set = set(opts)
    allow_abbrev = bool(parser is not None and getattr(parser, "allow_abbrev", True))
    all_long_opts: tuple[str, ...] = ()
    if allow_abbrev and parser is not None:
        all_long_opts = tuple(
            o for act in getattr(parser, "_actions", ())
            for o in getattr(act, "option_strings", ())
            if o.startswith("--")
        )

    def _is_secret_opt(opt_name: str) -> bool:
        if opt_name in opt_set:
            return True
        if allow_abbrev and opt_name.startswith("--") and len(opt_name) > 2:
            matched = [o for o in all_long_opts if o.startswith(opt_name)]
            if len(matched) == 1 and matched[0] in opt_set:
                return True
        return False

    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            out.extend(argv[i:])
            break
        if tok.startswith("--"):
            opt_name, has_eq, _ = tok.partition("=")
            if _is_secret_opt(opt_name):
                i += 1 if has_eq else 2
                continue
        out.append(tok)
        i += 1
    return out


def _preregister_worker(ns: argparse.Namespace) -> tuple[_PreRegistration, None] | tuple[None, str]:
    """本机经 client.token() 调用 POST /api/ephemeral/register 预换绑定 (host_id, instance_id, project) 的临时受限 agent_token（#851）。
    长期 client.token 全程不离开本机；返回 ({host_id, project, instance_id, agent_token, cancel_unsynced}, err)。"""
    iid = (getattr(ns, "instance_id", None) or f"inst-{secrets.token_hex(5)}").strip()
    body: dict[str, Any] = {
        "project": ns.project,
        "host_id": ns.host_id,
        "instance_id": iid,
        "label": (getattr(ns, "label", None) or ns.host_id).strip(),
        "ttl_s": getattr(ns, "ttl", None) or LA.DEFAULT_EPHEMERAL_TTL,
        "client_t": util.now(),
    }
    wdir = getattr(ns, "worker_dir", None)
    if isinstance(wdir, str) and wdir.strip().startswith("/"):
        body["data_root"] = wdir.strip().rstrip("/") or "/"
    whome = getattr(ns, "worker_home", None)
    if isinstance(whome, str) and whome.strip().startswith("/"):
        body["worker_home"] = whome.strip().rstrip("/") or "/"
    py_bin = getattr(ns, "python", None)
    if isinstance(py_bin, str) and py_bin.strip():
        body["python"] = py_bin.strip()
    if getattr(ns, "started_at", None) is not None:
        body["started_at"] = float(ns.started_at)
    if getattr(ns, "accel", None):
        body["accel"] = str(ns.accel).strip()
    if getattr(ns, "cu_rate", None) is not None:
        body["cu_rate"] = float(ns.cu_rate)
    if getattr(ns, "artifact_dir", None):
        body["artifact_dir"] = str(ns.artifact_dir).strip()
    try:
        resp = client.call("POST", "/api/ephemeral/register", body, timeout=30, idem=False)
    except (client.Failed, client.Unreachable) as e:
        return None, f"本机预注册临时 Agent 主机失败：{e}"
    ag_tok = str(resp.get("agent_token") or "").strip() if isinstance(resp, dict) else ""
    if not ag_tok:
        return None, "本机预注册临时 Agent 主机失败：看板响应缺少 agent_token"
    reg_iid = str(resp.get("instance_id") or iid).strip()
    return {
        "host_id": ns.host_id,
        "project": ns.project,
        "instance_id": reg_iid,
        "agent_token": ag_tok,
        "cancel_unsynced": bool(resp.get("cancel_unsynced")),
    }, None


def _rollback_pre_reg(pre_reg: _PreRegistration | None, *, reason: str, cancel_if_unsynced: bool = True) -> bool:
    """远端拉起失败或未上线超时时，用本次绑定的临时 agent_token 原子下线并吊销令牌，随后清理幽灵记录（#851）。
    - cancel_if_unsynced=True（默认）：由服务端在 ephemeral 互斥锁内原子校验，仅当远端从未完成首次同步（绝未拉起本地 worker）时才下线吊销；
      若远端已完成首次同步并可能已启动 worker（服务端返回 409），绝不吊销令牌或清理记录，保留远端重试与看板控制能力；
    - cancel_if_unsynced=False：仅用于已确证远端进程退出（not alive）的硬崩兜底场景，强制吊销已无人持有的旧令牌并清理幽灵记录；
    - 两种模式下均依赖绑定 (host_id, instance_id) 的令牌鉴权，并发已被新实例接替时服务端必回 401，跳过清理绝不误伤新实例。"""
    if not pre_reg:
        return False
    hid = str(pre_reg["host_id"])
    pid = str(pre_reg["project"])
    ag_tok = str(pre_reg["agent_token"])
    meta: dict[str, Any] = {
        "closing": True,
        "released": False,
        "release_pending": False,
        "release_reason": reason,
    }
    if cancel_if_unsynced:
        meta["cancel_if_unsynced"] = True
    try:
        client.call(
            "POST",
            "/api/agent/sync",
            {
                "clock": int(util.now()),
                "ephemeral_meta": meta,
            },
            auth_token=ag_tok,
            timeout=10,
            patience=0,
            idem=False,
        )
    except client.Failed as e:
        if e.code == 401:
            return False
        if e.code == 409 and not e.data.get("standby"):
            print(
                f"[labmon] 远端 {hid} 已连上看板完成过首次同步（可能已启动 worker），已保留本次注册与临时令牌供其继续重试上报；"
                f"请用 `labmon status --project {pid}` 核对",
                file=sys.stderr,
            )
            return False
        print(f"[labmon] 撤销 {hid} 预注册失败（{e}）；请核对看板或稍后运行 `labmon colab cleanup {hid}`", file=sys.stderr)
        return False
    except client.Unreachable as e:
        print(f"[labmon] 撤销 {hid} 预注册时连不上看板（{e}）；请核对看板或稍后运行 `labmon colab cleanup {hid}`", file=sys.stderr)
        return False
    try:
        client.call(
            "POST",
            "/api/ephemeral/cleanup",
            {"host_id": hid, "project": pid, "instance_id": pre_reg["instance_id"]},
            timeout=10,
            patience=0,
            idem=False,
        )
    except (client.Failed, client.Unreachable):
        pass
    print(f"[labmon] 已撤销 {hid} 的本次预注册并吊销临时令牌（看板不留幽灵在线记录）", file=sys.stderr)
    return True


def launch_cli(argv: list[str], *, runner: CR.Runner | None = None, sleep: Sleep = time.sleep) -> int:
    """旧命令只给迁移指引，不解析或回显可能含凭据的旧参数。"""
    print(EP.COLAB_LAUNCH_RETIRED, file=sys.stderr)
    return 2


def board_host_state(project: str | None, host_id: str | None) -> str | None:
    """看板快照里这台临时主机此刻的状态："released" / "online" / "down"；没写项目与主机、查不到或连不上为 None。"""
    if not project or not host_id:
        return None
    try:
        res = client.call("GET", f"/api/project/{project}/status", timeout=15, patience=0)
    except (client.Failed, client.Unreachable):
        return None
    snap = res.get("data") if isinstance(res, dict) else None
    h = next((x for x in (snap or {}).get("hosts") or [] if x.get("id") == host_id and CP.caps_of_entry(x).source == "ephemeral"), None)
    if h is None:
        return None
    return "online" if h.get("ok") else ("released" if h.get("released") else "down")


def keepalive_cli(
    *,
    pid: int,
    project: str | None = None,
    host_id: str | None = None,
    every: float = DEFAULT_KEEPALIVE_S,
    max_fails: int = KEEPALIVE_MAX_FAILS,
    colab_bin: str | None = None,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    server: str | None = None,
    runner: CR.Runner | None = None,
    sleep: Sleep = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """`labmon colab keepalive`。退出码：0 远端进程已退出或看板显示已释放；2 参数不对或一开始就没有这个进程；3 连续连不上远端；130 本机中断。
    核对到进程还在时经 ephemeral.PeriodicSync 每 15 分钟顺带同步一次 CU 余额；同步失败只打提示，不影响保活。"""
    if pid <= 0:
        print("[labmon] --pid 要写远端 labmon 进程的 PID", file=sys.stderr)
        return 2
    if max_fails < 1:
        print("[labmon] --max-fails 至少 1", file=sys.stderr)
        return 2
    try:
        auth = CR.normalize_colab_auth(colab_auth)
    except ValueError as e:
        print("[labmon] 参数无效：{}".format(e), file=sys.stderr)
        return 2
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print("[labmon] {}".format(e), file=sys.stderr)
        return 3
    run = CR._default_runner if runner is None else runner
    every = max(MIN_KEEPALIVE_S, float(every))
    hint = stop_hint(colab_config, server, auth)
    check: dict[str, Any] = {"pid": pid, "starttime": None}
    fails, first = 0, True
    syncer = EP.PeriodicSync(exe, colab_config=colab_config, colab_auth=auth, clock=clock)
    try:
        while True:
            try:
                res = CR.exec_remote(run, exe, "launch_check", check, timeout=CHECK_TIMEOUT_S,
                                     colab_config=colab_config, colab_auth=auth, server=server)
            except CR.ProbeError as e:
                if e.kind == "offline":
                    print("[labmon] 本机离线，等待网络恢复", file=sys.stderr)
                    sleep(MIN_KEEPALIVE_S)
                    continue
                fails += 1
                print("[labmon] 保活没连上远端（连续第 {} 次）：{}".format(fails, e), file=sys.stderr, flush=True)
                if e.kind == "reclaimed" or fails >= max_fails:
                    if board_host_state(project, host_id) == "released":
                        print("[labmon] 看板显示 {} 已释放，保活结束".format(host_id), flush=True)
                        return 0
                    print("[labmon] 连续 {} 次连不上远端：实例可能已被回收或连接断了。核对活跃数并止损：{}".format(fails, hint),
                          file=sys.stderr, flush=True)
                    return 3
                sleep(max(min(every, MIN_KEEPALIVE_S), e.next_retry_at - util.now()))
                continue
            fails = 0
            if check["starttime"] is None:
                check["starttime"] = res.get("starttime")
            if not res.get("alive"):
                if first:
                    print("[labmon] 远端 PID {} 不在跑（已结束或写错），不用保活".format(pid), file=sys.stderr, flush=True)
                    return 2
                print("[labmon] 远端 labmon 进程（PID {}）已退出，停止保活".format(pid), flush=True)
                return 0
            if first:
                print("[labmon] 保活中：每 {:g} 秒一次短 exec（PID {}），每 {:g} 分钟顺带同步 CU 余额".format(every, pid, syncer.every / 60), flush=True)
                first = False
            syncer.tick()
            sleep(every)
    except KeyboardInterrupt:
        print("[labmon] 已停止保活（远端进程与实例不动）", file=sys.stderr)
        return 130


def stop_cli(*, colab_bin: str | None = None, colab_config: str | None = None, colab_auth: str | None = None,
             server: str | None = None, host_id: str | None = None, instance_id: str | None = None,
             runner: CR.Runner | None = None) -> int:
    """`labmon colab stop`：本机 colab stop，再核对活跃数并同步看板；若提供 host_id 与 instance_id，停止成功后给出核实确认清理命令。退出码：0 已停且同步完成；2 参数不完整；3 colab stop 或同步没成。"""
    if bool(host_id) != bool(instance_id):
        print("[labmon] --host-id 与 --instance-id 必须成对提供，用于按实例确认释卡。", file=sys.stderr)
        return 2
    try:
        auth = CR.normalize_colab_auth(colab_auth)
    except ValueError as e:
        print("[labmon] 参数无效：{}".format(e), file=sys.stderr)
        return 2
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print("[labmon] {}".format(e), file=sys.stderr)
        return 3
    run = CR._default_runner if runner is None else runner
    argv = CR.build_colab_argv(exe, "stop", colab_config=colab_config, colab_auth=auth, server=server)
    try:
        rc, out, err = CC.colab(run, argv, STOP_TIMEOUT_S, deadline=time.monotonic() + STOP_TIMEOUT_S, idempotent=True)
    except (OSError, CR.subprocess.SubprocessError) as e:
        rc, out, err = -1, "", str(e)
    if rc == 0:
        print("[labmon] 已执行 colab stop{}".format(colab_flags(colab_config, server, auth)))
    else:
        msg = CC.diagnostic(err or out)
        print("[labmon] colab stop 返回 {}：{}".format(rc, msg or "无输出"), file=sys.stderr)
    if rc == 0 and host_id and instance_id:
        print(
            f"[labmon] 已执行本机 colab stop；因本机会话与看板实例缺少自动一一核验关系，暂保留 {host_id} 的释卡待确认告警。"
            f"核实对应会话已停后执行：`labmon colab cleanup {host_id} --confirm-released --instance-id {instance_id}`",
            file=sys.stderr,
        )
    synced = EP.sync_colab_usage(colab_bin=exe, colab_config=colab_config, colab_auth=auth, after_stop=True)
    return 0 if rc == 0 and synced == 0 else 3


def add_keepalive_args(ap: argparse.ArgumentParser) -> None:
    add_colab_args(ap)
    ap.add_argument("--pid", type=int, required=True, help="远端 labmon 进程的 PID")
    ap.add_argument("--project", default=None, help="项目 id：连不上远端时查看板这台是不是已释放（正常收尾）")
    ap.add_argument("--host-id", default=None, help="临时主机标识（同上）")
    ap.add_argument("--every", type=float, default=DEFAULT_KEEPALIVE_S, help="每隔多少秒一次短 exec（默认 300，下限 60）")
    ap.add_argument("--max-fails", type=int, default=KEEPALIVE_MAX_FAILS, help="连续连不上远端几次后退出（默认 3）")
