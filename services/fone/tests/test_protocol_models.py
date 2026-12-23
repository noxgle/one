"""Tests for protocol model parsing (RpcResponse, SessionEvent, PromptErrorEvent)."""
from __future__ import annotations

import json
import warnings

import pytest

from fone.models import (
    PromptErrorEvent,
    RpcCommand,
    RpcEvent,
    RpcResponse,
    SessionEvent,
    parse_rpc_line,
)

# ── Przykładowe linie zebrane z app.log ──────────────────────────────────────

_AGENT_START = (
    '{"type": "agent_start", "turnId": "turn-1", "requestId": '
    '"811bffd7-2e3b-4b22-b20b-ccc45f99e627"}'
)
_MESSAGE_START_USER = (
    '{"type": "message_start", "message": {"role": "user", '
    '"content": "Hej, napisz 2 zdania", "timestamp": 1790361012941}}'
)
_MESSAGE_END_USER = (
    '{"type": "message_end", "message": {"role": "user", '
    '"content": "Hej, napisz 2 zdania", "timestamp": 1790361012941}}'
)
_TURN_START = '{"type": "turn_start", "attempt": 1}'
_THINKING_DELTA = '{"type": "thinking_delta", "delta": "The"}'
_TOOL_CALL_START = (
    '{"type": "tool_call_start", "tool": "finish", "toolCallId": '
    '"runtime-turn-1-1", "args": {"summary": "Cześć!", "goal_success": true}, '
    '"effectiveTimeout": 30}'
)
_TOOL_CALL_END = (
    '{"type": "tool_call_end", "tool": "finish", "toolCallId": "runtime-turn-1-1", '
    '"ok": true, "result": {"ok": true, "tool": "finish"}}'
)
_MESSAGE_UPDATE = (
    '{"type": "message_update", "assistantMessageEvent": {"type": "text_delta", '
    '"delta": "Cześć! To są dwa zdania."}}'
)
_MESSAGE_START_ASSISTANT = (
    '{"type": "message_start", "message": {"role": "assistant", "content": '
    '[{"type": "text", "text": "Cześć!"}], "provider": "llama.cpp", '
    '"model": "qwen3.6-35ba3b", "timestamp": 1790361020187}}'
)
_MESSAGE_END_ASSISTANT = (
    '{"type": "message_end", "message": {"role": "assistant", "content": '
    '[{"type": "text", "text": "Cześć!"}], "provider": "llama.cpp", '
    '"model": "qwen3.6-35ba3b", "timestamp": 1790361020187}}'
)
_TURN_END = (
    '{"type": "turn_end", "ok": true, "attempt": 1, "aborted": false, '
    '"reason": "completed", "message": {"role": "assistant", "content": '
    '[{"type": "text", "text": "Cześć!"}]}, "requestId": '
    '"42c886b8ae380ec99fdc"}'
)
_AGENT_END = (
    '{"type": "agent_end", "messages": [{"role": "user", "content": '
    '"Hej, napisz 2 zdania", "timestamp": 1790361012941}, {"role": "assistant", '
    '"content": [{"type": "text", "text": "Cześć!"}]}, {"role": "user", "content": '
    '"Hej, napisz 2 zdania", "timestamp": 1790361012941}, {"role": "assistant", '
    '"content": [{"type": "text", "text": "Cześć!"}]}, {"role": "user", "content": '
    '"Hej, napisz 2 zdania", "timestamp": 1790361012941}, {"role": "assistant", '
    '"content": [{"type": "text", "text": "Cześć!"}]}], "requestId": '
    '"811bffd7-2e3b-4b22-b20b-ccc45f99e627"}'
)

# ── response (RpcResponse) ──────────────────────────────────────────────────

_RPC_RESPONSE_SUCCESS = (
    '{"id": "abc-123", "type": "response", "command": "prompt", "success": true, '
    '"data": {"result": "ok"}}'
)
_RPC_RESPONSE_ERROR = (
    '{"id": "def-456", "type": "response", "command": "prompt", "success": false, '
    '"error": "Agent failed", "data": null}'
)

# ── prompt_error ─────────────────────────────────────────────────────────────

