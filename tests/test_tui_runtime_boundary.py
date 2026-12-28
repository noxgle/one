# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from one.core.agent_runtime_facade import AgentRuntimeFacade
from one.core.session_manager import SessionManager
from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
from one.core.tui_runtime_host import TUI_COMMANDS, TuiBootstrap, TuiRuntimeHost, create_tui_runtime
from one.modes.tui_mode import TuiSessionView, build_sidebar_snapshot


class _TuiAdapter:
    """A deliberately narrow stand-in for the production TUI adapter."""

    def __init__(self) -> None:
        self.owner_thread = threading.get_ident()

    async def dispatch(self, command: str, payload: dict[str, object]) -> dict[str, object]:
        if command == "snapshot" and not payload:
            return {"epoch": 0, "sidebar": {"model": "stub/model"}, "messages": []}
        if command == "prompt" and set(payload) == {"text"}:
            return {"accepted": True}
        raise ValueError("invalid TUI runtime command payload")


def test_host_forwards_compaction_failure_and_invalidates_sidebar(tmp_path):
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    events = []
    refreshes = []
    host.subscribe(events.append)
    host._schedule_sidebar_refresh = refreshes.append
    event = {"type": "compaction_failed", "reason": "manual", "failureReason": "error",
             "strategy": "local_separate", "attempts": 1, "provider": "openai", "model": "gpt-4.1"}
    session._emit(event)
    assert refreshes == [0]
    assert all(events[0][key] == value for key, value in event.items())


@pytest.mark.asyncio
async def test_detached_tool_limit_keyboard_uses_owner_loop(tmp_path) -> None:
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session

    owner_threads = []

    async def factory(_spec):
        session = _mk_app_session(tmp_path)
        original = session.settings_manager.toggle_tool_max_steps

        def toggle():
            owner_threads.append(threading.get_ident())
            return original()

        session.settings_manager.toggle_tool_max_steps = toggle
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory, command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            assert view.sidebar["toolMaxSteps"] == 4
            await pilot.press("ctrl+u")
            assert view.sidebar["toolMaxSteps"] == 0
            await pilot.press("ctrl+u")
            assert view.sidebar["toolMaxSteps"] == 4
            assert len(owner_threads) == 2 and all(t != threading.get_ident() for t in owner_threads)
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_detached_compact_hint_reaches_owner_checkpoint(tmp_path, monkeypatch):
    from one.core.compaction.checkpoint import generate_checkpoint
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session, _submit

    seen = []

    async def checkpoint(*args, **kwargs):
        seen.append((kwargs["hint"], threading.get_ident()))
        return await generate_checkpoint(*args, **kwargs)

    monkeypatch.setattr("one.core.agent_session.generate_checkpoint", checkpoint)

    async def factory(_spec):
        session = _mk_app_session(tmp_path, settings_override={"compaction": {
            "experimentalV2": True, "summarizeWithModel": False,
        }})
        session.session_manager.append_message({"role": "user", "content": "Never delete files."})
        session.messages = session.session_manager.build_session_context()["messages"]
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory, command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/compact Focus on parser")
            assert len(seen) == 1
            assert seen[0][0] == "Focus on parser"
            assert seen[0][1] != threading.get_ident()
            assert "Never delete files." in "\n".join(app._stream_lines)
    finally:
        await facade.close()
        assert facade.finalize()


def test_model_context_refresh_replaces_usage_without_discarding_cached_stats() -> None:
    """A model switch must not retain a percentage from the old context window."""
    session = SimpleNamespace(get_context_usage=lambda: {
        "tokens": 200, "contextWindow": 1_000, "percent": 20.0,
    })
    host = object.__new__(TuiRuntimeHost)
    host._session = lambda: session
    host._sidebar_expensive = {"usage": {"tokens": 200, "contextWindow": 100, "percent": 200.0},
                               "stats": {"tokens": {"total": 42}}, "health": {"sessionBytes": 7}}

    host._refresh_sidebar_context()

    assert host._sidebar_expensive == {
        "usage": {"tokens": 200, "contextWindow": 1_000, "percent": 20.0},
        "stats": {"tokens": {"total": 42}},
        "health": {"sessionBytes": 7},
    }


def test_detached_sidebar_context_known_follows_context_window() -> None:
    view = TuiSessionView(SimpleNamespace())
    view._snapshot["sidebar"] = {"contextWindow": 65_536, "contextKnown": True}
    assert build_sidebar_snapshot(view)["contextKnown"] is True

    view._snapshot["sidebar"] = {"contextWindow": None, "contextKnown": False}
    assert build_sidebar_snapshot(view)["contextKnown"] is False


def test_host_sidebar_projects_context_known_from_verified_window() -> None:
    settings = SimpleNamespace(
        get_bash_show_output=lambda: True,
        get_theme=lambda: "default",
        get_tui_info_panel=lambda: "top",
        get_retry_mode=lambda: "on",
        get_subagents_enabled=lambda: True,
        get_tui_tool_result_preview_lines=lambda: 3,
    )
    session = SimpleNamespace(
        model=SimpleNamespace(provider="llama.cpp", id="local"),
        session_id="s", session_manager=SimpleNamespace(cwd=".", session_dir=""),
        thinking_level="off", temperature=0.1, is_streaming=False, is_compacting=False,
        settings_manager=settings, approval_callback=None, subagents_hard_disabled=False,
        temperature_mode="balanced", _plan=None, session_file="", _storage_dir="",
        steering_mode="queue", follow_up_mode="queue", active_tools=[], pending_message_count=0,
        get_pending_queues=lambda: {"steering": [], "followUp": []},
    )
    host = object.__new__(TuiRuntimeHost)
    host._session = lambda: session
    host._mcp = None
    host._sidebar_expensive = {"usage": {"contextWindow": 65_536, "percent": 2.0}, "stats": {}}
    assert host._sidebar()["contextKnown"] is True

    host._sidebar_expensive = {"usage": {"contextWindow": None, "percent": None}, "stats": {}}
    assert host._sidebar()["contextKnown"] is False

    # A provider-verified server total can power the gauge even when the model
    # does not advertise a raw contextWindow value.
    host._sidebar_expensive = {"usage": {"contextWindow": None, "percent": 2.0}, "stats": {}}
    assert host._sidebar()["contextKnown"] is True


def test_host_declares_tool_batch_capability_from_the_journal_setting(tmp_path) -> None:
    from tests.support.tui import _mk_app_session

    # Constructing the host subscribes it to the session, which is where the
    # renderer capability is declared.
    direct = _mk_app_session(tmp_path)
    assert direct._concurrent_tool_batches_supported is True
    TuiRuntimeHost(SimpleNamespace(session=direct), None)
    # tui.transcriptJournal defaults to false and the direct transcript keeps one
    # active tool block, so this session must keep native batches sequential.
    assert direct._concurrent_tool_batches_supported is False

    journaled = _mk_app_session(tmp_path, settings_override={"tui": {"transcriptJournal": True}})
    TuiRuntimeHost(SimpleNamespace(session=journaled), None)
    # The journal keys its open tool blocks by toolCallId, so it correlates an
    # interleaved start/end stream and keeps the configured concurrency.
    assert journaled._concurrent_tool_batches_supported is True

    # A session without the declaration API is not a reason to fail the binding.
    legacy = SimpleNamespace(subscribe=lambda _cb: (lambda: None), settings_manager=SimpleNamespace())
    TuiRuntimeHost(SimpleNamespace(session=legacy), None)


@pytest.mark.asyncio
async def test_tui_facade_worker_is_off_ui_thread_and_exposes_no_live_runtime() -> None:
    created: list[_TuiAdapter] = []

    async def factory(_spec: RuntimeBootstrapSpec) -> _TuiAdapter:
        adapter = _TuiAdapter()
        created.append(adapter)
        return adapter

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd="/tmp", agent_dir="/tmp/agent"), factory,
        command_allowlist={"snapshot", "prompt"},
    )
    ui_thread = threading.get_ident()
    await facade.start()
    assert created[0].owner_thread != ui_thread
    assert not hasattr(facade, "session")
    assert not hasattr(facade, "runtime")
    assert (await facade.command("snapshot"))["result"]["sidebar"]["model"] == "stub/model"
    with pytest.raises(ValueError, match="invalid TUI runtime command payload"):
        await facade.command("prompt", {"unexpected": True})
    await facade.close()
    assert facade.finalize()


