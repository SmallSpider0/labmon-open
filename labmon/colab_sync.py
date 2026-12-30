"""本机 Colab 摘要同步、订阅与临时机清理。调用方提供看板客户端和本机命令入口。"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterable

from . import colab_cli as CC
from .colab_pool.quota import _norm_subscription, _subscription_mode
from .ephemeral_fields import EphemeralError

COLAB_SYNC_EVERY_S = 900.0       # 本机长跑命令（keepalive、relay）顺带同步 CU 余额的间隔（PeriodicSync，#700）：小于判过时的 30 分钟
COLAB_RELAY_HINT = "labmon colab relay -s <会话> --pid <PID> [--log <PATH>] --project <项目ID> --host-id <主机> --job <任务ID>"
# 兼容匹配旧版/历史 google-colab-cli 的 colab login 报错文本
_COLAB_AUTH_ERR_RE = re.compile(
    r"not\s+logged\s+in|login\s+required|please\s+run\s+.*colab\s+login|oauth|unauthorized|unauthenticated|no\s+credentials|credentials\s+not\s+found|invalid_grant",
    re.IGNORECASE,
)


def _show_subscription(c):
    sub = c.get("subscription") if isinstance(c, dict) else None
    if sub:
        sd = f"，首期 {sub['start_date']}" if sub.get("start_date") else ""
        if _subscription_mode(sub) == "monthly":
            sd += "，按月重置"
        mcu_txt = f"发放 {sub['monthly_cu']:g} CU" if sub.get("monthly_cu") is not None else "未填月度额度"
        print(f"[labmon] 当前 Colab 月度订阅：每月 {sub['grant_day']} 日{mcu_txt}{sd}")
    else:
        print("[labmon] 当前未配置 Colab 月度订阅（可用 --grant-day <1-31> [--monthly-cu <CU>] [--start-date YYYY-MM-DD] 设置）。")
    _show_lots(c)


def _show_lots(c):
    lots = (c.get("lots") or []) if isinstance(c, dict) else []
    for x in lots:
        gd = f"{x['grant_date']} 发放 · " if x.get("grant_date") else ""
        exp_lbl = "重置" if x.get("expiry_mode") == "monthly" else "到期"
        exp = f"{x['exp_date']} {exp_lbl}" if x.get("exp_date") else "到期日未填"
        tag = "（订阅）" if x.get("sub") else ("（额外/记账前）" if x.get("pre") else "（批次账）")
        print(f"  - {gd}{x['cu']:g} CU · {exp}{tag}")


def _set_subscription(client, grant_day, monthly_cu, start_date):
    sub = _norm_subscription({"grant_day": grant_day, "monthly_cu": monthly_cu, "start_date": start_date}, compact=True)
    assert sub is not None
    patch = {k: v for k, v in sub.items() if v is not None}
    resp = client.call("POST", "/api/ephemeral/colab", {"subscription": patch})
    return resp.get("colab") if isinstance(resp, dict) else {}


def colab_subscription_cli(
    client, *,
    grant_day: int | None = None,
    monthly_cu: float | None = None,
    start_date: str | None = None,
    clear: bool = False,
) -> int:
    """本机 CLI `labmon colab subscription`：查看、设置或清除个人 Colab 月度订阅参数（#742）。"""
    try:
        if clear:
            client.call("POST", "/api/ephemeral/colab", {"subscription": None})
            print("[labmon] 已清除个人 Colab 月度订阅配置，已回退原批次账/手动到期日模式。")
            return 0
        if grant_day is not None or monthly_cu is not None or start_date is not None:
            if grant_day is None:
                print("[labmon] 设置订阅须提供 --grant-day（1–31）。", file=sys.stderr)
                return 2
            c = _set_subscription(client, grant_day, monthly_cu, start_date)
        else:
            c = client.call("GET", "/api/ephemeral/colab")
    except EphemeralError as e:
        print(f"[labmon] 参数错误：{e.msg}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"[labmon] 请求看板失败：{e}", file=sys.stderr)
        return 3
    _show_subscription(c)
    return 0


def _usage_result(exe, proc):
    combined = "\n".join(x for x in (proc.stdout, proc.stderr) if x).strip()
    clean_out = CC.strip_traceback_frames(combined)
    if proc.returncode != 0:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号或登录已过期。\n"
                "请先在本机终端执行 `colab usage` 完成 OAuth 登录后重试（看板绝不托管个人 Google 凭据）。",
                file=sys.stderr,
            )
            return None
        print(f"[labmon] `{exe} usage` 退出码 {proc.returncode}：{CC.diagnostic(clean_out)}", file=sys.stderr)
        return None
    parsed = CC.parse_colab_usage(clean_out)
    if not parsed:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号。请先执行 `colab usage` 登录后重试。",
                file=sys.stderr,
            )
            return None
        print(
            "[labmon] 无法从 `colab usage` 输出中解析 Current balance / Usage rate / Active assignments。",
            file=sys.stderr,
        )
        return None
    if "rate" not in parsed:
        balance = f" Current balance: {parsed['balance']:.2f} CU" if "balance" in parsed else ""
        print(
            "[labmon] 提示：未从 `colab usage` 输出中解析到消耗速率（CU/hr）；"
            "若当前无活跃实例可忽略，否则请在本机核对命令输出。" + balance,
            file=sys.stderr,
        )
    return parsed