_PROMPT_ERROR = (
    '{"type": "prompt_error", "requestId": "xyz-789", "error": "Bad prompt"}'
)
_PROMPT_ERROR_NO_REQID = '{"type": "prompt_error", "error": "Generic error"}'

# ── nieznany typ ─────────────────────────────────────────────────────────────

_UNKNOWN_EVENT = '{"type": "some_future_event", "foo": 42, "bar": true}'

# ── nieprawidłowy JSON ──────────────────────────────────────────────────────

_INVALID_JSON = '{bad json}'

# ── fixtures ─────────────────────────────────────────────────────────────────

_SESSION_LINES = [
    ("agent_start", _AGENT_START),
    ("message_start", _MESSAGE_START_USER),
    ("message_end", _MESSAGE_END_USER),
    ("turn_start", _TURN_START),
    ("thinking_delta", _THINKING_DELTA),
    ("tool_call_start", _TOOL_CALL_START),
    ("tool_call_end", _TOOL_CALL_END),
    ("message_update", _MESSAGE_UPDATE),
    ("message_start", _MESSAGE_START_ASSISTANT),
    ("message_end", _MESSAGE_END_ASSISTANT),
    ("turn_end", _TURN_END),
    ("agent_end", _AGENT_END),
]


class TestParseRpcLine:
    """Funkcja parse_rpc_line — routing po type."""

    @pytest.mark.parametrize("label,line", _SESSION_LINES)
    def test_session_events(self, label: str, line: str) -> None:
        evt = parse_rpc_line(line)
        assert isinstance(evt, SessionEvent)
        assert evt.type == label

    def test_rpc_response_success(self) -> None:
        evt = parse_rpc_line(_RPC_RESPONSE_SUCCESS)
        assert isinstance(evt, RpcResponse)
        assert evt.id == "abc-123"
        assert evt.command == "prompt"
        assert evt.success is True
        assert evt.data == {"result": "ok"}
        assert evt.error is None

    def test_rpc_response_error(self) -> None:
        evt = parse_rpc_line(_RPC_RESPONSE_ERROR)
        assert isinstance(evt, RpcResponse)
        assert evt.id == "def-456"
        assert evt.success is False
        assert evt.error == "Agent failed"

    def test_rpc_response_null_id(self) -> None:
        line = '{"id": null, "type": "response", "command": "abort", "success": true}'
        evt = parse_rpc_line(line)
        assert isinstance(evt, RpcResponse)
        assert evt.id is None
        assert evt.command == "abort"

    def test_prompt_error(self) -> None:
        evt = parse_rpc_line(_PROMPT_ERROR)
        assert isinstance(evt, PromptErrorEvent)
        assert evt.request_id == "xyz-789"
        assert evt.error == "Bad prompt"

    def test_prompt_error_no_request_id(self) -> None:
        evt = parse_rpc_line(_PROMPT_ERROR_NO_REQID)
        assert isinstance(evt, PromptErrorEvent)
        assert evt.request_id is None
        assert evt.error == "Generic error"

    def test_unknown_event_type(self) -> None:
        evt = parse_rpc_line(_UNKNOWN_EVENT)
        assert isinstance(evt, SessionEvent)
        assert evt.type == "some_future_event"
        # extra='allow' — pole foo dostępne via __pydantic_extra__
        assert evt.model_dump()["foo"] == 42
        assert evt.model_dump()["bar"] is True

    def test_invalid_json_raises(self) -> None:
        with pytest.raises(json.JSONDecodeError):
            parse_rpc_line(_INVALID_JSON)

    @pytest.mark.parametrize("line", ["[]", "null", '"text"', "42", "true"])
    def test_non_object_json_is_rejected(self, line: str) -> None:
        """Poprawny JSON, ale nie obiekt, nie może trafić do modelu ramki."""
        with pytest.raises(ValueError, match="JSON object"):
            parse_rpc_line(line)