@pytest.mark.asyncio
async def test_production_facade_pilot_opens_durable_evidence_and_flat_finish(tmp_path) -> None:
    """The host bridge, not a test event injection, drives live Textual output."""
    from textual.widgets import Static

    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import TuiSessionView, _OneTextualApp
    from one.providers.base import ChatResult

    class Loader:
        cwd = str(tmp_path)

        def get_system_prompt(self, selected_tools=None):  # noqa: ARG002
            return "You are a test agent."

    class Provider:
        def __init__(self) -> None:
            self.calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        async def chat(self, *args, on_delta=None, on_thinking_delta=None, **kwargs):  # noqa: ANN002, ANN003
            self.calls += 1
            if self.calls == 1:
                assert on_thinking_delta is not None
                on_thinking_delta("working through the read")
                return ChatResult(
                    text="", raw={}, usage={}, stop_reason="tool_calls", had_native_tool_call=True,
                        native_tool_calls=[{"id": "write-1", "name": "write", "arguments": {"path": "output.txt", "content": "SECRET-LARGE-ARGUMENT" * 4096}}],
                )
            answer = '{"tool":"finish","summary":"flat finish visible","goal_success":true}'
            if self.calls == 2:
                if on_delta is not None:
                    on_delta("visible before completion")
                self.started.set()
                await asyncio.to_thread(self.release.wait)
                if on_delta is not None:
                    on_delta(" and final answer " + ("with complete detail " * 16))
                return ChatResult(text=answer, raw={}, usage={}, stop_reason="stop")

    provider = Provider()
    (tmp_path / "sessions").mkdir()

    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test-key")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        model = registry.find("openai", "gpt-4.1")
        assert model is not None
        session = AgentSession(
            SessionManager.create(str(tmp_path), str(tmp_path / "sessions")),
            SettingsManager.in_memory({"tools": {"maxSteps": 4}, "bash": {"showOutput": True}}),
            registry, Loader(), model, "medium", tools=["write", "finish"],
        )
        original_execute = session._execute_tool_by_name

        async def execute(name, arguments, timeout_sec=None):  # noqa: ANN001
            if name == "write":
                return {"ok": True, "output": "tool payload"}
            return await original_execute(name, arguments, timeout_sec)

        session._execute_tool_by_name = execute  # type: ignore[method-assign]
        session.providers = {"openai": provider}
        # This deliberately exposes the session only to the runtime host, never
        # to the facade or Textual view.
        owner = SimpleNamespace(session=session, dispose=session.dispose)
        return TuiRuntimeHost(owner, None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    (tmp_path / "input.txt").write_text("tool payload", encoding="utf-8")
    try:
        async with app.run_test() as pilot:
            # Use the actual Textual input bindings; do not call the worker
            # event handler or submit helper directly.
            await pilot.press(*list("read it"), "enter")
            await asyncio.to_thread(provider.started.wait, 1)
            for _ in range(20):
                await pilot.pause(0.02)
                if "visible before completion" in "\n".join(app._stream_lines):
                    break
            stream = "\n".join(app._stream_lines)
            assert "working through the read" in stream
            assert "Tool:" in stream and "write" in stream
            assert "visible before completion" in stream
            assert app._turn_active is True  # spinner remains while provider is gated
            # This is the production AgentSession -> host -> facade -> listener
            # path, not a direct handler injection. Native write content is
            # summarized by the facade and does not reset the waiting footer.
            await pilot.pause(1.0)
            assert "Ctrl+C — abort" in str(app.query_one("#waiting_status", Static).render())
            assert "SECRET-LARGE-ARGUMENT" not in "\n".join(app._stream_lines)
            provider.release.set()
            for _ in range(50):
                await pilot.pause(0.02)
                if not app._turn_active:
                    break
            assert app._turn_active is False
            # turn_end is reduced before the frame-scheduled transcript paint.
            # Check the rendered widget after that paint rather than treating
            # the spinner transition as proof that presentation is complete.
            for _ in range(50):
                await pilot.pause(0.02)
                if any("flat finish visible" in row for virtual in app._completed_virtuals.values() for row in virtual["rows"].values()):
                    break
            rendered = str(app.query_one("#stream", Static).content)
            assert any("flat finish visible" in row for virtual in app._completed_virtuals.values() for row in virtual["rows"].values())
            assert '{"tool":"finish"' not in rendered
            assert "[empty]" not in rendered and "[empty response]" not in rendered
            # This action is generated by a durable real read result, delivered
            # by the worker-host event bridge rather than test event injection.
            assert app._evidence_link_tokens
            app.action_open_evidence_link(next(iter(app._evidence_link_tokens)))
            for _ in range(20):
                await pilot.pause(0.02)
                if app._evidence_panel is not None:
                    break
            assert app._evidence_panel is not None
            assert "tool payload" in str(app.query_one("#evidence_content", Static).content)
            assert [model.id for model in await view.models()]

            # A later turn must not discard the completed live block while its
            # own lifecycle events cross the detached bridge.
    finally:
        provider.release.set()
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_production_facade_plan_seven_steps_survives_update_and_finish_clear(tmp_path) -> None:
    """A real session/tool loop drives plan projection through TUI_COMMANDS."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import _OneTextualApp
    from one.providers.base import ChatResult

    steps = [{"step": f"step {index}", "status": "pending"} for index in range(1, 8)]

    class Loader:
        cwd = str(tmp_path)
        def get_system_prompt(self, selected_tools=None):  # noqa: ARG002
            return "test"

    class Provider:
        def __init__(self): self.calls = 0
        async def chat(self, *args, **kwargs):  # noqa: ANN002, ANN003
            self.calls += 1
            calls = (
                [{"id": "p1", "name": "plan", "arguments": {"plan": steps}}] if self.calls == 1 else
                [{"id": "r", "name": "read", "arguments": {"path": "x"}}] if self.calls == 2 else
                [{"id": "p2", "name": "plan", "arguments": {"plan": [{**item, "status": "done" if item["step"] == "step 1" else "pending"} for item in steps]}}] if self.calls == 3 else
                [{"id": "f", "name": "finish", "arguments": {"summary": "done", "goal_success": True}}]
            )
            return ChatResult(text="", raw={}, usage={}, stop_reason="tool_calls", had_native_tool_call=True, native_tool_calls=calls)

    provider = Provider()
    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        model = registry.find("openai", "gpt-4.1")
        session = AgentSession(SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory({"tools": {"maxSteps": 8}}), registry, Loader(), model, "medium", tools=["plan", "read", "finish"])
        async def read_stub(name, arguments, timeout_sec=None):  # noqa: ANN001
            if name == "read":
                return {"ok": True, "output": "read"}
            return await original(name, arguments, timeout_sec)
        original = session._execute_tool_by_name
        session._execute_tool_by_name = read_stub  # type: ignore[method-assign]
        session.providers = {"openai": provider}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory, command_allowlist=TUI_COMMANDS)
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            await pilot.press(*list("plan it"), "enter")
            for _ in range(100):
                await pilot.pause(0.02)
                if not app._turn_active:
                    break
            stream = "\n".join(app._stream_lines)
            assert all(f"step {index}" in stream for index in range(1, 8))
            assert "Plan: cleared" in stream  # only terminal finish emits the clear
            assert view.sidebar["planPresent"] is False
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_real_status_invalidation_refreshes_context_once_before_gated_finish(tmp_path) -> None:
    """A real host invalidation refreshes detached context before a gated finish."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import _OneTextualApp
    from one.providers.base import ChatResult

    class Loader:
        cwd = str(tmp_path)
        def get_system_prompt(self, selected_tools=None):  # noqa: ARG002
            return "test"

    class Provider:
        def __init__(self) -> None:
            self.second_started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def chat(self, *args, **kwargs):  # noqa: ANN002, ANN003
            self.calls += 1
            if self.calls == 1:
                return ChatResult(text="", raw={}, usage={}, stop_reason="tool_calls", had_native_tool_call=True,
                                  native_tool_calls=[{"id": "read", "name": "read", "arguments": {"path": "x"}}])
            self.second_started.set()  # tool_call_end/provider_request_end already crossed the host bridge.
            await self.release.wait()
            return ChatResult(text="", raw={}, usage={}, stop_reason="tool_calls", had_native_tool_call=True,
                              native_tool_calls=[{"id": "finish", "name": "finish", "arguments": {"summary": "done", "goal_success": True}}])

    provider, status_calls, holder = Provider(), [], {"status_inflight": 0, "status_max": 0}

    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        model = registry.find("openai", "gpt-4.1")
        assert model is not None
        session = AgentSession(SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory({"tools": {"maxSteps": 4}}), registry, Loader(), model, "medium", tools=["read", "finish"])
        session.providers = {"openai": provider}  # type: ignore[assignment]
        session.get_context_usage = lambda: {"contextWindow": 1_000, "percent": 73.0}  # type: ignore[method-assign]
        original = session._execute_tool_by_name
        async def execute(name, arguments, timeout_sec=None):  # noqa: ANN001
            return {"ok": True, "output": "read"} if name == "read" else await original(name, arguments, timeout_sec)
        session._execute_tool_by_name = execute  # type: ignore[method-assign]
        host = TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)
        # Keep this test's event barrier deterministic without waiting for the
        # production debounce; it still uses the host's real expensive snapshot.
        async def immediate(epoch):
            host._sidebar_refresh_dirty = False
            host._refresh_sidebar_expensive()
            for listener in tuple(host._listeners):
                listener({"type": "status_invalidated", "epoch": epoch})
        host._refresh_sidebar_later = immediate  # type: ignore[method-assign]
        original_dispatch = host.dispatch
        async def dispatch(command, payload):
            if command == "status_snapshot":
                status_calls.append(command)
                holder["status_inflight"] += 1
                holder["status_max"] = max(holder["status_max"], holder["status_inflight"])
                try:
                    return await original_dispatch(command, payload)
                finally:
                    holder["status_inflight"] -= 1
            return await original_dispatch(command, payload)
        host.dispatch = dispatch  # type: ignore[method-assign]
        holder["host"] = host
        return host

    facade = AgentRuntimeFacade(RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory, command_allowlist=TUI_COMMANDS)
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            await pilot.press(*list("go"), "enter")
            await provider.second_started.wait()
            for _ in range(50):
                await pilot.pause(0.02)
                if view.sidebar.get("contextPercent") == 73.0:
                    break
            assert view.sidebar["contextKnown"] is True
            assert view.sidebar["contextPercent"] == 73.0
            assert status_calls
            assert holder["status_max"] == 1
            # An obsolete notification cannot start a second fetch or overwrite
            # the authoritative epoch projection.
            status_count = len(status_calls)
            app._handle_session_event({"type": "status_invalidated", "epoch": view.epoch - 1})  # noqa: SLF001
            assert len(status_calls) == status_count
            assert holder["status_max"] == 1
            provider.release.set()
    finally:
        provider.release.set()
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_production_tui_recovers_malformed_candidate_through_real_facade(tmp_path) -> None:
    """Textual receives real worker/host events, including parser diagnostics."""
    from textual.widgets import Static

    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import _OneTextualApp
    from one.providers.base import ChatResult

    class Loader:
        cwd = str(tmp_path)

        def get_system_prompt(self, selected_tools=None):  # noqa: ARG002
            return "test"

    class Provider:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, *args, **kwargs):  # noqa: ANN002, ANN003
            self.calls += 1
            if self.calls == 1:
                return ChatResult(text='{"tool":"read","args":{' + "x" * 320, raw={}, usage={})
            if self.calls == 2:
                return ChatResult(text='{"tool":"read","args":{"path":"input.txt"}}', raw={}, usage={})
            return ChatResult(text='{"tool":"finish","args":{"summary":"recovered finish","goal_success":true}}', raw={}, usage={})

    provider = Provider()
    executed: list[str] = []

    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        model = registry.find("openai", "gpt-4.1")
        assert model is not None
        session = AgentSession(SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory({"tools": {"maxSteps": 4}}), registry, Loader(), model, "medium", tools=["read", "finish"])
        original = session._execute_tool_by_name

        async def execute(name, arguments, timeout_sec=None):  # noqa: ANN001
            executed.append(name)
            if name == "read":
                return {"ok": True, "output": "stub read"}
            return await original(name, arguments, timeout_sec)

        session._execute_tool_by_name = execute  # type: ignore[method-assign]
        session.providers = {"openai": provider}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory, command_allowlist=TUI_COMMANDS)
    seen: list[dict] = []
    facade.subscribe(seen.append)
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            await pilot.press(*list("inspect"), "enter")
            for _ in range(100):
                await pilot.pause(0.02)
                if not app._turn_active:
                    break
            rendered = str(app.query_one("#stream", Static).content)
            assert executed == ["read", "finish"]
            assert "Response: malformed JSON; no tool was executed." in rendered
            assert "recovered finish" in rendered
            assert any(event.get("type") == "tool_call_parse_failed" and event.get("source") == "response" and event.get("category") == "malformed_json" for event in seen)
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_production_tui_persistent_malformed_candidate_is_safe_failure(tmp_path) -> None:
    """A failed bounded repair is a failed turn, never raw JSON completion."""
    from textual.widgets import Static

    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import _OneTextualApp
    from one.providers.base import ChatResult

    class Loader:
        cwd = str(tmp_path)

        def get_system_prompt(self, selected_tools=None):  # noqa: ARG002
            return "test"

    class Provider:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, *args, **kwargs):  # noqa: ANN002, ANN003
            self.calls += 1
            return ChatResult(text='{"tool":"read","args":{' + "x" * 320, raw={}, usage={})

    provider = Provider()

    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("openai", "test")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        model = registry.find("openai", "gpt-4.1")
        assert model is not None
        session = AgentSession(SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, Loader(), model, "medium", tools=["read"])
        session.providers = {"openai": provider}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory, command_allowlist=TUI_COMMANDS)
    seen: list[dict] = []
    facade.subscribe(seen.append)
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            await pilot.press(*list("inspect"), "enter")
            for _ in range(100):
                await pilot.pause(0.02)
                if not app._turn_active:
                    break
            rendered = str(app.query_one("#stream", Static).content)
            assert provider.calls == 2
            assert any(event.get("type") == "turn_end" and event.get("ok") is False for event in seen)
            assert "invalid tool call and could not recover" in rendered
            assert '"tool":"read"' not in rendered
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_tui_session_view_keeps_only_snapshot_data_and_safe_tool_shape() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.session = object()  # Must never become reachable from the view.
            self.listener = None

        def subscribe(self, listener):
            self.listener = listener
            return lambda: None

        async def dispatch(self, command, payload):
            if command == "snapshot":
                return {"epoch": 7, "sidebar": {"sessionId": "s", "model": "p/m"}, "messages": [{"role": "assistant", "content": "hi"}]}
            return {"accepted": True}

    created: list[Runtime] = []
    def factory(_spec):
        runtime = Runtime()
        created.append(runtime)
        return runtime

    facade = AgentRuntimeFacade(RuntimeBootstrapSpec(cwd="/tmp", agent_dir="/tmp/a"), factory, command_allowlist={"snapshot"})
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    seen: list[dict] = []
    view.subscribe(seen.append)
    facade._on_worker_event({"type": "tool_call_end", "tool": "read", "ok": True, "result": {"outputText": "safe", "rawResult": {"secret": "no"}}})  # noqa: SLF001
    await __import__("asyncio").sleep(0)
    assert view.messages == [{"role": "assistant", "content": "hi"}]
    assert not hasattr(view, "session")
    assert seen[0]["outputText"] == "safe"
    assert "result" not in seen[0]
    await facade.close()
    assert facade.finalize()


@pytest.mark.asyncio
async def test_detached_model_pages_preserve_every_model_choice() -> None:
    models = [{"provider": "p", "id": f"model-{index}"} for index in range(251)]

    class Facade:
        async def command(self, command, payload=None):
            payload = payload or {}
            if command == "snapshot":
                return {"result": {"epoch": 3, "sidebar": {}, "messages": [], "models": {"count": len(models), "paged": True}}}
            assert command == "models_page"
            offset, limit = payload["offset"], payload["limit"]
            page = models[offset : offset + limit]
            return {"result": {"epoch": 3, "models": page, "nextOffset": offset + len(page) if offset + len(page) < len(models) else None}}

    view = TuiSessionView(Facade())
    await view.refresh()
    assert [model.id for model in await view.models()] == [item["id"] for item in models]


