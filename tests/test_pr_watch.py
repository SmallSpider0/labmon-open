"""PR 监听离线测试，所有查询都使用合成快照。"""

import io
import json
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from unittest.mock import patch

from tests.sizes import SmallTest
from tools import codex_auto_review as review
from tools import pr_watch as watch

HEAD = "abcdef0123456789" * 2 + "abcdabcd"
BOT = review.CODEX_BOT_LOGIN.removesuffix("[bot]")
GREEN = [{"status": "COMPLETED", "conclusion": "SUCCESS"}]


def snapshot(number=1, **fields):
    return {"number": number, "state": "OPEN", "headRefOid": HEAD, "statusCheckRollup": GREEN, **fields}


def marker(status="completed", sha: str | None = HEAD, **fields):
    payload = {"code_review": {"status": status, "commit_sha": sha, **fields}}
    return f"<!-- codex-review-state:v1 {json.dumps(payload)} -->"


def comment(body, login=BOT):
    return {"author": {"login": login}, "body": body}


def opinion(sha=HEAD, state="COMMENTED", body="请补测试", login=BOT):
    return dict(comment(body, login), state=state, commit={"oid": sha})


def evaluate(since=None, **fields):
    return watch.evaluate_pr(snapshot(**fields), ci_green_since=since, now=10, codex_timeout=10)


class ReviewTest(SmallTest):
    def test_login(self):
        for login in (BOT, BOT.upper(), review.CODEX_BOT_LOGIN, review.CODEX_BOT_LOGIN.upper()):
            self.assertTrue(review.is_codex_bot_login(login))
        for login in (None, 1, "", BOT + "x", BOT + "[bot][bot]"):
            self.assertFalse(review.is_codex_bot_login(login))

    def test_state(self):
        for body in (None, 1, marker(sha=HEAD[:6]), marker(sha=HEAD[:7] + "f"), marker(sha=None),
                     "<!-- codex-review-state {坏数据} -->", '<!-- codex-review-state {"code_review":1} -->'):
            with self.subTest(body=body):
                self.assertIsNone(review.parse_codex_review_state(body, HEAD))
                self.assertFalse(review.codex_state_matches_sha(body, HEAD))
        for sha in (HEAD[:7], HEAD[:10], HEAD):
            body = marker("running") + marker(sha=sha, has_any_findings=True) + marker("failed", "bbbbbbb")
            self.assertEqual(review.parse_codex_review_state(body, HEAD),
                             {"commit_sha": sha, "status": "completed", "has_any_findings": True})
            self.assertTrue(review.codex_state_matches_sha(body, HEAD))
            self.assertIsNone(review.parse_codex_review_state(body, ""))

    def test_lifecycle(self):
        for fields, expected in (({"state": "MERGED", "isDraft": True}, "merged"),
                                 ({"state": "CLOSED"}, "closed"), ({"isDraft": True}, "draft"),
                                 ({"mergeable": "CONFLICTING"}, "conflict")):
            with self.subTest(expected=expected):
                self.assertEqual(evaluate(statusCheckRollup=[], **fields)["status"], expected)

    def test_ci(self):
        for check in ([], [{"status": "IN_PROGRESS"}], [{"status": "QUEUED"}], [{"state": "EXPECTED"}],
                      [{"state": "PENDING"}], [{"status": "WAITING"}], [{"status": "REQUESTED"}], [{}]):
            with self.subTest(check=check):
                result = evaluate(0, statusCheckRollup=check)
                self.assertEqual(result["status"], "ci_running")
                self.assertIsNone(result["ci_green_since"])
        for outcome in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"):
            checks = [{"status": "QUEUED"}, {"status": "COMPLETED", "conclusion": outcome, "name": "检查", "detailsUrl": "/1"},
                      {"state": "ERROR", "context": "构建", "targetUrl": "/2"}]
            result = evaluate(statusCheckRollup=checks)
            self.assertEqual(result["status"], "ci_failed")
            self.assertEqual(result["failures"], [{"name": "检查", "url": "/1"}, {"name": "构建", "url": "/2"}])
        checks = GREEN + [{"state": "SUCCESS"}, {"conclusion": "NEUTRAL"}, {"conclusion": "SKIPPED"}]
        self.assertEqual(evaluate(statusCheckRollup=checks)["ci_green_since"], 10)

    def test_review(self):
        for status in ("failed", "error", "errored", "cancelled"):
            self.assertEqual(evaluate(comments=[comment(marker(status))])["status"], "codex_failed")
        for body in (marker(has_any_findings=True), marker(has_unresolved_findings=True)):
            self.assertEqual(evaluate(comments=[comment(body)])["status"], "codex_findings")
        for body, expected in ((marker("running"), "codex_running"), (marker("queued"), "codex_running"),
                               (marker(sha="aaaaaaa"), "codex_waiting")):
            comments = [comment(body), comment(marker(), "其他")]
            self.assertEqual(evaluate(1, comments=comments)["status"], expected)
            self.assertEqual(evaluate(0, comments=comments)["status"], "codex_timeout")
        comments = [comment(marker("failed")), comment(marker(), review.CODEX_BOT_LOGIN), comment(marker("running", "bbbbbbb"))]
        for item in (opinion(), opinion(state="CHANGES_REQUESTED")):
            self.assertEqual(evaluate(comments=comments, reviews=[item])["status"], "codex_findings")
        ignored = [opinion("bbbbbbb"), opinion(login="其他"), opinion(body=" "), opinion(state="APPROVED")]
        self.assertEqual(evaluate(0, comments=comments, reviews=ignored)["status"], "ready_to_merge")

    def test_receipt(self):
        flagged = comment(f'<!-- codex-review-receipt {HEAD} "has_any_findings":true -->')
        self.assertEqual(evaluate(comments=[flagged])["status"], "codex_findings")
        for sha, expected in ((HEAD[:7], "ready_to_merge"), (HEAD, "ready_to_merge"),
                              (HEAD[:6], "codex_waiting"), (HEAD[:7] + "f", "codex_waiting")):
            comments = [comment(f"<!-- codex-review-receipt {sha} -->")]
            self.assertEqual(evaluate(comments=comments, reviews=[opinion("bbbbbbb")])["status"], expected)
            self.assertEqual(evaluate(comments=comments, reviews=[opinion(body="")])["status"], "codex_findings")
            self.assertEqual(evaluate(comments=[comment(marker("running"))] + comments)["status"], "codex_running")


