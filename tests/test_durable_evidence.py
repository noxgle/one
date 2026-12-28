# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager


class _Loader:
    def get_system_prompt(self, selected_tools=None):  # type: ignore[no-untyped-def]
        return "test"


class _Mcp:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def tools(self):  # type: ignore[no-untyped-def]
        return []

    def has_tool(self, name: str) -> bool:
        return name == "mcp_lookup"

    async def call_tool(self, name: str, args: dict[str, object], timeout=None):  # type: ignore[no-untyped-def]
        if self.fail:
            raise RuntimeError("MCP raw failure")
        return {"ok": True, "output": "MCP complete result " + "x" * 100, "content": [{"type": "text", "text": "MCP complete result " + "x" * 100}]}


def _agent(manager: SessionManager, tmp_path: Path) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "test")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    return AgentSession(manager, SettingsManager.in_memory(), registry, _Loader(), model, "off", tools=["read", "write", "evidence_read"])


def _provider_conversation(agent: AgentSession) -> list[dict[str, Any]]:
    """Provider conversation messages: no stable system prefix, no dynamic tail.

    ``AgentSession`` appends one trailing dynamic runtime message (active plan,
    current date) after the conversation, so a plan change cannot break the
    cached prefix. These assertions are about the conversation itself.
    """
    return agent._flatten_messages_for_provider()[1:-1]


@pytest.mark.asyncio
async def test_read_line_numbers_reach_provider_context(tmp_path: Path) -> None:
    (tmp_path / "numbered.txt").write_text("alpha\nbeta\ngamma", encoding="utf-8")
    agent = _agent(SessionManager.in_memory(str(tmp_path)), tmp_path)

    result = await agent._run_tool_call("read", {"path": "numbered.txt", "offset": 2})

    assert result["ok"] is True
    message = json.loads(agent.messages[-1]["content"])
    assert message["result"] == "2: beta\n3: gamma"
    provider_content = _provider_conversation(agent)[-1]["content"]
    assert json.dumps(message["result"]) in provider_content


@pytest.mark.asyncio
async def test_large_unicode_evidence_survives_reload_and_is_chunked(tmp_path: Path) -> None:
    source = tmp_path / "large.txt"
    source.write_text("ą" * 13_000, encoding="utf-8")
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = _agent(manager, tmp_path)
    result = await agent._run_tool_call("read", {"path": str(source)})
    message = json.loads(agent.messages[-1]["content"])
    evidence_id = message["evidenceId"]
    assert "truncated" in message["result"]
    assert len(message["result"]) > 12_000  # existing head/tail contract remains

    reloaded = _agent(SessionManager.open(manager.session_file or ""), tmp_path)
    first = await reloaded._run_tool_call("evidence_read", {"evidenceId": evidence_id, "maxChars": 100})
    assert first["ok"] is True
    first_payload = json.loads(reloaded.messages[-1]["content"])
    next_offset = first_payload["details"]["nextOffset"]
    assert next_offset == 100
    rest = await reloaded._run_tool_call("evidence_read", {"evidenceId": evidence_id, "offset": next_offset, "maxChars": 8000})
    assert rest["ok"] is True
    # Retrieval reads durable data only; it did not invoke/read the source again.
    assert result["evidenceId"] == evidence_id


@pytest.mark.asyncio
async def test_write_content_is_omitted_from_context_but_retained_in_evidence(tmp_path: Path) -> None:
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = _agent(manager, tmp_path)
    expected = '\ufeff<p>Żółć &amp; <tool_call|> TOOL_CALL: “quoted”</p>'

    result = await agent._run_tool_call("write", {"path": "page.html", "content": expected})

    message = json.loads(agent.messages[-1]["content"])
    assert "content" not in message["args"]
    assert "text" not in message["args"]
    assert "writeContentOmitted" not in message["args"]
    assert message["writeContentOmitted"] is True
    assert expected not in _provider_conversation(agent)[-1]["content"]
    evidence = manager.read_evidence(result["evidenceId"])
    assert evidence is not None
    assert evidence["args"]["content"] == expected


