"""协作者 PR 自动触发 Codex 主审工作流与核心判定逻辑离线单测（Issue #885）。"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
from urllib import error as urlerror

from tests.sizes import SmallTest
import tools.codex_auto_review as CAR

REPO = Path(__file__).resolve().parent.parent
WORKFLOW_FILE = REPO / ".github" / "workflows" / "codex-auto-review.yml"
AGENTS_FILE = REPO / "AGENTS.md"


class FakeGitHubClient:
    """离线测试用 GitHub 只读客户端桩，所有示例数据均为合成值。"""

    def __init__(
        self,
        *,
        prs: dict[int, dict] | None = None,
        open_prs: list[dict] | None = None,
        reviews: dict[int, list[dict]] | None = None,
        comments: dict[int, list[dict]] | None = None,
        timeline: dict[int, list[dict]] | None = None,
        workflow_runs: list[dict] | None = None,
        on_list_comments=None,
    ) -> None:
        self.prs = prs or {}
        self.open_prs = open_prs if open_prs is not None else list(self.prs.values())
        self.reviews = reviews or {}
        self.comments = comments or {}
        self.timeline = timeline or {}
        self.workflow_runs = workflow_runs or []
        self.on_list_comments = on_list_comments
        self.calls: list[tuple[str, object]] = []

    def get_pr(self, pr_number: int) -> dict | None:
        self.calls.append(("get_pr", pr_number))
        return self.prs.get(pr_number)

    def list_open_prs(self) -> list[dict]:
        self.calls.append(("list_open_prs", None))
        return list(self.open_prs)

    def list_pr_reviews(self, pr_number: int) -> list[dict]:
        self.calls.append(("list_pr_reviews", pr_number))
        return list(self.reviews.get(pr_number, []))

    def list_issue_comments(self, pr_number: int) -> list[dict]:
        self.calls.append(("list_issue_comments", pr_number))
        if self.on_list_comments is not None:
            self.on_list_comments(self, pr_number)
        return list(self.comments.get(pr_number, []))

    def list_issue_timeline(self, pr_number: int) -> list[dict]:
        self.calls.append(("list_issue_timeline", pr_number))
        return list(self.timeline.get(pr_number, []))

    def list_workflow_runs(
        self,
        *,
        workflow_id: int | None,
        head_branch: str,
        since: datetime | None = None,
    ) -> list[dict]:
        self.calls.append(("list_workflow_runs", (workflow_id, head_branch)))
        return list(self.workflow_runs)


def _make_event(
    *,
    run_id: int = 1001,
    workflow_id: int = 500,
    event: str = "pull_request",
    conclusion: str = "success",
    head_sha: str = "aaa1111",
    head_branch: str = "feat/demo",
    head_repo: str = "example-org/demo-repo",
    created_at: str | None = "2026-12-08T01:00:00Z",
    pull_requests: list[dict] | None = None,
) -> dict:
    wr: dict = {
        "id": run_id,
        "workflow_id": workflow_id,
        "event": event,
        "conclusion": conclusion,
        "head_sha": head_sha,
        "head_branch": head_branch,
        "head_repository": {"full_name": head_repo} if head_repo else None,
        "pull_requests": pull_requests if pull_requests is not None else [],
    }
    if created_at is not None:
        wr["created_at"] = created_at
    return {"workflow_run": wr}


def _make_run(
    run_id: int,
    head_sha: str,
    created_at: str,
    *,
    head_branch: str = "feat/demo",
    head_repo: str = "example-org/demo-repo",
    event: str = "pull_request",
) -> dict:
    return {
        "id": run_id,
        "event": event,
        "head_sha": head_sha,
        "head_branch": head_branch,
        "head_repository": {"full_name": head_repo} if head_repo else None,
        "created_at": created_at,
    }


def _make_pr(
    number: int = 42,
    *,
    state: str = "open",
    draft: bool = False,
    head_sha: str = "aaa1111",
    head_ref: str = "feat/demo",
    head_repo: str = "example-org/demo-repo",
    author_association: str = "COLLABORATOR",
    created_at: str = "2026-12-08T00:55:00Z",
) -> dict:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "created_at": created_at,
        "author_association": author_association,
        "head": {
            "sha": head_sha,
            "ref": head_ref,
            "repo": {"full_name": head_repo} if head_repo else None,
        },
    }


class TestAutoReviewLogic(SmallTest):
    """覆盖过滤、同仓/fork PR 匹配、权限边界、去重、复审与竞态复核。"""

    def test_target_event_before_checks(self):
        pr = dict(_make_pr(), updated_at="2026-12-08T01:20:00Z")
        event = {"action": "synchronize", "pull_request": pr}
        old = {"author_association": "OWNER", "body": CAR.REVIEW_COMMENT_BODY, "created_at": pr["created_at"]}
        client = FakeGitHubClient(prs={42: pr}, comments={42: [old]})
        self.assertTrue(CAR.evaluate_auto_review(event, client, has_pat=True).should_comment)
        self.assertNotIn(("list_open_prs", None), client.calls)
        self.assertNotIn("list_workflow_runs", [name for name, _ in client.calls])
        client.comments[42].append(dict(old, created_at=pr["updated_at"]))
        client.timeline[42] = [{"event": "ready_for_review", "created_at": "2026-12-08T01:30:00Z"}]
        for action in ("synchronize", "ready_for_review", "reopened"):
            result = CAR.evaluate_auto_review(dict(event, action=action), client, has_pat=True)
            self.assertEqual(result.reason, "already_requested_for_head_sha")
        client.comments.clear()
        client.reviews[42] = [{"user": {"login": CAR.CODEX_BOT_LOGIN}, "commit_id": pr["head"]["sha"]}]
        self.assertFalse(CAR.evaluate_auto_review(event, client, has_pat=True).should_comment)

    def test_target_checks_payload_and_live_pr(self):
        pr = _make_pr()
        for bad in (_make_pr(draft=True), _make_pr(state="closed"), _make_pr(author_association="NONE")):
            for payload, live in ((bad, pr), (pr, bad)):
                client = FakeGitHubClient(prs={42: live})
                result = CAR.evaluate_auto_review({"pull_request": payload}, client, has_pat=True)
                self.assertFalse(result.should_comment)
        client = FakeGitHubClient(prs={42: _make_pr(head_sha="bbb2222")})
        self.assertEqual(CAR.evaluate_auto_review({"pull_request": pr}, client, has_pat=True).reason, "head_sha_mismatch")

    def test_no_pat_skips_without_api_calls(self) -> None:
        client = FakeGitHubClient(prs={42: _make_pr()})
        ev = _make_event(pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=False)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "no_pat")
        self.assertEqual(client.calls, [])

    def test_non_pull_request_or_non_success_skips(self) -> None:
        client = FakeGitHubClient(prs={42: _make_pr()})
        dec_push = CAR.evaluate_auto_review(_make_event(event="push"), client, has_pat=True)
        self.assertFalse(dec_push.should_comment)
        self.assertEqual(dec_push.reason, "not_pull_request_event")

        dec_fail = CAR.evaluate_auto_review(_make_event(conclusion="failure"), client, has_pat=True)
        self.assertFalse(dec_fail.should_comment)
        self.assertEqual(dec_fail.reason, "run_not_success")
        self.assertEqual(client.calls, [])

    def test_same_repo_pr_matches_and_allows_collaborator_roles(self) -> None:
        for role in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(role=role):
                pr = _make_pr(42, author_association=role)
                client = FakeGitHubClient(prs={42: pr})
                ev = _make_event(pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
                dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
                self.assertTrue(dec.should_comment)
                self.assertEqual(dec.pr_number, 42)
                self.assertEqual(dec.head_sha, "aaa1111")
                self.assertEqual(dec.reason, "eligible")

    def test_fork_pr_matches_when_workflow_run_pull_requests_empty(self) -> None:
        fork_pr = _make_pr(
            88,
            head_sha="fff8888",
            head_ref="fix/fork-branch",
            head_repo="ForkUser/demo-repo",
            author_association="COLLABORATOR",
        )
        unrelated_pr = _make_pr(
            89,
            head_sha="fff8888",
            head_ref="fix/fork-branch",
            head_repo="other-user/demo-repo",
            author_association="COLLABORATOR",
        )
        client = FakeGitHubClient(prs={88: fork_pr, 89: unrelated_pr}, open_prs=[unrelated_pr, fork_pr])
        # 验证 repo full_name 大小写不敏感匹配
        ev = _make_event(
            head_sha="fff8888",
            head_branch="fix/fork-branch",
            head_repo="forkuser/demo-repo",
            pull_requests=[],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)
        self.assertEqual(dec.pr_number, 88)
        self.assertEqual(dec.head_sha, "fff8888")
        self.assertIn(("list_open_prs", None), client.calls)
        self.assertIn(("get_pr", 88), client.calls)

    def test_draft_pr_skips(self) -> None:
        pr = _make_pr(42, draft=True)
        client = FakeGitHubClient(prs={42: pr})
        ev = _make_event(pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "pr_is_draft")
        self.assertEqual(dec.pr_number, 42)

    def test_non_collaborator_skips(self) -> None:
        for role in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", ""):
            with self.subTest(role=role):
                pr = _make_pr(42, author_association=role)
                client = FakeGitHubClient(prs={42: pr})
                ev = _make_event(pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
                dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
                self.assertFalse(dec.should_comment)
                self.assertEqual(dec.reason, "author_not_collaborator")
                self.assertEqual(dec.pr_number, 42)

    def test_head_sha_advanced_skips(self) -> None:
        pr = _make_pr(42, head_sha="bbb2222")
        client = FakeGitHubClient(prs={42: pr})
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "head_sha_mismatch")

    def test_closed_pr_skips(self) -> None:
        pr = _make_pr(42, state="closed")
        client = FakeGitHubClient(prs={42: pr}, open_prs=[])
        ev = _make_event(pull_requests=[{"number": 42, "head": {"sha": "aaa1111"}}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "pr_not_open")

    def test_dedup_rule1_codex_review_on_same_head_sha_skips(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        client = FakeGitHubClient(
            prs={42: pr},
            reviews={
                42: [
                    {"user": {"login": "chatgpt-codex-connector[bot]"}, "commit_id": "aaa1111", "state": "COMMENTED"},
                ]
            },
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "already_reviewed_by_codex")

    def test_dedup_rule2_codex_state_comment_matches_head_sha_skips(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        state_body = (
            "<!-- codex-pull-request-review-summary -->\n"
            '<!-- codex-review-state:v1 {"code_review":{"commit_sha":"aaa1111","status":"passed"}} -->\n'
            "No issues found."
        )
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {"user": {"login": "chatgpt-codex-connector[bot]"}, "body": state_body, "created_at": "2026-12-08T01:05:00Z"},
                ]
            },
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "codex_state_matches_head_sha")

    def test_dedup_rule2_ignores_non_codex_state_comment(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        state_body = '<!-- codex-review-state:v1 {"code_review":{"commit_sha":"aaa1111"}} -->'
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {"user": {"login": "demo-user"}, "body": state_body, "created_at": "2026-12-08T01:05:00Z"},
                ]
            },
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_dedup_rule3_rerun_same_head_sha_skips_even_with_new_run_and_clock_skew(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "  @codex review\n",
                        "created_at": "2026-12-08T01:10:00Z",
                    },
                ]
            },
            timeline={
                42: [
                    # 模拟开发者本机时钟超前 1 小时，证明完全不依赖 git committer.date
                    {"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T02:00:00Z"}},
                ]
            },
            workflow_runs=[
                _make_run(1002, "aaa1111", "2026-12-08T01:15:00Z"),
                _make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
            ],
        )
        ev = _make_event(
            run_id=1002,
            head_sha="aaa1111",
            created_at="2026-12-08T01:15:00Z",
            pull_requests=[{"number": 42}],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "already_requested_for_head_sha")

    def test_dedup_rule3_ignores_non_collaborator_comment(self) -> None:
        """回归 BLOCK-1：非协作者外部路人发 `@codex review` 不得阻断自动请审。"""
        for role in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", ""):
            with self.subTest(role=role):
                pr = _make_pr(42, head_sha="aaa1111")
                client = FakeGitHubClient(
                    prs={42: pr},
                    comments={
                        42: [
                            {
                                "user": {"login": "random-visitor"},
                                "author_association": role,
                                "body": "@codex review",
                                "created_at": "2026-12-08T01:02:00Z",
                            }
                        ]
                    },
                    workflow_runs=[_make_run(1001, "aaa1111", "2026-12-08T01:00:00Z")],
                )
                ev = _make_event(
                    run_id=1001,
                    head_sha="aaa1111",
                    created_at="2026-12-08T01:00:00Z",
                    pull_requests=[{"number": 42}],
                )
                dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
                self.assertTrue(dec.should_comment)
                self.assertEqual(dec.reason, "eligible")

    def test_late_old_commit_review_does_not_invalidate_current_head_request(self) -> None:
        """回归 P2-1：A 的审查迟到至 01:20 完成，不得使 B 在 01:15 发出的有效请审评论失效。"""
        pr = _make_pr(42, head_sha="bbb2222")
        client = FakeGitHubClient(
            prs={42: pr},
            reviews={
                42: [
                    {
                        "user": {"login": "chatgpt-codex-connector[bot]"},
                        "commit_id": "aaa1111",
                        "state": "COMMENTED",
                        "submitted_at": "2026-12-08T01:20:00Z",
                    }
                ]
            },
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "@codex review",
                        "created_at": "2026-12-08T01:05:00Z",
                    },
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "@codex review",
                        "created_at": "2026-12-08T01:15:00Z",
                    },
                ]
            },
            workflow_runs=[
                _make_run(1003, "bbb2222", "2026-12-08T01:25:00Z"),
                _make_run(1002, "bbb2222", "2026-12-08T01:10:00Z"),
                _make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
            ],
        )
        ev = _make_event(
            run_id=1003,
            head_sha="bbb2222",
            created_at="2026-12-08T01:25:00Z",
            pull_requests=[{"number": 42}],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "already_requested_for_head_sha")

    def test_head_change_during_decide_queries_aborts_before_eligible(self) -> None:
        """回归 P2-2（decide 内竞态）：查询评论期间 head 从 A 变为 B，末尾复核必须拦截跳过。"""
        pr_a = _make_pr(42, head_sha="aaa1111")
        pr_b = _make_pr(42, head_sha="bbb2222")

        def _push_b_midflight(cli: FakeGitHubClient, pr_num: int) -> None:
            cli.prs[pr_num] = pr_b

        client = FakeGitHubClient(
            prs={42: pr_a},
            workflow_runs=[_make_run(1001, "aaa1111", "2026-12-08T01:00:00Z")],
            on_list_comments=_push_b_midflight,
        )
        ev = _make_event(run_id=1001, head_sha="aaa1111", created_at="2026-12-08T01:00:00Z", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "head_sha_mismatch")

    def test_non_single_line_mention_does_not_count_as_dedup(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "please @codex review later",
                        "created_at": "2026-12-08T01:10:00Z",
                    },
                ]
            },
            workflow_runs=[_make_run(1001, "aaa1111", "2026-12-08T01:00:00Z")],
        )
        ev = _make_event(run_id=1001, head_sha="aaa1111", created_at="2026-12-08T01:00:00Z", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_fast_forward_push_of_predated_local_commit_triggers_rereview(self) -> None:
        """回归 P1：本地早已建好 A、B（时间均为 00:50），先推 A 并请审（01:10），再快进推送 B（01:20）必触发复审。"""
        for with_old_review in (True, False):
            with self.subTest(with_old_review=with_old_review):
                pr = _make_pr(42, head_sha="bbb2222")
                reviews = (
                    {
                        42: [
                            {
                                "user": {"login": "chatgpt-codex-connector[bot]"},
                                "commit_id": "aaa1111",
                                "state": "COMMENTED",
                                "submitted_at": "2026-12-08T01:12:00Z",
                            }
                        ]
                    }
                    if with_old_review
                    else {}
                )
                client = FakeGitHubClient(
                    prs={42: pr},
                    reviews=reviews,
                    comments={
                        42: [
                            {
                                "user": {"login": "maintainer-a"},
                                "author_association": "OWNER",
                                "body": "@codex review",
                                "created_at": "2026-12-08T01:10:00Z",
                            },
                            {
                                "user": {"login": "chatgpt-codex-connector[bot]"},
                                "body": '<!-- codex-review-state:v1 {"code_review":{"commit_sha":"aaa1111"}} -->',
                                "created_at": "2026-12-08T01:12:00Z",
                            },
                        ]
                    },
                    timeline={
                        42: [
                            {"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T00:50:00Z"}},
                            {"event": "committed", "sha": "bbb2222", "committer": {"date": "2026-12-08T00:50:30Z"}},
                        ]
                    },
                    workflow_runs=[
                        _make_run(1002, "bbb2222", "2026-12-08T01:20:00Z"),
                        _make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
                    ],
                )
                ev = _make_event(
                    run_id=1002,
                    head_sha="bbb2222",
                    created_at="2026-12-08T01:20:00Z",
                    pull_requests=[{"number": 42}],
                )
                dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
                self.assertTrue(dec.should_comment)
                self.assertEqual(dec.pr_number, 42)
                self.assertEqual(dec.head_sha, "bbb2222")

    def test_revert_to_old_sha_and_push_back_breaks_continuity_and_triggers_review(self) -> None:
        # 01:00 推 B（未审）→ 01:10 回退 A → 01:15 对 A 评 @codex review → 01:20 再推回 B
        pr = _make_pr(42, head_sha="bbb2222")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "@codex review",
                        "created_at": "2026-12-08T01:15:00Z",
                    }
                ]
            },
            workflow_runs=[
                _make_run(1003, "bbb2222", "2026-12-08T01:20:00Z"),
                # 同名分支但来自不同 fork 或已删 fork（head_repository=None）的 run 不应干扰连续段
                _make_run(10025, "bbb2222", "2026-12-08T01:12:00Z", head_repo="other-fork/demo-repo"),
                _make_run(10026, "bbb2222", "2026-12-08T01:13:00Z", head_repo=""),
                _make_run(1002, "aaa1111", "2026-12-08T01:10:00Z"),
                _make_run(1001, "bbb2222", "2026-12-08T01:00:00Z"),
            ],
        )
        ev = _make_event(
            run_id=1003,
            head_sha="bbb2222",
            created_at="2026-12-08T01:20:00Z",
            pull_requests=[{"number": 42}],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_force_push_with_older_commit_date_triggers_rereview(self) -> None:
        pr = _make_pr(42, head_sha="ccc3333")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "@codex review",
                        "created_at": "2026-12-08T01:10:00Z",
                    }
                ]
            },
            timeline={
                42: [
                    {"event": "head_ref_force_pushed", "created_at": "2026-12-08T01:25:00Z"},
                ]
            },
            workflow_runs=[
                _make_run(1002, "ccc3333", "2026-12-08T01:25:01Z"),
                _make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
            ],
        )
        ev = _make_event(
            run_id=1002,
            head_sha="ccc3333",
            created_at="2026-12-08T01:25:01Z",
            pull_requests=[{"number": 42}],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_parallel_request_before_checks_dedups_on_reopen_and_ready(self) -> None:
        """回归 PR #1692 R1 P2：并行请审早于 checks created_at 且尚无 Codex 回执时，reopened/ready_for_review 须去重。"""
        pr_a = _make_pr(42, head_sha="aaa1111", created_at="2026-12-08T01:00:00Z")
        req_a = {
            "user": {"login": "maintainer-a"},
            "author_association": "OWNER",
            "body": CAR.REVIEW_COMMENT_BODY,
            "created_at": "2026-12-08T01:00:05Z",
        }
        client = FakeGitHubClient(
            prs={42: pr_a},
            comments={42: [req_a]},
            workflow_runs=[_make_run(1001, "aaa1111", "2026-12-08T01:00:20Z")],
        )
        for action in ("reopened", "ready_for_review"):
            with self.subTest(action=action):
                dec = CAR.evaluate_auto_review({"action": action, "pull_request": pr_a}, client, has_pat=True)
                self.assertFalse(dec.should_comment)
                self.assertEqual(dec.reason, "already_requested_for_head_sha")

        # 若评论早于 force-push 硬边界，即使在 checks run 的 60s 时差内也必须重新请审
        client.timeline[42] = [{"event": "head_ref_force_pushed", "created_at": "2026-12-08T01:00:10Z"}]
        dec_force = CAR.evaluate_auto_review({"action": "reopened", "pull_request": pr_a}, client, has_pat=True)
        self.assertTrue(dec_force.should_comment)

        # 推送新 SHA 后不得被旧提交的请审误跳过（含常规间隔、紧邻旧 run 与 synchronize）
        client.timeline[42] = []
        pr_b = _make_pr(42, head_sha="bbb2222", created_at="2026-12-08T01:00:00Z")
        client.prs[42] = pr_b
        client.workflow_runs = [
            _make_run(1001, "aaa1111", "2026-12-08T01:00:20Z"),
            _make_run(1002, "bbb2222", "2026-12-08T01:05:00Z"),
        ]
        dec_b = CAR.evaluate_auto_review({"action": "reopened", "pull_request": pr_b}, client, has_pat=True)
        self.assertTrue(dec_b.should_comment)

        # 新 SHA 紧接旧 SHA（<60s）时，不晚于旧 SHA run 的评论不得误覆盖新 SHA
        client.comments[42] = [dict(req_a, created_at="2026-12-08T01:00:20Z")]
        client.workflow_runs[1] = _make_run(1002, "bbb2222", "2026-12-08T01:00:50Z")
        dec_tight = CAR.evaluate_auto_review({"action": "ready_for_review", "pull_request": pr_b}, client, has_pat=True)
        self.assertTrue(dec_tight.should_comment)

        # synchronize 使用事件自带 updated_at 严格判定，不套用 checks 时差
        pr_b_sync = dict(pr_b, updated_at="2026-12-08T01:00:25Z")
        client.prs[42] = pr_b_sync
        dec_sync = CAR.evaluate_auto_review({"action": "synchronize", "pull_request": pr_b_sync}, client, has_pat=True)
        self.assertTrue(dec_sync.should_comment)

    def test_ready_for_review_after_old_comment_triggers_review(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111", draft=False)
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {
                        "user": {"login": "maintainer-a"},
                        "author_association": "OWNER",
                        "body": "@codex review",
                        "created_at": "2026-12-08T01:10:00Z",
                    }
                ]
            },
            timeline={
                42: [
                    {"event": "ready_for_review", "created_at": "2026-12-08T01:30:00Z"},
                ]
            },
            workflow_runs=[
                _make_run(1002, "aaa1111", "2026-12-08T01:31:00Z"),
                _make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
            ],
        )
        ev = _make_event(
            run_id=1002,
            head_sha="aaa1111",
            created_at="2026-12-08T01:31:00Z",
            pull_requests=[{"number": 42}],
        )
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)


