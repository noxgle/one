"""Issue #130: the `warning` event contract across every transport.

Contract under test:
- `warning` is the machine code, `message` is the bounded human sentence, and
  `reason` is a short machine reason label.
- `AgentSession` emits that shape, `AgentRuntimeFacade._event_projection` carries
  the human sentence to the detached UI, the TUI and interactive modes render it,
  and RPC (which forwards raw events) keeps the same field.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from one.core import self_modify_imports as smi
from one.core.agent_runtime_facade import (
    _DISPLAY_TEXT_MAX_BYTES,
    _event_projection,
    _fit_event_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_SESSION = REPO_ROOT / "one" / "core" / "agent_session.py"

#: Warning codes emitted by `AgentSession` today.  The AST scan below fails if a
#: new `type: "warning"` emission appears without a literal human `message`.
EXPECTED_WARNING_CODES = {
    "sampling_unsupported",
    "prompt_cache_fallback",
    "temperature_unsupported",
    "output_truncated",
    "tool_output_pruning_cache_conflict",
    "compaction_skipped",
    "compaction_output_reduced",
    "compaction_extractive_fallback",
    "compaction_truncated",
    smi.SELF_EDIT_STALE_MODULE_WARNING,
}


def _warning_emit_dicts() -> list[ast.Dict]:
    """Every literal dict passed to `self._emit({... "type": "warning" ...})`."""
    tree = ast.parse(AGENT_SESSION.read_text(encoding="utf-8"))
    found: list[ast.Dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "_emit") or not node.args:
            continue
        first = node.args[0]
        if not isinstance(first, ast.Dict):
            continue
        literals = {
            key.value: value
            for key, value in zip(first.keys, first.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        event_type = literals.get("type")
        if isinstance(event_type, ast.Constant) and event_type.value == "warning":
            found.append(first)
    return found


def _literal_keys(dict_node: ast.Dict) -> set[str]:
    return {
        key.value
        for key in dict_node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _module_string_constants() -> dict[str, str]:
    """Module-level `NAME = "literal"` bindings, so a shared warning constant resolves."""
    tree = ast.parse(AGENT_SESSION.read_text(encoding="utf-8"))
    return {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def _literal_codes(dict_node: ast.Dict, constants: dict[str, str]) -> list[str]:
    for key, value in zip(dict_node.keys, dict_node.values):
        if not (isinstance(key, ast.Constant) and key.value == "warning"):
            continue
        if isinstance(value, ast.Constant):
            assert isinstance(value.value, str), "a warning code must be a literal string"
            return [value.value]
        if isinstance(value, ast.Name):
            # A shared warning constant (module-level or imported, e.g.
            # SELF_EDIT_STALE_MODULE_WARNING) still resolves to one literal code.
            resolved = constants.get(value.id)
            if resolved is None:
                from one.core import agent_session

                resolved = getattr(agent_session, value.id, None)
            assert isinstance(resolved, str), f"unresolvable warning constant: {value.id}"
            return [resolved]
        pytest.fail(f"warning code is not a resolvable literal: {ast.dump(value)}")
    return []


def _module_assignments() -> dict[str, list[ast.expr]]:
    """Every `name = value` assignment in the module, so a local prose variable resolves."""
    tree = ast.parse(AGENT_SESSION.read_text(encoding="utf-8"))
    assigned: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                assigned.setdefault(target.id, []).append(node.value)
    return assigned


def _renders_prose(node: ast.expr, assigned: dict[str, list[ast.expr]], depth: int = 0) -> bool:
    """True when this expression can only render non-empty human prose."""
    if depth > 3:
        return False
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(node.value.strip())
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _renders_prose(node.left, assigned, depth + 1) or _renders_prose(node.right, assigned, depth + 1)
    if isinstance(node, ast.Name):
        values = assigned.get(node.id, [])
        return bool(values) and all(_renders_prose(value, assigned, depth + 1) for value in values)
    return False


def test_every_warning_emission_carries_a_literal_human_message() -> None:
    """No `AgentSession` warning may ship prose in `reason` or omit `message`."""
    dicts = _warning_emit_dicts()
    assert dicts, "no warning emissions found: did agent_session.py move?"

    constants = _module_string_constants()
    assigned = _module_assignments()
    codes: set[str] = set()
    for node in dicts:
        keys = _literal_keys(node)
        literals = {
            key.value: value
            for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        code = _literal_codes(node, constants)
        assert code, f"warning emission without a literal code: {sorted(keys)}"
        codes.update(code)

        assert "message" in keys, f"{code[0]} warning has no literal message"
        assert _renders_prose(literals["message"], assigned), (
            f"{code[0]} message is not non-empty human prose: {ast.dump(literals['message'])}"
        )

        # `reason` stays a machine label: prose belongs in `message`.
        reason = literals.get("reason")
        if isinstance(reason, ast.Constant) and isinstance(reason.value, str):
            assert len(reason.value) <= 40, f"{code[0]} reason is prose, not a label: {reason.value!r}"
            assert "." not in reason.value, f"{code[0]} reason is a sentence: {reason.value!r}"

    assert codes == EXPECTED_WARNING_CODES, f"warning codes changed: {sorted(codes)}"


def _synthetic_warning(code: str) -> dict[str, Any]:
    return {
        "type": "warning",
        "warning": code,
        "provider": "openai",
        "model": "gpt-4.1",
        "reason": "machine_label",
        "message": f"{code}: human sentence the UI should render.",
    }


@pytest.mark.parametrize("code", sorted(EXPECTED_WARNING_CODES))
def test_projected_warning_carries_the_human_message(code: str) -> None:
    """The detached DTO keeps the code and the bounded human sentence."""
    event = _synthetic_warning(code)
    projected = _event_projection(event)
    assert projected["type"] == "warning"
    assert projected["warning"] == code
    assert projected["message"] == event["message"]
    assert projected["reason"] == "machine_label"


def test_projected_warning_message_is_sanitized_and_bounded() -> None:
    projected = _event_projection({
        "type": "warning",
        "warning": "output_truncated",
        "message": "\x1b[31mred\x1b[0m and \x07bell",
    })
    assert projected["message"] == "red and \ufffdbell"

    huge = _event_projection({
        "type": "warning",
        "warning": "output_truncated",
        "message": "x" * (2 * _DISPLAY_TEXT_MAX_BYTES),
    })
    assert len(huge["message"].encode("utf-8")) <= _DISPLAY_TEXT_MAX_BYTES + len("<truncated>")
    assert huge["message"].endswith("<truncated>")

    # A non-string or empty message never crosses, and never becomes "None".
    assert "message" not in _event_projection({"type": "warning", "warning": "x", "message": None})
    assert "message" not in _event_projection({"type": "warning", "warning": "x", "message": {"text": "obj"}})


def test_warning_projection_does_not_change_other_lifecycle_events() -> None:
    """The rule is scoped to `warning`; other DTOs stay byte-identical."""
    message_start = _event_projection({
        "type": "message_start",
        "message": {"role": "assistant", "content": "hello"},
    })
    assert "message" not in message_start
    agent_end = _event_projection({
        "type": "agent_end",
        "ok": True,
        "message": {"role": "assistant", "content": "hello"},
    })
    assert "message" not in agent_end
    turn_end = _event_projection({"type": "turn_end", "ok": True, "message": "not a warning"})
    assert "message" not in turn_end
    # Pre-existing behavior, unchanged by this fix: the budget_exceeded ``message``
    # does not cross the facade boundary, because the same sentence already reaches
    # the transcript as the terminal assistant message built by
    # ``AgentSession._budget_exceeded_assistant_message``.
    budget = _event_projection({"type": "budget_exceeded", "kind": "steps", "message": "limit reached"})
    assert "message" not in budget


@pytest.mark.asyncio
async def test_tui_renders_warning_prose_for_every_code(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        for code in ("sampling_unsupported", "temperature_unsupported", "compaction_skipped"):
            app._handle_session_event(_event_projection(_synthetic_warning(code)))
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        for code in ("sampling_unsupported", "temperature_unsupported", "compaction_skipped"):
            assert f"{code}: human sentence the UI should render." in stream


@pytest.mark.asyncio
async def test_tui_renders_the_stale_self_edit_warning(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session

    app = _OneTextualApp(_mk_app_session(tmp_path))
    raw = {
        "type": "warning",
        "warning": smi.SELF_EDIT_STALE_MODULE_WARNING,
        "tool": "edit",
        "reason": "already_imported",
        "count": 2,
        "message": (
            "2 edited Python file(s) are modules this process already imported; "
            "restart the session to run the edited code"
        ),
    }
    projected = _event_projection(raw)
    assert projected["message"] == raw["message"]
    async with app.run_test() as pilot:
        await pilot.pause()
        app._handle_session_event(projected)
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        assert "restart the session to run the edited code" in stream
        # The machine label alone must not be what the user reads.
        assert "already_imported" not in stream


@pytest.mark.asyncio
async def test_tui_output_truncated_special_fallback_is_preserved(tmp_path: Path) -> None:
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._handle_session_event({
            "type": "warning",
            "warning": "output_truncated",
            "message": "Output token limit reached (requested: 65536).",
        })
        app._handle_session_event({"type": "warning", "warning": "output_truncated"})
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        assert "Output token limit reached (requested: 65536)." in stream
        assert "Output token limit reached." in stream
        # A warning with no prose at all still gets one line, never a raw object.
        app._handle_session_event({"type": "warning", "warning": "prompt_cache_fallback"})
        await pilot.pause()
        assert "prompt_cache_fallback" in "\n".join(app._stream_lines)


@pytest.mark.asyncio
async def test_interactive_mode_prints_one_warning_line(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    from one.modes.interactive_mode import InteractiveMode
    from tests.test_interactive_mode import _DummyHost, _DummySession

    # Keep readline history out of the real agent dir (the fixture in
    # tests/test_interactive_mode.py is autouse only for that module).
    monkeypatch.setenv("ONE_CODING_AGENT_DIR", str(tmp_path / "agent"))
    session = _DummySession()
    emitted = False

    def _input(_prompt: str = "") -> str:
        nonlocal emitted
        if not emitted:
            emitted = True
            for listener in session._listeners:
                listener(_synthetic_warning("tool_output_pruning_cache_conflict"))
                listener({"type": "warning", "warning": "compaction_truncated", "reason": "no_safe_reduction"})
                listener({"type": "warning", "warning": "temperature_unsupported", "message": {"bad": "shape"}})
        return "/exit"

    monkeypatch.setattr("builtins.input", _input)
    await InteractiveMode(_DummyHost(session)).run()

    out = capsys.readouterr().out
    assert "[Warning] tool_output_pruning_cache_conflict: human sentence the UI should render." in out
    assert "[Warning] no_safe_reduction" in out
    assert "[Warning] temperature_unsupported" in out
    assert "{'bad': 'shape'}" not in out
    assert "Traceback" not in out


@pytest.mark.asyncio
async def test_rpc_transport_keeps_the_same_warning_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """RPC forwards raw events, so both transports carry `message`."""
    from tests.test_rpc_mode import _mk_session, _run_rpc

    session = _mk_session(tmp_path)
    event = _synthetic_warning("compaction_output_reduced")

    async def fake_wait() -> None:
        session._emit(dict(event))

    session.wait_for_idle = fake_wait  # type: ignore[method-assign]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps({"type": "wait_for_idle", "id": "w1"})])

    warnings = [r for r in responses if r.get("type") == "warning"]
    assert len(warnings) == 1
    forwarded = warnings[0]
    assert forwarded["warning"] == event["warning"]
    assert forwarded["message"] == event["message"]
    # The transports agree: the RPC line and the facade DTO carry the same sentence.
    assert _event_projection(event)["message"] == forwarded["message"]
    # The prompt/wait command itself still answers normally.
    assert any(
        r.get("type") == "response" and r.get("command") == "wait_for_idle" and r.get("success") is True
        for r in responses
    )


# ── review findings: what the contract must not do ───────────────────────────


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_projected_lifecycle_field_replaces_non_finite_floats(bad: float) -> None:
    """A bad telemetry number must not break event delivery (review finding 7).

    ``_fit_event_snapshot`` encodes with ``allow_nan=False``; a raw ``nan``/``inf``
    copied by ``_fields`` raised ValueError inside the worker-event path and lost
    the event.  It now projects the same literal the generic fallback uses.
    """
    projected = _event_projection({
        "type": "warning", "warning": "output_truncated", "topP": bad, "elapsedMs": bad,
    })
    assert projected["topP"] == "<non-finite>"
    assert projected["elapsedMs"] == "<non-finite>"
    # The whole snapshot still encodes instead of raising.
    fitted = _fit_event_snapshot({**projected, "epoch": 1, "sequence": 2}, 4096)
    assert fitted["topP"] == "<non-finite>"
    # A finite number is untouched.
    finite = _event_projection({"type": "warning", "warning": "output_truncated", "topP": 0.9})
    assert finite["topP"] == 0.9


@pytest.mark.asyncio
async def test_pruning_cache_conflict_warning_is_emitted_once_per_session(tmp_path: Path) -> None:
    """A standing configuration notice is not one line per provider request (finding 3).

    It is emitted from the per-request provider view, which is rebuilt several
    times per turn.  Before #130 the repeat was invisible; once the TUI rendered
    every warning it became spam, so the session warns once.
    """
    from tests.support.tui import _mk_app_session

    agent = _mk_app_session(tmp_path, settings_override={
        "toolOutputPruning": {"enabled": True, "recentTokens": 10, "minResultTokens": 1},
        "providerProfiles": {"openai": {"promptCache": {"enabled": True}}},
    })
    assert agent.settings_manager.get_tool_output_pruning_enabled()
    assert agent.settings_manager.get_prompt_cache_enabled("openai")
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    messages = [{"role": "toolResult", "toolCallId": "c1", "toolName": "bash", "content": "x" * 4000}]
    for _ in range(3):
        agent._pruned_provider_conversation(list(messages))
    codes = [e for e in events if e.get("warning") == "tool_output_pruning_cache_conflict"]
    assert len(codes) == 1
    assert codes[0]["message"].startswith("toolOutputPruning rewrites")


@pytest.mark.asyncio
async def test_benign_preflight_skip_emits_no_compaction_skipped_warning(tmp_path: Path) -> None:
    """A sendable skip is reported once, by the following ``compaction_end`` (finding 1).

    The TUI renders the ``compaction_end`` outcome as its own human status line, so
    a warning on top of it showed the user two lines for one skip.  Only the
    genuinely unsendable case - the one the advice is about - warns.
    """
    from one.core.types import ModelInfo
    from tests.test_compaction import _mk_agent

    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=16000))
    agent.messages = [{"role": "user", "content": "x" * 1000}]
    agent.session_manager.append_message(agent.messages[0])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    async def stuck(**kwargs: Any) -> dict[str, Any]:
        return {"skipped": True, "skipReason": "no_safe_reduction"}

    agent.compact = stuck  # type: ignore[method-assign]
    size = {"tokens": 12000}

    async def _exact(*a: Any, **k: Any) -> int:
        return size["tokens"]

    agent._v2_should_compact = lambda tokens: True
    agent._exact_request_tokens = _exact
    agent._estimate_request_tokens = lambda *a, **k: size["tokens"]

    # Sendable: the compaction_end line is enough, no second line.
    agent._v2_request_sendable = lambda *_a, **_k: True
    await agent._preflight_compact()
    assert [e for e in events if e.get("warning") == "compaction_skipped"] == []

    # Genuinely unsendable: the warning with its actionable advice must still fire.
    size["tokens"] = 40000
    agent._v2_request_sendable = lambda *_a, **_k: False
    with pytest.raises(RuntimeError, match="Request needs"):
        await agent._preflight_compact()
    warnings = [e for e in events if e.get("warning") == "compaction_skipped"]
    assert len(warnings) == 1
    assert warnings[0]["skipReason"] == "no_safe_reduction"
    assert "Shorten the latest exchange" in warnings[0]["message"]


@pytest.mark.asyncio
async def test_tui_renders_one_collapsed_line_and_never_stringifies_a_code(tmp_path: Path) -> None:
    """Multi-line prose stays one stream row; a non-string code never becomes a repr."""
    from one.modes.tui_mode import _OneTextualApp
    from tests.support.tui import _mk_app_session

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._handle_session_event({
            "type": "warning",
            "warning": "compaction_output_reduced",
            "message": "line one\nline two\nline three",
        })
        await pilot.pause()
        stream_lines = app._stream_lines
        assert any("line one line two line three" in line for line in stream_lines)
        assert not any(line.strip() in {"line two", "line three"} for line in stream_lines)
        # A non-scalar code renders the generic notice, never the Python repr.
        app._handle_session_event({"type": "warning", "warning": {"bad": "shape"}, "message": None})
        await pilot.pause()
        stream = "\n".join(app._stream_lines)
        assert "Warning" in stream
        assert "{'bad': 'shape'}" not in stream


def test_host_journal_does_not_journal_a_machine_label(tmp_path: Path) -> None:
    """``compaction_end`` journals human prose only (finding 2).

    No producer puts a sentence in a ``compaction_end`` ``message``; the outcome is
    the projected ``result``, which the UI renders as its own status line.  Falling
    back to ``reason`` journaled a bare machine label next to that line.
    """
    from types import SimpleNamespace

    from one.core.tui_runtime_host import TuiRuntimeHost
    from tests.support.tui import _mk_app_session

    agent = _mk_app_session(tmp_path, settings_override={"tui": {"transcriptJournal": True}})
    host = TuiRuntimeHost(SimpleNamespace(session=agent), None)  # type: ignore[arg-type]
    assert host._journal_enabled()
    host._journal_event({
        "type": "compaction_end", "reason": "auto_preflight", "aborted": False,
        "result": {"skipped": True, "skipReason": "no_safe_reduction"},
    })
    assert host._journal().tail_page()["rows"] == []
    host._journal_event({
        "type": "compaction_end", "reason": "auto_preflight", "aborted": False,
        "message": "Compaction skipped: no safe reduction.",
    })
    rows = host._journal().tail_page()["rows"]
    assert [r["text"] for r in rows] == ["Compaction skipped: no safe reduction."]
    host._close_journal()


def test_compact_reason_arguments_stay_machine_labels() -> None:
    """``compact(reason=...)`` labels must fit the documented ``reason`` contract.

    The AST guard above only inspects emitted ``reason`` literals, and one producer
    passes a variable (``reason: reason``).  This guards the labels the session can
    actually hand to ``compaction_end`` and the journal.
    """
    from one.core.agent_session import AgentSession

    tree = ast.parse(inspect.getsource(AgentSession))
    reasons: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "compact"):
            continue
        for keyword in node.keywords:
            if keyword.arg != "reason":
                continue
            value = keyword.value
            assert isinstance(value, ast.Constant) and isinstance(value.value, str), (
                f"dynamic compaction reason label at line {node.lineno}: {ast.unparse(value)}"
            )
            reasons.add(value.value)
    assert reasons, "no compact(reason=...) call found: did the preflight path move?"
    for reason in sorted(reasons):
        assert len(reason) <= 40, f"compaction reason is prose, not a label: {reason!r}"
        assert "." not in reason and " " not in reason, f"compaction reason is a sentence: {reason!r}"


@pytest.mark.asyncio
async def test_preflight_skip_warning_follows_the_exact_count_when_it_diverges(tmp_path: Path) -> None:
    """The `compaction_skipped` gate and the abort decision must agree (review finding).

    The preflight path resolves `tokens` from the exact provider count when one is
    available.  ``_v2_request_sendable()`` used to recompute the estimate, so near the
    output-room boundary the two disagreed in both directions: an optimistic estimate
    suppressed the warning for a request that then aborted, and an overestimate warned
    about a request that was sendable.  Both directions are asserted here with the real
    helper (it is deliberately *not* stubbed) against a fixture whose boundary is known:
    a 16000 window with a 2048 minimum output leaves room up to 13952 tokens.
    """
    from one.core.types import ModelInfo
    from tests.test_compaction import _mk_agent

    def _agent() -> Any:
        agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                          model=ModelInfo("openai", "small", context_window=16000))
        agent.messages = [{"role": "user", "content": "x" * 1000}]
        agent.session_manager.append_message(agent.messages[0])

        async def stuck(**kwargs: Any) -> dict[str, Any]:
            return {"skipped": True, "skipReason": "no_safe_reduction"}

        agent.compact = stuck  # type: ignore[method-assign]
        agent._v2_should_compact = lambda tokens: True
        return agent

    def _counts(agent: Any, exact: int, estimate: int) -> None:
        async def _exact(*a: Any, **k: Any) -> int:
            return exact

        agent._exact_request_tokens = _exact
        agent._estimate_request_tokens = lambda *a, **k: estimate

    # Optimistic estimate (12000 <= boundary) while the exact count (14000) is past it:
    # the request really aborts, so the warning must fire anyway.
    agent = _agent()
    _counts(agent, exact=14000, estimate=12000)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    with pytest.raises(RuntimeError, match="Request needs"):
        await agent._preflight_compact()
    warnings = [e for e in events if e.get("warning") == "compaction_skipped"]
    assert len(warnings) == 1, "an unsendable request must warn even when the estimate is optimistic"
    assert warnings[0]["tokens"] == 14000

    # Overestimate (14000 past the boundary) while the exact count (12000) fits with
    # output room: the request is sendable, so no warning line is added.
    agent = _agent()
    _counts(agent, exact=12000, estimate=14000)
    events = []
    agent.subscribe(events.append)
    await agent._preflight_compact()
    assert [e for e in events if e.get("warning") == "compaction_skipped"] == []
