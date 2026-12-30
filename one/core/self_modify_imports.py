"""Detect edits a session made to Python modules this process already imported (#123).

ONE edits its own repository from inside a live session.  Python caches every
imported module in ``sys.modules``, so editing a module that was already
imported does *not* re-exec it: the running session keeps the pre-edit module
object while the file on disk is already the new one.  A module imported for
the first time *after* such an edit resolves its imports against that stale
object and can fail with ``ImportError`` on code that is correct on disk and
correct in a fresh process.  Subagents and Task DAG children inherit the same
interpreter, so they die at import time before doing any work.

This module only observes.  It never reloads, re-executes, or mutates a module:
re-executing live core modules in place can leave inconsistent class state, so
that decision belongs to a human restarting the session.  Detection turns the
later ``ImportError`` into a named, actionable restart note instead of a
confusing crash, and keeps the fact as runtime evidence in the tool result.

The registry is process-scoped, like ``sys.modules`` itself: it records what
this interpreter has been told to edit, not what one AgentSession object did.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import ast
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

#: Warning code carried on the emitted ``warning`` event.
SELF_EDIT_STALE_MODULE_WARNING = "self_edit_stale_module"

#: Marker prefix of the note appended to the affected tool result.
SELF_EDIT_NOTE_PREFIX = "[stale-module]"

#: Bounded memory for the process registry and for reported name sets.
MAX_TRACKED_SELF_EDITS = 64
MAX_REPORTED_NAMES = 12
#: Files above this size are recorded without a name diff.
MAX_NAMED_DIFF_BYTES = 1024 * 1024

_IMPORT_FROM_MODULE_RE = re.compile(r"from ['\"]([A-Za-z_][\w.]*)['\"]")

_lock = threading.Lock()
_edited_py_files: OrderedDict[str, dict[str, Any]] = OrderedDict()
_cache_lock = threading.Lock()
#: Realpath -> module names, rebuilt when the module count changes.  Walking
#: every ``sys.modules`` entry resolves a path per edit, so the map is cached;
#: a same-count replacement of a module can only delay a warning, never invent
#: one, and detection stays observational either way.
_loaded_paths_cache: tuple[int, dict[str, list[str]]] | None = None


def _realpath(path: Any, cwd: str | None = None) -> str | None:
    """Resolve *path* to a real ``.py`` path, or ``None`` when it is not one."""
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        return None
    try:
        candidate = os.fspath(path)
        if not os.path.isabs(candidate) and cwd:
            candidate = os.path.join(cwd, candidate)
        resolved = os.path.realpath(candidate)
    except (OSError, TypeError, ValueError):
        return None
    if not resolved.lower().endswith(".py"):
        return None
    return resolved


def loaded_module_paths() -> dict[str, list[str]]:
    """Map real ``.py`` paths to the module names this process already imported.

    Reads a snapshot of the module names so a concurrent interpreter mutation
    cannot turn detection into a crash; a module whose lookup fails is skipped.
    """
    global _loaded_paths_cache
    try:
        module_count = len(sys.modules)
    except RuntimeError:
        return {}
    with _cache_lock:
        cache = _loaded_paths_cache
        if cache is not None and cache[0] == module_count:
            return dict(cache[1])
    paths: dict[str, list[str]] = {}
    try:
        names = list(sys.modules)
    except RuntimeError:
        return paths
    for name in names:
        module = sys.modules.get(name)
        if module is None:
            continue
        resolved = _realpath(getattr(module, "__file__", None))
        if resolved is None:
            continue
        paths.setdefault(resolved, []).append(name)
    with _cache_lock:
        _loaded_paths_cache = (len(sys.modules), paths)
    return dict(paths)


def imported_modules_for_path(path: Any, cwd: str | None = None) -> list[str]:
    """Module names already imported here whose source file is *path*."""
    resolved = _realpath(path, cwd)
    if resolved is None:
        return []
    return sorted(loaded_module_paths().get(resolved) or [])


def _target_names(target: ast.AST, names: list[str]) -> None:
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _target_names(element, names)


def _collect_statements(body: list[ast.stmt], names: list[str], depth: int) -> None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _target_names(target, names)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.append(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.append(alias.asname or alias.name)
        elif isinstance(node, ast.Try) and depth < 2:
            # Module-level try/except import blocks define real module names.
            _collect_statements(node.body, names, depth + 1)
            for handler in node.handlers:
                _collect_statements(handler.body, names, depth + 1)


def top_level_names(source: str) -> tuple[list[str], bool]:
    """Return the module-level names *source* defines and whether it parsed.

    The parsed flag is explicit so a syntax error is reported as "names could
    not be compared" rather than as "the module defines no names".
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return [], False
    names: list[str] = []
    _collect_statements(tree.body, names, 0)
    unique: list[str] = []
    seen: set[str] = set()
    for name in names:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return unique, True


def _module_source(resolved: str) -> str | None:
    """Read the on-disk source when it is small enough to compare by name."""
    try:
        if os.path.getsize(resolved) > MAX_NAMED_DIFF_BYTES:
            return None
        return Path(resolved).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _missing_names(disk_names: list[str], loaded: Any) -> list[str]:
    """Names the on-disk module defines but the loaded module object lacks."""
    try:
        loaded_names = set(dir(loaded))
    except Exception:  # noqa: BLE001 - a hostile module can raise from __dir__
        return []
    return [name for name in disk_names if name not in loaded_names]


