# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import time


class ActivityWatchdog:
    """Cancellation-safe lifecycle watchdog; activity values never contain output."""

    def __init__(self, idle_timeout: float, max_duration: float) -> None:
        self.idle_timeout = max(0.0, idle_timeout)
        self.max_duration = max(0.0, max_duration)
        self.started_at = time.monotonic()
        self.last_activity_at = self.started_at
        self.last_activity_kind = "started"
        self._active_operations = 0
        self._waiting_for_parent_input = False
        self._waiting_for_parent_waits = 0
        self._wait_started_at = self.started_at
        #: While awaiting parent mediation the absolute cap is lifted by
        #: default: the wait is an operator/agent decision, and the outer task
        #: graph deadline remains authoritative.  A bounded explicit wait can
        #: supply its own ``max_duration_override``.
        self._max_duration_override: float | None = None
        self._operation_started_at = self.started_at
        self._changed = asyncio.Event()

    def touch(self, kind: str) -> None:
        self.last_activity_at = time.monotonic()
        self.last_activity_kind = kind
        self._changed.set()

    def begin_waiting(self, kind: str = "parent_input", *,
                      max_duration_override: float | None = None) -> None:
        """Mark a human/parent-input wait as non-idle activity.

        Does not cancel the absolute cap for normal operation: only overrides
        it for the duration of this wait when requested.  Idle expiry is
        suspended wholly while the explicit wait is active.
        """
        if self._waiting_for_parent_waits == 0:
            self._wait_started_at = time.monotonic()
        self._waiting_for_parent_waits += 1
        self._waiting_for_parent_input = True
        if max_duration_override is not None:
            self._max_duration_override = max_duration_override
        self.touch(kind)

    def end_waiting(self, kind: str = "parent_input") -> None:
        self._waiting_for_parent_waits = max(0, self._waiting_for_parent_waits - 1)
        if self._waiting_for_parent_waits == 0:
            # A parent-input wait is coordination, not elapsed immutable work:
            # do not let the lifetime cap or an active operation's idle anchor
            # expire immediately when the answer arrives.
            waited = max(0.0, time.monotonic() - self._wait_started_at)
            self.started_at += waited
            if self._active_operations > 0:
                self._operation_started_at += waited
            self._waiting_for_parent_input = False
            self._max_duration_override = None
        self.touch(kind)

    def begin_operation(self, kind: str) -> None:
        if self._active_operations == 0:
            # The outermost operation start is the only idle anchor while
            # operations are active; nested activity cannot extend it.
            self._operation_started_at = time.monotonic()
        self._active_operations += 1
        self.touch(kind)

    def end_operation(self, kind: str) -> None:
        self._active_operations = max(0, self._active_operations - 1)
        self.touch(kind)

    async def wait_for_expiry(self) -> str:
        """Wait for ``idle`` or ``max_duration`` without creating child tasks."""
        while True:
            # Clear before reading the timestamps.  An activity notification after
            # this point either updates the deadline we calculate below or leaves
            # the event set, so it cannot be lost by a later clear().
            self._changed.clear()
            now = time.monotonic()
            if self._waiting_for_parent_input:
                # A parent-input wait is explicitly not idle; only a caller
                # supplied override can bound it.  The graph/run deadline and
                # explicit abort remain separate outer controls.
                override = self._max_duration_override
                max_remaining = None if not override else max(0.0, override - (now - self._wait_started_at))
                if max_remaining is not None and max_remaining <= 0:
                    return "max_duration"
                waits = [max_remaining] if max_remaining is not None else []
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=min(waits) if waits else None)
                except TimeoutError:
                    pass
                continue
            max_remaining = self.max_duration - (now - self.started_at) if self.max_duration else None
            if max_remaining is not None and max_remaining <= 0:
                return "max_duration"
            # Bounded operations are governed by their own timeouts, but an
            # active operation suspends the idle clock only for at most
            # ``idle_timeout``.  A tool that blocks longer than the idle budget
            # still expires the idle watchdog; max duration always wins on its
            # own absolute deadline.
            idle_remaining = None
            if self.idle_timeout:
                anchor = self._operation_started_at if self._active_operations else self.last_activity_at
                idle_remaining = self.idle_timeout - (now - anchor)
                if idle_remaining <= 0:
                    return "idle"
            waits = [value for value in (max_remaining, idle_remaining) if value is not None]
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=min(waits) if waits else None)
            except TimeoutError:
                pass
