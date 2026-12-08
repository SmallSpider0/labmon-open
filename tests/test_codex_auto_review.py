"""协作者 PR 自动触发 Codex 主审工作流与核心判定逻辑离线单测（Issue #885）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
from urllib import error as urlerror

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
        commits: dict[str, dict] | None = None,
    ) -> None:
        self.prs = prs or {}
        self.open_prs = open_prs if open_prs is not None else list(self.prs.values())
        self.reviews = reviews or {}
        self.comments = comments or {}
        self.timeline = timeline or {}
        self.commits = commits or {}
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
        return list(self.comments.get(pr_number, []))

    def list_issue_timeline(self, pr_number: int) -> list[dict]:
        self.calls.append(("list_issue_timeline", pr_number))
        return list(self.timeline.get(pr_number, []))

    def get_commit(self, sha: str) -> dict | None:
        self.calls.append(("get_commit", sha))
        return self.commits.get(sha)


def _make_event(
    *,
    event: str = "pull_request",
    conclusion: str = "success",
    head_sha: str = "aaa1111",
    head_branch: str = "feat/demo",
    head_repo: str = "example-org/demo-repo",
    pull_requests: list[dict] | None = None,
) -> dict:
    return {
        "workflow_run": {
            "event": event,
            "conclusion": conclusion,
            "head_sha": head_sha,
            "head_branch": head_branch,
            "head_repository": {"full_name": head_repo} if head_repo else None,
            "pull_requests": pull_requests if pull_requests is not None else [],
        }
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
) -> dict:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "author_association": author_association,
        "head": {
            "sha": head_sha,
            "ref": head_ref,
            "repo": {"full_name": head_repo} if head_repo else None,
        },
    }


class TestAutoReviewLogic(unittest.TestCase):
    """覆盖过滤、同仓/fork PR 匹配、权限边界、去重与复审触发。"""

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

    def test_dedup_rule3_existing_single_line_request_after_code_change_skips(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {"user": {"login": "maintainer-a"}, "body": "  @codex review\n", "created_at": "2026-12-08T01:10:00Z"},
                ]
            },
            timeline={
                42: [
                    {"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T01:00:00Z"}},
                ]
            },
            commits={"aaa1111": {"commit": {"committer": {"date": "2026-12-08T01:00:00Z"}}}},
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertFalse(dec.should_comment)
        self.assertEqual(dec.reason, "already_requested_after_code_change")

    def test_non_single_line_mention_does_not_count_as_dedup(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [
                    {"user": {"login": "maintainer-a"}, "body": "please @codex review later", "created_at": "2026-12-08T01:10:00Z"},
                ]
            },
            timeline={
                42: [{"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T01:00:00Z"}}]
            },
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_new_commit_triggers_rereview(self) -> None:
        pr = _make_pr(42, head_sha="bbb2222")
        client = FakeGitHubClient(
            prs={42: pr},
            reviews={
                42: [{"user": {"login": "chatgpt-codex-connector[bot]"}, "commit_id": "aaa1111", "state": "COMMENTED"}]
            },
            comments={
                42: [
                    {"user": {"login": "maintainer-a"}, "body": "@codex review", "created_at": "2026-12-08T01:10:00Z"},
                    {
                        "user": {"login": "chatgpt-codex-connector[bot]"},
                        "body": '<!-- codex-review-state:v1 {"code_review":{"commit_sha":"aaa1111"}} -->',
                        "created_at": "2026-12-08T01:12:00Z",
                    },
                ]
            },
            timeline={
                42: [
                    {"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T01:00:00Z"}},
                    {"event": "committed", "sha": "bbb2222", "committer": {"date": "2026-12-08T01:20:00Z"}},
                ]
            },
            commits={"bbb2222": {"commit": {"committer": {"date": "2026-12-08T01:20:00Z"}}}},
        )
        ev = _make_event(head_sha="bbb2222", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)
        self.assertEqual(dec.pr_number, 42)

    def test_force_push_with_older_commit_date_triggers_rereview(self) -> None:
        pr = _make_pr(42, head_sha="ccc3333")
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [{"user": {"login": "maintainer-a"}, "body": "@codex review", "created_at": "2026-12-08T01:10:00Z"}]
            },
            timeline={
                42: [
                    # rebase 保留旧提交时间早于旧评论，但 force-push 服务端时间晚于旧评论
                    {"event": "committed", "sha": "ccc3333", "committer": {"date": "2026-12-08T00:50:00Z"}},
                    {"event": "head_ref_force_pushed", "created_at": "2026-12-08T01:25:00Z"},
                ]
            },
            commits={"ccc3333": {"commit": {"committer": {"date": "2026-12-08T00:50:00Z"}}}},
        )
        ev = _make_event(head_sha="ccc3333", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)

    def test_ready_for_review_after_old_comment_triggers_review(self) -> None:
        pr = _make_pr(42, head_sha="aaa1111", draft=False)
        client = FakeGitHubClient(
            prs={42: pr},
            comments={
                42: [{"user": {"login": "maintainer-a"}, "body": "@codex review", "created_at": "2026-12-08T01:10:00Z"}]
            },
            timeline={
                42: [
                    {"event": "committed", "sha": "aaa1111", "committer": {"date": "2026-12-08T01:00:00Z"}},
                    {"event": "ready_for_review", "created_at": "2026-12-08T01:30:00Z"},
                ]
            },
        )
        ev = _make_event(head_sha="aaa1111", pull_requests=[{"number": 42}])
        dec = CAR.evaluate_auto_review(ev, client, has_pat=True)
        self.assertTrue(dec.should_comment)


class TestClientAndCli(unittest.TestCase):
    """覆盖评论正文严格单行、分页同源校验、无 PAT 退出码 0 与错误脱敏。"""

    def test_parse_next_link_enforces_same_origin(self) -> None:
        same = '<https://api.github.com/repos/org/repo/pulls?page=2>; rel="next", <https://api.github.com/repos/org/repo/pulls?page=5>; rel="last"'
        self.assertEqual(
            CAR.parse_next_link(same, "https://api.github.com"),
            "https://api.github.com/repos/org/repo/pulls?page=2",
        )
        cross = '<https://evil.example/repos/org/repo/pulls?page=2>; rel="next"'
        self.assertIsNone(CAR.parse_next_link(cross, "https://api.github.com"))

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
            self.assertIn("reason=no_pat\n", content)

    def test_cmd_comment_without_pat_exits_zero(self) -> None:
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"CODEX_REVIEW_PAT": "", "PR_NUMBER": "42", "GITHUB_REPOSITORY": "a/b"}, clear=True):
            with contextlib.redirect_stdout(buf):
                rc = CAR.main(["comment"])
        self.assertEqual(rc, 0)

    def test_cmd_comment_http_error_does_not_leak_token(self) -> None:
        secret = "synthetic-pat-never-print-12345"
        http_err = urlerror.HTTPError(
            url="https://api.github.com/repos/example-org/demo-repo/issues/42/comments",
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=None,
        )
        err_buf = io.StringIO()
        env = {
            "CODEX_REVIEW_PAT": secret,
            "PR_NUMBER": "42",
            "GITHUB_REPOSITORY": "example-org/demo-repo",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("tools.codex_auto_review.urlrequest.urlopen", side_effect=http_err):
                with contextlib.redirect_stderr(err_buf):
                    rc = CAR.main(["comment"])
        self.assertEqual(rc, 1)
        stderr_text = err_buf.getvalue()
        self.assertIn("403", stderr_text)
        self.assertIn("CODEX_REVIEW_PAT", stderr_text)
        self.assertNotIn(secret, stderr_text)


class TestWorkflowAndDocsContract(unittest.TestCase):
    """校验 workflow YAML 安全结构、AGENTS.md 字节上限与四份文档口径一致。"""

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
            wr = on_block["workflow_run"]
            self.assertEqual(wr["workflows"], ["checks"])
            self.assertEqual(wr["types"], ["completed"])
            perms = parsed["permissions"]
            self.assertEqual(perms, {"contents": "read", "issues": "read", "pull-requests": "read"})
            self.assertFalse(parsed["concurrency"]["cancel-in-progress"])
            self.assertIn("github.event.workflow_run.head_sha", parsed["concurrency"]["group"])

        # 核心文本结构与安全红线断言（零依赖，任何环境均执行）
        self.assertIn('workflows: ["checks"]', text)
        self.assertIn("types: [completed]", text)
        self.assertIn("contents: read", text)
        self.assertIn("issues: read", text)
        self.assertIn("pull-requests: read", text)
        self.assertNotRegex(text, r"(?m)^\s*(contents|issues|pull-requests|actions|statuses):\s*write\b")
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("codex-auto-review-${{ github.event.workflow_run.head_sha }}", text)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", text)
        self.assertIn("persist-credentials: false", text)
        # 严禁 checkout PR head
        self.assertNotIn("ref: ${{ github.event.workflow_run.head_sha }}", text)
        self.assertNotIn("ref: ${{ github.event.workflow_run.head_branch }}", text)
        # 严禁在 if: 中直接引用 secrets.（GitHub Actions 语法报错）
        self.assertIsNone(re.search(r"(?m)^\s*if:.*secrets\.", text))
        # 读写分离：decide 步骤不注入 CODEX_REVIEW_PAT 原文
        decide_idx = text.index("tools/codex_auto_review.py decide")
        comment_idx = text.index("tools/codex_auto_review.py comment")
        self.assertLess(decide_idx, comment_idx)
        decide_section = text[:decide_idx]
        self.assertNotRegex(decide_section, r"(?m)^\s*CODEX_REVIEW_PAT:")
        comment_section = text[decide_idx:]
        self.assertIn("CODEX_REVIEW_PAT: ${{ secrets.CODEX_REVIEW_PAT }}", comment_section)

    def test_agents_md_under_20kb_limit(self) -> None:
        size = AGENTS_FILE.stat().st_size
        self.assertLessEqual(size, 20480, f"AGENTS.md 字节数 {size} 超过 20480 字节（20 KB）上限")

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


if __name__ == "__main__":
    unittest.main()