@pytest.mark.asyncio
async def test_detached_model_pages_preserve_capabilities_for_picker_details() -> None:
    """Host camelCase model DTO metadata survives the detached UI projection."""
    from one.core.types import ModelInfo

    models = [
        ModelInfo("openai", "known", reasoning=True, context_window=200_000, input_image=True),
        ModelInfo("openai", "limited", reasoning=False, context_window=None, input_image=False),
        ModelInfo("chatgpt", "gpt-5.6-sol", reasoning=True, context_window=None, input_image=True),
    ]
    host = object.__new__(TuiRuntimeHost)
    host._epoch = 3
    host._session = lambda: SimpleNamespace(model_registry=SimpleNamespace(get_available=lambda: models))
    host._json = lambda value: value

    class Facade:
        async def command(self, command, payload=None):
            if command == "snapshot":
                return {"result": {"epoch": 3, "sidebar": {}, "messages": [], "models": {"paged": True}}}
            assert command == "models_page"
            return {"result": host.models_page(**payload)}

    view = TuiSessionView(Facade())
    await view.refresh()
    known, limited, chatgpt = await view.models()
    assert (known.reasoning, known.input_image, known.context_window) == (True, True, 200_000)
    assert (limited.reasoning, limited.input_image, limited.context_window) == (False, False, None)
    assert (chatgpt.reasoning, chatgpt.input_image, chatgpt.context_window) == (True, True, None)


@pytest.mark.asyncio
async def test_production_tui_command_allowlist_includes_bounded_page_commands() -> None:
    """The facade must not reject commands that the production host accepts."""
    class Host:
        async def dispatch(self, command, payload):
            if command == "models_page" and payload == {"offset": 0, "limit": 1}:
                return {"epoch": 1, "models": [{"provider": "p", "id": "m"}], "nextOffset": None}
            if command == "evidence_page" and payload == {"evidence_id": "durable", "offset": 0, "epoch": 1}:
                return {"epoch": 1, "available": True, "text": "safe page", "nextOffset": None}
            raise ValueError("invalid TUI runtime command payload")

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd="/tmp", agent_dir="/tmp/agent"), lambda _spec: Host(), command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    try:
        assert (await facade.command("models_page", {"offset": 0, "limit": 1}))["result"]["models"][0]["id"] == "m"
        assert (await facade.command("evidence_page", {"evidence_id": "durable", "offset": 0, "epoch": 1}))["result"]["text"] == "safe page"
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
async def test_full_tui_ingress_does_not_stall_input_and_resumes_facade_events() -> None:
    """A full app accumulator leaves facade events upstream, not blocking Textual."""
    from one.modes.tui_mode import _OneTextualApp

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd="/tmp", agent_dir="/tmp/agent"), lambda _spec: _TuiAdapter(),
        event_capacity=8,
    )
    view = TuiSessionView(facade)
    app = _OneTextualApp(view)
    observed: list[str] = []
    async with app.run_test() as pilot:
        view.subscribe(lambda event: observed.append(event["type"]))
        with app._pending_ui_events_lock:  # noqa: SLF001
            app._pending_ui_events = [{"type": "warning", "warning": str(index)} for index in range(256)]  # noqa: SLF001
            app._pending_ui_event_bytes = sum(app._ui_event_size(event) for event in app._pending_ui_events)  # noqa: SLF001
        assert facade._listeners and facade._listeners[0][1] is not None  # noqa: SLF001
        assert not facade._listeners[0][1]({"type": "warning"})  # noqa: SLF001

        facade._on_worker_event({"type": "warning", "warning": "upstream"})  # noqa: SLF001
        facade._on_worker_event({"type": "agent_end", "ok": True})  # noqa: SLF001
        # Run the queued UI delivery explicitly before a periodic app timer can
        # drain the seeded ingress. It must leave both events upstream.
        facade._drain_on_ui_loop()  # noqa: SLF001
        assert [event[0]["type"] for event in facade._events] == ["warning", "agent_end"]  # noqa: SLF001

        # This executes a real Textual input callback while ingress is full.
        await pilot.press("x")
        assert app.query_one("#input").text == "x"

        app._flush_pending_ui_events()  # noqa: SLF001
        await pilot.pause()
        await asyncio.sleep(0.01)
        assert observed[-2:] == ["warning", "agent_end"]
        assert not facade._events  # noqa: SLF001

    await facade.close()


@pytest.mark.asyncio
async def test_large_tool_result_crosses_facade_view_and_app_without_double_counting() -> None:
    """A 32 KiB display preview must remain one DTO field at UI ingress."""
    from one.modes.tui_mode import _OneTextualApp

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd="/tmp", agent_dir="/tmp/agent"), lambda _spec: _TuiAdapter(),
        event_capacity=4,
    )
    view = TuiSessionView(facade)
    app = _OneTextualApp(view)
    output = "web result " + ("x" * (32 * 1024 - 11))
    async with app.run_test() as pilot:
        facade._on_worker_event({  # noqa: SLF001
            "type": "tool_call_end", "tool": "web-search", "toolCallId": "tool-1",
            "ok": True, "result": {"outputText": output},
        })
        facade._on_worker_event({"type": "turn_end", "ok": True})  # noqa: SLF001
        await pilot.pause(0.1)
        assert app._turn_active is False  # noqa: SLF001
        assert any("web result" in line for line in app._stream_lines)  # noqa: SLF001
        with app._pending_ui_events_lock:  # noqa: SLF001
            assert app._pending_ui_event_bytes <= 64 * 1024  # noqa: SLF001
    await facade.close()


def test_default_mode_resolver_uses_project_precedence_without_settings_manager(tmp_path) -> None:
    from one.cli.main import _resolve_default_mode

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "settings.json").write_text('{"defaultMode":"tui"}', encoding="utf-8")
    project = tmp_path / ".one"
    project.mkdir()
    (project / "settings.json").write_text('{"defaultMode":"cli"}', encoding="utf-8")

    assert _resolve_default_mode(str(tmp_path), str(agent_dir)) == ("cli", [])


@pytest.mark.asyncio
async def test_bare_cli_uses_detached_tui_path_but_default_cli_uses_legacy_dispatch(tmp_path, monkeypatch) -> None:
    import one.cli.main as main

    agent_dir = tmp_path / "agent"
    monkeypatch.setenv("ONE_CODING_AGENT_DIR", str(agent_dir))
    monkeypatch.chdir(tmp_path)
    entered: list[object] = []

    class Tui:
        def __init__(self, facade, _options):
            entered.append(facade)

        async def run(self):
            return None

    monkeypatch.setattr(main, "TuiMode", Tui)
    monkeypatch.setattr(main.SettingsManager, "create", lambda *_args: (_ for _ in ()).throw(AssertionError("legacy settings")))
    assert await main._run([]) == 0
    assert entered

    project = tmp_path / ".one"
    project.mkdir()
    (project / "settings.json").write_text('{"defaultMode":"cli"}', encoding="utf-8")
    with pytest.raises(AssertionError, match="legacy settings"):
        await main._run([])


@pytest.mark.asyncio
async def test_detached_view_toggle_uses_authoritative_snapshot_not_legacy_host_methods() -> None:
    """Facade actions cannot fall back to settings/registry/session-manager objects."""
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        async def command(self, command, payload=None):
            payload = payload or {}
            self.calls.append((command, payload))
            if command == "snapshot":
                return {"result": {"epoch": 3, "sidebar": {"theme": "default", "subagents": True, "bashOutput": True, "retry": "on", "cooperation": False}, "messages": []}}
            assert command == "ui"
            assert payload == {"operation": "set_bash_output", "payload": {"enabled": False}}
            return {"result": {"epoch": 3, "sidebar": {"theme": "default", "subagents": True, "bashOutput": False, "retry": "on", "cooperation": False}, "messages": []}}

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view)
    app._refresh_sidebar = lambda: None  # type: ignore[method-assign]
    app.action_toggle_bash_show()
    await __import__("asyncio").sleep(0)

    assert view.snapshot["sidebar"]["bashOutput"] is False
    assert app.session._facade.calls[-1][0] == "ui"  # noqa: SLF001
    for legacy in ("settings_manager", "model_registry", "session_manager", "approval_callback"):
        assert not hasattr(view, legacy)


@pytest.mark.asyncio
async def test_rebuild_session_transcript_uses_legacy_settings_or_detached_snapshot() -> None:
    """Legacy sessions have no snapshot; detached views have no settings manager."""
    from one.modes.tui_mode import _OneTextualApp

    message = {"role": "bashExecution", "command": "printf value", "output": "secret-output"}
    legacy = SimpleNamespace(messages=[message], settings_manager=SimpleNamespace(get_bash_show_output=lambda: False))
    legacy_app = _OneTextualApp(legacy)
    legacy_app._rebuild_session_transcript()
    assert "secret-output" not in "\n".join(legacy_app._stream_lines)

    class Facade:
        async def command(self, command, _payload=None):
            assert command == "snapshot"
            return {"result": {"epoch": 1, "sidebar": {"bashOutput": True}, "messages": [message]}}

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        app._rebuild_session_transcript()
        await pilot.pause()
        assert "secret-output" in "\n".join(app._stream_lines)


@pytest.mark.asyncio
async def test_detached_sessions_full_id_uses_fresh_runtime_host_list_without_number_snapshot(tmp_path) -> None:
    """A real detached Textual pilot must not reach legacy session mutation paths."""
    from one.modes import tui_mode
    from one.modes.tui_mode import _OneTextualApp

    target_path = str(tmp_path / "target.jsonl")
    calls: list[tuple[str, dict[str, object]]] = []

    class Facade:
        snapshot = {"epoch": 1, "sidebar": {"sessionId": "current", "theme": "default"}, "messages": []}

        async def command(self, command, payload=None):
            payload = payload or {}
            calls.append((command, payload))
            if command == "snapshot":
                return {"result": self.snapshot}
            if command == "session_list_page":
                assert payload == {"offset": 0, "limit": 100}
                return {"result": {"sessions": [
                    {
                        "id": "target", "name": "Exact Name", "path": target_path,
                        "cwd": str(tmp_path), "modified": datetime.now(UTC).isoformat(), "messageCount": 1,
                    },
                    {
                        "id": "other", "name": "Duplicate", "path": str(tmp_path / "other.jsonl"),
                        "cwd": str(tmp_path), "modified": datetime.now(UTC).isoformat(), "messageCount": 1,
                    },
                ], "nextOffset": None}}
            assert command == "ui"
            assert payload == {"operation": "rename_session", "payload": {"path": target_path, "name": "Duplicate"}}
            return {"result": self.snapshot}

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view)
    original_open = tui_mode.SessionManager.open
    tui_mode.SessionManager.open = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("legacy open"))
    try:
        async with app.run_test() as pilot:
            await app._handle_command("/sessions rename target Duplicate")
            await pilot.pause()
    finally:
        tui_mode.SessionManager.open = original_open

    assert ("ui", {"operation": "rename_session", "payload": {"path": target_path, "name": "Duplicate"}}) in calls
    assert app._session_list_snapshot is None
    assert ("session_list_page", {"offset": 0, "limit": 100}) in calls


