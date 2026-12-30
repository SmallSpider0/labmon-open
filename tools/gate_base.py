"""静态门禁共用本地 Git 基准。只读工作树与已有对象，不拉取远端。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE).decode("utf-8")


def resolve_base(root: Path, ref: str | None = None) -> str | None:
    """显式基准优先。分支取共同祖先，避免把主线后续提交算作本次删除。"""
    ref = ref or os.getenv("LABMON_COMPLEXITY_BASE")
    branch = os.getenv("GITHUB_BASE_REF") or "main"
    for name in ([ref] if ref else [f"origin/{branch}", branch]):
        try:
            sha = _git(root, "rev-parse", "--verify", "--end-of-options", name + "^{commit}").strip()
            return _git(root, "merge-base", sha, "HEAD").strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            continue
    return None


def base_text(root: Path, base: str, rel: str) -> str:
    return _git(root, "show", f"{base}:{rel}")


def changed_sources(root: Path, base: str) -> dict[str, str | None]:
    """包括未暂存和新文件。重命名拆成删除与新增，保留迁移前的函数供匹配。"""
    paths = "labmon/**/*.py"
    diff = _git(root, "diff", "--no-renames", "--name-status", "-z", base, "--", ":(glob)" + paths)
    items = iter(diff.rstrip("\0").split("\0"))
    previous = {rel: None if status == "A" else base_text(root, base, rel)
                for status, rel in zip(items, items)}
    for rel in _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ":(glob)" + paths).split("\0"):
        if rel:
            previous.setdefault(rel, None)
    return previous