def _show_summary(parsed, drive):
    parts = []
    if "balance" in parsed:
        parts.append(f"剩余 {parsed['balance']} CU")
    if "rate" in parsed:
        parts.append(f"当前速率 {parsed['rate']} CU/hr")
    if "active" in parsed:
        parts.append(f"活跃 {parsed['active']} 台")
    if drive and drive.get("free_gb") is not None:
        parts.append(f"Drive 剩 {drive['free_gb']:g} GiB")
    summary = "，".join(parts)
    print(f"[labmon] 已同步个人 Colab 摘要（{summary}）。")


def _online_count(resp):
    if isinstance(resp, dict):
        raw_oc = resp.get("online_count")
        if raw_oc is None and isinstance(resp.get("colab"), dict):
            raw_oc = resp["colab"].get("online_count")
        if isinstance(raw_oc, int) and not isinstance(raw_oc, bool):
            return raw_oc
    return None


def _show_active(parsed, resp, after_stop):
    active = parsed.get("active")
    online_count = _online_count(resp)
    if isinstance(active, int) and not isinstance(active, bool) and online_count is not None and active > online_count:
        if after_stop:
            print(
                f"[labmon] 提示：还有 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "多出来的若不是别的会话在用，按各自的会话逐个执行 labmon colab stop [--colab-config <PATH>] [--colab-auth <oauth2|adc>] -s <会话> 止损"
            )
        else:
            print(
                f"[labmon] 提示：当前检测到 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "若训练已在跑但未接入监控，在本机执行："
                f"{COLAB_RELAY_HINT}"
            )


