"""Durable Task DAG domain models, independent of providers and the agent loop.

Invariants (T002):
- The task graph is acyclic; ``task_id`` values are unique within a graph.
- ``ready``, ``blocked`` and ``blocked_by_failure`` are *derived* views, never
  persisted task statuses.  Persisted statuses are ``pending``, ``running``,
  ``completed``, ``failed``, ``cancelled`` and ``interrupted``.
- Tasks that are ``running`` or ``completed`` are immutable in replan; their
  attempt trace and dependency edges cannot be rewritten.
- A task attempt is idempotent by ``attempt_id``: replaying a completion event
  cannot finalize the same attempt or task twice.
- Identifiers are deliberately distinct: ``job_id`` (FONE job), ``run_id`` and
  ``run_node_id`` (RunContext execution tree), ``graph_id`` (this Task DAG),
  ``task_id`` (logical DAG node), ``attempt_id`` (one execution try) and
  ``session_id`` (AgentSession JSONL transcript).  Only ``TaskAttempt`` links a
  logical task to its ``run_node_id`` + ``session_id``; no task-to-task edge is
  added to ``RunContext``.
- Results cross the task boundary only as a bounded, redacted ``TaskResult``
  plus explicit ``ArtifactRef`` references; full histories and raw tool output
  are never stored in task graph tables.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from one.core.provider_login import _redact_credentials
from one.tools.common import sanitize_display_text

MAX_TASKS = 64
MAX_DEPENDENCIES = 256
MAX_ATTEMPTS_PER_TASK = 5
MAX_ARTIFACTS_PER_ATTEMPT = 16
MAX_TITLE_CHARS = 200
MAX_DESCRIPTION_CHARS = 8000
MAX_TEXT_CHARS = 2000
MAX_ID_CHARS = 128
MAX_ATTEMPT_ID_CHARS = 320
MAX_TOOLS_PER_TASK = 32
MAX_URL_CHARS = 2048
MAX_ARTIFACT_REF_CHARS = 2048
MAX_REPORT_ERRORS = 8
MAX_REPORT_FIELDS = 32

_TASK_ID_RE = re.compile(rf"^[A-Za-z0-9_.:-]{{1,{MAX_ID_CHARS}}}$")


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    WAITING_FOR_PARENT_INPUT = "waiting_for_parent_input"


TERMINAL_TASK_STATUSES = frozenset({
    TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED,
})
ACTIVE_TASK_STATUSES = frozenset({TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT})


def bounded_redacted(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """Return a bounded, control-sanitized and credential-redacted string."""
    if value is None:
        return ""
    text = _redact_credentials(sanitize_display_text(str(value)))
    text = re.sub(r"(sk-[A-Za-z0-9]{8,}|Bearer\s+[A-Za-z0-9._\-~+/=]+)", "REDACTED", text)
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


def validate_task_id(value: Any, *, field_name: str = "task_id") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if not _TASK_ID_RE.match(value):
        raise ValueError(f"{field_name} has invalid characters or exceeds {MAX_ID_CHARS} chars")
    return value


def validate_max_attempts(value: Any) -> int:
    """One attempt-budget boundary for every path (live Task DAG test follow-up).

    Construction, ``dataclasses.replace`` and a plain in-place mutation all pass
    here, so internal code cannot reach a ``max_attempts`` the tool path rejects.
    """
    if type(value) is not int or not 1 <= value <= MAX_ATTEMPTS_PER_TASK:
        raise ValueError(f"task max_attempts must be an integer between 1 and {MAX_ATTEMPTS_PER_TASK}")
    return value


DEPENDENCY_CONDITIONS = frozenset({"success", "completed", "failed"})

# T094: explicit runtime retry classification, independent of external_state.
# ``retryable`` consumes the maxAttempts budget, ``permanent`` fails fast
# without another attempt, ``unknown_external_state`` never retries
# automatically and requires reconciliation, and ``not_applicable`` marks
# outcomes that are not logical task failures (success, cancellation, an
# admission refusal such as subagents_disabled or a lost capacity race).
RETRY_DISPOSITIONS = frozenset({
    "retryable", "permanent", "unknown_external_state", "not_applicable",
})
PERMANENT_RETRY_ERROR_TYPES = frozenset({
    "SubagentProviderUnavailable", "InvalidTaskGraph", "TaskGraphUnavailable",
    "RunAdmissionError",
})
REFUSAL_RETRY_ERROR_TYPES = frozenset({"subagents_disabled", "RunCapacityExceeded"})
# A transient provider/API failure that exhausted (or had disabled) in-child
# retries; the graph-level retry budget applies with retryBackoffSec.
TRANSIENT_RETRY_ERROR_TYPES = frozenset({"SubagentTransientError"})
MODEL_PROVENANCE_SOURCES = frozenset({"task", "preset", "session_default"})


def attempt_counts_toward_budget(attempt: TaskAttempt) -> bool:
    """False for admission refusals (they are not a logical task try)."""
    return not (
        attempt.status is TaskStatus.INTERRUPTED
        and attempt.error_type in REFUSAL_RETRY_ERROR_TYPES
    )


def attempt_counters(graph: TaskGraph, task_id: str) -> dict[str, Any]:
    """Consistent ``attemptsUsed``/``attemptsRemaining``/``maxAttempts`` (T094)."""
    task = graph.task(task_id)
    used = sum(1 for attempt in graph.attempts_for(task_id)
               if attempt_counts_toward_budget(attempt))
    remaining = max(0, task.max_attempts - used)
    latest = graph.latest_attempt_for(task_id)
    return {
        "attemptsUsed": used,
        "attemptsRemaining": remaining,
        "maxAttempts": task.max_attempts,
        "retryDisposition": latest.retry_disposition if latest is not None else None,
    }


def classify_retry_disposition(
    *,
    ok: bool,
    cancelled: bool = False,
    timed_out: bool = False,
    error_type: str | None = None,
    external_state: str = "none",
) -> str:
    """Return the runtime-controlled retry disposition for one outcome (T094).

    Priority: success/refusal/cancellation are not task failures, unknown
    external state (timeout, crash, missing finish) never auto-retries,
    configuration/admission failures are permanent, everything else is a
    transient failure eligible for another attempt up to ``maxAttempts``.
    """
    if ok:
        return "not_applicable"
    if error_type in REFUSAL_RETRY_ERROR_TYPES:
        return "not_applicable"
    if cancelled or external_state == "unknown":
        return "unknown_external_state"
    if timed_out:
        # T116: a timeout with no started external effects is retryable; a
        # timeout after an effecting tool remains unknown_external_state.
        return "retryable" if external_state == "known" else "unknown_external_state"
    if error_type in PERMANENT_RETRY_ERROR_TYPES:
        return "permanent"
    # Both transient provider errors and unclassified runtime failures are
    # retryable up to maxAttempts.
    return "retryable"


def validate_condition(value: Any) -> str:
    if value not in DEPENDENCY_CONDITIONS:
        allowed = ", ".join(sorted(DEPENDENCY_CONDITIONS))
        raise ValueError(f"task dependency condition must be one of: {allowed}")
    return str(value)


@dataclass(slots=True)
class TaskDependency:
    task_id: str
    depends_on: str
    condition: str = "success"

    def __post_init__(self) -> None:
        self.task_id = validate_task_id(self.task_id, field_name="dependency task_id")
        self.depends_on = validate_task_id(self.depends_on, field_name="depends_on")
        self.condition = validate_condition(self.condition)
        if self.task_id == self.depends_on:
            raise ValueError("self-dependency is not allowed")

    def to_dict(self) -> dict[str, Any]:
        return {"taskId": self.task_id, "dependsOn": self.depends_on, "condition": self.condition}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskDependency:
        depends = raw.get("dependsOn")
        if isinstance(depends, list):
            raise ValueError(
                "dependsOn must be a single task id string; use dependency_edges() to expand a list"
            )
        return cls(
            task_id=str(raw.get("taskId", "")),
            depends_on=str(depends if depends is not None else ""),
            condition=str(raw.get("condition", "success")),
        )


def dependency_edges(raw: dict[str, Any], *, index: int | None = None) -> list[TaskDependency]:
    """Normalize one dependency spec into TaskDependency rows (T091).

    ``dependencies[].dependsOn`` accepts a single task id (string) or a list
    of ids — a list expands into one edge per id, matching ``tasks[].dependsOn``.
    The error for a malformed value is explicit instead of the raw
    ``invalid characters`` validation from casting a list to a string.
    """
    if not isinstance(raw, dict):
        raise ValueError("dependencies entries must be objects")
    task_id = raw.get("taskId", raw.get("task_id"))
    depends = raw.get("dependsOn", raw.get("depends_on"))
    condition = raw.get("condition", "success")
    where = f"dependencies[{index}]" if index is not None else f"dependency for {task_id}"
    if isinstance(depends, str):
        ids: list[Any] = [depends]
    elif isinstance(depends, list):
        if not depends:
            raise ValueError(f"{where}.dependsOn must not be an empty list")
        if not all(isinstance(item, str) for item in depends):
            raise ValueError(f"{where}.dependsOn must be a string or a list of task id strings")
        ids = list(depends)
    else:
        raise ValueError(f"{where}.dependsOn must be a task id string or a list of task id strings")
    return [TaskDependency(str(task_id or ""), dep, condition) for dep in ids]


@dataclass(slots=True)
class ArtifactRef:
    """One verifiable file artifact observed by the runtime (T085).

    ``sha256``, ``mtime`` and ``observed_at`` are read from the filesystem by
    the runtime when the attempt is finalized — never taken from the child's
    free-text report.  ``task_id``/``attempt_id`` bind each entry to its owner
    so a replan or a second attempt cannot rewrite an earlier manifest.
    """

    kind: str
    ref: str
    label: str = ""
    media_type: str = ""
    size_bytes: int | None = None
    sha256: str | None = None
    mtime: float | None = None
    observed_at: float | None = None
    task_id: str | None = None
    attempt_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind.strip() or len(self.kind) > 64:
            raise ValueError("artifact kind must be a non-empty string of at most 64 chars")
        if not isinstance(self.ref, str) or not self.ref.strip():
            raise ValueError("artifact ref must be a non-empty string")
        self.kind = self.kind.strip()
        self.ref = bounded_redacted(self.ref, MAX_ARTIFACT_REF_CHARS)
        self.label = bounded_redacted(self.label, MAX_TITLE_CHARS)
        self.media_type = bounded_redacted(self.media_type, 128)
        if self.size_bytes is not None:
            if type(self.size_bytes) is not int or self.size_bytes < 0:
                raise ValueError("artifact size_bytes must be a non-negative integer or None")
            self.size_bytes = min(self.size_bytes, 10**18)
        if self.sha256 is not None:
            if not isinstance(self.sha256, str) or len(self.sha256) != 64:
                raise ValueError("artifact sha256 must be a 64-char hex digest or None")
            self.sha256 = self.sha256.lower()
        for name in ("mtime", "observed_at"):
            value = getattr(self, name)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"artifact {name} must be a timestamp or None")
                setattr(self, name, float(value))
        if self.task_id is not None:
            self.task_id = validate_task_id(self.task_id, field_name="artifact task_id")
        if self.attempt_id is not None:
            self.attempt_id = bounded_redacted(self.attempt_id, MAX_ATTEMPT_ID_CHARS)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "ref": self.ref, "label": self.label,
                "mediaType": self.media_type, "sizeBytes": self.size_bytes,
                "sha256": self.sha256, "mtime": self.mtime, "observedAt": self.observed_at,
                "taskId": self.task_id, "attemptId": self.attempt_id}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ArtifactRef:
        return cls(
            kind=raw.get("kind"),
            ref=raw.get("ref"),
            label=raw.get("label", ""),
            media_type=raw.get("mediaType", raw.get("media_type", "")),
            size_bytes=raw.get("sizeBytes", raw.get("size_bytes")),
            sha256=raw.get("sha256"),
            mtime=raw.get("mtime"),
            observed_at=raw.get("observedAt", raw.get("observed_at")),
            task_id=raw.get("taskId", raw.get("task_id")),
            attempt_id=raw.get("attemptId", raw.get("attempt_id")),
        )


def observe_artifact(
    path: str | Path,
    *,
    cwd: str | Path | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    label: str = "",
    kind: str = "file",
    now: float | None = None,
    max_bytes: int = 64 * 1024 * 1024,
) -> ArtifactRef | None:
    """Read artifact facts from the filesystem (never from model text).

    Returns ``None`` when the path is missing, not a regular file or larger
    than *max_bytes*; callers fall back to a plain reference with unknown
    metadata.  Reads are bounded so a manifest cannot stall a run.
    """
    import hashlib
    from pathlib import Path as _Path

    candidate = _Path(path)
    if not candidate.is_absolute() and cwd is not None:
        candidate = _Path(cwd) / candidate
    try:
        info = candidate.stat()
    except OSError:
        return None
    if not candidate.is_file():
        return None
    if info.st_size > max_bytes:
        return None
    digest = hashlib.sha256()
    try:
        with candidate.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    display = str(candidate)
    if cwd is not None:
        try:
            display = str(candidate.resolve().relative_to(_Path(cwd).resolve()))
        except (OSError, ValueError):
            display = str(candidate)
    return ArtifactRef(
        kind=kind, ref=display, label=label or candidate.name,
        media_type="", size_bytes=int(info.st_size),
        sha256=digest.hexdigest(), mtime=float(info.st_mtime),
        observed_at=time.time() if now is None else float(now),
        task_id=task_id, attempt_id=attempt_id,
    )


@dataclass(slots=True)
class TaskNode:
    task_id: str
    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    priority: int = 0
    max_attempts: int = 1
    preset: str | None = None
    model: str | None = None
    tools: tuple[str, ...] | None = None
    mcp_servers: tuple[str, ...] | None = None
    timeout_sec: int | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    result_summary: str = ""
    error_summary: str = ""
    external_state: str = "none"
    order: int = 0
    # Retry backoff: a failed attempt eligible for retry waits this long before
    # becoming dispatchable again; retry_not_before is the absolute timestamp.
    retry_backoff_sec: int = 0
    retry_not_before: float | None = None

    def __setattr__(self, name: str, value: Any) -> None:
        """Validate the attempt budget on assignment, not only at construction.

        ``TaskNode`` is a mutable dataclass: without this guard a mutation such
        as ``node.max_attempts = 9`` reached graphs and sidecars with a value the
        tool path rejects with ``task max_attempts must be an integer between 1 and 5``.
        """
        if name == "max_attempts":
            value = validate_max_attempts(value)
        object.__setattr__(self, name, value)

    def __post_init__(self) -> None:
        self.task_id = validate_task_id(self.task_id)
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("task title must be a non-empty string")
        self.title = bounded_redacted(self.title, MAX_TITLE_CHARS)
        if not isinstance(self.description, str):
            raise ValueError("task description must be a string")
        self.description = bounded_redacted(self.description, MAX_DESCRIPTION_CHARS)
        if not isinstance(self.status, TaskStatus):
            self.status = TaskStatus(str(self.status))
        if type(self.priority) is not int or not -1_000_000 <= self.priority <= 1_000_000:
            raise ValueError("task priority must be an integer within bounds")
        validate_max_attempts(self.max_attempts)
        if self.preset is not None and (not isinstance(self.preset, str) or not self.preset.strip() or len(self.preset) > 128):
            raise ValueError("task preset must be a non-empty string of at most 128 chars or None")
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 256):
            raise ValueError("task model must be a non-empty string of at most 256 chars or None")
        for name in ("tools", "mcp_servers"):
            value = getattr(self, name)
            if value is not None:
                if not isinstance(value, (list, tuple)) or len(value) > MAX_TOOLS_PER_TASK:
                    raise ValueError(f"task {name} must be a bounded list of strings or None")
                cleaned = tuple(str(item) for item in value)
                if any(not item.strip() or len(item) > 128 for item in cleaned):
                    raise ValueError(f"task {name} entries must be non-empty strings")
                setattr(self, name, cleaned)
        if self.timeout_sec is not None and (type(self.timeout_sec) is not int or not 0 <= self.timeout_sec <= 86_400):
            raise ValueError("task timeout_sec must be a non-negative integer up to 86400 or None")
        self.result_summary = bounded_redacted(self.result_summary, MAX_TEXT_CHARS)
        self.error_summary = bounded_redacted(self.error_summary, MAX_TEXT_CHARS)
        if self.external_state not in {"none", "known", "unknown"}:
            raise ValueError("task external_state must be none, known or unknown")
        if type(self.order) is not int or self.order < 0:
            raise ValueError("task order must be a non-negative integer")
        if (type(self.retry_backoff_sec) is not int
                or not 0 <= self.retry_backoff_sec <= 3600):
            raise ValueError("task retry_backoff_sec must be an integer between 0 and 3600")
        if self.retry_not_before is not None:
            if isinstance(self.retry_not_before, bool) or not isinstance(self.retry_not_before, (int, float)):
                raise ValueError("task retry_not_before must be a timestamp or None")
            self.retry_not_before = float(self.retry_not_before)

    def to_dict(self) -> dict[str, Any]:
        return {
            "taskId": self.task_id, "title": self.title, "description": self.description,
            "status": self.status.value, "priority": self.priority, "maxAttempts": self.max_attempts,
            "preset": self.preset, "model": self.model,
            "tools": list(self.tools) if self.tools is not None else None,
            "mcpServers": list(self.mcp_servers) if self.mcp_servers is not None else None,
            "timeoutSec": self.timeout_sec, "createdAt": self.created_at, "updatedAt": self.updated_at,
            "resultSummary": self.result_summary, "errorSummary": self.error_summary,
            "externalState": self.external_state, "order": self.order,
            "retryBackoffSec": self.retry_backoff_sec,
            "retryNotBefore": self.retry_not_before,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskNode:
        tools = raw.get("tools")
        servers = raw.get("mcpServers", raw.get("mcp_servers"))
        if tools is not None and not isinstance(tools, list):
            raise ValueError("task tools must be a list of strings or None")
        if servers is not None and not isinstance(servers, list):
            raise ValueError("task mcpServers must be a list of strings or None")
        return cls(
            task_id=str(raw.get("taskId", raw.get("task_id", ""))),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            status=TaskStatus(str(raw.get("status", "pending"))),
            priority=raw.get("priority", 0),
            max_attempts=raw.get("maxAttempts", raw.get("max_attempts", 1)),
            preset=raw.get("preset"), model=raw.get("model"),
            tools=tuple(tools) if isinstance(tools, list) else None,
            mcp_servers=tuple(servers) if isinstance(servers, list) else None,
            timeout_sec=raw.get("timeoutSec", raw.get("timeout_sec")),
            created_at=float(raw.get("createdAt", raw.get("created_at", 0.0)) or 0.0),
            updated_at=float(raw.get("updatedAt", raw.get("updated_at", 0.0)) or 0.0),
            result_summary=str(raw.get("resultSummary", raw.get("result_summary", "")) or ""),
            error_summary=str(raw.get("errorSummary", raw.get("error_summary", "")) or ""),
            external_state=str(raw.get("externalState", raw.get("external_state", "none"))),
            order=raw.get("order", 0),
            retry_backoff_sec=raw.get("retryBackoffSec", raw.get("retry_backoff_sec", 0)),
            retry_not_before=raw.get("retryNotBefore", raw.get("retry_not_before")),
        )


def validate_task_report(report: Any) -> list[str]:
    """Deterministic, code-free validation of a child's JSON report (T087).

    Rules are structural only: a ``<name>Count`` counter must equal the length
    of the matching ``<name>``/``<name>s``/``<name>es`` list, counters must be
    non-negative integers (not booleans) and string ids must be non-empty.
    Returns a bounded list of human-readable errors; empty means valid.
    """
    errors: list[str] = []
    if report is None:
        return errors
    if not isinstance(report, dict):
        return ["report must be a JSON object"]
    if len(report) > MAX_REPORT_FIELDS:
        errors.append(f"report has more than {MAX_REPORT_FIELDS} fields")
    for key, value in list(report.items())[:MAX_REPORT_FIELDS]:
        if not isinstance(key, str):
            errors.append("report keys must be strings")
            continue
        if key.endswith("Count"):
            stem = key[:-5]
            if type(value) is not int or value < 0:
                errors.append(f"{key} must be a non-negative integer")
                continue
            for candidate in (stem, stem + "s", stem + "es", stem + "ies"):
                items = report.get(candidate)
                if isinstance(items, list):
                    if value != len(items):
                        errors.append(f"{key}={value} does not match len({candidate})={len(items)}")
                    break
        elif key.lower().endswith("id") and not key.endswith("Ids"):
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{key} must be a non-empty string")
        elif isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            errors.append(f"{key} must be a finite number")
    return errors[:MAX_REPORT_ERRORS]


@dataclass(slots=True)
class TaskAttempt:
    attempt_id: str
    task_id: str
    number: int
    status: TaskStatus = TaskStatus.PENDING
    started_at: float | None = None
    ended_at: float | None = None
    run_node_id: str | None = None
    session_id: str | None = None
    summary: str = ""
    error_summary: str = ""
    error_type: str | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    external_state: str = "none"
    timed_out: bool = False
    report: dict[str, Any] | None = None
    report_errors: tuple[str, ...] = ()
    # Reserved: the runtime never computes a verdict on a child's own
    # report.  `report` + `reportErrors` are the structured-report validation
    # result; `None` here means "no verification performed", never "failed".
    report_verified: bool | None = None
    retry_disposition: str | None = None
    external_effects: tuple[dict[str, Any], ...] = ()
    # T106: provider-requested delay (seconds) before the next attempt.
    retry_after: float | None = None
    # T120/D-009 model provenance (derived, never mandatory)
    requested_model: str | None = None
    effective_model: str | None = None
    model_source: str = "session_default"

    @property
    def report_status(self) -> str:
        if self.report is None:
            return "absent"
        if self.report_errors:
            return "invalid"
        if self.report_verified is False:
            return "unverified"
        return "valid"

    def __post_init__(self) -> None:
        if (not isinstance(self.attempt_id, str) or not self.attempt_id.strip()
                or len(self.attempt_id) > MAX_ATTEMPT_ID_CHARS):
            raise ValueError(f"attempt_id must be a non-empty string of at most {MAX_ATTEMPT_ID_CHARS} chars")
        self.task_id = validate_task_id(self.task_id)
        if type(self.number) is not int or self.number < 1:
            raise ValueError("attempt number must be a positive integer")
        if not isinstance(self.status, TaskStatus):
            self.status = TaskStatus(str(self.status))
        if self.status == TaskStatus.PENDING:
            raise ValueError("TaskAttempt cannot remain pending; use TaskStatus.RUNNING or terminal")
        if not isinstance(self.artifacts, (list, tuple)) or len(self.artifacts) > MAX_ARTIFACTS_PER_ATTEMPT:
            raise ValueError(f"attempt artifacts must be a bounded list (max {MAX_ARTIFACTS_PER_ATTEMPT})")
        self.artifacts = tuple(self.artifacts)
        if any(not isinstance(item, ArtifactRef) for item in self.artifacts):
            raise ValueError("attempt artifacts must be ArtifactRef instances")
        self.summary = bounded_redacted(self.summary, MAX_TEXT_CHARS)
        self.error_summary = bounded_redacted(self.error_summary, MAX_TEXT_CHARS)
        if self.error_type is not None:
            self.error_type = bounded_redacted(self.error_type, 128) or None
        if self.external_state not in {"none", "known", "unknown"}:
            raise ValueError("attempt external_state must be none, known or unknown")
        if self.report is not None and not isinstance(self.report, dict):
            raise ValueError("attempt report must be a dict or None")
        if self.report is None:
            self.report_errors = ()
            if self.report_verified is not None:
                raise ValueError("attempt report_verified requires a report")
        else:
            import json as _json

            encoded = _json.dumps(self.report, ensure_ascii=False, sort_keys=True)
            if len(encoded) > 16_000:
                raise ValueError("attempt report is too large")
            self.report = _json.loads(encoded)
            errors = validate_task_report(self.report)
            if self.report_errors:
                errors = list(self.report_errors)
            self.report_errors = tuple(errors)[:MAX_REPORT_ERRORS]
        if self.report_verified not in (None, True, False):
            raise ValueError("attempt report_verified must be a bool or None")
        if self.retry_after is not None:
            if isinstance(self.retry_after, bool) or not isinstance(self.retry_after, (int, float)) or self.retry_after < 0:
                raise ValueError("attempt retry_after must be a non-negative number or None")
            self.retry_after = float(self.retry_after)
        if self.retry_disposition is not None and self.retry_disposition not in RETRY_DISPOSITIONS:
            raise ValueError("attempt retry_disposition must be one of: "
                             + ", ".join(sorted(RETRY_DISPOSITIONS)))
        self.external_effects = tuple(
            {"tool": str(item.get("tool") or ""), "status": str(item.get("status") or "started")}
            for item in (self.external_effects or ()) if isinstance(item, dict)
        )[:64]
        for field in ("requested_model", "effective_model"):
            value = getattr(self, field)
            if value is not None and (not isinstance(value, str) or len(value) > 256):
                raise ValueError(f"attempt {field} must be a string of at most 256 chars or None")
        if self.model_source not in MODEL_PROVENANCE_SOURCES:
            raise ValueError("attempt model_source must be one of: "
                             + ", ".join(sorted(MODEL_PROVENANCE_SOURCES)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "attemptId": self.attempt_id, "taskId": self.task_id, "number": self.number,
            "status": self.status.value, "startedAt": self.started_at, "endedAt": self.ended_at,
            "runNodeId": self.run_node_id, "sessionId": self.session_id,
            "summary": self.summary, "errorSummary": self.error_summary, "errorType": self.error_type,
            "artifacts": [item.to_dict() for item in self.artifacts],
            "externalState": self.external_state, "timedOut": self.timed_out,
            "retryDisposition": self.retry_disposition,
            "externalEffects": [dict(item) for item in self.external_effects],
            "retryAfterSec": self.retry_after,
            "requestedModel": self.requested_model,
            "effectiveModel": self.effective_model,
            "modelSource": self.model_source,
            "reportStatus": self.report_status, "reportErrors": list(self.report_errors),
            # T101: the report itself must survive the round trip; without it
            # apply_replan() rebuilds attempts without the payload and every
            # replan fails with "replan cannot rewrite attempt ...".
            "report": self.report, "reportVerified": self.report_verified,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskAttempt:
        raw_artifacts = raw.get("artifacts") or []
        artifacts = tuple(
            ArtifactRef.from_dict(item) for item in raw_artifacts
            if isinstance(item, dict)
        )
        return cls(
            attempt_id=str(raw.get("attemptId", raw.get("attempt_id", ""))),
            task_id=str(raw.get("taskId", raw.get("task_id", ""))),
            number=raw.get("number", 1),
            status=TaskStatus(str(raw.get("status", "interrupted"))),
            started_at=raw.get("startedAt", raw.get("started_at")),
            ended_at=raw.get("endedAt", raw.get("ended_at")),
            run_node_id=raw.get("runNodeId", raw.get("run_node_id")),
            session_id=raw.get("sessionId", raw.get("session_id")),
            summary=str(raw.get("summary", "") or ""),
            error_summary=str(raw.get("errorSummary", raw.get("error_summary", "")) or ""),
            error_type=raw.get("errorType", raw.get("error_type")),
            artifacts=artifacts,
            external_state=str(raw.get("externalState", raw.get("external_state", "none"))),
            timed_out=bool(raw.get("timedOut", raw.get("timed_out", False))),
            report=raw.get("report") if isinstance(raw.get("report"), dict) else None,
            report_errors=tuple(raw.get("reportErrors") or ()),
            report_verified=raw.get("reportVerified"),
            retry_disposition=raw.get("retryDisposition", raw.get("retry_disposition")),
            external_effects=tuple(
                item for item in (raw.get("externalEffects") or []) if isinstance(item, dict)
            ),
            retry_after=raw.get("retryAfterSec", raw.get("retry_after")),
            requested_model=raw.get("requestedModel", raw.get("requested_model")),
            effective_model=raw.get("effectiveModel", raw.get("effective_model")),
            model_source=str(raw.get("modelSource", raw.get("model_source", "session_default"))
                             or "session_default"),
        )


@dataclass(frozen=True, slots=True)
class TaskResult:
    """The only result contract between a task attempt and the graph scheduler."""

    ok: bool
    summary: str = ""
    error_summary: str = ""
    error_type: str | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    session_id: str | None = None
    run_node_id: str | None = None
    external_state: str = "none"
    timed_out: bool = False
    cancelled: bool = False
    report: dict[str, Any] | None = None
    report_errors: tuple[str, ...] = ()
    # Reserved: pass-through of a caller-supplied value only.
    report_verified: bool | None = None
    # T116: runtime record of external-side-effect tool calls in this attempt.
    external_effects: tuple[dict[str, Any], ...] = ()
    # T106: provider-requested delay (seconds) before the next attempt.
    retry_after: float | None = None

    @property
    def report_status(self) -> str:
        """``absent`` | ``valid`` | ``invalid`` | ``unverified``."""
        if self.report is None:
            return "absent"
        if self.report_errors:
            return "invalid"
        if self.report_verified is False:
            return "unverified"
        return "valid"

    def __post_init__(self) -> None:
        effects = tuple(
            {"tool": str(item.get("tool") or ""), "status": str(item.get("status") or "started")}
            for item in (self.external_effects or ()) if isinstance(item, dict)
        )[:64]
        object.__setattr__(self, "external_effects", effects)
        if self.retry_after is not None:
            if (isinstance(self.retry_after, bool) or not isinstance(self.retry_after, (int, float))
                    or self.retry_after < 0):
                raise ValueError("TaskResult.retry_after must be a non-negative number or None")
            object.__setattr__(self, "retry_after", float(self.retry_after))
        if self.report is not None:
            if not isinstance(self.report, dict):
                raise ValueError("TaskResult.report must be a dict or None")
            import json as _json

            encoded = _json.dumps(self.report, ensure_ascii=False, sort_keys=True)
            if len(encoded) > 16_000:
                raise ValueError("TaskResult.report is too large")
            object.__setattr__(self, "report", _json.loads(encoded))
            errors = validate_task_report(self.report)
            object.__setattr__(self, "report_errors", tuple(errors))
        elif self.report_errors:
            raise ValueError("TaskResult.report_errors requires a report")
        if self.report_verified not in (None, True, False):
            raise ValueError("TaskResult.report_verified must be a bool or None")
        if type(self.ok) is not bool:
            raise ValueError("TaskResult.ok must be a bool")
        if not isinstance(self.artifacts, (list, tuple)) or len(self.artifacts) > MAX_ARTIFACTS_PER_ATTEMPT:
            raise ValueError(f"TaskResult.artifacts must be bounded (max {MAX_ARTIFACTS_PER_ATTEMPT})")
        if any(not isinstance(item, ArtifactRef) for item in self.artifacts):
            raise ValueError("TaskResult.artifacts must be ArtifactRef instances")
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "summary", bounded_redacted(self.summary, MAX_TEXT_CHARS))
        object.__setattr__(self, "error_summary", bounded_redacted(self.error_summary, MAX_TEXT_CHARS))
        object.__setattr__(self, "error_type", bounded_redacted(self.error_type, 128) or None if self.error_type else None)
        if self.external_state not in {"none", "known", "unknown"}:
            raise ValueError("TaskResult.external_state must be none, known or unknown")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "summary": self.summary, "errorSummary": self.error_summary,
            "errorType": self.error_type, "artifacts": [item.to_dict() for item in self.artifacts],
            "sessionId": self.session_id, "runNodeId": self.run_node_id,
            "externalState": self.external_state, "timedOut": self.timed_out,
            "cancelled": self.cancelled,
            "retryAfterSec": self.retry_after,
            "reportStatus": self.report_status,
            "reportErrors": list(self.report_errors),
            "externalEffects": [dict(item) for item in self.external_effects],
        }

    @classmethod
    def from_subagent_result(cls, payload: dict[str, Any], *, run_node_id: str | None = None) -> TaskResult:
        """Map the existing subagent lifecycle dict; model text alone never means success."""
        raw_ok = payload.get("ok") is True and payload.get("finished") is not False
        error_type = payload.get("errorType")
        error_text = payload.get("error")
        if raw_ok:
            error_text = None
            error_type = None
        artifacts: tuple[ArtifactRef, ...] = ()
        raw_artifacts = payload.get("artifacts")
        if isinstance(raw_artifacts, list):
            parsed: list[ArtifactRef] = []
            for item in raw_artifacts[:MAX_ARTIFACTS_PER_ATTEMPT]:
                if isinstance(item, ArtifactRef):
                    parsed.append(item)
                elif isinstance(item, dict) and item.get("ref"):
                    try:
                        parsed.append(ArtifactRef.from_dict(item))
                    except ValueError:
                        continue
            artifacts = tuple(parsed)
        external = payload.get("externalState")
        if external not in {"none", "known", "unknown"}:
            if raw_ok:
                external = "none"
            elif error_type in {"GoalNotSatisfied", "SubagentTransientError"}:
                # Clean finish without goal success, or a transient provider
                # error after in-child retries: effects are inspectable and
                # the graph may retry up to maxAttempts.
                external = "known"
            elif error_type in {"SubagentProviderUnavailable", "InvalidTaskGraph",
                               "TaskGraphUnavailable", "RunAdmissionError",
                               "RunCapacityExceeded", "subagents_disabled"}:
                external = "none"
            else:
                external = "unknown"
        timed_out = bool(payload.get("timedOut")) or error_type in {"SubagentIdleTimeout", "SubagentMaxDuration", "SubagentTimeout"}
        cancelled = bool(payload.get("cancelled")) or error_type in {"SubagentCancelled", "CancelledError"}
        raw_retry_after = payload.get("retryAfterSec")
        retry_after: float | None = None
        if (isinstance(raw_retry_after, (int, float)) and not isinstance(raw_retry_after, bool)
                and raw_retry_after > 0):
            retry_after = float(raw_retry_after)
        raw_effects = payload.get("externalEffects")
        effects = tuple(item for item in raw_effects if isinstance(item, dict)) \
            if isinstance(raw_effects, list) else ()
        # T116: classification from runtime evidence, never from model text.
        # An empty effect list together with a timeout/incomplete outcome means
        # no external side effect was started -> known state and retryable;
        # a started effect (or missing evidence) stays unknown.
        if timed_out:
            external = "known" if isinstance(raw_effects, list) and not effects else "unknown"
        if (error_type == "IncompleteExecution" and not timed_out and not cancelled
                and isinstance(raw_effects, list) and not effects):
            external = "known"
        # L3/T094: an older/over-broad "unknown" from the child lifecycle must
        # not hide a cleanly classified outcome: a finished goal-failure or a
        # transient provider error is known and inspectable.
        if (not timed_out and not cancelled and external == "unknown"
                and error_type in {"GoalNotSatisfied", "SubagentTransientError"}):
            external = "known"
        # A failed attempt with any captured effect cannot claim that no
        # external state exists, even when the provider failure itself is
        # normally classified as a pre-execution/permanent error. Preserve
        # the evidence and require explicit task_graph_resolve before retry.
        if not raw_ok and effects:
            external = "unknown"
        raw_report = payload.get("report")
        report: dict[str, Any] | None = None
        if isinstance(raw_report, dict):
            try:
                report = dict(raw_report)
            except Exception:
                report = None
        return cls(
            ok=raw_ok and not timed_out and not cancelled,
            summary=str(payload.get("summary") or payload.get("output") or ""),
            error_summary=str(error_text or ""),
            error_type=str(error_type) if error_type else None,
            artifacts=artifacts,
            session_id=str(payload["sessionId"]) if payload.get("sessionId") else None,
            run_node_id=run_node_id,
            external_state=external,
            timed_out=timed_out,
            cancelled=cancelled,
            report=report,
            report_errors=tuple(validate_task_report(report)) if report is not None else (),
            report_verified=payload.get("reportVerified")
            if payload.get("reportVerified") in (None, True, False) else None,
            external_effects=effects,
            retry_after=retry_after,
        )


# T113 (D-001): closed set of explicit resolutions for external_state=unknown.
RESOLUTION_DECISIONS = frozenset({
    "confirmed_no_effects", "effects_verified", "compensated", "still_unknown",
})
RESOLUTION_UNBLOCKING = frozenset({
    "confirmed_no_effects", "effects_verified", "compensated",
})
#: Decisions that leave the task resumable by an explicit resume operation.
#: ``effects_verified`` closes the task instead and must never re-execute it.
RESOLUTION_RESUMABLE = frozenset({"confirmed_no_effects", "compensated"})
#: Decisions that require non-empty evidence before they are accepted.
RESOLUTION_EVIDENCE_REQUIRED = frozenset({"effects_verified", "compensated"})


@dataclass(frozen=True, slots=True)
class TaskResolution:
    """One auditable resolution of an attempt with unknown external state."""

    resolution_id: str
    graph_id: str
    task_id: str
    attempt_id: str
    decision: str
    author: str = "main"
    evidence: str = ""
    created_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.graph_id or len(self.graph_id) > MAX_ID_CHARS:
            raise ValueError("resolution graph_id must be a non-empty string")
        object.__setattr__(self, "task_id",
                           validate_task_id(self.task_id, field_name="resolution task_id"))
        if not isinstance(self.attempt_id, str) or not self.attempt_id:
            raise ValueError("resolution attempt_id must be a non-empty string")
        if self.decision not in RESOLUTION_DECISIONS:
            allowed = ", ".join(sorted(RESOLUTION_DECISIONS))
            raise ValueError(f"resolution decision must be one of: {allowed}")
        object.__setattr__(self, "author", bounded_redacted(self.author, 128) or "main")
        object.__setattr__(self, "evidence", bounded_redacted(self.evidence, MAX_TEXT_CHARS))
        if self.decision in RESOLUTION_EVIDENCE_REQUIRED and not self.evidence.strip():
            raise ValueError(
                f"evidence is required for resolution decision {self.decision}"
            )

    @property
    def unblocks(self) -> bool:
        return self.decision in RESOLUTION_UNBLOCKING

    @property
    def closes_task(self) -> bool:
        """``effects_verified`` closes the task as verified success (no re-run)."""
        return self.decision == "effects_verified"

    @property
    def allows_resume(self) -> bool:
        """Only no-effects and compensated resolutions permit a later resume."""
        return self.decision in RESOLUTION_RESUMABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolutionId": self.resolution_id, "graphId": self.graph_id,
            "taskId": self.task_id, "attemptId": self.attempt_id,
            "decision": self.decision, "author": self.author,
            "evidence": self.evidence, "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskResolution:
        return cls(
            resolution_id=str(raw.get("resolutionId", raw.get("resolution_id", ""))),
            graph_id=str(raw.get("graphId", raw.get("graph_id", ""))),
            task_id=str(raw.get("taskId", raw.get("task_id", ""))),
            attempt_id=str(raw.get("attemptId", raw.get("attempt_id", ""))),
            decision=str(raw.get("decision", "")),
            author=str(raw.get("author", "main") or "main"),
            evidence=str(raw.get("evidence", "") or ""),
            created_at=float(raw.get("createdAt", raw.get("created_at", 0.0)) or 0.0),
        )


@dataclass(slots=True)
class TaskGraph:
    graph_id: str
    session_id: str
    title: str = ""
    revision: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    tasks: tuple[TaskNode, ...] = ()
    dependencies: tuple[TaskDependency, ...] = ()
    attempts: tuple[TaskAttempt, ...] = ()
    # T113: auditable resolutions of external_state=unknown attempts.
    resolutions: tuple[TaskResolution, ...] = ()
    # T115/D-003: execute mode of the graph (None = unknown/legacy; False =
    # created with execute=false and never dispatched; True = may execute).
    auto_execute: bool | None = None
    # T121/D-010: optional lower per-graph concurrency limit (OQ-06).
    max_concurrent: int | None = None
    # T119/D-008 (OQ-03): opt-in git worktree isolation.  When worktree_path
    # is set, children of this graph execute with that directory as their cwd;
    # base_commit/start_dirty record how the isolated start state was made.
    base_commit: str | None = None
    worktree_path: str | None = None
    worktree_id: str | None = None
    start_dirty: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.graph_id, str) or not self.graph_id.strip() or len(self.graph_id) > MAX_ID_CHARS:
            raise ValueError("graph_id must be a non-empty string")
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        self.title = bounded_redacted(self.title, MAX_TITLE_CHARS)
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("graph revision must be a non-negative integer")
        if not isinstance(self.tasks, (list, tuple)) or len(self.tasks) > MAX_TASKS:
            raise ValueError(f"graph supports at most {MAX_TASKS} tasks")
        if not all(isinstance(item, TaskNode) for item in self.tasks):
            raise ValueError("graph tasks must be TaskNode instances")
        self.tasks = tuple(self.tasks)
        if len({item.task_id for item in self.tasks}) != len(self.tasks):
            raise ValueError("task_id values must be unique within a graph")
        if not isinstance(self.dependencies, (list, tuple)) or len(self.dependencies) > MAX_DEPENDENCIES:
            raise ValueError(f"graph supports at most {MAX_DEPENDENCIES} dependencies")
        if not all(isinstance(item, TaskDependency) for item in self.dependencies):
            raise ValueError("graph dependencies must be TaskDependency instances")
        self.dependencies = tuple(self.dependencies)
        if not isinstance(self.attempts, (list, tuple)):
            raise ValueError("graph attempts must be a list")
        if not all(isinstance(item, TaskAttempt) for item in self.attempts):
            raise ValueError("graph attempts must be TaskAttempt instances")
        self.attempts = tuple(self.attempts)
        if len({item.attempt_id for item in self.attempts}) != len(self.attempts):
            raise ValueError("attempt_id values must be unique within a graph")
        if not isinstance(self.resolutions, (list, tuple)):
            raise ValueError("graph resolutions must be a list")
        if not all(isinstance(item, TaskResolution) for item in self.resolutions):
            raise ValueError("graph resolutions must be TaskResolution instances")
        self.resolutions = tuple(self.resolutions)
        if len({item.resolution_id for item in self.resolutions}) != len(self.resolutions):
            raise ValueError("resolution_id values must be unique within a graph")
        if self.max_concurrent is not None and (
            type(self.max_concurrent) is not int or self.max_concurrent < 1
        ):
            raise ValueError("graph maxConcurrent must be a positive integer or None")
        for field in ("base_commit", "worktree_path", "worktree_id"):
            value = getattr(self, field)
            if value is not None and (not isinstance(value, str) or len(value) > 4096):
                raise ValueError(f"graph {field} must be a string of at most 4096 chars or None")
        if not isinstance(self.start_dirty, (list, tuple)) or not all(
            isinstance(item, str) for item in self.start_dirty
        ):
            raise ValueError("graph start_dirty must be a list of strings")
        self.start_dirty = tuple(self.start_dirty)[:64]

    @property
    def task_map(self) -> dict[str, TaskNode]:
        return {task.task_id: task for task in self.tasks}

    def task(self, task_id: str) -> TaskNode:
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        raise KeyError(task_id)

    def attempt(self, attempt_id: str) -> TaskAttempt:
        for attempt in self.attempts:
            if attempt.attempt_id == attempt_id:
                return attempt
        raise KeyError(attempt_id)

    def dependencies_for(self, task_id: str) -> list[TaskDependency]:
        return [dep for dep in self.dependencies if dep.task_id == task_id]

    def dependents_of(self, task_id: str) -> list[str]:
        return [dep.task_id for dep in self.dependencies if dep.depends_on == task_id]

    def attempts_for(self, task_id: str) -> list[TaskAttempt]:
        return [attempt for attempt in self.attempts if attempt.task_id == task_id]

    def latest_attempt_for(self, task_id: str) -> TaskAttempt | None:
        attempts = self.attempts_for(task_id)
        return max(attempts, key=lambda item: item.number) if attempts else None

    def replace_task(self, node: TaskNode) -> None:
        self.tasks = tuple(node if item.task_id == node.task_id else item for item in self.tasks)
        self.touch()

    def replace_attempt(self, attempt: TaskAttempt) -> None:
        found = False
        updated: list[TaskAttempt] = []
        for item in self.attempts:
            if item.attempt_id == attempt.attempt_id:
                updated.append(attempt)
                found = True
            else:
                updated.append(item)
        if not found:
            updated.append(attempt)
        self.attempts = tuple(updated)
        self.touch()

    def touch(self, now: float | None = None, *, bump: bool = True) -> None:
        if bump:
            self.revision += 1
        self.updated_at = time.time() if now is None else now

    def to_dict(self) -> dict[str, Any]:
        return {
            "graphId": self.graph_id, "sessionId": self.session_id, "title": self.title,
            "revision": self.revision, "createdAt": self.created_at, "updatedAt": self.updated_at,
            "tasks": [task.to_dict() for task in self.tasks],
            "dependencies": [dep.to_dict() for dep in self.dependencies],
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "resolutions": [item.to_dict() for item in self.resolutions],
            "autoExecute": self.auto_execute,
            "maxConcurrent": self.max_concurrent,
            "baseCommit": self.base_commit,
            "worktreePath": self.worktree_path,
            "worktreeId": self.worktree_id,
            "startDirty": list(self.start_dirty),
        }

    def to_summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for task in self.tasks:
            counts[task.status.value] = counts.get(task.status.value, 0) + 1
        return {
            "graphId": self.graph_id, "sessionId": self.session_id, "title": self.title,
            "revision": self.revision, "createdAt": self.created_at, "updatedAt": self.updated_at,
            "taskCount": len(self.tasks), "dependencyCount": len(self.dependencies),
            "statusCounts": counts,
            "maxConcurrent": self.max_concurrent,
            "baseCommit": self.base_commit,
            "worktreePath": self.worktree_path,
            "worktreeId": self.worktree_id,
            "startDirty": list(self.start_dirty),
            "startDirtyCount": len(self.start_dirty),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskGraph:
        def _entries(key: str) -> list[Any]:
            value = raw.get(key)
            if value is None:
                return []
            if not isinstance(value, list):
                raise ValueError(f"task graph {key} must be a list")
            if any(not isinstance(item, dict) for item in value):
                raise ValueError(f"task graph {key} entries must be objects")
            return value

        tasks = tuple(TaskNode.from_dict(item) for item in _entries("tasks"))
        dependencies = tuple(TaskDependency.from_dict(item) for item in _entries("dependencies"))
        attempts = tuple(TaskAttempt.from_dict(item) for item in _entries("attempts"))
        resolutions = tuple(TaskResolution.from_dict(item) for item in _entries("resolutions"))
        return cls(
            graph_id=str(raw.get("graphId", raw.get("graph_id", ""))),
            session_id=str(raw.get("sessionId", raw.get("session_id", ""))),
            title=str(raw.get("title", "") or ""),
            revision=raw.get("revision", 0),
            created_at=float(raw.get("createdAt", raw.get("created_at", 0.0)) or 0.0),
            updated_at=float(raw.get("updatedAt", raw.get("updated_at", 0.0)) or 0.0),
            tasks=tasks, dependencies=dependencies, attempts=attempts, resolutions=resolutions,
            auto_execute=raw.get("autoExecute", raw.get("auto_execute")),
            max_concurrent=raw.get("maxConcurrent", raw.get("max_concurrent")),
            base_commit=raw.get("baseCommit", raw.get("base_commit")),
            worktree_path=raw.get("worktreePath", raw.get("worktree_path")),
            worktree_id=raw.get("worktreeId", raw.get("worktree_id")),
            start_dirty=tuple(raw.get("startDirty", raw.get("start_dirty")) or ()),
        )


def new_task_node(task_id: str, title: str, **kwargs: Any) -> TaskNode:
    now = time.time()
    return TaskNode(task_id=task_id, title=title, created_at=now, updated_at=now, **kwargs)


def build_graph(
    session_id: str,
    tasks: list[dict[str, Any]],
    *,
    title: str = "",
    graph_id: str | None = None,
    dependencies: list[dict[str, Any]] | None = None,
    auto_execute: bool | None = None,
    max_concurrent: int | None = None,
    base_commit: str | None = None,
    worktree_path: str | None = None,
    worktree_id: str | None = None,
    start_dirty: tuple[str, ...] = (),
) -> TaskGraph:
    """Build a validated graph from the compact tool/RPC specification."""
    from uuid import uuid4

    now = time.time()
    nodes: list[TaskNode] = []
    raw_deps: list[Any] = list(dependencies or [])
    for index, raw in enumerate(tasks):
        if not isinstance(raw, dict):
            raise ValueError(f"tasks[{index}] must be an object")
        task_id = raw.get("id", raw.get("taskId"))
        title_value = raw.get("title") or raw.get("description") or task_id
        depends = raw.get("dependsOn", raw.get("depends_on", raw.get("dependencies")))
        node_kwargs: dict[str, Any] = {
            "description": raw.get("description", raw.get("prompt", "")),
            "priority": raw.get("priority", 0),
            "max_attempts": raw.get("maxAttempts", raw.get("max_attempts", 1)),
            "preset": raw.get("preset"),
            "model": raw.get("model"),
            "tools": raw.get("tools"),
            "mcp_servers": raw.get("mcp_servers", raw.get("mcpServers")),
            "timeout_sec": raw.get("timeoutSec", raw.get("timeout_sec", raw.get("timeout"))),
            "order": raw.get("order", index),
            "retry_backoff_sec": raw.get("retryBackoffSec", raw.get("retry_backoff_sec", 0)),
            "retry_not_before": raw.get("retryNotBefore", raw.get("retry_not_before")),
            "created_at": now,
            "updated_at": now,
        }
        nodes.append(TaskNode(task_id=validate_task_id(task_id, field_name=f"tasks[{index}].id"),
                              title=str(title_value), **node_kwargs))
        if depends:
            if isinstance(depends, str):
                depends = [depends]
            if not isinstance(depends, list):
                raise ValueError(f"tasks[{index}].dependsOn must be a list of task ids")
            for dependency in depends:
                if isinstance(dependency, dict):
                    raw_deps.append({
                        "taskId": task_id,
                        "dependsOn": dependency.get("dependsOn", dependency.get("depends_on", dependency.get("id"))),
                        "condition": dependency.get("condition", "success"),
                    })
                else:
                    raw_deps.append({"taskId": task_id, "dependsOn": dependency})
    deps: list[TaskDependency] = []
    seen_edges: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_deps):
        for dep in dependency_edges(raw, index=index):
            edge = (dep.task_id, dep.depends_on)
            if edge in seen_edges:
                raise ValueError(f"duplicate dependency edge: {dep.task_id} -> {dep.depends_on}")
            seen_edges.add(edge)
            deps.append(dep)
    graph = TaskGraph(
        graph_id=graph_id or f"graph-{uuid4().hex[:16]}",
        session_id=session_id,
        title=title,
        revision=1,
        created_at=now,
        updated_at=now,
        tasks=tuple(nodes),
        dependencies=tuple(deps),
        auto_execute=auto_execute,
        max_concurrent=max_concurrent,
        base_commit=base_commit,
        worktree_path=worktree_path,
        worktree_id=worktree_id,
        start_dirty=start_dirty,
    )
    from one.core.task_graph_validator import validate_graph

    validate_graph(graph)
    return graph


# Silence unused-import lint warnings for optional fields kept for type consistency.
__all__ = [
    "ACTIVE_TASK_STATUSES", "ArtifactRef", "DEPENDENCY_CONDITIONS", "MAX_ARTIFACTS_PER_ATTEMPT", "MAX_ATTEMPT_ID_CHARS", "MAX_DEPENDENCIES",
    "MAX_DESCRIPTION_CHARS", "MAX_ID_CHARS", "MAX_TASKS", "MAX_TEXT_CHARS", "MAX_TITLE_CHARS",
    "TERMINAL_TASK_STATUSES", "TaskAttempt", "TaskDependency", "TaskGraph", "TaskNode",
    "RESOLUTION_DECISIONS", "RESOLUTION_UNBLOCKING",
    "TaskResult", "TaskResolution", "TaskStatus", "RETRY_DISPOSITIONS", "TRANSIENT_RETRY_ERROR_TYPES",
    "attempt_counts_toward_budget", "attempt_counters", "bounded_redacted", "build_graph",
    "classify_retry_disposition", "new_task_node", "validate_task_id",
]
