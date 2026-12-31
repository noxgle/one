# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import atexit
import json
import os
import select
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from one.config import get_agent_dir
from one.core.oauth import OAuthError, oauth_login_hint
from one.core.provider_login import entry_id as fetched_entry_id
from one.core.provider_login import run_oauth_login, validate_and_fetch
from one.core.settings_manager import parse_config_value_text
from one.core.types import ModelInfo
from one.tools.common import sanitize_display_text

try:
    import readline  # type: ignore
except Exception:  # pragma: no cover
    readline = None


def _read_input_line(prompt: str, on_ctrl_a: Callable[[], None]) -> str:
    """Read one input line; Ctrl+A fires on_ctrl_a instantly (no Enter).

    Three paths, tried in order:

    1. GNU readline callback interface — full readline editing and an instant
       Ctrl+A hook. Only exists on builds compiled with HAVE_RL_CALLBACK
       (typical distro Python).
    2. A minimal raw-mode (termios) line editor — used on builds that lack the
       callback API (e.g. conda-forge Python), where readline cannot give us
       per-keystroke control. Still gives instant Ctrl+A, backspace, arrows,
       Home/End, Ctrl+U/K/L and history.
    3. Non-tty stdin (pipes, tests): plain input(); the caller then receives a
       raw "\\x01" line and handles the toggle itself.
    """
    if readline is not None and sys.stdin.isatty() and hasattr(readline, "callback_handler_install"):
        result: dict[str, str] = {}

        def _handler(line: str) -> None:
            result["line"] = line

        try:
            readline.callback_handler_install(prompt, _handler)
            while "line" not in result:
                r, _, _ = select.select([sys.stdin], [], [], 0.2)
                if not r:
                    continue
                readline.callback_read_char()
                buf = readline.get_line_buffer()
                if "\x01" in buf:
                    readline.replace_line(buf.replace("\x01", ""))
                    on_ctrl_a()
                    readline.redisplay()
        finally:
            try:
                readline.callback_handler_remove()
            except Exception:
                pass
        return result.get("line", "")
    if sys.stdin.isatty():
        try:
            return _raw_readline(prompt, on_ctrl_a)
        except Exception:
            # Raw mode failed to set up (non-posix, weird tty) — fall back to
            # the readline-backed input().
            return input(prompt)
    return input(prompt)


def _raw_readline(prompt: str, on_ctrl_a: Callable[[], None]) -> str:
    """Minimal line editor for terminals without the readline callback API.

    Reads one char at a time in raw mode so Ctrl+A (\\x01) fires on_ctrl_a the
    moment the key is pressed. Implements a useful editing subset: printable
    (UTF-8) chars, Backspace, Delete, left/right arrows, Home/End, Ctrl+U
    (clear), Ctrl+K (kill to end), Ctrl+W (kill word), Ctrl+L (clear screen)
    and up/down arrow history. History is seeded from and persisted through the
    readline module (the same interactive.history file).
    """
    fd = sys.stdin.fileno()
    old_attr = None
    try:
        import termios
        import tty

        old_attr = termios.tcgetattr(fd)
        # TCSANOW (not the default TCSAFLUSH) so input typed ahead of the
        # prompt is preserved instead of being discarded.
        tty.setraw(fd, termios.TCSANOW)
    except Exception:
        raise

    prefix, _, prompt_body = prompt.rpartition("\n")

    history: list[str] = []
    if readline is not None:
        try:
            history = [readline.get_history_item(i) for i in range(1, readline.get_current_history_length() + 1)]
        except Exception:
            history = []

    buf: list[str] = []
    cursor = 0
    hist_pos = len(history)  # len(history) == editing live input
    hist_draft = ""

    def emit(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def redraw() -> None:
        emit("\r" + prompt_body + "".join(buf))
        emit("\x1b[K")  # clear to end of line
        pos = len(prompt_body) + len("".join(buf[:cursor]))
        emit(f"\r\x1b[{pos + 1}G")  # absolute column (1-based)

    def commit_history(line: str) -> None:
        if readline is not None and line.strip():
            try:
                readline.add_history(line)
            except Exception:
                pass

    try:
        emit(prefix + prompt_body)
        while True:
            b0 = os.read(fd, 1)
            if not b0:
                break  # EOF on the fd itself
            code = b0[0]
            if code == 0x01:  # Ctrl+A — toggle cooperation instantly
                on_ctrl_a()
                redraw()
                continue
            if code == 0x03:  # Ctrl+C
                raise KeyboardInterrupt
            if code == 0x04:  # Ctrl+D
                if not buf:
                    raise EOFError
                if cursor < len(buf):
                    del buf[cursor]
                    redraw()
                continue
            if code in (0x0D, 0x0A):  # Enter
                break
            if code in (0x7F, 0x08):  # Backspace
                if cursor > 0:
                    del buf[cursor - 1]
                    cursor -= 1
                    redraw()
                continue
            if code == 0x15:  # Ctrl+U — clear the whole line
                buf = []
                cursor = 0
                redraw()
                continue
            if code == 0x0B:  # Ctrl+K — kill to end of line
                del buf[cursor:]
                redraw()
                continue
            if code == 0x0C:  # Ctrl+L — clear screen
                emit("\x1b[2J\x1b[H")
                redraw()
                continue
            if code == 0x02:  # Ctrl+B — cursor left
                cursor = max(0, cursor - 1)
                redraw()
                continue
            if code == 0x06:  # Ctrl+F — cursor right
                cursor = min(len(buf), cursor + 1)
                redraw()
                continue
            if code == 0x05:  # Ctrl+E — end of line
                cursor = len(buf)
                redraw()
                continue
            if code == 0x17:  # Ctrl+W — kill word before cursor
                start = cursor
                while start > 0 and buf[start - 1] == " ":
                    start -= 1
                while start > 0 and buf[start - 1] != " ":
                    start -= 1
                del buf[start:cursor]
                cursor = start
                redraw()
                continue
            if code == 0x1B:  # Escape sequences: arrows / Home / End / Delete
                r, _, _ = select.select([fd], [], [], 0.05)
                if not r:
                    continue  # bare Esc
                nxt = os.read(fd, 1)
                if nxt == b"[":
                    r, _, _ = select.select([fd], [], [], 0.05)
                    if not r:
                        continue
                    third = os.read(fd, 1)
                    if third == b"A":  # Up — previous history entry
                        if hist_pos > 0:
                            if hist_pos == len(history):
                                hist_draft = "".join(buf)
                            hist_pos -= 1
                            buf = list(history[hist_pos])
                            cursor = len(buf)
                            redraw()
                    elif third == b"B":  # Down — next history entry
                        if hist_pos < len(history):
                            hist_pos += 1
                            if hist_pos == len(history):
                                buf = list(hist_draft)
                            else:
                                buf = list(history[hist_pos])
                            cursor = len(buf)
                            redraw()
                    elif third == b"C":  # Right
                        cursor = min(len(buf), cursor + 1)
                        redraw()
                    elif third == b"D":  # Left
                        cursor = max(0, cursor - 1)
                        redraw()
                    elif third == b"H":  # Home
                        cursor = 0
                        redraw()
                    elif third == b"F":  # End
                        cursor = len(buf)
                        redraw()
                    elif third == b"3":  # Delete key (ESC [ 3 ~)
                        r, _, _ = select.select([fd], [], [], 0.05)
                        if r:
                            os.read(fd, 1)  # consume "~"
                        if cursor < len(buf):
                            del buf[cursor]
                            redraw()
                continue
            if code >= 0x20:  # Printable (possibly part of a UTF-8 char)
                if code >= 0x80:
                    n = 2 if code & 0xE0 == 0xC0 else 3 if code & 0xF0 == 0xE0 else 4
                    raw = b0
                    for _ in range(n - 1):
                        r, _, _ = select.select([fd], [], [], 0.05)
                        if not r:
                            break
                        raw += os.read(fd, 1)
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                else:
                    text = chr(code)
                buf.insert(cursor, text)
                cursor += 1
                redraw()
    finally:
        try:
            import termios

            if old_attr is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attr)
        except Exception:
            pass
        sys.stdout.write("\n")
        sys.stdout.flush()

    line = "".join(buf)
    commit_history(line)
    return line


