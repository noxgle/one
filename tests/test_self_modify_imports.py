"""Self-edit stale-module detection (#123): a live session editing an already
imported Python module keeps running the pre-edit object, so a later import can
fail on code that is correct on disk.

Offline, no provider calls, no sleeps.  The package fixture reproduces the exact
incident shape from the issue: module ``pkg.a`` is imported first, edited after,
and ``pkg.b`` - imported for the first time *after* the edit - fails on a name
the on-disk file already defines.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

import one.core.agent_session as agent_module
import one.core.self_modify_imports as smi
from one.core.agent_runtime_facade import _event_projection
from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.tools.apply_patch import patch_section_paths


class _Loader:
    def get_system_prompt(self, **_: object) -> str:
        return "test"


def _agent(cwd: str, tools: list[str]) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("chatgpt", "test")
    registry = ModelRegistry.create(auth)
    model = registry.find("chatgpt", "gpt-6.2-sol")
    assert model is not None
    return AgentSession(
        SessionManager.in_memory(cwd),
        SettingsManager.in_memory({"tools": {"maxSteps": 2}}),
        registry,
        _Loader(),
        model,
        "off",
        tools=tools,
    )


@pytest.fixture(autouse=True)
def _isolated_registry() -> Any:
    """The registry and its loaded-path cache are process-wide; keep tests independent."""
    smi.reset_self_edit_registry()
    yield
    smi.reset_self_edit_registry()


@pytest.fixture
def imported_package(tmp_path: Path) -> Path:
    """Build the issue's pkg/a.py + pkg/b.py and import ``pkg.a`` *before* any edit."""
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "a.py").write_text('"""Module a."""\nLITERAL = 1\n', encoding="utf-8")
    (package / "b.py").write_text("from .a import CONST\n", encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        import pkg.a  # noqa: F401  - cached here, exactly as in a live session

        yield package
    finally:
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))
        for name in ("pkg", "pkg.a", "pkg.b"):
            sys.modules.pop(name, None)


def _notes(result: dict[str, Any]) -> list[str]:
    return [
        block.get("text", "")
        for block in result.get("content") or []
        if smi.SELF_EDIT_NOTE_PREFIX in block.get("text", "")
    ]


# ── Detection ────────────────────────────────────────────────────────────────


def test_record_self_edit_names_the_imported_module_and_the_new_names(imported_package: Path) -> None:
    (imported_package / "a.py").write_text(
        '"""Module a."""\nLITERAL = 1\nCONST = 8 * 1024 * 1024\n', encoding="utf-8"
    )
    reports = smi.record_self_edit(["pkg/a.py"], str(imported_package.parent), tool="edit")

    assert reports == [{
        "path": "pkg/a.py",
        "module": "pkg.a",
        "missingNames": ["CONST"],
        "missingNameCount": 1,
        "namesCompared": True,
    }]
    assert not hasattr(sys.modules["pkg.a"], "CONST")
    assert "CONST" in (imported_package / "a.py").read_text(encoding="utf-8")


def test_record_self_edit_is_silent_for_paths_that_were_never_imported(imported_package: Path) -> None:
    (imported_package / "c.py").write_text("NEW = 1\n", encoding="utf-8")

    assert smi.record_self_edit(["pkg/c.py"], str(imported_package.parent), tool="write") == []
    # Recording still happened, so a later ImportError on it can be explained.
    assert smi.self_edit_records() == [{"path": "pkg/c.py", "tool": "write", "editCount": 1}]


def test_record_self_edit_ignores_non_python_paths(imported_package: Path) -> None:
    (imported_package / "notes.txt").write_text("plain text\n", encoding="utf-8")

    assert smi.record_self_edit(["pkg/notes.txt"], str(imported_package.parent), tool="write") == []
    assert smi.self_edit_records() == []


def test_record_self_edit_accumulates_repeated_edits_of_one_module(imported_package: Path) -> None:
    for _ in range(3):
        smi.record_self_edit(["pkg/a.py"], str(imported_package.parent), tool="edit")

    assert smi.self_edit_records() == [{"path": "pkg/a.py", "tool": "edit", "editCount": 3}]