class TestClientAndCli(SmallTest):
    """覆盖评论正文严格单行、发评前复核、分页同源校验、无 PAT 退出码 0、runs 分页与错误脱敏。"""

    def test_parse_next_link_enforces_same_origin(self) -> None:
        same = '<https://api.github.com/repos/org/repo/pulls?page=2>; rel="next", <https://api.github.com/repos/org/repo/pulls?page=5>; rel="last"'
        self.assertEqual(
            CAR.parse_next_link(same, "https://api.github.com"),
            "https://api.github.com/repos/org/repo/pulls?page=2",
        )
        cross = '<https://evil.example/repos/org/repo/pulls?page=2>; rel="next"'
        self.assertIsNone(CAR.parse_next_link(cross, "https://api.github.com"))

    def test_list_workflow_runs_paginates_url_encodes_and_stops_at_since(self) -> None:
        requested_urls: list[str] = []

        class _FakeResp:
            def __init__(self, body: dict, link: str | None = None) -> None:
                self._body = body
                self.headers = {"Link": link} if link else {}

            def read(self) -> bytes:
                return json.dumps(self._body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=0):
            requested_urls.append(req.full_url)
            if len(requested_urls) == 1:
                return _FakeResp(
                    {"workflow_runs": [_make_run(202, "bbb2222", "2026-12-08T01:20:00Z")]},
                    link='<https://api.github.com/repos/example-org/demo-repo/actions/workflows/500/runs?page=2>; rel="next"',
                )
            return _FakeResp(
                {"workflow_runs": [_make_run(201, "aaa1111", "2026-12-08T00:10:00Z")]},
                link='<https://api.github.com/repos/example-org/demo-repo/actions/workflows/500/runs?page=3>; rel="next"',
            )

        client = CAR.GitHubClient(repo="example-org/demo-repo", token="dummy-token-value")
        since = datetime(2026, 12, 8, 0, 50, 0, tzinfo=timezone.utc)
        with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
            runs = client.list_workflow_runs(workflow_id=500, head_branch="feat/demo/sub", since=since)

        self.assertEqual(len(runs), 2)
        self.assertEqual(len(requested_urls), 2)
        self.assertIn("branch=feat%2Fdemo%2Fsub", requested_urls[0])

    def test_get_paginated_follows_next_link_for_comments_dedup(self) -> None:
        """PR 评论跨页（>100 条）时经 Link rel=next 完整翻页并命中第 2 页去重评论。"""
        requested_urls: list[str] = []

        class _FakeResp:
            def __init__(self, body: list[dict], link: str | None = None) -> None:
                self._body = body
                self.headers = {"Link": link} if link else {}

            def read(self) -> bytes:
                return json.dumps(self._body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=0):
            requested_urls.append(req.full_url)
            if len(requested_urls) == 1:
                return _FakeResp(
                    [{"user": {"login": "dev"}, "author_association": "COLLABORATOR", "body": "normal", "created_at": "2026-12-08T01:01:00Z"}],
                    link='<https://api.github.com/repos/example-org/demo-repo/issues/42/comments?per_page=100&page=2>; rel="next"',
                )
            return _FakeResp(
                [{"user": {"login": "maintainer-a"}, "author_association": "OWNER", "body": "@codex review", "created_at": "2026-12-08T01:10:00Z"}],
            )

        client = CAR.GitHubClient(repo="example-org/demo-repo", token="dummy-token-value")
        with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
            comments = client.list_issue_comments(42)

        self.assertEqual(len(requested_urls), 2)
        self.assertEqual(len(comments), 2)
        should_skip, reason = CAR.check_dedup(
            head_sha="aaa1111",
            reviews=[],
            comments=comments,
            timeline=[],
            current_run=_make_run(1001, "aaa1111", "2026-12-08T01:00:00Z"),
            workflow_runs=[_make_run(1001, "aaa1111", "2026-12-08T01:00:00Z")],
            pr=_make_pr(42, head_sha="aaa1111"),
        )
        self.assertTrue(should_skip)
        self.assertEqual(reason, "already_requested_for_head_sha")

    def test_post_review_comment_sends_exact_single_line_body(self) -> None:
        captured: list[tuple[str, bytes, dict]] = []

        class _FakeResp:
            headers: dict[str, str] = {}

            def read(self) -> bytes:
                return json.dumps({"id": 999}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=0):
            captured.append((req.full_url, req.data, dict(req.header_items())))
            return _FakeResp()

        client = CAR.GitHubClient(repo="example-org/demo-repo", token="dummy-token-value")
        with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
            res = client.post_review_comment(42)

        self.assertEqual(res.get("id"), 999)
        self.assertEqual(len(captured), 1)
        url, raw_body, headers = captured[0]
        self.assertEqual(url, "https://api.github.com/repos/example-org/demo-repo/issues/42/comments")
        payload = json.loads(raw_body.decode("utf-8"))
        # 评论正文严格仅为单行 "@codex review"，无任何前后空白、换行或注释
        self.assertEqual(payload, {"body": "@codex review"})
        self.assertEqual(payload["body"], CAR.REVIEW_COMMENT_BODY)
        self.assertNotIn("\n", payload["body"])
        self.assertNotIn("<!--", payload["body"])
        self.assertEqual(headers.get("Authorization"), "Bearer dummy-token-value")

    def test_cmd_comment_rechecks_pr_before_post_and_skips_when_changed(self) -> None:
        """回归 P2-2（comment 发评前复核）：head 变化/转 Draft/关闭时必须跳过 POST 且退出码 0。"""
        cases = (
            ("head_changed", _make_pr(42, head_sha="bbb2222")),
            ("turned_draft", _make_pr(42, head_sha="aaa1111", draft=True)),
            ("closed", _make_pr(42, head_sha="aaa1111", state="closed")),
        )
        for label, current_pr in cases:
            with self.subTest(case=label):
                requests_seen: list[tuple[str, str, str]] = []

                class _FakeResp:
                    headers: dict[str, str] = {}

                    def read(self) -> bytes:
                        return json.dumps(current_pr).encode("utf-8")

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                def _fake_urlopen(req, timeout=0):
                    requests_seen.append((req.get_method(), req.full_url, dict(req.header_items()).get("Authorization", "")))
                    return _FakeResp()

                env = {
                    "GITHUB_TOKEN": "readonly-gh-token",
                    "CODEX_REVIEW_PAT": "write-pat-token",
                    "PR_NUMBER": "42",
                    "EXPECTED_HEAD_SHA": "aaa1111",
                    "GITHUB_REPOSITORY": "example-org/demo-repo",
                }
                buf = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True):
                    with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
                        with contextlib.redirect_stdout(buf):
                            rc = CAR.main(["comment"])
                self.assertEqual(rc, 0)
                # 只执行了一次只读 GET（使用 GITHUB_TOKEN），绝不发 POST
                self.assertEqual(len(requests_seen), 1)
                self.assertEqual(requests_seen[0][0], "GET")
                self.assertTrue(requests_seen[0][1].endswith("/repos/example-org/demo-repo/pulls/42"))
                self.assertEqual(requests_seen[0][2], "Bearer readonly-gh-token")

    def test_cmd_comment_rechecks_pr_then_posts_with_pat_when_unchanged(self) -> None:
        requests_seen: list[tuple[str, str, str, bytes | None]] = []
        pr_a = _make_pr(42, head_sha="aaa1111")

        class _FakeResp:
            def __init__(self, body: dict) -> None:
                self._body = body
                self.headers: dict[str, str] = {}

            def read(self) -> bytes:
                return json.dumps(self._body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=0):
            requests_seen.append(
                (req.get_method(), req.full_url, dict(req.header_items()).get("Authorization", ""), req.data)
            )
            if req.get_method() == "GET":
                return _FakeResp(pr_a)
            return _FakeResp({"id": 777})

        env = {
            "GITHUB_TOKEN": "readonly-gh-token",
            "CODEX_REVIEW_PAT": "write-pat-token",
            "PR_NUMBER": "42",
            "EXPECTED_HEAD_SHA": "aaa1111",
            "GITHUB_REPOSITORY": "example-org/demo-repo",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
                with contextlib.redirect_stdout(buf):
                    rc = CAR.main(["comment"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(requests_seen), 2)
        self.assertEqual(requests_seen[0][:3], ("GET", "https://api.github.com/repos/example-org/demo-repo/pulls/42", "Bearer readonly-gh-token"))
        self.assertEqual(requests_seen[1][:3], ("POST", "https://api.github.com/repos/example-org/demo-repo/issues/42/comments", "Bearer write-pat-token"))
        self.assertEqual(json.loads(requests_seen[1][3].decode("utf-8")), {"body": "@codex review"})

    def test_cmd_comment_missing_expected_head_sha_aborts(self) -> None:
        err_buf = io.StringIO()
        env = {
            "CODEX_REVIEW_PAT": "write-pat-token",
            "PR_NUMBER": "42",
            "GITHUB_REPOSITORY": "example-org/demo-repo",
        }
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(err_buf):
            rc = CAR.main(["comment"])
        self.assertEqual(rc, 1)

    def test_cmd_decide_without_pat_exits_zero_and_writes_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "github_output.txt"
            env = {"HAS_REVIEW_PAT": "false", "GITHUB_OUTPUT": str(out_file)}
            buf = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(buf):
                rc = CAR.main(["decide"])
            self.assertEqual(rc, 0)
            content = out_file.read_text(encoding="utf-8")
            self.assertIn("should_comment=false\n", content)
            self.assertIn("head_sha=\n", content)
            self.assertIn("reason=no_pat\n", content)

    def test_cmd_comment_without_pat_exits_zero(self) -> None:
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"CODEX_REVIEW_PAT": "", "PR_NUMBER": "42", "GITHUB_REPOSITORY": "a/b"}, clear=True):
            with contextlib.redirect_stdout(buf):
                rc = CAR.main(["comment"])
        self.assertEqual(rc, 0)

    def test_cmd_comment_http_error_does_not_leak_token(self) -> None:
        secret = "synthetic-pat-never-print-12345"
        pr_a = _make_pr(42, head_sha="aaa1111")
        http_err = urlerror.HTTPError(
            url="https://api.github.com/repos/example-org/demo-repo/issues/42/comments",
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=None,
        )

        class _FakeGetResp:
            headers: dict[str, str] = {}

            def read(self) -> bytes:
                return json.dumps(pr_a).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=0):
            if req.get_method() == "GET":
                return _FakeGetResp()
            raise http_err

        err_buf = io.StringIO()
        env = {
            "GITHUB_TOKEN": "readonly-gh-token",
            "CODEX_REVIEW_PAT": secret,
            "PR_NUMBER": "42",
            "EXPECTED_HEAD_SHA": "aaa1111",
            "GITHUB_REPOSITORY": "example-org/demo-repo",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=_fake_urlopen):
                with contextlib.redirect_stderr(err_buf):
                    rc = CAR.main(["comment"])
        self.assertEqual(rc, 1)
        stderr_text = err_buf.getvalue()
        self.assertIn("403", stderr_text)
        self.assertIn("CODEX_REVIEW_PAT", stderr_text)
        self.assertNotIn(secret, stderr_text)


