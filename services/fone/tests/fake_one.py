#!/usr/bin/env python3
"""Fake `one --mode rpc` process for testing.

Reads JSON-lines commands from stdin and replays scenario-specific
session events.  Designed to be a drop-in replacement for the real
`one --mode rpc` subprocess in unit / integration tests.

Usage
-----
  # Default (happy) scenario:
  cat tests/fixtures/rpc/happy_path_cmds.jsonl | python tests/fake_one.py

  # Tool scenario with 50 ms delay between events:
  cat tests/fixtures/rpc/tool_call_cmds.jsonl | python tests/fake_one.py \
      --scenario tool --delay-ms 50

  # Error scenario:
  cat tests/fixtures/rpc/prompt_error_cmds.jsonl | python tests/fake_one.py \
      --scenario error

  # With session resume:
  cat tests/fixtures/rpc/happy_path_cmds.jsonl | python tests/fake_one.py \
      --scenario happy --session /tmp/sessions/my-session.jsonl

`--version`/`-V` is handled before any RPC protocol handling: the fake reports the
version of the `one-agent` package installed in the environment (or
`FAKE_ONE_VERSION` when set). The worker version gate (`fone/version_gate.py`,
ADR-M03) probes `<spawned executable> --version`, so the fake must answer it or
every worker under `FONE_ONE_VERSION` would refuse to start.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rpc"


def fake_one_version() -> str:
    """Version the fake reports for `--version`.

    Priority: `FAKE_ONE_VERSION` (explicit test override), then the `one-agent`
    version actually installed in this environment (the same value the image
    build asserts against the Dockerfile pin), then `0.0.0` — a clearly bogus
    version that makes the version gate fail loudly instead of pretending.
    """
    override = os.environ.get("FAKE_ONE_VERSION", "").strip()
    if override:
        return override
    try:
        from importlib.metadata import version

        return version("one-agent")
    except Exception:
        return "0.0.0"

SCENARIOS = {
    "happy": "happy.jsonl",
    "tool": "tool.jsonl",
    "error": "error.jsonl",
}

#: Komendy, które ten fake realnie obsługuje (dispatch poniżej) — katalog FONE
#: (T005) plus `get_protocol_info` (T043). `get_messages` jest tu dlatego, że
#: fake też go obsługuje; `--protocol-capabilities` pozwala zgłosić inną listę,
#: żeby testować niedopasowanie declarations-vs-realność.
FAKE_ADVERTISED_COMMANDS = (
    "prompt",
    "wait_for_idle",
    "get_last_assistant_text",
    "get_state",
    "get_messages",
    "get_pending_questions",
    "steer",
    "follow_up",
    "abort",
    "get_protocol_info",
    # Opcjonalne komendy grafowe (T021/T022) — fake odpowiada na nie, gdy są
    # zadeklarowane w capabilities; testy starszego ONE podają własną listę.
    "get_task_graph",
    "get_task_graph_page",
    "cancel_task",
    "resume_task",
    "run_tree_page",
    "run_history_page",
    # Opcjonalne komendy polityki/mediacji/approval (sekcja 19, T036-T037).
    "get_subagent_policy",
    "set_subagent_policy",
    "get_pending_parent_inputs",
    "answer_parent_input",
    "get_pending_approvals",
    "approval_resolve",
)

RESULT_TEXTS = {
    "happy": "ok",
    "tool": "Plik zawiera: hello",
    "error": "",
}


def load_scenario_lines(scenario: str) -> list[str]:
    """Load event lines for the given scenario."""
    path = _FIXTURES_DIR / SCENARIOS[scenario]
    if not path.exists():
        print(f"Error: fixture not found: {path}", file=sys.stderr)
        sys.exit(1)
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def replace_request_id(line: str, request_id: str) -> str:
    """Replace all {{request_id}} placeholders in a line."""
    return line.replace("{{request_id}}", request_id)


def emit(line: str) -> None:
    """Write a JSON line to stdout and flush immediately."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main() -> None:
    # `--version` before argparse: the version gate probes the spawned
    # executable with exactly this flag, alongside `--mode rpc`.
    if any(arg in ("--version", "-V") for arg in sys.argv[1:]):
        sys.stdout.write(f"one-agent {fake_one_version()}\n")
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="Fake `one --mode rpc` process for testing."
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS.keys()),
        default="happy",
        help="Which event scenario to replay (default: happy).",
    )
    parser.add_argument(
        "--delay-ms",
        type=int,
        default=0,
        help="Milliseconds to sleep between emitted events (default: 0).",
    )
    parser.add_argument(
        "--hang",
        action="store_true",
        default=False,
        help="After prompt acceptance, emit agent_start and IGNORE wait_for_idle.",
    )
    parser.add_argument(
        "--hang-until",
        type=str,
        default=None,
        help="If the file at PATH exists when wait_for_idle arrives, release the hang (respond normally).",
    )
    parser.add_argument(
        "--fail-command",
        default=None,
        help="Odpowiadaj success=false na ten typ komendy (test).",
    )
    parser.add_argument(
        "--crash-flag",
        type=str,
        default=None,
        help="If the file at PATH does NOT exist on prompt: create it and os._exit(3). "
             "If it already exists: normal happy path.",
    )
    parser.add_argument(
        "--exit-now",
        action="store_true",
        default=False,
        help="Exit immediately with code 2 at startup, no responses.",
    )
    parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="Path to the session JSONL file for persistence and resume.",
    )
    parser.add_argument(
        "--pending-question",
        type=str,
        default=None,
        help="Return this question from get_pending_questions.",
    )
    parser.add_argument(
        "--record-attachments",
        type=str,
        default=None,
        help="Zapisz listę attachments z ostatniego promptu jako JSON do PATH.",
    )
    parser.add_argument(
        "--protocol-version",
        type=int,
        default=1,
        help="Zgłoś tę wersję protokołu w get_protocol_info (testy niedopasowania).",
    )
    parser.add_argument(
        "--protocol-max-version",
        type=int,
        default=None,
        help="maxProtocolVersion w get_protocol_info (domyślnie = --protocol-version).",
    )
    parser.add_argument(
        "--protocol-capabilities",
        type=str,
        default=None,
        help="Lista capabilities get_protocol_info po przecinku (testy brakujących komend).",
    )
    parser.add_argument(
        "--no-protocol-info",
        action="store_true",
        default=False,
        help="Udostępnij build ONE sprzed T043: get_protocol_info to nieznana komenda.",
    )
    args = parser.parse_args()
    fail_command = args.fail_command

    #: Komendy, które ten fake rozpoznaje — katalog FONE (T005) plus handshake.
    #: `--protocol-capabilities` nadpisuje listę bez zmiany realnego dispatchu.
    advertised_capabilities = FAKE_ADVERTISED_COMMANDS
    if args.protocol_capabilities is not None:
        advertised_capabilities = tuple(
            item.strip() for item in args.protocol_capabilities.split(",") if item.strip()
        )

    # --exit-now: natychmiastowy exit bez odpowiedzi
    if args.exit_now:
        os._exit(2)

    # Resolve session path
    session_path = args.session
    if session_path is None:
        home_dir = os.environ.get("ONE_CODING_AGENT_DIR")
        if home_dir:
            session_path = str(Path(home_dir) / "sessions" / "fake-session.jsonl")
        else:
            session_path = str(
                Path(tempfile.gettempdir())
                / "fake-one-sessions"
                / f"session-{os.getpid()}.jsonl"
            )

    resolved_path = Path(session_path)
    session_id = uuid.uuid5(uuid.NAMESPACE_URL, str(resolved_path)).hex

    # Load existing messages from session file (JSONL)
    messages: list[dict] = []
    if resolved_path.exists():
        try:
            for line in resolved_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    pass  # skip malformed lines
        except OSError:
            pass

    def persist(msg: dict) -> None:
        """Append a message to the session JSONL file and in-memory list.

        Uwaga o formacie: fake dopisuje uproszczony wiersz
        ``{"role": …, "message": …}`` — bez nagłówka sesji i bez pól ONE
        (`id`/`type`/`timestamp`/`parentId`). To celowy minimalizm testowy, ale
        dokładnie ten kształt wytwarza pliki, które loader ONE kiedyś odrzucał
        (`KeyError: 'id'`, github.com/noxgle/one/issues/58); loader ≥ 0.1.179 je
        naprawia przy odczycie. Nie rozszerzaj tego formatu bez jednoczesnej
        aktualizacji dosłownych asercji w `tests/test_eviction_resume.py`.
        """
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        with open(resolved_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            f.flush()
        messages.append(msg)

    scenario = args.scenario
    event_lines = load_scenario_lines(scenario)
    delay_ms = args.delay_ms
    hang_mode = args.hang
    hang_release_path = args.hang_until
    crash_flag_path = args.crash_flag
    pending_wait_for_idle: str | None = None
    last_prompt_id: str | None = None
    aborted_flow = False
    abort_pending = False
    queue_steering: list[str] = []
    queue_follow_up: list[str] = []

    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue

        try:
            cmd = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            emit(
                json.dumps(
                    {
                        "id": None,
                        "type": "response",
                        "command": "parse",
                        "success": False,
                        "error": f"Failed to parse command: {exc}",
                    },
                    ensure_ascii=False,
                )
            )
            continue

        cmd_id = cmd.get("id", "")
        cmd_type = cmd.get("type", "")

        if fail_command is not None and cmd_type == fail_command:
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": cmd_type,
                        "success": False,
                        "error": f"{cmd_type} failed by test flag",
                    },
                    ensure_ascii=False,
                )
            )
            continue

        if cmd_type == "prompt":
            last_prompt_id = cmd_id
            if args.record_attachments is not None:
                record_path = Path(args.record_attachments)
                record_path.parent.mkdir(parents=True, exist_ok=True)
                record_path.write_text(
                    json.dumps(cmd.get("attachments"), ensure_ascii=False),
                    encoding="utf-8",
                )
            # --crash-flag: jeśli PATH nie istnieje → utwórz plik + exit(3)
            if crash_flag_path is not None:
                flag_file = Path(crash_flag_path)
                if not flag_file.exists():
                    flag_file.parent.mkdir(parents=True, exist_ok=True)
                    flag_file.write_text("crash", encoding="utf-8")
                    # Emituj akceptację PRZED exit
                    emit(
                        json.dumps(
                            {
                                "id": cmd_id,
                                "type": "response",
                                "command": "prompt",
                                "success": True,
                            },
                            ensure_ascii=False,
                        )
                    )
                    # Zapisz user message przed crashem
                    persist({"role": "user", "message": cmd.get("message", "")})
                    os._exit(3)
                # Jeśli istnieje → normalny happy path

            # Emit acceptance immediately
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "prompt",
                        "success": True,
                    },
                    ensure_ascii=False,
                )
            )
            # Persist user message
            persist({"role": "user", "message": cmd.get("message", "")})
            # Replay scenario events with request_id substitution
            for event_line in event_lines:
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)
                substituted = replace_request_id(event_line, cmd_id)
                emit(substituted)
            # Persist assistant message
            persist({"role": "assistant", "message": RESULT_TEXTS.get(scenario, "")})
            # Abort dotarł przed przetworzeniem promptu (typowe przy `--hang`:
            # klient anuluje tuż po 202) — zakończ turę jako przerwaną.
            if abort_pending:
                emit(
                    json.dumps(
                        {
                            "type": "turn_end",
                            "ok": False,
                            "attempt": 1,
                            "aborted": True,
                            "reason": "aborted",
                            "message": None,
                            "requestId": cmd_id,
                        },
                        ensure_ascii=False,
                    )
                )
                abort_pending = False
                aborted_flow = True

        elif cmd_type == "wait_for_idle":
            # --hang: IGNORUJ wait_for_idle (nie wysyłamy odpowiedzi)
            if hang_mode and not aborted_flow:
                if hang_release_path is not None and Path(hang_release_path).exists():
                    pass  # Zwolnij hang → kontynuuj poniżej z emit()
                else:
                    pending_wait_for_idle = cmd_id
                    continue
            # Success: work already completed (or already errored).
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "wait_for_idle",
                        "success": True,
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "get_last_assistant_text":
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "get_last_assistant_text",
                        "success": True,
                        "data": {"text": RESULT_TEXTS.get(scenario, "")},
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "get_state":
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "get_state",
                        "success": True,
                        "data": {
                            "sessionId": session_id,
                            "sessionFile": str(resolved_path),
                            "messageCount": len(messages),
                        },
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "abort":
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "abort",
                        "success": True,
                    },
                    ensure_ascii=False,
                )
            )
            # Abort w trakcie zawieszonej tury działa także wtedy, gdy
            # bariera `wait_for_idle` jeszcze nie dotarła (wyścig po 202).
            # Gdy prompt nie został jeszcze odebrany — zapamiętaj anulowanie
            # i zakończ turę jako przerwaną zaraz po jego przetworzeniu.
            if hang_mode and not aborted_flow:
                if last_prompt_id is not None:
                    emit(
                        json.dumps(
                            {
                                "type": "turn_end",
                                "ok": False,
                                "attempt": 1,
                                "aborted": True,
                                "reason": "aborted",
                                "message": None,
                                "requestId": last_prompt_id,
                            },
                            ensure_ascii=False,
                        )
                    )
                    aborted_flow = True
                else:
                    abort_pending = True
            if pending_wait_for_idle is not None:
                emit(
                    json.dumps(
                        {
                            "id": pending_wait_for_idle,
                            "type": "response",
                            "command": "wait_for_idle",
                            "success": True,
                        },
                        ensure_ascii=False,
                    )
                )
                pending_wait_for_idle = None
                aborted_flow = True

        elif cmd_type == "steer":
            queue_steering.append(cmd.get("message", ""))
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "steer",
                        "success": True,
                    },
                    ensure_ascii=False,
                )
            )
            emit(
                json.dumps(
                    {
                        "type": "queue_update",
                        "steering": list(queue_steering),
                        "followUp": list(queue_follow_up),
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "follow_up":
            queue_follow_up.append(cmd.get("message", ""))
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "follow_up",
                        "success": True,
                    },
                    ensure_ascii=False,
                )
            )
            emit(
                json.dumps(
                    {
                        "type": "queue_update",
                        "steering": list(queue_steering),
                        "followUp": list(queue_follow_up),
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "get_messages":
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "get_messages",
                        "success": True,
                        "data": {"messages": list(messages)},
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "get_pending_questions":
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "get_pending_questions",
                        "success": True,
                        "data": {"questions": ([{"questionId": "q1", "question": args.pending_question}]
                                               if args.pending_question is not None else [])},
                    },
                    ensure_ascii=False,
                )
            )

        elif cmd_type == "get_task_graph" and "get_task_graph" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "get_task_graph", "success": True,
                "data": {"available": True, "graphId": cmd.get("graphId") or "graph-1",
                         "session_id": session_id, "title": "fake", "revision": 1,
                         "taskCount": 1, "dependencyCount": 0, "statusCounts": {"pending": 1}},
            }, ensure_ascii=False))

        elif cmd_type == "get_task_graph_page" and "get_task_graph_page" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "get_task_graph_page", "success": True,
                "data": {"available": True, "graphId": cmd.get("graphId") or "graph-1",
                         "session_id": session_id, "title": "fake",
                         "taskCount": 1, "dependencyCount": 0,
                         "statusCounts": {"pending": 1},
                         "offset": cmd.get("offset", 0), "limit": cmd.get("limit", 20),
                         "revision": cmd.get("revision", 1),
                         "states": {"t1": {"taskId": "t1", "derived": "ready"}},
                         "totalTasks": 1, "nextOffset": None, "stale": False,
                         "tasks": [{"taskId": "t1", "title": "Task 1", "status": "pending",
                                    "derived": "ready", "derivedReason": None, "attempts": []}],
                         "dependencies": []},
            }, ensure_ascii=False))

        elif cmd_type == "cancel_task" and "cancel_task" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "cancel_task", "success": True,
                "data": {"accepted": True, "graphId": cmd.get("graphId"),
                         "taskId": cmd.get("taskId")},
            }, ensure_ascii=False))

        elif cmd_type == "resume_task" and "resume_task" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "resume_task", "success": True,
                "data": {"accepted": True, "idempotent": False,
                         "graphId": cmd.get("graphId"), "taskId": cmd.get("taskId"),
                         "resumeId": cmd.get("resumeId"), "status": "pending",
                         "willDispatch": True},
            }, ensure_ascii=False))

        elif cmd_type == "get_subagent_policy" and "get_subagent_policy" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "get_subagent_policy",
                             "success": True, "data": {
                                 "enabled": True, "effectiveEnabled": True,
                                 "processCapabilityEnabled": True, "settingsEnabled": True,
                                 "runEnabled": True, "hardDisabled": False,
                                 "pausedReason": None, "dispatchPaused": None,
                                 "source": "enabled"}}, ensure_ascii=False))
        elif cmd_type == "set_subagent_policy" and "set_subagent_policy" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "set_subagent_policy",
                             "success": True, "data": {
                                 "enabled": bool(cmd.get("enabled")),
                                 "effectiveEnabled": bool(cmd.get("enabled")),
                                 "processCapabilityEnabled": True, "settingsEnabled": True,
                                 "runEnabled": True, "hardDisabled": False,
                                 "pausedReason": None if cmd.get("enabled") else "subagents_disabled",
                                 "dispatchPaused": None if cmd.get("enabled") else "subagents_disabled",
                                 "source": "enabled" if cmd.get("enabled") else "settings"}},
                            ensure_ascii=False))
        elif cmd_type == "get_pending_parent_inputs" and "get_pending_parent_inputs" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "get_pending_parent_inputs",
                             "success": True, "data": {"requests": [
                                 {"requestId": "req-1", "taskId": "t1", "attemptId": "a1",
                                  "graphId": "g1", "question": "Which?",
                                  "status": "pending", "blocking": True}
                             ]}}, ensure_ascii=False))
        elif cmd_type == "answer_parent_input" and "answer_parent_input" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "answer_parent_input",
                             "success": True, "data": {
                                 "accepted": True, "idempotent": False,
                                 "requestId": cmd.get("requestId"),
                                 "status": "cancelled" if cmd.get("cancelled") else "resolved",
                                 "resolution": "cancelled" if cmd.get("cancelled") else cmd.get("resolution", "answered"),
                                 "answeredBy": "human"}}, ensure_ascii=False))
        elif cmd_type == "get_pending_approvals" and "get_pending_approvals" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "get_pending_approvals",
                             "success": True, "data": {"approvals": []}}, ensure_ascii=False))
        elif cmd_type == "approval_resolve" and "approval_resolve" in advertised_capabilities:
            emit(json.dumps({"id": cmd_id, "type": "response", "command": "approval_resolve",
                             "success": True, "data": {"accepted": True}}, ensure_ascii=False))

        elif cmd_type == "run_history_page" and "run_history_page" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "run_history_page", "success": True,
                "data": {"available": True, "runId": cmd.get("runId"), "historical": True,
                         "offset": cmd.get("offset", 0), "limit": cmd.get("limit", 100),
                         "totalNodes": 1, "nextOffset": None,
                         "nodes": [{"nodeId": "n1", "parentNodeId": None,
                                    "sessionId": session_id, "depth": 0,
                                    "state": "completed", "reason": None}]},
            }, ensure_ascii=False))

        elif cmd_type == "run_tree_page" and "run_tree_page" in advertised_capabilities:
            emit(json.dumps({
                "id": cmd_id, "type": "response", "command": "run_tree_page", "success": True,
                "data": {"available": True, "runId": "fake-run", "offset": cmd.get("offset", 0),
                         "limit": cmd.get("limit", 100), "totalNodes": 1, "nextOffset": None,
                         "nodes": [{"nodeId": "root", "parentNodeId": None,
                                    "sessionId": session_id, "depth": 0,
                                    "state": "running", "reason": None}]},
            }, ensure_ascii=False))

        elif cmd_type == "get_protocol_info" and not args.no_protocol_info:
            # Handshake protokołu (T043). `--no-protocol-info` symuluje build
            # ONE sprzed T043: odpowiedź idzie do gałęzi „nieznana komenda”.
            max_version = (
                args.protocol_max_version
                if args.protocol_max_version is not None
                else args.protocol_version
            )
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": "get_protocol_info",
                        "success": True,
                        "data": {
                            "protocolVersion": args.protocol_version,
                            "minProtocolVersion": args.protocol_version,
                            "maxProtocolVersion": max_version,
                            "oneVersion": fake_one_version(),
                            "capabilities": sorted(advertised_capabilities),
                        },
                    },
                    ensure_ascii=False,
                )
            )

        else:
            emit(
                json.dumps(
                    {
                        "id": cmd_id,
                        "type": "response",
                        "command": cmd_type or "unknown",
                        "success": False,
                        "error": f"Unknown command: {cmd_type}",
                    },
                    ensure_ascii=False,
                )
            )

    # EOF on stdin → exit 0
    sys.exit(0)


if __name__ == "__main__":
    main()