class TestRpcCommand:
    """RpcCommand — serializacja komendy wysyłanej do ``one``."""

    def test_to_json_line_roundtrip(self) -> None:
        command = RpcCommand(
            id="cmd-1",
            type="prompt",
            message="hello",
            attachments=["/data/uploads/s/1.png"],
        )

        raw = json.loads(command.to_json_line())

        assert raw == {
            "id": "cmd-1",
            "type": "prompt",
            "message": "hello",
            "attachments": ["/data/uploads/s/1.png"],
            "tool": None,
            "tool_input": None,
            "question_id": None,
            "answer": None,
        }

    def test_to_json_line_carries_graph_command_arguments(self) -> None:
        """C1: komendy grafowe przekazują swoje argumenty przez RPC."""
        cases = [
            (RpcCommand(id="p1", type="get_task_graph_page", graphId="g1", offset=0,
                        limit=5, revision=2),
             {"graphId": "g1", "offset": 0, "limit": 5, "revision": 2}),
            (RpcCommand(id="c1", type="cancel_task", graphId="g1", taskId="t1"),
             {"graphId": "g1", "taskId": "t1"}),
            (RpcCommand(id="h1", type="run_history_page", runId="r1", offset=0, limit=10),
             {"runId": "r1", "offset": 0, "limit": 10}),
        ]
        for command, expected in cases:
            raw = json.loads(command.to_json_line())
            for key, value in expected.items():
                assert raw.get(key) == value, f"{command.type}: missing {key}"
            # Unused graph fields stay out of the wire frame.
            for key in ("graphId", "taskId", "runId", "offset", "limit", "revision"):
                if key not in expected:
                    assert key not in raw

    def test_to_json_line_carries_policy_mediation_and_approval_arguments(self) -> None:
        """Contract T036/T037: names and payloads of policy/mediation/approval commands."""
        cases = [
            (RpcCommand(id="s1", type="set_subagent_policy", enabled=False, scope="run"),
             {"enabled": False, "scope": "run"}),
            (RpcCommand(id="a1", type="answer_parent_input", requestId="req-1",
                        answer="keep", cancelled=False, resolution="answered"),
             {"requestId": "req-1", "answer": "keep", "cancelled": False,
              "resolution": "answered"}),
            (RpcCommand(id="r1", type="approval_resolve", approvalId="ap-1",
                        approved=True, reason="", epoch=3),
             {"approvalId": "ap-1", "approved": True, "reason": "", "epoch": 3}),
            (RpcCommand(id="q1", type="get_subagent_policy"),
             {}),
            (RpcCommand(id="q2", type="get_pending_parent_inputs"),
             {}),
            (RpcCommand(id="q3", type="get_pending_approvals"),
             {}),
        ]
        for command, expected in cases:
            raw = json.loads(command.to_json_line())
            for key, value in expected.items():
                assert raw.get(key) == value, f"{command.type}: wrong/missing {key}"
            for key in ("enabled", "scope", "requestId", "answer", "cancelled",
                        "resolution", "approvalId", "approved", "reason", "epoch"):
                if key not in expected and key != "answer":
                    assert key not in raw, f"{command.type}: leaked {key}"


class TestSessionEvent:
    """SessionEvent — pola i extra fields."""

    def test_parses_request_id_alias(self) -> None:
        evt = SessionEvent(**json.loads(_AGENT_START))
        assert evt.request_id == "811bffd7-2e3b-4b22-b20b-ccc45f99e627"
        assert evt.turn_id == "turn-1"

    def test_parses_turn_id_alias(self) -> None:
        evt = SessionEvent(**json.loads(_TURN_START))
        assert evt.turn_id is None  # turn_start nie ma turnId

    def test_extra_fields_allowed(self) -> None:
        evt = SessionEvent(**json.loads(_TOOL_CALL_START))
        # extra='allow' — pola trzymane w __pydantic_extra__ z oryginalnym casingiem
        assert evt.tool == "finish"
        assert evt.toolCallId == "runtime-turn-1-1"
        assert evt.args == {"summary": "Cześć!", "goal_success": True}
        assert evt.effectiveTimeout == 30

    def test_type_required(self) -> None:
        with pytest.raises(Exception):
            SessionEvent(**{})  # type: ignore


class TestRpcResponse:
    """RpcResponse — struktura korelacyjna."""

    def test_all_fields_present(self) -> None:
        raw = json.loads(_RPC_RESPONSE_SUCCESS)
        evt = RpcResponse(**raw)
        assert evt.id == raw["id"]
        assert evt.type == raw["type"]
        assert evt.command == raw["command"]
        assert evt.success == raw["success"]
        assert evt.data == raw["data"]
        assert evt.error is None

    def test_null_id_allowed(self) -> None:
        evt = RpcResponse(id=None, type="response", command="x", success=True)
        assert evt.id is None


