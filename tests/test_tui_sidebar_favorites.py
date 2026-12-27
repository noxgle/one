"""Issue #99: favorite models (settings, picker controls, sidebar Favorites panel).

The tests stay on the two sides of the runtime boundary: the host side proves the
sidebar DTO projection and the audited ``ui set_model_favorite`` operation, and the
renderer side proves the picker controls and the sidebar panel only ever *read* that
DTO.  No test writes favorites from the renderer while a detached session is live.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from one.core.agent_runtime_facade import AgentRuntimeFacade
from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager, model_identity, split_model_identity
from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
from one.core.tui_runtime_host import TUI_COMMANDS, TuiRuntimeHost
from one.core.types import ModelInfo
from one.modes.tui_mode import TuiSessionView, _OneTextualApp
from tests.support.tui import _FakeLoader, _mk_app_session

CURRENT = ("openai", "gpt-4.1")
OTHER = ("openai", "gpt-4.1-mini-0")
GHOST = ("ghost-provider", "ghost-model")


def _catalog(count: int = 4) -> list[ModelInfo]:
    """A pickable catalog that always contains the session's current model."""
    models = [ModelInfo("openai", "gpt-4.1", context_window=128_000, reasoning=True, input_image=True)]
    models += [ModelInfo("openai", f"gpt-4.1-mini-{index}", context_window=32_000 + index) for index in range(count)]
    return models


def _labels(listing) -> list[str]:
    return [str(option.prompt) for option in listing._options]


def _option_ids(listing) -> list[str | None]:
    return [option.id for option in listing._options]


def _favorites_of(listing) -> list[tuple[str, str]]:
    """Decoded identities of the sidebar rows, via the shared identity codec."""
    decoded = []
    for option_id in _option_ids(listing):
        # Only real rows carry an encoded identity; the empty-state hint is "fav:".
        if not option_id or not option_id.startswith("fav:") or "|" not in option_id:
            continue
        provider, separator, model_id = option_id[len("fav:"):].partition("|")
        assert separator and provider and model_id
        assert split_model_identity(model_identity(provider, model_id)) == (provider, model_id)
        decoded.append((provider, model_id))
    return decoded


async def _open_picker(app: _OneTextualApp, pilot):
    app.action_show_model_picker()
    await pilot.pause()
    picker = app.screen_stack[-1]
    assert picker.__class__.__name__ == "_ModelPicker"
    return picker


def _sidebar_widgets(app):
    from textual.containers import Vertical
    from textual.widgets import OptionList, Static

    return (
        app.query_one("#sidebar_column", Vertical),
        app.query_one("#sidebar", Static),
        app.query_one("#sidebar-favorites", OptionList),
    )


# ---------------------------------------------------------------------------
# Host side: sidebar DTO projection and the audited favorite operation
# ---------------------------------------------------------------------------


def _detached_facade(tmp_path: Path, favorites: list[str], holder: dict) -> AgentRuntimeFacade:
    catalog = _catalog()

    async def factory(_spec: RuntimeBootstrapSpec) -> TuiRuntimeHost:
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test-key")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        registry.get_available = lambda: catalog  # type: ignore[method-assign]
        settings = SettingsManager.in_memory({"favoriteModels": list(favorites)})
        session = AgentSession(
            SessionManager.in_memory(str(tmp_path)), settings, registry, _FakeLoader(),
            registry.find("openai", "gpt-4.1"), "medium",
        )
        holder["session"] = session
        return TuiRuntimeHost(type("Owner", (), {"session": session, "dispose": session.dispose})(), None)

    return AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory,
        command_allowlist=TUI_COMMANDS,
    )


