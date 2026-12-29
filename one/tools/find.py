"""Bounded file search for the `find` tool (Issue #107).

The filters that make `find` worth using over `bash find` — entry type, depth,
exclusions and a result cap — are implemented on top of the shared bounded
traversal, so a search of a large tree returns a bounded answer with an explicit
truncation reason instead of an unbounded dump.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path

from .common import resolve_to_cwd
from .fs_scan import (
    DEFAULT_MAX_DEPTH,
    MAX_DEPTH_LIMIT,
    ScanLimits,
    ScanState,
    ToolParamError,
    bounded_result,
    collect_listing,
    compile_globs,
    validated_choice,
    validated_max_depth,
    validated_max_results,
)

TYPE_CHOICES: tuple[str, ...] = ("file", "dir", "any")


def validated_pattern(value: object) -> str:
    """Normalize the search glob so it is always relative to `path`.

    An empty pattern means "everything", which is what the default `*` already
    does.  A leading `/` cannot be a workspace-relative search and would silently
    match nothing, so it is rejected with an actionable message.
    """
    if not isinstance(value, str):
        raise ToolParamError("pattern must be a string glob")
    pattern = value.strip()
    if not pattern:
        return "*"
    if pattern.startswith("/"):
        raise ToolParamError("pattern must be relative to path; drop the leading '/'")
    return pattern.rstrip("/")


def validated_exclude(value: object) -> tuple[str, ...]:
    """Accept one glob or a list of globs; reject anything that is not a string.

    A bare string is accepted leniently even though the advertised schema is an
    array, so a model that passes `exclude="node_modules"` still works.
    """
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ToolParamError("exclude must be an array of glob patterns")
    patterns: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ToolParamError("exclude patterns must be strings")
        if item.strip():
            patterns.append(item.strip())
    return tuple(patterns)


def find_tool(
    cwd: str,
    pattern: str = "*",
    path: str = ".",
    *,
    entry_type: str | None = None,
    max_depth: int | None = None,
    exclude: object = None,
    max_results: int | None = None,
) -> dict:
    """Search `path` for entries whose name matches a glob, within bounded limits.

    `pattern` is a glob matched against the entry name: `*` and `?` stay inside one
    name, `**` crosses directories.  A pattern containing `/` is a path pattern and
    is matched against the root-relative path at any depth, the way
    `Path.rglob()` matched it.  Returned paths stay absolute, as before.  `type`
    defaults to `any`, which also returns symlink entries; `file` and `dir` match
    real files and directories only.  Directory symlinks are never descended into,
    and an excluded directory prunes its subtree.
    """
    pattern = validated_pattern(pattern)
    type_filter = validated_choice(entry_type, "type", TYPE_CHOICES, default="any")
    exclude_patterns = validated_exclude(exclude)
    cap, requested_cap = validated_max_results(max_results)
    depth, requested_depth = validated_max_depth(max_depth, default=DEFAULT_MAX_DEPTH, maximum=MAX_DEPTH_LIMIT)

    root = resolve_to_cwd(path, cwd)
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    state = ScanState()
    limits = ScanLimits(
        max_results=cap,
        max_depth=depth,
        requested_max_results=requested_cap,
        requested_max_depth=requested_depth,
    )

    pattern_has_directory = "/" in pattern
    # rglob matched a qualified pattern at any depth, so both forms are accepted.
    search_globs = compile_globs((pattern,))

    def matches(entry: Path, kind: str) -> bool:
        if type_filter != "any" and kind != type_filter:
            return False
        if not pattern_has_directory:
            return any(glob.fullmatch(entry.name) for glob in search_globs)
        if not entry.is_relative_to(root):
            return False
        relative = entry.relative_to(root).as_posix()
        return any(glob.fullmatch(relative) for glob in search_globs)

    if not root.is_dir():
        # `find` searches a tree; a file root simply has no descendants to search.
        return bounded_result([], state, limits, empty_text="No files found")

    lines = collect_listing(
        root,
        limits=limits,
        state=state,
        matches=matches,
        render=lambda entry, kind: str(entry),
        exclude=exclude_patterns,
    )
    return bounded_result(lines, state, limits, empty_text="No files found")