class WatchTest(SmallTest):
    def invoke(self, args, responses):
        ticks = 0

        def advance(seconds):
            nonlocal ticks
            ticks += seconds

        def reply(value):
            if isinstance(value, dict):
                return subprocess.CompletedProcess([], 0, json.dumps(value))
            return value

        out, err = io.StringIO(), io.StringIO()
        run = partial(watch.watch, clock=lambda: ticks, sleep=advance)
        with patch.object(watch, "watch", run), patch.object(subprocess, "run", side_effect=list(map(reply, responses))) as query:
            with redirect_stdout(out), redirect_stderr(err):
                code = watch.main(args.split())
        return code, out.getvalue(), err.getvalue(), query.call_args_list

    def test_new_head(self):
        changed = snapshot(headRefOid="b" * 40)
        code, out, _, calls = self.invoke("1 --codex-timeout 20 --json", [snapshot(), changed, changed])
        self.assertEqual((code, len(calls)), (3, 3))
        row, = json.loads(out)
        self.assertEqual((row["status"], row["ci_green_since"]), ("codex_timeout", 20))

    def test_any_all_once(self):
        first = [snapshot(state="MERGED"), snapshot(2)]
        code, out, _, calls = self.invoke("1 2", first)
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertIn("#1 [merged] " + HEAD[:7], out)
        self.assertIn("#2 [codex_waiting]", out)
        code, out, _, calls = self.invoke("1 2 --all --json", first + [first[0], snapshot(2, isDraft=True)])
        self.assertEqual((code, len(calls)), (2, 4))
        self.assertEqual([r["status"] for r in json.loads(out)], ["merged", "draft"])
        for rows, expected in ((first, 4), ([snapshot(isDraft=True), snapshot(2)], 2),
                               ([snapshot(), snapshot(2, state="CLOSED")], 4)):
            self.assertEqual(self.invoke("1 2 --once", rows)[0], expected)
        self.assertEqual(self.invoke("1 2 --codex-timeout 0", [snapshot(), snapshot(2, isDraft=True)])[0], 2)
        self.assertEqual(self.invoke("1 --timeout 0", [snapshot()])[:2], (3, "#1 [timeout] abcdef0 等待超时，请重查\n"))

    def test_retry(self):
        errors = [subprocess.TimeoutExpired([], 60), subprocess.CompletedProcess([], 1, "", "错误"),
                  subprocess.CompletedProcess([], 0, "无效"), OSError()]
        code, _, err, calls = self.invoke("1 --repo demo/repo --every 1", errors + [snapshot(state="CLOSED")])
        self.assertEqual((code, len(calls), err.count("查询失败")), (0, 5, 1))
        self.assertEqual(calls[0].args[0], ["gh", "pr", "view", "1", "--repo", "demo/repo", "--json", watch.FIELDS])
        self.assertEqual(calls[0].kwargs, {"capture_output": True, "text": True, "timeout": 60})
        self.assertEqual(self.invoke("1 --once", errors)[0], 1)
        self.assertEqual(self.invoke("1 --timeout 1", errors)[0], 1)

    def test_bad_args(self):
        for args in ("", "0", "甲", "1 --every 0", "1 --timeout -1", "1 --codex-timeout nan"):
            with self.subTest(args=args), self.assertRaises(SystemExit) as raised:
                self.invoke(args, [])
            self.assertEqual(raised.exception.code, 1)