@pytest.mark.parametrize(("payload", "omitted"), [
    ({"ok": False, "tool": "write", "args": {"path": "x", "content": "failed"}, "error": "failed"}, True),
    ({"ok": False, "tool": "write", "args": {"path": "x", "text": "rejected"}, "error": "rejected", "rejected": True}, True),
    ({"ok": False, "tool": "write", "args": {"path": "x", "content": "cancelled"}, "error": "cancelled", "cancelled": True}, True),
    ({"ok": False, "tool": "write", "args": {"path": "x", "writeContentOmitted": True}, "error": "invalid"}, False),
    ({"ok": False, "tool": "write", "args": {"path": "x", "content": None}, "error": "invalid"}, False),
])
def test_write_preview_omits_source_only_when_a_string_source_exists(
    tmp_path: Path, payload: dict[str, object], omitted: bool,
) -> None:
    agent = _agent(SessionManager.in_memory(str(tmp_path)), tmp_path)

    preview = agent._build_tool_result_message_payload(payload)

    assert not {"content", "text", "writeContentOmitted"} & set(preview["args"])
    assert ("writeContentOmitted" in preview) is omitted


def test_cancelled_native_write_preview_is_omitted_and_remains_correlated(tmp_path: Path) -> None:
    agent = _agent(SessionManager.in_memory(str(tmp_path)), tmp_path)

    result = agent._record_cancelled_tool_call(
        {"tool": "write", "args": {"path": "x", "content": "private"}, "toolCallId": "call_cancelled"},
        native_batch=True,
        aborted=True,
    )
    assert result["cancelled"] is True
    message = agent.messages[-1]
    preview = json.loads(message["content"])
    assert message["_nativeToolCallId"] == "call_cancelled"
    assert preview["writeContentOmitted"] is True
    assert not {"content", "text", "writeContentOmitted"} & set(preview["args"])


def test_parsed_write_call_source_is_omitted_before_next_provider_request(tmp_path: Path) -> None:
    agent = _agent(SessionManager.create(str(tmp_path), str(tmp_path / "sessions")), tmp_path)
    source = "<tool_call|> private &amp; 😀"
    assistant = {"role": "assistant", "content": [{"type": "text", "text": source}]}
    agent.messages.append(assistant)
    agent._omit_write_call_from_assistant_context(assistant, {"tool": "write", "args": {"path": "x", "content": source}})
    visible = _provider_conversation(agent)[-1]["content"]
    assert source not in visible
    assert "Historical write call" in visible
    assert '"tool": "write"' not in visible


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {"path": "missing.txt"},
    {"path": "existing.txt"},
    {"path": "existing.txt", "content": None},
    {"path": "existing.txt", "content": 1},
    {"path": "existing.txt", "content": None, "text": "must not win"},
    {"file": "existing.txt", "text": None},
    {"file": "", "text": "replacement"},
    {"path": "", "content": "replacement"},
    {"path": "existing.txt", "content": "replacement", "writeContentOmitted": False},
    {"path": "existing.txt", "content": "[omitted from model context]"},
])
async def test_invalid_write_arguments_do_not_modify_or_create_files(tmp_path: Path, args: dict[str, object]) -> None:
    agent = _agent(SessionManager.in_memory(str(tmp_path)), tmp_path)
    existing = tmp_path / "existing.txt"
    existing.write_text("keep", encoding="utf-8")

    result = await agent._run_tool_call("write", args)

    assert result["ok"] is False
    assert result["errorType"] == "ValueError"
    assert existing.read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "missing.txt").exists()


