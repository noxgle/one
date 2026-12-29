"""Bounded `ls` and `find` behaviour (Issue #107).

Covers the metadata/filter options, the bounded-output contract (resultCount,
truncated, truncationReasons, scanErrors), symlink and unreadable-path handling,
parameter validation, and the read-only/parallel-safe tool classification these
tools must keep.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from one.core.tool_policy import EXPLORE_TOOLS, READONLY_TOOLS
from one.tools import fs_scan
from one.tools.find import find_tool
from one.tools.fs_scan import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_RESULTS,
    MAX_DEPTH_LIMIT,
    MAX_RESULTS_LIMIT,
    MAX_SCAN_ERRORS,
    NARROWING_HINT,
    OUTPUT_BYTE_BUDGET,
    SCAN_ENTRY_BUDGET,
    ToolParamError,
)
from one.tools.index import PARALLEL_SAFE_TOOL_NAMES, all_tools, tool_execution_policy
from one.tools.ls import ls_tool

MAX_RESULTS_REASON = "max_results"

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _text(result: dict) -> str:
    return result["content"][0]["text"]


EMPTY_FIND_TEXT = "No files found"


def _entries(result: dict) -> list[str]:
    """Listing lines only: completeness notes and the empty sentinel are not entries."""
    return [
        line for line in _text(result).split("\n")
        if line and not line.startswith("[") and line != EMPTY_FIND_TEXT
    ]


def _details(result: dict) -> dict[str, Any]:
    details = result.get("details")
    assert isinstance(details, dict)
    return details


def _sample_tree(root: Path) -> Path:
    (root / "a.py").write_text("one", encoding="utf-8")
    (root / "b.txt").write_text("two2", encoding="utf-8")
    (root / ".dotfile").write_text("hidden", encoding="utf-8")
    (root / ".hidden_dir").mkdir()
    (root / "sub").mkdir()
    (root / "sub" / "c.py").write_text("three", encoding="utf-8")
    (root / "sub" / "deep").mkdir()
    (root / "sub" / "deep" / "d.py").write_text("four", encoding="utf-8")
    (root / "sub" / "deep" / "a.py").write_text("dup", encoding="utf-8")
    return root


def _skip_when_root_cannot_be_denied() -> None:
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        pytest.skip("unreadable-directory semantics require a non-root user")


# --- ls: options and metadata -------------------------------------------------


def test_ls_plain_listing_keeps_names_and_directory_suffix(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    entries = _entries(ls_tool(str(tmp_path)))
    assert entries == [".dotfile", ".hidden_dir/", "a.py", "b.txt", "sub/"]
    details = _details(ls_tool(str(tmp_path)))
    assert details["resultCount"] == 5
    assert details["truncated"] is False
    assert details["truncationReasons"] == []
    assert details["scanComplete"] is True


def test_ls_long_adds_type_size_mode_and_utc_modified_at(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    lines = _entries(ls_tool(str(tmp_path), long=True))
    by_name = {line.split("  ")[0]: line for line in lines}
    columns = by_name["a.py"].split("  ")
    assert columns[1] == "file"
    assert columns[2] == "3 B"
    assert re.match(r"^-rw", columns[3])
    assert ISO_UTC.match(columns[4]), columns
    assert datetime.strptime(columns[4], "%Y-%m-%dT%H:%M:%SZ")
    dir_columns = by_name["sub/"].split("  ")
    assert dir_columns[1] == "dir"
    assert re.match(r"^drw", dir_columns[3])


def test_ls_long_reports_symlinks_as_links_with_target(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    os.symlink(str(target), str(tmp_path / "link.txt"))
    line = _entries(ls_tool(str(tmp_path), long=True))[0]
    assert "  link  " in line
    assert line.endswith(f"-> {target}")


def test_ls_sort_modes_are_deterministic_with_name_tiebreak(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("12345", encoding="utf-8")
    (tmp_path / "b.txt").write_text("12345", encoding="utf-8")
    (tmp_path / "c.txt").write_text("12345", encoding="utf-8")
    for name in ("a.txt", "b.txt", "c.txt"):
        os.utime(tmp_path / name, (1_000_000, 1_000_000))
    # Equal metadata: every mode falls back to the ascending name order.
    assert _entries(ls_tool(str(tmp_path), sort="name")) == ["a.txt", "b.txt", "c.txt"]
    assert _entries(ls_tool(str(tmp_path), sort="mtime")) == ["a.txt", "b.txt", "c.txt"]
    assert _entries(ls_tool(str(tmp_path), sort="size")) == ["a.txt", "b.txt", "c.txt"]

    (tmp_path / "old.txt").write_text("1", encoding="utf-8")
    (tmp_path / "big.txt").write_text("x" * 100, encoding="utf-8")
    os.utime(tmp_path / "old.txt", (1, 1))
    os.utime(tmp_path / "big.txt", (2_000_000, 2_000_000))
    # Newest/largest first, and the tied a/b/c group keeps its name order.
    assert _entries(ls_tool(str(tmp_path), sort="mtime")) == ["big.txt", "a.txt", "b.txt", "c.txt", "old.txt"]
    assert _entries(ls_tool(str(tmp_path), sort="size")) == ["big.txt", "a.txt", "b.txt", "c.txt", "old.txt"]


def test_ls_recursive_renders_root_relative_paths_and_keeps_duplicate_basenames(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    entries = _entries(ls_tool(str(tmp_path), recursive=True))
    assert "sub/deep/a.py" in entries
    assert "sub/deep/d.py" in entries
    # Duplicate basenames in different directories stay distinguishable.
    assert entries.count("a.py") == 1
    assert "sub/" in entries and "sub/deep/" in entries


def test_ls_recursive_depth_boundary(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    depth_one = ls_tool(str(tmp_path), recursive=True, max_depth=1)
    assert _entries(depth_one) == [".dotfile", ".hidden_dir/", "a.py", "b.txt", "sub/"]
    assert _details(depth_one)["truncationReasons"] == ["max_depth"]
    assert _details(depth_one)["limits"]["maxDepth"] == 1

    depth_two = ls_tool(str(tmp_path), recursive=True, max_depth=2)
    assert "sub/c.py" in _entries(depth_two)
    assert "sub/deep/" in _entries(depth_two)
    assert "sub/deep/d.py" not in _entries(depth_two)

    zero = ls_tool(str(tmp_path), recursive=True, max_depth=0)
    assert _entries(zero) == []
    # maxDepth=0 on a non-empty tree is a limit, not a claim that the tree is empty.
    assert _details(zero)["truncationReasons"] == ["max_depth"]
    assert _details(zero)["scanComplete"] is False

    empty_root = tmp_path / "empty-root"
    empty_root.mkdir()
    assert _details(ls_tool(str(empty_root), recursive=True, max_depth=0))["truncated"] is False


def test_ls_recursive_does_not_globally_sort_the_tree(tmp_path: Path) -> None:
    (tmp_path / "aaa").mkdir()
    (tmp_path / "aaa" / "z.txt").write_text("1", encoding="utf-8")
    (tmp_path / "zzz").mkdir()
    (tmp_path / "zzz" / "a.txt").write_text("1", encoding="utf-8")
    # Identical metadata everywhere, so the expected order is the deterministic one.
    for path in (tmp_path / "aaa", tmp_path / "aaa" / "z.txt", tmp_path / "zzz", tmp_path / "zzz" / "a.txt"):
        os.utime(path, (1_000_000, 1_000_000))
    entries = _entries(ls_tool(str(tmp_path), recursive=True, sort="mtime"))
    # Entries are sorted within each directory and each directory is descended in
    # that same order: `aaa/` comes before its children, `zzz/` after that subtree.
    assert entries == ["aaa/", "aaa/z.txt", "zzz/", "zzz/a.txt"]


def test_ls_max_results_default_and_truncation_marker(tmp_path: Path) -> None:
    for index in range(DEFAULT_MAX_RESULTS + 5):
        (tmp_path / f"f{index:04d}.txt").write_text("", encoding="utf-8")
    result = ls_tool(str(tmp_path))
    details = _details(result)
    assert details["resultCount"] == DEFAULT_MAX_RESULTS
    assert details["truncated"] is True
    assert details["truncationReason"] == "max_results"
    assert details["scanComplete"] is False
    assert len(_entries(result)) == DEFAULT_MAX_RESULTS
    assert NARROWING_HINT in _text(result)


def test_ls_exactly_at_the_cap_is_reported_complete(tmp_path: Path) -> None:
    for index in range(5):
        (tmp_path / f"f{index}.txt").write_text("", encoding="utf-8")
    details = _details(ls_tool(str(tmp_path), max_results=5))
    assert details["resultCount"] == 5
    assert details["truncated"] is False
    assert details["scanComplete"] is True


def test_ls_hard_cap_is_clamped_and_reported(tmp_path: Path) -> None:
    for index in range(MAX_RESULTS_LIMIT + 10):
        (tmp_path / f"f{index}").write_text("", encoding="utf-8")
    result = ls_tool(str(tmp_path), max_results=MAX_RESULTS_LIMIT + 5000)
    details = _details(result)
    assert details["limits"]["maxResults"] == MAX_RESULTS_LIMIT
    assert details["limits"]["requestedMaxResults"] == MAX_RESULTS_LIMIT + 5000
    assert details["resultCount"] == MAX_RESULTS_LIMIT
    assert details["truncationReasons"] == [MAX_RESULTS_REASON]
    assert f"maxResults capped to {MAX_RESULTS_LIMIT}" in _text(result)


def test_ls_rejects_invalid_parameters(tmp_path: Path) -> None:
    with pytest.raises(ToolParamError, match="sort must be one of"):
        ls_tool(str(tmp_path), sort="newest")
    with pytest.raises(ToolParamError, match="maxResults must be between"):
        ls_tool(str(tmp_path), max_results=0)
    with pytest.raises(ToolParamError, match="maxResults must be between"):
        ls_tool(str(tmp_path), max_results=-3)
    with pytest.raises(ToolParamError, match="maxDepth must be between"):
        ls_tool(str(tmp_path), recursive=True, max_depth=-1)
    with pytest.raises(ToolParamError, match="maxDepth only applies to a recursive ls"):
        ls_tool(str(tmp_path), max_depth=3)
    with pytest.raises(ToolParamError, match="must be an integer"):
        ls_tool(str(tmp_path), max_results="many")
    with pytest.raises(ToolParamError, match="long must be true or false"):
        ls_tool(str(tmp_path), long="maybe")


def test_ls_missing_path_and_file_path_behaviour(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        ls_tool(str(tmp_path), "missing")

    single = tmp_path / "single.txt"
    single.write_text("content", encoding="utf-8")
    plain = ls_tool(str(tmp_path), "single.txt")
    assert _text(plain) == str(single)
    assert _details(plain)["resultCount"] == 1

    long = _text(ls_tool(str(tmp_path), "single.txt", long=True))
    assert long.startswith(str(single))
    assert "  file  7 B  " in long


def test_ls_relative_path_resolves_against_the_session_cwd(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside").mkdir()
    (tmp_path / "outside").mkdir()
    assert _entries(ls_tool(str(workspace), "inside")) == []
    assert _entries(ls_tool(str(workspace), str(workspace / "inside"))) == []
    # An absolute path outside the cwd still resolves.
    assert _entries(ls_tool(str(workspace), str(tmp_path / "outside"))) == []


# --- find: filters, depth, exclusions ----------------------------------------


def test_find_returns_absolute_paths_and_resolves_relative_roots(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    result = find_tool(str(tmp_path), "*.py", "sub")
    assert _entries(result) == [
        str(tmp_path / "sub" / "c.py"),
        str(tmp_path / "sub" / "deep" / "a.py"),
        str(tmp_path / "sub" / "deep" / "d.py"),
    ]
    assert _details(result)["scanComplete"] is True


def test_find_type_filter(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    os.symlink(str(tmp_path / "a.py"), str(tmp_path / "link.py"))
    os.symlink(str(tmp_path / "sub"), str(tmp_path / "dirlink"))

    files = _entries(find_tool(str(tmp_path), "*.py", entry_type="file"))
    # `type=file` matches real files only: the symlink entry is left out.
    assert files == [
        str(tmp_path / "a.py"),
        str(tmp_path / "sub" / "c.py"),
        str(tmp_path / "sub" / "deep" / "a.py"),
        str(tmp_path / "sub" / "deep" / "d.py"),
    ]
    dirs = _entries(find_tool(str(tmp_path), "*", entry_type="dir"))
    assert dirs == [str(tmp_path / ".hidden_dir"), str(tmp_path / "sub"), str(tmp_path / "sub" / "deep")]
    assert str(tmp_path / "sub" / "deep") in dirs
    assert str(tmp_path / "dirlink") not in dirs

    any_kind = _entries(find_tool(str(tmp_path), "link.py", entry_type="any"))
    assert any_kind == [str(tmp_path / "link.py")]
    assert _entries(find_tool(str(tmp_path), "link.py", entry_type="file")) == []
    assert str(tmp_path / "dirlink") in _entries(find_tool(str(tmp_path), "dirlink", entry_type="any"))


def test_find_max_depth_levels_and_reason(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    assert _details(find_tool(str(tmp_path), "*.py"))["limits"]["maxDepth"] == DEFAULT_MAX_DEPTH

    direct = find_tool(str(tmp_path), "*.py", max_depth=1)
    assert _entries(direct) == [str(tmp_path / "a.py")]
    assert _details(direct)["truncationReasons"] == ["max_depth"]

    two_levels = find_tool(str(tmp_path), "*.py", max_depth=2)
    assert str(tmp_path / "sub" / "c.py") in _entries(two_levels)
    assert str(tmp_path / "sub" / "deep" / "d.py") not in _entries(two_levels)

    none = find_tool(str(tmp_path), "*", max_depth=0)
    assert _text(none).startswith("No files found")
    assert _details(none)["resultCount"] == 0
    # Something exists below the root, so the search is honestly incomplete.
    assert _details(none)["truncationReasons"] == ["max_depth"]
    assert _details(none)["scanComplete"] is False

    empty_root = tmp_path / "empty-root"
    empty_root.mkdir()
    empty = find_tool(str(empty_root), "*", max_depth=0)
    assert _text(empty) == "No files found"
    assert _details(empty)["truncated"] is False
    assert _details(empty)["scanComplete"] is True


def test_find_exclude_prunes_the_whole_subtree(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "deep").mkdir()
    (tmp_path / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")
    (tmp_path / "node_modules" / "deep" / "pkg.js").write_text("1", encoding="utf-8")

    excluded = find_tool(str(tmp_path), "*.js", exclude=["node_modules"])
    assert _entries(excluded) == []
    assert _details(excluded)["scanComplete"] is True

    by_relative_path = find_tool(str(tmp_path), "*", exclude=["sub/deep"])
    assert str(tmp_path / "sub" / "c.py") in _entries(by_relative_path)
    assert str(tmp_path / "sub" / "deep") not in _entries(by_relative_path)
    assert str(tmp_path / "sub" / "deep" / "d.py") not in _entries(by_relative_path)

    single_pattern = find_tool(str(tmp_path), "*.py", exclude=".hidden_dir")
    assert str(tmp_path / "a.py") in _entries(single_pattern)


def test_find_max_results_default_and_explicit_cap(tmp_path: Path) -> None:
    for index in range(450):
        (tmp_path / f"match-{index}.txt").write_text("", encoding="utf-8")
    default = _details(find_tool(str(tmp_path), "match-*.txt"))
    assert default["resultCount"] == DEFAULT_MAX_RESULTS
    assert default["truncationReasons"] == ["max_results"]

    explicit = _details(find_tool(str(tmp_path), "match-*.txt", max_results=400))
    assert explicit["resultCount"] == 400
    assert explicit["truncationReasons"] == ["max_results"]

    # The hard maximum is a cap, not an escape hatch: the request is clamped and
    # the clamp is reported instead of silently accepted.
    capped = _details(find_tool(str(tmp_path), "match-*.txt", max_results=99_999))
    assert capped["limits"]["maxResults"] == MAX_RESULTS_LIMIT
    assert capped["limits"]["requestedMaxResults"] == 99_999
    assert capped["resultCount"] <= MAX_RESULTS_LIMIT
    assert set(capped["truncationReasons"]) <= {MAX_RESULTS_REASON, "output_bytes"}


def test_find_scan_budget_stops_a_large_tree_search_without_matches(tmp_path: Path) -> None:
    for index in range(SCAN_ENTRY_BUDGET + 1):
        (tmp_path / f"entry-{index:06d}").write_text("", encoding="utf-8")
    result = find_tool(str(tmp_path), "no-such-name-*.zzz")
    details = _details(result)
    assert details["truncationReasons"] == ["scan_budget"]
    assert details["scanComplete"] is False
    assert details["resultCount"] == 0
    assert f"{SCAN_ENTRY_BUDGET}-entry scan budget" in _text(result)


def test_find_output_byte_budget_keeps_complete_entries(tmp_path: Path) -> None:
    for index in range(1200):
        (tmp_path / ("n" * 70 + f"-{index}.txt")).write_text("", encoding="utf-8")
    result = find_tool(str(tmp_path), "*.txt", max_results=MAX_RESULTS_LIMIT)
    details = _details(result)
    entries = _entries(result)
    assert details["truncationReasons"] == ["output_bytes"]
    assert details["resultCount"] == len(entries) < MAX_RESULTS_LIMIT
    # Every emitted record is a whole absolute path: no clipped tail.
    assert all(line.startswith(str(tmp_path)) and line.endswith(".txt") for line in entries)
    assert len("\n".join(entries)) <= OUTPUT_BYTE_BUDGET


def test_find_symlink_directories_are_reported_but_never_followed(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    os.symlink(str(tmp_path), str(tmp_path / "sub" / "loop"))
    os.symlink(str(tmp_path / "a.py"), str(tmp_path / "link.py"))
    entries = _entries(find_tool(str(tmp_path), "*"))
    assert str(tmp_path / "sub" / "loop") in entries
    # The cycle entry is a leaf: nothing below it is walked.
    loop_prefix = str(tmp_path / "sub" / "loop") + "/"
    assert not any(entry.startswith(loop_prefix) for entry in entries)
    assert _details(find_tool(str(tmp_path), "*"))["truncated"] is False
    assert str(tmp_path / "link.py") in _entries(find_tool(str(tmp_path), "link.py"))


def test_find_missing_path_file_root_and_no_match(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        find_tool(str(tmp_path), "*.py", "missing")

    single = tmp_path / "single.txt"
    single.write_text("content", encoding="utf-8")
    assert _text(find_tool(str(tmp_path), "*", "single.txt")) == "No files found"
    assert _details(find_tool(str(tmp_path), "*", "single.txt"))["scanComplete"] is True

    (tmp_path / "nested").mkdir()
    assert _text(find_tool(str(tmp_path), "*.doesnotexist")) == "No files found"


def test_find_rejects_invalid_parameters(tmp_path: Path) -> None:
    with pytest.raises(ToolParamError, match="type must be one of"):
        find_tool(str(tmp_path), "*", entry_type="files")
    with pytest.raises(ToolParamError, match="exclude patterns must be strings"):
        find_tool(str(tmp_path), "*", exclude=[42])
    with pytest.raises(ToolParamError, match="exclude must be an array"):
        find_tool(str(tmp_path), "*", exclude={"pattern": "sub"})
    with pytest.raises(ToolParamError, match="maxDepth must be between"):
        find_tool(str(tmp_path), "*", max_depth=-2)
    with pytest.raises(ToolParamError, match="maxResults must be between"):
        find_tool(str(tmp_path), "*", max_results=0)
    with pytest.raises(ToolParamError, match="pattern must be a string"):
        find_tool(str(tmp_path), 123)  # type: ignore[arg-type]


def test_find_depth_hard_maximum_is_clamped_and_reported(tmp_path: Path) -> None:
    details = _details(find_tool(str(tmp_path), "*", max_depth=MAX_DEPTH_LIMIT + 40))
    assert details["limits"]["maxDepth"] == MAX_DEPTH_LIMIT
    assert details["limits"]["requestedMaxDepth"] == MAX_DEPTH_LIMIT + 40
    assert f"maxDepth capped to {MAX_DEPTH_LIMIT}" in _text(find_tool(str(tmp_path), "*", max_depth=1000))


# --- Shared error and completeness contract ----------------------------------


def test_unreadable_descendant_keeps_successes_and_marks_scan_incomplete(tmp_path: Path) -> None:
    _skip_when_root_cannot_be_denied()
    (tmp_path / "ok.txt").write_text("kept", encoding="utf-8")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "hidden.txt").write_text("unreadable", encoding="utf-8")
    os.chmod(locked, 0o000)
    try:
        result = find_tool(str(tmp_path), "*.txt")
        details = _details(result)
        assert _entries(result) == [str(tmp_path / "ok.txt")]
        assert details["scanComplete"] is False
        assert details["truncated"] is False
        assert details["truncationReasons"] == []
        assert details["scanErrors"] == [
            {"path": str(locked), "error": "PermissionError: Permission denied"}
        ]
        assert details["scanErrorsTruncated"] is False
        assert "unreadable path" in _text(result)

        ls_result = ls_tool(str(tmp_path))
        assert "locked/" in _entries(ls_result)
        # A plain ls never reads the subtree, so it cannot hit the unreadable directory.
        assert _details(ls_result)["scanErrors"] == []

        recursive_ls = ls_tool(str(tmp_path), recursive=True)
        assert "locked/" in _entries(recursive_ls)
        assert "locked/hidden.txt" not in _entries(recursive_ls)
        assert _details(recursive_ls)["scanComplete"] is False
        assert _details(recursive_ls)["scanErrors"]
    finally:
        os.chmod(locked, 0o755)


def test_scan_error_summary_is_bounded(tmp_path: Path) -> None:
    _skip_when_root_cannot_be_denied()
    locked_dirs = []
    for index in range(MAX_SCAN_ERRORS + 5):
        locked = tmp_path / f"locked-{index:03d}"
        locked.mkdir()
        os.chmod(locked, 0o000)
        locked_dirs.append(locked)
    try:
        details = _details(find_tool(str(tmp_path), "*.txt"))
        assert len(details["scanErrors"]) == MAX_SCAN_ERRORS
        assert details["scanErrorsTruncated"] is True
        assert details["scanComplete"] is False
        assert f"{MAX_SCAN_ERRORS + 5} unreadable path(s)" in _text(
            find_tool(str(tmp_path), "*.txt")
        )
    finally:
        for locked in locked_dirs:
            os.chmod(locked, 0o755)


def test_every_listing_exposes_the_machine_readable_contract(tmp_path: Path) -> None:
    _sample_tree(tmp_path)
    for result in (
        ls_tool(str(tmp_path)),
        ls_tool(str(tmp_path), recursive=True, long=True),
        find_tool(str(tmp_path), "*.py"),
        find_tool(str(tmp_path), "*.none"),
    ):
        details = _details(result)
        assert set(details) >= {
            "resultCount", "truncated", "truncationReason", "truncationReasons",
            "scanComplete", "scanErrors", "scanErrorsTruncated", "limits",
        }
        assert isinstance(details["resultCount"], int)
        assert isinstance(details["truncated"], bool)
        assert isinstance(details["scanComplete"], bool)
        assert (not details["truncated"]) == (details["truncationReasons"] == [])
        assert json.dumps(details)  # details must stay serializable for JSONL/events


# --- Tool surface: schemas, prompt syntax, capability classification ---------


def test_ls_and_find_keep_read_only_and_parallel_safe_classification() -> None:
    for name in ("ls", "find"):
        assert name in PARALLEL_SAFE_TOOL_NAMES
        assert name in READONLY_TOOLS
        assert name in EXPLORE_TOOLS
        assert tool_execution_policy(name) == "parallel_safe"
        assert all_tools[name].execution_policy == "parallel_safe"


def test_tool_schemas_declare_the_new_options_strictly() -> None:
    from one.resources.resource_loader import TOOL_ARG_SCHEMAS

    ls_schema = all_tools["ls"].schema
    find_schema = all_tools["find"].schema
    assert ls_schema["additionalProperties"] is False
    assert find_schema["additionalProperties"] is False
    assert set(ls_schema["properties"]) == {"path", "long", "sort", "recursive", "maxResults", "maxDepth"}
    assert set(find_schema["properties"]) == {"pattern", "path", "type", "maxDepth", "exclude", "maxResults"}
    assert ls_schema["properties"]["sort"]["enum"] == ["name", "mtime", "size"]
    assert find_schema["properties"]["type"]["enum"] == ["file", "dir", "any"]
    assert find_schema["properties"]["maxResults"]["maximum"] == MAX_RESULTS_LIMIT
    assert find_schema["properties"]["maxDepth"]["maximum"] == MAX_DEPTH_LIMIT
    assert ls_schema["properties"]["maxResults"]["minimum"] == 1
    assert find_schema["properties"]["exclude"]["items"]["type"] == "string"

    # The advertised prompt syntax matches what dispatch actually accepts.
    for option in ("long?", "sort?", "recursive?", "maxResults?", "maxDepth?"):
        assert option in TOOL_ARG_SCHEMAS["ls"]
    for option in ("type?", "maxDepth?", "exclude?", "maxResults?"):
        assert option in TOOL_ARG_SCHEMAS["find"]
    # ls keeps its existing progress_summary contract: it never had one.
    assert "progress_summary" not in TOOL_ARG_SCHEMAS["ls"]
    assert "progress_summary?" in TOOL_ARG_SCHEMAS["find"]
    assert all_tools["find"].supports_progress_summary is True
    assert all_tools["ls"].supports_progress_summary is False
    assert "bash ls" in TOOL_ARG_SCHEMAS["ls"] and "bash find" in TOOL_ARG_SCHEMAS["find"]


def test_shared_prompt_guidance_recommends_the_native_tools() -> None:
    from one.resources.resource_loader import _BASE_PROMPT

    assert "Prefer the native `ls`/`find` tools over `bash ls`/`bash find`" in _BASE_PROMPT
    assert "truncationReasons" in _BASE_PROMPT


def test_dispatch_maps_provider_arguments_to_the_new_options(tmp_path: Path) -> None:
    import asyncio

    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from tests.support.agents import _Loader

    _sample_tree(tmp_path)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, _Loader(), model, "medium",
        tools=["ls", "find"],
    )

    async def run() -> tuple[dict, dict]:
        listed = await agent._run_tool_call("ls", {"path": ".", "long": True, "sort": "size", "maxResults": 3})
        found = await agent._run_tool_call(
            "find", {"pattern": "*.py", "path": "sub", "type": "file", "maxDepth": 1, "maxResults": 2},
        )
        return listed, found

    listed, found = asyncio.run(run())
    assert listed["ok"] is True
    listed_details = _details(listed)
    assert listed_details["limits"]["maxResults"] == 3
    assert "  file  " in _text(listed)

    found_details = _details(found)
    assert found_details["limits"]["maxDepth"] == 1
    assert _entries(found) == [str(tmp_path / "sub" / "c.py")]


def test_invalid_parameters_surface_as_an_actionable_tool_error(tmp_path: Path) -> None:
    import asyncio

    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from tests.support.agents import _Loader

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, _Loader(), model, "medium",
        tools=["ls"],
    )
    result = asyncio.run(agent._run_tool_call("ls", {"maxResults": 0}))
    assert result["ok"] is False
    assert "maxResults must be between 1 and 1000" in str(result["error"])


# --- Review follow-ups: encoding, slash patterns, charged budget, honest reasons ---


def test_undecodable_posix_filename_stays_text_safe(tmp_path: Path) -> None:
    """Raw filename bytes are escaped in the result; they never raise or leak surrogates."""
    undecodable = os.fsdecode(b"bad\xff.txt")
    try:
        (tmp_path / undecodable).write_text("x", encoding="utf-8")
    except OSError as exc:
        # APFS (the macOS runners) rejects a name holding undecodable bytes outright.
        # The escaping contract itself is platform-independent and covered by
        # test_safe_text_escapes_surrogates_without_a_filesystem.
        pytest.skip(f"filesystem rejects undecodable filename bytes: {exc}")
    (tmp_path / "ok.txt").write_text("x", encoding="utf-8")

    listed = ls_tool(str(tmp_path))
    text = _text(listed)
    assert "bad\\udcff.txt" in text
    assert "\udcff" not in text
    assert _details(listed)["scanComplete"] is True
    assert json.dumps(listed["content"])  # the JSONL/event boundary must accept it

    found = find_tool(str(tmp_path), "*.txt")
    assert "bad\\udcff.txt" in _text(found)
    assert "\udcff" not in _text(found)
    assert _details(found)["truncated"] is False
    assert json.dumps(found["details"])


def test_safe_text_escapes_surrogates_without_a_filesystem() -> None:
    """The escaping contract holds for synthetic surrogates on every platform."""
    escaped = fs_scan.safe_text("bad\udcff\udcff.txt")
    assert escaped == "bad\\udcff\\udcff.txt"
    assert "\udcff" not in escaped
    assert json.dumps([{"type": "text", "text": escaped}])  # JSON/event boundary accepts it
    assert fs_scan.safe_text("plain.txt") == "plain.txt"
    assert fs_scan.safe_text("") == ""


def test_output_budget_is_charged_on_escaped_bytes(tmp_path: Path) -> None:
    """Escaped bytes are what the budget measures, so the result stays inside it.

    A `\\udcff` name costs one filesystem byte but six bytes of rendered text, so a
    budget measured on raw bytes could advertise 64 KiB and emit far more than that.
    """
    for index in range(600):
        (tmp_path / f"entry{index:03d}").mkdir()

    surrogates = "\udcff" * 300  # 300 raw bytes, 1800 bytes once escaped
    state = fs_scan.ScanState()
    lines = fs_scan.collect_listing(
        tmp_path,
        limits=fs_scan.ScanLimits(max_results=MAX_RESULTS_LIMIT, max_depth=1),
        state=state,
        matches=lambda _entry, kind: kind == "dir",
        render=lambda _entry, _kind: surrogates,
    )

    rendered = "\n".join(lines)
    assert 0 < len(lines) < 600, "the byte budget must stop the listing between entries"
    assert fs_scan.REASON_OUTPUT_BYTES in state.reasons
    assert len(rendered.encode("utf-8")) <= OUTPUT_BYTE_BUDGET
    assert "\udcff" not in rendered  # what is emitted is already escaped
    assert rendered.encode("utf-8")


def test_find_pattern_with_a_slash_stays_a_path_pattern(tmp_path: Path) -> None:
    """`sub/*.py` matches like rglob: under a directory, not any same-named file."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("1", encoding="utf-8")
    (tmp_path / "sub" / "nested").mkdir()
    (tmp_path / "sub" / "nested" / "a.py").write_text("4", encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "a.py").write_text("2", encoding="utf-8")
    (tmp_path / "a.py").write_text("3", encoding="utf-8")

    entries = _entries(find_tool(str(tmp_path), "sub/*.py"))
    assert entries == [str(tmp_path / "sub" / "a.py")]
    assert str(tmp_path / "a.py") not in entries
    assert str(tmp_path / "other" / "a.py") not in entries
    assert str(tmp_path / "sub" / "nested" / "a.py") not in entries

    assert _entries(find_tool(str(tmp_path), "nested/*.py")) == [str(tmp_path / "sub" / "nested" / "a.py")]


