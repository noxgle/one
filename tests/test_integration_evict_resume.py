"""Integracja z realnym `one` (opt-in): eviction → resume kontynuuje historię.

Uruchomienie:
    venv/bin/python -m pytest -m integration tests/test_integration_evict_resume.py -q

Test jest pomijany, gdy brak `one`, brak ~/.config/one/models.json
lub żaden backend llama.cpp z models.json nie jest osiągalny.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fone.models import RpcCommand
from fone.worker import SessionWorker, WorkerState
from tests.integration_support import (
    PROMPT_TIMEOUT,
    REAL_ONE,
    message_dump,
    prepare_home,
    skip_unless_available,
)

pytestmark = pytest.mark.integration


def test_evict_resume_continues_history_with_real_one(tmp_path: Path) -> None:
    """Eviction → resume: model wznawia historię po stop/start."""
    skip_unless_available()
    home = prepare_home(tmp_path)
    assert REAL_ONE is not None

    worker = SessionWorker(
        session_id="it1",
        cwd=tmp_path / "ws",
        one_home_dir=home,
        rpc_command=[REAL_ONE, "--mode", "rpc"],
        command_timeout=PROMPT_TIMEOUT,
        accept_timeout=30.0,
        text_fetch_timeout=30.0,
        max_restarts=1,
        restart_base_delay=0.1,
        restart_max_delay=0.2,
    )

    async def run() -> None:
        try:
            await worker.start()
            assert worker.state == WorkerState.READY
            assert worker.session_path is not None
            path_a = worker.session_path

            # ── Prompt 1: zapamiętaj słowo ──
            res1 = await worker.run_prompt(
                "it-1",
                "Zapamietaj slowo: banan. Odpowiedz jednym slowem: ok",
            )
            assert res1["status"] == "completed"
            assert res1.get("result_text"), f"brak result_text: {res1.get('error')}"

            # ── Eviction: zatrzymaj proces (zachowuje plik sesji) ──
            await worker.stop()
            assert worker.state == WorkerState.STOPPED

            # ── Resume: kolejny prompt wznawia historię (--session) ──
            res2 = await worker.run_prompt(
                "it-2",
                "Jakie slowo mialem zapamietac? Odpowiedz jednym slowem.",
            )
            assert res2["status"] == "completed"
            text2 = (res2.get("result_text") or "").lower()
            assert "banan" in text2, f"model nie pamieta historii: {text2!r}"

            # Ten sam plik sesji po resume
            assert worker.session_path == path_a

            # get_messages zawiera starsze wpisy (obie wiadomości usera)
            resp = await worker.send_command(RpcCommand(id="it-msgs", type="get_messages"))
            assert resp.get("success") is True
            dump = message_dump((resp.get("data") or {}).get("messages") or [])
            assert "banan" in dump
            assert "zapamietac" in dump or "zapamietaj" in dump
        finally:
            await worker.stop()

    asyncio.run(run())
