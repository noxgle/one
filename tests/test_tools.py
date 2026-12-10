# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from one.tools.edit import edit_tool
from one.tools.find import find_tool
from one.tools.grep import grep_tool
from one.tools.ls import ls_tool
from one.tools.read import read_tool
from one.tools.write import write_tool


def test_write_and_read_basic(tmp_path: Path):
    write_tool(str(tmp_path), "a.txt", "line1\nline2\nline3")
    out = read_tool(str(tmp_path), "a.txt", offset=1, limit=2)
    assert "line1" in out["content"][0]["text"]
    assert "Use offset=3 to continue." in out["content"][0]["text"]


@pytest.mark.parametrize(("source", "expected"), [
    ("alpha\nbeta", "1: alpha\n2: beta"),
    ("alpha\n\n  beta\n", "1: alpha\n2: \n3:   beta\n4: "),
    ("żółć\n\t日本語", "1: żółć\n2: \t日本語"),
    ("", ""),
])
def test_read_numbers_lines_without_changing_file(tmp_path: Path, source: str, expected: str) -> None:
    target = tmp_path / "numbered.txt"
    target.write_text(source, encoding="utf-8")

    result = read_tool(str(tmp_path), target.name)

    assert result["content"][0]["text"] == expected
    assert result["details"]["truncation"] is None
    assert target.read_text(encoding="utf-8") == source


def test_read_range_keeps_original_line_numbers(tmp_path: Path) -> None:
    (tmp_path / "range.txt").write_text("one\ntwo\nthree\nfour", encoding="utf-8")

    result = read_tool(str(tmp_path), "range.txt", offset=2, limit=2)

    assert result["content"][0]["text"] == (
        "2: two\n3: three\n\n[1 more lines in file. Use offset=4 to continue.]"
    )
    assert read_tool(str(tmp_path), "range.txt", offset=4)["content"][0]["text"] == "4: four"


def test_read_numbered_truncation_and_continuation(tmp_path: Path) -> None:
    (tmp_path / "long.txt").write_text("\n".join(["x"] * 2003), encoding="utf-8")

    result = read_tool(str(tmp_path), "long.txt", offset=3)
    text = result["content"][0]["text"]

    assert text.startswith("3: x\n4: x\n")
    assert text.endswith("2002: x\n\n[Showing lines 3-2002 of 2003. Use offset=2003 to continue.]")
    assert result["details"]["truncation"]["outputLines"] == 2000
    assert read_tool(str(tmp_path), "long.txt", offset=2003)["content"][0]["text"] == "2003: x"


def test_read_byte_limit_counts_line_number_prefix(tmp_path: Path) -> None:
    from one.tools.common import DEFAULT_MAX_BYTES

    (tmp_path / "bytes.txt").write_text("x" * DEFAULT_MAX_BYTES, encoding="utf-8")

    result = read_tool(str(tmp_path), "bytes.txt")
    truncation = result["details"]["truncation"]

    assert truncation["truncatedBy"] == "bytes"
    assert truncation["content"] == "1: " + "x" * (DEFAULT_MAX_BYTES - 3)
    assert truncation["outputBytes"] == DEFAULT_MAX_BYTES


def test_quoted_posix_heredoc_preserves_literal_shell_characters(tmp_path: Path) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash is unavailable")
    target = tmp_path / "literal.txt"
    body = "dollar=$HOME backtick=`uname` slash=\\ keep\n"
    command = "cat <<'ONE_LITERAL' > \"$1\"\n" + body + "ONE_LITERAL\n"

    subprocess.run(["bash", "-c", command, "--", str(target)], check=True)

    assert target.read_text(encoding="utf-8") == body


