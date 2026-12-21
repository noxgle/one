"""Testy metryk Prometheusa: rejestr, scrape i instrumentacja jobów/RPC."""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import fone.main as main_module
from fone.jobs import JobStatus
from fone.metrics import MetricsRegistry
from fone.metrics import metrics as global_metrics
from fone.rpc_bridge import OneRPCBridge
from fone.worker import JobInterruptedError, SessionWorker
from tests.test_timeouts import _make_manager, _wait_terminal

_SAMPLE_RE = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)"
    r"(?P<labels>\{[^}]*\})? "
    r"(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$"
)


def _parse_exposition(text: str) -> dict[str, float]:
    """Sparsuj ekspozycję Prometheusa i zwróć ``sample -> value``."""
    samples: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE_RE.match(line)
        assert match is not None, f"niepoprawna linia ekspozycji: {line!r}"
        key = line.rsplit(" ", 1)[0]
        samples[key] = float(match.group("value"))
    return samples


def _value(text: str, key: str) -> float:
    """Wartość pojedynczej próbki (0.0, gdy jej nie ma)."""
    return _parse_exposition(text).get(key, 0.0)


def test_registry_renders_counter_gauge_and_histogram() -> None:
    """Rejestr generuje poprawny tekst dla wszystkich typów metryk."""
    registry = MetricsRegistry()
    counter = registry.counter("test_total", "Licznik testowy.", ("status",))
    gauge = registry.gauge("test_gauge", "Gauge testowy.", ("state",))
    histogram = registry.histogram(
        "test_duration_seconds",
        "Histogram testowy.",
        buckets=(0.1, 1.0),
    )

    counter.inc(status="ok")
    counter.inc(2, status="ok")
    gauge.set(3, state="idle")
    histogram.observe(0.05)
    histogram.observe(2.0)

    text = registry.render()
    samples = _parse_exposition(text)

    assert samples['test_total{status="ok"}'] == 3.0
    assert samples['test_gauge{state="idle"}'] == 3.0
    assert samples['test_duration_seconds_bucket{le="0.1"}'] == 1.0
    assert samples['test_duration_seconds_bucket{le="1"}'] == 1.0
    assert samples['test_duration_seconds_bucket{le="+Inf"}'] == 2.0
    assert samples["test_duration_seconds_count"] == 2.0
    assert samples["test_duration_seconds_sum"] == pytest.approx(2.05)
    assert "# TYPE test_total counter" in text
    assert "# TYPE test_gauge gauge" in text
    assert "# TYPE test_duration_seconds histogram" in text


def test_rpc_metrics_count_responses_and_unparseable() -> None:
    """Odpowiedzi RPC i nieparsowalne linie trafiają do liczników."""
    before_ok = _value(
        global_metrics.render(), 'fone_rpc_responses_total{command="prompt",success="true"}'
    )
    before_bad = _value(global_metrics.render(), "fone_rpc_unparseable_total")

    bridge = OneRPCBridge()
    bridge._route_line(
        json.dumps(
            {
                "id": "r1",
                "type": "response",
                "command": "prompt",
                "success": True,
                "data": {},
            }
        )
    )
    bridge._route_line("{to-nie-jest-json")

    text = global_metrics.render()
    assert (
        _value(
            text,
            'fone_rpc_responses_total{command="prompt",success="true"}',
        )
        == before_ok + 1
    )
    assert _value(text, "fone_rpc_unparseable_total") == before_bad + 1


def test_successful_job_increments_jobs_metric_and_scrape_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Po 1 jobie licznik sukcesów rośnie; /metrics zwraca parsowalny tekst."""
    monkeypatch.delenv("FONE_API_KEYS", raising=False)
    before = _value(global_metrics.render(), 'fone_jobs_total{status="succeeded"}')
    before_duration = _value(global_metrics.render(), "fone_job_duration_seconds_count")

    registry, manager = _make_manager(tmp_path, command_timeout=1.0)

    async def scenario() -> None:
        manager.start()
        try:
            sid = registry.create().session_id
            job = manager.submit(sid, "hello")
            result = await _wait_terminal(manager, job.job_id)
            assert result.status == JobStatus.SUCCEEDED, result.error_message
        finally:
            await manager.shutdown()

    asyncio.run(scenario())

    client = TestClient(main_module.app, raise_server_exceptions=False)
    assert client.get("/health").status_code == 200
    response = client.get("/metrics")
    assert response.status_code == 200
    text = response.text
    samples = _parse_exposition(text)

    assert samples['fone_jobs_total{status="succeeded"}'] == before + 1
    assert samples["fone_job_duration_seconds_count"] == before_duration + 1
    assert (
        'fone_rpc_responses_total{command="prompt",success="true"}'
        in samples
    )
    assert 'http_requests_total{code="200",route="/health"}' in samples
    assert "fone_queue_depth" in text
    assert "fone_sessions" in text
    assert "fone_worker_restarts_total" in text
    assert "fone_recovered_jobs_total" in text
    # Workerzy sesji w stanie DEAD (issue #58) — gauge liczone przy scrapie.
    assert samples["fone_worker_dead"] == 0


def test_worker_restart_increments_metric(tmp_path: Path) -> None:
    """Udany restart po crashu zwiększa ``fone_worker_restarts_total``."""
    before = _value(global_metrics.render(), "fone_worker_restarts_total")
    flag = tmp_path / "crash.flag"
    fake_one = Path(__file__).with_name("fake_one.py")
    worker = SessionWorker(
        session_id="metric-restart",
        cwd=tmp_path / "ws",
        one_home_dir=tmp_path / "home",
        rpc_command=[
            sys.executable,
            str(fake_one),
            "--scenario",
            "happy",
            "--crash-flag",
            str(flag),
        ],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def scenario() -> None:
        await worker.start()
        try:
            with pytest.raises(JobInterruptedError):
                await worker.run_prompt("metric-r1", "boom")
            await worker.ensure_ready(timeout=3.0)
        finally:
            await worker.stop()

    asyncio.run(scenario())

    after = _value(global_metrics.render(), "fone_worker_restarts_total")
    assert after >= before + 1
