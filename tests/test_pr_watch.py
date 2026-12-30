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
GREEN = [{"name": name, "status": "COMPLETED", "conclusion": "SUCCESS"} for name in ("tests (3.11)", "worker-py38")]


def snapshot(number=1, **fields):
    return {"number": number, "state": "OPEN", "headRefOid": HEAD, "statusCheckRollup": GREEN, **fields}


def marker(status="completed", sha: str | None = HEAD, **fields):
    payload = {"code_review": {"status": status, "commit_sha": sha, **fields}}
    return f"<!-- codex-review-state:v1 {json.dumps(payload)} -->"


def comment(body, login=BOT):
    return {"author": {"login": login}, "body": body}


def opinion(sha=HEAD, state="COMMENTED", body="请补测试", login=BOT):
    return dict(comment(body, login), state=state, commit={"oid": sha})


def evaluate(since=None, *, allow_prior_clean_review=False, **fields):
    return watch.evaluate_pr(snapshot(**fields), ci_green_since=since, now=10, codex_timeout=10,
                             allow_prior_clean_review=allow_prior_clean_review)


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
        for sha, expected, with_running in ((HEAD[:7], "ready_to_merge", "ready_to_merge"),
                                            (HEAD, "ready_to_merge", "ready_to_merge"),
                                            (HEAD[:6], "codex_waiting", "codex_running"),
                                            (HEAD[:7] + "f", "codex_waiting", "codex_running")):
            comments = [comment(f"<!-- codex-review-receipt {sha} -->")]
            self.assertEqual(evaluate(comments=comments, reviews=[opinion("bbbbbbb")])["status"], expected)
            self.assertEqual(evaluate(comments=comments, reviews=[opinion(body="")])["status"], "codex_findings")
            self.assertEqual(evaluate(comments=[comment(marker("running"))] + comments)["status"], with_running)

    def test_receipt_ordering(self):
        clean = comment(f"<!-- codex-review-receipt {HEAD} -->")
        short = comment(f"<!-- codex-review-receipt {HEAD[:7]} -->")
        flagged = comment(f'<!-- codex-review-receipt {HEAD} "has_unresolved_findings":true -->')
        bad_sha = comment(f"<!-- codex-review-receipt {HEAD[:7]}f -->")
        for old_state in ("running", "failed"):
            # 较新的有效回执覆盖更早未更新的 running/failed 汇总，且不受 overdue 影响
            self.assertEqual(evaluate(0, comments=[comment(marker(old_state)), clean])["status"], "ready_to_merge")
            self.assertEqual(evaluate(0, comments=[comment(marker(old_state)), short])["status"], "ready_to_merge")
            self.assertEqual(evaluate(0, comments=[comment(marker(old_state)), flagged])["status"], "codex_findings")
        # 命中当前提交回执时仍保留 bot review 优先判 codex_findings（旧提交 review 不干扰）
        self.assertEqual(evaluate(comments=[comment(marker("running")), clean], reviews=[opinion(body="")])["status"], "codex_findings")
        self.assertEqual(evaluate(comments=[comment(marker("running")), clean], reviews=[opinion("bbbbbbb")])["status"], "ready_to_merge")
        # 非 bot 回执、短于 7 位或不匹配提交的回执不能覆盖旧 running
        self.assertEqual(evaluate(1, comments=[comment(marker("running")), bad_sha])["status"], "codex_running")
        self.assertEqual(evaluate(0, comments=[comment(marker("running")), bad_sha])["status"], "codex_timeout")
        self.assertEqual(evaluate(1, comments=[comment(marker("running")), comment(clean["body"], "其他")])["status"], "codex_running")
        # 忽略回执后更晚出现的非 bot running 注释
        self.assertEqual(evaluate(comments=[comment(marker("running")), clean, comment(marker("running"), "其他")])["status"], "ready_to_merge")
        # 更新的 state 评论仍优先于更早的回执
        for old_receipt in (clean, flagged):
            self.assertEqual(evaluate(1, comments=[old_receipt, comment(marker("running"))])["status"], "codex_running")
            self.assertEqual(evaluate(0, comments=[old_receipt, comment(marker("running"))])["status"], "codex_timeout")
            self.assertEqual(evaluate(comments=[old_receipt, comment(marker("failed"))])["status"], "codex_failed")
        self.assertEqual(evaluate(comments=[clean, comment(marker(has_any_findings=True))])["status"], "codex_findings")
        self.assertEqual(evaluate(comments=[flagged, comment(marker())])["status"], "ready_to_merge")
        self.assertEqual(evaluate(comments=[comment(marker(has_any_findings=True)), clean])["status"], "ready_to_merge")
        self.assertEqual(evaluate(comments=[comment(marker()), flagged])["status"], "codex_findings")