def test_read_errors_and_truncation(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        read_tool(str(tmp_path), "missing.txt")

    # 2001 lines should trigger head truncation (default max lines = 2000).
    many_lines = "\n".join(f"line-{i}" for i in range(1, 2002))
    write_tool(str(tmp_path), "big.txt", many_lines)
    out = read_tool(str(tmp_path), "big.txt")
    text = out["content"][0]["text"]
    assert "Use offset=2001 to continue." in text
    assert out["details"]["truncation"] is not None

    with pytest.raises(ValueError):
        read_tool(str(tmp_path), "big.txt", offset=99999)


def test_edit_success_and_errors(tmp_path: Path):
    write_tool(str(tmp_path), "a.txt", "line1\nline2\nline3")

    edit_tool(str(tmp_path), "a.txt", [{"oldText": "line2", "newText": "LINE2"}])
    after = read_tool(str(tmp_path), "a.txt")
    assert "LINE2" in after["content"][0]["text"]
    assert "line2" not in after["content"][0]["text"]

    with pytest.raises(ValueError):
        edit_tool(str(tmp_path), "a.txt", [])

    with pytest.raises(FileNotFoundError):
        edit_tool(str(tmp_path), "missing.txt", [{"oldText": "x", "newText": "y"}])

    # Non-unique oldText should fail.
    write_tool(str(tmp_path), "dupe.txt", "x\nx\n")
    with pytest.raises(ValueError):
        edit_tool(str(tmp_path), "dupe.txt", [{"oldText": "x", "newText": "y"}])

    # Missing oldText should fail.
    with pytest.raises(ValueError):
        edit_tool(str(tmp_path), "a.txt", [{"oldText": "does-not-exist", "newText": "X"}])


def test_edit_with_oldString_newString_keys(tmp_path: Path):
    """The documented schema uses oldString/newString keys."""
    write_tool(str(tmp_path), "a.txt", "hello world\n")
    edit_tool(str(tmp_path), "a.txt", [{"oldString": "hello", "newString": "goodbye"}])
    after = read_tool(str(tmp_path), "a.txt")
    assert "goodbye" in after["content"][0]["text"]
    assert "hello" not in after["content"][0]["text"]


@pytest.mark.parametrize("old_key,new_key", [("oldString", "newString"), ("oldText", "newText")])
def test_edit_empty_replacement_deletes_only_matched_block(
    tmp_path: Path, old_key: str, new_key: str,
) -> None:
    target = tmp_path / "a.txt"
    target.write_text("keep\nremove\nkeep again\n", encoding="utf-8")

    result = edit_tool(str(tmp_path), "a.txt", [{old_key: "remove\n", new_key: ""}])

    assert target.read_text(encoding="utf-8") == "keep\nkeep again\n"
    assert "-remove" in result["details"]["diff"]


@pytest.mark.parametrize("old", ["", None, 4])
def test_edit_rejects_empty_or_invalid_old_text(tmp_path: Path, old: object) -> None:
    target = tmp_path / "a.txt"
    target.write_text("keep\n", encoding="utf-8")

    with pytest.raises(ValueError):
        edit_tool(str(tmp_path), "a.txt", [{"oldString": old, "newString": ""}])  # type: ignore[list-item]

    assert target.read_text(encoding="utf-8") == "keep\n"


def test_edit_multi_collision_no_sequential_corruption(tmp_path: Path):
    """When an earlier replacement creates text matching a later oldText, the later
    edit must still match the ORIGINAL text, not the mutated intermediate result.

    File: "foo\\nbar\\n"
    Edit 1: foo -> bar X
    Edit 2: bar -> Y

    Correct result: "bar X\\nY\\n"  (bar on line 2 replaced in original)
    Broken result:  "Y X\\nbar\\n"  (sequential replace hits the bar inside 'bar X')
    """
    write_tool(str(tmp_path), "a.txt", "foo\nbar\n")
    edits = [
        {"oldString": "foo", "newString": "bar X"},
        {"oldString": "bar", "newString": "Y"},
    ]
    edit_tool(str(tmp_path), "a.txt", edits)
    after = read_tool(str(tmp_path), "a.txt")
    assert after["content"][0]["text"] == "1: bar X\n2: Y\n3: "


def test_edit_missing_keys_raises_value_error(tmp_path: Path):
    """An edit dict without oldString/oldText or newString/newText must raise ValueError."""
    write_tool(str(tmp_path), "a.txt", "hello\n")
    with pytest.raises(ValueError) as excinfo:
        edit_tool(str(tmp_path), "a.txt", [{"path": "a.txt", "content": "nope"}])
    assert "oldString" in str(excinfo.value)
    assert "oldText" in str(excinfo.value)


def test_find_grep_ls_basic(tmp_path: Path):
    (tmp_path / "x.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "y.txt").write_text("hello world\n", encoding="utf-8")

    assert "x.py" in find_tool(str(tmp_path), "*.py")["content"][0]["text"]
    assert "hello world" in grep_tool(str(tmp_path), "hello")["content"][0]["text"]
    assert "x.py" in ls_tool(str(tmp_path))["content"][0]["text"]


def test_find_grep_ls_errors_and_empty(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        find_tool(str(tmp_path), "*.py", "missing")

    with pytest.raises(FileNotFoundError):
        grep_tool(str(tmp_path), "hello", "missing")

    with pytest.raises(FileNotFoundError):
        ls_tool(str(tmp_path), "missing")

    (tmp_path / "nested").mkdir()
    no_files = find_tool(str(tmp_path), "*.doesnotexist")["content"][0]["text"]
    assert no_files == "No files found"

    no_matches = grep_tool(str(tmp_path), "definitely-no-match")["content"][0]["text"]
    assert no_matches == "No matches"

    file_path = tmp_path / "single.txt"
    file_path.write_text("content", encoding="utf-8")
    ls_file = ls_tool(str(tmp_path), "single.txt")["content"][0]["text"]
    assert ls_file.endswith("single.txt")


def test_bash_tool_success(tmp_path: Path):
    import asyncio

    from one.tools.bash import bash_tool

    result = asyncio.run(bash_tool(str(tmp_path), "echo hello"))
    assert "hello" in result["content"][0]["text"]
    assert result["exitCode"] == 0
    assert result["ok"] is True
    assert result["timedOut"] is False
    assert result["cancelled"] is False
    assert result["truncated"] is False


def test_bash_tool_nonzero_exit_raises(tmp_path: Path):
    import asyncio

    from one.tools.bash import bash_tool

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(bash_tool(str(tmp_path), "echo bad && exit 7", timeout=2))
    msg = str(exc.value)
    assert "bad" in msg or "timed out" in msg.lower()
    assert "Command exited with code" in msg


# ---------------------------------------------------------------------------
# Helpers for agent-based tests
# ---------------------------------------------------------------------------


class _Loader:
    """Minimal resource_loader stub used by _mk_agent."""

    def get_system_prompt(self, selected_tools=None) -> str:
        return "test"


def _mk_agent(tmp_path: Path, settings_override: dict[str, Any] | None = None) -> Any:
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(settings_override or {"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    return AgentSession(session, settings, registry, _Loader(), model, "medium")


def test_bash_tool_stdin_not_tty(tmp_path: Path):
    """Child processes must not inherit the app's terminal (avoids `top`-style hangs)."""
    import asyncio

    from one.tools.bash import bash_tool

    result = asyncio.run(bash_tool(str(tmp_path), "test -t 0; echo exit=$?"))
    assert "exit=1" in result["output"] or result["exitCode"] == 1


def test_bash_tool_cancel_kills_child(tmp_path: Path):
    import asyncio

    from one.tools.bash import bash_tool

    async def scenario():
        task = asyncio.create_task(bash_tool(str(tmp_path), "sleep 1000"))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        proc = await asyncio.create_subprocess_shell(
            "pgrep -f '[s]leep 1000' || true",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return out.decode(errors="ignore").strip()

    leftover = asyncio.run(scenario())
    assert leftover == ""


@pytest.mark.asyncio
async def test_execute_bash_default_timeout(tmp_path: Path):
    """execute_bash applies the configured tool timeout (default 30s) instead of hanging forever."""
    agent = _mk_agent(tmp_path, settings_override={"tools": {"maxSteps": 4, "timeoutSec": 2}})
    result = await agent.execute_bash("sleep 30")
    assert result["ok"] is False
    assert result["timedOut"] is True
    assert result["errorType"] == "TimeoutError"
    assert result["exitCode"] != 0
    assert "timed out" in result["output"].lower()
    # The sleep process must be gone.
    proc = await asyncio.create_subprocess_shell(
        "pgrep -f '[s]leep 30' || true",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    assert out.decode(errors="ignore").strip() == ""


@pytest.mark.asyncio
async def test_execute_tui_command_validates_before_spawn_and_uses_argv_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _mk_agent(tmp_path)
    monkeypatch.setattr("one.core.manual_command_policy._resolve_system_executable", lambda name: f"/usr/bin/{name}")
    calls: list[tuple[Any, Any]] = []

    async def fake_manual(plan, timeout=None):
        calls.append((plan, timeout))
        return {"ok": True, "output": "pwd", "exitCode": 0, "content": [{"type": "text", "text": "pwd"}]}

    monkeypatch.setattr("one.tools.bash.manual_command_tool", fake_manual)
    result = await agent.execute_tui_command("pwd")
    assert result["ok"] is True
    assert calls and calls[0][0].argv == ("/usr/bin/pwd",)
    before = len(agent.messages)
    with pytest.raises(ValueError, match="denied"):
        await agent.execute_tui_command("rm -rf .")
    assert len(agent.messages) == before


@pytest.mark.asyncio
async def test_execute_tui_command_rejects_shell_prefix(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, settings_override={"shellCommandPrefix": "source unsafe"})
    with pytest.raises(ValueError, match="shellCommandPrefix"):
        await agent.execute_tui_command("pwd")


@pytest.mark.asyncio
async def test_manual_command_tool_uses_exec_with_sanitized_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one.core.manual_command_policy import ManualCommandPlan
    from one.tools.bash import manual_command_tool

    class _Process:
        pid = 123
        returncode = 0

        async def communicate(self):
            return b"ok\n", None

    create_exec = AsyncMock(return_value=_Process())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(side_effect=AssertionError("shell must not run")))
    monkeypatch.setenv("LD_PRELOAD", "bad")
    plan = ManualCommandPlan("/usr/bin/pwd", ("/usr/bin/pwd",), str(tmp_path), {"PATH": "/usr/bin:/bin"})
    result = await manual_command_tool(plan, timeout=3)
    assert result["ok"] is True
    assert create_exec.await_args is not None
    args, kwargs = create_exec.await_args
    assert args == ("/usr/bin/pwd",)
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stdin"] is asyncio.subprocess.DEVNULL
    assert kwargs["stdout"] is asyncio.subprocess.PIPE
    assert kwargs["start_new_session"] is True
    assert kwargs["env"]["PATH"] == "/usr/bin:/bin"
    assert "LD_PRELOAD" not in kwargs["env"]


@pytest.mark.asyncio
async def test_manual_command_tool_preserves_positive_exit_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one.core.manual_command_policy import ManualCommandPlan
    from one.tools.bash import manual_command_tool

    class _Process:
        pid = 123
        returncode = 2

        async def communicate(self):
            return b"failed", None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_Process()))
    plan = ManualCommandPlan("/usr/bin/pwd", ("/usr/bin/pwd",), str(tmp_path), {"PATH": "/usr/bin:/bin"})
    with pytest.raises(RuntimeError, match="code 2"):
        await manual_command_tool(plan)


@pytest.mark.asyncio
async def test_manual_command_tool_timeout_and_cancellation_kill_and_reap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one.core.manual_command_policy import ManualCommandPlan
    from one.tools.bash import manual_command_tool

    class _TimeoutProcess:
        pid = 123
        returncode = None

        def __init__(self) -> None:
            self.killed = False
            self.waited = False

        async def communicate(self):
            raise TimeoutError

        def kill(self):
            self.killed = True

        async def wait(self):
            self.waited = True

    proc = _TimeoutProcess()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr("one.tools.bash._kill_process_group", lambda pid: None)
    plan = ManualCommandPlan("/usr/bin/pwd", ("/usr/bin/pwd",), str(tmp_path), {"PATH": "/usr/bin:/bin"})
    result = await manual_command_tool(plan, timeout=1)
    assert result["timedOut"] is True
    assert proc.killed is True

    class _CancelledProcess(_TimeoutProcess):
        async def communicate(self):
            raise asyncio.CancelledError

    cancelled = _CancelledProcess()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=cancelled))
    result = await manual_command_tool(plan, timeout=1)
    assert result["cancelled"] is True
    assert cancelled.killed is True and cancelled.waited is True


@pytest.mark.asyncio
async def test_abort_kills_active_bash(tmp_path: Path):
    """abort() must cancel an in-flight /bash command (Ctrl+C in TUI)."""
    agent = _mk_agent(tmp_path)
    task = asyncio.create_task(agent.execute_bash("sleep 1000"))
    await asyncio.sleep(0.2)
    await agent.abort()
    # execute_bash must return the structured cancellation dict from bash_tool — do not silently pass on CancelledError.
    result = await asyncio.wait_for(task, timeout=5)
    assert isinstance(result, dict)
    assert result.get("ok") is False
    assert result.get("timedOut") is False
    assert result.get("cancelled") is True
    assert result.get("errorType") == "CancelledError"
    exit_code = result.get("exitCode")
    assert exit_code is not None and exit_code != 0
    proc = await asyncio.create_subprocess_shell(
        "pgrep -f '[s]leep 1000' || true",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    assert out.decode(errors="ignore").strip() == ""


@pytest.mark.asyncio
async def test_abort_kills_bash_running_via_tool_loop(tmp_path: Path):
    """abort() must kill a bash subprocess launched through the agent's tool loop (Ctrl+C in TUI)."""
    agent = _mk_agent(tmp_path, settings_override={"retry": {"enabled": False}})

    class _ToolCallProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, api_key, model, messages, thinking_level, headers=None, on_delta=None, on_thinking_delta=None, max_tokens=None, images=None, storage_dir=""):
            from one.providers.base import ChatResult

            self.calls += 1
            if self.calls == 1:
                return ChatResult(
                    text='{"tool":"bash","args":{"command":"sleep 1000"}}',
                    raw={},
                    usage={},
                    stop_reason="tool_call",
                )
            return ChatResult(text="DONE", raw={}, usage={}, stop_reason="stop")

    agent.providers = {"openai": _ToolCallProvider()}
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    task = asyncio.create_task(agent.prompt("run sleep"))
    await asyncio.sleep(0.3)  # let the bash subprocess start
    await agent.abort()
    await task

    # The sleep subprocess must have been killed.
    proc = await asyncio.create_subprocess_shell(
        "pgrep -f '[s]leep 1000' || true",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    assert out.decode(errors="ignore").strip() == ""

    turn_end = [e for e in events if e.get("type") == "turn_end"]
    assert turn_end
    assert turn_end[-1]["aborted"] is True
    assert turn_end[-1]["reason"] == "abort"

    # Bash tool_call_end: ok:false, aborted:true, result.cancelled:true, result.timedOut:false, no timeout classification
    tool_call_ends = [e for e in events if e.get("type") == "tool_call_end"]
    bash_end = next((e for e in tool_call_ends if e.get("tool") == "bash"), None)
    assert bash_end is not None
    assert bash_end["ok"] is False
    assert bash_end.get("aborted") is True
    result = bash_end["result"]
    assert result["cancelled"] is True
    assert result["timedOut"] is False
    # No timeout classification: errorType must not be TimeoutError
    assert result.get("errorType") != "TimeoutError"


def test_bash_tool_fullscreen_flagged_and_hinted(tmp_path: Path):
    """Curses full-screen output must be replaced by a TTY hint, raw output kept in a log file."""
    import asyncio

    from one.tools.bash import bash_tool

    cmd = (
        "python3 -c "
        "'import sys;sys.stdout.write(chr(27)+\"[?1049h\"+\"hi\"+chr(27)+\"[?1049l\");'"
    )
    result = asyncio.run(bash_tool(str(tmp_path), cmd))
    shown = result["content"][0]["text"]
    assert result["fullscreen"] is True
    assert result["details"]["fullscreen"] is True
    assert "TTY" in shown
    assert "top -b -n 1" in shown
    assert "\x1b" not in shown
    assert "\x1b[?1049h" in result["output"]  # raw kept
    assert result["fullOutputPath"] is not None
    raw = Path(result["fullOutputPath"]).read_text(encoding="utf-8")
    assert "\x1b[?1049h" in raw and "hi" in raw
    # raw log should be outside the repo, in the temp dir of the OS
    assert "one-bash-" in result["fullOutputPath"]


def test_bash_tool_short_colored_output_not_fullscreen(tmp_path: Path):
    """Short colored output (SGR only) must NOT be flagged as full-screen."""
    import asyncio

    from one.tools.bash import bash_tool

    cmd = "python3 -c 'import sys;sys.stdout.write(chr(27)+\"[31mred\"+chr(27)+\"[0m\");'"
    result = asyncio.run(bash_tool(str(tmp_path), cmd))
    assert result["fullscreen"] is False
    assert result["content"][0]["text"] == "red"
    assert "\x1b" not in result["content"][0]["text"]
    assert "\x1b[31m" in result["output"]
    assert result["fullOutputPath"] is None


def test_bash_tool_cursor_control_flagged_fullscreen(tmp_path: Path):
    """Cursor-control sequences (clear screen / home) indicate a full-screen app."""
    import asyncio

    from one.tools.bash import bash_tool

    cmd = "python3 -c 'import sys;sys.stdout.write(chr(27)+\"[2J\"+chr(27)+\"[H\"+\"hello\");'"
    result = asyncio.run(bash_tool(str(tmp_path), cmd))
    assert result["fullscreen"] is True
    shown = result["content"][0]["text"]
    assert "TTY" in shown
    assert "\x1b" not in shown
    assert "\x1b[2J" in result["output"]
    assert result["fullOutputPath"] is not None


def test_bash_tool_batch_mode_not_flagged(tmp_path: Path):
    import asyncio

    from one.tools.bash import bash_tool

    cmd = "command -v top >/dev/null 2>&1 && top -b -n 1 | head -5 || echo no-top"
    result = asyncio.run(bash_tool(str(tmp_path), cmd))
    assert result["fullscreen"] is False
    assert result["content"][0]["text"].strip() != ""
    assert "\x1b" not in result["content"][0]["text"]


def test_sanitize_display_text_fullscreen_dump_sanitized():
    """htop-style raw dump: no control chars survive, box drawing preserved."""
    from one.tools.common import sanitize_display_text

    dump = "\x1b[?1049h\x1b[H\x1b[2J" + "PID\x1b[12;34H USER\x1b[1;1H" + "\u2502\u2500\u251c" + "\x9e\x1b[?25l" + "done"
    clean = sanitize_display_text(dump)
    assert "\x1b" not in clean
    assert not any(ord(c) < 0x20 and c not in "\t\n" for c in clean)
    assert not any(0x7F <= ord(c) <= 0x9F for c in clean)
    assert "PID" in clean and "done" in clean
    assert "\u2502" in clean and "\u2500" in clean
    assert "\ufffd" in clean  # the C1 byte was replaced


def test_plan_tool_normalizes_structured_steps() -> None:
    from one.tools.plan import plan_tool

    result = plan_tool([
        {"step": " read file ", "status": "pending"},
        {"step": "edit content", "status": "in_progress"},
        {"step": "verify", "status": "completed"},
        {"step": "await input", "status": "blocked"},
    ])
    assert result["ok"] is True
    assert "Plan stored" in result["result"]
    assert result["plan"] == [
        {"step": "read file", "status": "pending"},
        {"step": "edit content", "status": "in_progress"},
        {"step": "verify", "status": "completed"},
        {"step": "await input", "status": "blocked"},
    ]


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        ([], "at least one step"),
        ([{"step": "", "status": "pending"}], r"plan\[0\]\.step"),
        ([{"step": "one", "status": "unknown"}], r"plan\[0\]\.status"),
        ([{"step": "one", "status": "in_progress"}, {"step": "two", "status": "in_progress"}], "at most one"),
        ("legacy text", "must be a list"),
    ],
)
def test_plan_tool_rejects_invalid_payloads(plan: object, message: str) -> None:
    from one.tools.plan import plan_tool

    with pytest.raises(ValueError, match=message):
        plan_tool(plan)


def test_sanitize_display_text_plain_and_safe_controls_passthrough():
    from one.tools.common import sanitize_display_text

    assert sanitize_display_text("hello world") == "hello world"
    assert sanitize_display_text("a\tb\nc") == "a\tb\nc"


def test_sanitize_display_text_normalizes_carriage_returns_and_stray_esc():
    from one.tools.common import sanitize_display_text

    assert sanitize_display_text("a\r\nb\rc") == "a\nb\nc"
    assert "\r" not in sanitize_display_text("x\ry")
    # stray ESC is stripped by strip_ansi (called first), so no ESC survives
    assert "\x1b" not in sanitize_display_text("pre\x1bpost")
    # strip_ansi removes it, so sanitize_display_text sees "prepost" — clean
    assert sanitize_display_text("pre\x1bpost") == "prepost"


def test_edit_path_inside_edits_recovered(tmp_path: Path):
    """When the model puts 'path' inside edits[0] instead of top-level, recover it."""
    write_tool(str(tmp_path), "a.txt", "hello world\n")
    result = edit_tool(str(tmp_path), "", [{"oldString": "hello", "newString": "goodbye", "path": "a.txt"}])
    assert "Successfully replaced 1 block" in result["content"][0]["text"]
    after = read_tool(str(tmp_path), "a.txt")
    assert "goodbye" in after["content"][0]["text"]
    assert "hello" not in after["content"][0]["text"]


def test_edit_missing_path_raises(tmp_path: Path):
    """When path is empty AND no path inside edits[0], raise ValueError about top-level."""
    write_tool(str(tmp_path), "a.txt", "hello\n")
    with pytest.raises(ValueError, match="top-level"):
        edit_tool(str(tmp_path), "", [{"oldString": "hello", "newString": "goodbye"}])


def test_edit_edits_not_list_raises(tmp_path: Path):
    """When edits is passed as a dict instead of a list, raise ValueError about list."""
    write_tool(str(tmp_path), "a.txt", "hello\n")
    with pytest.raises(ValueError, match="list"):
        edit_tool(str(tmp_path), "a.txt", {"oldString": "x", "newString": "y"})


@pytest.mark.asyncio
async def test_bash_tool_timeout_exitCode_never_none_or_zero(tmp_path: Path):
    """After kill/communicate the exitCode must be a negative return code or -1 fallback — never None or zero."""
    from one.tools.bash import bash_tool

    result = await bash_tool(str(tmp_path), "sleep 100", timeout=0.05)
    assert result["ok"] is False
    assert result["timedOut"] is True
    assert result["errorType"] == "TimeoutError"
    exit_code = result["exitCode"]
    assert exit_code is not None, "timeout exitCode must never be None"
    assert exit_code != 0, "timeout exitCode must never be zero"
    assert isinstance(exit_code, int), "exitCode must be int"


@pytest.mark.asyncio
async def test_bash_tool_cancel_returns_structured_result(tmp_path: Path):
    """bash_tool catches CancelledError and returns structured result (not raising)."""
    from one.tools.bash import bash_tool

    async def run_with_cancel():
        task = asyncio.create_task(bash_tool(str(tmp_path), "sleep 100"))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            # If bash_tool re-raises, we catch here
            return None

    result = await run_with_cancel()
    # bash_tool should catch CancelledError and return a structured dict
    assert result is not None
    assert isinstance(result, dict)
    assert result.get("ok") is False
    assert result.get("timedOut") is False
    assert result.get("cancelled") is True
    assert result.get("errorType") == "CancelledError"
    exit_code = result.get("exitCode")
    assert exit_code is not None
    assert exit_code != 0

def test_every_builtin_native_tool_has_a_meaningful_json_schema() -> None:
    """Native providers must never receive the old empty placeholder schema."""
    from one.tools.index import all_tools, native_tool_definitions

    definitions = native_tool_definitions(list(all_tools))
    assert {definition["name"] for definition in definitions} == set(all_tools)
    for definition in definitions:
        schema = definition["parameters"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema.get("properties"), definition["name"]
    write = next(definition for definition in definitions if definition["name"] == "write")
    # ``write`` advertises the optional progress handoff; its stored execution
    # contract still has only path/content.
    assert set(write["parameters"]["properties"]) == {"path", "content", "progress_summary"}
    assert write["parameters"]["required"] == ["path", "content"]
    assert write["parameters"]["additionalProperties"] is False
    assert all_tools["write"].schema["properties"].keys() == {"path", "content"}
    assert "content:'' deliberately empties" in write["description"]
    read = next(definition for definition in definitions if definition["name"] == "read")
    assert "absolute or workspace-relative" in read["description"]
    assert "1-based starting line" in read["description"]
    assert "maximum lines" in read["description"]
    assert "Output may be bounded or truncated" in read["description"]
    assert "separate read_image tool instead for image files" in read["description"]
    ask_user = next(definition for definition in definitions if definition["name"] == "ask_user")
    finish = next(definition for definition in definitions if definition["name"] == "finish")
    spawn_subagent = next(definition for definition in definitions if definition["name"] == "spawn_subagent")
    assert "continue the same task" in ask_user["description"]
    assert "materially ambiguous requirements" in ask_user["description"]
    assert "do not use finish to ask for missing information" in finish["description"]
    assert "For smaller/less capable models, prefer one child with exactly one non-empty 'task' string." in spawn_subagent["description"]
    assert "Use non-empty 'tasks' (list[str]) only when multiple independent parallel subtasks are explicitly requested." in spawn_subagent["description"]
    assert "Provide exactly one of 'task' or 'tasks'; never both." in spawn_subagent["description"]
    assert '{"task":"inspect X"}' in spawn_subagent["description"]
    assert '{"tasks":["inspect X","inspect Y"]}' in spawn_subagent["description"]
    assert spawn_subagent["parameters"]["oneOf"] == [{"required": ["task"]}, {"required": ["tasks"]}]
