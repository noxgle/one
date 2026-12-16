# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from one.core import activity_watchdog
from one.core.activity_watchdog import ActivityWatchdog


class _TouchBeforeClearEvent:
    """Event that models activity arriving immediately before clear()."""

    def __init__(self, watchdog: ActivityWatchdog) -> None:
        self._event = asyncio.Event()
        self._watchdog = watchdog

    def clear(self) -> None:
        self._watchdog.touch("provider_delta")
        self._event.clear()

    def set(self) -> None:
        self._event.set()

    async def wait(self) -> None:
        await self._event.wait()


@pytest.mark.asyncio
async def test_wait_for_expiry_recalculates_deadline_after_event_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    """Activity immediately before clear must not leave a stale idle deadline."""
    clock = iter((0.0, 5.0, 5.0))
    monkeypatch.setattr(activity_watchdog, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    watchdog = ActivityWatchdog(idle_timeout=10, max_duration=0)
    watchdog._changed = _TouchBeforeClearEvent(watchdog)  # type: ignore[assignment]
    timeouts: list[float | None] = []

    async def stop_after_recording(waiter: object, *, timeout: float | None = None) -> None:
        timeouts.append(timeout)
        if hasattr(waiter, "close"):
            waiter.close()  # type: ignore[union-attr]
        raise asyncio.CancelledError

    monkeypatch.setattr(activity_watchdog, "asyncio", SimpleNamespace(wait_for=stop_after_recording))

    with pytest.raises(asyncio.CancelledError):
        await watchdog.wait_for_expiry()

    assert timeouts == [10.0]


@pytest.mark.asyncio
async def test_active_operation_suspends_idle_only_for_the_idle_budget() -> None:
    """A tool that blocks longer than the idle budget still expires the idle watchdog."""
    watchdog = ActivityWatchdog(idle_timeout=0.2, max_duration=0)
    watchdog.begin_operation("tool_started")

    async def keep_touching() -> None:
        # Streaming/tool activity keeps reporting while the operation is active.
        for _ in range(20):
            await asyncio.sleep(0.02)
            watchdog.touch("provider_delta")

    ticker = asyncio.create_task(keep_touching())
    try:
        start = time.monotonic()
        kind = await asyncio.wait_for(watchdog.wait_for_expiry(), timeout=5)
        elapsed = time.monotonic() - start
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)

    assert kind == "idle"
    assert 0.15 <= elapsed < 1.5, f"idle expiry took {elapsed:.2f}s"


@pytest.mark.asyncio
async def test_nested_activity_does_not_extend_the_active_operation_idle_anchor() -> None:
    """Nested starts cannot push the outermost operation deadline further out."""
    clock = iter((0.0, 0.0, 1.0, 2.0, 3.0, 4.0))
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(activity_watchdog, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    watchdog = ActivityWatchdog(idle_timeout=10, max_duration=0)
    watchdog.begin_operation("tool_started")
    watchdog.begin_operation("tool_started")  # nested spawn/bash
    watchdog.touch("provider_delta")

    assert watchdog._operation_started_at == 0.0
    assert watchdog.last_activity_at == 3.0
    assert watchdog._active_operations == 2

    timeouts: list[float | None] = []

    async def stop_after_recording(waiter: object, *, timeout: float | None = None) -> None:
        timeouts.append(timeout)
        if hasattr(waiter, "close"):
            waiter.close()  # type: ignore[union-attr]
        raise asyncio.CancelledError

    monkeypatch.setattr(activity_watchdog, "asyncio", SimpleNamespace(wait_for=stop_after_recording))
    with pytest.raises(asyncio.CancelledError):
        await watchdog.wait_for_expiry()

    # Anchored on the outermost start (0.0 → 6.0s left), not on the most recent
    # activity (3.0 would have left 7.0s).
    assert timeouts == [6.0]
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_max_duration_still_wins_while_an_operation_is_active() -> None:
    """The hard cap keeps its absolute deadline regardless of activity."""
    watchdog = ActivityWatchdog(idle_timeout=10, max_duration=0.2)
    watchdog.begin_operation("tool_started")

    async def keep_touching() -> None:
        for _ in range(20):
            await asyncio.sleep(0.02)
            watchdog.touch("provider_delta")

    ticker = asyncio.create_task(keep_touching())
    try:
        kind = await asyncio.wait_for(watchdog.wait_for_expiry(), timeout=5)
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)

    assert kind == "max_duration"


@pytest.mark.asyncio
async def test_zero_idle_timeout_disables_only_the_idle_watchdog() -> None:
    """An explicit ``idleTimeoutSec: 0`` remains the documented opt-out."""
    watchdog = ActivityWatchdog(idle_timeout=0, max_duration=0.2)
    watchdog.begin_operation("tool_started")
    kind = await asyncio.wait_for(watchdog.wait_for_expiry(), timeout=5)
    assert kind == "max_duration"
