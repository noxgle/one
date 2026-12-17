# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path

import pytest

from one.modes.tui_mode import TuiSessionView, _OneTextualApp
from one.modes.tui_transcript import TranscriptWidget
from tests.support.tui import _mk_app_session


class _Facade:
    """Minimal facade for a detached view snapshot/sidebar lookup test."""

    def __init__(self, sidebar: dict) -> None:
        self.snapshot_data = {
            "epoch": 0,
            "sidebar": dict(sidebar),
            "messages": [{"role": "toolResult", "content": '{"outputText":"x"}'} for _ in range(40)],
            "oldestIndex": 0,
        }

    async def command(self, name: str, payload: dict | None = None) -> dict:
        if name == "snapshot":
            return {"result": self.snapshot_data}
        raise ValueError(name)

    def subscribe(self, listener, **_kwargs):  # noqa: ANN001
        return lambda: None

    def resume_events(self) -> None:
        pass


class _CountingView(TuiSessionView):
    def __init__(self, facade) -> None:  # noqa: ANN001
        super().__init__(facade)
        self.snapshot_reads = 0

    @property
    def snapshot(self) -> dict:
        self.snapshot_reads += 1
        return super().snapshot


@pytest.mark.asyncio
async def test_hot_path_sidebar_lookups_do_not_serialize_snapshot(tmp_path: Path) -> None:
    """Trim/render/status hot paths must use the detached sidebar, not snapshot."""
    facade = _Facade({"theme": "default", "transcriptBufferLines": 500, "toolResultPreviewLines": 100})
    view = _CountingView(facade)
    await view.refresh()
    app = _OneTextualApp(view)
    async with app.run_test(size=(90, 24)) as pilot:
        await pilot.pause()
        before = view.snapshot_reads
        app._write("one", render=False)
        app._write("two", render=False)
        app._trim_stream(render=False)
        assert app._transcript_buffer_lines() == 500
        assert app._tool_result_preview_lines() == 100
        assert app._is_compacting_or_pending() is False
        app._render_stream()
        await pilot.pause()
        assert view.snapshot_reads == before, (
            f"snapshot serialized {view.snapshot_reads - before} times on hot paths"
        )


@pytest.mark.asyncio
async def test_continuous_multiline_stream_keeps_tail_gap_zero(tmp_path: Path) -> None:
    """Multi-line thinking deltas must not leave the viewport behind the tail."""
    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        from textual.containers import VerticalScroll

        container = app.query_one("#stream_container", VerticalScroll)
        for cycle in range(12):
            app._write_tool_block(f"Tool: ○ bash\n{{\"command\":\"cycle {cycle}\"}}", tool_name="bash")
            body = "\n".join(f"result line {cycle}-{i} " + "y" * 70 for i in range(100))
            app._write_result_block(body)
            app._render_stream()
            await pilot.pause(0.002)
        container.scroll_end(animate=False, immediate=True)
        await pilot.pause(0.05)
        app._assistant_stream_open = True
        app._handle_session_event({"type": "message_start", "message": {"role": "assistant"}})
        gaps: list[int] = []
        for step in range(40):
            delta = "\n".join(f"line {step}-{k} " + "w" * 70 for k in range(4)) + "\n"
            app._pending_ui_events.append({"type": "thinking_delta", "delta": delta})
            app._flush_pending_ui_events()
            await pilot.pause(0.01)
            gaps.append(int(container.max_scroll_y - container.scroll_y))
        assert max(gaps) == 0, f"tail gap sampled while streaming: {gaps[:12]} ... max={max(gaps)}"


@pytest.mark.asyncio
async def test_live_block_streaming_keeps_prefix_ids_and_rewraps_only_tail(tmp_path: Path) -> None:
    """Growing live text must not mint new IDs or re-wrap every completed line."""
    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        stream = app.query_one("#stream", TranscriptWidget)
        app._assistant_stream_open = True
        app._handle_session_event({"type": "message_start", "message": {"role": "assistant"}})
        # Build a multi-line live block first.
        for step in range(12):
            app._append_assistant_delta(f"paragraph {step} " + "a" * 70 + "\n")
            app._render_stream()
            await pilot.pause(0.005)
        start = app._assistant_live_start_idx
        count = app._assistant_live_line_count
        assert start >= 0 and count >= 10
        old_ids = list(app._stream_line_ids[start : start + count])
        old_lines = list(app._stream_lines[start : start + count])
        wrap_calls = 0
        original_wrap = stream._wrap_line

        def counting_wrap(index: int, content_for_line=None):  # noqa: ANN001
            nonlocal wrap_calls
            wrap_calls += 1
            return original_wrap(index, content_for_line)

        stream._wrap_line = counting_wrap  # type: ignore[method-assign]
        app._append_assistant_delta("tail delta")
        app._render_stream()
        await pilot.pause(0.01)
        new_ids = list(app._stream_line_ids[start : start + len(old_lines)])
        # Every unchanged completed line keeps its ID (only the final changed
        # line may be re-created).
        preserved = sum(1 for old, new in zip(old_ids[:-1], new_ids[:-1]) if old == new)
        assert preserved >= len(old_ids) - 2, "completed live lines changed IDs"
        assert wrap_calls <= 3, f"one delta re-wrapped {wrap_calls} lines"