def _format_question_options(question: dict[str, Any]) -> list[str]:
    """Render the numbered options plus the custom row for one question."""
    options = [option for option in question.get("options") or [] if isinstance(option, dict)]
    recommended = str(question.get("recommended_option") or "")
    lines = []
    for index, option in enumerate(options, 1):
        marker = " (recommended)" if str(option.get("id", "")) == recommended else ""
        label = sanitize_display_text(str(option.get("label", "")))
        lines.append(f"  {index}. {label}{marker}")
    lines.append("  c. Custom answer")
    return lines


def _choose_question_answer(
    question: dict[str, Any], ask: Callable[[str], str]
) -> dict[str, Any]:
    """Collect one answer using numbers, ``c`` for custom, or the default.

    ``ask`` is injected so the prompt/answer flow is unit-testable without a
    terminal. An invalid choice or an empty custom text falls back to the
    recommendation; the form is never submitted partially.
    """
    options = [option for option in question.get("options") or [] if isinstance(option, dict)]
    recommended = str(question.get("recommended_option") or "")
    choice = ask(f"  Choose 1-{len(options)} or c (empty = recommendation): ").strip().lower()
    answer_text = ""
    if choice == "":
        selected = recommended
    elif choice in {"c", "custom"}:
        selected = "custom"
        answer_text = ask("  Your answer: ").strip()
        if not answer_text:
            selected = recommended
    elif choice.isdigit() and 1 <= int(choice) <= len(options):
        selected = str(options[int(choice) - 1].get("id", ""))
    else:
        selected = recommended
    return {
        "questionId": str(question.get("id") or ""),
        "selected_option": selected,
        **({"answer_text": answer_text} if answer_text else {}),
    }


def _subagents_effective_enabled(session: Any, snapshot: Any) -> bool:
    if isinstance(snapshot, dict) and "effectiveEnabled" in snapshot:
        return bool(snapshot["effectiveEnabled"])
    return bool(session.settings_manager.get_subagents_enabled())


