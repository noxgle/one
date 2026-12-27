# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


@pytest.mark.asyncio
@pytest.mark.slow  # deliberate sustained 80-tool detached workload
async def test_sustained_80_tool_detached_workload_is_bounded() -> None:
    path = Path(__file__).parents[1] / "scripts" / "profile_tui_sustained.py"
    spec = importlib.util.spec_from_file_location("tui_sustained", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = await module.run_sustained()
    assert report["tools"] == 80 and set(report["checkpoints"]) == {10, 20, 40, 80}
    assert report["metadataOnly"] and report["baselineCurrentWorkingCode"]
    assert report["resultLinesPerTool"] == 100
    # The heartbeat is a separately scheduled task, so it must advance while
    # twenty keypresses are handled rather than timing that keypress loop.
    assert report["metrics"]["eventLoopDrift"]["count"] > 20
    assert report["metrics"]["inputToHandler"]["count"] == 20
    assert report["metrics"]["inputToAfterRefresh"]["count"] == 20
    assert report["metrics"]["wheel"]["count"] == 1
    assert report["metrics"]["wheel"]["movedAwayFromTail"]
    assert report["idleSpinnerTranscriptRenders"] == 0
    assert report["metrics"]["spinnerGap"]["count"] >= 2
    for checkpoint, row in report["checkpoints"].items():
        assert row["completedToolResults"] >= int(checkpoint)
        assert row["pendingBytes"] >= 0


@pytest.mark.asyncio
async def test_sustained_compaction_trim_and_resize_preserves_geometry_and_follow(tmp_path) -> None:
    """A compaction-heavy run must keep geometry aligned and follow the tail.

    This mirrors the reported long session: repeated append/trim cycles with
    layout resizes interleaved.  Before the fix a trim raced a scheduled render
    and raised IndexError from a resize callback; the swallowed variant left a
    stale height so the newest rows were unreachable until another resize.
    """
    from textual.containers import VerticalScroll

    from one.modes.tui_mode import _OneTextualApp
    from one.modes.tui_transcript import TranscriptWidget
    from tests.support.tui import _mk_app_session

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        stream = app.query_one("#stream", TranscriptWidget)
        container = app.query_one("#stream_container", VerticalScroll)
        await pilot.pause()
        container.scroll_end(animate=False, immediate=True)
        await pilot.pause()

        for cycle in range(40):
            # A compaction-like block followed by bulk output.
            app._write(f"compaction {cycle}", render=False)
            for index in range(20):
                app._write(f"cycle-{cycle}-row-{index} " + "z" * (cycle % 7 == 0) * 200, render=False)
            # Alternate between a trim+resize race and a normal frame.
            if cycle % 4 == 0:
                stream.invalidate_wrap()
            app._render_stream()
            if cycle % 5 == 0:
                await pilot.resize_terminal(96 + (cycle % 3) * 4, 24)
            await pilot.pause()

        assert stream.reflow_failures == 0
        assert app._diagnostics.reflow_failures == 0
        assert app._diagnostics.geometry_mismatches == 0
        assert len(app._stream_lines) <= 500
        assert stream._offsets[-1] == sum(stream._line_heights)
        assert int(stream.virtual_size.height) == stream._offsets[-1]
        assert int(stream.styles.height.value) == stream._offsets[-1]

        container.scroll_end(animate=False, immediate=True)
        await pilot.pause()
        assert container.scroll_y == container.max_scroll_y
        tail_visible = [
            stream.render_line(row).text
            for row in range(max(0, stream.virtual_size.height - 5), stream.virtual_size.height)
        ]
        assert any("cycle-39" in row for row in tail_visible)


@pytest.mark.asyncio
async def test_long_session_profile_reports_bounded_follow_and_paging() -> None:
    path = Path(__file__).parents[1] / "scripts" / "profile_tui_sustained.py"
    spec = importlib.util.spec_from_file_location("tui_sustained_long", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = await module.run_long_session()
    assert report["metadataOnly"] and report["scenario"] == "long-session"
    assert report["maxTailGapRows"] == 0, report
    assert report["resizeFollowedTail"] is True
    assert report["longLineWrapCalls"] <= 8, report
    assert report["historyPageKept"] is True
    assert report["tailGapSamples"] > 20
    assert report["peakBufferLines"] <= 600
