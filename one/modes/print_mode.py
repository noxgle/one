# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import sys
from typing import Any

from one.core.sdk import run_tree_page


async def run_print_mode(runtime_host: Any, options: dict[str, Any]) -> int:
    session = runtime_host.session
    approval_armed = bool(getattr(session, "tool_approval_enabled", False))
    if not approval_armed:
        getter = getattr(getattr(session, "settings_manager", None), "get_tool_approval", None)
        if callable(getter) and bool(getter()):
            # Honour configured approval even when the session was built before
            # the axis was derived: arm it explicitly, then install the
            # fail-closed transport below.
            setter = getattr(session, "set_tool_approval_enabled", None)
            if callable(setter):
                setter(True, reason="Tool approval disabled")
            approval_armed = bool(getattr(session, "tool_approval_enabled", False))
    # Text/JSON have no interactive approval channel.  Fail closed: if the
    # approval axis is enabled, every gated call is rejected with an
    # actionable message instead of silently executing.  This transport is
    # separate from agent autonomy and never answers ask_user.
    if approval_armed:
        async def deny(tool_name: str, _args: dict[str, Any]) -> tuple[bool, str]:
            return (
                False,
                f"Tool approval is enabled but {options.get('mode', 'text')!r} mode has no approval "
                "channel; rerun in the TUI, RPC, or `one run` with terminal stdin",
            )

        session.bind_approval_callback(deny)
    # Text/JSON have no answer channel either.  A non-autonomous session must
    # not advertise ask_user and then block forever; fail before prompting.
    if not bool(getattr(session, "agent_autonomous", True)):
        print(
            "Questions are enabled (agent.autonomous=false) but print/JSON mode has no answer "
            "channel; use the TUI, RPC, or `one run --answer-file`.",
            file=sys.stderr,
        )
        return 2
    images = options.get("images")
    initial = options.get("initialMessage")
    first = True
    if initial:
        await session.prompt(initial, images=images)
        first = False
        images = None  # only on first prompt

    for msg in options.get("messages", []):
        if first:
            await session.prompt(msg, images=images)
            first = False
            images = None
        else:
            await session.prompt(msg)

    # If no text was provided and only images were given, fail rather than
    # silently returning success with empty output.
    if not initial and not options.get("messages"):
        if images:
            print("Error: print mode requires at least one text message", flush=True)
            return 1

    if options.get("mode") == "json":
        import json

        print(json.dumps({"messages": session.messages, "run": run_tree_page(session, limit=1)}, ensure_ascii=False))
    else:
        last = session.get_last_assistant_text()
        if last:
            print(last)
    last_message = next(
        (message for message in reversed(session.messages) if message.get("role") == "assistant"),
        {},
    )
    return 1 if last_message.get("errorType") == "invalid_tool_call" else 0
