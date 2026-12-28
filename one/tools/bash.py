# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import os
import re
import signal
import tempfile
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .common import strip_ansi, truncate_tail

if TYPE_CHECKING:
    from one.core.manual_command_policy import ManualCommandPlan

# Alternate-screen (full-screen/raw TUI) markers emitted by curses apps
# (top, htop, less, vim, ...). Some programs emit only the entry marker.
_FULLSCREEN_MARKERS = ("\x1b[?1049h", "\x1b[?1049l", "\x1b[?1047h", "\x1b[?1047l", "\x1b[?47h", "\x1b[?47l")

_FULLSCREEN_CTRL_RE = re.compile(r"\x1b\[[0-9;?]*[HfJKG]")

#: A command that starts a child with a bare `&` while its output stays on the
#: shell pipe.  The shell call then keeps waiting for that child, so a
#: foreground timeout kills the whole process group (Issue #100).  `&&` is not
#: a match.
_BACKGROUND_JOB_RE = re.compile(r"(?<![&])&(?![&])")


def _looks_fullscreen(text: str) -> bool:
    """Heuristic: curses-style full-screen app output (interactive TTY required)."""
    if not text:
        return False
    if any(marker in text for marker in _FULLSCREEN_MARKERS):
        return True
    # Cursor-control sequences (home / position / clear screen / erase line /
    # insert-delete) are emitted by full-screen apps while repainting; ordinary
    # colored output (SGR `\x1b[...m`) never contains them.
    if _FULLSCREEN_CTRL_RE.search(text):
        return True
    # Fallback for exotic dumps without cursor control: dense escape output
    # with little actual text. Requires >= 3 escape sequences so short colored
    # strings like `\x1b[31mred\x1b[0m` are never flagged.
    stripped = strip_ansi(text)
    raw_bytes = len(text.encode("utf-8", errors="ignore"))
    stripped_bytes = len(stripped.encode("utf-8", errors="ignore"))
    if raw_bytes == 0:
        return False
    sequences = re.findall(r"\x1b\[[0-?]*[ -/]*[@-~]", text)
    return len(sequences) >= 3 and (raw_bytes - stripped_bytes) / raw_bytes > 0.3


async def bash_tool(
    cwd: str,
    command: str,
    timeout: int | None = None,
    command_prefix: str | None = None,
    background: bool = False,
    process_registry: Any | None = None,
) -> dict:
    """Run *command* in the foreground, or start it as a tracked background process.

    ``background=True`` hands the command to the session's
    :class:`~one.core.background_processes.BackgroundProcessRegistry`, which owns
    the process group, the log file, the startup status, and the cleanup path.
    Without a registry the launch is refused: ONE never detaches a process whose
    lifecycle it cannot track, log, and terminate.
    """
    final_command = f"{command_prefix}; {command}" if command_prefix else command
    if background:
        if process_registry is None:
            return _refuse_untracked_launch()
        return await process_registry.start(final_command, cwd)
    proc = await asyncio.create_subprocess_shell(
        final_command,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )

    return await _communicate_process(proc, timeout, command=final_command)


def _refuse_untracked_launch() -> dict:
    """An actionable refusal instead of a silently detached process."""
    message = (
        "background=true needs the session process registry, which is unavailable here. "
        "ONE does not start a detached process it cannot track, log, and terminate."
    )
    return {
        "ok": False,
        "background": False,
        "output": message,
        "exitCode": None,
        "timedOut": False,
        "cancelled": False,
        "truncated": False,
        "fullscreen": False,
        "fullOutputPath": None,
        "content": [{"type": "text", "text": message}],
        "details": None,
        "error": message,
        "errorType": "BackgroundRegistryUnavailable",
    }


def _manual_environment(tweaks: Mapping[str, str | None]) -> dict[str, str]:
    """Remove loader/config injection variables before a manual argv command."""
    env = dict(os.environ)
    for key in list(env):
        if (
            key in {"PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS", "BASH_ENV", "ENV"}
            or key.startswith("LD_")
            or key.startswith("DYLD")
            or key.startswith("GIT_CONFIG_KEY_")
            or key.startswith("GIT_CONFIG_VALUE_")
            or key in {
                "GIT_CONFIG_PARAMETERS", "GIT_EXEC_PATH", "GIT_EXTERNAL_DIFF", "GIT_PAGER",
                "GIT_SSH_COMMAND", "GIT_SSH", "GIT_ASKPASS", "SSH_ASKPASS",
            }
        ):
            env.pop(key, None)
    for key, value in dict(tweaks).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


