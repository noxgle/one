"""Bounded directory listing for the `ls` tool (Issue #107).

`ls` stays parallel-safe and available to the read-only presets, where no shell
exists, so the capabilities that normally push an agent into `bash ls` (metadata,
sorting, recursion) are implemented here instead — inside the same bounded
traversal the other read-only tools use.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import os
from pathlib import Path

from .common import resolve_to_cwd
from .fs_scan import (
    DEFAULT_MAX_DEPTH,
    MAX_DEPTH_LIMIT,
    ScanLimits,
    ScanState,
    ToolParamError,
    as_flag,
    bounded_result,
    collect_listing,
    entry_kind,
    filemode,
    iso_mtime,
    validated_choice,
    validated_max_depth,
    validated_max_results,
)

SORT_CHOICES: tuple[str, ...] = ("name", "mtime", "size")


def ls_tool(
    cwd: str,
    path: str = ".",
    *,
    long: bool | None = None,
    sort: str | None = None,
    recursive: bool | None = None,
    max_results: int | None = None,
    max_depth: int | None = None,
) -> dict:
    """List a directory: optionally with metadata, sorting and bounded recursion.

    Output is always bounded: `details` carries `resultCount`, `truncated`,
    `truncationReasons` and `scanErrors`, so completeness never has to be inferred
    from prose.  Directory symlinks are reported as `link` entries and never
    descended into.
    """
    long = as_flag(long, "long")
    recursive = as_flag(recursive, "recursive")
    sort_mode = validated_choice(sort, "sort", SORT_CHOICES, default="name")
    cap, requested_cap = validated_max_results(max_results)
    if max_depth is not None and not recursive:
        raise ToolParamError(
            "maxDepth only applies to a recursive ls; a non-recursive ls lists the direct children "
            "of path. Set recursive=true or drop maxDepth."
        )
    depth, requested_depth = validated_max_depth(
        max_depth if recursive else None, default=DEFAULT_MAX_DEPTH, maximum=MAX_DEPTH_LIMIT,
    )

    root = resolve_to_cwd(path, cwd)
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    state = ScanState()
    limits = ScanLimits(
        max_results=cap,
        # A plain ls is one directory: direct children only, and hitting that
        # boundary is the requested behaviour, not a truncation.
        max_depth=1 if not recursive else depth,
        report_depth_limit=recursive,
        requested_max_results=requested_cap,
        requested_max_depth=requested_depth,
    )

    stat_cache: dict[str, os.stat_result | None] = {}

    def stat_of(entry: Path) -> os.stat_result | None:
        key = str(entry)
        if key not in stat_cache:
            try:
                stat_cache[key] = os.stat(entry, follow_symlinks=False)
            except OSError as exc:
                state.record_error(entry, exc)
                stat_cache[key] = None
        return stat_cache[key]

    def sort_key(entry: Path) -> tuple:
        # Descending metadata sorts with a deterministic ascending name tie-breaker.
        info = stat_of(entry)
        if sort_mode == "mtime":
            return (-(info.st_mtime if info else 0.0), entry.name)
        if sort_mode == "size":
            return (-(info.st_size if info else 0), entry.name)
        return (entry.name,)

    def render(entry: Path, kind: str) -> str:
        name = entry.relative_to(root).as_posix() if recursive else entry.name
        if kind == "dir":
            name += "/"
        if not long:
            return name
        return name + metadata_columns(entry, kind)

    def metadata_columns(entry: Path, kind: str) -> str:
        info = stat_of(entry)
        if info is None:
            return "  unavailable  unavailable  unavailable"
        line = f"  {kind}  {info.st_size} B  {filemode(info.st_mode)}  {iso_mtime(info.st_mtime)}"
        if kind == "link":
            try:
                line += f"  -> {os.readlink(entry)}"
            except OSError:
                pass
        return line

    if not root.is_dir():
        # Backward-compatible single-entry answer for a file (or symlink) path:
        # the absolute path, as `ls` answered before these options existed.
        state.consume()
        kind = entry_kind(root)
        absolute = str(root) + (metadata_columns(root, kind) if long else "")
        lines = [absolute]
        return bounded_result(lines, state, limits)

    lines = collect_listing(
        root, limits=limits, state=state, matches=lambda entry, kind: True, render=render, sort_key=sort_key,
    )
    return bounded_result(lines, state, limits)
