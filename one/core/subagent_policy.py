"""Central SubagentPolicy admission guard shared by the DAG and spawn_subagent.

Three independent control axes stay separate:

* ``SubagentPolicy`` (this module) decides whether new subagent attempts may be
  admitted (``--no-subagents`` is a hard process capability ceiling).
* ``agent.autonomous`` decides whether an agent may ask the human through
  ``ask_user`` (Main Agent only; children are always autonomous).
* ``tools.approval`` independently gates tool calls and is inherited by
  children without being bypassed by autonomy or parent-input mediation.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

#: Stable typed error code returned when a new subagent may not be admitted.
SUBAGENTS_DISABLED = "subagents_disabled"


class SubagentPolicyError(RuntimeError):
    """New subagent work is not admitted by the effective SubagentPolicy."""

    code = SUBAGENTS_DISABLED

    def __init__(self, message: str, *, reason: str = SUBAGENTS_DISABLED) -> None:
        super().__init__(message)
        self.reason = reason
        self.error_type = SUBAGENTS_DISABLED


@dataclass(frozen=True, slots=True)
class SubagentPolicySnapshot:
    """Detached, bounded policy view for RPC/TUI/diagnostics."""

    effective_enabled: bool
    process_capability_enabled: bool
    settings_enabled: bool
    run_enabled: bool
    hard_disabled: bool
    paused_reason: str | None = None

    @property
    def source(self) -> str:
        if not self.process_capability_enabled:
            return "process_capability"
        if not self.run_enabled:
            return "run"
        if not self.settings_enabled:
            return "settings"
        return "enabled"

    def to_dict(self) -> dict[str, Any]:
        source = self.source
        return {
            "enabled": self.effective_enabled,
            "effectiveEnabled": self.effective_enabled,
            "processCapabilityEnabled": self.process_capability_enabled,
            "settingsEnabled": self.settings_enabled,
            "runEnabled": self.run_enabled,
            "hardDisabled": self.hard_disabled,
            "pausedReason": self.paused_reason,
            "dispatchPaused": self.paused_reason,
            "source": source,
        }


class SubagentPolicy:
    """Live admission guard bound to one AgentSession/settings manager.

    ``effective_enabled = process_capability_enabled and settings_enabled and
    run_enabled``.  ``settings_enabled`` is the existing ``subagents.enabled``
    session setting (there is no separate durable global policy layer).
    A hard ``--no-subagents`` session can never be raised by a run override
    or model decision.  Admission is a synchronous check; callers
    reserve a slot and mark the attempt in the same event-loop turn without an
    intervening ``await``, so an acknowledged OFF cannot be raced by a newly
    started child.
    """

    def __init__(
        self,
        *,
        hard_disabled: bool = False,
        settings_getter: Callable[[], bool] | None = None,
        run_getter: Callable[[], bool | None] | None = None,
        hard_getter: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hard_disabled = bool(hard_disabled)
        self._hard_getter = hard_getter
        self._settings_getter = settings_getter or (lambda: True)
        self._run_getter = run_getter or (lambda: None)
        self._clock = clock
        self._waiters: list[asyncio.Event] = []
        self._last_check: tuple[bool, bool, bool] | None = None

    @classmethod
    def from_session(cls, session: Any) -> SubagentPolicy:
        """Return the session's single shared live policy instance.

        ``AgentSession`` owns one policy object (so RPC/TUI toggles wake the
        scheduler waiters immediately); lightweight test doubles without it
        get a fresh guard reading the same live getters.  Descendant sessions
        resolve the run-scoped override and hard ceiling from the Main Agent
        root so a run-level OFF also pauses nested spawn_subagent calls.
        """
        existing = getattr(session, "_subagent_policy", None)
        if isinstance(existing, cls):
            return existing
        root: Any = session
        seen: set[int] = {id(root)}
        while getattr(root, "_parent_session_ref", None) is not None and id(root) not in seen:
            seen.add(id(root))
            root = root._parent_session_ref
        settings = getattr(session, "settings_manager", None)
        getter = getattr(settings, "get_subagents_enabled", None)
        root_run_getter = getattr(root, "get_run_subagents_enabled", None)
        session_run_getter = getattr(session, "get_run_subagents_enabled", None)

        def _run_enabled() -> bool | None:
            if callable(root_run_getter):
                value = root_run_getter()
                if value is not None:
                    return value
            if callable(session_run_getter) and session is not root:
                return session_run_getter()
            return None

        def _hard_disabled() -> bool:
            return bool(getattr(session, "_subagents_hard_disabled", False)
                        or getattr(root, "_subagents_hard_disabled", False))

        hard_attr = _hard_disabled()
        return cls(
            hard_disabled=hard_attr,
            hard_getter=_hard_disabled,
            settings_getter=(getter if callable(getter) else (lambda: True)),
            run_getter=_run_enabled,
        )

    def snapshot(self) -> SubagentPolicySnapshot:
        hard_disabled = bool(self._hard_disabled)
        if self._hard_getter is not None:
            try:
                hard_disabled = bool(self._hard_getter())
            except Exception:
                pass
        process_enabled = not hard_disabled
        try:
            settings_enabled = bool(self._settings_getter())
        except Exception:
            settings_enabled = False
        try:
            run_override = self._run_getter()
        except Exception:
            run_override = None
        run_enabled = True if run_override is None else bool(run_override)
        effective = process_enabled and settings_enabled and run_enabled
        paused: str | None = None
        if not effective:
            if not process_enabled:
                paused = SUBAGENTS_DISABLED
            elif not settings_enabled or not run_enabled:
                paused = SUBAGENTS_DISABLED
        return SubagentPolicySnapshot(
            effective_enabled=effective,
            process_capability_enabled=process_enabled,
            settings_enabled=settings_enabled,
            run_enabled=run_enabled,
            hard_disabled=not process_enabled,
            paused_reason=paused,
        )

    def is_enabled(self) -> bool:
        return self.snapshot().effective_enabled

    def paused_reason(self) -> str | None:
        return self.snapshot().paused_reason

    def require(self) -> None:
        snap = self.snapshot()
        if snap.effective_enabled:
            return
        if snap.hard_disabled:
            raise SubagentPolicyError(
                "Subagents are unavailable for this session because it was started with --no-subagents",
                reason=SUBAGENTS_DISABLED,
            )
        raise SubagentPolicyError(
            "Subagents disabled (enable with /subagents on or 'one config subagents.enabled true')",
            reason=SUBAGENTS_DISABLED,
        )

    def notify_changed(self) -> None:
        """Wake waiters after a policy toggle; never mutates the graph."""
        waiters, self._waiters = self._waiters, []
        for event in waiters:
            event.set()

    async def wait_for_change(self, *, timeout: float | None = None) -> bool:
        """Wait until policy changes or *timeout* elapses (polling fallback).

        The poll fallback catches settings mutations performed directly on the
        settings manager by existing TUI/RPC code paths, so an ON toggle always
        resumes a paused graph without any graph revision or attempt change.
        """
        initial = self.snapshot().effective_enabled
        if initial:
            # The caller may observe OFF just before an ON toggle lands; never
            # block forever when policy is already enabled again.
            return True
        event = asyncio.Event()
        self._waiters.append(event)
        deadline = None if timeout is None else self._clock() + max(0.0, timeout)
        try:
            while True:
                remaining = None if deadline is None else max(0.0, deadline - self._clock())
                wait_for = 0.05 if remaining is None else min(0.05, remaining)
                try:
                    await asyncio.wait_for(event.wait(), timeout=wait_for)
                except TimeoutError:
                    pass
                if event.is_set():
                    return True
                if self.snapshot().effective_enabled != initial:
                    return True
                if deadline is not None and self._clock() >= deadline:
                    return False
        finally:
            try:
                self._waiters.remove(event)
            except ValueError:
                pass


__all__ = [
    "SUBAGENTS_DISABLED", "SubagentPolicy", "SubagentPolicyError",
    "SubagentPolicySnapshot",
]
