#!/usr/bin/env python3
"""前台只读等待 PR 的 CI 与线上审查。"""

import argparse
import json
import math
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.codex_auto_review import (
    PR_RUN_CLOCK_SKEW, is_codex_bot_login, is_review_request, parse_codex_review_state, parse_iso8601,
)

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number title url state isDraft createdAt headRefOid mergeable mergeStateStatus
      reactions(first: 50) { ...Reactions }
      comments(last: 100) {
        nodes { author { login } authorAssociation body createdAt reactions(first: 50) { ...Reactions } }
      }
      reviews(last: 100) { nodes { author { login } state body submittedAt commit { oid } } }
      commits(last: 1) {
        nodes {
          commit {
            oid pushedDate
            statusCheckRollup {
              contexts(first: 100) {
                nodes {
                  __typename
                  ... on CheckRun { name status conclusion detailsUrl startedAt completedAt }
                  ... on StatusContext { context state targetUrl createdAt }
                }
              }
            }
          }
        }
      }
    }
  }
}
fragment Reactions on ReactionConnection { nodes { content createdAt user { login } } }
"""
FAILED = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"}
REQUIRED_CHECKS = {"tests (3.11)", "worker-py38"}
GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
RESULTS = {
    "merged": (0, "已合并"), "closed": (0, "已关闭"), "ready_to_merge": (0, "CI 通过，审查无意见"),
    "draft": (2, "草稿不会自动请审"), "conflict": (2, "有冲突，先变基"),
    "ci_failed": (2, "检查失败"), "codex_findings": (2, "有审查意见"),
    "codex_failed": (3, "审查失败，可派兜底审查"), "codex_timeout": (3, "审查超时，请核对自动请审记录或派兜底审查"),
    "timeout": (3, "等待超时，请重查"), "query_failed": (1, "查询失败"),
    "ci_running": (4, "等待检查"), "codex_waiting": (4, "等待请审"), "codex_running": (4, "审查中"),
}


def _by_bot(item: dict[str, Any]) -> bool:
    return is_codex_bot_login((item.get("author") or {}).get("login"))


def _head_floor(data: dict[str, Any]) -> datetime | None:
    """用服务端检查或推送时间定位当前提交，单靠开 PR 时间无法区分多次推送。"""
    times = [at for check in data.get("statusCheckRollup") or []
             if (at := parse_iso8601(check.get("startedAt") or check.get("createdAt")))]
    head = min(times) if times else parse_iso8601(data.get("headCommitTime"))
    if head is None:
        return None
    return max(head, parse_iso8601(data.get("createdAt")) or head)


def _latest_reaction(data: dict[str, Any]) -> str | None:
    floor = _head_floor(data)
    requests = [c for c in data.get("comments") or []
                if not _by_bot(c) and is_review_request(c.get("authorAssociation"), c.get("body"))]
    if floor is None and len(requests) != 1:
        return None
    # 请审可能早于检查启动，只有匹配请审评论时允许这段时差。
    current = [(at, c) for c in requests if (at := parse_iso8601(c.get("createdAt")))
               and (floor is None or at >= floor - PR_RUN_CLOCK_SKEW)]
    targets = []
    if current:
        req_at, request = max(current, key=lambda pair: pair[0])
        targets.append((request, req_at))
        floor = max(req_at, floor) if floor is not None else req_at
    if floor is None:
        return None
    targets.append((data, floor))

    events = []
    for target, since in targets:
        for item in target.get("reactions") or []:
            content = item.get("content")
            if content not in ("THUMBS_UP", "EYES") or not is_codex_bot_login((item.get("user") or {}).get("login")):
                continue
            at = parse_iso8601(item.get("createdAt"))
            if at and at >= since:
                events.append((at, content))
    return max(events)[1] if events else None


def _review_status(data: dict[str, Any], overdue: bool) -> str:
    head = data.get("headRefOid") or ""
    reviews = [r for r in data.get("reviews") or []
               if head and _by_bot(r) and (r.get("commit") or {}).get("oid") == head]
    for comment in reversed(data.get("comments") or []):
        if not _by_bot(comment):
            continue
        body = comment.get("body") or ""
        state = parse_codex_review_state(body, head)
        if state is None:
            if "codex-review-receipt" in body and any(head.startswith(sha) for sha in re.findall(r"\b[0-9a-f]{7,40}\b", body)):
                if reviews:
                    return "codex_findings"
                flagged = re.search(r'has_(?:any|unresolved)_findings"?\s*[:=]\s*true', body, re.I)
                return "codex_findings" if flagged else "ready_to_merge"
            continue
        status = state.get("status")
        if status == "completed":
            if state.get("has_any_findings") is True or state.get("has_unresolved_findings") is True:
                return "codex_findings"
            if any(r.get("state") in ("CHANGES_REQUESTED", "COMMENTED") and (r.get("body") or "").strip() for r in reviews):
                return "codex_findings"
            return "ready_to_merge"
        if status in ("failed", "error", "errored", "cancelled"):
            return "codex_failed"
        return "codex_timeout" if overdue else "codex_running"
    if reviews:
        return "codex_findings"
    reaction = _latest_reaction(data)
    if reaction == "THUMBS_UP":
        return "ready_to_merge"
    if overdue:
        return "codex_timeout"
    return "codex_running" if reaction == "EYES" else "codex_waiting"


def evaluate_pr(data: dict[str, Any], *, ci_green_since: float | None, now: float, codex_timeout: float) -> dict[str, Any]:
    """只评估一次快照，调用方负责换提交时清空计时。"""
    result = {"number": data.get("number"), "url": data.get("url") or "", "head_sha": data.get("headRefOid") or "",
              "ci_green_since": None}
    for condition, status in ((data.get("state") == "MERGED", "merged"), (data.get("state") == "CLOSED", "closed"),
                              (data.get("isDraft"), "draft"), (data.get("mergeable") == "CONFLICTING", "conflict")):
        if condition:
            return dict(result, status=status)

    checks = data.get("statusCheckRollup") or []
    failures = []
    pending = REQUIRED_CHECKS.copy()
    green = True
    for check in checks:
        outcome = check.get("conclusion") or check.get("state") or check.get("status")
        if outcome == "SUCCESS":
            pending.discard(check.get("name") or check.get("context"))
        if outcome in FAILED:
            failures.append({"name": check.get("name") or check.get("context") or "未命名检查",
                             "url": check.get("detailsUrl") or check.get("targetUrl") or ""})
        if outcome not in GREEN or check.get("status") not in (None, "COMPLETED", *GREEN):
            green = False
    if failures:
        return dict(result, status="ci_failed", failures=failures)
    if pending or not green:
        review = _review_status(data, overdue=False)
        if review in ("codex_findings", "codex_failed"):
            return dict(result, status=review)
        return dict(result, status="ci_running")
    since = now if ci_green_since is None else ci_green_since
    return dict(result, status=_review_status(data, now - since >= codex_timeout), ci_green_since=since)


def fetch(pr: int, repo: str) -> dict[str, Any]:
    if not re.fullmatch(r"[^/\s]+/[^/\s]+", repo):
        raise ValueError("仓库格式应为 所有者/仓库名")
    owner, name = repo.split("/")
    cmd = ["gh", "api", "graphql", "-f", "query=" + QUERY,
           "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={pr}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise RuntimeError(f"gh 退出码 {proc.returncode}")
    payload = json.loads(proc.stdout)
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("GraphQL 查询失败")
    try:
        data = payload["data"]["repository"]["pullRequest"]
        if data["number"] != pr:
            raise ValueError("PR 编号不符")
        for key in ("comments", "reviews", "reactions"):
            data[key] = data[key]["nodes"]
        for comment in data["comments"]:
            comment["reactions"] = comment["reactions"]["nodes"]
        commits = data.pop("commits")["nodes"]
        commit = commits[-1]["commit"] if commits else {}
        if commit and commit["oid"] != data["headRefOid"]:
            raise ValueError("当前提交不符")
        data["headCommitTime"] = commit.get("pushedDate")
        rollup = commit.get("statusCheckRollup")
        data["statusCheckRollup"] = rollup["contexts"]["nodes"] if rollup else []
    except (KeyError, TypeError) as exc:
        raise ValueError("PR 数据无效") from exc
    return data


def _output(rows: list[dict[str, Any]], as_json: bool, *, terminal_only: bool = False) -> int:
    codes = set()
    for row in rows:
        status = row["status"]
        code, message = RESULTS[status]
        if not terminal_only or code in (0, 2, 3):
            codes.add(code)
        if not as_json:
            links = " ".join(f"{f['name']} {f['url']}" for f in row.get("failures", []))
            print(f"#{row['number']} [{status}] {row['head_sha'][:7] or '-'} {message} {links or row['url']}".rstrip())
    if as_json:
        print(json.dumps(rows, ensure_ascii=False))
    return next(code for code in (1, 2, 3, 4, 0) if code in codes)


def watch(args: argparse.Namespace, clock=time.monotonic, sleep=time.sleep) -> int:
    deadline = clock() + args.timeout
    previous: dict[int, dict[str, Any]] = {}
    warn_at: dict[int, float] = {}
    while True:
        rows = []
        for pr in dict.fromkeys(args.pr):
            old = previous.get(pr, {})
            try:
                data = fetch(pr, args.repo)
            except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
                now = clock()
                if pr not in warn_at or now >= warn_at[pr]:
                    reason = "查询超时" if isinstance(exc, subprocess.TimeoutExpired) else "返回数据无效"
                    if isinstance(exc, OSError):
                        reason = "无法运行 gh"
                    elif isinstance(exc, RuntimeError):
                        reason = str(exc)
                    print(f"#{pr} 查询失败（{reason}）", file=sys.stderr)
                    warn_at[pr] = now + 60
                rows.append(dict(old, number=pr, status="query_failed", head_sha=old.get("head_sha", ""), url=old.get("url", "")))
                continue
            since = old.get("ci_green_since") if old.get("head_sha") == data.get("headRefOid") else None
            row = evaluate_pr(data, ci_green_since=since, now=clock(), codex_timeout=args.codex_timeout)
            previous[pr] = row
            rows.append(row)
        done = [RESULTS[row["status"]][0] in (0, 2, 3) for row in rows]
        if args.once:
            return _output(rows, args.json)
        if (all if args.all else any)(done):
            return _output(rows, args.json, terminal_only=True)
        remaining = deadline - clock()
        if remaining <= 0:
            for row in rows:
                if RESULTS[row["status"]][0] == 4:
                    row["status"] = "timeout"
            return _output(rows, args.json)
        sleep(min(args.every, remaining))


class Parser(argparse.ArgumentParser):
    def format_help(self) -> str:
        return super().format_help().replace("usage:", "用法：", 1)

    def error(self, message: str) -> None:
        self.exit(1, "参数错误，请用 --help 查看用法。\n")


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__, add_help=False, usage="%(prog)s PR号 [PR号 ...] [选项]")
    parser._positionals.title = "位置参数"
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示用法")
    parser.add_argument("pr", nargs="+", type=int, metavar="PR号")
    parser.add_argument("--repo", default="SmallSpider0/labmon-open", help="仓库，格式为 所有者/仓库名")
    parser.add_argument("--every", type=float, default=20, help="查询间隔，默认 20 秒")
    parser.add_argument("--timeout", type=float, default=2400, help="总等待时间，默认 2400 秒")
    parser.add_argument("--codex-timeout", type=float, default=1800, help="CI 全绿后等待审查的时间，默认 1800 秒")
    parser.add_argument("--all", action="store_true", help="等全部 PR 出结果")
    parser.add_argument("--once", action="store_true", help="只查一轮")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    if min(args.pr) <= 0 or args.every <= 0 or not all(math.isfinite(t) and t >= 0 for t in (args.every, args.timeout, args.codex_timeout)):
        parser.error("编号和间隔须为正数，超时不能为负数")
    return watch(args)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