@pytest.mark.asyncio
async def test_sidebar_dto_projects_stored_favorites_with_availability(tmp_path: Path) -> None:
    """Favorites are joined against the pickable catalog; unavailable ones stay visible."""
    holder: dict = {}
    facade = _detached_facade(tmp_path, [f"{GHOST[0]}/{GHOST[1]}", f"{OTHER[0]}/{OTHER[1]}"], holder)
    await facade.start()
    view = TuiSessionView(facade)
    try:
        await view.refresh()
        assert view.sidebar["favoriteModels"] == [
            {"provider": "ghost-provider", "id": "ghost-model", "available": False},
            {"provider": "openai", "id": "gpt-4.1-mini-0", "available": True},
        ]
        assert view.sidebar["favoriteModelsTruncated"] is False
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_sidebar_dto_caps_favorites_and_reports_truncation(tmp_path: Path) -> None:
    """A hand-written favorite list cannot inflate the bounded snapshot DTO."""
    holder: dict = {}
    many = [f"openai/favorite-{index:02d}" for index in range(24)]
    facade = _detached_facade(tmp_path, many, holder)
    await facade.start()
    view = TuiSessionView(facade)
    try:
        await view.refresh()
        assert len(view.sidebar["favoriteModels"]) == 12
        assert view.sidebar["favoriteModelsTruncated"] is True
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_set_model_favorite_operation_updates_dto_without_touching_default_model(tmp_path: Path) -> None:
    """``ui set_model_favorite`` mutates favorites, never ``defaultModel``."""
    holder: dict = {}
    facade = _detached_facade(tmp_path, [], holder)
    await facade.start()
    view = TuiSessionView(facade)
    try:
        await view.refresh()
        assert view.sidebar["favoriteModels"] == []

        result = await view.command(
            "ui", operation="set_model_favorite",
            payload={"provider": OTHER[0], "model": OTHER[1], "favorite": True},
        )
        assert result.get("error") in (None, "")
        assert view.sidebar["favoriteModels"] == [{"provider": "openai", "id": "gpt-4.1-mini-0", "available": True}]
        # Applying the same desired state again is idempotent (no duplicate row).
        await view.command(
            "ui", operation="set_model_favorite",
            payload={"provider": OTHER[0], "model": OTHER[1], "favorite": True},
        )
        assert view.sidebar["favoriteModels"] == [{"provider": "openai", "id": "gpt-4.1-mini-0", "available": True}]

        settings = holder["session"].settings_manager
        assert settings.get_favorite_models() == ["openai/gpt-4.1-mini-0"]
        assert settings.get_default_provider() != OTHER[0]
        assert settings.get_default_model() != OTHER[1]

        result = await view.command(
            "ui", operation="set_model_favorite",
            payload={"provider": OTHER[0], "model": OTHER[1], "favorite": False},
        )
        assert result.get("error") in (None, "")
        assert view.sidebar["favoriteModels"] == []
        assert settings.get_favorite_models() == []
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_favorite_operation_rejects_malformed_payloads(tmp_path: Path) -> None:
    """Unknown, missing, or wrongly-typed payload keys are rejected, not coerced."""
    holder: dict = {}
    facade = _detached_facade(tmp_path, [], holder)
    await facade.start()
    view = TuiSessionView(facade)
    try:
        await view.refresh()
        for payload in (
            {"provider": "openai", "model": "gpt-4.1"},
            {"provider": "openai", "model": "gpt-4.1", "favorite": "yes"},
            {"provider": "openai", "model": "gpt-4.1", "favorite": True, "save_default": False},
            {"provider": 7, "model": "gpt-4.1", "favorite": True},
        ):
            with pytest.raises(ValueError, match="invalid TUI operation payload"):
                await view.command("ui", operation="set_model_favorite", payload=payload)
            assert holder["session"].settings_manager.get_favorite_models() == []
    finally:
        await facade.close()
        assert facade.finalize()


# ---------------------------------------------------------------------------
# Renderer side: the sidebar Favorites panel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sidebar_favorites_rows_have_no_star_and_mark_the_current_model(tmp_path: Path) -> None:
    from textual.widgets import Static

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{CURRENT[0]}/{CURRENT[1]}", f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            _, sidebar, listing = _sidebar_widgets(app)
            labels = _labels(listing)
            assert labels == ["● openai/gpt-4.1", "  openai/gpt-4.1-mini-0"]
            # No star in the sidebar: the section header already names the panel, and the
            # rows contain nothing but favorites.  The picker list keeps ★.
            assert not any("★" in label for label in labels)
            assert _favorites_of(listing) == [("openai", "gpt-4.1"), ("openai", "gpt-4.1-mini-0")]
            assert not any(option.disabled for option in listing._options)
            # The Info block kept its sections and lost the shortcut list.
            content = str(app.query_one("#sidebar", Static).content)
            assert "Info" in content and "Keys" not in content


