"""Parent-input mediation records shared by child sessions and the Main Agent.

A subagent cannot call ``ask_user``.  When it lacks context it calls
``request_parent_input``; the request is registered on the root broker (Main
Agent), persisted in a ``parent_input`` session entry and surfaced as the
additive ``parent_input_requested``/``parent_input_resolved``/
``parent_input_cancelled`` events.  The same attempt waits and resumes after
the answer; it is never finalized as failed and no new attempt is created.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from one.core.task_graph import bounded_redacted, validate_task_id

MAX_QUESTION_CHARS = 2000
MAX_REASON_CHARS = 2000
MAX_ANSWER_CHARS = 8000
MAX_ALTERNATIVES = 8
MAX_REQUEST_ID_CHARS = 128


def _text(value: Any, limit: int) -> str:
    return bounded_redacted(value, limit).strip()


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class ParentInputRequest:
    """One structured question from a subagent to its parent chain."""

    request_id: str
    question: str
    reason: str = ""
    blocking: bool = True
    recommendation: str = ""
    alternatives: tuple[str, ...] = ()
    task_id: str = "subagent"
    attempt_id: str | None = None
    source_session_id: str | None = None
    source_run_node_id: str | None = None
    parent_session_id: str | None = None
    graph_id: str | None = None
    status: str = "pending"
    answer: str = ""
    cancelled: bool = False
    resolution: str = ""
    created_at: float = 0.0
    resolved_at: float | None = None
    escalated: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if (not isinstance(self.request_id, str) or not self.request_id.strip()
                or len(self.request_id) > MAX_REQUEST_ID_CHARS):
            raise ValueError("request_id must be a non-empty string of at most 128 chars")
        self.request_id = self.request_id.strip()
        self.question = _text(self.question, MAX_QUESTION_CHARS)
        if not self.question:
            raise ValueError("request_parent_input requires a non-empty 'question'")
        self.reason = _text(self.reason, MAX_REASON_CHARS)
        self.recommendation = _text(self.recommendation, MAX_QUESTION_CHARS)
        cleaned = tuple(_text(item, 500) for item in (self.alternatives or ()) if str(item).strip())
        if len(cleaned) > MAX_ALTERNATIVES:
            raise ValueError(f"alternatives must contain at most {MAX_ALTERNATIVES} entries")
        self.alternatives = cleaned
        self.task_id = validate_task_id(self.task_id or "subagent", field_name="task_id")
        if self.attempt_id is not None:
            self.attempt_id = str(self.attempt_id)[:128]
        self.answer = bounded_redacted(self.answer, MAX_ANSWER_CHARS)
        if self.status not in {"pending", "resolved", "cancelled"}:
            raise ValueError("invalid parent input status")
        if self.resolution not in {"", "answered", "recommended", "blocked", "cancelled", "timeout"}:
            raise ValueError("invalid parent input resolution")

    def public_dict(self) -> dict[str, Any]:
        return {
            "requestId": self.request_id,
            "taskId": self.task_id,
            "attemptId": self.attempt_id,
            "question": self.question,
            "reason": self.reason,
            "blocking": self.blocking,
            "recommendation": self.recommendation,
            "alternatives": list(self.alternatives),
            "sourceSessionId": self.source_session_id,
            "sourceRunNodeId": self.source_run_node_id,
            "parentSessionId": self.parent_session_id,
            "graphId": self.graph_id,
            "status": self.status,
            "answer": self.answer,
            "cancelled": self.cancelled,
            "resolution": self.resolution,
            "escalated": list(self.escalated),
            "createdAt": self.created_at,
            "resolvedAt": self.resolved_at,
        }

    def to_record(self) -> dict[str, Any]:
        return {"version": 1, "kind": "parent_input", **self.public_dict()}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ParentInputRequest:
        return cls(
            request_id=str(raw.get("requestId", raw.get("request_id", ""))),
            question=str(raw.get("question", "")),
            reason=str(raw.get("reason", "") or ""),
            blocking=bool(raw.get("blocking", True)),
            recommendation=str(raw.get("recommendation", "") or ""),
            alternatives=tuple(raw.get("alternatives") or ()),
            task_id=str(raw.get("taskId", raw.get("task_id", "subagent")) or "subagent"),
            attempt_id=(str(raw["attemptId"]) if isinstance(raw.get("attemptId"), str)
                        and raw.get("attemptId") else None),
            source_session_id=raw.get("sourceSessionId"),
            source_run_node_id=raw.get("sourceRunNodeId"),
            parent_session_id=raw.get("parentSessionId"),
            graph_id=raw.get("graphId"),
            status=str(raw.get("status", "pending")),
            answer=str(raw.get("answer", "") or ""),
            cancelled=bool(raw.get("cancelled", False)),
            resolution=str(raw.get("resolution", "") or ""),
            created_at=_optional_float(raw.get("createdAt")) or 0.0,
            resolved_at=_optional_float(raw.get("resolvedAt")),
            escalated=tuple(str(item) for item in (raw.get("escalated") or ())
                            if isinstance(item, str) and item)[:16],
        )

    def event_fields(self) -> dict[str, Any]:
        return {
            "requestId": self.request_id,
            "sessionId": self.source_session_id,
            "taskId": self.task_id,
            "attemptId": self.attempt_id,
            "question": self.question,
            "reason": self.reason,
            "blocking": self.blocking,
            "recommendation": self.recommendation,
            "alternatives": list(self.alternatives),
            "sourceSessionId": self.source_session_id,
            "sourceRunNodeId": self.source_run_node_id,
            "parentSessionId": self.parent_session_id,
            "graphId": self.graph_id,
            "status": self.status,
            "answer": self.answer,
            "cancelled": self.cancelled,
            "resolution": self.resolution,
            "escalated": list(self.escalated),
        }


__all__ = ["ParentInputRequest", "MAX_ANSWER_CHARS", "MAX_QUESTION_CHARS"]