def record_self_edit(paths: list[Any], cwd: str | None, *, tool: str = "") -> list[dict[str, Any]]:
    """Record edited Python files and report the ones this process already imported.

    Every ``.py`` path is remembered so a later ``ImportError`` can name it.
    Only already-imported modules produce a report entry:

    ``{"path", "module", "missingNames", "missingNameCount", "namesCompared"}``

    ``missingNames`` is the actionable set - a module imported later in this
    same process fails on exactly those names.
    """
    reports: list[dict[str, Any]] = []
    for raw in paths:
        resolved = _realpath(raw, cwd)
        if resolved is None:
            continue
        display = str(raw) if isinstance(raw, str) else os.fspath(raw)
        with _lock:
            existing = _edited_py_files.get(resolved)
            _edited_py_files[resolved] = {
                "path": display,
                "tool": tool,
                "at": time.time(),
                "editCount": (existing or {}).get("editCount", 0) + 1,
            }
            _edited_py_files.move_to_end(resolved)
            while len(_edited_py_files) > MAX_TRACKED_SELF_EDITS:
                _edited_py_files.popitem(last=False)
        for module_name in imported_modules_for_path(resolved):
            loaded = sys.modules.get(module_name)
            if loaded is None:
                continue
            source = _module_source(resolved)
            disk_names, parsed = (top_level_names(source) if source is not None else ([], False))
            missing = _missing_names(disk_names, loaded) if parsed else []
            reports.append({
                "path": display,
                "module": module_name,
                "missingNames": missing[:MAX_REPORTED_NAMES],
                "missingNameCount": len(missing),
                "namesCompared": parsed,
            })
            if missing:
                # Keep the names a later ImportError will trip on, so the hint
                # can name them even though the loaded module cannot.
                with _lock:
                    stored = _edited_py_files.get(resolved)
                    if stored is not None:
                        known = set(stored.get("missingNames") or ())
                        known.update(missing)
                        stored["missingNames"] = sorted(known)
    return reports


def render_stale_module_note(reports: list[dict[str, Any]]) -> str:
    """Render the bounded, actionable note appended to an affected tool result."""
    if not reports:
        return ""
    lines = [
        f"{SELF_EDIT_NOTE_PREFIX} {len(reports)} edited Python file(s) are modules this "
        "process already imported. Python caches imported modules, so this session still "
        "runs the pre-edit version of them; the file on disk is already the new one. No "
        "module was re-executed."
    ]
    for report in reports[:MAX_REPORTED_NAMES]:
        missing_count = int(report.get("missingNameCount") or 0)
        if missing_count:
            shown = ", ".join(str(name) for name in report.get("missingNames") or [])
            more = missing_count - len(report.get("missingNames") or [])
            suffix = f" (+{more} more)" if more > 0 else ""
            lines.append(
                f"- {report.get('path')} -> module '{report.get('module')}': defined on disk "
                f"but absent from the loaded module: {shown}{suffix}. A first import of "
                "another module that uses them in this same process fails with ImportError."
            )
        elif report.get("namesCompared"):
            lines.append(
                f"- {report.get('path')} -> module '{report.get('module')}': no new "
                "module-level name, but this session keeps running its pre-edit body."
            )
        else:
            lines.append(
                f"- {report.get('path')} -> module '{report.get('module')}': module-level "
                "names could not be compared; the loaded module is still the pre-edit one."
            )
    lines.append(
        "Restart the session (or run the change in a fresh process) before relying on the "
        "edited code; tools and subagents already running keep using the loaded version."
    )
    return "\n".join(lines)


def stale_import_hint(exc: BaseException) -> dict[str, Any] | None:
    """Explain an ``ImportError`` that a recorded self-edit can account for.

    Returns ``None`` unless the module the failure names was already imported
    here *and* this process was told to edit its file.  The hint never claims
    the edit caused the failure; it states the verified facts and the remedy.
    """
    if not isinstance(exc, ImportError):
        return None
    candidates: list[str] = []
    name = getattr(exc, "name", None)
    if isinstance(name, str) and name:
        candidates.append(name)
    # "cannot import name 'X' from 'mod' (path)" names the source module.
    candidates.extend(_IMPORT_FROM_MODULE_RE.findall(str(exc)))
    for module_name in dict.fromkeys(candidates):
        module = sys.modules.get(module_name)
        if module is None:
            continue
        resolved = _realpath(getattr(module, "__file__", None))
        if resolved is None:
            continue
        with _lock:
            record = _edited_py_files.get(resolved)
        if record is None:
            continue
        missing = sorted(set(record.get("missingNames") or ()))
        return {
            "module": module_name,
            "path": record.get("path"),
            "editedByTool": record.get("tool"),
            "hint": (
                f"{SELF_EDIT_NOTE_PREFIX} '{module_name}' ({record.get('path')}) was edited "
                f"by this process ({record.get('tool') or 'an earlier step'}) after it had "
                "already been imported. The interpreter still holds the pre-edit module, so "
                "this import resolves against the old version even though the file on disk "
                "is correct. Restart the session or use a fresh process; the on-disk code is "
                "not the cause."
            ),
            "missingNames": missing[:MAX_REPORTED_NAMES],
        }
    return None


def self_edit_records() -> list[dict[str, Any]]:
    """Process records of edited Python files, oldest first (diagnostics/tests)."""
    with _lock:
        return [
            {"path": record.get("path"), "tool": record.get("tool"), "editCount": record.get("editCount")}
            for record in _edited_py_files.values()
        ]


def reset_self_edit_registry() -> None:
    """Drop the process registry and the loaded-path cache (tests and diagnostics)."""
    global _loaded_paths_cache
    with _lock:
        _edited_py_files.clear()
    with _cache_lock:
        _loaded_paths_cache = None