class TestWorkflowAndDocsContract(SmallTest):
    """校验 workflow YAML 安全结构、AGENTS.md 字节上限与四份文档口径一致。"""

    @staticmethod
    def _find_unfolded_if_newlines(text: str) -> list[tuple[int, str]]:
        """零依赖检查 workflow YAML 中 if: 块标量是否存在未折叠的字面换行。"""
        lines = text.splitlines()
        problems: list[tuple[int, str]] = []
        idx = 0
        while idx < len(lines):
            match = re.match(r"^( *)if:\s*([>|][-+]?)\s*$", lines[idx])
            if not match:
                idx += 1
                continue
            key_indent = len(match.group(1))
            indicator = match.group(2)
            block_lines: list[tuple[int, int, str]] = []
            j = idx + 1
            while j < len(lines):
                raw = lines[j]
                if not raw.strip():
                    block_lines.append((j + 1, -1, ""))
                    j += 1
                    continue
                indent = len(raw) - len(raw.lstrip(" "))
                if indent <= key_indent:
                    break
                block_lines.append((j + 1, indent, raw))
                j += 1
            while block_lines and block_lines[-1][1] == -1:
                block_lines.pop()
            content = [(ln, ind) for ln, ind, _ in block_lines if ind >= 0]
            if content:
                base_indent = content[0][1]
                if indicator.startswith("|") and len(content) > 1:
                    problems.append((idx + 1, "if: 使用 literal 块标量 | 且含多行"))
                elif indicator.startswith(">"):
                    if any(ind == -1 for _, ind, _ in block_lines):
                        problems.append((idx + 1, "if: 折叠标量内含空行导致保留换行"))
                    for ln, ind in content[1:]:
                        if ind > base_indent:
                            problems.append((ln, f"if: 缩进 {ind} 大于首行 {base_indent} 导致 YAML 保留换行"))
            idx = j
        return problems

    def test_all_workflow_if_expressions_have_no_unfolded_newlines(self) -> None:
        wf_dir = REPO / ".github" / "workflows"
        files = sorted(wf_dir.glob("*.yml"))
        self.assertTrue(files, "未找到任何 workflow YAML 文件")
        for path in files:
            with self.subTest(workflow=path.name):
                text = path.read_text(encoding="utf-8")
                problems = self._find_unfolded_if_newlines(text)
                self.assertEqual(problems, [], f"{path.name} 存在含换行的 if: 表达式: {problems}")
        # 自检解析器能抓出 Issue #1700 的 7 空格错位折叠标量回归
        bad_sample = "  auto-review:\n    if: >-\n      a == 1 &&\n      (b == 2 ||\n       c == 3)\n"
        self.assertTrue(self._find_unfolded_if_newlines(bad_sample))

    def test_workflow_yaml_structure_and_security_guards(self) -> None:
        self.assertTrue(WORKFLOW_FILE.is_file(), "缺少 .github/workflows/codex-auto-review.yml")
        text = WORKFLOW_FILE.read_text(encoding="utf-8")

        # 若本机装有 PyYAML，一并做完整语法解析校验
        try:
            import yaml  # type: ignore
        except ImportError:
            yaml = None
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            # YAML 1.1 中 `on:` 会被解析为 True
            on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
            self.assertIsInstance(on_block, dict)
            self.assertEqual(on_block, {"pull_request": {"types": ["opened", "synchronize", "reopened", "ready_for_review"]}})
            perms = parsed["permissions"]
            self.assertEqual(
                perms,
                {"actions": "read", "contents": "read", "issues": "read", "pull-requests": "read"},
            )
            self.assertFalse(parsed["concurrency"]["cancel-in-progress"])
            self.assertIn("github.event.pull_request.head.sha", parsed["concurrency"]["group"])

        # 核心文本结构与安全红线断言（零依赖，任何环境均执行）
        self.assertIn("pull_request:", text)
        self.assertNotIn("pull_request_target", text)
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", text)
        self.assertIn("github.event.pull_request.draft == false", text)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", text)
        for role in CAR.ALLOWED_ASSOCIATIONS:
            self.assertIn(f"github.event.pull_request.author_association == '{role}'", text)
        self.assertIn("actions: read", text)
        self.assertIn("contents: read", text)
        self.assertIn("issues: read", text)
        self.assertIn("pull-requests: read", text)
        self.assertNotRegex(text, r"(?m)^\s*(contents|issues|pull-requests|actions|statuses):\s*write\b")
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("codex-auto-review-${{ github.event.pull_request.number }}-${{ github.event.pull_request.head.sha }}", text)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", text)
        self.assertIn("persist-credentials: false", text)
        # 严禁 checkout PR head
        self.assertNotIn("ref: ${{ github.event.pull_request.head.sha }}", text)
        self.assertEqual(text.count("actions/checkout@"), 1)
        self.assertIn("sparse-checkout: |\n            tools/codex_auto_review.py\n          sparse-checkout-cone-mode: false", text)
        # 严禁在 if: 中直接引用 secrets.（GitHub Actions 语法报错）
        self.assertIsNone(re.search(r"(?m)^\s*if:.*secrets\.", text))
        # 读写分离：decide 步骤不注入 CODEX_REVIEW_PAT 原文，comment 步骤必传 EXPECTED_HEAD_SHA 与 GITHUB_TOKEN
        decide_idx = text.index("tools/codex_auto_review.py decide")
        comment_idx = text.index("tools/codex_auto_review.py comment")
        self.assertLess(decide_idx, comment_idx)
        decide_section = text[:decide_idx]
        self.assertNotRegex(decide_section, r"(?m)^\s*CODEX_REVIEW_PAT:")
        comment_section = text[decide_idx:]
        self.assertIn("CODEX_REVIEW_PAT: ${{ secrets.CODEX_REVIEW_PAT }}", comment_section)
        self.assertIn("EXPECTED_HEAD_SHA: ${{ steps.decide.outputs.head_sha }}", comment_section)
        self.assertIn("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", comment_section)

    def test_agents_md_under_20kb_limit(self) -> None:
        size = AGENTS_FILE.stat().st_size
        self.assertLessEqual(size, 16000, f"AGENTS.md 字节数 {size} 超过 16000 字节上限")

    def test_workflow_doc_budgets(self) -> None:
        budgets = {
            "AGENTS.md": 16000,
            "docs/concepts.md": 56000,
            "docs/dev-workflow.md": 14000,
            "CONTRIBUTING.md": 8000,
            ".github/pull_request_template.md": 3500,
        }
        for rel, limit in budgets.items():
            size = (REPO / rel).stat().st_size
            with self.subTest(doc=rel):
                self.assertLessEqual(size, limit, f"{rel} 字节数 {size} 超过预算 {limit}")
        for folder, limit in (("docs/workflow", 20000), ("docs/concepts", 80000)):
            pages = sorted((REPO / folder).glob("*.md"))
            self.assertTrue(pages, f"{folder} 下应至少有一个子页")
            for p in pages:
                with self.subTest(subdoc=str(p.relative_to(REPO))):
                    self.assertLessEqual(p.stat().st_size, limit, f"{p.name} 超过单子页上限 {limit}")

    def test_workflow_docs_no_date_or_issue_archaeology(self) -> None:
        targets = [
            REPO / "AGENTS.md",
            REPO / "docs" / "dev-workflow.md",
            REPO / "CONTRIBUTING.md",
            REPO / ".github" / "pull_request_template.md",
            *sorted((REPO / "docs" / "workflow").glob("*.md")),
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            rel = str(path.relative_to(REPO))
            with self.subTest(doc=rel):
                dates = re.findall(r"202\d-\d\d-\d\d", text)
                self.assertEqual(dates, [], f"{rel} 含历史日期戳：{dates}")
                issues = re.findall(r"#\d+", text)
                self.assertEqual(issues, [], f"{rel} 含历史单号补丁引用：{issues}")

    @staticmethod
    def _md_anchors(text: str) -> set[str]:
        anchors = set(re.findall(r'<a\s+id="([^"]+)"', text))
        for raw in re.findall(r"(?m)^#{1,6}\s+(.+?)\s*$", text):
            cleaned = re.sub(r"`([^`]*)`", r"\1", raw)
            cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
            slug = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", cleaned.lower())
            slug = re.sub(r"\s+", "-", slug.strip())
            if slug:
                anchors.add(slug)
        return anchors

    def test_workflow_doc_relative_links_and_anchors(self) -> None:
        targets = [
            REPO / "AGENTS.md",
            REPO / "docs" / "dev-workflow.md",
            REPO / "CONTRIBUTING.md",
            REPO / "docs" / "concepts.md",
            *sorted((REPO / "docs" / "workflow").glob("*.md")),
            *sorted((REPO / "docs" / "concepts").glob("*.md")),
        ]
        cache: dict[Path, set[str]] = {}
        broken: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(REPO)
            for link in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
                if link.startswith(("http://", "https://", "mailto:")):
                    continue
                file_part, _, frag = link.partition("#")
                if ".md" not in file_part and file_part:
                    continue
                dest = (path.parent / file_part).resolve() if file_part else path.resolve()
                if not dest.is_file():
                    broken.append(f"{rel} -> 缺失文件 {link}")
                    continue
                if frag:
                    if dest not in cache:
                        cache[dest] = self._md_anchors(dest.read_text(encoding="utf-8"))
                    if frag not in cache[dest]:
                        broken.append(f"{rel} -> 缺失锚点 {link}")
        self.assertEqual(broken, [], "工作流或唯一实现文档存在断链：\n" + "\n".join(broken))

    def test_workflow_docs_synchronized(self) -> None:
        docs = (
            REPO / "AGENTS.md",
            REPO / "CONTRIBUTING.md",
            REPO / "docs" / "dev-workflow.md",
            REPO / "docs" / "workflow.html",
        )
        for path in docs:
            content = path.read_text(encoding="utf-8")
            self.assertIn("codex-auto-review.yml", content, f"{path.name} 未同步自动请审工作流说明")
            self.assertNotIn("不会自动审", content, f"{path.name} 仍残留旧说法“不会自动审”")
        dev_wf = (REPO / "docs" / "dev-workflow.md").read_text(encoding="utf-8")
        self.assertIn("CODEX_REVIEW_PAT", dev_wf)
        self.assertIn("Pull requests: Read and write", dev_wf)
        self.assertIn("90", dev_wf)
        self.assertIn("Automatic reviews", dev_wf)
        self.assertIn("--admin", dev_wf)
        agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("--admin", agents)
        self.assertIn("不再常规手发", agents)
        wf_html = (REPO / "docs" / "workflow.html").read_text(encoding="utf-8")
        self.assertNotIn("开 PR 的人", wf_html)
        self.assertNotIn("兜底：审查者", wf_html)
        self.assertIn("--admin", wf_html)


if __name__ == "__main__":
    unittest.main()