def sync_colab_usage(client, find_colab_bin, build_argv, usage_payload, *,
                     colab_bin: str | None = None, colab_config: str | None = None, colab_auth: str | None = None,
                     dry_run: bool = False,
                     after_stop: bool = False, quiet_drive: bool = False,
                     scan_drive: bool = False, pool_root: str | None = None,
                     pool_members: Iterable[str] | None = None) -> int:
    """本机 CLI `labmon colab sync`：调用 `colab usage` 并推送个人 CU 摘要到看板（绝不上传 Google 凭据）。
    本机已登录 Google Drive OAuth 时顺带经纯 Python Drive v3 推 Drive 额度（read_drive_quota，#700/#1239；quiet_drive 不打 Drive 的提示）。
    活跃数多于看板在线数时提示：平时提示用 `labmon colab relay` 补挂监控；after_stop（`labmon colab stop` 收尾，#675）提示逐个停掉多出来的。"""
    try:
        exe = find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    try:
        usage_argv = build_argv(exe, "usage", colab_config=colab_config, colab_auth=colab_auth)
    except ValueError as e:
        print(f"[labmon] 参数无效：{e}", file=sys.stderr)
        return 2
    try:
        proc = CC.run(usage_argv, timeout=30, deadline=time.monotonic() + CC.READ_DEADLINE_S)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[labmon] 执行 `{exe} usage` 失败：{CC.diagnostic(str(e), command='usage')}", file=sys.stderr)
        return 3
    parsed = _usage_result(exe, proc)
    if not parsed:
        return 3
    payload, drive = usage_payload(parsed, dry_run=dry_run, quiet_drive=quiet_drive, scan_drive=scan_drive,
                                   pool_root=pool_root, pool_members=pool_members)
    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    try:
        resp = client.call("POST", "/api/ephemeral/colab", payload)
    except client.Failed as e:
        print(f"[labmon] 同步个人 Colab 摘要失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    _show_summary(parsed, drive)
    _show_active(parsed, resp, after_stop)
    return 0


class PeriodicSync:
    """本机长跑的 Colab 命令顺带同步 CU 余额（唯一实现，#700）：`labmon colab keepalive` 与 `labmon colab relay` 每轮核对到远端还在时调 tick，
    距上次满 COLAB_SYNC_EVERY_S 就跑一次 sync_colab_usage（不打 Drive 的提示），实例在烧 CU 时看板上的余额与速率不过时；失败只打提示。
    首次在启动后一个间隔（launch 上线时已同步过一次）。"""

    def __init__(self, colab_bin: str | None, *, sync: Callable[..., int], colab_config: str | None = None,
                 colab_auth: str | None = None,
                 every: float = COLAB_SYNC_EVERY_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.colab_bin, self.colab_config, self.colab_auth, self.every, self.clock = (
            colab_bin, colab_config, colab_auth, float(every), clock,
        )
        self.sync = sync
        self.next = clock() + self.every

    def tick(self) -> bool:
        if self.clock() < self.next:
            return False
        self.next = self.clock() + self.every
        kw: dict[str, Any] = {"colab_bin": self.colab_bin, "quiet_drive": True}
        if self.colab_config is not None:
            kw["colab_config"] = self.colab_config
        if self.colab_auth is not None:
            kw["colab_auth"] = self.colab_auth
        self.sync(**kw)
        return True


def _cleanup_payload(host_id, project, confirm_released, instance_id):
    payload: dict = {}
    if host_id:
        payload["host_id"] = host_id
    if project:
        payload["project"] = project
    if confirm_released:
        payload["confirm_released"] = True
    if instance_id:
        payload["instance_id"] = instance_id
    return payload


def _cleanup_request(client, payload):
    try:
        res = client.call("POST", "/api/ephemeral/cleanup", payload)
    except client.Failed as e:
        print(f"[labmon] 清理临时主机失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    msg = res.get("msg") if isinstance(res, dict) else None
    print(f"[labmon] {msg or '已完成清理。'}")
    return 0


def cleanup_cli(
    client, *,
    host_id: str | None = None,
    project: str | None = None,
    all_ended: bool = False,
    confirm_released: bool = False,
    instance_id: str | None = None,
) -> int:
    """本机 CLI `labmon colab cleanup`：复用 POST /api/ephemeral/cleanup 清理已结束临时主机记录（保留 usage.jsonl）。"""
    if confirm_released and (not host_id or not instance_id):
        print("[labmon] 使用 --confirm-released 时必须同时指定临时主机标识与 --instance-id。", file=sys.stderr)
        return 2
    if not host_id and not project and not all_ended:
        print("[labmon] 请指定要清理的临时主机标识，或使用 --project <项目ID> / --all 清理已结束记录。", file=sys.stderr)
        return 2
    payload = _cleanup_payload(host_id, project, confirm_released, instance_id)
    return _cleanup_request(client, payload)