@pytest.mark.asyncio
async def test_thinking_delta_at_64k_does_not_resanitize_or_rewrap_full_line(tmp_path: Path) -> None:
    """A long single thinking line must grow incrementally, not O(n) per delta."""
    import one.modes.tui_mode as tui_mode
    import one.modes.tui_transcript as tui_transcript

    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        stream = app.query_one("#stream", TranscriptWidget)
        session = app.session
        session._emit({"type": "turn_start"})
        await pilot.pause()
        # Prime one long thinking line.
        app._thinking_label_shown = True
        app._thinking_buffer = "q" * 60000
        app._thinking_buffer_bytes = len(app._thinking_buffer.encode("utf-8"))
        line_text = "\x00thinking: " + app._thinking_buffer
        app._append_stream_lines(["Thinking:", line_text])
        app._thinking_label_idx = 0
        app._thinking_line_idx = 1
        app._render_stream()
        await pilot.pause(0.01)

        sanitize_sizes: list[int] = []
        original_sanitize = tui_mode.sanitize_display_text

        def spy_sanitize(value: str) -> str:
            sanitize_sizes.append(len(value))
            return original_sanitize(value)

        visualize_sizes: list[int] = []
        original_visualize = tui_transcript.visualize

        def spy_visualize(widget, content, **kwargs):  # noqa: ANN001
            visualize_sizes.append(len(content.plain))
            return original_visualize(widget, content, **kwargs)

        tui_mode.sanitize_display_text = spy_sanitize
        tui_transcript.visualize = spy_visualize
        try:
            app._apply_thinking_delta("small delta ")
            app._render_stream()
            await pilot.pause(0.01)
        finally:
            tui_mode.sanitize_display_text = original_sanitize
            tui_transcript.visualize = original_visualize
        assert max(sanitize_sizes, default=0) <= 256, "delta resanitized the whole thinking buffer"
        assert max(visualize_sizes, default=0) <= 8192, (
            f"incremental thinking wrap processed {max(visualize_sizes)} chars"
        )


@pytest.mark.asyncio
async def test_prepended_history_page_is_not_dropped_by_trim(tmp_path: Path) -> None:
    """The buffer budget must include the page the reader just requested."""
    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        app._stream_lines = [f"current-{i}" for i in range(500)]
        app._sync_stream_line_ids()
        app._render_stream()
        await pilot.pause()
        app._prepend_history_rows([
            {"role": "user", "content": "older-page-line"},
            {"role": "user", "content": "older-page-line-2"},
        ])
        app._trim_stream(render=False)
        text = "\n".join(app._stream_lines)
        assert "older-page-line" in text, "newly prepended history was trimmed away"


@pytest.mark.asyncio
async def test_resize_does_not_reflow_unchanged_lines_on_next_frame(tmp_path: Path) -> None:
    """After a resize, a single delta re-wraps only the changed live tail."""
    app = _OneTextualApp(_mk_app_session(tmp_path))
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        stream = app.query_one("#stream", TranscriptWidget)
        app._stream_lines = [f"line {i} " + "y" * 30 for i in range(500)]
        app._sync_stream_line_ids()
        app._render_stream()
        await pilot.pause()
        await pilot.resize_terminal(80, 24)
        await pilot.pause(0.05)
        app._render_stream()
        await pilot.pause(0.05)
        wrap_calls = 0
        original_wrap = stream._wrap_line

        def counting_wrap(index: int, content_for_line=None):  # noqa: ANN001
            nonlocal wrap_calls
            wrap_calls += 1
            return original_wrap(index, content_for_line)

        stream._wrap_line = counting_wrap  # type: ignore[method-assign]
        app._write("one new tail line")
        app._render_stream()
        await pilot.pause(0.01)
        assert wrap_calls <= 5, f"one append after resize re-wrapped {wrap_calls} lines"