def test_find_glob_semantics_are_component_scoped(tmp_path: Path) -> None:
    """`*` and `?` stay inside one name, `**` crosses directories, patterns stay relative."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("1", encoding="utf-8")
    (tmp_path / "sub" / "deep").mkdir()
    (tmp_path / "sub" / "deep" / "b.py").write_text("2", encoding="utf-8")
    (tmp_path / "top.py").write_text("3", encoding="utf-8")

    assert _entries(find_tool(str(tmp_path), "sub/*.py")) == [str(tmp_path / "sub" / "a.py")]
    assert _entries(find_tool(str(tmp_path), "sub/**")) == [
        str(tmp_path / "sub" / "a.py"),
        str(tmp_path / "sub" / "deep"),
        str(tmp_path / "sub" / "deep" / "b.py"),
    ]
    assert _entries(find_tool(str(tmp_path), "**/*.py")) == [
        str(tmp_path / "sub" / "a.py"),
        str(tmp_path / "sub" / "deep" / "b.py"),
        str(tmp_path / "top.py"),
    ]
    assert _entries(find_tool(str(tmp_path), "[ab]*.py")) == [
        str(tmp_path / "sub" / "a.py"),
        str(tmp_path / "sub" / "deep" / "b.py"),
    ]
    # A trailing slash names the directory itself; a leading slash is not relative.
    assert _entries(find_tool(str(tmp_path), "sub/")) == [str(tmp_path / "sub")]
    with pytest.raises(ToolParamError, match="drop the leading"):
        find_tool(str(tmp_path), "/sub/a.py")


def test_budget_exhaustion_is_only_reported_when_entries_stay_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spending the budget exactly, with an empty directory left over, is not a truncation."""
    monkeypatch.setattr(fs_scan, "SCAN_ENTRY_BUDGET", 5)
    (tmp_path / "a").mkdir()
    for name in ("x1", "x2", "x3"):
        (tmp_path / "a" / name).write_text("", encoding="utf-8")
    (tmp_path / "b").mkdir()

    details = _details(find_tool(str(tmp_path), "*"))
    assert details["resultCount"] == 5
    assert details["truncated"] is False
    assert details["truncationReasons"] == []
    assert details["scanComplete"] is True