@pytest.mark.asyncio
async def test_sidebar_favorites_panel_empty_state_is_a_disabled_hint(tmp_path: Path) -> None:
    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            _, _, listing = _sidebar_widgets(app)
            assert _labels(listing) == ["none — mark one with Ctrl+K"]
            assert listing._options[0].disabled is True
            assert _favorites_of(listing) == []


@pytest.mark.asyncio
async def test_sidebar_favorites_panel_is_a_named_section_not_a_bare_rule(tmp_path: Path) -> None:
    """Acceptance: the panel carries a ``Favorites`` header like Info/MCP, above its rows."""
    from textual.widgets import Static

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(120, 48)) as pilot:
            await app._handle_command("/layout wide")
            await pilot.pause()
            column, _, listing = _sidebar_widgets(app)
            title = app.query_one("#sidebar_favorites_title", Static)
            assert column.styles.display == "block"
            assert "Favorites" in str(title.content)
            # A labelled header line, above the rows, inside the sidebar frame.
            assert title.region.y < listing.region.y
            assert column.region.x <= title.region.x
            assert listing.region.right <= column.region.right
            assert listing.region.bottom <= column.region.bottom
            rendered = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert "Favorites" in rendered
            # The removed shortcut block must not return as a separator-only block.
            assert "Keys" not in rendered and "Shift+Tab" not in rendered


@pytest.mark.asyncio
async def test_sidebar_favorites_panel_disables_favorites_without_provider_auth(tmp_path: Path) -> None:
    """An unavailable favorite is visible, star-marked, disabled, and never clickable."""
    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{GHOST[0]}/{GHOST[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            _, _, listing = _sidebar_widgets(app)
            assert _labels(listing) == ["  ghost-provider/ghost-model"]
            assert listing._options[0].disabled is True
            listing.highlighted = 0
            listing.action_select()
            await pilot.pause()
            assert (session.model.provider, session.model.id) == CURRENT


@pytest.mark.asyncio
async def test_sidebar_favorite_selection_changes_this_session_only(tmp_path: Path) -> None:
    """A row selection reuses the picker application path and never writes ``defaultModel``."""
    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{CURRENT[0]}/{CURRENT[1]}", f"{OTHER[0]}/{OTHER[1]}"]},
    )
    session.settings_manager.set_default_provider("openai")
    session.settings_manager.set_default_model("gpt-4.1")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            _, _, listing = _sidebar_widgets(app)
            assert _favorites_of(listing) == [("openai", "gpt-4.1"), ("openai", "gpt-4.1-mini-0")]
            listing.highlighted = 1
            listing.action_select()
            for _ in range(20):
                await pilot.pause(0.02)
                if (session.model.provider, session.model.id) == OTHER:
                    break
            assert (session.model.provider, session.model.id) == OTHER
            assert session.settings_manager.get_default_model() == "gpt-4.1"
            assert session.settings_manager.get_favorite_models() == [
                "openai/gpt-4.1",
                "openai/gpt-4.1-mini-0",
            ]
            # The panel re-paints with the ● marker on the now-current row.
            await pilot.pause()
            assert _labels(app.query_one("#sidebar-favorites")) == [
                "  openai/gpt-4.1",
                "● openai/gpt-4.1-mini-0",
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(120, 48), (80, 24)])
async def test_sidebar_favorite_panel_is_inside_the_sidebar_frame_at_both_sizes(tmp_path: Path, size: tuple[int, int]) -> None:
    from textual.widgets import OptionList

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{CURRENT[0]}/{CURRENT[1]}", f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=size) as pilot:
            await app._handle_command("/layout wide")
            await pilot.pause()
            column, sidebar, listing = _sidebar_widgets(app)
            assert column.styles.display != "none"
            assert listing in column.children
            assert column.styles.width.value == 42
            # The framed column is the sidebar; the list lives inside its content.
            assert listing.region.x >= column.region.x + 1
            assert listing.region.right <= column.region.right - 1
            assert listing.region.y >= sidebar.region.y
            assert listing.region.bottom <= column.region.bottom - 1
            assert column.region.bottom <= size[1]
            assert app.query_one("#main").region.height == column.region.height
            # Clicking must work without focus, and the panel must not join the Tab order.
            assert isinstance(listing, OptionList)
            assert listing.can_focus is False


