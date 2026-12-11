# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from tests.support.tui import _mk_app_session, _submit


@pytest.mark.asyncio
async def test_tui_ctrl_z_toggles_cooperation(tmp_path: Path):
    from textual.widgets import Static

    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Focus is on the Input widget; the app's priority binding for
        # ctrl+z toggles cooperation regardless of widget focus.
        input_widget = app.query_one("#input")
        assert input_widget.has_focus
        header = app.query_one("#header", Static)
        assert "Approval: off" in str(header.content)
        assert "Autonomy: on" in str(header.content)
        await pilot.press("ctrl+z")
        assert session.approval_callback is not None
        assert session.settings_manager.get_tool_approval() is True
        assert "Approval: on" in str(header.content)
        # Ctrl+Z must not move the autonomy axis.
        assert "Autonomy: on" in str(header.content)
        await pilot.press("ctrl+z")
        assert session.approval_callback is None
        assert session.settings_manager.get_tool_approval() is False
        assert "Approval: off" in str(header.content)
        # Ctrl+Y toggles only autonomy.
        await pilot.press("ctrl+y")
        await pilot.pause()
        assert session.agent_autonomous is False
        assert session.tool_approval_enabled is False
        assert "Autonomy: off" in str(header.content)


@pytest.mark.asyncio
async def test_tui_ctrl_a_no_longer_toggles_cooperation(tmp_path: Path):
    """Ctrl+A must NOT toggle cooperation anymore; it falls through to the
    focused widget's default binding (home / cursor-to-start-of-line)."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Cooperation starts OFF (approval_callback is None).
        assert session.approval_callback is None
        # Press ctrl+a — should NOT toggle cooperation.
        await pilot.press("ctrl+a")
        await pilot.pause()
        # Still OFF: ctrl+a no longer triggers toggle_cooperation.
        assert session.approval_callback is None
        # Now toggle via ctrl+z and verify it works.
        await pilot.press("ctrl+z")
        assert session.approval_callback is not None
        await pilot.press("ctrl+z")
        assert session.approval_callback is None


@pytest.mark.asyncio
async def test_tui_spinner_paused_shows_approval_wait(tmp_path: Path):
    """Approval pending no longer shows a paused label — normal spinner
    advances (approval gate is handled by the approval prompt widget)."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Arm the spinner: turn active + stale delta so evaluate_waiting is True.
        app._turn_active = True
        app._last_delta_ts = 0.0  # very old → waiting
        start_frame = app._thinking_frame
        # Set approval pending — should NOT pause the spinner anymore.
        app._approval_pending = {"tool": "bash", "args": {}}
        # tick_waiting is sync (not async), call directly.
        app._tick_waiting()
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        # No "zatwierdzenie" in the stream; frame should have advanced.
        assert "zatwierdzenie" not in stream
        # Frame must have advanced (spinner animates normally).
        assert app._thinking_frame != start_frame


@pytest.mark.asyncio
async def test_tui_spinner_paused_shows_ask_user_wait(tmp_path: Path):
    """When ask_user is pending and the spinner ticks, it shows a paused label."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._turn_active = True
        app._last_delta_ts = 0.0
        app._ask_user_pending = {"id": "x"}
        app._tick_waiting()
        await pilot.pause()
        assert "waiting for your response" in str(app.query_one("#waiting_status").render())


@pytest.mark.asyncio
async def test_tui_enabling_autonomy_clears_pending_ask_user(tmp_path: Path):
    """Ctrl+Y releases a pending question without touching approval."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Questions require autonomy off; approval stays untouched.
        session.set_agent_autonomous(False)
        app._refresh_sidebar()
        approval_before = session.tool_approval_enabled
        task = asyncio.create_task(session._ask_user({"question": "continue?"}))
        await pilot.pause()
        assert app._ask_user_pending is not None

        app.action_toggle_autonomy()
        await pilot.pause()
        assert app._ask_user_pending is None
        assert session.agent_autonomous is True
        # Enabling autonomy must not change the approval axis.
        assert session.tool_approval_enabled is approval_before
        app._turn_active = True
        app._last_delta_ts = 0.0
        app._tick_waiting()
        assert "waiting for your response" not in "\n".join(app._stream_lines)
        await task