def test_registry_is_bounded(imported_package: Path) -> None:
    root = imported_package.parent
    paths = [f"pkg/mod{i}.py" for i in range(smi.MAX_TRACKED_SELF_EDITS + 25)]
    for path in paths:
        (root / path).write_text("X = 1\n", encoding="utf-8")
        smi.record_self_edit([path], str(root), tool="write")

    records = smi.self_edit_records()
    assert len(records) == smi.MAX_TRACKED_SELF_EDITS
    # Oldest records are dropped; the newest edit is always retained.
    assert records[0]["path"] == f"pkg/mod{25}.py"
    assert records[-1]["path"] == paths[-1]


def test_top_level_names_reports_unparseable_source_instead_of_no_names() -> None:
    names, parsed = smi.top_level_names("def broken(:\n")
    assert names == [] and parsed is False

    names, parsed = smi.top_level_names(
        "import os\nimport sys as system\nfrom pathlib import Path\n"
        "CONST, OTHER = 1, 2\nANN: int = 3\n"
        "class Thing:\n    pass\n\n"
        "def helper() -> None:\n    inner = 'not module level'\n"
    )
    assert parsed is True
    assert names == ["os", "system", "Path", "CONST", "OTHER", "ANN", "Thing", "helper"]


def test_imported_modules_for_path_resolves_relative_and_absolute_paths(imported_package: Path) -> None:
    root = str(imported_package.parent)
    assert smi.imported_modules_for_path("pkg/a.py", root) == ["pkg.a"]
    assert smi.imported_modules_for_path(str(imported_package / "a.py"), root) == ["pkg.a"]
    assert smi.imported_modules_for_path("pkg/never.py", root) == []
    assert smi.imported_modules_for_path("", root) == []
    assert smi.imported_modules_for_path(None, root) == []


# ── The failure mode and its explanation ─────────────────────────────────────


def test_fresh_import_after_the_edit_fails_and_the_hint_explains_it(imported_package: Path) -> None:
    (imported_package / "a.py").write_text(
        '"""Module a."""\nLITERAL = 1\nCONST = 8 * 1024 * 1024\n', encoding="utf-8"
    )
    smi.record_self_edit(["pkg/a.py"], str(imported_package.parent), tool="edit")

    with pytest.raises(ImportError) as raised:
        import pkg.b  # noqa: F401  - first import happens after the edit

    assert "cannot import name 'CONST' from 'pkg.a'" in str(raised.value)

    hint = smi.stale_import_hint(raised.value)
    assert hint is not None
    assert hint["module"] == "pkg.a"
    assert hint["editedByTool"] == "edit"
    assert hint["missingNames"] == ["CONST"]
    assert "[stale-module]" in hint["hint"]
    assert "Restart the session" in hint["hint"]
    # The remedy is a restart, not an edit to a file that is already correct.
    assert "the on-disk code is not the cause" in hint["hint"]


def test_hint_is_none_for_an_unrelated_import_failure() -> None:
    with pytest.raises(ImportError) as raised:
        from json import DefinitelyNotAnAttribute  # noqa: F401

    assert smi.stale_import_hint(raised.value) is None


def test_hint_is_none_when_the_module_was_never_edited(imported_package: Path) -> None:
    with pytest.raises(ImportError) as raised:
        import pkg.b  # noqa: F401

    assert "cannot import name 'CONST'" in str(raised.value)
    assert smi.stale_import_hint(raised.value) is None


def test_hint_ignores_non_import_errors() -> None:
    assert smi.stale_import_hint(ValueError("nope")) is None
    assert smi.stale_import_hint(RuntimeError("nope")) is None


# ── Note rendering ───────────────────────────────────────────────────────────


