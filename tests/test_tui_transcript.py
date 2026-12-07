# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_transcript_prepares_unicode_rows_and_keeps_render_geometry_pure() -> None:
    """CJK/emoji/combining text is laid out before, never during, paint."""
    from textual.app import App, ComposeResult
    from textual.content import Content
    from textual.geometry import Offset
    from textual.selection import Selection

    from one.modes.tui_transcript import TranscriptWidget

    class TranscriptApp(App[None]):
        def compose(self) -> ComposeResult:
            yield TranscriptWidget(id="stream")

    app = TranscriptApp()
    async with app.run_test(size=(12, 8)):
        stream = app.query_one("#stream", TranscriptWidget)
        values = ["表🙂e\u0301  ", "same", "same"]
        revisions = [(0,), (1,), (2,)]
        stream.set_transcript(
            [101, 102, 103], values, revisions, lambda index, line_id, value: Content(value)
        )
        height = stream.virtual_size.height
        rows = [stream.render_line(row).text for row in range(height)]
        assert stream.virtual_size.height == height
        assert rows[0].endswith("  ")
        assert stream.get_selection(Selection(Offset(0, 0), Offset(3, 0)))[0]

        # Metadata-only replacement of one stable ID must invalidate its row,
        # while identical text under distinct IDs remains independent.
        stream.set_transcript(
            [101, 102, 103], values, [(0,), ("new-action",), (2,)], lambda index, line_id, value: Content(value)
        )
        assert stream._line_revisions[1] == ("new-action",)


@pytest.mark.asyncio
async def test_main_transcript_wraps_inside_padding_and_stable_scrollbar() -> None:
    """No physical row may extend beneath padding or the parent scrollbar."""
    from textual.content import Content

    from one.modes.tui_mode import _OneTextualApp
    from one.modes.tui_transcript import TranscriptWidget
    from tests.test_tui_snapshots import _DummySession

    app = _OneTextualApp(_DummySession())
    async with app.run_test(size=(100, 32)) as pilot:
        stream = app.query_one("#stream", TranscriptWidget)
        container = app.query_one("#stream_container")
        app.query_one("#logo").display = False
        sentence = (
            "W skrócie: najbardziej opłaca się przy dużych lub potencjalnie wrażliwych "
            "na limity wynikach, których nie trzeba zawsze w całości umieszczać w "
            "kontekście. Dla małych wyników zwykła odpowiedź narzędzia jest prostsza."
        )
        for size in ((100, 32), (72, 28), (132, 40)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            widths = []
            # Cross the scrollbar threshold in both directions, without resizing.
            for count in (1, 60, 1):
                app._stream_lines = [sentence] * count
                app._render_stream()
                await pilot.pause()
                widths.append(stream._width)
                assert stream._width == stream.content_size.width
                assert container.show_vertical_scrollbar == (count == 60)
                for index in range(count):
                    rows = stream._line_rows[stream._line_ids[index]]
                    assert all(row.cell_length <= stream.content_size.width for row in rows)
                    # Wrapping may remove separator spaces, never letters.
                    assert "".join(row.text for row in rows).replace(" ", "") == sentence.replace(" ", "")
                # Also exercise the prewrapped completed-response paint path.
                value = "界" * (stream._width // 2)
                stream.set_transcript(
                    [9999], [""], [0], lambda index, line_id, value: Content(""),
                    virtual_blocks={0: (1, {0: value}, lambda _: None)},
                )
                assert stream.render_line(0).text == value
                assert stream.render_line(0).cell_length <= stream.content_size.width
            assert len(set(widths)) == 1


@pytest.mark.asyncio
async def test_transcript_reflow_uses_retained_snapshot_not_live_app_list() -> None:
    """A reflow must never index the application's live (shorter) line list.

    A scheduled render can be overtaken by a front trim, and a resize then
    reflows the widget's retained snapshot.  The old callback read
    ``app._stream_lines[index]`` and raised IndexError from a Textual resize
    callback (a long compaction-heavy session crashed this way).
    """
    from textual.app import App, ComposeResult
    from textual.content import Content

    from one.modes.tui_transcript import TranscriptWidget

    class TranscriptApp(App[None]):
        def compose(self) -> ComposeResult:
            yield TranscriptWidget(id="stream")

    live = [f"line-{index}" for index in range(500)]
    seen: list[tuple[int, int, str]] = []

    def content(index: int, line_id: int, value: str) -> Content:
        seen.append((index, line_id, value))
        return Content(value)

    app = TranscriptApp()
    async with app.run_test(size=(40, 10)):
        stream = app.query_one("#stream", TranscriptWidget)
        stream.set_transcript(
            list(range(1, 501)), list(live), [(index,) for index in range(500)], content
        )
        # Simulate the app having trimmed its live list between the scheduled
        # render and this resize-driven reflow.
        del live[:400]
        stream.invalidate_wrap()

        # Reflow completed against the retained 500-line snapshot.
        assert stream.reflow_failures == 0
        assert len(stream._line_heights) == 500
        assert stream._offsets[-1] == sum(stream._line_heights)
        assert stream.virtual_size.height == stream._offsets[-1]
        # The callback only ever saw indexes/IDs/values from the snapshot.
        assert all(0 <= index < 500 for index, _line_id, _value in seen)
        assert all(value == f"line-{index}" for index, _line_id, value in seen)


@pytest.mark.asyncio
async def test_transcript_callback_failure_degrades_to_literal_text() -> None:
    """A broken content callback must not abort a reflow or raise mid-paint."""
    from textual.app import App, ComposeResult
    from textual.content import Content

    from one.modes.tui_transcript import TranscriptWidget

    class TranscriptApp(App[None]):
        def compose(self) -> ComposeResult:
            yield TranscriptWidget(id="stream")

    def boom(index: int, line_id: int, value: str) -> Content:
        raise RuntimeError("bad renderer")

    app = TranscriptApp()
    async with app.run_test(size=(40, 10)):
        stream = app.query_one("#stream", TranscriptWidget)
        stream.set_transcript([7, 8], ["literal-a", "literal-b"], [0, 1], boom)
        assert stream.content_failures == 2
        assert stream.reflow_failures == 0
        assert len(stream._line_heights) == 2
        assert stream.render_line(0).text == "literal-a"
        stream.invalidate_wrap()
        assert len(stream._line_heights) == 2
        assert stream.virtual_size.height == sum(stream._line_heights)