@pytest.mark.asyncio
async def test_sidebar_favorite_panel_follows_the_compact_layout(tmp_path: Path) -> None:
    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            await app._handle_command("/layout wide")
            await pilot.pause()
            column, _, listing = _sidebar_widgets(app)
            assert column.styles.display != "none" and len(_labels(listing)) == 1
            await app._handle_command("/sidebar hide")
            await pilot.pause()
            assert column.styles.display == "none"
            assert app.query_one("#sidebar").styles.display == "none"
            assert listing.styles.display == "none"


@pytest.mark.asyncio
async def test_detached_sidebar_favorite_click_keeps_the_session_epoch(tmp_path: Path) -> None:
    """The runtime-boundary guard: a favorite click is one command, not a session swap."""
    holder: dict = {}
    facade = _detached_facade(tmp_path, [f"{OTHER[0]}/{OTHER[1]}"], holder)
    await facade.start()
    view = TuiSessionView(facade)
    app = _OneTextualApp(view)
    try:
        await view.refresh()
        async with app.run_test(size=(120, 48)) as pilot:
            await app._handle_command("/layout wide")
            await pilot.pause()
            epoch = view.epoch
            _, _, listing = _sidebar_widgets(app)
            assert _labels(listing) == ["  openai/gpt-4.1-mini-0"]
            listing.highlighted = 0
            listing.action_select()
            for _ in range(40):
                await pilot.pause(0.02)
                if view.model is not None and view.model.id == OTHER[1]:
                    break
            assert view.epoch == epoch
            assert (view.model.provider, view.model.id) == OTHER
            assert holder["session"].settings_manager.get_default_model() != OTHER[1]
            assert _labels(app.query_one("#sidebar-favorites")) == ["● openai/gpt-4.1-mini-0"]
    finally:
        await facade.close()
        assert facade.finalize()


# ---------------------------------------------------------------------------
# Renderer side: the model picker favorite controls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_picker_ctrl_f_marks_a_favorite_and_keeps_the_picker_open(tmp_path: Path) -> None:
    from textual.widgets import Checkbox, OptionList

    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            checkbox = picker.query_one("#model-picker-favorite", Checkbox)
            assert listing.highlighted == 0
            assert checkbox.value is False and checkbox.disabled is False
            await pilot.press("ctrl+f")
            for _ in range(20):
                await pilot.pause(0.02)
                if session.settings_manager.get_favorite_models():
                    break
            assert app.screen_stack[-1] is picker
            assert session.settings_manager.get_favorite_models() == ["openai/gpt-4.1"]
            assert "★" in _labels(listing)[0]
            assert checkbox.value is True
            # The sidebar panel got the row without reopening anything.
            assert _labels(app.query_one("#sidebar-favorites")) == ["● openai/gpt-4.1"]
            await pilot.press("ctrl+f")
            for _ in range(20):
                await pilot.pause(0.02)
                if not session.settings_manager.get_favorite_models():
                    break
            assert session.settings_manager.get_favorite_models() == []
            assert "★" not in _labels(listing)[0]
            assert app.query_one("#sidebar-favorites")._options[0].disabled is True