@pytest.mark.asyncio
async def test_detached_session_number_uses_displayed_snapshot_and_full_id_needs_no_list(tmp_path) -> None:
    """Detached numbering is stable across a reorder and rejects path/ID replacement."""
    from one.modes.tui_mode import _OneTextualApp

    timestamp = datetime.now(UTC).isoformat()
    first = {"id": "first-id", "name": "Shared", "path": str(tmp_path / "first.jsonl"), "cwd": str(tmp_path), "modified": timestamp}
    second = {"id": "second-id", "name": "Shared", "path": str(tmp_path / "second.jsonl"), "cwd": str(tmp_path), "modified": timestamp}
    calls: list[tuple[str, dict[str, object]]] = []
    lists = [
        [first, second],  # Exact-ID load, before the UI has displayed a list.
        [first, second],  # A prefix is not a valid ID.
        [first, second],  # Displayed number snapshot.
        [second, first],  # Fresh lookup reordered, but retains first-id.
        [first, second],  # A new displayed number snapshot.
        [{**first, "id": "replacement-id"}, second],  # Reused path must not match.
    ]

    class Facade:
        snapshot = {"epoch": 1, "sidebar": {"sessionId": "current", "theme": "default"}, "messages": []}

        async def command(self, command, payload=None):
            payload = payload or {}
            calls.append((command, payload))
            if command == "snapshot":
                return {"result": self.snapshot}
            if command == "session_list_page":
                assert payload == {"offset": 0, "limit": 100}
                return {"result": {"sessions": lists.pop(0), "nextOffset": None}}
            if command == "switch_session":
                assert payload == {"path": first["path"], "id": "first-id"}
                return {"result": self.snapshot}
            raise AssertionError((command, payload))

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view, runtime_host=object())
    async with app.run_test() as pilot:
        await app._handle_command("/sessions first-id")
        assert ("switch_session", {"path": first["path"], "id": "first-id"}) in calls
        await app._handle_command("/sessions first")
        assert "No session has that exact full ID. Use /sessions to list sessions." in "\n".join(app._stream_lines)

        await app._handle_command("/sessions")
        await app._handle_command("/sessions 1")
        assert ("switch_session", {"path": first["path"], "id": "first-id"}) in calls

        await app._handle_command("/sessions")
        await app._handle_command("/sessions 1")
        assert "Session from the last /sessions list is no longer available. Run /sessions again." in "\n".join(app._stream_lines)
        await pilot.pause()

    assert [command for command, _payload in calls].count("session_list_page") == 6


@pytest.mark.asyncio
async def test_detached_sessions_multipage_number_and_fresh_id(tmp_path) -> None:
    from one.modes.tui_mode import _OneTextualApp

    timestamp = datetime.now(UTC).isoformat()
    items = [
        {"id": f"id-{i}", "path": str(tmp_path / f"{i}.jsonl"), "modified": timestamp}
        for i in range(105)
    ]
    calls = []

    class Facade:
        snapshot = {"epoch": 1, "sidebar": {"sessionId": "current", "theme": "default"}, "messages": []}

        async def command(self, command, payload=None):
            payload = payload or {}
            calls.append((command, payload))
            if command == "snapshot":
                return {"result": self.snapshot}
            if command == "session_list_page":
                offset = payload["offset"]
                assert payload["limit"] == 100
                return {"result": {"sessions": items[offset:offset + 40],
                                   "nextOffset": offset + 40 if offset + 40 < len(items) else None}}
            if command == "switch_session":
                return {"result": self.snapshot}
            raise AssertionError(command)

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view, runtime_host=object())
    async with app.run_test():
        await app._handle_command("/sessions")
        assert len(app._session_list_snapshot or []) == 105
        await app._handle_command("/sessions 105")
        await app._handle_command("/sessions id-104")
    assert [payload["offset"] for command, payload in calls if command == "session_list_page"] == [0, 40, 80] * 3
    assert [payload for command, payload in calls if command == "switch_session"] == [
        {"path": items[104]["path"], "id": "id-104"},
    ] * 2


@pytest.mark.asyncio
async def test_detached_sessions_discards_pages_after_epoch_change() -> None:
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        snapshot = {"epoch": 1, "sidebar": {"sessionId": "current", "theme": "default"}, "messages": []}

        async def command(self, command, payload=None):
            if command == "snapshot":
                return {"result": self.snapshot}
            assert command == "session_list_page"
            if payload["offset"] == 0:
                return {"result": {"sessions": [], "nextOffset": 1}}
            view.apply_status_snapshot({"epoch": 2})
            return {"result": {"sessions": [], "nextOffset": None}}

        def subscribe(self, _listener):
            return lambda: None

    view = TuiSessionView(Facade())
    await view.refresh()
    app = _OneTextualApp(view)
    with pytest.raises(ValueError, match="Session changed while loading list"):
        await app._list_sessions()
    assert app._session_list_snapshot is None


@pytest.mark.asyncio
async def test_question_and_approval_replies_return_authoritative_snapshots() -> None:
    answered: list[tuple[str, str]] = []
    session = SimpleNamespace(answer_question=lambda question_id, answer: answered.append((question_id, answer)))
    host = object.__new__(TuiRuntimeHost)
    host._epoch = 9
    host._session = lambda: session
    host._snapshot = lambda: {"epoch": 9, "sidebar": {"bashOutput": False}, "messages": []}

    answer = await host.answer_question("q-1", "yes", 9)
    assert answered == [("q-1", "yes")]
    assert answer == {"epoch": 9, "sidebar": {"bashOutput": False}, "messages": [], "accepted": True}
    with pytest.raises(ValueError, match="stale or invalid question response"):
        await host.answer_question("q-1", "late", 8)

    future = __import__("asyncio").get_running_loop().create_future()
    host._approval_active = {"id": "a-1", "future": future}
    host._approvals = __import__("collections").deque()
    host._publish_next_approval = lambda: None
    approval = await host.approval_resolve("a-1", False, "no", 9)
    assert future.result() == (False, "no")
    assert approval == {"epoch": 9, "sidebar": {"bashOutput": False}, "messages": [], "accepted": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "label"),
    [("main", "Main"), ("parent-id", "Main"), ("child-id", "Subagent #1 — Coder Junior Qwen")],
)
async def test_detached_approval_disable_dismisses_waiter_without_resolving_it(origin: str, label: str) -> None:
    """A detached UI waiter has no local future and must only be dismissed."""
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.listeners = []
            self.snapshot = {
                "epoch": 4,
                "sidebar": {"theme": "default", "cooperation": True, "model": "stub/model", "sessionId": "parent-id"},
                "messages": [],
                "monitor": {"revision": 1, "children": [
                    {"sessionId": "child-id", "presetName": "Coder Junior Qwen"},
                ]},
            }
            self.commands: list[tuple[str, dict[str, object]]] = []

        async def command(self, command, payload=None):
            payload = payload or {}
            self.commands.append((command, payload))
            if command == "snapshot":
                return {"result": deepcopy(self.snapshot)}
            assert command == "ui"
            # Ctrl+Z toggles only the approval axis; autonomy is untouched.
            assert payload == {"operation": "set_tool_approval", "payload": {"enabled": False}}
            self.snapshot["sidebar"]["cooperation"] = False
            self.snapshot["sidebar"]["toolApproval"] = False
            return {"result": deepcopy(self.snapshot)}

        def subscribe(self, listener):
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

        def emit(self, event):
            for listener in tuple(self.listeners):
                listener(event)

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        facade.emit({
            "type": "tui_approval_request", "approvalId": "a-1", "tool": "bash",
            "origin": origin, "epoch": 4,
        })
        await pilot.pause()
        assert len(app._approval_waiters) == 1
        assert app.query_one("#approval_overlay").has_class("visible")
        assert f"Agent: {label}\n" in str(app.query_one("#approval_summary").content)

        app.action_toggle_cooperation()
        await pilot.pause()

        assert not app._approval_waiters
        assert app._approval_pending is None
        assert not app.query_one("#approval_overlay").has_class("visible")
        assert all(command != "approval_resolve" for command, _payload in facade.commands)


@pytest.mark.asyncio
async def test_detached_tui_monitor_refreshes_from_snapshots_and_rebinds_epoch() -> None:
    """Monitor data reaches Textual only as a snapshot, including after a rebind."""
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.listeners = []
            self.snapshot = {
                "epoch": 4,
                "sidebar": {"sessionId": "old", "model": "stub/model"},
                "messages": [],
                "monitor": {"revision": 1, "children": [{"sessionId": "old-child", "status": "running"}]},
            }

        async def command(self, command, _payload=None):
            if command == "snapshot":
                return {"result": deepcopy(self.snapshot)}
            if command == "monitor_snapshot":
                return {"result": {"epoch": self.snapshot["epoch"], "monitor": deepcopy(self.snapshot["monitor"])}}
            if command == "status_snapshot":
                return {"result": {"epoch": self.snapshot["epoch"], "sidebar": deepcopy(self.snapshot["sidebar"]), "mcp": []}}
            raise AssertionError(command)

        def subscribe(self, listener):
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

        def emit(self, event):
            for listener in tuple(self.listeners):
                listener(event)

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    assert not hasattr(view, "subagent_monitor")
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        assert app._monitor_child("old-child") is not None
        facade.snapshot["monitor"] = {
            "revision": 2,
            "children": [{"sessionId": "old-child", "status": "completed"}],
        }
        facade.emit({"type": "subagent_monitor_invalidated", "epoch": 4, "revision": 2})
        for _ in range(100):
            await pilot.pause(0.01)
            child = app._monitor_child("old-child")
            if child is not None and child["status"] == "completed":
                break
        assert app._monitor_child("old-child")["status"] == "completed"

        # Session-changing commands replace the detached view's epoch.  Rebind
        # must discard the old monitor projection rather than retain its child.
        facade.snapshot = {
            "epoch": 5,
            "sidebar": {"sessionId": "new", "model": "stub/model"},
            "messages": [],
            "monitor": {"revision": 0, "children": [{"sessionId": "new-child", "status": "running"}]},
        }
        await view.refresh()
        app._bind_session()
        assert app._monitor_child("old-child") is None
        assert app._monitor_child("new-child") is not None


def test_detached_monitor_snapshot_preserves_preset_fields_without_live_access() -> None:
    view = TuiSessionView(SimpleNamespace())
    view.apply_monitor_snapshot({"epoch": 3, "monitor": {"revision": 4, "children": [{
        "sessionId": "child", "presetId": "review", "presetName": "Review", "model": "provider/override",
    }]}})

    snapshot = view.monitor_snapshot
    snapshot["children"][0]["presetName"] = "mutated"
    assert view.monitor_snapshot["children"][0] == {
        "sessionId": "child", "presetId": "review", "presetName": "Review", "model": "provider/override",
    }


def test_runtime_monitor_projection_allows_preset_fields() -> None:
    host = TuiRuntimeHost.__new__(TuiRuntimeHost)
    host._session = lambda: SimpleNamespace(subagent_monitor=SimpleNamespace(snapshot=lambda: {"revision": 1, "children": [{
        "sessionId": "child", "presetId": "review", "presetName": "Review", "model": "provider/override",
    }]}))  # type: ignore[method-assign]

    child = host._monitor_projection()["children"][0]
    assert child["presetId"] == "review"
    assert child["presetName"] == "Review"


@pytest.mark.asyncio
async def test_detached_monitor_refresh_is_single_flight_and_retries_dirty_state() -> None:
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.listeners = []
            self.calls = 0
            self.entered = asyncio.Event()
            self.second_entered = asyncio.Event()
            self.release = asyncio.Event()
            self.snapshot = {"epoch": 1, "sidebar": {"sessionId": "s"}, "messages": [],
                             "monitor": {"revision": 1, "children": []}}

        async def command(self, command, _payload=None):
            if command == "snapshot":
                return {"result": deepcopy(self.snapshot)}
            if command == "status_snapshot":
                return {"result": {"epoch": 1, "sidebar": {"sessionId": "s"}, "mcp": []}}
            assert command == "monitor_snapshot"
            self.calls += 1
            (self.entered if self.calls == 1 else self.second_entered).set()
            await self.release.wait()
            return {"result": {"epoch": 1, "monitor": deepcopy(self.snapshot["monitor"])}}

        def subscribe(self, listener, **_kwargs):
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

        def emit(self, event):
            for listener in tuple(self.listeners):
                listener(event)

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        facade.emit({"type": "subagent_monitor_invalidated", "epoch": 1})
        # The listener deliberately uses the bounded UI ingress. Reduce its
        # queued barrier before asking the monitor scheduler to dispatch.
        app._flush_pending_ui_events()
        app._flush_monitor_refresh()
        app._flush_monitor_refresh()
        await facade.entered.wait()
        assert facade.calls == 1
        facade.snapshot["monitor"] = {"revision": 2, "children": [{"sessionId": "new"}]}
        facade.emit({"type": "subagent_monitor_invalidated", "epoch": 1})
        app._flush_pending_ui_events()
        accepted = asyncio.Event()
        original_accept = app._accept_monitor_snapshot

        def accepted_new(snapshot, generation):
            result = original_accept(snapshot, generation)
            if result and app._monitor_child("new") is not None:
                accepted.set()
            return result

        app._accept_monitor_snapshot = accepted_new  # type: ignore[method-assign]
        facade.release.set()
        await facade.second_entered.wait()
        app._flush_monitor_refresh()
        await accepted.wait()
        assert facade.calls == 2
        assert app._monitor_child("new") is not None


