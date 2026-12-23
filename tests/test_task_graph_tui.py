"""TUI Task DAG view: detached DTO snapshot, pagination, stale revision, /graph."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest
from textual.app import App
from textual.widgets import OptionList, Static

from one.modes.tui_mode import TuiSessionView, _TaskGraphInspector
from tests.support.tui import _mk_app_session


class GraphFacade:
    def __init__(self) -> None:
        self.tasks = [
            {"taskId": f"t{i}", "title": f"Task {i}", "status": "pending", "derived": "blocked",
             "derivedReason": "waiting_for:t0", "dependencies": ["t0"] if i > 0 else [],
             "dependents": ["t1"] if i == 0 else [], "attempts": [
                 {"attemptId": f"a{i}", "number": 1, "status": "running",
                  "runNodeId": f"n{i}", "sessionId": f"s{i}"}]}
            for i in range(24)
        ]
        self.revision = 5
        self.calls: list[tuple[int, int, int | None]] = []

    async def task_graph_snapshot(self, epoch, graph_id=None, offset=0, limit=20, revision=None):
        self.calls.append((offset, limit, revision))
        if revision is not None and revision != self.revision:
            return {"result": {"epoch": epoch, "available": True, "graphId": graph_id or "g1",
                               "revision": self.revision, "stale": True, "tasks": [],
                               "totalTasks": len(self.tasks)}}
        page = self.tasks[offset:offset + limit]
        return {"result": {
            "epoch": epoch, "available": True, "graphId": graph_id or "g1", "revision": self.revision,
            "stale": False, "offset": offset, "limit": limit, "totalTasks": len(self.tasks),
            "nextOffset": offset + limit if offset + limit < len(self.tasks) else None,
            "statusCounts": {"pending": len(self.tasks)}, "tasks": page,
            "dependencies": [{"taskId": "t1", "dependsOn": "t0", "condition": "success"}],
        }}


class Harness(App):
    def __init__(self, view, graph_id=None):
        super().__init__()
        self.view = view
        self.graph_id = graph_id

    def on_mount(self) -> None:
        self.push_screen(_TaskGraphInspector(self.view, graph_id=self.graph_id))


@pytest.mark.asyncio
async def test_task_graph_view_renders_tasks_edges_and_details() -> None:
    facade = GraphFacade()
    app = Harness(TuiSessionView(facade))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, _TaskGraphInspector)
        assert screen.page_offset == 0
        listing = screen.query_one("#task-graph-list", OptionList)
        assert listing.option_count == 20
        first = str(listing.get_option_at_index(0).prompt)
        assert "t0" in first and "in 0 / out 1" in first
        detail = str(screen.query_one("#task-graph-details", Static).content)
        assert "Attempt 1" in detail and "runNode n0" in detail
        summary = str(screen.query_one("#task-graph-summary", Static).content)
        assert "rev 5" in summary and "task→task" in summary
        assert "parent→child" in summary


@pytest.mark.asyncio
async def test_task_graph_view_paginates_and_rejects_stale_revision() -> None:
    facade = GraphFacade()
    app = Harness(TuiSessionView(facade))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        screen = app.screen
        await pilot.press("n")
        await pilot.pause()
        assert screen.page_offset == 20
        assert screen.query_one("#task-graph-list", OptionList).option_count == 4
        assert facade.calls[-1][2] == 5  # pinned revision on page change
        original = screen.page
        facade.revision = 6
        await pilot.press("p")
        await pilot.pause()
        assert screen.page is original
        assert "revision changed" in str(screen.query_one("#task-graph-notice", Static).content)
        await pilot.press("r")
        await pilot.pause()
        assert screen.page_offset == 0
        assert screen.page["revision"] == 6


@pytest.mark.asyncio
async def test_slash_graph_command_opens_view_for_tui_session() -> None:
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _submit

    session = _mk_app_session(__import__("pathlib").Path("/tmp"))
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        fac = GraphFacade()
        app.session = TuiSessionView(fac)
        await _submit(app, pilot, "/graph g1")
        await pilot.pause()
        assert isinstance(app.screen, _TaskGraphInspector)
        assert app.screen.graph_id == "g1"
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_displays_mediation_source_and_policy_without_child_channel() -> None:
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(__import__("pathlib").Path("/tmp"))
    session.set_run_subagents_enabled(False)
    session.settings_manager.set_subagents_enabled(False)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._handle_session_event({
            "type": "parent_input_requested", "requestId": "req-1",
            "taskId": "task-1", "attemptId": "attempt-1", "graphId": "graph-1",
            "sourceSessionId": "child-1", "question": "Which target?",
        })
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        assert "[Mediation]" in stream
        assert "task task-1" in stream and "attempt attempt-1" in stream
        assert "Which target?" in stream
        # A parent-input question never opens the human ask_user form.
        assert app._ask_user_pending is None
        sidebar = str(app.query_one("#sidebar").content)
        assert "Subagents: off" in sidebar
        assert "paused: settings" in sidebar or "paused: run" in sidebar
        app._handle_session_event({
            "type": "parent_input_resolved", "requestId": "req-1",
            "taskId": "task-1", "attemptId": "attempt-1", "resolution": "recommended",
        })
        await pilot.pause()
        assert "resolved (recommended)" in "\n".join(app._stream_lines)


@pytest.mark.asyncio
async def test_tui_approval_summary_shows_task_and_run_source_label() -> None:
    from one.modes.tui_mode import _OneTextualApp

    app = _OneTextualApp(_mk_app_session(__import__("pathlib").Path("/tmp")))
    pending = {
        "id": "a-1", "tool": "write", "args": {},
        "origin": "child-1", "displayArgs": "{}",
        "taskId": "task-9", "attemptId": "attempt-9", "graphId": "graph-9",
        "runNodeId": "node-9", "subagent": True,
    }
    text = str(app._approval_summary(pending))
    assert "Agent: Main" not in text
    assert "Source: task task-9 · attempt attempt-9 · graph graph-9 · run node node-9" in text


@pytest.mark.asyncio
async def test_tui_view_pending_parent_inputs_routes_through_epoch_command() -> None:
    """The detached view sends the runtime epoch, never an empty payload."""
    calls: list[tuple[str, dict]] = []

    class Facade:
        async def command(self, name, payload=None):
            calls.append((name, dict(payload or {})))
            if name == "snapshot":
                return {"result": {"epoch": 3, "sidebar": {"sessionId": "s1",
                                                            "subagentsPolicy": {"effectiveEnabled": False,
                                                                                "source": "run"}},
                                   "messages": []}}
            if name == "pending_parent_inputs":
                return {"result": {"epoch": 3, "available": True, "requests": [
                    {"requestId": "req-1", "taskId": "task-1", "attemptId": "at-1",
                     "sourceSessionId": "child-1", "blocking": True, "question": "Which?"},
                ]}}
            return {"result": {"epoch": 3}}

    view = TuiSessionView(Facade())
    await view.refresh()
    reply = await view.pending_parent_inputs()
    assert calls[-1] == ("pending_parent_inputs", {"epoch": 3})
    assert reply["requests"][0]["taskId"] == "task-1"
    assert view.subagent_policy_snapshot()["source"] == "run"


@pytest.mark.asyncio
async def test_slash_parent_inputs_lists_requests_and_marks_event_kinds() -> None:
    from one.modes.tui_mode import _SLASH_COMMANDS, _OneTextualApp
    from tests.support.tui import _submit

    assert "/parent-inputs" in _SLASH_COMMANDS
    session = _mk_app_session(__import__("pathlib").Path("/tmp"))
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/parent-inputs")
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        assert "No pending parent-input requests." in stream
        app._handle_session_event({
            "type": "parent_input_requested", "requestId": "req-2",
            "taskId": "task-2", "attemptId": "attempt-2", "graphId": "graph-2",
            "sessionId": "child-2", "sourceRunNodeId": "run node-2",
            "question": "Keep compatibility?", "reason": "Spec is silent",
            "recommendation": "Keep backwards compatibility", "blocking": True,
        })
        app._handle_session_event({
            "type": "parent_input_resolved", "requestId": "req-2",
            "taskId": "task-2", "attemptId": "attempt-2", "resolution": "recommended",
            "answeredBy": "main",
        })
        app._handle_session_event({
            "type": "task_dispatch_paused", "graphId": "graph-2", "revision": 2,
            "reason": "subagents_disabled", "dispatchPaused": "subagents_disabled",
        })
        app._handle_session_event({
            "type": "task_dispatch_resumed", "graphId": "graph-2", "revision": 2,
            "previousReason": "subagents_disabled",
        })
        app._handle_session_event({
            "type": "subagent_policy_changed", "effectiveEnabled": False, "source": "run",
        })
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        # Context question is visually distinct from approval and child result.
        assert "[Mediation] context question from" in stream
        assert "agent child-2" in stream and "run node run node-2" in stream
        assert "reason: Spec is silent" in stream
        assert "recommendation: Keep backwards compatibility" in stream
        assert "resolved (recommended by main)" in stream
        assert "[Graph] dispatch paused: subagents_disabled" in stream
        assert "[Graph] dispatch resumed (previous: subagents_disabled)" in stream
        assert "[Policy] Subagents: off (source: run)" in stream
        assert app._ask_user_pending is None


@pytest.mark.asyncio
async def test_command_center_reflects_effective_subagents_policy() -> None:
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(__import__("pathlib").Path("/tmp"))
    session.set_run_subagents_enabled(False)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        actions = {action.id: action for action in app._command_center_actions()}
        assert actions["subagents"].title == "Enable subagents"


@pytest.mark.asyncio
async def test_task_graph_summary_reports_waiting_tasks_and_policy_pause() -> None:
    class WaitingFacade(GraphFacade):
        async def task_graph_snapshot(self, epoch, graph_id=None, offset=0, limit=20, revision=None):
            page = await super().task_graph_snapshot(epoch, graph_id, offset, limit, revision)
            page["result"]["statusCounts"] = {"pending": 23, "waiting_for_parent_input": 1}
            return page

    class PolicyView(TuiSessionView):
        def subagent_policy_snapshot(self):
            return {"effectiveEnabled": False, "dispatchPaused": "subagents_disabled"}

    app = Harness(PolicyView(WaitingFacade()))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        summary = str(app.screen.query_one("#task-graph-summary", Static).content)
        assert "waiting for parent input: 1" in summary
        assert "dispatch paused: subagents_disabled" in summary