@pytest.mark.asyncio
async def test_tui_approval_prompt_toasts(tmp_path: Path):
    """_approval_prompt must call notify (toast) with a message containing 'Approve:'
    and timeout=8.0."""
    from textual.widgets import Static

    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Capture notify calls.
        notified: list[tuple[str, dict]] = []
        original_notify = app.notify

        def capture_notify(msg, **kwargs):
            notified.append((str(msg), kwargs))
            # Also call the original so the UI works.
            try:
                original_notify(msg, **kwargs)
            except Exception:
                pass

        app.notify = capture_notify  # type: ignore[method-assign]

        # Start the approval prompt (it will block on queue.get()).
        import asyncio

        task = asyncio.create_task(app._approval_prompt("bash", {"cmd": "rm -rf /"}))
        await pilot.pause()

        # The prompt should have called notify already.
        assert len(notified) >= 1
        assert any("Approve: bash" in n for n, _ in notified)
        header = app.query_one("#header", Static)
        assert "Approval: on (pending)" in str(header.content)
        assert "awaiting approval" in str(header.content)
        # Verify timeout=8.0 is passed.
        # Find the actual call with the "Approve:" message
        approve_call = [kwargs for msg, kwargs in notified if "Approve: bash" in msg]
        assert len(approve_call) >= 1
        assert approve_call[0].get("timeout") == 8.0

        # Approval is resolved only by its dedicated control.
        app.action_approve_tool()
        await task
        assert app._approval_pending is None


