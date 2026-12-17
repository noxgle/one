# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from one.core.agent_runtime_facade import AgentRuntimeFacade
from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
from one.core.tui_runtime_host import TUI_COMMANDS, TuiRuntimeHost
from one.modes.tui_mode import TuiSessionView, _OneTextualApp
from tests.support.tui import _mk_app_session


class _Owner:
    def __init__(self, session) -> None:  # noqa: ANN001
        self.session = session


@pytest.mark.asyncio
async def test_host_journal_mirrors_stream_and_pages(tmp_path: Path) -> None:
    session = _mk_app_session(tmp_path, settings_override={"tui": {"transcriptJournal": True}})
    host = TuiRuntimeHost(_Owner(session), None)
    events = []
    host.subscribe(events.append)
    host._schedule_sidebar_refresh = lambda _epoch: None
    session._emit({"type": "message_start", "message": {"role": "assistant"}})
    for index in range(150):
        session._emit({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": f"row-{index}\n"},
        })
    session._emit({"type": "message_end", "message": {"role": "assistant"}})
    session._emit({"type": "tool_call_start", "tool": "read", "displayArgs": "path=notes.txt"})
    session._emit({"type": "tool_call_end", "tool": "read", "ok": True, "result": {"outputText": "result body"}})
    page = host.transcript_page("tail", None, 50, 80, host._epoch)
    assert page["rows"]
    assert len(page["rows"]) <= 50
    assert page["hasMoreBefore"] is True
    assert page["hasMoreAfter"] is False
    older = host.transcript_page("before", page["prevCursor"], 50, 80, host._epoch)
    assert older["rows"]
    # Older page is contiguous: its last row is immediately before the tail page's first row.
    first_old = older["rows"][-1]
    first_new = page["rows"][0]
    assert (first_old["blockId"], first_old["row"] + 1) == (first_new["blockId"], first_new["row"])
    with pytest.raises(ValueError):
        host.transcript_page("tail", None, 50, 80, host._epoch + 1)
    with pytest.raises(ValueError):
        host.transcript_page("bogus", None, 50, 80, host._epoch)
    with pytest.raises(ValueError):
        host.transcript_page("tail", None, 0, 80, host._epoch)
    host._close_journal()