@pytest.mark.asyncio
async def test_picker_checkbox_space_toggles_and_tracks_the_highlighted_row(tmp_path: Path) -> None:
    from textual.widgets import Checkbox, OptionList

    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            checkbox = picker.query_one("#model-picker-favorite", Checkbox)
            checkbox.focus()
            await pilot.press("space")
            for _ in range(20):
                await pilot.pause(0.02)
                if session.settings_manager.get_favorite_models():
                    break
            assert session.settings_manager.get_favorite_models() == ["openai/gpt-4.1"]
            assert app.screen_stack[-1] is picker

            listing.focus()
            await pilot.press("down")
            await pilot.pause()
            assert listing.highlighted == 1
            assert checkbox.value is False
            await pilot.press("ctrl+f")
            for _ in range(20):
                await pilot.pause(0.02)
                if len(session.settings_manager.get_favorite_models()) == 2:
                    break
            assert session.settings_manager.get_favorite_models() == ["openai/gpt-4.1", "openai/gpt-4.1-mini-0"]
            # Navigating back re-syncs the checkbox to the stored row state.
            await pilot.press("up")
            await pilot.pause()
            assert checkbox.value is True


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(100, 30), (80, 24), (60, 20)])
async def test_picker_favorite_controls_are_labelled_and_in_line(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    """Acceptance: both favorite controls look like the picker buttons.

    A ``height: 1`` checkbox keeps the ToggleButton tall border and renders an empty
    box with no label, out of line with the neighbouring controls; the default
    ``▐X▌`` state glyph then reads as stray ``X`` characters.  The controls are
    therefore drawn with the buttons' round border in the buttons' band, with the
    state shown by border/label color instead of a glyph.
    """
    from textual.widgets import Checkbox, Input, Select

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=size) as pilot:
            picker = await _open_picker(app, pilot)
            search = picker.query_one("#model-picker-search", Input)
            provider = picker.query_one("#model-picker-provider", Select)
            toggle = picker.query_one("#model-picker-favorites-only", Checkbox)
            favorite = picker.query_one("#model-picker-favorite", Checkbox)
            buttons = [picker.query_one(f"#model-picker-{name}") for name in ("session", "default", "cancel")]

            # Filter row: one band, search then provider then the favorites filter.
            assert toggle.region.y == search.region.y == provider.region.y
            assert toggle.region.height == search.region.height
            assert search.region.right <= provider.region.x < toggle.region.x
            # Action row: the Favorite control shares the buttons' band.
            assert favorite.region.y == min(button.region.y for button in buttons)
            assert favorite.region.height == max(button.region.height for button in buttons)
            for button in buttons:
                assert button.region.y == favorite.region.y

            # Labels are drawn; neither control collapses into an empty box.
            assert any("Favorites only" in toggle.render_line(row).text for row in range(toggle.region.height))
            assert any("Favorite" in favorite.render_line(row).text for row in range(favorite.region.height))
            frame = "\n".join(strip.text for strip in picker._compositor.render_strips())
            assert "Favorites only" in frame and "Favorite" in frame

            # Same border style as the buttons, so they read as buttons, not checkboxes.
            for control in (toggle, favorite):
                assert control.styles.border_top[0] == "round"
                assert control.styles.border_bottom[0] == "round"
            assert toggle.styles.border_top[1] == picker.query_one("#model-picker-default").styles.border_top[1]

            # No ToggleButton state glyph anywhere in the picker.
            assert "▐" not in frame and "▌" not in frame

            # The state is still readable and toggling still works.
            assert toggle.value is False
            assert "-on" not in toggle.classes
            await pilot.click("#model-picker-favorites-only")
            await pilot.pause()
            assert toggle.value is True
            assert "-on" in toggle.classes
            on_frame = "\n".join(strip.text for strip in picker._compositor.render_strips())
            assert "Favorites only" in on_frame
            assert toggle.styles.border_top[1] != picker.query_one("#model-picker-default").styles.border_top[1]


@pytest.mark.asyncio
async def test_picker_favorites_only_checkbox_filters_and_restores(tmp_path: Path) -> None:
    from textual.widgets import Checkbox, OptionList

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": ["openai/gpt-4.1-mini-1", "ghost-provider/ghost-model"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            full = _labels(listing)
            assert len(full) == len(_catalog()) + 1  # + the ⚠ favorite absent from the catalog
            toggle = picker.query_one("#model-picker-favorites-only", Checkbox)
            await pilot.click("#model-picker-favorites-only")
            await pilot.pause()
            assert toggle.value is True
            filtered = _labels(listing)
            # Catalog rows keep their order first; the ⚠ favorite row is appended.
            assert filtered == ["  ★ openai/gpt-4.1-mini-1", "  ★ ⚠ ghost-provider/ghost-model"]
            assert "openai/gpt-4.1-mini-0" not in " ".join(filtered)
            assert "  ★ openai/gpt-4.1\n" not in "\n".join(filtered) + "\n"
            assert picker.query_one("#model-picker-favorite", Checkbox).disabled is False
            await pilot.click("#model-picker-favorites-only")
            await pilot.pause()
            assert _labels(listing) == full