OLD = "2026-01-01T00:00:00Z"
START = "2026-01-01T00:10:00Z"
REQUEST = "2026-01-01T00:11:00Z"
LATER = "2026-01-01T00:12:00Z"


def reaction(at=LATER, content="THUMBS_UP", login=review.CODEX_BOT_LOGIN):
    return {"user": {"login": login}, "createdAt": at, "content": content}


def request(at=REQUEST, reactions=None, association="MEMBER"):
    return dict(comment(" " + review.REVIEW_COMMENT_BODY + " ", "成员"), authorAssociation=association,
                createdAt=at, reactions=reactions or [])


def graphql(data, pushed=None):
    pr = dict(data)
    commit = {"oid": pr["headRefOid"], "pushedDate": pushed, "committedDate": OLD,
              "statusCheckRollup": {"contexts": {"nodes": pr.pop("statusCheckRollup")}}}
    pr["commits"] = {"nodes": [{"commit": commit}]}
    for key in ("reactions", "comments", "reviews"):
        pr[key] = {"nodes": pr.get(key, [])}
    for item in pr["comments"]["nodes"]:
        item["reactions"] = {"nodes": item.get("reactions", [])}
    return {"data": {"repository": {"pullRequest": pr}}}


class ReactionTest(SmallTest):
    def test_parallel_ci_and_review(self):
        for checks in ([], GREEN[:1], [dict(GREEN[1], conclusion="SKIPPED"), GREEN[0]],
                       GREEN + [{"status": "IN_PROGRESS"}]):
            fields = dict(headCommitTime=START, statusCheckRollup=checks)
            self.assertEqual(evaluate(0, reactions=[reaction()], **fields)["status"], "ci_running")
            self.assertEqual(evaluate(comments=[comment(marker())], **fields)["status"], "ci_running")
            self.assertEqual(evaluate(reviews=[opinion()], **fields)["status"], "codex_findings")
            self.assertEqual(evaluate(comments=[comment(marker("failed"))], **fields)["status"], "codex_failed")
        failed = GREEN + [{"state": "FAILURE"}]
        self.assertEqual(evaluate(statusCheckRollup=failed, reviews=[opinion()])["status"], "ci_failed")

    def test_request_before_checks(self):
        checks = [dict(check, startedAt="2026-01-01T00:10:45Z") for check in GREEN]
        early = request(START, [reaction("2026-01-01T00:10:30Z")])
        row = evaluate(statusCheckRollup=checks, comments=[early])
        self.assertEqual(row["status"], "ready_to_merge")
        self.assertNotIn("prior_clean_review", row)

    def test_thumbs_up(self):
        for fields in ({"comments": [request(reactions=[reaction()])]}, {"reactions": [reaction()]},
                       {"comments": [request()], "reactions": [reaction(REQUEST)]}):
            self.assertEqual(evaluate(0, headCommitTime=START, **fields)["status"], "ready_to_merge")

    def test_old_round(self):
        for fields in ({"comments": [request(OLD, [reaction()])]}, {"reactions": [reaction(OLD)]},
                       {"comments": [request(), request(START, [reaction()])], "reactions": [reaction(START)]}):
            for since, expected in ((None, "codex_waiting"), (0, "codex_timeout")):
                self.assertEqual(evaluate(since, headCommitTime=START, **fields)["status"], expected)

    def test_request_and_user(self):
        for login in ("路人", "成员"):
            reactions = [reaction(login=login), reaction(content="EYES", login=login)]
            self.assertEqual(evaluate(headCommitTime=START, reactions=reactions,
                                      comments=[request(reactions=reactions)])["status"], "codex_waiting")
        for association in ("NONE", None):
            item = request(reactions=[reaction()], association=association)
            self.assertEqual(evaluate(headCommitTime=START, comments=[item])["status"], "codex_waiting")

    def test_latest_reaction(self):
        for body, replies in (([reaction(LATER, "EYES")], [reaction(REQUEST)]),
                              ([], [reaction(LATER, "EYES"), reaction(REQUEST)])):
            fields = dict(headCommitTime=START, comments=[request(reactions=replies)], reactions=body)
            self.assertEqual(evaluate(**fields)["status"], "codex_running")
            self.assertEqual(evaluate(0, **fields)["status"], "codex_timeout")
        fields = dict(headCommitTime=START, reactions=[reaction(), reaction(REQUEST, "EYES")])
        self.assertEqual(evaluate(**fields)["status"], "ready_to_merge")
        self.assertEqual(evaluate(**fields, reviews=[opinion()])["status"], "codex_findings")
        self.assertEqual(evaluate(**fields, comments=[comment(marker("failed"))])["status"], "codex_failed")
        receipt = comment(f'<!-- codex-review-receipt {HEAD} has_any_findings=true -->')
        self.assertEqual(evaluate(**fields, comments=[receipt])["status"], "codex_findings")

    def test_floor(self):
        checks = [GREEN[1], dict(GREEN[0], startedAt=LATER), {"state": "SUCCESS", "createdAt": REQUEST}]
        self.assertEqual(evaluate(statusCheckRollup=checks, reactions=[reaction(REQUEST)])["status"], "ready_to_merge")
        self.assertEqual(evaluate(statusCheckRollup=checks, reactions=[reaction("2026-01-01T00:10:30Z")])["status"],
                         "codex_waiting")
        self.assertEqual(evaluate(statusCheckRollup=checks, createdAt=LATER,
                                  reactions=[reaction(REQUEST)])["status"], "codex_waiting")
        current = request(reactions=[reaction()])
        self.assertEqual(evaluate(comments=[current])["status"], "ready_to_merge")
        self.assertEqual(evaluate(comments=[request(OLD), current])["status"], "codex_waiting")
        self.assertEqual(evaluate(createdAt=OLD, reactions=[reaction()])["status"], "codex_waiting")

    def test_push_time_and_empty_response(self):
        for pushed, at, expected in ((START, OLD, "codex_waiting"), (None, LATER, "codex_waiting"),
                                     (START, LATER, "ready_to_merge")):
            data = snapshot(reactions=[reaction(at)])
            reply = subprocess.CompletedProcess([], 0, json.dumps(graphql(data, pushed)))
            with patch.object(subprocess, "run", return_value=reply):
                self.assertEqual(evaluate(**watch.fetch(1, "demo/repo"))["status"], expected)
        for payload in ({"data": {"repository": {"pullRequest": None}}}, {"errors": [{}]}, {}):
            reply = subprocess.CompletedProcess([], 0, json.dumps(payload))
            with patch.object(subprocess, "run", return_value=reply), self.assertRaises(ValueError):
                watch.fetch(1, "demo/repo")

    def test_graphql(self):
        checks = [GREEN[1], dict(GREEN[0], __typename="CheckRun", startedAt=START),
                  {"__typename": "StatusContext", "context": "构建", "state": "SUCCESS", "createdAt": LATER}]
        data = snapshot(createdAt=OLD, comments=[request(reactions=[reaction()])], reactions=[reaction(OLD)],
                        reviews=[opinion("bbbbbbb")], statusCheckRollup=checks)
        reply = subprocess.CompletedProcess([], 0, json.dumps(graphql(data, START)))
        with patch.object(subprocess, "run", return_value=reply) as query:
            result = watch.fetch(1, "demo/repo")
            query.assert_called_once()
            with self.assertRaises(ValueError):
                watch.fetch(1, "demo")
            query.assert_called_once()
        self.assertEqual(result["headCommitTime"], START)
        self.assertEqual(result["comments"][0]["reactions"], [reaction()])
        for key in ("createdAt", "reactions", "reviews", "statusCheckRollup"):
            self.assertEqual(result[key], data[key])
        self.assertEqual(evaluate(**result)["status"], "ready_to_merge")