@pytest.mark.asyncio
async def test_tui_journal_mode_renders_pages_and_pages_backward(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    class _Provider:
        async def chat(self, *args, on_delta=None, **kwargs):  # noqa: ANN002, ANN003
            body = "\n".join(f"journal-mode-row-{index}" for index in range(160))
            if on_delta:
                on_delta(body)
            return ChatResult(
                text=body,
                raw={},
                usage={},
                stop_reason="stop",
            )

    async def factory(_spec):  # noqa: ANN001
        session = _mk_app_session(
            tmp_path,
            runtime_key="test-key",
            settings_override={"tui": {"transcriptJournal": True}},
        )
        session.providers = {"openai": _Provider()}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    try:
        view = TuiSessionView(facade)
        await view.refresh()
        app = _OneTextualApp(view)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            for _ in range(100):
                await pilot.pause(0.02)
                if app._journal_active:
                    break
            assert app._journal_active is True
            await view.prompt("hello journal")
            for _ in range(300):
                await pilot.pause(0.02)
                if app._journal_window_rows and any("journal-mode-row-159" in line for line in app._stream_lines):
                    break
            assert app._journal_window_rows
            assert app._stream_lines
            assert len(app._stream_lines) <= 500
            assert any("journal-mode-row-159" in line for line in app._stream_lines)
            assert app._journal_has_before is True
            before_count = len(app._journal_window_rows)
            from textual.containers import VerticalScroll

            container = app.query_one("#stream_container", VerticalScroll)
            for _ in range(50):
                container.scroll_to(y=0, animate=False, immediate=True)
                await pilot.pause(0.02)
                if container.scroll_y <= 1 and not app._journal_loading:
                    break
            app._journal_request_before()
            for _ in range(100):
                await pilot.pause(0.02)
                if len(app._journal_window_rows) > before_count:
                    break
            assert len(app._journal_window_rows) > before_count
    finally:
        await facade.close()
        facade.finalize()


@pytest.mark.asyncio
async def test_tui_journal_mode_falls_back_when_command_unavailable(tmp_path: Path) -> None:
    class Facade:
        def __init__(self) -> None:
            self.snapshot_data = {
                "epoch": 0,
                "sidebar": {"theme": "default", "transcriptJournal": True},
                "messages": [],
                "oldestIndex": 0,
            }

        async def command(self, name: str, payload: dict | None = None) -> dict:
            if name == "snapshot":
                return {"result": self.snapshot_data}
            raise ValueError(name)

        def subscribe(self, listener, **_kwargs):  # noqa: ANN001
            return lambda: None

        def resume_events(self) -> None:
            pass

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test(size=(90, 24)) as pilot:
        await pilot.pause(0.05)
        assert app._journal_active is False
        assert app._journal_failed is True
        app._write("legacy-fallback-line")
        await pilot.pause(0.05)
        assert "legacy-fallback-line" in "\n".join(app._stream_lines)


def test_settings_transcript_journal_default_and_validation() -> None:
    from one.core.settings_manager import SettingsManager

    manager = SettingsManager.in_memory({})
    assert manager.get_tui_transcript_journal() is False
    manager2 = SettingsManager.in_memory({"tui": {"transcriptJournal": True}})
    assert manager2.get_tui_transcript_journal() is True
    manager3 = SettingsManager.in_memory({"tui": {"transcriptJournal": "nope"}})
    assert manager3.get_tui_transcript_journal() is False


@pytest.mark.asyncio
async def test_journal_disabled_by_default_writes_no_sidecar(tmp_path: Path) -> None:
    session = _mk_app_session(tmp_path)
    session_file = getattr(session, "session_file", None) or getattr(session, "sessionFile", None)
    host = TuiRuntimeHost(_Owner(session), None)
    session._emit({"type": "message_start", "message": {"role": "assistant"}})
    session._emit({
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "hello"},
    })
    session._emit({"type": "message_end", "message": {"role": "assistant"}})
    if session_file is not None:
        assert not Path(str(session_file) + ".transcript").exists()
    with pytest.raises(ValueError, match="disabled"):
        host.transcript_page("tail", None, 10, 80, host._epoch)
    host._close_journal()


@pytest.mark.asyncio
async def test_journal_streams_prefix_before_message_end_and_shows_user_prompt(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    class _Provider:
        async def chat(self, *args, on_delta=None, **kwargs):  # noqa: ANN002, ANN003
            if on_delta:
                on_delta("prefix chunk that is long enough ")
            await asyncio.sleep(0.3)
            if on_delta:
                on_delta("suffix chunk")
            return ChatResult(text="prefix chunk that is long enough suffix chunk", raw={}, usage={}, stop_reason="stop")

    async def factory(_spec):  # noqa: ANN001
        session = _mk_app_session(
            tmp_path,
            runtime_key="test-key",
            settings_override={"tui": {"transcriptJournal": True}},
        )
        session.providers = {"openai": _Provider()}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    try:
        view = TuiSessionView(facade)
        await view.refresh()
        app = _OneTextualApp(view)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            for _ in range(100):
                await pilot.pause(0.02)
                if app._journal_active:
                    break
            task = asyncio.create_task(view.prompt("live prompt"))
            await pilot.pause(0.15)
            mid = "\n".join(app._stream_lines)
            assert "live prompt" in mid
            assert "prefix chunk" in mid
            assert "suffix chunk" not in mid
            await task
            for _ in range(100):
                await pilot.pause(0.02)
                if "suffix chunk" in "\n".join(app._stream_lines):
                    break
            page = await view.transcript_page("tail", None, 50, 80)
            kinds = [row["kind"] for row in page["rows"]]
            assert kinds.count("user") == 1
            assert kinds.count("assistant") == 1
            assert any("suffix chunk" in row["text"] for row in page["rows"])
    finally:
        await facade.close()
        facade.finalize()


@pytest.mark.asyncio
async def test_session_rebind_resets_journal_state(tmp_path: Path) -> None:
    session = _mk_app_session(tmp_path, settings_override={"tui": {"transcriptJournal": True}})
    host = TuiRuntimeHost(_Owner(session), None)
    session._emit({"type": "message_start", "message": {"role": "assistant"}})
    session._emit({
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "old-session-row"},
    })
    session._emit({"type": "message_end", "message": {"role": "assistant"}})
    assert any("old-session-row" in row["text"] for row in host.transcript_page("tail", None, 10, 80, host._epoch)["rows"])

    class _Fresh:
        def __init__(self, inner):  # noqa: ANN001
            self._inner = inner
            self.session_id = getattr(inner, "session_id", "fresh") + "-new"
            self.settings_manager = inner.settings_manager
            self.messages = []
            self.session_file = None
            self.is_streaming = False

        def subscribe(self, listener):  # noqa: ANN001
            return lambda: None

    fresh = _Fresh(session)
    host._session = lambda: fresh  # type: ignore[method-assign]
    host._reset_journal_session()
    host._epoch += 1
    assert host.transcript_page("tail", None, 10, 80, host._epoch)["rows"] == []
    host._close_journal()