async def manual_command_tool(plan: ManualCommandPlan, timeout: int | None = None) -> dict:
    """Execute an already validated plan without invoking a shell."""
    proc = await asyncio.create_subprocess_exec(
        *plan.argv,
        cwd=plan.cwd,
        env=_manual_environment(plan.env_tweaks),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    return await _communicate_process(proc, timeout)


async def _communicate_process(
    proc: asyncio.subprocess.Process,
    timeout: int | None,
    command: str | None = None,
) -> dict:
    output = b""
    full_path = None
    try:
        if timeout:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        else:
            out, _ = await proc.communicate()
        output += out or b""
    except asyncio.CancelledError:
        _kill_process_group(proc.pid)
        proc.kill()
        # Reap the process to avoid zombie/transport leaks.
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except Exception:
            pass
        await asyncio.sleep(0.1)
        exit_code = proc.returncode if proc.returncode is not None else -1
        if exit_code == 0:
            exit_code = -1
        return {
            "ok": False,
            "output": output.decode("utf-8", errors="ignore"),
            "exitCode": exit_code,
            "timedOut": False,
            "cancelled": True,
            "truncated": False,
            "fullscreen": False,
            "fullOutputPath": None,
            "content": [{"type": "text", "text": "(cancelled)"}],
            "details": None,
            "error": "(cancelled)",
            "errorType": "CancelledError",
        }
    except TimeoutError:
        _kill_process_group(proc.pid)
        proc.kill()
        timed_out = True
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=1)
            output += out or b""
        except TimeoutError:
            # Avoid hanging forever on buggy shell/process states.
            pass
        output += b"\n\nCommand timed out"
        if _BACKGROUND_JOB_RE.search(command or ""):
            output += (
                b"\n\n[This command backgrounded a child with '&' while its output stayed on the "
                b"pipe, so the shell call kept waiting and the timeout killed the whole process "
                b"group. Start long-running services with a tracked background launch instead.]"
            )
    else:
        timed_out = False

    text = output.decode("utf-8", errors="ignore")
    trunc = truncate_tail(text)
    fullscreen = _looks_fullscreen(text)
    shown = strip_ansi(trunc["content"]) or "(no output)"

    if fullscreen or trunc["truncated"]:
        with tempfile.NamedTemporaryFile(delete=False, prefix="one-bash-", suffix=".log", mode="w", encoding="utf-8") as f:
            f.write(text)
            full_path = f.name

    if fullscreen:
        shown = (
            "[Program requires an interactive terminal (TTY) - full-screen output is not shown here. "
            f"Raw output saved to: {full_path}. "
            "Run it in a real terminal or use batch mode (e.g. 'top -b -n 1').]"
        )
    elif trunc["truncated"]:
        shown += f"\n\n[Output truncated. Full output: {full_path}]"

    # A timeout must always return the structured result below (``timedOut``,
    # ``errorType``): callers and event consumers rely on it.  Some platforms
    # report a *positive* return code for the killed child (macOS observed 255,
    # Linux usually -9), so a bare ``returncode > 0`` check would convert the
    # timeout into a generic RuntimeError and lose the contract.
    if not timed_out and proc.returncode is not None and proc.returncode > 0:
        raise RuntimeError(shown + f"\n\nCommand exited with code {proc.returncode}")

    # Ensure exitCode is never None or zero for timeout/cancel; use actual return code or fallback.
    exit_code = proc.returncode
    if timed_out and (exit_code is None or exit_code == 0):
        exit_code = -1

    return {
        "ok": not timed_out,
        "output": text,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "cancelled": False,
        "truncated": trunc["truncated"],
        "fullscreen": fullscreen,
        "fullOutputPath": full_path,
        "content": [{"type": "text", "text": shown}],
        "details": {
            "truncation": trunc if trunc["truncated"] else None,
            "fullscreen": fullscreen,
            "fullOutputPath": full_path,
        },
        "error": "Command timed out" if timed_out else None,
        "errorType": "TimeoutError" if timed_out else None,
    }


def _kill_process_group(pid: int | None) -> None:
    """Kill the process group rooted at *pid* to reap shell children."""
    if pid is None:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
