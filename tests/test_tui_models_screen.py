# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path

import pytest
from textual.widgets import Input

from one.core.agent_runtime_facade import AgentRuntimeFacade
from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
from one.core.tui_runtime_host import TUI_COMMANDS, TuiRuntimeHost
from one.modes.models_manager import ModelEditor, ModelsManager
from one.modes.tui_mode import TuiSessionView, _OneTextualApp
from tests.support.tui import _mk_app_session


async def _open(app, pilot) -> ModelsManager:
    app.action_show_models()
    await pilot.pause()
    screen = app.screen_stack[-1]
    assert isinstance(screen, ModelsManager)
    return screen


def _fill(editor: ModelEditor, *, model: str, url: str = "", key: str = "", provider: str | None = None) -> None:
    if provider:
        editor.query_one("#model-provider").value = provider
    editor.query_one("#model-id", Input).value = model
    editor.query_one("#model-url", Input).value = url
    editor.query_one("#model-api-key", Input).value = key


@pytest.mark.asyncio
async def test_models_action_opens_and_lists_entries(tmp_path: Path):
    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        assert screen._entries
        assert any(entry["id"] == "gpt-4.1" for entry in screen._entries)
        assert screen.query_one("#models-list").option_count > 0


@pytest.mark.asyncio
async def test_add_model_with_api_key_persists_without_echo(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await _open(app, pilot)
        app.screen._open_editor(None, provider="openai")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        _fill(editor, model="gpt-4.1-mini", key="sk-secret")
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        models = json.loads(session.model_registry._models_path.read_text())
        assert "sk-secret" not in json.dumps(models)
        assert any(item["id"] == "gpt-4.1-mini" for item in models["providers"]["openai"])
        assert session.model_registry.get_api_key_and_headers(
            session.model_registry.find("openai", "gpt-4.1-mini")
        )["apiKey"] == "sk-secret"


@pytest.mark.asyncio
async def test_edit_blank_key_keeps_and_remove_key_deletes(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        screen._open_editor(None, provider="openai")
        await pilot.pause()
        _fill(app.screen, model="gpt-4.2", key="sk-one")
        await pilot.click("#model-save")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ModelsManager)
        entry = next(e for e in screen._entries if e["id"] == "gpt-4.2")
        screen._open_editor(entry)
        await pilot.pause()
        _fill(app.screen, model="gpt-4.2", key="")
        await pilot.click("#model-save")
        await pilot.pause()
        assert session.model_registry.get_provider_auth_status("openai")["configured"] is True
        screen = app.screen
        entry = next(e for e in screen._entries if e["id"] == "gpt-4.2")
        screen._open_editor(entry)
        await pilot.pause()
        await pilot.click("#model-clear-key")
        await pilot.pause()
        assert session.model_registry.get_provider_auth_status("openai")["configured"] is False


@pytest.mark.asyncio
async def test_delete_requires_confirmation_and_hides_builtin(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        screen.query_one("#models-search", Input).value = "gpt-4o"
        await pilot.pause()
        await pilot.click("#models-delete")
        await pilot.pause()
        assert app.screen.__class__.__name__ == "_ConfirmDelete"
        await pilot.click("#confirm-delete-no")
        await pilot.pause()
        assert session.model_registry.find("openai", "gpt-4o") is not None
        await pilot.click("#models-delete")
        await pilot.pause()
        await pilot.click("#confirm-delete-yes")
        await pilot.pause()
        assert session.model_registry.find("openai", "gpt-4o") is None
        suppressed = [entry for entry in app.screen._filtered if entry["id"] == "gpt-4o"]
        assert suppressed and suppressed[0]["suppressed"] is True


@pytest.mark.asyncio
async def test_save_error_keeps_editor_open(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        session.model_registry._models_path.parent.mkdir(parents=True, exist_ok=True)
        session.model_registry._models_path.write_text("broken")
        screen._open_editor(None, provider="openai")
        await pilot.pause()
        _fill(app.screen, model="broken-entry")
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelEditor)
        assert "error" in str(app.screen.query_one("#model-editor-message").render()).lower() or \
            "malformed" in str(app.screen.query_one("#model-editor-message").render()).lower()


@pytest.mark.asyncio
async def test_streaming_blocks_editor(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        session._is_streaming = True
        screen._add()
        await pilot.pause()
        assert app.screen is screen
        assert "Wait" in str(screen.query_one("#models-message").render())
    session._is_streaming = False


@pytest.mark.asyncio
async def test_default_is_applied_from_list(tmp_path: Path):
    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        screen.query_one("#models-search", Input).value = "gpt-4o"
        await pilot.pause()
        screen._set_default()
        await pilot.pause()
        for _ in range(20):
            if session.settings_manager.get_default_model() == "gpt-4o":
                break
            await pilot.pause()
        assert session.settings_manager.get_default_model() == "gpt-4o"
        assert session.model.id == "gpt-4o"


@pytest.mark.asyncio
async def test_compact_layout_and_delete_blocks_current(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(60, 20)) as pilot:
        screen = await _open(app, pilot)
        screen.query_one("#models-search", Input).value = "gpt-4.1"
        await pilot.pause()
        screen._delete()
        await pilot.pause()
        assert app.screen is screen
        assert "Cannot delete" in str(screen.query_one("#models-message").render())


@pytest.mark.asyncio
async def test_detached_models_entries_and_save(tmp_path: Path):
    session = _mk_app_session(tmp_path)

    async def factory(_spec):
        return TuiRuntimeHost(type("S", (), {"session": session, "dispose": session.dispose})(), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "state")),
        factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    try:
        entries = await view.model_entries()
        assert any(entry["id"] == "gpt-4.1" for entry in entries)
        result = await view.ui(
            "models_save", provider="openai", model="gpt-4.1", url="", contextWindow=None,
            reasoning=True, inputImage=False, apiKey="", clearKey=False, makeDefault=False,
            defaultTemperature=None, defaultTopP=None, defaultTopK=None, supportedParameters=None,
            epoch=view.epoch,
        )
        assert result["ok"]
        default = await view.ui("models_default", provider="openai", model="gpt-4o", epoch=view.epoch)
        assert default["ok"], default
        assert session.settings_manager.get_default_model() == "gpt-4o"
        assert "models_entries" in TUI_COMMANDS
        app = _OneTextualApp(view)
        async with app.run_test(size=(100, 30)) as pilot:
            screen = await _open(app, pilot)
            assert any(entry["id"] == "gpt-4.1" for entry in screen._entries)
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_editing_disabled_entry_reenables_it(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        screen.query_one("#models-search", Input).value = "gpt-4o"
        await pilot.pause()
        await pilot.click("#models-delete")
        await pilot.pause()
        await pilot.click("#confirm-delete-yes")
        await pilot.pause()
        screen.query_one("#models-search", Input).value = "gpt-4o"
        await pilot.pause()
        assert screen._filtered and screen._filtered[0]["suppressed"] is True
        screen._edit()
        await pilot.pause()
        assert isinstance(app.screen, ModelEditor)
        assert app.screen.editing
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        assert session.model_registry.find("openai", "gpt-4o") is not None
        assert not any(entry["id"] == "gpt-4o" for entry in app.screen._filtered if entry["suppressed"])


@pytest.mark.asyncio
async def test_editor_saves_sampling_defaults_and_capability(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await _open(app, pilot)
        app.screen._open_editor(None, provider="openai")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        _fill(editor, model="gpt-4.1-mini")
        editor.query_one("#model-top-p", Input).value = "0.95"
        editor.query_one("#model-top-k", Input).value = "20"
        editor.query_one("#model-capability").value = "top_p,top_k"
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        models = json.loads(session.model_registry._models_path.read_text())
        entry = next(item for item in models["providers"]["openai"] if item["id"] == "gpt-4.1-mini")
        assert entry["defaultTopP"] == 0.95
        assert entry["defaultTopK"] == 20
        assert entry["supportedParameters"] == ["top_k", "top_p"]


@pytest.mark.asyncio
async def test_editor_rejects_invalid_top_p_and_stays_open(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await _open(app, pilot)
        app.screen._open_editor(None, provider="openai")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        _fill(editor, model="gpt-4.1-mini")
        editor.query_one("#model-top-p", Input).value = "2"
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelEditor)
        assert "top_p" in str(app.screen.query_one("#model-editor-message").render())
        assert not session.model_registry._models_path.exists()


@pytest.mark.asyncio
async def test_editor_prefills_and_clears_sampling_defaults(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    session.model_registry.upsert_model("openai", {
        "id": "gpt-4.1", "defaultTopP": 0.8, "defaultTopK": 12,
        "supportedParameters": ["top_p"],
    })
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        entry = next(item for item in screen._entries if item["id"] == "gpt-4.1")
        screen._open_editor(entry)
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        assert editor.query_one("#model-top-p", Input).value == "0.8"
        assert editor.query_one("#model-top-k", Input).value == "12"
        assert editor.query_one("#model-capability").value == "top_p"
        editor.query_one("#model-top-p", Input).value = ""
        editor.query_one("#model-top-k", Input).value = ""
        editor.query_one("#model-capability").value = "none"
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        models = json.loads(session.model_registry._models_path.read_text())
        entry = next(item for item in models["providers"]["openai"] if item["id"] == "gpt-4.1")
        assert "defaultTopP" not in entry
        assert "defaultTopK" not in entry
        assert "supportedParameters" not in entry


@pytest.mark.asyncio
async def test_editor_saves_temperature_default(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await _open(app, pilot)
        app.screen._open_editor(None, provider="openai")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        _fill(editor, model="gpt-4.1-mini")
        editor.query_one("#model-temperature", Input).value = "0.8"
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        models = json.loads(session.model_registry._models_path.read_text())
        entry = next(item for item in models["providers"]["openai"] if item["id"] == "gpt-4.1-mini")
        assert entry["defaultTemperature"] == 0.8


@pytest.mark.asyncio
async def test_editor_rejects_invalid_temperature_and_stays_open(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await _open(app, pilot)
        app.screen._open_editor(None, provider="openai")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        _fill(editor, model="gpt-4.1-mini")
        editor.query_one("#model-temperature", Input).value = "1.5"
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelEditor)
        assert "temperature" in str(app.screen.query_one("#model-editor-message").render()).lower()
        assert not session.model_registry._models_path.exists()


@pytest.mark.asyncio
async def test_editor_prefills_temperature_default(tmp_path: Path):
    session = _mk_app_session(tmp_path)
    session.model_registry.upsert_model("openai", {"id": "gpt-4.1", "defaultTemperature": 0.2})
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        screen = await _open(app, pilot)
        entry = next(item for item in screen._entries if item["id"] == "gpt-4.1")
        screen._open_editor(entry)
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, ModelEditor)
        assert editor.query_one("#model-temperature", Input).value == "0.2"
        editor.query_one("#model-temperature", Input).value = ""
        await pilot.click("#model-save")
        await pilot.pause()
        assert isinstance(app.screen, ModelsManager)
        models = json.loads(session.model_registry._models_path.read_text())
        entry = next(item for item in models["providers"]["openai"] if item["id"] == "gpt-4.1")
        assert "defaultTemperature" not in entry