PRIOR = "b" * 40
RECEIPT = f"<!-- codex-review-receipt {PRIOR[:7]} -->"


class PriorReviewTest(SmallTest):
    def test_clean(self):
        for fields in (dict(comments=[comment(marker(sha=PRIOR))]), dict(comments=[comment(RECEIPT)]),
                       dict(reactions=[reaction(OLD)]), dict(comments=[request(OLD, [reaction(START)])]),
                       dict(comments=[request(OLD, [reaction(LATER)])])):
            with self.subTest(fields=fields):
                fields["headCommitTime"] = LATER
                for since, expected in ((None, "codex_waiting"), (0, "codex_timeout")):
                    strict = evaluate(since, **fields)
                    self.assertEqual(strict["status"], expected)
                    self.assertTrue(strict["prior_clean_review"])
                    allowed = evaluate(since, allow_prior_clean_review=True, **fields)
                    self.assertEqual(allowed["status"], "ready_to_merge")
                    self.assertTrue(allowed["prior_clean_review"])
                for checks, expected in ((GREEN[:1], "ci_running"), (GREEN + [{"state": "ERROR"}], "ci_failed")):
                    row = evaluate(0, allow_prior_clean_review=True, statusCheckRollup=checks, **fields)
                    self.assertEqual(row["status"], expected)

    def test_not_clean(self):
        clean = comment(marker(sha="ccccccc"))
        for body in (marker("failed", PRIOR), marker("running", PRIOR), marker(sha=PRIOR, has_any_findings=True),
                     marker(sha=PRIOR, has_unresolved_findings=True), RECEIPT.replace("-->", "has_any_findings=true -->")):
            for comments in ([comment(body)], [clean, comment(body)], [comment(clean["body"] + body)]):
                with self.subTest(comments=comments):
                    row = evaluate(allow_prior_clean_review=True, comments=comments)
                    self.assertEqual(row["status"], "codex_waiting")
                    self.assertNotIn("prior_clean_review", row)
        for body, review_item in ((marker(sha=PRIOR[:7]), opinion(PRIOR)), (RECEIPT, opinion(PRIOR, body="")),
                                  (marker(sha=PRIOR), opinion(PRIOR, "CHANGES_REQUESTED"))):
            row = evaluate(allow_prior_clean_review=True, comments=[comment(body)], reviews=[review_item])
            self.assertEqual(row["status"], "codex_waiting")

    def test_order(self):
        clean = dict(comment(marker(sha=PRIOR)), createdAt=START)
        failed = dict(comment(marker("failed", "ccccccc")), createdAt=REQUEST)
        for fields in (dict(comments=[failed, clean]), dict(comments=[failed], reactions=[reaction(START)]),
                       dict(comments=[clean], reviews=[dict(opinion("ccccccc"), submittedAt=REQUEST)]),
                       dict(comments=[failed, request(OLD, [reaction(START)])]),
                       dict(reactions=[reaction(START), reaction(REQUEST, "EYES")]),
                       dict(comments=[comment(RECEIPT, "其他")]), dict(reactions=[reaction(OLD, login="其他")]),
                       dict(comments=[request(OLD, [reaction(START)], association="NONE")])):
            with self.subTest(fields=fields):
                row = evaluate(allow_prior_clean_review=True, headCommitTime=LATER, **fields)
                self.assertEqual(row["status"], "codex_waiting")
        row = evaluate(allow_prior_clean_review=True, comments=[clean, dict(failed, createdAt=OLD)])
        self.assertEqual(row["status"], "ready_to_merge")

    def test_superseded_request_at_skew_boundary(self):
        early = request(START, [reaction("2026-01-01T00:10:30Z")])
        row = evaluate(allow_prior_clean_review=True, headCommitTime=REQUEST, comments=[early, request()])
        self.assertEqual(row["status"], "codex_waiting")
        self.assertNotIn("prior_clean_review", row)

    def test_inline_review_after_receipt(self):
        clean = dict(comment(RECEIPT), createdAt=START)
        for state in ("COMMENTED", "CHANGES_REQUESTED"):
            with self.subTest(state=state):
                item = dict(opinion("ccccccc", state, body=""), submittedAt=REQUEST)
                row = evaluate(allow_prior_clean_review=True, comments=[clean], reviews=[item])
                self.assertEqual(row["status"], "codex_waiting")
                self.assertNotIn("prior_clean_review", row)
        for state in ("APPROVED", "DISMISSED"):
            item = dict(opinion(PRIOR, state), submittedAt=REQUEST)
            row = evaluate(allow_prior_clean_review=True, comments=[clean], reviews=[item])
            self.assertEqual(row["status"], "ready_to_merge")
        # 同一提交的空正文行内意见不能被更晚到达的同提交回执洗白。
        same = dict(opinion(PRIOR, "COMMENTED", body=""), submittedAt=START)
        later_receipt = dict(comment(RECEIPT), createdAt=REQUEST)
        row = evaluate(allow_prior_clean_review=True, comments=[later_receipt], reviews=[same])
        self.assertEqual(row["status"], "codex_waiting")
        self.assertNotIn("prior_clean_review", row)

    def test_clean_after_inline_review(self):
        for sha, fields in (("ccccccc", dict(comments=[dict(comment(RECEIPT), createdAt=REQUEST)])),
                            (PRIOR, dict(comments=[dict(comment(marker(sha=PRIOR)), createdAt=REQUEST)])),
                            (PRIOR, dict(reactions=[reaction(REQUEST)]))):
            with self.subTest(fields=fields):
                item = dict(opinion(sha, body=""), submittedAt=START)
                row = evaluate(allow_prior_clean_review=True, headCommitTime=LATER, reviews=[item], **fields)
                self.assertEqual(row["status"], "ready_to_merge")
                self.assertTrue(row["prior_clean_review"])

    def test_parallel_request(self):
        # 新请审晚于本轮 EYES，不能把正在审查误判为尚未启动。
        for target in (dict(reactions=[reaction(START, "EYES")]),
                       dict(comments=[request(START, [reaction(START, "EYES")])])):
            comments = [comment(RECEIPT), *target.pop("comments", []), request()]
            row = evaluate(allow_prior_clean_review=True, headCommitTime=START, comments=comments, **target)
            self.assertEqual(row["status"], "codex_running")

    def test_current_round(self):
        for fields, expected in ((dict(comments=[comment(marker())]), "ready_to_merge"),
                                 (dict(comments=[comment(marker("failed"))]), "codex_failed"),
                                 (dict(comments=[comment(marker(has_any_findings=True))]), "codex_findings"),
                                 (dict(reviews=[opinion()]), "codex_findings"),
                                 (dict(comments=[comment(marker("running"))]), "codex_running"),
                                 (dict(comments=[request(reactions=[reaction(content="EYES")])]), "codex_running"),
                                 (dict(reactions=[reaction(content="EYES")]), "codex_running")):
            with self.subTest(fields=fields):
                fields["comments"] = [comment(RECEIPT), *fields.get("comments", [])]
                for since in (None, 0):
                    row = evaluate(since, allow_prior_clean_review=True, headCommitTime=START, **fields)
                    overdue = since == 0 and expected == "codex_running"
                    self.assertEqual(row["status"], "codex_timeout" if overdue else expected)
                    self.assertNotIn("prior_clean_review", row)