class InteractiveMode:
    _THINKING_LEVELS = ["off", "on", "minimal", "low", "medium", "high", "xhigh"]

    def __init__(self, runtime_host: Any, options: dict[str, Any] | None = None) -> None:
        self.runtime_host = runtime_host
        self.options = options or {}
        self._history_initialized = False

    # Max history entries kept in memory and written back to disk. Without a
    # cap, a large interactive.history file is re-read and re-written by every
    # session (and each test), growing unboundedly and exhausting memory.
    _HISTORY_MAX_LINES = 2000
    _HISTORY_MAX_FILE_BYTES = 5 * 1024 * 1024

    def _setup_readline(self) -> None:
        if self._history_initialized:
            return
        self._history_initialized = True
        if readline is None:
            return
        try:
            history_path = Path(get_agent_dir()) / "interactive.history"
            history_path.parent.mkdir(parents=True, exist_ok=True)
            readline.set_history_length(self._HISTORY_MAX_LINES)
            if history_path.exists() and history_path.stat().st_size <= self._HISTORY_MAX_FILE_BYTES:
                readline.read_history_file(str(history_path))
            readline.parse_and_bind("set editing-mode emacs")
            readline.parse_and_bind("tab: complete")
            readline.parse_and_bind('"\\C-l": clear-screen')
            # Let Ctrl+A reach Python so the main loop can toggle cooperation
            # mode. Without this, readline consumes it as beginning-of-line.
            readline.parse_and_bind('"\\C-a": self-insert')

            def _save_history() -> None:
                try:
                    # set_history_length caps this to the last _HISTORY_MAX_LINES.
                    readline.write_history_file(str(history_path))
                except Exception:
                    return

            atexit.register(_save_history)
        except Exception:
            # History/key bindings are best-effort only.
            return

    async def run(self) -> None:
        self._setup_readline()
        session = self.runtime_host.session
        # ``--cooperation`` is the legacy pair (approval on, questions allowed).
        approval_override = self.options.get("tool_approval")
        autonomous_override = self.options.get("agent_autonomous")
        if bool(self.options.get("cooperation")):
            if approval_override is None:
                approval_override = True
            if autonomous_override is None:
                autonomous_override = False
        def _approval_on() -> bool:
            return bool(getattr(session, "tool_approval_enabled", session.approval_callback is not None))

        def _autonomy_on() -> bool:
            if hasattr(session, "agent_autonomous"):
                return bool(session.agent_autonomous)
            settings = session.settings_manager
            getter = getattr(settings, "get_agent_autonomous", None)
            if callable(getter):
                return bool(getter())
            raw = getattr(settings, "_global", None)
            if isinstance(raw, dict):
                agent = raw.get("agent")
                if isinstance(agent, dict) and "autonomous" in agent:
                    return bool(agent["autonomous"])
            return True

        def _set_approval(value: bool, reason: str = "Tool approval disabled") -> None:
            setter = getattr(session, "set_tool_approval_enabled", None)
            if callable(setter):
                setter(value, reason=reason)

        def _set_autonomy(value: bool) -> None:
            setter = getattr(session, "set_agent_autonomous", None)
            if callable(setter):
                setter(value)

        if approval_override is not None:
            _set_approval(bool(approval_override))
        if autonomous_override is not None:
            _set_autonomy(bool(autonomous_override))
        if _approval_on():
            binder = getattr(session, "bind_approval_callback", None)
            if callable(binder):
                binder(self._prompt_approval)
            else:
                session.approval_callback = self._prompt_approval
            print("[Approval] tool approval enabled (gated tools ask before running)", flush=True)
        else:
            binder = getattr(session, "bind_approval_callback", None)
            if callable(binder):
                binder(None)
            elif session.approval_callback is not None:
                session.approval_callback = None
        assistant_streamed = False
        retry_state = "idle"
        printed_banner = False
        approval_state = "on" if _approval_on() else "off"
        autonomy_state = "on" if _autonomy_on() else "off"
        command_history: list[str] = []

        def _toggle_approval() -> None:
            nonlocal approval_state
            enabled = not _approval_on()
            try:
                session.settings_manager.set_tool_approval(enabled)
            except Exception as e:
                print(f"[Error] Unable to persist tool approval setting: {e}", flush=True)
                return
            if enabled:
                binder = getattr(session, "bind_approval_callback", None)
                if callable(binder):
                    binder(self._prompt_approval)
                else:
                    session.approval_callback = self._prompt_approval
                _set_approval(True)
                approval_state = "on"
                print("[Approval] enabled: gated tools ask first", flush=True)
            else:
                # Clear the transport, then the axis (release is transport-side).
                binder = getattr(session, "bind_approval_callback", None)
                if callable(binder):
                    binder(None)
                elif session.approval_callback is not None:
                    session.approval_callback = None
                _set_approval(False)
                approval_state = "off"
                print("[Approval] disabled: tools run freely", flush=True)

        def _toggle_autonomy() -> None:
            nonlocal autonomy_state
            enabled = not _autonomy_on()
            try:
                session.settings_manager.set_agent_autonomous(enabled)
            except Exception as e:
                print(f"[Error] Unable to persist autonomy setting: {e}", flush=True)
                return
            _set_autonomy(enabled)
            autonomy_state = "on" if enabled else "off"
            print(
                "[Autonomy] enabled: the agent will proceed without questions" if enabled
                else "[Autonomy] disabled: the agent may ask questions",
                flush=True,
            )

        def on_event(event: dict) -> None:
            nonlocal assistant_streamed, retry_state
            et = event.get("type")
            if event.get("type") == "message_start":
                msg = event.get("message", {})
                if msg.get("role") == "assistant":
                    assistant_streamed = False
            if event.get("type") == "message_update":
                ae = event.get("assistantMessageEvent", {})
                if ae.get("type") == "text_delta":
                    if not assistant_streamed:
                        # Blank line separates the answer from the tool log.
                        print("", flush=True)
                    assistant_streamed = True
                    print(ae.get("delta", ""), end="", flush=True)
            if event.get("type") == "message_end":
                msg = event.get("message", {})
                if msg.get("role") != "assistant":
                    return
                content = msg.get("content", "")
                if isinstance(content, list):
                    text = "".join(x.get("text", "") for x in content if x.get("type") == "text")
                else:
                    text = str(content)
                text = text.strip()
                if not assistant_streamed and text:
                    print("", flush=True)
                    print(text, end="", flush=True)
                if text:
                    print("", flush=True)
                elif not assistant_streamed:
                    print("", flush=True)
                    print("[No model response content]", flush=True)
            if et == "turn_end" and event.get("ok") is False:
                err = (event.get("error") or "Unknown error").strip()
                print(f"[Error] {err}", flush=True)
            if et == "warning":
                # Issue #130: one short line per warning; the human sentence is
                # ``message``, with the machine code as the last resort.  Never a
                # traceback and never a raw object, so only a non-empty string
                # counts as prose.
                raw_code = event.get("warning")
                code = raw_code if isinstance(raw_code, str) else ""
                text = next(
                    (v for v in (event.get("message"), event.get("reason")) if isinstance(v, str) and v.strip()),
                    "",
                )
                # One line per warning: collapse embedded newlines so a multi-line
                # sentence cannot spill extra lines into the plain transcript.
                print(f"[Warning] {' '.join(sanitize_display_text(text or code or 'Warning').split())}", flush=True)
            if et == "tool_call_start":
                timeout = event.get("effectiveTimeout")
                suffix = f" (timeout {int(timeout)}s)" if isinstance(timeout, (int, float)) and timeout > 0 else ""
                print(f"[Tool{suffix}] {event.get('tool')} {json.dumps(event.get('args', {}), ensure_ascii=False)}", flush=True)
            if et == "tool_approval_rejected":
                print(f"[Rejected] {event.get('tool')}: {event.get('reason', '')}", flush=True)
            if et == "tool_call_end":
                ok = bool(event.get("ok"))
                status = "OK" if ok else "ERR"
                print(f"[Tool:{status}] {event.get('tool')}", flush=True)
                if (
                    event.get("tool") != "finish"
                    and getattr(session.settings_manager, "get_bash_show_output", lambda: True)()
                ):
                    payload = event.get("result") or {}
                    if ok:
                        out = str(payload.get("outputText") or payload.get("result") or "").rstrip()
                    else:
                        out = str(payload.get("error") or "").rstrip()
                    if out:
                        print(out, flush=True)
            if et == "ask_user":
                questions = event.get("questions") or []
                if questions:
                    print(f"\n[Agent asks] {len(questions)} decision(s)", flush=True)
                    def _ask(prompt: str) -> str:
                        try:
                            return input(prompt)
                        except (EOFError, KeyboardInterrupt):
                            return ""

                    form_answers: list[dict[str, Any]] = []
                    for question in questions:
                        print(f"- {sanitize_display_text(str(question.get('question', '')))}", flush=True)
                        for line in _format_question_options(question):
                            print(line, flush=True)
                        reason = str(question.get("recommendation_reason") or "")
                        if reason:
                            print(f"  Reason: {sanitize_display_text(reason)}", flush=True)
                        form_answers.append(_choose_question_answer(question, _ask))
                    try:
                        additional = input("Additional information (optional): ").strip()
                    except (EOFError, KeyboardInterrupt):
                        additional = ""
                    try:
                        session.answer_question(
                            str(event.get("id") or ""),
                            {"answers": form_answers, "additional_text": additional},
                        )
                    except ValueError:
                        pass
                    return
                print(f"\n[Agent asks] {event.get('question')}", flush=True)
                try:
                    answer = input("Answer: ").strip()
                except (EOFError, KeyboardInterrupt):
                    answer = "(no answer)"
                try:
                    session.answer_question(str(event.get("id") or ""), answer)
                except ValueError:
                    pass
            if et == "tool_call_parse_failed":
                if event.get("source") is None and event.get("category") is None:
                    reason = {
                        "malformed_native_tool_call": "malformed native tool call",
                        "conflicting_native_tool_call_id": "conflicting native tool-call ID",
                        "colliding_native_tool_call_ids": "tool-call IDs collide after ID normalization",
                        "control_tool_in_native_batch": "control tool in native batch",
                    }.get(event.get("reason"), "parse failed")
                    print(f"[Tool] {reason}; no tool was executed.", flush=True)
                else:
                    source = {"response": "response", "nudge": "nudge", "format_repair": "format repair"}.get(
                        event.get("source"), "tool-call candidate"
                    )
                    category = {"malformed_json": "malformed JSON", "invalid_tool_call_shape": "invalid tool-call shape"}.get(
                        event.get("category"), "parse failed"
                    )
                    print(f"[Tool] {source}: {category}; no tool was executed.", flush=True)
            if et == "tool_call_nudge_start":
                print("[Tool] Requesting tool-call nudge...", flush=True)
            if et == "tool_call_nudge_end":
                print(f"[Tool] Nudge used: {bool(event.get('used'))}", flush=True)
            if et == "auto_retry_start":
                retry_state = f"retry-{event.get('attempt')}"
                print(
                    f"[Retry] attempt {event.get('attempt')}/{event.get('maxAttempts')} in {event.get('delayMs')}ms: {event.get('errorMessage')}",
                    flush=True,
                )
            if et == "auto_retry_end":
                retry_state = "idle"
            if et == "turn_end":
                retry_state = "idle"
            if et == "queue_update":
                q = event
                print(f"[Queue] s={len(q.get('steering', []))} f={len(q.get('followUp', []))}", flush=True)
            if et == "extension_ui_request":
                print(
                    f"[ExtUI] request {event.get('id')} {event.get('extension')} {event.get('uiType')}",
                    flush=True,
                )
            if et == "extension_ui_response":
                print(
                    f"[ExtUI] response {event.get('requestId')} cancelled={bool(event.get('cancelled'))}",
                    flush=True,
                )

        session.subscribe(on_event)
        while True:
            if printed_banner:
                # Blank line between turns keeps the output readable.
                print("", flush=True)
            if not printed_banner:
                print("Interactive mode. Type /exit to quit. Use /help for commands.")
                print("Shortcuts: Ctrl+C abort/exit | Ctrl+L clear | Ctrl+R history search | Up/Down history")
                printed_banner = True
            model_label = f"{session.model.provider}/{session.model.id}" if session.model else "no-model"
            usage = session.get_context_usage()
            usage_text = ""
            if usage:
                usage_text = f" | ctx:{usage['percent']:.1f}%"
            stats = session.get_session_stats()
            tokens_total = int(((stats.get("tokens") or {}).get("total")) or 0)
            queues = session.get_pending_queues()
            cwd_label = session.session_manager.cwd
            print(
                f"[{model_label} | thinking:{session.thinking_level}{usage_text} | tokens:{tokens_total} | retry:{retry_state} | approval:{approval_state} | autonomy:{autonomy_state} | cwd:{cwd_label} | queue:s{len(queues['steering'])}/f{len(queues['followUp'])}]"
            )
            print(
                "[/help | /status | /queue [clear] | /model [provider/model] | /thinking [level] | /preset [id] | /theme [name] | /abort | /exit]"
            )
            print("Ctrl+A toggles tool approval (gated tools ask first); /autonomous toggles questions.")
            try:
                line = _read_input_line("\n> ", _toggle_approval)
            except EOFError:
                print("")
                break
            except KeyboardInterrupt:
                if session.is_streaming:
                    await session.abort()
                    print("\n[Abort requested]", flush=True)
                    continue
                print("")
                break
            if line == "\x01":
                # Fallback path (non-tty stdin): Ctrl+A arrives as a raw byte.
                _toggle_approval()
                continue
            if not line.strip():
                continue
            aliases = {
                "/q": "/exit",
                "/h": "/help",
                "/s": "/status",
                "/st": "/status",
                "/m": "/model",
                "/t": "/thinking",
                "/c": "/clear",
                "/qq": "/queue clear",
                "/mc": "/model-cycle",
                "/tc": "/thinking-cycle",
                "/ns": "/new",
            }
            line = aliases.get(line.strip(), line)
            stripped = line.strip()
            if stripped in {"/exit", "/quit"}:
                break
            # Handle /history BEFORE recording (don't record the query itself).
            if stripped == "/history":
                if not command_history:
                    print("No commands yet.")
                else:
                    recent = command_history[-50:]
                    for i, entry in enumerate(recent, 1):
                        print(f"{i}. {entry}")
                continue
            if stripped.startswith("/history "):
                arg = stripped[len("/history ") :].strip()
                try:
                    idx = int(arg)
                except ValueError:
                    print(f"Invalid number: {arg}")
                    continue
                recent = command_history[-50:]
                if idx < 1 or idx > len(recent):
                    print(f"Index out of range (1..{len(recent)})")
                    continue
                print(f"-> {recent[idx - 1]}")
                continue
            # Record slash commands only (not plain prompts).
            if stripped.startswith("/"):
                command_history.append(stripped)
                if len(command_history) > 200:
                    command_history.pop(0)
            if stripped == "/help":
                print(
                    "/exit /quit | /help | /stats | /state /status | /queue | /tools | /clear | /abort | /new\n"
                    "/model [provider/model] | /model-cycle | /providers [number|name [model-number|id]] | /thinking [level] | /thinking-cycle | /theme [name]\n"
                    "/preset [id] (list or apply an idle-time named preset)\n"
                    "/steer <text> | /follow <text> | /compact [instructions] | /handoff <goal> | <brief> | /tree | /navigate <id> [--summary <text>] | /fork <id> | /login [status|refresh <provider>|provider [apiKey] [model] [subscription]] | /logout <provider>\n"
                    "/retry <on|off|unlimited> | /retry-cycle | /config [key] [value] | /extui <list|request|respond|cancel|clear>\n"
                    "/cooperation [on|off] | /approval [on|off] | /autonomous [on|off] | /subagents [on|off] | /details-show [on|off] | /history [n] | /mcp [list|enable|disable] | /bash <command>\n"
                    "/inspect-timeout | /reload | /skill:<name> [args] (list with /skill: alone)\n"
                    "Ctrl+A toggles tool approval; /autonomous toggles questions"
                )
                continue
            if line.strip() == "/stats":
                print(json.dumps(session.get_session_stats(), ensure_ascii=False, indent=2))
                continue
            if line.strip() in {"/state", "/status"}:
                print(
                    json.dumps(
                        {
                            "model": {"provider": session.model.provider, "id": session.model.id}
                            if session.model
                            else None,
                            "thinkingLevel": session.thinking_level,
                            "isStreaming": session.is_streaming,
                            "pendingMessageCount": session.pending_message_count,
                            "pendingQueues": session.get_pending_queues(),
                            "activeTools": session.active_tools,
                            "subagentsAvailable": bool(
                                getattr(session, "subagents_available", session.settings_manager.get_subagents_enabled())
                            ),
                            "sessionId": session.session_id,
                            "sessionFile": session.session_file,
                            "preset": {"id": getattr(session, "preset_id", "default"), "name": getattr(session, "preset_name", "Default"), "modified": bool(getattr(session, "preset_modified", False)), "effective": getattr(session, "preset_effective_settings", {})},
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.strip() == "/preset":
                from one.core.presets import discover_presets, preset_model_details
                for preset in discover_presets(getattr(session.resource_loader, "agent_dir", None)).values():
                    current = " (current)" if preset.id == session.preset_id else ""
                    details = preset_model_details(preset, session.settings_manager)
                    print(f"{preset.id}: {preset.name} — {preset.description or ''}{current} "
                          f"[model: {details['model'] or 'inherited'}; source: {details['modelSource']}]")
                continue
            if line.startswith("/preset "):
                try:
                    session.activate_preset(line[len("/preset ") :].strip(), getattr(session.resource_loader, "agent_dir", None))
                    print(f"Preset set to {session.preset_name}")
                    diagnostics = session.preset_effective_settings.get("mcp_diagnostics", {})
                    for key, label in (("unavailable", "Unavailable MCP servers"), ("restricted", "Restricted MCP servers")):
                        if diagnostics.get(key):
                            print(f"{label}: {', '.join(diagnostics[key])}")
                except Exception as exc:
                    print(str(exc))
                continue
            if line.strip() == "/queue":
                print(json.dumps(session.get_pending_queues(), ensure_ascii=False, indent=2))
                continue
            if line.startswith("/queue "):
                mode = line[len("/queue ") :].strip().lower()
                if mode.startswith("clear"):
                    target = "all"
                    parts = mode.split(maxsplit=1)
                    if len(parts) == 2:
                        target = parts[1]
                    try:
                        cleared = session.clear_pending_queues(target)
                    except ValueError:
                        print("Usage: /queue clear [all|steering|follow]")
                        continue
                    print(json.dumps(cleared, ensure_ascii=False, indent=2))
                    continue
                print("Usage: /queue or /queue clear [all|steering|follow]")
                continue
            if line.strip() == "/tools":
                print(json.dumps({"tools": session.model_visible_tools}, ensure_ascii=False, indent=2))
                continue
            if line.strip() == "/clear":
                print("\033[2J\033[H", end="")
                continue
            if line.strip() == "/theme":
                current_theme = session.settings_manager.get_theme()
                print(
                    json.dumps(
                        {
                            "current": current_theme,
                            "usage": "/theme <name>",
                            "builtins": ["default", "light", "hacker", "solarized"],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.startswith("/theme "):
                theme_name = line[len("/theme ") :].strip()
                if not theme_name:
                    print("Usage: /theme <name>")
                    continue
                session.settings_manager.set_theme(theme_name)
                print(f"Theme set to {theme_name}")
                continue
            if line.strip() == "/model":
                current = f"{session.model.provider}/{session.model.id}" if session.model else "none"
                providers = session.model_registry.providers()
                print(
                    json.dumps(
                        {
                            "current": current,
                            "providers": providers,
                            "usage": "/model <provider>/<model-id>",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.strip() == "/abort":
                await session.abort()
                print("Abort requested.")
                continue
            if line.startswith("/model "):
                val = line[len("/model ") :].strip()
                if "/" not in val:
                    # Provider-only: auto-pick the provider's first registered model.
                    provider = val
                    models = session.model_registry.models_for_provider(provider)
                    if not models:
                        print(f"Provider not found or has no models: {provider}")
                        continue
                    model = models[0]
                    provider, model_id = model.provider, model.id
                else:
                    provider, model_id = val.split("/", 1)
                    model = session.model_registry.resolve(provider, model_id, allow_dynamic=True)
                if not model:
                    print(f"Model not found: {provider}/{model_id}")
                    continue
                await session.set_model(model)
                # Persist model choice as new default for next sessions.
                session.settings_manager.set_default_provider(model.provider)
                session.settings_manager.set_default_model(model.id)
                if session.model_registry.find(provider, model_id) is None:
                    print(f"Model set to {provider}/{model_id} (dynamic, saved as default)")
                else:
                    print(f"Model set to {provider}/{model_id} (saved as default)")
                continue
            if line.strip() == "/model-cycle":
                result = await session.cycle_model()
                if not result:
                    print("No available models to cycle.")
                else:
                    session.settings_manager.set_default_provider(result.model.provider)
                    session.settings_manager.set_default_model(result.model.id)
                    print(f"Model cycled to {result.model.provider}/{result.model.id}")
                continue
            if line.strip() == "/providers" or line.startswith("/providers "):
                rest = line[len("/providers") :].strip()
                logged_in = sorted({m.provider for m in session.model_registry.get_available()})
                if not rest:
                    if not logged_in:
                        print("No logged-in providers. Use /login <provider> [apiKey] first.")
                        continue
                    current_provider = session.model.provider if session.model else None
                    print("Logged-in providers:")
                    for i, p in enumerate(logged_in, 1):
                        count = len(session.model_registry.models_for_provider(p))
                        marker = "* " if p == current_provider else "  "
                        cur = f"   (current: {session.model.id})" if p == current_provider and session.model else ""
                        print(f"{marker}{i}. {p}   {count} models{cur}")
                    print(
                        "Usage: /providers <number|name> lists its models; /providers <number|name> <model-number|id> switches"
                    )
                    continue
                parts = rest.split(None, 1)
                prov_arg = parts[0]
                provider = None
                if prov_arg.isdigit():
                    idx = int(prov_arg)
                    if 1 <= idx <= len(logged_in):
                        provider = logged_in[idx - 1]
                elif prov_arg in logged_in:
                    provider = prov_arg
                if not provider:
                    print(f"Provider not logged in or unknown: {prov_arg} (see /providers)")
                    continue
                models = session.model_registry.models_for_provider(provider)
                if len(parts) == 1:
                    print(f"{provider} models:")
                    for i, m in enumerate(models, 1):
                        print(f"  {i}. {m.id}")
                    print(f"Usage: /providers {prov_arg} <model-number|id> to switch")
                    continue
                sel = parts[1].strip()
                model = None
                if sel.isdigit():
                    midx = int(sel)
                    if 1 <= midx <= len(models):
                        model = models[midx - 1]
                else:
                    for m in models:
                        if m.id == sel:
                            model = m
                            break
                if not model:
                    print(f"Model not found for {provider}: {sel} (see /providers {prov_arg})")
                    continue
                await session.set_model(model)
                session.settings_manager.set_default_provider(model.provider)
                session.settings_manager.set_default_model(model.id)
                print(f"Model set to {model.provider}/{model.id} (saved as default)")
                continue
            if line.startswith("/thinking "):
                level = line[len("/thinking ") :].strip()
                session.set_thinking_level(level)
                print(f"Thinking level set to {level}")
                continue
            if line.strip() == "/thinking":
                print(
                    json.dumps(
                        {
                            "current": session.thinking_level,
                            "levels": list(self._THINKING_LEVELS),
                            "usage": "/thinking <off|on|minimal|low|medium|high|xhigh>",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.strip() == "/thinking-cycle":
                level = session.cycle_thinking_level()
                print(f"Thinking level cycled to {level}")
                continue
            if line.startswith("/steer "):
                await session.steer(line[len("/steer ") :].strip())
                print("Queued steering message.")
                continue
            if line.startswith("/follow "):
                await session.follow_up(line[len("/follow ") :].strip())
                print("Queued follow-up message.")
                continue
            if line.startswith("/compact"):
                instructions = line[len("/compact") :].strip() or None
                result = await session.compact(instructions)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                continue
            if line.strip() == "/tree":
                tree = session.session_manager.get_tree()
                leaf_id = session.session_manager.get_leaf_id()
                rendered: list[str] = []

                def render_tree(nodes: list[dict[str, Any]], depth: int = 0) -> None:
                    for node in nodes:
                        e = node["entry"]
                        label = e.get("type")
                        if e.get("type") == "message":
                            role = str((e.get("message") or {}).get("role", "?"))
                            label = f"message:{role}"
                        marker = "*" if e.get("id") == leaf_id else " "
                        rendered.append(f"{'  ' * depth}{marker} {label} {e.get('id')}")
                        render_tree(node.get("children", []), depth + 1)

                render_tree(tree)
                print("\n".join(rendered) if rendered else "(empty session)")
                continue
            if line.startswith("/navigate"):
                parts = line.split()
                if len(parts) < 2:
                    print("Usage: /navigate <entryId> [--summary <text>]")
                    continue
                entry_id = parts[1]
                summarize = "--summary" in parts
                custom = None
                if summarize:
                    idx = parts.index("--summary")
                    custom = " ".join(parts[idx + 1 :]) or None
                try:
                    result = await session.navigate_tree(
                        entry_id,
                        {"summarize": summarize, "customInstructions": custom},
                    )
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                except ValueError as e:
                    print(str(e))
                continue
            if line.startswith("/fork "):
                entry_id = line[len("/fork ") :].strip()
                try:
                    result = await self.runtime_host.fork(entry_id)
                    session = self.runtime_host.session
                    session.subscribe(on_event)
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                except ValueError as e:
                    print(str(e))
                continue
            if line == "/handoff" or line.startswith("/handoff "):
                from one.core.agent_session_runtime import parse_handoff

                try:
                    goal, brief = parse_handoff(line[len("/handoff"):].strip())
                    result = await self.runtime_host.handoff(goal, brief)
                    session = self.runtime_host.session
                    session.subscribe(on_event)
                    print("Handoff session started. Brief saved; send a message to begin. Original session unchanged.")
                    print(json.dumps(result, ensure_ascii=False))
                except ValueError as exc:
                    print(str(exc))
                continue
            if line.strip() == "/new":
                result = await self.runtime_host.new_session({})
                session = self.runtime_host.session
                session.subscribe(on_event)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                continue
            if line.startswith("/login"):
                rest = line[len("/login") :].strip()
                parts = rest.split() if rest else []
                if parts and parts[0] == "status":
                    if len(parts) == 2:
                        print(
                            json.dumps(
                                session.model_registry.get_provider_auth_status(parts[1]),
                                ensure_ascii=False,
                                indent=2,
                            )
                        )
                    else:
                        providers = session.model_registry.providers()
                        statuses = [session.model_registry.get_provider_auth_status(p) for p in providers]
                        print(json.dumps({"providers": statuses}, ensure_ascii=False, indent=2))
                    continue
                if parts and parts[0] == "refresh":
                    # Phase 15: re-fetch the live model list with the stored key.
                    provider = parts[1] if len(parts) >= 2 else input("Provider: ").strip()
                    if not provider:
                        print("Provider is required.")
                        continue
                    adapter = getattr(session, "providers", {}).get(provider)
                    if adapter is None:
                        print(f"Provider adapter not found for {provider}.")
                        continue
                    key_info = session.model_registry.get_api_key_and_headers(ModelInfo(provider=provider, id=""))
                    if not key_info.get("ok"):
                        print(key_info.get("error") or f"No API key for {provider}.")
                        continue
                    api_key = key_info.get("apiKey", "")
                    ok, error, fetched = await validate_and_fetch(
                        adapter, api_key, provider, headers=key_info.get("headers") or None
                    )
                    if not ok:
                        print(f"Authorization failed for {provider}: {error}")
                        continue
                    if error:
                        print(f"Warning: {error}")
                    if not fetched:
                        print(f"No models fetched for {provider} (no models endpoint).")
                        continue
                    added = session.model_registry.register_models(provider, fetched)
                    session.model_registry.persist_models(provider, fetched)
                    print(f"Authorized. Fetched {len(fetched)} models ({added} new).")
                    for i, m in enumerate(fetched[:20], 1):
                        print(f"  {i}. {fetched_entry_id(m)}")
                    if len(fetched) > 20:
                        print(f"  ... and {len(fetched) - 20} more")
                    print(f"Pick with /providers {provider} <model-number|id> or /model {provider}/<id>.")
                    continue
                provider = parts[0] if len(parts) >= 1 else input("Provider: ").strip()
                if not provider:
                    print("Provider is required.")
                    continue
                # Phase 18: subscription OAuth login (`/login <provider> subscription`).
                wants_oauth = len(parts) >= 2 and parts[1].lower() in {"subscription", "oauth"}
                if (
                    not wants_oauth
                    and len(parts) < 2
                    and session.model_registry.requires_api_key(provider)
                    and oauth_login_hint(provider)
                ):
                    print(f"Auth method for {provider}:")
                    print("  1. Subscription login (browser OAuth)")
                    print("  2. API key")
                    choice = input("Choice [1]: ").strip().lower()
                    wants_oauth = choice in ("", "1", "subscription", "oauth")
                if wants_oauth:
                    adapter = getattr(session, "providers", {}).get(provider)
                    if adapter is None:
                        print(f"Provider adapter not found for {provider}.")
                        continue
                    try:
                        ok, error, fetched = await run_oauth_login(provider, adapter, session.model_registry)
                    except OAuthError as e:
                        print(f"Subscription login failed: {e}")
                        continue
                    if not ok:
                        print(f"Subscription login failed: {error}")
                        continue
                    session.settings_manager.set_default_provider(provider)
                    print(f"Subscription login stored for {provider}.")
                    if fetched:
                        print(f"Fetched {len(fetched)} models:")
                        for i, m in enumerate(fetched[:20], 1):
                            print(f"  {i}. {fetched_entry_id(m)}")
                        if len(fetched) > 20:
                            print(f"  ... and {len(fetched) - 20} more")
                        print(f"Pick with /providers {provider} <model-number|id> or /model {provider}/<id>.")
                    else:
                        print("No models fetched — try /login refresh later.")
                    continue
                requires_api_key = session.model_registry.requires_api_key(provider)
                api_key = parts[1] if len(parts) >= 2 else (input("API key: ").strip() if requires_api_key else "")
                if requires_api_key and not api_key:
                    env_var = session.model_registry.get_provider_auth_status(provider).get("envVar")
                    hint = f" or set {env_var}" if env_var else ""
                    print(f"API key is required for {provider}{hint}.")
                    continue
                if len(parts) >= 3:
                    model_input = parts[2]
                elif parts:
                    model_input = ""
                else:
                    model_input = input("Default model (optional): ").strip()
                # Phase 11: validate the key BEFORE storing, then fetch + register
                # the provider's model list.
                adapter = getattr(session, "providers", {}).get(provider)
                if adapter is None:
                    print(f"Provider adapter not found for {provider}; key stored without validation.")
                else:
                    ok, error, fetched = await validate_and_fetch(adapter, api_key, provider, model_input or None)
                    if not ok:
                        print(f"Authorization failed for {provider}: {error}")
                        continue
                    if error:
                        print(f"Warning: {error}")
                    if fetched:
                        added = session.model_registry.register_models(provider, fetched)
                        session.model_registry.persist_models(provider, fetched)
                        print(f"Authorized. Fetched {len(fetched)} models ({added} new).")
                        for m in fetched[:20]:
                            print(f"  - {fetched_entry_id(m)}")
                        if len(fetched) > 20:
                            print(f"  ... and {len(fetched) - 20} more")
                selected_model = None
                if model_input:
                    selected_model = session.model_registry.resolve(provider, model_input, allow_dynamic=True)
                    if not selected_model:
                        print(f"Model not found for {provider}: {model_input}")
                        continue
                if api_key:
                    session.model_registry.set_stored_api_key(provider, api_key)
                session.settings_manager.set_default_provider(provider)
                if selected_model:
                    session.settings_manager.set_default_model(selected_model.id)
                    await session.set_model(
                        ModelInfo(
                            provider=selected_model.provider,
                            id=selected_model.id,
                            reasoning=selected_model.reasoning,
                            context_window=selected_model.context_window,
                        )
                    )
                print(
                    (f"Stored key for {provider}." if api_key else f"Configured provider {provider}.")
                    + (f" Default model set to {selected_model.id}." if selected_model else "")
                )
                continue
            if line.startswith("/logout "):
                provider = line[len("/logout ") :].strip()
                if not provider:
                    print("Usage: /logout <provider>")
                    continue
                session.model_registry.remove_provider_credentials(provider)
                print(f"Removed credentials for {provider} locally.")
                continue
            if line.startswith("/retry "):
                mode = line[len("/retry ") :].strip().lower()
                if mode not in {"on", "off", "unlimited"}:
                    print("Usage: /retry <on|off|unlimited>")
                    continue
                session.settings_manager.set_retry_mode(mode)
                enabled = mode in ("on", "unlimited")
                session.set_auto_retry_enabled(enabled)
                print(f"Auto-retry set to {mode}.")
                continue
            if line.strip() == "/retry-cycle":
                current = session.settings_manager.get_retry_mode()
                cycle = {"off": "on", "on": "unlimited", "unlimited": "off"}
                new_mode = cycle[current]
                session.settings_manager.set_retry_mode(new_mode)
                enabled = new_mode in ("on", "unlimited")
                session.set_auto_retry_enabled(enabled)
                print(f"Auto-retry set to {new_mode}.")
                continue
            if line.startswith("/config"):
                rest = line[len("/config") :].strip()
                if not rest:
                    print(json.dumps(session.settings_manager.get_global_settings(), ensure_ascii=False, indent=2))
                    continue
                parts = rest.split(maxsplit=1)
                if len(parts) == 1:
                    key = parts[0]
                    cur = session.settings_manager.merged()
                    for p in key.split("."):
                        if isinstance(cur, dict):
                            cur = cur.get(p)
                        else:
                            cur = None
                    print(json.dumps({"key": key, "value": cur}, ensure_ascii=False, indent=2))
                    continue
                key, raw = parts
                try:
                    # Same raw-value rule as the CLI (#137 review C2): one shared
                    # helper instead of a local ``json.loads`` with a bare
                    # ``except: pass``.
                    val = parse_config_value_text(session.settings_manager, key, raw)
                    session.settings_manager.set_config_value(key, val)
                except ValueError as exc:
                    # A rejected value must not end the session: report the
                    # sanitized rule and keep reading commands.
                    print(sanitize_display_text(str(exc)))
                    continue
                print(f"Updated {key}.")
                continue
            if line.strip() == "/subagents":
                snapshot = (session.get_subagent_policy()
                            if hasattr(session, "get_subagent_policy") else None)
                if getattr(session, "subagents_hard_disabled", False) or (
                    isinstance(snapshot, dict) and snapshot.get("hardDisabled")
                ):
                    print("Subagents: unavailable (--no-subagents for this session).")
                else:
                    state = _subagents_effective_enabled(session, snapshot)
                    print(f"Subagents: {'on' if state else 'off'}")
                    if isinstance(snapshot, dict) and not state:
                        source = snapshot.get("source") or snapshot.get("disabledBy")
                        if source:
                            print(f"Policy source: {sanitize_display_text(str(source))}")
                print("Usage: /subagents <on|off>")
                continue
            if line.startswith("/subagents "):
                mode = line[len("/subagents ") :].strip().lower()
                if mode not in {"on", "off"}:
                    print("Usage: /subagents <on|off>")
                    continue
                snapshot = (session.get_subagent_policy()
                            if hasattr(session, "get_subagent_policy") else None)
                if getattr(session, "subagents_hard_disabled", False) or (
                    isinstance(snapshot, dict) and snapshot.get("hardDisabled")
                ):
                    print("Subagents are unavailable for this session because it was started with --no-subagents.")
                    continue
                if hasattr(session, "set_subagent_policy"):
                    try:
                        session.set_subagent_policy(mode == "on")
                    except ValueError as exc:
                        print(sanitize_display_text(str(exc)))
                        continue
                else:
                    session.settings_manager.set_subagents_enabled(mode == "on")
                print(f"Subagents set to {mode}.")
                continue
            # /bash-show remains an undocumented compatibility alias for the
            # legacy bash.showOutput persisted setting.
            if line.strip() in {"/details-show", "/bash-show"}:
                state = session.settings_manager.get_bash_show_output()
                print(f"Details output: {'on' if state else 'off'}")
                print("Usage: /details-show <on|off>")
                continue
            if line.startswith("/details-show ") or line.startswith("/bash-show "):
                prefix = "/details-show " if line.startswith("/details-show ") else "/bash-show "
                mode = line[len(prefix) :].strip().lower()
                if mode not in {"on", "off"}:
                    print("Usage: /details-show <on|off>")
                    continue
                session.settings_manager.set_bash_show_output(mode == "on")
                print(f"Details output set to {mode}.")
                continue
            if line.strip() == "/mcp":
                manager = getattr(session, "_mcp_manager", None)
                if manager is None:
                    print("MCP not available (started with --no-mcp).")
                    continue
                statuses = manager.server_status()
                if not statuses:
                    print("No MCP servers configured. Add mcpServers to settings.json (see README).")
                    continue
                for s in statuses:
                    if s["error"]:
                        state = f"error: {s['error']}"
                    elif not s.get("enabled", True):
                        state = "disabled"
                    elif s["running"]:
                        state = "running"
                    else:
                        state = "configured (not started)"
                    tools_list = ", ".join(s["tools"]) if s["tools"] else "(none)"
                    print(f"- {s['name']}: {state} ({s.get('transport', 'stdio')}) [{tools_list}]")
                print("Usage: /mcp list | /mcp enable <name> | /mcp disable <name>")
                continue
            if line.startswith("/mcp "):
                rest = line[len("/mcp ") :].strip()
                parts = rest.split(maxsplit=1)
                sub = parts[0].lower() if parts else ""
                if sub == "list":
                    manager = getattr(session, "_mcp_manager", None)
                    if manager is None:
                        print("MCP not available (started with --no-mcp).")
                        continue
                    statuses = manager.server_status()
                    if not statuses:
                        print("No MCP servers configured. Add mcpServers to settings.json (see README).")
                        continue
                    for s in statuses:
                        if s["error"]:
                            state = f"error: {s['error']}"
                        elif not s.get("enabled", True):
                            state = "disabled"
                        elif s["running"]:
                            state = "running"
                        else:
                            state = "configured (not started)"
                        tools_list = ", ".join(s["tools"]) if s["tools"] else "(none)"
                        print(f"- {s['name']}: {state} ({s.get('transport', 'stdio')}) [{tools_list}]")
                    print("Usage: /mcp list | /mcp enable <name> | /mcp disable <name>")
                    continue
                if sub == "enable":
                    if not parts or len(parts) < 2:
                        print("Usage: /mcp list | /mcp enable <name> | /mcp disable <name>")
                        continue
                    server_name = parts[1]
                    cfg = session.settings_manager.get_mcp_servers().get(server_name)
                    if not cfg or (not cfg.get("command") and not cfg.get("url")):
                        print(
                            f"No MCP config for '{server_name}'. Add mcpServers.<name> to settings.json (see README)."
                        )
                        continue
                    manager = getattr(session, "_mcp_manager", None)
                    if manager is None:
                        print("MCP not available (started with --no-mcp).")
                        continue
                    try:
                        added = await manager.enable_server(
                            server_name,
                            str(cfg.get("command", "")),
                            cfg.get("args") or [],
                            cfg.get("env") or {},
                            url=cfg.get("url"),
                        )
                        session.settings_manager.set_mcp_server_enabled(server_name, True)
                        session.sync_mcp_tools()
                        if added:
                            print(f"Server '{server_name}' enabled. Tools: {', '.join(added)}")
                        else:
                            print(f"Server '{server_name}' already running.")
                    except RuntimeError as e:
                        print(str(e))
                elif sub == "disable":
                    if len(parts) < 2:
                        print("Usage: /mcp list | /mcp enable <name> | /mcp disable <name>")
                        continue
                    server_name = parts[1]
                    manager = getattr(session, "_mcp_manager", None)
                    if manager is None:
                        print("MCP not available (started with --no-mcp).")
                        continue
                    try:
                        known = any(status["name"] == server_name for status in manager.server_status())
                        removed = await manager.disable_server(server_name)
                        if known:
                            session.settings_manager.set_mcp_server_enabled(server_name, False)
                            session.sync_mcp_tools()
                        if not known:
                            print(f"No running server named '{server_name}'.")
                        elif removed:
                            print(f"Server '{server_name}' disabled. Removed tools: {', '.join(removed)}")
                        else:
                            print(f"Server '{server_name}' disabled.")
                    except RuntimeError as e:
                        print(str(e))
                else:
                    print("Usage: /mcp list | /mcp enable <name> | /mcp disable <name>")
                continue
            if line.startswith("/bash "):
                command = line[len("/bash ") :].strip()
                if not command:
                    print("Usage: /bash <command>")
                    continue
                try:
                    result = await session.execute_bash(command)
                    output = (result.get("output") or "").rstrip()
                    if result.get("timedOut") or result.get("cancelled"):
                        # Avoid duplicating "Command timed out" if output already ends with it.
                        error_msg = result.get("error", "(timeout)")
                        if result.get("timedOut") and output.lower().endswith("command timed out"):
                            print(f"[bash] {error_msg}")
                            print(
                                output[: -len("Command timed out")].rstrip()
                                if output[: -len("Command timed out")].rstrip()
                                else ""
                            )
                        else:
                            print(f"[bash] {error_msg}")
                            if output:
                                print(output)
                    elif getattr(session.settings_manager, "get_bash_show_output", lambda: True)() and output:
                        print(output)
                    else:
                        print(f"[bash] exitCode={result.get('exitCode')}")
                except Exception as e:
                    print(str(e))
                continue
            if line.strip() in {"/extui", "/ext-ui"}:
                print("Usage: /extui <list|request|respond|cancel|clear> ...")
                continue
            if line.startswith("/extui ") or line.startswith("/ext-ui "):
                rest = line.split(" ", 1)[1].strip()
                parts = rest.split(maxsplit=3)
                if not parts:
                    print("Usage: /extui <list|request|respond|cancel|clear> ...")
                    continue
                sub = parts[0].lower()
                if sub == "list":
                    print(json.dumps(session.get_extension_ui_state(), ensure_ascii=False, indent=2))
                    continue
                if sub == "clear":
                    session.clear_extension_ui_history()
                    print("Extension UI history cleared.")
                    continue
                if sub == "request":
                    # /extui request <extension> <widget|overlay> [jsonPayload]
                    if len(parts) < 3:
                        print("Usage: /extui request <extension> <widget|overlay> [jsonPayload]")
                        continue
                    extension = parts[1]
                    ui_type = parts[2]
                    payload: dict[str, Any] = {}
                    if len(parts) >= 4 and parts[3].strip():
                        try:
                            parsed = json.loads(parts[3])
                            payload = parsed if isinstance(parsed, dict) else {"value": parsed}
                        except Exception:
                            print("Invalid JSON payload for /extui request")
                            continue
                    try:
                        req = session.request_extension_ui(extension=extension, ui_type=ui_type, payload=payload)
                    except ValueError as e:
                        print(str(e))
                        continue
                    print(json.dumps(req, ensure_ascii=False, indent=2))
                    continue
                if sub in {"respond", "cancel"}:
                    # /extui respond <requestId> [jsonPayload]
                    if len(parts) < 2:
                        print("Usage: /extui respond <requestId> [jsonPayload]")
                        continue
                    request_id = parts[1]
                    payload: dict[str, Any] = {}
                    if sub == "respond" and len(parts) >= 3 and parts[2].strip():
                        raw_payload = rest.split(maxsplit=2)[2]
                        try:
                            parsed = json.loads(raw_payload)
                            payload = parsed if isinstance(parsed, dict) else {"value": parsed}
                        except Exception:
                            print("Invalid JSON payload for /extui respond")
                            continue
                    try:
                        resp = session.respond_extension_ui(
                            request_id=request_id,
                            payload=payload,
                            cancelled=sub == "cancel",
                        )
                    except ValueError as e:
                        print(str(e))
                        continue
                    print(json.dumps(resp, ensure_ascii=False, indent=2))
                    continue
                print("Usage: /extui <list|request|respond|cancel|clear> ...")
                continue
            if line.strip() == "/inspect-timeout":
                diag = session.inspect_subagent_timeout()
                if not diag:
                    print("No subagent-timeout diagnostics available.")
                else:
                    for key in ("operation", "errorType", "externalState", "sessionId", "lastTool", "lastEvent", "elapsedSec", "error", "summary", "actionableHint"):
                        print(f"{key}: {diag.get(key, 'N/A')}")
                continue
            if line.strip() == "/reload":
                info = await session.reload()
                skills = info.get("skills", [])
                diagnostics = info.get("diagnostics", [])
                print("Resources reloaded.")
                if skills:
                    names = ", ".join(s.get("name", "") for s in skills)
                    print(f"Skills: {names}")
                if diagnostics:
                    for d in diagnostics:
                        print(f"  ⚠ {d}")
                continue
            # /skill:<name> [args] — explicit skill invocation.
            if line.startswith("/skill:"):
                rest = line[len("/skill:") :].strip()
                if not rest:
                    # No name → list available skills.
                    skills_info = session.resource_loader.get_skills()
                    skills = skills_info.get("skills", [])
                    if not skills:
                        print("No skills discovered. Place SKILL.md files in project/global skill directories.")
                    else:
                        print("Available skills:")
                        for s in skills:
                            desc = s.get("description", "")
                            if len(desc) > 80:
                                desc = desc[:77] + "..."
                            print(f"  {s['name']}: {desc}")
                    continue
                # Parse name (up to first space) and arguments.
                parts = rest.split(None, 1)
                skill_name = parts[0]
                skill_args = parts[1] if len(parts) > 1 else ""
                result = await session.invoke_skill(skill_name, skill_args)
                if result.get("ok"):
                    body_length = result.get("bodyLength", 0)
                    print(f"Skill '{skill_name}' loaded ({body_length} chars).")
                    print("⚠ Trust warning: skill instructions are loaded as user input. "
                          "Review the skill before granting tool approval for file operations.")
                else:
                    err_type = result.get("errorType", "SkillError")
                    err_msg = result.get("error", "unknown")
                    if err_type == "BusySessionError":
                        print(f"BusySessionError: {err_msg}")
                    else:
                        print(f"Skill error: {err_msg}")
                continue
            if line.strip() == "/cooperation":
                print(
                    json.dumps(
                        {
                            "enabled": _approval_on(),
                            "tools": sorted(getattr(session, "_approval_tools", [])),
                            "agentAutonomous": _autonomy_on(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.startswith("/cooperation "):
                mode = line[len("/cooperation ") :].strip().lower()
                if mode in {"on", "enable", "yes", "1", "true"}:
                    enabled = True
                elif mode in {"off", "disable", "no", "0", "false"}:
                    enabled = False
                else:
                    print("Usage: /cooperation [on|off]")
                    continue
                try:
                    session.settings_manager.set_tool_approval(enabled)
                    session.settings_manager.set_agent_autonomous(not enabled)
                except Exception as e:
                    print(f"[Error] Unable to persist cooperation setting: {e}", flush=True)
                    continue
                if enabled:
                    binder = getattr(session, "bind_approval_callback", None)
                    if callable(binder):
                        binder(self._prompt_approval)
                    else:
                        session.approval_callback = self._prompt_approval
                else:
                    binder = getattr(session, "bind_approval_callback", None)
                    if callable(binder):
                        binder(None)
                    elif session.approval_callback is not None:
                        session.approval_callback = None
                _set_approval(enabled, reason="Cooperation disabled")
                _set_autonomy(not enabled)
                approval_state = "on" if enabled else "off"
                autonomy_state = "off" if enabled else "on"
                print(f"[Cooperation] {'enabled' if enabled else 'disabled'}", flush=True)
                continue
            if line.strip() == "/approval":
                print(
                    json.dumps(
                        {"enabled": _approval_on(), "tools": sorted(getattr(session, "_approval_tools", []))},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                continue
            if line.startswith("/approval "):
                mode = line[len("/approval ") :].strip().lower()
                if mode in {"on", "enable", "yes", "1", "true"}:
                    _toggle_approval() if not _approval_on() else None
                elif mode in {"off", "disable", "no", "0", "false"}:
                    _toggle_approval() if _approval_on() else None
                else:
                    print("Usage: /approval [on|off]")
                continue
            if line.strip() == "/autonomous":
                print(json.dumps({"enabled": _autonomy_on()}, ensure_ascii=False, indent=2))
                continue
            if line.startswith("/autonomous "):
                mode = line[len("/autonomous ") :].strip().lower()
                if mode in {"on", "enable", "yes", "1", "true"}:
                    _toggle_autonomy() if not _autonomy_on() else None
                elif mode in {"off", "disable", "no", "0", "false"}:
                    _toggle_autonomy() if _autonomy_on() else None
                else:
                    print("Usage: /autonomous [on|off]")
                continue
            if line.startswith("/"):
                print(f"Unknown command: {line.strip()}. Use /help.")
                continue
            if session.is_streaming:
                # Resolve the delivery mode the same way as agent_session.prompt()
                # so feedback matches actual behavior (steer vs followUp).
                sm = session.steering_mode
                if sm == "follow_up":
                    resolved = "followUp"
                elif sm == "queue":
                    resolved = "steer"
                else:
                    resolved = "followUp" if session.follow_up_mode == "follow_up" else "steer"
                await session.prompt(line)
                print(
                    f"Queued ({resolved})." if resolved == "steer" else "Queued follow-up message.",
                    flush=True,
                )
            else:
                await session.prompt(line)

    async def _prompt_approval(self, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """Cooperation mode: ask the user before running a mutating tool.

        Accept (Enter / 'y') -> (True, ""). Reject ('n') -> a required reason
        is prompted -> (False, reason). Ctrl+C / EOF -> (False, "aborted by user").
        """
        print(f"[Approve] {tool_name} {json.dumps(args, ensure_ascii=False)}", flush=True)
        try:
            while True:
                answer = input("Run? [Y]/n: ").strip().lower()
                if answer in {"", "y", "yes"}:
                    return True, ""
                if answer in {"n", "no"}:
                    reason = ""
                    while not reason.strip():
                        reason = input("Reason (required): ").strip()
                    return False, reason
                print("Please answer 'y' (run) or 'n' (reject).")
        except (KeyboardInterrupt, EOFError):
            print("\n[Approval aborted by user]", flush=True)
            return False, "aborted by user"

    async def init(self) -> None:
        return

    def stop(self) -> None:
        return
