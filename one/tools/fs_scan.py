"""Bounded, deterministic filesystem traversal shared by `ls` and `find` (#107).

The read-only tools must never answer with an unbounded listing, so the limits
live in the shared traversal instead of in each tool: an entry-count cap, a depth
cap, a fixed visited-entry work budget and an output-byte budget.  Every early
stop is reported in machine-readable `details` (`resultCount`, `truncated`,
`truncationReasons`, `scanErrors`) rather than being implied by prose.

Shared traversal contract:

- Depth is relative to the requested root: the root is depth 0, its direct
  children are depth 1, so `maxDepth=1` means direct children and `maxDepth=0`
  visits no descendants.
- Order is deterministic for a fixed filesystem state: entries are sorted within
  each directory and each directory is descended in that same order.
- Directory symlinks are reported as `link` entries and never descended into,
  which keeps cycles and escapes out of the scan.
- An excluded directory prunes its whole subtree.
- An unreadable descendant is summarized in a bounded `scanErrors` list and marks
  the scan incomplete; it never discards the entries that were read successfully.
- Every entry the scan looks at is charged against the visited-entry budget,
  excluded entries included, so filtering cannot multiply the work done on disk.
- A limit is only reported as a truncation reason when it actually omitted
  something: an empty directory on the depth boundary does not make a complete
  listing look incomplete.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import itertools
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Default and hard maximum for the model-configurable result cap.
DEFAULT_MAX_RESULTS = 200
MAX_RESULTS_LIMIT = 1000

#: Default and hard maximum for `find.maxDepth` and recursive `ls.maxDepth`.
DEFAULT_MAX_DEPTH = 8
MAX_DEPTH_LIMIT = 32

#: Fixed internal work budget (visited entries).  Not model-configurable: a
#: bounded answer must also cost bounded work, so an unbounded walk stops here
#: instead of running to prove that no further match exists.
SCAN_ENTRY_BUDGET = 20000

#: Listing budget in bytes.  Only whole entries are emitted; a path or a metadata
#: record is never cut in half.  The runtime's provider-preview cap may splice a
#: longer result further, so the complete listing stays in the session evidence sidecar.
OUTPUT_BYTE_BUDGET = 64 * 1024

#: Upper bound on the per-invocation `scanErrors` summary.
MAX_SCAN_ERRORS = 20

SIGNED_INTEGER_RE = re.compile(r"[+-]?\d+")

REASON_MAX_RESULTS = "max_results"
REASON_MAX_DEPTH = "max_depth"
REASON_SCAN_BUDGET = "scan_budget"
REASON_OUTPUT_BYTES = "output_bytes"

#: Stable reporting order for `truncationReasons`.
REASON_ORDER = (REASON_MAX_RESULTS, REASON_MAX_DEPTH, REASON_SCAN_BUDGET, REASON_OUTPUT_BYTES)

#: Advice shown with every truncated listing.
NARROWING_HINT = f"Narrow path, pattern, maxDepth or exclude; maxResults accepts at most {MAX_RESULTS_LIMIT}."


class ToolParamError(ValueError):
    """An invalid tool parameter, surfaced to the model as an actionable error."""


def safe_text(value: str) -> str:
    """Render a string so the JSON/event boundary can always carry it.

    A POSIX filename may hold bytes that no text encoding can represent; Python
    round-trips them as lone surrogates, which crash JSON and UTF-8 encoders.  They
    are shown as visible backslash escapes instead of taking the session down.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    return value