@pytest.mark.asyncio
async def test_delayed_old_epoch_monitor_response_cannot_mutate_or_repaint_new_view() -> None:
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.listeners = []
            self.entered, self.release = asyncio.Event(), asyncio.Event()
            self.snapshot = {"epoch": 4, "sidebar": {"sessionId": "old"}, "messages": [],
                             "monitor": {"revision": 1, "children": [{"sessionId": "old-child"}]}}

        async def command(self, command, _payload=None):
            if command == "snapshot":
                return {"result": deepcopy(self.snapshot)}
            if command == "status_snapshot":
                return {"result": {"epoch": self.snapshot["epoch"], "sidebar": deepcopy(self.snapshot["sidebar"]), "mcp": []}}
            assert command == "monitor_snapshot"
            old = {"epoch": 4, "monitor": {"revision": 2, "children": [{"sessionId": "old-result"}]}}
            self.entered.set()
            await self.release.wait()
            return {"result": old}

        def subscribe(self, listener, **_kwargs):
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

        def emit(self, event):
            for listener in tuple(self.listeners):
                listener(event)

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    response_returned = asyncio.Event()
    original_refresh_monitor = view.refresh_monitor

    async def refresh_monitor_barrier():
        result = await original_refresh_monitor()
        response_returned.set()
        return result

    view.refresh_monitor = refresh_monitor_barrier  # type: ignore[method-assign]
    async with app.run_test():
        facade.emit({"type": "subagent_monitor_invalidated", "epoch": 4})
        app._flush_pending_ui_events()
        app._flush_monitor_refresh()
        await facade.entered.wait()
        facade.snapshot = {"epoch": 5, "sidebar": {"sessionId": "new"}, "messages": [],
                           "monitor": {"revision": 0, "children": [{"sessionId": "new-child"}]}}
        await view.refresh()
        app._bind_session()
        rendered = []
        app._render_agents_panel = lambda: rendered.append("paint")  # type: ignore[method-assign]
        facade.release.set()
        # There is no await between this wrapper's signal and the app's epoch
        # guard, so the barrier proves the stale reply finished reduction.
        await response_returned.wait()
        assert app._monitor_child("new-child") is not None
        assert app._monitor_child("old-result") is None
        assert rendered == []


def test_tui_host_ignores_inflight_old_monitor_notification_after_epoch_rebind() -> None:
    class Monitor:
        def __init__(self) -> None:
            self.listener = None

        def subscribe(self, listener):
            self.listener = listener
            return lambda: None

    class Session:
        def __init__(self) -> None:
            self.subagent_monitor = Monitor()
            self.events = []

        def _emit(self, event):
            self.events.append(event)

    old, new = Session(), Session()
    runtime_host = SimpleNamespace(session=old)
    host = TuiRuntimeHost(runtime_host, None)
    old_callback = old.subagent_monitor.listener
    runtime_host.session = new
    host._epoch += 1  # Match the runtime transaction before monitor rebinding.
    host._bind_monitor()

    old_callback({"type": "updated", "sessionId": "old-child", "revision": 1})
    new.subagent_monitor.listener({"type": "updated", "sessionId": "new-child", "revision": 1})

    assert old.events == []
    assert new.events == [{
        "type": "subagent_monitor_invalidated", "sessionId": "new-child",
        "revision": 1, "changeType": "updated",
    }]


@pytest.mark.asyncio
async def test_tui_host_dispatch_rebinds_session_bridge_for_all_replacements(monkeypatch) -> None:
    """Every session-changing dispatch keeps exactly one current bridge alive."""
    from one.core.session_manager import SessionManager

    class Session:
        def __init__(self, session_id):
            self.session_id = session_id
            self.listeners = []
            self.subagent_monitor = None
            self.session_manager = SimpleNamespace(cwd="/tmp", session_dir="/tmp/sessions")

        def subscribe(self, listener):
            self.listeners.append(listener)

            def off():
                self.listeners.remove(listener)

            return off

        def emit(self, event):
            for listener in tuple(self.listeners):
                listener(event)

        async def navigate_tree(self, _entry_id, _options):
            return {"ok": True}

    class Owner:
        def __init__(self, sessions):
            self.sessions = iter(sessions)
            self.session = next(self.sessions)
            self.fail_switch = False
            self.noop_fork = False

        def _replace(self):
            self.session = next(self.sessions)

        async def new_session(self, _options):
            self._replace()

        async def switch_session(self, _path):
            if self.fail_switch:
                raise RuntimeError("switch failed")
            self._replace()

        async def fork(self, _entry_id):
            if self.noop_fork:
                return {"ok": True}
            self._replace()
            return {"ok": True}

        async def dispose(self):
            return None

    sessions = [Session(name) for name in ("old", "new", "switched", "forked", "navigated")]
    owner = Owner(sessions)
    host = TuiRuntimeHost(owner, None)
    host._snapshot = lambda: {"epoch": host._epoch, "sidebar": {}, "messages": []}  # type: ignore[method-assign]
    seen = []
    host.subscribe(seen.append)

    def assert_current(session, epoch):
        session.emit({"type": "thinking_delta", "delta": session.session_id})
        assert seen[-1] == {
            "type": "thinking_delta", "delta": session.session_id,
            "epoch": epoch, "sourceSessionId": session.session_id,
        }
        assert len(session.listeners) == 1

    def assert_rejected(callback, label):
        count = len(seen)
        callback({"type": "thinking_delta", "delta": label})
        assert len(seen) == count

    # A failed switch must not detach the live current-session listener.
    owner.fail_switch = True
    monkeypatch.setattr(
        SessionManager, "list", staticmethod(lambda *_args: [SimpleNamespace(path="/tmp/target", id="target")]),
    )
    with pytest.raises(RuntimeError, match="switch failed"):
        await host.dispatch("switch_session", {"path": "/tmp/target", "id": "target"})
    assert_current(sessions[0], 0)

    old_callback = sessions[0].listeners[0]
    await host.dispatch("new_session", {})
    assert host._epoch == 1
    assert_rejected(old_callback, "late-new")
    assert_current(sessions[1], 1)
    assert sessions[0].listeners == []

    old_callback = sessions[1].listeners[0]
    owner.fail_switch = False
    await host.dispatch("switch_session", {"path": "/tmp/target", "id": "target"})
    assert host._epoch == 2
    assert_rejected(old_callback, "late-switch")
    assert_current(sessions[2], 2)

    # AgentSessionRuntimeHost.fork may have no branch path to replace with.
    # That is a successful no-op, not a new epoch or a listener rebind.
    owner.noop_fork = True
    current_callback = sessions[2].listeners[0]
    await host.dispatch("ui", {"operation": "fork", "payload": {"entryId": "entry"}})
    assert host._epoch == 2
    assert sessions[2].listeners == [current_callback]
    assert_current(sessions[2], 2)

    old_callback = sessions[2].listeners[0]
    owner.noop_fork = False
    await host.dispatch("ui", {"operation": "fork", "payload": {"entryId": "entry"}})
    assert host._epoch == 3
    assert_rejected(old_callback, "late-fork")
    assert_current(sessions[3], 3)

    async def navigate_tree(_entry_id, _options):
        owner._replace()
        return {"ok": True}

    sessions[3].navigate_tree = navigate_tree
    old_callback = sessions[3].listeners[0]
    await host.dispatch("ui", {
        "operation": "navigate",
        "payload": {"entryId": "entry", "summarize": False, "customInstructions": None},
    })
    assert host._epoch == 4
    assert_rejected(old_callback, "late-navigate")
    assert_current(sessions[4], 4)

    await host.dispose()
    assert sessions[4].listeners == []


@pytest.mark.asyncio
async def test_tui_host_uses_explicit_detached_session_and_control_commands() -> None:
    """The host, rather than Textual, owns session and settings mutations."""
    calls: list[tuple[str, object]] = []

    class Settings:
        def set_theme(self, value): calls.append(("theme", value))
        def set_retry_mode(self, value): calls.append(("retry", value))
        def set_bash_show_output(self, value): calls.append(("bash", value))
        def set_default_provider(self, value): calls.append(("provider", value))
        def set_default_model(self, value): calls.append(("model", value))

    class Session:
        settings_manager = Settings()
        def set_thinking_level(self, value): calls.append(("thinking", value))
        def set_auto_retry_enabled(self, value): calls.append(("autoRetry", value))
        async def set_model(self, value): calls.append(("setModel", value.id))
        model_registry = SimpleNamespace(resolve=lambda provider, model, allow_dynamic: SimpleNamespace(provider=provider, id=model))

    session = Session()
    runtime_host = SimpleNamespace(session=session)
    host = TuiRuntimeHost(runtime_host, None)
    async def snapshot():
        return {"epoch": host._epoch, "sidebar": {}}
    host.snapshot = snapshot  # type: ignore[method-assign]

    await host.dispatch("ui", {"operation": "set_theme", "payload": {"theme": "ocean"}})
    await host.dispatch("ui", {"operation": "set_retry", "payload": {"mode": "unlimited"}})
    await host.dispatch("ui", {
        "operation": "set_model",
        "payload": {"provider": "stub", "model": "temporary", "save_default": False},
    })
    await host.dispatch("ui", {
        "operation": "set_model",
        "payload": {"provider": "stub", "model": "saved", "save_default": True},
    })
    # The original two-field DTO remains a compatible request to save the model.
    await host.dispatch("ui", {"operation": "set_model", "payload": {"provider": "stub", "model": "legacy"}})
    with pytest.raises(ValueError, match="invalid TUI operation payload"):
        await host.dispatch("ui", {"operation": "set_theme", "payload": {"theme": "ocean", "extra": True}})
    with pytest.raises(ValueError, match="invalid TUI runtime command payload"):
        await host.dispatch("switch_session", {"path": "/tmp/session"})

    assert calls == [
        ("theme", "ocean"), ("retry", "unlimited"), ("autoRetry", True),
        ("setModel", "temporary"),
        ("setModel", "saved"), ("provider", "stub"), ("model", "saved"),
        ("setModel", "legacy"), ("provider", "stub"), ("model", "legacy"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"provider": "stub", "model": "m", "save_default": "false"},
    {"provider": "stub", "model": "m", "save_default": 0},
    {"provider": "stub", "model": "m", "save_default": False, "extra": True},
])
async def test_tui_host_rejects_invalid_set_model_save_default_payloads(payload) -> None:
    """The optional model persistence flag is boolean-only and exact-shaped."""
    calls: list[tuple[str, object]] = []

    class Settings:
        def set_default_provider(self, value): calls.append(("provider", value))
        def set_default_model(self, value): calls.append(("model", value))

    class Session:
        settings_manager = Settings()
        model_registry = SimpleNamespace(resolve=lambda *args: SimpleNamespace(provider="stub", id="m"))
        async def set_model(self, value): calls.append(("setModel", value.id))

    host = TuiRuntimeHost(SimpleNamespace(session=Session()), None)

    with pytest.raises(ValueError, match="invalid TUI operation payload: set_model"):
        await host.dispatch("ui", {"operation": "set_model", "payload": payload})
    assert calls == []


@pytest.mark.asyncio
async def test_tui_host_streaming_set_model_does_not_mutate_model_or_settings() -> None:
    """A streaming response rejects model selection before any persistent side effect."""
    calls: list[tuple[str, object]] = []

    class Settings:
        def set_default_provider(self, value): calls.append(("provider", value))
        def set_default_model(self, value): calls.append(("model", value))

    class Session:
        is_streaming = True
        settings_manager = Settings()
        model_registry = SimpleNamespace(resolve=lambda *args: calls.append(("resolve", args)))
        async def set_model(self, value): calls.append(("setModel", value))

    host = TuiRuntimeHost(SimpleNamespace(session=Session()), None)

    with pytest.raises(ValueError, match="model changes are unavailable while a response is streaming"):
        await host.dispatch("ui", {
            "operation": "set_model",
            "payload": {"provider": "stub", "model": "m", "save_default": True},
        })
    assert calls == []