class TestPromptErrorEvent:
    """PromptErrorEvent."""

    def test_request_id_alias(self) -> None:
        evt = PromptErrorEvent(requestId="req-123", error="boom")
        assert evt.request_id == "req-123"

    def test_defaults(self) -> None:
        evt = PromptErrorEvent()
        assert evt.type == "prompt_error"
        assert evt.request_id is None
        assert evt.error is None


class TestSessionEventFromJsonLine:
    """SessionEvent.from_json_line — dezercjalizacja z JSON string."""

    def test_from_json_line_thinking_delta(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            evt = RpcEvent.from_json_line(_THINKING_DELTA)
        # RpcEvent dziedziczy from_json_line po SessionEvent
        assert isinstance(evt, SessionEvent)
        assert evt.type == "thinking_delta"
        assert evt.delta == "The"

    def test_from_json_line_response_lenient(self) -> None:
        """from_json_line działa lenient — typ pozostaje 'response'."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            evt = RpcEvent.from_json_line(_RPC_RESPONSE_SUCCESS)
        assert isinstance(evt, SessionEvent)
        # RpcEvent.__init__ nie filtrowa­ pól — type == 'response' przelatywa
        assert evt.type == "response"
        assert evt.id == "abc-123"


class TestParseRpcLineAnyData:
    """RpcResponse.data — typ Any, nie tylko dict."""

    def test_response_data_is_list(self) -> None:
        line = (
            '{"id": "lst-1", "type": "response", "command": "prompt", '
            '"success": true, "data": [1, 2, 3]}'
        )
        evt = parse_rpc_line(line)
        assert isinstance(evt, RpcResponse)
        assert evt.data == [1, 2, 3]

    def test_response_data_is_string(self) -> None:
        line = (
            '{"id": "str-1", "type": "response", "command": "prompt", '
            '"success": true, "data": "plain text result"}'
        )
        evt = parse_rpc_line(line)
        assert isinstance(evt, RpcResponse)
        assert evt.data == "plain text result"


class TestDeprecatedRpcEventAlias:
    """RpcEvent — deprecated alias emituje ostrzeżenie, ale działa."""

    def test_emits_deprecation_warning(self) -> None:
        raw = json.loads(_AGENT_START)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            evt = RpcEvent(**raw)
        assert len(w) == 1
        assert issubclass(w[0].category, DeprecationWarning)
        assert "przestarzały" in str(w[0].message).lower() or "deprecated" in str(w[0].message).lower()
        # alias musi zwracać instancję SessionEvent
        assert isinstance(evt, SessionEvent)
        assert evt.type == "agent_start"

    def test_backwards_compatible_import(self) -> None:
        """rpc_bridge.py robi `from .models import RpcEvent` — nie może się zepsuć."""
        from fone.models import RpcEvent  # noqa: F401
        assert RpcEvent is not None


class TestParseRpcLineEdgeCases:
    """Skrajne przypadki."""

    def test_thinking_delta_preserves_content(self) -> None:
        evt = parse_rpc_line(_THINKING_DELTA)
        assert isinstance(evt, SessionEvent)
        assert evt.delta == "The"

    def test_tool_call_end_ok_is_bool(self) -> None:
        evt = parse_rpc_line(_TOOL_CALL_END)
        assert isinstance(evt, SessionEvent)
        assert evt.ok is True

    def test_turn_end_with_request_id(self) -> None:
        evt = parse_rpc_line(_TURN_END)
        assert isinstance(evt, SessionEvent)
        assert evt.request_id == "42c886b8ae380ec99fdc"
        assert evt.ok is True
        assert evt.attempt == 1
        assert evt.aborted is False
        assert evt.reason == "completed"

    def test_agent_end_preserves_messages_array(self) -> None:
        evt = parse_rpc_line(_AGENT_END)
        assert isinstance(evt, SessionEvent)
        assert isinstance(evt.messages, list)
        assert len(evt.messages) > 0
        assert evt.request_id == "811bffd7-2e3b-4b22-b20b-ccc45f99e627"