@pytest.mark.asyncio
async def test_write_empty_content_and_legacy_text_are_explicitly_supported(tmp_path: Path) -> None:
    agent = _agent(SessionManager.in_memory(str(tmp_path)), tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("old", encoding="utf-8")

    empty = await agent._run_tool_call("write", {"path": "target.txt", "content": ""})
    legacy = await agent._run_tool_call("write", {"file": "target.txt", "text": "legacy"})

    assert empty["ok"] is True
    assert legacy["ok"] is True
    assert target.read_text(encoding="utf-8") == "legacy"


@pytest.mark.asyncio
async def test_evidence_rejects_other_session_and_bad_ranges(tmp_path: Path) -> None:
    one = SessionManager.create(str(tmp_path), str(tmp_path / "one"))
    evidence_id, error = one.append_evidence({"id": "owned", "tool": "test", "ok": True, "args": {}, "rawResult": {"x": "y"}})
    assert error is None and evidence_id == "owned"
    other = _agent(SessionManager.create(str(tmp_path), str(tmp_path / "two")), tmp_path)
    assert (await other._run_tool_call("evidence_read", {"evidenceId": "owned"}))["ok"] is False
    owner = _agent(one, tmp_path)
    assert (await owner._run_tool_call("evidence_read", {"evidenceId": "owned", "offset": -1}))["ok"] is False


def test_evidence_malformed_and_size_failures_are_nonfatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    path = Path(manager.session_file or "").with_suffix(".jsonl.evidence")
    path.write_text("not json\n", encoding="utf-8")
    assert manager.read_evidence("anything") is None
    monkeypatch.setattr("one.core.session_manager.EVIDENCE_MAX_RECORD_BYTES", 10)
    evidence_id, error = manager.append_evidence({"id": "too-big", "rawResult": {"text": "x" * 100}})
    assert evidence_id is None
    assert error and "record limit" in error


@pytest.mark.asyncio
async def test_mcp_success_and_error_are_durable_and_write_failure_is_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = _agent(manager, tmp_path)
    agent._mcp_manager = _Mcp()
    agent._active_tools.append("mcp_lookup")
    success = await agent._run_tool_call("mcp_lookup", {"token": "private"})
    assert success["evidenceId"]
    stored = manager.read_evidence(success["evidenceId"])
    assert stored and stored["args"]["token"] == "[REDACTED]"
    assert "MCP complete result" in json.dumps(stored["rawResult"])

    agent._mcp_manager = _Mcp(fail=True)
    failure = await agent._run_tool_call("mcp_lookup", {})
    assert failure["ok"] is False and failure["evidenceId"]
    assert "MCP raw failure" in json.dumps(manager.read_evidence(failure["evidenceId"]))

    monkeypatch.setattr(manager, "append_evidence", lambda evidence: (None, "disk full"))
    source = tmp_path / "small.txt"
    source.write_text("ok", encoding="utf-8")
    await agent._run_tool_call("read", {"path": str(source)})
    assert json.loads(agent.messages[-1]["content"])["evidenceUnavailable"] == "disk full"


def test_evidence_redacts_sensitive_status_and_hides_sidecar_metadata(tmp_path: Path) -> None:
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = _agent(manager, tmp_path)

    # Tool errors may carry structured diagnostic data; status must receive the
    # same recursive credential redaction as arguments and raw results.
    evidence_id, error = agent._store_tool_evidence({
        "tool": "test",
        "ok": False,
        "args": {},
        "error": {"authorization": "Bearer secret-value"},
    })
    assert error is None and evidence_id is not None
    stored = manager.read_evidence(evidence_id)
    assert stored is not None
    assert stored["status"]["error"] == {"authorization": "[REDACTED]"}

    retrieved = agent._read_evidence({"evidenceId": evidence_id})
    evidence = json.loads(retrieved["output"])
    assert "sessionId" not in evidence
    assert "type" not in evidence
    assert "version" not in evidence


def test_first_evidence_write_is_atomic_then_later_records_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    calls: list[str] = []
    from one.core.persistence import append_private_text as real_append
    from one.core.persistence import atomic_write_text as real_atomic

    def atomic(path: Path, text: str) -> None:
        calls.append("atomic")
        real_atomic(path, text)

    def append(path: Path, text: str) -> None:
        calls.append("append")
        real_append(path, text)

    monkeypatch.setattr("one.core.session_manager.atomic_write_text", atomic)
    monkeypatch.setattr("one.core.session_manager.append_private_text", append)
    assert manager.append_evidence({"id": "first"}) == ("first", None)
    assert manager.append_evidence({"id": "second"}) == ("second", None)
    # T031: the first record atomically creates segment 0, the second appends;
    # each write also atomically updates the manifest.
    assert calls == ["atomic", "atomic", "append", "atomic"]