@pytest.mark.asyncio
async def test_unauthenticated_favorite_keeps_a_row_and_can_be_unmarked(tmp_path: Path) -> None:
    """Acceptance: the row survives, shows ⚠, keeps the checkbox, and Ctrl+F removes it."""
    from textual.widgets import Checkbox, OptionList

    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": ["ghost-provider/ghost-model"]},
    )
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            labels = _labels(listing)
            index = next(i for i, label in enumerate(labels) if "ghost-model" in label)
            assert "★" in labels[index] and "⚠" in labels[index]
            listing.highlighted = index
            picker._render_details()
            assert "no authenticated provider entry" in str(picker.query_one("#model-picker-details").content)
            checkbox = picker.query_one("#model-picker-favorite", Checkbox)
            assert checkbox.value is True and checkbox.disabled is False

            # Selecting the unavailable row cannot switch to it; the reason is stated.
            listing.action_select()
            await pilot.pause()
            assert (session.model.provider, session.model.id) == CURRENT
            assert "not available right now" in str(picker.query_one("#model-picker-error").content)
            assert app.screen_stack[-1] is picker

            await pilot.press("ctrl+f")
            for _ in range(20):
                await pilot.pause(0.02)
                if not session.settings_manager.get_favorite_models():
                    break
            assert session.settings_manager.get_favorite_models() == []
            assert not any("ghost-model" in label for label in _labels(listing))


@pytest.mark.asyncio
async def test_picker_rejects_favoriting_a_placeholder_row(tmp_path: Path) -> None:
    """A local-server placeholder describes a server, not a pickable model."""
    from textual.widgets import Checkbox, OptionList

    placeholder = ModelInfo("ollama", "local", metadata_source="runtime-placeholder")
    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=[placeholder, *_catalog()]):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            labels = _labels(listing)
            index = next(i for i, label in enumerate(labels) if label.endswith("ollama/local"))
            listing.highlighted = index
            picker._render_details()
            checkbox = picker.query_one("#model-picker-favorite", Checkbox)
            assert checkbox.value is False and checkbox.disabled is True
            await pilot.press("ctrl+f")
            await pilot.pause()
            assert session.settings_manager.get_favorite_models() == []
            assert "Favorite not saved" in str(picker.query_one("#model-picker-error").content)
            assert app.screen_stack[-1] is picker


@pytest.mark.asyncio
async def test_favorite_toggle_is_not_blocked_while_a_response_is_streaming(tmp_path: Path) -> None:
    """Marking a favorite is a settings change, so Ctrl+F keeps working mid-response."""
    from textual.widgets import OptionList

    session = _mk_app_session(tmp_path, runtime_key="dummy")
    app = _OneTextualApp(session)
    with patch.object(session.model_registry, "get_available", return_value=_catalog()):
        async with app.run_test(size=(100, 30)) as pilot:
            picker = await _open_picker(app, pilot)
            listing = picker.query_one("#model-picker-list", OptionList)
            session._is_streaming = True  # the response started while the picker was open
            await pilot.press("ctrl+f")
            for _ in range(20):
                await pilot.pause(0.02)
                if session.settings_manager.get_favorite_models():
                    break
            session._is_streaming = False
            assert session.settings_manager.get_favorite_models() == ["openai/gpt-4.1"]
            assert app.screen_stack[-1] is picker
            assert "★" in _labels(listing)[0]


@pytest.mark.asyncio
async def test_sidebar_favorite_click_is_refused_while_a_response_is_streaming(tmp_path: Path) -> None:
    """A sidebar row is a model change, so streaming blocks it with an actionable reason."""
    session = _mk_app_session(
        tmp_path, runtime_key="dummy",
        settings_override={"favoriteModels": [f"{OTHER[0]}/{OTHER[1]}"]},
    )
    app = _OneTextualApp(session)
    notices: list[str] = []
    original_write = app._write

    def recording_write(text: str, kind: str = "info") -> None:
        notices.append(f"{kind}: {text}")
        return original_write(text, kind)

    with patch.object(session.model_registry, "get_available", return_value=_catalog()), patch.object(app, "_write", recording_write):
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            _, _, listing = _sidebar_widgets(app)
            assert _labels(listing) == ["  openai/gpt-4.1-mini-0"]
            session._is_streaming = True
            listing.highlighted = 0
            listing.action_select()
            await pilot.pause(0.2)
            session._is_streaming = False
            assert (session.model.provider, session.model.id) == CURRENT
            assert any("streaming" in line for line in notices)
            assert session.settings_manager.get_favorite_models() == ["openai/gpt-4.1-mini-0"]
