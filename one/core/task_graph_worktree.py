"""T119/D-008 (OQ-03): opt-in per-graph git worktree isolation.

Only read-only Git queries (rev-parse, status) and one additive `git worktree
add --detach` are performed.  Nothing is reset, cleaned, checked out or
deleted; the caller's main working tree is never modified.  Dirty start state
is *reported* (never silently ignored) and recorded on the graph.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

MAX_DIRTY_ENTRIES = 32
_GIT_TIMEOUT_SEC = 20


class WorktreeError(ValueError):
    """The requested worktree isolation cannot be established safely."""


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, timeout=_GIT_TIMEOUT_SEC, check=False,
    )


def resolve_base_commit(cwd: str) -> str:
    """Return HEAD for *cwd*, or raise WorktreeError for a non-repository."""
    try:
        result = _git(cwd, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git is unavailable for worktree isolation: {exc}") from exc
    commit = result.stdout.strip()
    if result.returncode != 0 or not commit:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorktreeError(
            "worktree isolation requires a git repository with a commit: "
            + (detail[0] if detail else "git rev-parse HEAD failed")
        )
    return commit


def dirty_entries(cwd: str) -> tuple[str, ...]:
    """Return bounded porcelain entries of the start directory (report only)."""
    try:
        result = _git(cwd, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        return ()
    if result.returncode != 0:
        return ()
    entries = [line.rstrip() for line in result.stdout.splitlines() if line.strip()]
    if len(entries) > MAX_DIRTY_ENTRIES:
        entries = entries[:MAX_DIRTY_ENTRIES] + [f"… +{len(entries) - MAX_DIRTY_ENTRIES} more"]
    return tuple(entries)


def default_worktree_path(cwd: str, graph_id: str) -> str:
    """Deterministic, outside-the-working-tree path for a graph worktree."""
    root = Path(cwd).resolve()
    try:
        common = _git(str(root), "rev-parse", "--git-common-dir")
        if common.returncode == 0 and common.stdout.strip():
            base = (root / common.stdout.strip()).resolve()
        else:
            base = root
    except (OSError, subprocess.SubprocessError):
        base = root
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in graph_id)
    return str(base / "one-worktrees" / safe_id)


def create_graph_worktree(
    cwd: str, graph_id: str, *, base_commit: str | None = None,
) -> dict[str, Any]:
    """Create a detached worktree for *graph_id* and report start state.

    Returns ``{"baseCommit", "worktreePath", "worktreeId", "startDirty",
    "startDirtyCount"}``.  Raises ``WorktreeError`` when the repository or
    commit is unavailable or the path already looks like another graph's.
    """
    commit = base_commit or resolve_base_commit(cwd)
    path = default_worktree_path(cwd, graph_id)
    target = Path(path)
    if target.exists() and any(target.iterdir()):
        raise WorktreeError(f"worktree path already exists and is not empty: {path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = _git(cwd, "worktree", "add", "--detach", path, commit)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git worktree add failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorktreeError(
            "git worktree add failed: " + (detail[0] if detail else f"exit {result.returncode}")
        )
    dirty = dirty_entries(cwd)
    return {
        "baseCommit": commit,
        "worktreePath": path,
        "worktreeId": f"wt-{graph_id}",
        "startDirty": dirty,
        "startDirtyCount": len(dirty),
    }
