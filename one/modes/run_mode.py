# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from one.core.persistence import append_private_text, ensure_private_dir
from one.core.sdk import run_tree_page


def _ask_user_queue(session: Any) -> asyncio.Queue:
    """Queue of ask_user events emitted by the session."""
    queue: asyncio.Queue = asyncio.Queue()

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            queue.put_nowait(event)

    session.subscribe(on_event)
    return queue


async def _poll_answer_file(path: Path, written: str) -> str:
    """Poll until the file content differs from what the runner wrote."""
    while True:
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            content = ""
        if content and content != written:
            return content
        await asyncio.sleep(0.5)


@dataclass(frozen=True, slots=True)
class HeadlessAnswerFile:
    """The ``--answer-file`` write channel.

    Questions are written as a JSON object with ``kind: "question"`` so an
    automation client can tell them apart from the final ``--json`` result.
    The answer may be plain text (legacy single question) or a JSON object
    with ``answers`` and ``additional_text``.
    """

    path: Path

    def write_question(self, payload: dict[str, Any]) -> None:
        """Write one question request: legacy open text or a v2 form.

        The document is separate from ``one run --json`` (the final task
        result); ``kind`` keeps the two apart for a polling client.
        """
        document = {"kind": "question", **payload}
        self.path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def read_answer(self) -> Any:
        """Return parsed JSON when the file holds JSON, else raw text."""
        raw = self.path.read_text(encoding="utf-8").strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw


def _apply_structured_answer(session: Any, question_id: str, payload: Any) -> None:
    """Answer a question with either a legacy string or a structured form.

    A structured payload is passed through as a mapping so the session can
    validate it against the pending form; serializing it to text would skip
    that validation and hand the model an untyped string.
    """
    if isinstance(payload, dict):
        session.answer_question(question_id, payload)
    else:
        session.answer_question(question_id, str(payload))


def _question_document(event: dict[str, Any]) -> dict[str, Any]:
    """Project an ``ask_user`` event into the answer-file question document."""
    questions = [
        {
            "id": str(item.get("id") or ""),
            "question": str(item.get("question") or ""),
            "options": [
                {"id": str(option.get("id") or ""), "label": str(option.get("label") or "")}
                for option in (item.get("options") or [])
                if isinstance(option, dict)
            ],
            "recommended_option": str(item.get("recommended_option") or ""),
            "recommendation_reason": str(item.get("recommendation_reason") or ""),
        }
        for item in (event.get("questions") or [])
        if isinstance(item, dict)
    ]
    return {
        "id": str(event.get("id") or ""),
        "schemaVersion": int(event.get("schemaVersion") or 1),
        "question": str(event.get("question") or ""),
        "legacy": bool(event.get("legacy", not questions)),
        "questions": questions,
        "additional_text_allowed": bool(questions),
    }


def _release_payload(event: dict[str, Any], reason: str) -> dict[str, Any] | str:
    """A deterministic fallback answer when no human channel can reply.

    Forms are released with their recommendations (marked ``cancelled``) so
    the tool result still validates; an open question keeps the legacy text.
    """
    questions = [item for item in (event.get("questions") or []) if isinstance(item, dict)]
    if not questions:
        return (
            "No answer channel configured (use --answer-file); proceed with best judgment "
            f"({reason})."
        )
    return {
        "cancelled": True,
        "reason": reason,
        "answers": [
            {
                "questionId": str(item.get("id") or ""),
                "selected_option": str(item.get("recommended_option") or ""),
            }
            for item in questions
        ],
        "additional_text": "",
    }


async def _answer_loop(session: Any, answer_file: str) -> None:
    """Headless answer channel: question -> file, answer <- file (polled)."""
    path = Path(answer_file)
    channel = HeadlessAnswerFile(path)
    queue = _ask_user_queue(session)
    while True:
        event = await queue.get()
        qid = str(event.get("id") or "")
        try:
            channel.write_question(_question_document(event))
            await _poll_answer_file(path, path.read_text(encoding="utf-8").strip())
            _apply_structured_answer(session, qid, channel.read_answer())
        except ValueError as exc:
            # The answer was readable but invalid (unknown option, missing
            # question, ...). Rewrite the question with the error so the client
            # can correct it instead of silently accepting the recommendation.
            document = _question_document(event)
            document["error"] = str(exc)
            try:
                channel.write_question(document)
            except OSError:
                pass
            try:
                await _poll_answer_file(path, path.read_text(encoding="utf-8").strip())
                _apply_structured_answer(session, qid, channel.read_answer())
            except Exception as retry_exc:
                try:
                    session.answer_question(qid, _release_payload(event, f"answer channel error: {retry_exc}"))
                except Exception:
                    pass
        except Exception as exc:
            # I/O failure: the channel cannot deliver an answer at all, so
            # release the question with the recommendations and say why.
            try:
                session.answer_question(qid, _release_payload(event, f"answer channel error: {exc}"))
            except Exception:
                pass