class WatchTest(SmallTest):
    def invoke(self, args, responses):
        ticks = 0

        def advance(seconds):
            nonlocal ticks
            ticks += seconds

        def reply(value):
            if isinstance(value, dict):
                return subprocess.CompletedProcess([], 0, json.dumps(graphql(value)))
            return value

        out, err = io.StringIO(), io.StringIO()
        run = partial(watch.watch, clock=lambda: ticks, sleep=advance)
        with patch.object(watch, "watch", run), patch.object(subprocess, "run", side_effect=list(map(reply, responses))) as query:
            with redirect_stdout(out), redirect_stderr(err):
                code = watch.main(args.split())
        return code, out.getvalue(), err.getvalue(), query.call_args_list

    def test_prior_cli(self):
        for args, expected, status in (("--once", 4, "codex_waiting"), ("--codex-timeout 0", 3, "codex_timeout"),
                                       ("--once --allow-prior-clean-review", 0, "ready_to_merge")):
            with self.subTest(args=args):
                code, out, _, _ = self.invoke(f"1 {args} --json", [snapshot(comments=[comment(RECEIPT)])])
                row, = json.loads(out)
                self.assertEqual((code, row["status"]), (expected, status))
                self.assertTrue(row["prior_clean_review"])
                code, out, _, _ = self.invoke(f"1 {args}", [snapshot(comments=[comment(RECEIPT)])])
                self.assertEqual(code, expected)
                self.assertIn("沿用前序无意见审查" if code == 0 else "--allow-prior-clean-review", out)

    def test_incomplete_history(self):
        payload = graphql(snapshot(comments=[comment(RECEIPT)]))
        payload["data"]["repository"]["pullRequest"]["reviews"]["pageInfo"] = {"hasPreviousPage": True}
        reply = subprocess.CompletedProcess([], 0, json.dumps(payload))
        code, out, _, _ = self.invoke("1 --once --allow-prior-clean-review", [reply])
        self.assertEqual(code, 4)
        self.assertIn("codex_waiting", out)

    def test_review_before_ci(self):
        fields = {"comments": [request(reactions=[reaction()])]}
        running = snapshot(statusCheckRollup=GREEN[:1], **fields)
        complete = snapshot(comments=[request(reactions=[reaction()])])
        code, out, _, calls = self.invoke("1", [running, complete])
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertIn("ready_to_merge", out)
        code, out, _, calls = self.invoke("1", [snapshot(statusCheckRollup=[], reviews=[opinion()])])
        self.assertEqual((code, len(calls)), (2, 1))
        self.assertIn("codex_findings", out)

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
        self.assertEqual(calls[0].args[0], ["gh", "api", "graphql", "-f", "query=" + watch.QUERY,
                                            "-F", "owner=demo", "-F", "name=repo", "-F", "number=1"])
        self.assertEqual(calls[0].kwargs, {"capture_output": True, "text": True, "timeout": 60})
        self.assertEqual(self.invoke("1 --once", errors)[0], 1)
        self.assertEqual(self.invoke("1 --timeout 1", errors)[0], 1)

    def test_bad_args(self):
        for args in ("", "0", "甲", "1 --every 0", "1 --timeout -1", "1 --codex-timeout nan"):
            with self.subTest(args=args), self.assertRaises(SystemExit) as raised:
                self.invoke(args, [])
            self.assertEqual(raised.exception.code, 1)