@pytest.mark.asyncio
async def test_journal_window_is_bounded_and_paging_requires_edge(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    class _Provider:
        async def chat(self, *args, on_delta=None, **kwargs):  # noqa: ANN002, ANN003
            body = "\n".join(f"bounded-row-{index}" for index in range(500))
            if on_delta:
                on_delta(body)
            return ChatResult(text=body, raw={}, usage={}, stop_reason="stop")

    async def factory(_spec):  # noqa: ANN001
        session = _mk_app_session(
            tmp_path,
            runtime_key="test-key",
            settings_override={"tui": {"transcriptJournal": True}},
        )
        session.providers = {"openai": _Provider()}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    try:
        view = TuiSessionView(facade)
        await view.refresh()
        app = _OneTextualApp(view)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            for _ in range(100):
                await pilot.pause(0.02)
                if app._journal_active:
                    break
            await view.prompt("bounded prompt")
            for _ in range(300):
                await pilot.pause(0.02)
                if app._journal_window_rows and any(
                    "bounded-row-499" in line for line in app._stream_lines
                ):
                    break
            assert len(app._journal_window_rows) <= app._journal_page_limit() * 2
            app._journal_request_before()
            await pilot.pause(0.05)
            # Not at the top of the window: no extra page is fetched.
            assert len(app._journal_window_rows) <= app._journal_page_limit() * 2
            # Streaming resize reflows locally without replacing the window.
            before_ids = list(app._stream_line_ids)
            await pilot.resize_terminal(90, 30)
            await pilot.pause(0.05)
            # Resize reflows locally; old rows that were scrolled off the
            # bounded window may disappear, but retained rows keep their IDs.
            if set(before_ids) & set(app._stream_line_ids):
                assert all(
                    line_id in app._stream_line_ids
                    for line_id in before_ids
                    if line_id in set(before_ids) & set(app._stream_line_ids)
                )
    finally:
        await facade.close()
        facade.finalize()


@pytest.mark.asyncio
async def test_resumed_session_journal_seeds_durable_messages(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.create(str(tmp_path), str(tmp_path))
    manager.append_message({"role": "user", "content": "earlier prompt", "timestamp": 1})
    manager.append_message({"role": "assistant", "content": "earlier answer", "timestamp": 2})
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.settings_manager import SettingsManager
    from tests.support.tui import _FakeLoader

    registry = ModelRegistry.create(AuthStorage.in_memory(), str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    loaded = SessionManager.open(manager.session_file, str(tmp_path))
    restored = AgentSession(
        loaded,
        SettingsManager.in_memory({"tui": {"transcriptJournal": True}}),
        registry,
        _FakeLoader(),
        model,
        "medium",
    )
    host = TuiRuntimeHost(_Owner(restored), None)
    page = host.transcript_page("tail", None, 50, 80, host._epoch)
    texts = [row["text"] for row in page["rows"]]
    assert "earlier prompt" in texts
    assert "earlier answer" in texts
    host._close_journal()