def as_int(value: Any, name: str) -> int:
    """Coerce a tool integer argument, rejecting booleans and non-numeric values."""
    if isinstance(value, bool):
        raise ToolParamError(f"{name} must be an integer, not a boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and SIGNED_INTEGER_RE.fullmatch(value.strip()):
        # A fullmatch is required: `int("--5")` would raise a raw ValueError.
        return int(value.strip())
    raise ToolParamError(f"{name} must be an integer (got {type(value).__name__})")


def as_flag(value: Any, name: str) -> bool:
    """Coerce a tool boolean argument without treating the string 'false' as true."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1"}:
            return True
        if lowered in {"false", "0", ""}:
            return False
    raise ToolParamError(f"{name} must be true or false")


def validated_choice(value: Any, name: str, choices: tuple[str, ...], default: str) -> str:
    """Validate a tool enumeration argument, accepting only a known choice."""
    if value is None:
        return default
    if not isinstance(value, str):
        raise ToolParamError(f"{name} must be one of: {', '.join(choices)}")
    candidate = value.strip().lower()
    if candidate not in choices:
        raise ToolParamError(f"{name} must be one of: {', '.join(choices)} (got {value!r})")
    return candidate


def validated_max_results(value: Any) -> tuple[int, int | None]:
    """Return (effective cap, requested cap) when the request exceeded the hard maximum."""
    if value is None:
        return DEFAULT_MAX_RESULTS, None
    requested = as_int(value, "maxResults")
    if requested < 1:
        raise ToolParamError(
            f"maxResults must be between 1 and {MAX_RESULTS_LIMIT} (got {requested}); "
            "an unlimited listing is not available"
        )
    if requested > MAX_RESULTS_LIMIT:
        return MAX_RESULTS_LIMIT, requested
    return requested, None


def validated_max_depth(
    value: Any, *, default: int = DEFAULT_MAX_DEPTH, maximum: int = MAX_DEPTH_LIMIT,
) -> tuple[int, int | None]:
    """Return (effective depth, requested depth) when the request exceeded the hard maximum."""
    if value is None:
        return default, None
    requested = as_int(value, "maxDepth")
    if requested < 0:
        raise ToolParamError(f"maxDepth must be between 0 and {maximum} (got {requested}); 0 visits no descendants")
    if requested > maximum:
        return maximum, requested
    return requested, None


@dataclass
class ScanLimits:
    """Effective limits for one traversal."""

    max_results: int
    max_depth: int
    #: `max_depth` is only a truncation reason when deeper scanning was requested
    #: (a plain `ls` of one directory is complete by definition).
    report_depth_limit: bool = True
    requested_max_results: int | None = None
    requested_max_depth: int | None = None


@dataclass
class ScanState:
    """Mutable bookkeeping for one traversal: work used, reasons, errors."""

    visited: int = 0
    #: None means "the module's fixed budget", so the constant is read when the
    #: scan runs (and a focused test can lower it without patching the class).
    budget: int | None = None
    reasons: set[str] = field(default_factory=set)
    errors: list[dict[str, str]] = field(default_factory=list)
    error_count: int = 0

    @property
    def entry_budget(self) -> int:
        return SCAN_ENTRY_BUDGET if self.budget is None else self.budget

    def consume(self) -> bool:
        """Count one entry the scan actually looked at.

        Returns False once the fixed work budget is exhausted.  Whether that is
        worth reporting is the caller's decision: a scan that already collected
        the results it needs is not truncated just because entries stayed unread.
        """
        self.visited += 1
        return self.visited <= self.entry_budget

    def record_error(self, path: Path, exc: OSError) -> None:
        self.error_count += 1
        if len(self.errors) < MAX_SCAN_ERRORS:
            self.errors.append({
                "path": safe_text(str(path)),
                "error": safe_text(f"{type(exc).__name__}: {exc.strerror or exc}"),
            })

    @property
    def errors_truncated(self) -> bool:
        return self.error_count > len(self.errors)


def entry_kind(entry: Path) -> str:
    """Classify an entry without following it: `link`, `dir`, `file` or `other`."""
    try:
        if entry.is_symlink():
            return "link"
        if entry.is_dir():
            return "dir"
        if entry.is_file():
            return "file"
    except OSError:
        return "other"
    return "other"


def _component_glob_regex(component: str) -> str:
    """Translate one path component of a glob into a regex fragment.

    `*` and `?` stay inside one component, as in `pathlib` globbing and shell
    filename matching; a `[...]` class is carried over with `!` as negation.
    """
    fragments: list[str] = []
    index = 0
    length = len(component)
    while index < length:
        char = component[index]
        if char == "*":
            fragments.append("[^/]*")
        elif char == "?":
            fragments.append("[^/]")
        elif char == "[":
            closing = component.find("]", index + 1)
            if closing == -1:
                fragments.append(re.escape(char))
            else:
                body = component[index + 1:closing]
                if not body:
                    # `[]`/`[^]` match no character; keep them literal instead of
                    # emitting a character class that could match a path separator.
                    fragments.append(re.escape(component[index:closing + 1]))
                else:
                    if body.startswith("!"):
                        body = f"^{body[1:]}"
                    fragments.append(f"[{body}]")
                index = closing
        else:
            fragments.append(re.escape(char))
        index += 1
    return "".join(fragments)


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a path glob into a whole-path regex with rglob-like component rules.

    `**` matches zero or more directories (a trailing `**` means the descendants
    of the directory before it); `*` and `?` never cross a `/`, so `sub/*.py`
    does not reach `sub/deep/d.py`.  Match the result with `fullmatch`.
    """
    parts = pattern.split("/")
    regex = ""
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if index and parts[index - 1] != "**":
            regex += "/"
        if part == "**":
            if last:
                regex += ".+" if index else ".*"
            else:
                # `**/` swallows its own separator: it may match no directory at all.
                regex += "(?:.*/)?"
            continue
        regex += _component_glob_regex(part)
    return re.compile(regex)


def compile_globs(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Compile glob strings, adding the any-depth form of a qualified pattern.

    `Path.rglob("sub/*.py")` matched at any depth, so `sub/*.py` is compiled both
    as written and as `**/sub/*.py`.
    """
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        compiled.append(compile_glob(pattern))
        if "/" in pattern:
            compiled.append(compile_glob(f"**/{pattern}"))
    return tuple(compiled)


def is_excluded(entry: Path, root: Path, compiled: tuple[re.Pattern[str], ...]) -> bool:
    """True when the entry's basename or its root-relative path matches an exclude glob."""
    if not compiled:
        return False
    relative = entry.relative_to(root).as_posix() if entry.is_relative_to(root) else entry.name
    return any(
        pattern.fullmatch(entry.name) or pattern.fullmatch(relative) for pattern in compiled
    )


def directory_has_children(directory: Path, state: ScanState) -> bool:
    """Cheap probe for a directory that the scan stopped above.

    A limit is only reported when something was actually left below it, so an empty
    directory does not turn a complete listing into a supposedly incomplete one.  A
    probe costs one directory read and at most one is made per reported entry, so
    the traversal stays within a small multiple of the visited-entry budget.
    """
    try:
        return any(itertools.islice(directory.iterdir(), 1))
    except OSError as exc:
        # Unreadable and possibly non-empty: report the incompleteness honestly.
        state.record_error(directory, exc)
        return True


def walk_bounded(
    root: Path,
    *,
    limits: ScanLimits,
    state: ScanState,
    exclude: tuple[str, ...] = (),
    sort_key: Callable[[Path], Any] | None = None,
) -> Iterator[tuple[Path, str]]:
    """Yield `(entry, kind)` pairs for descendants of `root` up to `limits.max_depth`.

    Lazily per directory: the caller may stop the walk between directories, while
    each directory itself is read, sorted and classified once.  Recursion is bounded
    by the validated depth cap.  Excluded directories are pruned before descending.
    Each entry is classified once, so filtering and rendering agree on `kind`.
    """
    if limits.max_depth <= 0:
        # `maxDepth=0` is a real limit, not an empty tree: say so when something
        # exists below the root instead of reporting a complete search.
        if limits.report_depth_limit and directory_has_children(root, state):
            state.reasons.add(REASON_MAX_DEPTH)
        return

    exclude_globs = compile_globs(exclude)

    def walk(directory: Path, depth: int) -> Iterator[tuple[Path, str]]:
        remaining = state.entry_budget - state.visited
        if remaining <= 0:
            # Report the budget only when entries were really left unread here.
            if directory_has_children(directory, state):
                state.reasons.add(REASON_SCAN_BUDGET)
            return
        try:
            # Read at most the remaining budget plus one probe entry: a huge
            # directory costs bounded work and reports `scan_budget` instead of
            # exhausting memory, and the probe proves entries were left unread.
            children = list(itertools.islice(directory.iterdir(), remaining + 1))
        except OSError as exc:
            state.record_error(directory, exc)
            return

        children.sort(key=sort_key if sort_key is not None else (lambda child: child.name))
        entry_depth = depth + 1
        candidates: list[tuple[Path, str, bool]] = []
        budget_exhausted = False
        for child in children:
            # Charge every entry the scan looked at, excluded ones included: pruning
            # may not multiply the directory reads on disk beyond the budget.
            if not state.consume():
                budget_exhausted = True
                break
            kind = entry_kind(child)
            if is_excluded(child, root, exclude_globs):
                # Pruning a directory here means none of its descendants is visited.
                continue
            descend = False
            if kind == "dir":
                if entry_depth < limits.max_depth:
                    descend = True
                elif limits.report_depth_limit and directory_has_children(child, state):
                    # Report the depth limit only when something was left below it.
                    state.reasons.add(REASON_MAX_DEPTH)
            candidates.append((child, kind, descend))

        for child, kind, descend in candidates:
            yield child, kind
            if descend:
                yield from walk(child, entry_depth)

        if budget_exhausted:
            # Reached only when the caller still wants entries after the last one,
            # so a scan that already has what it needs reports no budget stop.
            state.reasons.add(REASON_SCAN_BUDGET)

    yield from walk(root, 0)


def collect_listing(
    root: Path,
    *,
    limits: ScanLimits,
    state: ScanState,
    matches: Callable[[Path, str], bool],
    render: Callable[[Path, str], str],
    exclude: tuple[str, ...] = (),
    sort_key: Callable[[Path], Any] | None = None,
) -> list[str]:
    """Render matching entries into output lines under every bounded limit.

    Once the result cap is full, discovering one further match is enough to prove
    truncation; the walk does not continue just to count the rest of the tree.
    """
    lines: list[str] = []
    used_bytes = 0
    for entry, kind in walk_bounded(root, limits=limits, state=state, exclude=exclude, sort_key=sort_key):
        if not matches(entry, kind):
            continue
        if len(lines) >= limits.max_results:
            state.reasons.add(REASON_MAX_RESULTS)
            break
        line = safe_text(render(entry, kind))
        # The budget is charged on the text that is actually emitted: a lone
        # surrogate costs one filesystem byte but becomes a six-byte `\udcff`
        # escape in the result, and counting only `os.fsencode` bytes could let the
        # rendered listing overshoot the advertised budget.
        cost = len(line.encode("utf-8")) + (1 if lines else 0)
        if used_bytes + cost > OUTPUT_BYTE_BUDGET:
            # Stop between complete entries: never emit a partial path or record.
            state.reasons.add(REASON_OUTPUT_BYTES)
            break
        lines.append(line)
        used_bytes += cost
    return lines


def iso_mtime(mtime: float) -> str:
    """Unambiguous UTC ISO 8601 timestamp for `ls long` output."""
    return datetime.fromtimestamp(mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def stopped_text(reasons: list[str], limits: ScanLimits, scan_budget: int) -> str:
    """Human-readable explanation of why the traversal stopped early."""
    parts: list[str] = []
    if REASON_MAX_RESULTS in reasons:
        parts.append(f"more matches exist beyond maxResults={limits.max_results}")
    if REASON_MAX_DEPTH in reasons:
        parts.append(f"entries deeper than maxDepth={limits.max_depth} were not visited")
    if REASON_SCAN_BUDGET in reasons:
        parts.append(f"the {scan_budget}-entry scan budget was exhausted")
    if REASON_OUTPUT_BYTES in reasons:
        parts.append(f"the {OUTPUT_BYTE_BUDGET}-byte output budget was reached")
    return "; ".join(parts)


def limits_payload(limits: ScanLimits) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "maxResults": limits.max_results,
        "maxDepth": limits.max_depth,
        "scanEntryBudget": SCAN_ENTRY_BUDGET,
        "outputBytes": OUTPUT_BYTE_BUDGET,
    }
    if limits.requested_max_results is not None:
        payload["requestedMaxResults"] = limits.requested_max_results
    if limits.requested_max_depth is not None:
        payload["requestedMaxDepth"] = limits.requested_max_depth
    return payload


def bounded_result(
    lines: list[str],
    state: ScanState,
    limits: ScanLimits,
    *,
    empty_text: str = "",
    hint: str = NARROWING_HINT,
    extra_details: dict[str, Any] | None = None,
) -> dict:
    """Assemble the shared tool result contract for a bounded listing."""
    reasons = [reason for reason in REASON_ORDER if reason in state.reasons]
    truncated = bool(reasons)
    scan_complete = not truncated and state.error_count == 0

    notes: list[str] = []
    if not lines and empty_text:
        notes.append(empty_text)
    if truncated:
        notes.append(
            f"[Truncated ({', '.join(reasons)}): {len(lines)} entries shown; "
            f"{stopped_text(reasons, limits, state.entry_budget)}. {hint}]"
        )
    if state.error_count:
        summary = "; ".join(f"{item['path']}: {item['error']}" for item in state.errors)
        hidden = state.error_count - len(state.errors)
        hidden_note = f"; {hidden} more unreadable path(s) not shown" if hidden > 0 else ""
        notes.append(f"[{state.error_count} unreadable path(s): {summary}{hidden_note}]")
    capped: list[str] = []
    if limits.requested_max_results is not None:
        capped.append(f"maxResults capped to {limits.max_results} (requested {limits.requested_max_results})")
    if limits.requested_max_depth is not None:
        capped.append(f"maxDepth capped to {limits.max_depth} (requested {limits.requested_max_depth})")
    if capped:
        notes.append("[Note: " + "; ".join(capped) + ".]")

    text = safe_text("\n".join([*lines, *notes]))
    details: dict[str, Any] = {
        "resultCount": len(lines),
        "truncated": truncated,
        "truncationReason": reasons[0] if reasons else None,
        "truncationReasons": reasons,
        "scanComplete": scan_complete,
        "scanErrors": list(state.errors),
        "scanErrorsTruncated": state.errors_truncated,
        "limits": limits_payload(limits),
    }
    if truncated:
        details["hint"] = hint
    if extra_details:
        details.update(extra_details)
    return {"content": [{"type": "text", "text": text}], "details": details}


def stat_entry(entry: Path) -> os.stat_result | None:
    """`lstat` an entry, or None when it cannot be read."""
    try:
        return os.stat(entry, follow_symlinks=False)
    except OSError:
        return None


def filemode(mode: int) -> str:
    return stat.filemode(mode)
