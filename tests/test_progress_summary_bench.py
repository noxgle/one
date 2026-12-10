# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_bench():
    path = _REPO_ROOT / "scripts" / "bench_progress_summary.py"
    spec = importlib.util.spec_from_file_location("bench_progress_summary", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``dataclasses`` resolves string annotations through ``sys.modules``, so the
    # module must be registered before execution.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_offline_harness_measures_three_variants_without_provider_calls() -> None:
    bench = _load_bench()
    metrics = bench.run(pairs=12, window=5)

    assert [item.variant for item in metrics] == ["A-baseline", "B-handoff", "C-selective"]
    baseline, handoff, selective = metrics

    # B adds exactly one handoff and keeps the full history.
    assert baseline.handoff_occurrences == 0
    assert handoff.handoff_occurrences == 1
    assert handoff.tool_pairs == baseline.tool_pairs == 12
    assert handoff.chars > baseline.chars

    # C keeps only the requested window of complete pairs.
    assert selective.tool_pairs == 5
    assert selective.handoff_occurrences == 1
    assert selective.chars < baseline.chars

    # No variant duplicates a tool result.
    assert {item.duplicate_tool_results for item in metrics} == {0}


def test_offline_harness_window_is_parameterised() -> None:
    bench = _load_bench()
    for window in (0, 1, 3, 8, 12):
        metrics = bench.run(pairs=12, window=window)
        assert metrics[2].tool_pairs == min(window, 12)


def test_offline_harness_json_output_is_machine_readable(capsys: pytest.CaptureFixture[str]) -> None:
    bench = _load_bench()
    assert bench.main(["--pairs", "4", "--window", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {item["variant"] for item in payload} == {"A-baseline", "B-handoff", "C-selective"}
    assert all(item["handoffOccurrences"] <= 1 for item in payload)


def test_offline_harness_rejects_invalid_arguments() -> None:
    bench = _load_bench()
    with pytest.raises(SystemExit):
        bench.main(["--pairs", "0"])
    with pytest.raises(SystemExit):
        bench.main(["--window", "-1"])


def test_offline_harness_render_is_content_free() -> None:
    bench = _load_bench()
    text = bench.render(bench.run(pairs=6, window=3))
    assert "A-baseline" in text and "C-selective" in text
    # No prompts, file paths or tool output cross into the report.
    assert "src/users.py" not in text
    assert "def save_user" not in text
    assert "Task success rate" in text