def test_note_names_missing_names_and_the_restart_remedy() -> None:
    note = smi.render_stale_module_note([{
        "path": "one/tools/read.py",
        "module": "one.tools.read",
        "missingNames": ["MAX_READ_SNAPSHOT_BYTES"],
        "missingNameCount": 1,
        "namesCompared": True,
    }])
    assert note.startswith(smi.SELF_EDIT_NOTE_PREFIX)
    assert "one.tools.read" in note
    assert "MAX_READ_SNAPSHOT_BYTES" in note
    assert "No module was re-executed." in note
    assert "Restart the session" in note
    assert smi.render_stale_module_note([]) == ""


def test_note_bounds_long_name_lists_and_reports_uncomparable_modules() -> None:
    many = {"path": "many.py", "module": "many", "missingNames": [f"N{i}" for i in range(smi.MAX_REPORTED_NAMES)],
            "missingNameCount": smi.MAX_REPORTED_NAMES + 7, "namesCompared": True}
    unparsed = {"path": "big.py", "module": "big", "missingNames": [], "missingNameCount": 0, "namesCompared": False}
    note = smi.render_stale_module_note([many, unparsed])

    assert "(+7 more)" in note
    assert "could not be compared" in note


# ── Wiring through the edit tools ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_edit_appends_the_stale_module_note_and_warns(tmp_path: Path, imported_package: Path) -> None:
    agent = _agent(str(tmp_path), ["edit"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent._execute_tool_by_name("edit", {
        "path": "pkg/a.py",
        "edits": [{"oldString": "LITERAL = 1\n", "newString": "LITERAL = 1\nCONST = 8 * 1024 * 1024\n"}],
    })

    notes = _notes(result)
    assert len(notes) == 1
    assert "pkg.a" in notes[0] and "CONST" in notes[0]
    # The tool's own success text and diff survive untouched.
    assert result["content"][0]["text"].startswith("Successfully replaced 1 block(s)")
    # The inserted line is the third one of the edited module.
    assert result["details"]["firstChangedLine"] == 3
    assert result["details"]["staleSelfEdits"][0]["missingNames"] == ["CONST"]
    warnings = [e for e in events if e.get("warning") == smi.SELF_EDIT_STALE_MODULE_WARNING]
    assert len(warnings) == 1
    assert warnings[0]["tool"] == "edit"
    assert warnings[0]["count"] == 1


@pytest.mark.asyncio
async def test_write_of_a_python_file_that_was_never_imported_adds_no_note(tmp_path: Path) -> None:
    agent = _agent(str(tmp_path), ["write"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent._execute_tool_by_name("write", {"path": "fresh_module.py", "content": "VALUE = 1\n"})

    assert _notes(result) == []
    assert "staleSelfEdits" not in (result.get("details") or {})
    assert not [e for e in events if e.get("warning") == smi.SELF_EDIT_STALE_MODULE_WARNING]


@pytest.mark.asyncio
async def test_apply_patch_names_an_imported_module_even_without_new_names(
    tmp_path: Path, imported_package: Path
) -> None:
    agent = _agent(str(tmp_path), ["apply_patch"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    patch = (
        "*** Begin Patch\n*** Update File: pkg/a.py\n@@\n-\"\"\"Module a.\"\"\"\n+\"\"\"Module a (edited).\"\"\"\n"
        " LITERAL = 1\n*** End Patch\n"
    )

    result = await agent._execute_tool_by_name("apply_patch", {"patchText": patch})

    notes = _notes(result)
    assert len(notes) == 1
    assert "no new module-level name" in notes[0]
    assert result["content"][0]["text"].startswith("Success. Updated the following files:")
    assert result["details"]["staleSelfEdits"][0]["module"] == "pkg.a"
    assert [e for e in events if e.get("warning") == smi.SELF_EDIT_STALE_MODULE_WARNING]


@pytest.mark.asyncio
async def test_detection_never_breaks_the_edit_that_triggered_it(
    tmp_path: Path, imported_package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_args: object, **_kwargs: object) -> list[dict[str, Any]]:
        raise RuntimeError("detection is broken")

    monkeypatch.setattr(agent_module, "record_self_edit", explode)
    agent = _agent(str(tmp_path), ["edit"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent._execute_tool_by_name("edit", {
        "path": "pkg/a.py",
        "edits": [{"oldString": "LITERAL = 1\n", "newString": "LITERAL = 1\nCONST = 2\n"}],
    })

    assert result["content"][0]["text"].startswith("Successfully replaced 1 block(s)")
    assert len(result["content"]) == 1
    assert "staleSelfEdits" not in (result.get("details") or {})
    assert not [e for e in events if e.get("warning") == smi.SELF_EDIT_STALE_MODULE_WARNING]
    # The edit itself is still on disk.
    assert "CONST = 2" in (imported_package / "a.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_import_error_from_a_tool_call_is_explained_in_the_tool_error(
    tmp_path: Path, imported_package: Path
) -> None:
    """The incident itself: a lazy import inside a tool path hits the stale module."""
    agent = _agent(str(tmp_path), ["edit"])
    await agent._execute_tool_by_name("edit", {
        "path": "pkg/a.py",
        "edits": [{"oldString": "LITERAL = 1\n", "newString": "LITERAL = 1\nCONST = 8 * 1024 * 1024\n"}],
    })

    async def lazy_tool(*_args: object, **_kwargs: object) -> dict[str, Any]:
        import pkg.b  # noqa: F401  - imported for the first time, after the edit

        return {"content": [{"type": "text", "text": "unused"}], "details": None}

    agent._execute_tool_by_name = lazy_tool  # type: ignore[method-assign]
    payload = await agent._run_tool_call("edit", {"path": "pkg/a.py"})

    assert payload["ok"] is False
    assert payload["errorType"] == "ImportError"
    assert "cannot import name 'CONST'" in payload["error"]
    assert "[stale-module]" in payload["error"]
    assert payload["details"]["staleSelfEdit"]["module"] == "pkg.a"
    assert payload["details"]["staleSelfEdit"]["missingNames"] == ["CONST"]

    message = agent.messages[-1]
    assert message["role"] == "toolResult"
    assert "staleSelfEdit" in str(message["content"])


def test_stale_module_warning_crosses_the_runtime_boundary_allowlisted() -> None:
    projected = _event_projection({
        "type": "warning",
        "warning": smi.SELF_EDIT_STALE_MODULE_WARNING,
        "tool": "edit",
        "reason": "already_imported",
        "count": 1,
        "message": (
            "1 edited Python file(s) are modules this process already imported; "
            "restart the session to run the edited code"
        ),
    })
    assert projected["type"] == "warning"
    assert projected["warning"] == smi.SELF_EDIT_STALE_MODULE_WARNING
    assert projected["tool"] == "edit"
    assert projected["count"] == 1
    # Issue #130: the human sentence crosses too; `reason` is only a label.
    assert projected["message"].startswith("1 edited Python file(s)")
    assert projected["reason"] == "already_imported"


# ── apply_patch path extraction used by detection ────────────────────────────


def test_patch_section_paths_lists_named_files_without_touching_them(tmp_path: Path) -> None:
    patch = (
        "*** Begin Patch\n*** Update File: target_pkg/read.py\n@@\n-x\n+y\n"
        "*** Add File: target_pkg/new.py\n+ok\n*** Delete File: target_pkg/gone.txt\n"
        "*** Update File: target_pkg/moved.py\n*** Move to: target_pkg/moved2.py\n@@\n-a\n+b\n*** End Patch\n"
    )
    assert patch_section_paths(patch) == [
        "target_pkg/read.py", "target_pkg/new.py", "target_pkg/gone.txt",
        "target_pkg/moved.py", "target_pkg/moved2.py",
    ]
    # The helper only reads the patch text: it never creates or opens a file.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("patch_text", [None, "", "not a patch", 7])
def test_patch_section_paths_is_total(patch_text: object) -> None:
    assert patch_section_paths(patch_text) == []  # type: ignore[arg-type]