@pytest.mark.asyncio
async def test_tui_ctrl_c_rejects_pending_approval_without_aborting_session(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    abort_calls = 0

    async def abort() -> None:
        nonlocal abort_calls
        abort_calls += 1

    session.abort = abort  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        approval = asyncio.create_task(app._approval_prompt("write", {"path": "secret.txt"}))
        await pilot.pause()
        assert app._approval_pending is not None

        await pilot.press("ctrl+c")

        assert await approval == (False, "aborted by user")
        assert abort_calls == 0


@pytest.mark.asyncio
async def test_tui_ctrl_c_without_pending_approval_aborts_session(tmp_path: Path) -> None:
    """The normal Ctrl+C binding remains active when no approval owns it."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    abort_calls = 0

    async def abort() -> None:
        nonlocal abort_calls
        abort_calls += 1

    session.abort = abort  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert abort_calls == 1
        assert app._approval_pending is None


@pytest.mark.asyncio
async def test_tui_main_and_child_approvals_share_fifo_overlay(tmp_path: Path) -> None:
    """Main and child requests share one labeled fail-closed FIFO overlay."""
    from one.core.agent_session import AgentSession
    from one.core.session_manager import SessionManager
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        app.action_toggle_cooperation()
        callback = session.approval_callback
        assert callback is not None
        child = AgentSession(
            SessionManager.in_memory(str(tmp_path)),
            session.settings_manager,
            session.model_registry,
            session.resource_loader,
            session.model,
            session.thinking_level,
            tools=["write"],
            approval_callback=callback,
            cooperation_state=session._cooperation_state,
        )
        main_task = asyncio.create_task(session._run_tool_call("write", {"path": "main.txt", "content": "main"}))
        child_task = asyncio.create_task(child._run_tool_call("write", {"path": "child.txt", "content": "child"}))
        await pilot.pause()
        assert app._approval_pending is not None
        assert len(app._approval_waiters) == 2
        assert "Agent: Main\n" in str(app.query_one("#approval_summary").content)

        # Main prompt remains a normal prompt and cannot resolve either request.
        prompts: list[str] = []

        async def prompt(text: str, **_kwargs: object) -> None:
            prompts.append(text)

        session.prompt = prompt  # type: ignore[method-assign]
        await _submit(app, pilot, "ordinary prompt")
        assert prompts == ["ordinary prompt"]
        assert not child_task.done()
        await pilot.press("alt+a")
        assert (await asyncio.wait_for(main_task, timeout=2))["ok"] is True
        await pilot.pause()
        assert f"Agent: Subagent — {child.session_id[:12]}\n" in str(app.query_one("#approval_summary").content)
        await pilot.press("alt+a")
        assert (await asyncio.wait_for(child_task, timeout=2))["ok"] is True


@pytest.mark.asyncio
async def test_tui_approval_controls_do_not_steal_normal_prompt_input(tmp_path: Path) -> None:
    from textual.containers import Vertical

    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    prompts: list[str] = []

    async def prompt(text: str, **_kwargs: object) -> None:
        prompts.append(text)

    session.prompt = prompt  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        approval = asyncio.create_task(app._approval_prompt("write", {"path": "x.txt", "content": "x"}))
        await pilot.pause()
        assert app.query_one("#approval_overlay", Vertical).has_class("visible")
        await _submit(app, pilot, "ordinary prompt")
        await pilot.pause()
        assert prompts == ["ordinary prompt"]
        assert not approval.done()
        await pilot.press("alt+a")
        assert await asyncio.wait_for(approval, timeout=2) == (True, "")


@pytest.mark.asyncio
async def test_tui_approval_reason_uses_its_own_field_and_enter_is_inert(tmp_path: Path) -> None:
    """Typing a reason, including Enter, cannot submit a prompt or approve."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    prompts: list[str] = []

    async def prompt(text: str, **_kwargs: object) -> None:
        prompts.append(text)

    session.prompt = prompt  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        approval = asyncio.create_task(app._approval_prompt("write", {"path": "x.txt"}))
        await pilot.pause()
        await pilot.click("#approval-reason")
        await pilot.press(*"keep it")
        await pilot.press("enter")
        await pilot.press(*"unchanged")
        assert not approval.done()
        assert prompts == []
        await pilot.press("alt+r")
        assert await approval == (False, "keep itunchanged")


@pytest.mark.asyncio
async def test_tui_approval_reason_resets_for_next_request_but_not_theme_refresh(tmp_path: Path) -> None:
    """A theme refresh preserves a current draft; FIFO promotion starts blank."""
    from one.modes.tui_mode import _OneTextualApp

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test() as pilot:
        first = asyncio.create_task(app._approval_prompt("write", {"path": "one"}))
        second = asyncio.create_task(app._approval_prompt("bash", {"command": "two"}))
        await pilot.pause()
        await pilot.click("#approval-reason")
        await pilot.press(*"first reason")
        assert app.query_one("#approval-reason").value == "first reason"
        assert app._apply_theme("fallout")
        assert app.query_one("#approval-reason").value == "first reason"
        await pilot.press("alt+r")
        assert await first == (False, "first reason")
        await pilot.pause()
        assert app.query_one("#approval-reason").value == ""
        await pilot.press("alt+r")
        assert await second == (False, "Rejected by user")


@pytest.mark.asyncio
async def test_tui_approval_queue_serializes_and_cooperation_off_rejects_all(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        session.approval_callback = app._approval_prompt
        first = asyncio.create_task(app._approval_prompt("write", {"path": "one"}))
        second = asyncio.create_task(app._approval_prompt("bash", {"command": "two"}))
        await pilot.pause()
        assert app._approval_pending is not None
        assert app._approval_pending["tool"] == "write"
        assert len(app._approval_waiters) == 2
        await pilot.press("alt+a")
        assert await first == (True, "")
        await pilot.pause()
        assert app._approval_pending is not None
        assert app._approval_pending["tool"] == "bash"
        app.action_toggle_cooperation()
        assert await second == (False, "Cooperation disabled")
        assert app._approval_pending is None


@pytest.mark.asyncio
async def test_tui_rebind_rejects_queued_approvals_and_old_callback(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    replacement = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        app.action_toggle_cooperation()
        old_callback = session.approval_callback
        assert old_callback is not None
        approval = asyncio.ensure_future(old_callback("write", {"path": "one"}))
        queued = asyncio.ensure_future(old_callback("bash", {"command": "two"}))
        await pilot.pause()
        futures = [pending["future"] for pending in app._approval_waiters]
        assert app._bound_session is session
        assert len(futures) == 2

        app.session = replacement
        app._bind_session()
        assert [future.result() for future in futures] == [(False, "Session changed")] * 2
        assert await approval == (False, "Session changed")
        assert await queued == (False, "Session changed")
        assert app._approval_pending is None
        assert await asyncio.wait_for(old_callback("write", {"path": "late"}), timeout=1) == (False, "Session changed")


@pytest.mark.asyncio
async def test_tui_unmount_rejects_queued_approvals_and_hides_overlay(tmp_path: Path) -> None:
    from textual.containers import Vertical

    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        first = asyncio.create_task(app._approval_prompt("write", {"path": "one"}))
        second = asyncio.create_task(app._approval_prompt("bash", {"command": "two"}))
        await pilot.pause()
        assert app.query_one("#approval_overlay", Vertical).has_class("visible")
        futures = [pending["future"] for pending in app._approval_waiters]
        assert len(futures) == 2

        app.on_unmount()
        assert [future.result() for future in futures] == [(False, "TUI closed")] * 2
        assert await first == (False, "TUI closed")
        assert await second == (False, "TUI closed")
        assert app._approval_pending is None
        assert not app.query_one("#approval_overlay", Vertical).has_class("visible")


@pytest.mark.asyncio
async def test_tui_ask_user_form_is_theme_coloured_and_button_label_visible(tmp_path: Path):
    """The multi-question form must use the active palette and keep the
    Send answers button inside the overlay so its label renders.

    Regression: the overlay inherited the default widget surface, and
    ``#askuser_body { height: auto }`` let a tall form push the actions row
    below ``max-height``, clipping the button to its top border.
    """
    from textual.color import Color
    from textual.widgets import Button, Input, RadioButton, RadioSet

    from one.modes.tui_mode import BUILTIN_TUI_THEMES, _OneTextualApp

    pending = {
        "id": "q-1",
        "legacy": False,
        "questions": [
            {
                "id": "q1",
                "question": "Use the existing venv?",
                "options": [
                    {"id": "reuse", "label": "Reuse the existing venv"},
                    {"id": "fresh", "label": "Create a fresh venv"},
                    {"id": "system", "label": "Use the system Python"},
                ],
                "recommended_option": "reuse",
                "recommendation_reason": "It already has dependencies.",
            },
            {
                "id": "q2",
                "question": "Rewrite the changelog?",
                "options": [
                    {"id": "rewrite", "label": "Rewrite the whole entry"},
                    {"id": "append", "label": "Append a new entry"},
                    {"id": "skip", "label": "Skip the changelog"},
                ],
                "recommended_option": "append",
                "recommendation_reason": "Only additive entries are needed.",
            },
            {
                "id": "q3",
                "question": "Touch the docs?",
                "options": [
                    {"id": "update", "label": "Update the affected pages"},
                    {"id": "later", "label": "Document it in a follow-up"},
                    {"id": "none", "label": "Leave the docs alone"},
                ],
                "recommended_option": "update",
                "recommendation_reason": "They are part of the change.",
            },
        ],
    }
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()

        theme = BUILTIN_TUI_THEMES[app._theme.name]

        overlay = app.query_one("#askuser_overlay")
        assert overlay.styles.background == Color.parse(theme.panel_bg)

        button = app.query_one("#askuser-send", Button)
        assert str(button.label) == "Send answers"
        # Each question renders three model options plus the custom row, and
        # the recommendation is pre-selected.
        for index, question in enumerate(pending["questions"]):
            radio_set = app.query_one(f"#askuser-q{index}", RadioSet)
            buttons = list(radio_set.query(RadioButton))
            assert len(buttons) == 4
            assert str(buttons[3].label) == "Custom answer"
            recommended_index = [o["id"] for o in question["options"]].index(question["recommended_option"])
            assert "(recommended)" in str(buttons[recommended_index].label)
            assert all("(recommended)" not in str(b.label) for i, b in enumerate(buttons[:3]) if i != recommended_index)
            assert app.query_one(f"#askuser-q{index}-custom", Input).value == ""
        cancel = app.query_one("#askuser-cancel", Button)
        assert "Cancel" in str(cancel.label)
        assert button.styles.background == Color.parse(theme.user_bg)
        # The label colour is picked from the palette for legibility (Solarized
        # `user` on `user_bg` was only ~3.4:1), so the rendered pair must clear
        # WCAG AA for normal text on every theme.
        from one.modes.tui_mode import _contrast_ratio

        assert _contrast_ratio(button.styles.background, button.styles.color) >= 4.5
        # The label is drawn on the single inner row, not clipped away.
        assert button.size.height >= 1
        assert "Send answers" in button.render_line(0).text
        # The whole button, label included, stays inside the overlay.
        assert button.region.bottom <= overlay.region.bottom

        app.save_screenshot("/tmp/one-askuser-form-test.svg")


@pytest.mark.asyncio
async def test_tui_ask_user_v2_form_collects_options_custom_and_cancel(tmp_path: Path):
    """v2 form: three options plus a per-question custom input and Cancel."""
    from textual.widgets import Input, RadioButton, RadioSet

    from one.modes.tui_mode import _OneTextualApp

    pending = {
        "id": "req-1",
        "schemaVersion": 2,
        "questions": [
            {
                "id": "scope",
                "question": "Which scope?",
                "options": [
                    {"id": "full", "label": "Whole repo"},
                    {"id": "module", "label": "One module"},
                    {"id": "docs", "label": "Docs only"},
                ],
                "recommended_option": "module",
                "recommendation_reason": "The change is local.",
            },
            {
                "id": "tests",
                "question": "Which tests?",
                "options": [
                    {"id": "unit", "label": "Unit only"},
                    {"id": "integration", "label": "Integration only"},
                    {"id": "both", "label": "Unit and integration"},
                ],
                "recommended_option": "both",
                "recommendation_reason": "The change crosses a boundary.",
            },
        ],
    }
    session = _mk_app_session(tmp_path)
    sent: list[dict[str, Any]] = []
    original = session.answer_question

    def capture(question_id: str, answer: Any) -> None:
        sent.append({"id": question_id, "answer": answer})

    session.answer_question = capture  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()
        await pilot.pause()

        # Defaults are the recommendations, with no custom text.
        assert app._ask_user_form_values(pending) == {
            "answers": [
                {"questionId": "scope", "selected_option": "module"},
                {"questionId": "tests", "selected_option": "both"},
            ],
            "additional_text": "",
        }

        # Pick a non-recommended option and a custom answer in one submission.
        app.query_one("#askuser-q0", RadioSet).query_one("#askuser-q0-opt0", RadioButton).value = True
        app.query_one("#askuser-q1", RadioSet).query_one("#askuser-q1-own", RadioButton).value = True
        app.query_one("#askuser-q1-custom", Input).value = "Unit first, integration later"
        app.query_one("#askuser-additional", Input).value = "Ship behind a flag"
        await pilot.pause()
        payload = app._ask_user_form_values(pending)
        assert payload["answers"] == [
            {"questionId": "scope", "selected_option": "full"},
            {"questionId": "tests", "selected_option": "custom", "answer_text": "Unit first, integration later"},
        ]
        assert payload["additional_text"] == "Ship behind a flag"

        await app._submit_ask_user_form()
        assert sent and sent[0]["answer"] == payload
        assert app._ask_user_pending is None
    session.answer_question = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_tui_ask_user_v2_cancel_sends_recommendation_fallback(tmp_path: Path):
    """Cancel dismisses the form and releases it with the recommendations."""
    from textual.widgets import Button

    from one.modes.tui_mode import _OneTextualApp

    pending = {
        "id": "req-2",
        "schemaVersion": 2,
        "questions": [
            {
                "id": "scope",
                "question": "Which scope?",
                "options": [
                    {"id": "full", "label": "Whole repo"},
                    {"id": "module", "label": "One module"},
                    {"id": "docs", "label": "Docs only"},
                ],
                "recommended_option": "module",
                "recommendation_reason": "The change is local.",
            }
        ],
    }
    session = _mk_app_session(tmp_path)
    sent: list[dict[str, Any]] = []
    original = session.answer_question
    session.answer_question = lambda qid, answer: sent.append({"id": qid, "answer": answer})  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()
        assert "Cancel" in str(app.query_one("#askuser-cancel", Button).label)
        await app._cancel_ask_user_form()
        assert sent[-1]["answer"] == {"cancelled": True, "reason": "dismissed"}
        assert app._ask_user_pending is None
        assert not app.query_one("#askuser_overlay").has_class("visible")
    session.answer_question = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_tui_ask_user_event_toasts(tmp_path: Path):
    """ask_user event must trigger a toast notification."""
    from one.modes.tui_mode import SessionEvent, _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        notified: list[str] = []
        original_notify = app.notify

        def capture_notify(msg, **kwargs):
            notified.append(str(msg))
            try:
                original_notify(msg, **kwargs)
            except Exception:
                pass

        app.notify = capture_notify  # type: ignore[method-assign]

        # Fire the ask_user event directly.
        await app.on_session_event(
            SessionEvent(
                {
                    "type": "ask_user",
                    "id": "q1",
                    "question": "What is your name?",
                }
            )
        )
        await pilot.pause()
        assert any("Agent waiting for response" in n for n in notified)
        assert app._ask_user_pending is not None


@pytest.mark.parametrize("object_origin", [False, True])
@pytest.mark.parametrize(
    ("session_id", "expected"),
    [
        ("main", "Main"),
        ("child-first", "Subagent #1 — Coder Junior Qwen"),
        ("child-second", "Subagent #2 — readonly"),
        ("child-legacy", "Subagent #3"),
        ("child-untracked-long-id", "Subagent — child-untrac"),
        ("", "Subagent — unknown"),
    ],
)
def test_approval_origin_labels(tmp_path: Path, object_origin: bool, session_id: str, expected: str) -> None:
    from types import SimpleNamespace

    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    app._monitor_snapshot = {"children": [
        {"sessionId": "child-first", "presetName": "Coder Junior Qwen", "presetId": "coder"},
        {"sessionId": "child-second", "presetId": "readonly"},
        {"sessionId": "child-legacy"},
    ]}
    origin = SimpleNamespace(session_id=session_id) if object_origin else session_id
    assert app._approval_origin_label(origin) == expected
    assert app._approval_origin_label(None) == "Main"
    assert app._approval_origin_label(session) == "Main"
    assert app._approval_origin_label(session.session_id) == "Main"


def test_approval_origin_labels_compare_full_ids_and_bound_display(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp

    app = _OneTextualApp(_mk_app_session(tmp_path))
    app._monitor_snapshot = {"children": [
        {"sessionId": "same-prefix-first", "presetName": "First"},
        {"sessionId": "same-prefix-second", "presetName": "\x1b[31m" + "X" * 100},
    ]}
    assert app._approval_origin_label("same-prefix-second") == "Subagent #2 — " + "X" * 80
    assert app._approval_origin_label("\x1b[31muntracked") == "Subagent — untracked"


@pytest.mark.asyncio
async def test_tui_structured_ask_user_form_collects_one_response(tmp_path: Path):
    """Form pre-selects recommendations, accepts changes plus free text, sends once."""
    from one.modes.tui_mode import _OneTextualApp

    session = _mk_app_session(tmp_path)
    session.set_agent_autonomous(False)
    app = _OneTextualApp(session)
    async with app.run_test() as pilot:
        await pilot.pause()
        task = asyncio.create_task(
            session._ask_user(
                {
                    "questions": [
                        {
                            "question": "Keep structure?",
                            "recommendation": "yes",
                            "recommendation_reason": "Used elsewhere.",
                        },
                        {
                            "question": "Add tests?",
                            "recommendation": "no",
                            "recommendation_reason": "Later.",
                        },
                    ]
                }
            )
        )
        await pilot.pause()
        await pilot.pause()

        qid = app._ask_user_pending["id"]
        assert app.query_one("#askuser_overlay").has_class("visible")
        from textual.widgets import RadioSet

        # v1 questions are adapted to synthetic yes/no options and keep the
        # runtime-assigned id, so the RadioSet id is the runtime question id.
        first = app.query_one("#askuser-q0", RadioSet)
        second = app.query_one("#askuser-q1", RadioSet)
        assert first.pressed_index == 0  # recommendation yes
        assert second.pressed_index == 1  # recommendation no

        # Change question 1 to No; keep question 2 at its recommendation.
        first._pressed_button = first._nodes[1]  # deterministic click simulation
        first._nodes[1].value = True
        first._nodes[0].value = False
        app.query_one("#askuser-additional").value = "extra"
        await app._submit_ask_user_form()
        result = await task

        assert not app.query_one("#askuser_overlay").has_class("visible")
        payload = json.loads(result["output"])
        assert payload["additional_text"] == "extra"
        assert [a["selected_option"] for a in payload["answers"]] == ["no", "no"]
        assert [a["recommended_option"] for a in payload["answers"]] == ["yes", "no"]
        assert payload["answers"][0]["question_id"] == f"{qid}-1"


@pytest.mark.asyncio
async def test_tui_ask_user_form_renders_with_model_ids_that_are_not_widget_ids(tmp_path: Path):
    """Model ids may contain dots/spaces; widget ids must stay positional."""

    from one.modes.tui_mode import _OneTextualApp

    pending = {
        "id": "req-1",
        "schemaVersion": 2,
        "questions": [
            {
                "id": "scope.v2",
                "question": "Which scope?",
                "options": [
                    {"id": "full compat", "label": "Whole repo"},
                    {"id": "module", "label": "One module"},
                    {"id": "docs", "label": "Docs only"},
                ],
                "recommended_option": "module",
                "recommendation_reason": "The change is local.",
            }
        ],
    }
    session = _mk_app_session(tmp_path)
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()
        assert app.query_one("#askuser_overlay").has_class("visible")
        assert len(app.query("#askuser_body RadioSet")) == 1
        # The model id survives in the answer, not in the widget id.
        assert app._ask_user_form_values(pending)["answers"][0]["questionId"] == "scope.v2"
        # The header names the actual recommendation instead of a hard-coded YES.
        header = str(app.query("#askuser_body .askuser_question").first().content)
        assert "Recommended: One module" in header
        assert "Recommendation: YES" not in header


@pytest.mark.asyncio
async def test_tui_ask_user_failed_submit_keeps_the_form_open(tmp_path: Path):
    from one.modes.tui_mode import _OneTextualApp

    pending = {
        "id": "req-1",
        "schemaVersion": 2,
        "questions": [
            {
                "id": "scope",
                "question": "Which scope?",
                "options": [
                    {"id": "full", "label": "Whole repo"},
                    {"id": "module", "label": "One module"},
                    {"id": "docs", "label": "Docs only"},
                ],
                "recommended_option": "module",
                "recommendation_reason": "The change is local.",
            }
        ],
    }
    session = _mk_app_session(tmp_path)
    original = session.answer_question

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("stale or invalid question response")

    session.answer_question = boom  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()
        await app._submit_ask_user_form()
        assert app._ask_user_pending is not None
        assert app.query_one("#askuser_overlay").has_class("visible")
    session.answer_question = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_tui_escape_cancels_an_open_question_form(tmp_path: Path):
    from one.modes.tui_mode import _OneTextualApp

    pending = {
        "id": "req-1",
        "schemaVersion": 2,
        "questions": [
            {
                "id": "scope",
                "question": "Which scope?",
                "options": [
                    {"id": "full", "label": "Whole repo"},
                    {"id": "module", "label": "One module"},
                    {"id": "docs", "label": "Docs only"},
                ],
                "recommended_option": "module",
                "recommendation_reason": "The change is local.",
            }
        ],
    }
    session = _mk_app_session(tmp_path)
    sent: list[dict[str, Any]] = []
    original = session.answer_question
    session.answer_question = lambda qid, answer: sent.append({"id": qid, "answer": answer})  # type: ignore[method-assign]
    app = _OneTextualApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        app._ask_user_pending = pending
        app._show_ask_user_form(pending)
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app._ask_user_pending is None
        assert not app.query_one("#askuser_overlay").has_class("visible")
        assert sent and sent[-1]["answer"] == {"cancelled": True, "reason": "dismissed"}
    session.answer_question = original  # type: ignore[method-assign]