def test_excluded_entries_are_charged_against_the_scan_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Filtering may not multiply the directory reads done on disk beyond the budget."""
    monkeypatch.setattr(fs_scan, "SCAN_ENTRY_BUDGET", 100)
    for index in range(10):
        directory = tmp_path / f"dir{index:02d}"
        directory.mkdir()
        for number in range(500):
            (directory / f"skip-{number}.log").write_text("", encoding="utf-8")

    details = _details(find_tool(str(tmp_path), "*.log", exclude=["*.log"]))
    assert details["truncated"] is True
    assert details["truncationReasons"] == ["scan_budget"]
    assert details["scanComplete"] is False
    assert details["resultCount"] == 0


def test_budget_stop_is_not_reported_when_results_are_already_enough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan that found what it needs is truncated by maxResults, not by the budget."""
    monkeypatch.setattr(fs_scan, "SCAN_ENTRY_BUDGET", 50)
    for index in range(60):
        (tmp_path / f"hit-{index:03d}.txt").write_text("", encoding="utf-8")

    details = _details(find_tool(str(tmp_path), "hit-0*.txt", max_results=3))
    assert details["resultCount"] == 3
    assert details["truncationReasons"] == [MAX_RESULTS_REASON]
    assert details["scanComplete"] is False


def test_empty_directory_on_the_depth_boundary_is_not_a_truncation(tmp_path: Path) -> None:
    """An empty directory at maxDepth leaves nothing unvisited, so nothing is truncated."""
    (tmp_path / "empty").mkdir()
    (tmp_path / "file.txt").write_text("1", encoding="utf-8")

    found = find_tool(str(tmp_path), "*", max_depth=1)
    assert str(tmp_path / "empty") in _entries(found)
    assert _details(found)["truncationReasons"] == []
    assert _details(found)["scanComplete"] is True
    assert _details(ls_tool(str(tmp_path), recursive=True, max_depth=1))["truncated"] is False

    (tmp_path / "empty" / "deep.txt").write_text("2", encoding="utf-8")
    deeper = _details(find_tool(str(tmp_path), "*", max_depth=1))
    assert deeper["truncationReasons"] == ["max_depth"]
    assert deeper["scanComplete"] is False


def test_malformed_signed_strings_reach_tool_validation(tmp_path: Path) -> None:
    """A value that cannot be an integer is rejected instead of raising a raw ValueError."""
    for raw in ("--5", "+-3", "5 5", "1_000", "1e3", ""):
        with pytest.raises(ToolParamError, match="must be an integer"):
            ls_tool(str(tmp_path), max_results=raw)
        with pytest.raises(ToolParamError, match="must be an integer"):
            find_tool(str(tmp_path), "*", max_depth=raw)