def test_tui_snapshot_projection_stays_below_command_result_cap() -> None:
    """A 500-entry reload must not be rejected by the facade result cap."""
    session = type("Session", (), {
        "messages": [{"role": "assistant", "content": "x" * 32_768} for _ in range(500)],
    })()
    host = object.__new__(TuiRuntimeHost)
    host._epoch = 4
    host._session = lambda: session
    host._sidebar = lambda: {"model": "fake/model"}

    snapshot = host._snapshot()

    assert len(snapshot["messages"]) <= 500
    assert any("omitted" in row["content"] for row in snapshot["messages"])
    assert len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")) < 64 * 1024


def test_tui_snapshot_normalizes_mcp_state_without_schemas() -> None:
    """The detached snapshot exposes one display DTO for every transition."""
    host = object.__new__(TuiRuntimeHost)
    host._mcp = SimpleNamespace(server_status=lambda: [
        {"name": "run", "enabled": True, "running": True, "transport": "stdio", "runtimeState": "running", "tools": ["x"], "schema": {"secret": "no"}},
        {"name": "retry", "enabled": True, "running": False, "transport": "http", "runtimeState": "retrying", "error": "retrying", "tools": [], "schema": {"secret": "no"}},
        {"name": "off", "enabled": False, "running": False, "runtimeState": "disabled", "tools": []},
    ])
    statuses = host._mcp_snapshot()
    assert statuses == [
        {"name": "run", "enabled": True, "running": True, "transport": "stdio", "runtimeState": "running", "available": True, "toolCount": 1, "error": ""},
        {"name": "retry", "enabled": True, "running": False, "transport": "http", "runtimeState": "retrying", "available": False, "toolCount": 0, "error": "retrying"},
        {"name": "off", "enabled": False, "running": False, "transport": "", "runtimeState": "disabled", "available": False, "toolCount": 0, "error": ""},
    ]


def test_tui_status_and_monitor_projections_do_not_walk_full_snapshot_or_stats() -> None:
    """The ten-Hz paint path must remain independent of transcript accounting."""
    class Settings:
        def get_bash_show_output(self): return True
        def get_theme(self): return "default"
        def get_tui_info_panel(self): return "top"
        def get_retry_mode(self): return "on"
        def get_subagents_enabled(self): return True
        def get_tui_tool_result_preview_lines(self): return 100

    class Session:
        model = SimpleNamespace(provider="stub", id="model")
        session_id = "current"
        session_manager = SimpleNamespace(cwd="/tmp", session_dir="/tmp")
        thinking_level, temperature, is_streaming, temperature_mode = "medium", 0.5, False, "balanced"
        is_compacting, approval_callback, subagents_hard_disabled = False, None, False
        settings_manager = Settings()
        active_tools, pending_message_count = [], 0
        steering_mode, follow_up_mode = "queue", "queue"
        messages = property(lambda _self: (_ for _ in ()).throw(AssertionError("history accessed")))
        model_registry = property(lambda _self: (_ for _ in ()).throw(AssertionError("catalogue accessed")))
        def get_pending_queues(self): return {"steering": [], "followUp": []}
        def get_context_usage(self): raise AssertionError("context stats accessed")
        def get_session_stats(self): raise AssertionError("session stats accessed")
        subagent_monitor = SimpleNamespace(snapshot=lambda: {"revision": 1, "children": []})

    host = object.__new__(TuiRuntimeHost)
    host._epoch, host._session, host._mcp = 3, lambda: Session(), None
    host._sidebar_expensive = None

    status = host.status_snapshot()
    monitor = host.monitor_snapshot()
    assert status["epoch"] == monitor["epoch"] == 3
    assert status["sidebar"]["contextKnown"] is False
    assert monitor["monitor"] == {"revision": 1, "children": []}


def test_tui_status_and_monitor_dtos_fit_48k_with_maximum_bounded_children() -> None:
    session = SimpleNamespace(subagent_monitor=SimpleNamespace(snapshot=lambda: {
        "revision": 1,
        "children": [
            {"sessionId": str(index), "task": "x" * 50_000, "outputTail": "y" * 50_000,
             "timeline": [{"text": "z" * 50_000, "args": "a" * 50_000} for _ in range(16)]}
            for index in range(20)
        ],
    }))
    host = object.__new__(TuiRuntimeHost)
    host._epoch, host._session = 7, lambda: session
    host._sidebar = lambda: {"sessionId": "s"}  # type: ignore[method-assign]
    host._mcp = SimpleNamespace(server_status=lambda: [
        {"name": str(index), "enabled": True, "error": "e" * 50_000} for index in range(100)
    ])

    status = host.status_snapshot()
    monitor = host.monitor_snapshot()
    assert len(json.dumps(status, ensure_ascii=False).encode()) <= 48 * 1024
    assert len(json.dumps(monitor, ensure_ascii=False).encode()) <= 48 * 1024
    assert len(monitor["monitor"]["children"]) == 20
    assert len(status["mcp"]) == 32


@pytest.mark.asyncio
async def test_session_switches_clear_cached_expensive_sidebar_before_success_or_failure(monkeypatch) -> None:
    old = SimpleNamespace(session_manager=SimpleNamespace(cwd="/tmp", session_dir="/tmp/sessions"))
    new = SimpleNamespace(session_manager=SimpleNamespace(cwd="/tmp", session_dir="/tmp/sessions"))

    class Owner:
        session = old
        async def switch_session(self, _path): self.session = new

    host = object.__new__(TuiRuntimeHost)
    host._host, host._epoch = Owner(), 2
    host._session = lambda: host._host.session
    host._approvals, host._approval_active = deque(), None
    host._sidebar_expensive = {"usage": {"percent": 99}, "stats": {"cost": 12}}
    host._bind_session_events = lambda: None
    host._bind_monitor = lambda: None
    host._snapshot = lambda: {"cache": host._sidebar_expensive}  # type: ignore[method-assign]

    monkeypatch.setattr(SessionManager, "list", staticmethod(lambda *_args: []))
    with pytest.raises(ValueError, match="no longer available"):
        await host.switch_session("/tmp/missing", "missing")
    assert host._sidebar_expensive is None

    host._sidebar_expensive = {"usage": {"percent": 99}, "stats": {"cost": 12}}
    monkeypatch.setattr(SessionManager, "list", staticmethod(lambda *_args: [SimpleNamespace(path="/tmp/new", id="new")]))
    assert await host.switch_session("/tmp/new", "new") == {"cache": None}
    assert host._epoch == 3


