"""T119/D-008 (OQ-03): opt-in per-graph git worktree isolation.

Only read-only Git queries (rev-parse, status), one additive `git worktree add
--detach`, and — when the caller explicitly asks to clean up its own failed
operation — `git worktree remove` of that exact path are performed.  Nothing is
reset, cleaned, stashed or checked out; the caller's working tree is never
modified and uncommitted changes are never copied or hidden.

The worktree directory always lives OUTSIDE the main working tree and outside
the `.git`/git common directory (sibling `.one-worktrees/<repo>/<graph>`).
A dirty start tree aborts creation; a failing `git status` aborts creation
too, because "no evidence" must never be read as "clean".
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import shutil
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


def _git_ok(cwd: str, *args: str, what: str) -> str:
    try:
        result = _git(cwd, *args)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git is unavailable for worktree isolation ({what}): {exc}") from exc
    output = result.stdout.strip()
    if result.returncode != 0 or not output:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorktreeError(
            f"worktree isolation requires a usable git repository ({what}): "
            + (detail[0] if detail else f"git {' '.join(args)} failed")
        )
    return output


def resolve_base_commit(cwd: str) -> str:
    """Return HEAD for *cwd*, or raise WorktreeError for a non-repository."""
    return _git_ok(cwd, "rev-parse", "HEAD", what="rev-parse HEAD")


def repo_layout(cwd: str) -> dict[str, Path]:
    """Return resolved git roots for *cwd* (worktree, git dir, common dir, main)."""
    root = Path(cwd).resolve()
    worktree_root = Path(_git_ok(str(root), "rev-parse", "--show-toplevel", what="show-toplevel")).resolve()
    git_dir = Path(_git_ok(str(root), "rev-parse", "--absolute-git-dir", what="absolute-git-dir")).resolve()
    common_dir = Path(
        _git_ok(str(root), "rev-parse", "--path-format=absolute", "--git-common-dir",
                what="git-common-dir")
    ).resolve()
    # For a standard repository common_dir is <main>/.git; for a linked worktree
    # it is still the main repository's .git.  The main working tree is its
    # parent in the normal case; for a bare repository there is no main tree and
    # common_dir itself is the protected root.
    main_root = common_dir.parent if common_dir.name == ".git" else common_dir
    return {
        "worktree_root": worktree_root,
        "git_dir": git_dir,
        "common_dir": common_dir,
        "main_root": main_root.resolve(),
    }


def dirty_entries(cwd: str) -> tuple[str, ...]:
    """Return bounded porcelain entries; a failing git status is an error.

    Never returns an empty tuple as a silent fallback for a failed command:
    missing evidence must not be interpreted as a clean working tree.
    """
    try:
        result = _git(cwd, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git status failed for worktree isolation: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorktreeError(
            "git status failed for worktree isolation: "
            + (detail[0] if detail else f"exit {result.returncode}")
        )
    entries = [line.rstrip() for line in result.stdout.splitlines() if line.strip()]
    if len(entries) > MAX_DIRTY_ENTRIES:
        entries = entries[:MAX_DIRTY_ENTRIES] + [f"… +{len(entries) - MAX_DIRTY_ENTRIES} more"]
    return tuple(entries)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _safe_component(value: str, fallback: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in value)
    cleaned = cleaned.strip(".") or fallback
    return cleaned[:120]


def default_worktree_path(cwd: str, graph_id: str) -> str:
    """Deterministic path OUTSIDE the main tree and outside .git/common dir.

    Layout: ``<parent of main repo>/<repo-name>.one-worktrees/<graph-id>``.
    Raises ``WorktreeError`` when git roots cannot be resolved or the computed
    path would fall inside any protected git directory/tree.
    """
    layout = repo_layout(cwd)
    main_root = layout["main_root"]
    root_component = _safe_component(main_root.name, "repo")
    base = main_root.parent / f"{root_component}.one-worktrees"
    graph_component = _safe_component(graph_id, "graph")
    target = (base / graph_component).resolve()
    protected = [layout["main_root"], layout["worktree_root"], layout["git_dir"], layout["common_dir"]]
    for root in protected:
        if target == root or _inside(target, root):
            raise WorktreeError(
                f"worktree path {target} must be outside the repository working tree and git directory"
            )
    return str(target)


def create_graph_worktree(
    cwd: str, graph_id: str, *, base_commit: str | None = None,
) -> dict[str, Any]:
    """Create a detached clean worktree for *graph_id* or fail safely.

    A dirty working tree or a failed ``git status`` aborts creation; no stash,
    reset, clean or copy of uncommitted changes is performed.  Returns
    ``{"baseCommit", "worktreePath", "worktreeId", "startDirty",
    "startDirtyCount"}``; ``startDirty`` is always empty on success because a
    dirty start tree is refused.
    """
    commit = base_commit or resolve_base_commit(cwd)
    dirty = dirty_entries(cwd)
    if dirty:
        sample = "; ".join(dirty[:5])
        raise WorktreeError(
            "working tree is dirty; worktree isolation requires a clean start state "
            f"(commit or discard changes first; nothing was modified): {sample}"
        )
    path = default_worktree_path(cwd, graph_id)
    target = Path(path)
    if target.exists():
        if target.is_dir() and not any(target.iterdir()):
            # Empty leftover directory is safe to reuse only after verification
            # that it is not registered as another graph's worktree.
            listed = _git_ok(cwd, "worktree", "list", "--porcelain", what="worktree list")
            if f"worktree {target}" in listed:
                raise WorktreeError(f"worktree path is already registered: {path}")
        else:
            raise WorktreeError(f"worktree path already exists and is not empty: {path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    layout = repo_layout(cwd)
    for root in (layout["main_root"], layout["worktree_root"], layout["git_dir"], layout["common_dir"]):
        if target == root or _inside(target, root):
            raise WorktreeError(
                f"worktree path {target} must be outside the repository working tree and git directory"
            )
    try:
        result = _git(cwd, "worktree", "add", "--detach", path, commit)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git worktree add failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorktreeError(
            "git worktree add failed: " + (detail[0] if detail else f"exit {result.returncode}")
        )
    return {
        "baseCommit": commit,
        "worktreePath": path,
        "worktreeId": f"wt-{graph_id}",
        "startDirty": (),
        "startDirtyCount": 0,
    }


def remove_graph_worktree(cwd: str, worktree_path: str) -> bool:
    """Safely remove ONLY the worktree directory created by this operation.

    Refuses to touch the main working tree or a git directory.  Uses
    ``git worktree remove`` first and falls back to removing that exact
    directory plus prune.  Returns True when the path no longer exists.
    """
    target = Path(worktree_path).resolve()
    layout = repo_layout(cwd)
    for root in (layout["main_root"], layout["worktree_root"], layout["git_dir"], layout["common_dir"]):
        if target == root or _inside(target, root):
            raise WorktreeError(
                f"refusing to remove protected path {target} while cleaning up a graph worktree"
            )
    if not target.exists():
        return True
    try:
        result = _git(cwd, "worktree", "remove", str(target))
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        pass
    else:
        # Exact directory only; never a parent, never the main tree.
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=False)
        try:
            _git(cwd, "worktree", "prune")
        except (OSError, subprocess.SubprocessError):
            pass
    return not target.exists()