async def _canned_answer_loop(session: Any) -> None:
    """No answer channel configured: answer deterministically so the agent
    proceeds with best judgment instead of hanging."""
    queue = _ask_user_queue(session)
    while True:
        event = await queue.get()
        try:
            session.answer_question(
                str(event.get("id") or ""),
                _release_payload(event, "no answer channel configured"),
            )
        except Exception:
            pass


async def _steer_loop(session: Any, steer_file: str) -> None:
    """Headless steering channel: poll the file; any non-empty content is
    injected as a steering message, then the file is cleared so the next
    message can be detected."""
    path = Path(steer_file)
    while True:
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            content = ""
        if content:
            try:
                await session.steer(content)
            except Exception:
                pass
            try:
                path.write_text("", encoding="utf-8")
            except OSError:
                pass
        await asyncio.sleep(0.5)


async def run_run_mode(runtime_host: Any, options: dict[str, Any]) -> int:
    """Headless task mode: run the task to `finish`, print the result contract.

    Exit codes: 0 = finished with goal_success; 1 = finished with failure or
    not finished (step limit / error / abort); 2 = usage error.
    """
    session = runtime_host.session
    task = str(options.get("task") or "").strip()
    resume = bool(options.get("resume"))
    answer_file = str(options.get("answer_file") or "").strip() or None
    steer_file = str(options.get("steer_file") or "").strip() or None
    images = options.get("images")

    if resume and not task:
        task = session.get_last_user_text() or ""
        if not task:
            print("No previous user message to resume.")
            return 1
    if not task:
        print("Usage: one run <task>")
        return 2

    # Headless approvals are independent of questions.  When the effective gate
    # is armed (by settings or flags), stdin is the approval channel; EOF
    # rejects (fail closed).  A transport-less armed gate is refused up front.
    if bool(getattr(session, "tool_approval_enabled", False)) and session.approval_callback is None:
        print(
            "Tool approval is enabled but no approval channel is available. "
            "Bind one, or disable tools.approval for this run.",
            file=sys.stderr,
        )
        return 2

    steer_task = asyncio.create_task(_steer_loop(session, steer_file)) if steer_file else None
    answer_task = asyncio.create_task(_answer_loop(session, answer_file) if answer_file else _canned_answer_loop(session))
    try:
        await session.prompt(task, images=images)
    finally:
        if steer_task is not None:
            steer_task.cancel()
            try:
                await steer_task
            except asyncio.CancelledError:
                pass
        answer_task.cancel()
        try:
            await answer_task
        except asyncio.CancelledError:
            pass

    result = session.get_last_finish_result()
    summary = result["summary"] or session.get_last_assistant_text() or "(no output)"

    if options.get("json"):
        print(
            json.dumps(
                {
                    "summary": summary,
                    "goalSuccess": result["goalSuccess"],
                    "finished": result["finished"],
                    "finish": result,
                    "run": run_tree_page(session, limit=1),
                },
                ensure_ascii=False,
            )
        )
    else:
        print(summary)
        run = run_tree_page(session, limit=1)
        if run.get("available"):
            root = run["nodes"][0]
            print(f"[run] {run['runId']} status={root['state']} reason={root['reason']} "
                  f"limits={json.dumps(run['limits'])} usage={json.dumps(root['subtreeUsage'])}")

    # Write end-of-task report to reports.jsonl in the agent dir.
    report_path = None
    agent_dir = str(options.get("agentDir") or "").strip()
    if agent_dir:
        try:
            report_dir = Path(agent_dir)
            ensure_private_dir(report_dir)
            report_path = report_dir / "reports.jsonl"
            entry = {
                "timestamp": datetime.now(UTC).isoformat(),
                "task": task,
                "summary": summary,
                "goalSuccess": result["goalSuccess"],
                "finished": result["finished"],
                "finish": result,
                "run": run_tree_page(session, limit=1),
                "exitCode": 0 if result["finished"] and result["goalSuccess"] else 1,
                "sessionId": getattr(session, "session_id", None),
                "sessionFile": getattr(session, "session_file", None),
                "stats": session.get_session_stats() if hasattr(session, "get_session_stats") else None,
            }
            append_private_text(report_path, json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            report_path = None
    if report_path is not None and not options.get("json"):
        print(f"[report] {report_path}")

    if result["finished"]:
        return 0 if result["goalSuccess"] else 1
    return 1