@pytest.mark.asyncio
async def test_session_list_page_is_byte_bounded_and_preserves_unicode_offsets(tmp_path) -> None:
    """The detached browser can page every session without a fixed row limit."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    for index in range(105):
        (session_dir / f"{index:03}.jsonl").write_text(
            "\n".join((
                json.dumps({"type": "session", "id": f"id-{index}", "timestamp": "2026-01-01T00:00:00+00:00", "cwd": str(tmp_path)}),
                json.dumps({"type": "session_info", "name": f"会話{index}-" + "😀" * 1_000}),
            )) + "\n",
            encoding="utf-8",
        )
    host = object.__new__(TuiRuntimeHost)
    host._host = SimpleNamespace(session=SimpleNamespace(
        session_manager=SimpleNamespace(cwd=str(tmp_path), session_dir=str(session_dir)),
    ))

    offset, ids = 0, []
    while offset is not None:
        page = await host.dispatch("session_list_page", {"offset": offset, "limit": 200})
        assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 48 * 1024
        assert all(set(item) == {"path", "id", "name", "cwd", "modified", "messageCount"} for item in page["sessions"])
        ids.extend(item["id"] for item in page["sessions"])
        expected = offset + len(page["sessions"])
        assert page["nextOffset"] == (expected if expected < 105 else None)
        offset = page["nextOffset"]

    assert len(ids) == 105
    assert set(ids) == {f"id-{index}" for index in range(105)}
    assert "session_list_page" in TUI_COMMANDS


@pytest.mark.asyncio
async def test_streaming_session_switch_rejects_before_listing_or_side_effects(monkeypatch) -> None:
    session = SimpleNamespace(
        is_streaming=True,
        session_manager=SimpleNamespace(cwd="/tmp", session_dir="/tmp/sessions"),
    )
    owner = SimpleNamespace(session=session)
    host = object.__new__(TuiRuntimeHost)
    host._host, host._epoch = owner, 2
    host._session = lambda: host._host.session
    host._sidebar_expensive = {"usage": {"percent": 99}}
    host._close_waits = lambda _reason: pytest.fail("streaming rejection must not close waits")
    monkeypatch.setattr(SessionManager, "list", staticmethod(lambda *_args: pytest.fail("streaming rejection must not list sessions")))

    with pytest.raises(ValueError, match="unavailable while a response is streaming"):
        await host.switch_session("/tmp/target", "target")
    assert host._sidebar_expensive == {"usage": {"percent": 99}}


@pytest.mark.asyncio
async def test_session_switch_rejects_stale_id_before_waits(monkeypatch) -> None:
    session = SimpleNamespace(
        is_streaming=False,
        session_manager=SimpleNamespace(cwd="/tmp", session_dir="/tmp/sessions"),
    )
    host = object.__new__(TuiRuntimeHost)
    host._host, host._epoch = SimpleNamespace(session=session), 2
    host._session = lambda: host._host.session
    host._sidebar_expensive = None
    host._close_waits = lambda _reason: pytest.fail("stale IDs must not close waits")
    monkeypatch.setattr(
        SessionManager,
        "list",
        staticmethod(lambda *_args: [SimpleNamespace(path="/tmp/target", id="current")]),
    )

    with pytest.raises(ValueError, match="no longer available"):
        await host.switch_session("/tmp/target", "stale")


def test_tui_snapshot_whole_document_is_bounded_and_keeps_latest_control_state() -> None:
    """Combined registry/MCP/monitor/history pressure cannot evict controls."""
    class Registry:
        def get_available(self): return [object()] * 20_000
    session = type("Session", (), {
        "messages": [{"role": "assistant", "content": f"{index}:" + "x" * 6000} for index in range(500)],
        "model_registry": Registry(),
        "subagent_monitor": SimpleNamespace(snapshot=lambda: {"revision": 1, "children": [
            {"sessionId": str(i), "task": "y" * 20_000} for i in range(100)
        ]}),
        "get_pending_questions": lambda self: [{"id": "q", "question": "z" * 20_000}],
    })()
    host = object.__new__(TuiRuntimeHost)
    host._epoch = 9
    host._session = lambda: session
    host._sidebar = lambda: {"sessionId": "s", "model": "p/m", "huge": "x" * 100_000}
    host._mcp = SimpleNamespace(server_status=lambda: [{"name": "m", "schema": "s" * 100_000}])
    host._approval_active = {"id": "a", "tool": "bash", "origin": "main", "displayArgs": "x" * 20_000}
    host._startup = {"mcpErrors": ["x" * 20_000] * 100, "resourceDiagnostics": {"x" * 500: ["y" * 20_000]}}

    snapshot = host._snapshot()

    assert len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")) < 60 * 1024
    assert snapshot["epoch"] == 9
    assert snapshot["approval"]["id"] == "a"
    assert snapshot["questions"][0]["id"] == "q"
    assert any("499:" in row["content"] for row in snapshot["messages"])


def test_tui_snapshot_keeps_large_tool_evidence_identity_and_monitor_details() -> None:
    evidence_id = "evidence-1"
    session = SimpleNamespace(
        messages=[{"role": "toolResult", "content": json.dumps({"evidenceId": evidence_id, "outputText": "x" * 10_000})}],
        model_registry=SimpleNamespace(get_available=lambda: []),
        subagent_monitor=SimpleNamespace(snapshot=lambda: {"revision": 1, "children": [{
            "sessionId": "child", "outputTail": "tail", "timeline": [{"kind": "result", "text": "detail"}],
        }]}),
        get_pending_questions=lambda: [],
    )
    host = object.__new__(TuiRuntimeHost)
    host._epoch, host._session, host._sidebar, host._mcp, host._approval_active, host._startup = 1, lambda: session, lambda: {}, None, None, {}
    snapshot = host._snapshot()
    assert snapshot["messages"][0]["evidenceId"] == evidence_id
    assert snapshot["monitor"]["children"][0]["timeline"][0]["text"] == "detail"


def test_evidence_page_projects_only_sanitized_result_and_uses_byte_pages() -> None:
    secret = "Bearer split-secret"
    raw = {"outputText": "a" * 16_000 + secret + "\\\"\x00", "args": {"command": "do-not-show"}, "token": "nope"}
    session = SimpleNamespace(session_manager=SimpleNamespace(read_evidence=lambda _id: {"rawResult": raw}))
    host = object.__new__(TuiRuntimeHost)
    host._epoch, host._session = 2, lambda: session
    first = host.evidence_page("id", 0, 2)
    assert len(json.dumps(first, ensure_ascii=False).encode()) < 64 * 1024
    assert "split-secret" not in first["text"] and "do-not-show" not in first["text"]
    assert first["nextOffset"] is not None
    last = host.evidence_page("id", first["nextOffset"], 2)
    assert "split-secret" not in last["text"]
    with pytest.raises(ValueError, match="stale"):
        host.evidence_page("id", 0, 1)


def test_evidence_page_rejects_unicode_mid_codepoint_offsets() -> None:
    session = SimpleNamespace(session_manager=SimpleNamespace(
        read_evidence=lambda _id: {"rawResult": {"outputText": "é" * 8_000}}
    ))
    host = object.__new__(TuiRuntimeHost)
    host._epoch, host._session = 2, lambda: session
    first = host.evidence_page("id", 0, 2)
    assert first["nextOffset"] is not None
    assert first["text"].endswith("é")
    mid_codepoint = len(b'{"outputText":"') + 1
    with pytest.raises(ValueError, match="invalid evidence offset"):
        host.evidence_page("id", mid_codepoint, 2)


def _bootstrap(**overrides: object) -> TuiBootstrap:
    values: dict[str, object] = {
        "cwd": "/work", "agent_dir": "/agent", "session_path": None,
        "session_dir": None, "provider": None, "model": None, "api_key": None,
        "thinking": None, "temperature": None, "temperature_mode": None, "tools": (),
    }
    values.update(overrides)
    return TuiBootstrap(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools", "no_tools", "expected_tools"),
    [((), False, None), ((), True, []), (("read",), False, ["read"])],
)
async def test_tui_worker_bootstrap_reloads_before_runtime_and_preserves_tool_selection(
    monkeypatch: pytest.MonkeyPatch, tools: tuple[str, ...], no_tools: bool, expected_tools: list[str] | None,
) -> None:
    import one.core.tui_runtime_host as module

    calls: list[str] = []
    captured: dict[str, object] = {}

    class Settings:
        @classmethod
        def create(cls, *_args): return cls()
        def get_default_provider(self): return "configured"
        def get_default_model(self): return "configured-model"
        def get_default_thinking_level(self): return "off"
        def get_default_temperature(self): return 0.5
        def get_session_dir(self): return None
        def get_tool_approval(self): return False

    class Loader:
        def __init__(self, **_kwargs): pass
        async def reload(self): calls.append("reload")
        def get_skills(self): return {"diagnostics": ["bad skill"]}
        def get_extensions(self): return {"diagnostics": []}
        def get_prompts(self): return {"diagnostics": []}
        def get_themes(self): return {"diagnostics": []}

    class Registry:
        @classmethod
        def create(cls, *_args): return cls()
        def select_default(self, provider, model):
            calls.append(f"default:{provider}/{model}")
            return "selected-default"
        def all(self): return []

    class Auth:
        @classmethod
        def create(cls, *_args): return cls()

    class Managers:
        @staticmethod
        def create(cwd, session_dir): return SimpleNamespace(cwd=cwd, session_dir=session_dir)

    async def make_runtime(bootstrap, _options):
        assert calls[0] == "reload"
        captured.update(bootstrap)
        return SimpleNamespace(session=SimpleNamespace(approval_callback=None))

    monkeypatch.setattr(module, "SettingsManager", Settings)
    monkeypatch.setattr(module, "DefaultResourceLoader", Loader)
    monkeypatch.setattr(module, "ModelRegistry", Registry)
    monkeypatch.setattr(module, "AuthStorage", Auth)
    monkeypatch.setattr(module, "SessionManager", Managers)
    monkeypatch.setattr(module, "get_default_session_dir", lambda *_args: "/fallback")
    monkeypatch.setattr(module, "create_agent_session_runtime", make_runtime)

    host = await create_tui_runtime(_bootstrap(tools=tools, no_tools=no_tools, no_mcp=True))

    assert captured["model"] == "selected-default"
    assert calls[1] == "default:configured/configured-model"
    selected = [tool.name for tool in captured["tools"]]
    assert selected == (expected_tools if expected_tools is not None else list(module.DEFAULT_TOOL_NAMES))
    assert host._startup == {"mcpErrors": [], "resourceDiagnostics": {"skills": ["bad skill"]}}  # noqa: SLF001


def test_tui_worker_session_dir_falls_back_when_configured_dir_is_not_writable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import one.core.tui_runtime_host as module

    settings = SimpleNamespace(get_session_dir=lambda: "/unwritable")
    monkeypatch.setattr(module, "ensure_private_dir", lambda _path: None)
    monkeypatch.setattr(module.Path, "write_text", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("nope")))
    monkeypatch.setattr(module, "get_default_session_dir", lambda *_args: "/fallback")

    assert module._session_dir_with_fallback(_bootstrap(), settings) == "/fallback"


def test_tui_worker_startup_data_copies_mcp_errors_without_printing() -> None:
    import one.core.tui_runtime_host as module

    mcp = SimpleNamespace(errors=lambda: ["MCP server 'stub': unavailable"])
    loader = SimpleNamespace(
        get_skills=lambda: {"diagnostics": ["invalid skill"]},
        get_extensions=lambda: {"diagnostics": []},
        get_prompts=lambda: {"diagnostics": []},
        get_themes=lambda: {"diagnostics": []},
    )

    assert module._safe_startup_data(mcp, loader) == {
        "mcpErrors": ["MCP server 'stub': unavailable"],
        "resourceDiagnostics": {"skills": ["invalid skill"]},
    }


@pytest.mark.asyncio
async def test_tui_worker_bootstrap_keeps_mcp_errors_detached_and_cleans_partial_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import one.core.tui_runtime_host as module

    closed: list[str] = []

    class Settings:
        @classmethod
        def create(cls, *_args): return cls()
        def get_default_provider(self): return "p"
        def get_default_model(self): return "m"
        def get_default_thinking_level(self): return "off"
        def get_default_temperature(self): return 0.5
        def get_session_dir(self): return None
        def get_tool_approval(self): return False

    class Loader:
        def __init__(self, **_kwargs): pass
        async def reload(self): pass
        async def close(self): closed.append("loader")
        def get_skills(self): return {"diagnostics": []}
        def get_extensions(self): return {"diagnostics": []}
        def get_prompts(self): return {"diagnostics": []}
        def get_themes(self): return {"diagnostics": []}

    class Mcp:
        @classmethod
        def create(cls, _settings): return cls()
        async def start(self): pass
        async def close(self): closed.append("mcp")
        def errors(self): return ["MCP server 'stub': unavailable"]

    class Auth:
        @classmethod
        def create(cls, *_args): return cls()

    class Registry:
        @classmethod
        def create(cls, *_args): return cls()
        def select_default(self, *_args): return None

    class Managers:
        @staticmethod
        def create(cwd, session_dir): return SimpleNamespace(cwd=cwd, session_dir=session_dir)

    runtime = SimpleNamespace(session=SimpleNamespace(approval_callback=None))
    async def make_runtime(*_args): return runtime
    async def close_runtime(): closed.append("runtime")
    runtime.dispose = close_runtime

    monkeypatch.setattr(module, "SettingsManager", Settings)
    monkeypatch.setattr(module, "DefaultResourceLoader", Loader)
    monkeypatch.setattr(module, "McpManager", Mcp)
    monkeypatch.setattr(module, "AuthStorage", Auth)
    monkeypatch.setattr(module, "ModelRegistry", Registry)
    monkeypatch.setattr(module, "SessionManager", Managers)
    monkeypatch.setattr(module, "get_default_session_dir", lambda *_args: "/fallback")
    monkeypatch.setattr(module, "create_agent_session_runtime", make_runtime)
    monkeypatch.setattr(module, "_safe_startup_data", lambda *_args: (_ for _ in ()).throw(RuntimeError("later failure")))

    with pytest.raises(RuntimeError, match="later failure"):
        await create_tui_runtime(_bootstrap())

    assert closed == ["runtime", "mcp", "loader"]


@pytest.mark.asyncio
async def test_tui_worker_bootstrap_attempts_all_cleanup_after_disposer_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import one.core.tui_runtime_host as module

    closed: list[str] = []

    class Settings:
        @classmethod
        def create(cls, *_args): return cls()
        def get_default_provider(self): return "p"
        def get_default_model(self): return "m"
        def get_default_thinking_level(self): return "off"
        def get_default_temperature(self): return 0.5
        def get_session_dir(self): return None
        def get_tool_approval(self): return False

    class Loader:
        def __init__(self, **_kwargs): pass
        async def reload(self): pass
        async def close(self): closed.append("loader")
        def get_skills(self): return {"diagnostics": []}
        def get_extensions(self): return {"diagnostics": []}
        def get_prompts(self): return {"diagnostics": []}
        def get_themes(self): return {"diagnostics": []}

    class Mcp:
        @classmethod
        def create(cls, _settings): return cls()
        async def start(self): pass
        async def close(self):
            closed.append("mcp")
            raise RuntimeError("MCP cleanup failed")

    class Auth:
        @classmethod
        def create(cls, *_args): return cls()

    class Registry:
        @classmethod
        def create(cls, *_args): return cls()
        def select_default(self, *_args): return None

    class Managers:
        @staticmethod
        def create(cwd, session_dir): return SimpleNamespace(cwd=cwd, session_dir=session_dir)

    runtime = SimpleNamespace(session=SimpleNamespace(approval_callback=None))
    async def make_runtime(*_args): return runtime
    async def dispose_runtime():
        closed.append("runtime")
        raise RuntimeError("runtime cleanup failed")
    runtime.dispose = dispose_runtime

    monkeypatch.setattr(module, "SettingsManager", Settings)
    monkeypatch.setattr(module, "DefaultResourceLoader", Loader)
    monkeypatch.setattr(module, "McpManager", Mcp)
    monkeypatch.setattr(module, "AuthStorage", Auth)
    monkeypatch.setattr(module, "ModelRegistry", Registry)
    monkeypatch.setattr(module, "SessionManager", Managers)
    monkeypatch.setattr(module, "get_default_session_dir", lambda *_args: "/fallback")
    monkeypatch.setattr(module, "create_agent_session_runtime", make_runtime)
    monkeypatch.setattr(module, "_safe_startup_data", lambda *_args: (_ for _ in ()).throw(ValueError("construction failure")))

    with pytest.raises(ValueError, match="construction failure"):
        await create_tui_runtime(_bootstrap())

    assert closed == ["runtime", "mcp", "loader"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["path", "clipboard", "image_only"])
async def test_tui_images_reach_provider_through_runtime(tmp_path, source) -> None:
    """Actual input -> detached view -> owner runtime -> provider keeps the image."""
    from textual.events import Paste

    from one.core.agent_session import AgentSession
    from one.core.attachments import read_blob_bytes
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.settings_manager import SettingsManager
    from one.modes.tui_mode import _OneTextualApp
    from one.providers.base import ChatResult
    from tests.test_read_image_tool import _make_png

    image_path = tmp_path / "sample.png"
    image_path.write_bytes(_make_png())
    raw = image_path.read_bytes()
    captured = []
    done = threading.Event()

    class Loader:
        cwd = str(tmp_path)

        def get_system_prompt(self, selected_tools=None):
            return "Test agent."

    class Provider:
        async def chat(self, api_key, model, messages, thinking_level, images=None, storage_dir="", **kwargs):
            captured.append((images, storage_dir))
            done.set()
            return ChatResult(
                text='{"tool":"finish","args":{"summary":"image received","goal_success":true}}',
                raw={}, usage={}, stop_reason="stop",
            )

    async def factory(_spec):
        auth = AuthStorage.in_memory()
        auth.set_runtime_api_key("chatgpt", "test-key")
        registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
        session = AgentSession(
            SessionManager.create(str(tmp_path), str(tmp_path / "sessions")),
            SettingsManager.in_memory({"tools": {"maxSteps": 2}}),
            registry, Loader(), registry.find("chatgpt", "gpt-6.1-sol"), "medium", tools=["finish"],
        )
        session.providers = {"chatgpt": Provider()}
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")), factory,
        command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    try:
        async with app.run_test() as pilot:
            if source == "clipboard":
                app._pending_clipboard_image_bytes = raw
                text = "describe image"
            else:
                text = f'"{image_path}"' + (" describe image" if source == "path" else "")
            app.query_one("#input").post_message(Paste(text))
            await pilot.pause()
            await pilot.press("enter")
            for _ in range(60):
                await pilot.pause(0.02)
                if done.is_set():
                    break
            assert done.is_set(), "Prompt did not reach provider"
            images, storage_dir = captured[0]
            assert images is not None and len(images) == 1
            assert read_blob_bytes(storage_dir, images[0]["blob_hash"]) == raw
    finally:
        await facade.close()
        assert facade.finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("images", ["bad", [{}], [{"blob_hash": "../bad", "mime": "image/png"}], [{"blob_hash": "a" * 64, "mime": "image/png"}], [{"blob_hash": "a" * 64, "mime": "image/png", "path": "/tmp/private"}], [{}] * 5])
async def test_runtime_rejects_invalid_image_references(tmp_path, images) -> None:
    from one.core.attachments import AttachmentValidationError

    host = object.__new__(TuiRuntimeHost)
    host._initial_image_paths = ()
    host._session = lambda: SimpleNamespace(_storage_dir=str(tmp_path))
    with pytest.raises(AttachmentValidationError):
        await host.dispatch("prompt", {"text": "describe", "images": images})


@pytest.mark.parametrize("enabled,hard", [(False, False), (True, False), (False, True)])
def test_detached_subagent_hard_ceiling_is_independent_of_toggle(enabled: bool, hard: bool) -> None:
    view = TuiSessionView(SimpleNamespace())
    view.apply_status_snapshot({"sidebar": {"subagents": enabled, "subagentsHardDisabled": hard}})
    assert view.subagents_hard_disabled is hard


@pytest.mark.asyncio
@pytest.mark.parametrize("hard", [False, True])
async def test_detached_ctrl_s_can_reenable_but_cannot_override_cli_ceiling(hard: bool) -> None:
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self) -> None:
            self.enabled = False
            self.toggles: list[bool] = []

        async def command(self, command, payload=None):
            if command == "ui":
                assert payload["operation"] == "set_subagents"
                self.enabled = payload["payload"]["enabled"]
                self.toggles.append(self.enabled)
            return {"result": {"epoch": 1, "sidebar": {
                "theme": "default", "subagents": self.enabled, "subagentsHardDisabled": hard,
                "bashOutput": True, "retry": "on", "cooperation": False,
            }, "messages": []}}

        def subscribe(self, _listener):
            return lambda: None

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        await pilot.press("ctrl+s")
        await pilot.pause()
        if hard:
            assert not facade.toggles
            assert "--no-subagents" in "\n".join(app._stream_lines)
        else:
            assert facade.toggles == [True]
            assert view.snapshot["sidebar"]["subagents"] is True
            await pilot.press("ctrl+s")
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert facade.toggles == [True, False, True]
            assert "--no-subagents" not in "\n".join(app._stream_lines)


@pytest.mark.asyncio
async def test_detached_agent_history_stays_visible_during_refresh_and_revision_retry() -> None:
    from textual.widgets import Static

    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self):
            self.listeners = []
            self.revision = 1
            self.calls = 0
            self.entered = asyncio.Queue()
            self.releases = [asyncio.Event(), asyncio.Event()]

        async def command(self, command, _payload=None):
            monitor = {"revision": self.revision, "children": [{"sessionId": "child"}]}
            if command == "snapshot":
                return {"result": {"epoch": 1, "sidebar": {"sessionId": "s"}, "messages": [], "monitor": monitor}}
            if command == "status_snapshot":
                return {"result": {"epoch": 1, "sidebar": {"sessionId": "s"}, "mcp": []}}
            if command == "monitor_snapshot":
                return {"result": {"epoch": 1, "monitor": monitor}}
            assert command == "agent_inspector_page"
            self.calls += 1
            number = self.calls
            if number > 1:
                await self.entered.put(number)
                await self.releases[number - 2].wait()
            return {"result": {"epoch": 1, "durable": True,
                               "entries": [{"kind": "response", "text": f"history {number}"}]}}

        def subscribe(self, listener, **_kwargs):
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        app._agents_panel_open = True
        app._agent_follow = False
        app._render_agents_panel()
        await pilot.pause()
        content = app.query_one("#agents_content", Static)
        assert "history 1" in str(content.content)
        facade.revision = 2
        app._monitor_dirty = True
        app._flush_monitor_refresh()
        assert await asyncio.wait_for(facade.entered.get(), 2) == 2
        assert "history 1" in str(content.content)
        facade.revision = 3
        app._monitor_dirty = True
        app._flush_monitor_refresh()
        await pilot.pause()
        assert "history 1" in str(content.content)
        facade.releases[0].set()
        assert await asyncio.wait_for(facade.entered.get(), 2) == 3
        assert "history 2" in str(content.content)
        facade.releases[1].set()
        await pilot.pause()
        assert "history 3" in str(content.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["open", "token", "epoch", "panel"])
async def test_agent_link_detached_response_races(outcome: str) -> None:
    from one.modes.tui_mode import _OneTextualApp

    class Facade:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def command(self, command, _payload=None):
            if command == "snapshot":
                return {"result": {"epoch": 1, "sidebar": {"sessionId": "s"}, "messages": [],
                                   "monitor": {"revision": 1, "children": []}}}
            if command == "status_snapshot":
                return {"result": {"epoch": 1, "sidebar": {"sessionId": "s"}, "mcp": []}}
            if command == "monitor_snapshot":
                return {"result": {"epoch": 1, "monitor": {"revision": 1, "children": []}}}
            if command == "agent_inspector_page":
                return {"result": {"epoch": 1, "durable": True, "entries": []}}
            assert command == "agent_link_page"
            self.entered.set()
            await self.release.wait()
            return {"result": {"epoch": 1, "page": {"offset": 20, "hasMore": False,
                                                       "children": [{"sessionId": "child"}]}}}

        def subscribe(self, listener, **_kwargs):
            return lambda: None

    facade = Facade()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test() as pilot:
        app._stream_lines = ["Tool: spawn_subagent"]
        app._agent_link_tokens[1] = (app._monitor_generation, "child", 0, 1)
        app._agent_link_labels[1] = "[view]"
        app._agent_links_by_line[0] = (1,)
        app.action_open_agent_link(1)
        await asyncio.wait_for(facade.entered.wait(), 2)
        if outcome == "token":
            app._clear_agent_link_metadata()
        elif outcome == "epoch":
            view._snapshot["epoch"] = 2
        elif outcome == "panel":
            app._close_agents_panel()
        facade.release.set()
        await pilot.pause()
        assert app._agents_panel_open is (outcome == "open")
        assert app._selected_agent_id == ("child" if outcome == "open" else None)


@pytest.mark.asyncio
async def test_detached_handoff_facade_owner_loop_and_stale_epoch(tmp_path):
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _submit
    from tests.test_handoff import make_host

    calls = []

    async def factory(_spec):
        host = make_host(tmp_path)
        original = host.handoff

        async def handoff(goal, brief):
            calls.append(threading.get_ident())
            return await original(goal, brief)

        host.handoff = handoff
        return TuiRuntimeHost(host, None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory, command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    view = TuiSessionView(facade)
    await view.refresh()
    app = _OneTextualApp(view, runtime_host=object())
    try:
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/handoff goal | brief")
            assert view.epoch == 1
            assert "Original session unchanged" in "\n".join(app._stream_lines)
            assert calls and calls[0] != threading.get_ident()
            with pytest.raises(ValueError, match="Session changed"):
                await facade.handoff("stale", "brief", 0)
            assert view.epoch == 1
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_facade_forwards_bounded_compaction_progress(tmp_path) -> None:
    """T041: compaction_progress forwards only phase/tier/elapsed/attempt."""
    from one.core.agent_runtime_facade import _event_projection
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    events = []
    host.subscribe(events.append)
    host._schedule_sidebar_refresh = lambda epoch: None
    session._emit({
        "type": "compaction_progress", "reason": "auto_preflight", "phase": "summarizing",
        "tier": "L2", "elapsedMs": 42, "attempt": 1,
        # Anything below must NOT cross the boundary.
        "summary": "secret prompt text", "prompt": "raw", "raw": "x",
    })
    assert events, "progress event must be forwarded"
    # The facade boundary (not the raw session subscription) performs the
    # allowlist projection; verify it drops prompt/summary/raw content.
    dto = _event_projection({"type": "compaction_progress", "reason": "auto_preflight",
                             "phase": "summarizing", "tier": "L2", "elapsedMs": 42,
                             "attempt": 1,
                             # Anything below must NOT cross the boundary.
                             "summary": "secret prompt text", "prompt": "raw", "raw": "x",
                             "thinking": "hidden"})
    assert dto["type"] == "compaction_progress"
    assert dto["phase"] == "summarizing"
    assert dto["elapsedMs"] == 42
    assert dto["tier"] == "L2"
    assert dto["attempt"] == 1
    assert "summary" not in dto
    assert "prompt" not in dto
    assert "raw" not in dto
    assert "thinking" not in dto
    # The host still forwards the live event so the UI can render the phase.
    assert any(e.get("type") == "compaction_progress" for e in events)


@pytest.mark.asyncio
async def test_sidebar_context_health_is_bounded(tmp_path) -> None:
    """T043: the sidebar exposes real, content-free context-health metrics."""
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    sidebar = host._sidebar()
    for key in (
        "ledgerUsage", "ledgerCap", "ledgerPercent", "evidenceUsageBytes",
        "evidencePercent", "sessionBytes", "avgGrowthTokensPerTurn",
        "consecutiveFailures", "lastFailure", "lastTier", "healthWarnings",
    ):
        assert key in sidebar, key
    assert isinstance(sidebar["sessionBytes"], int)
    assert isinstance(sidebar["consecutiveFailures"], int)
    # No raw paths or message content leaked into the health fields.
    assert "/" not in str(sidebar["healthWarnings"])


@pytest.mark.asyncio
async def test_sidebar_context_health_reports_real_values(tmp_path) -> None:
    """T043: the host health panel reports live values, not the all-empty fallback.

    Regression for ``_context_health`` calling the non-existent
    ``AgentSession.get_compaction_stats`` (swallowed by a broad except), which
    blanked ``sessionBytes`` for a persistent session.
    """
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.core.types import ModelInfo
    from tests.test_compaction import _Loader

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = AgentSession(manager, SettingsManager.in_memory(), registry, _Loader(),
                         ModelInfo("openai", "health", context_window=16000), "medium")
    manager.append_message({"role": "user", "content": "hello world"})
    host = TuiRuntimeHost(SimpleNamespace(session=agent), None)
    # Health is computed on the expensive refresh path (never the 10 Hz paint).
    host._refresh_sidebar_expensive()
    sidebar = host._sidebar()
    # A persistent session writes its JSONL on append, so the real byte count is
    # non-zero (the old broken path always reported 0).
    assert sidebar["sessionBytes"] > 0
    assert sidebar["ledgerCap"] == 2000
    assert isinstance(sidebar["consecutiveFailures"], int)
    # Before the first refresh the sidebar still carries zeroed default keys.
    pristine = TuiRuntimeHost(SimpleNamespace(session=agent), None)
    assert pristine._sidebar()["sessionBytes"] == 0
