"""Wspólne helpery dla testów integracyjnych z realnym `one`.

Moduł nie jest zbierany przez pytest (brak prefiksu ``test_``). Importują go
`test_integration_one.py` i `test_integration_evict_resume.py`.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
from pathlib import Path
from urllib.parse import urlsplit

import pytest

#: Timeout na jedną turę modelu (sek.). Lokalne modele bywają wolne;
#: można go podnieść przez ``FONE_TEST_PROMPT_TIMEOUT``.
PROMPT_TIMEOUT = float(os.getenv("FONE_TEST_PROMPT_TIMEOUT", "180"))

#: Ścieżka do realnego CLI `one` (None, gdy brak w PATH).
REAL_ONE = shutil.which("one")

#: Katalog konfiguracji `one` na hoście deweloperskim.
REAL_CONFIG_DIR = Path.home() / ".config" / "one"


def skip_unless_available() -> None:
    """Pomiń test, gdy brak `one`, models.json albo osiągalnego backendu."""
    if REAL_ONE is None:
        pytest.skip("real `one` CLI not installed")

    models_json = REAL_CONFIG_DIR / "models.json"
    if not models_json.exists():
        pytest.skip("no ~/.config/one/models.json")

    try:
        cfg = json.loads(models_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        pytest.skip("cannot parse models.json")

    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    if not isinstance(providers, dict):
        providers = cfg if isinstance(cfg, dict) else {}

    # Tylko lokalne providery — chmurowe (openai/chatgpt/...) mają zwykle
    # osiągalne API, ale nie są przedmiotem tych testów.
    for provider_name in ("llama.cpp", "strata", "ollama"):
        entries = providers.get(provider_name)
        if not isinstance(entries, list):
            continue
        for backend in entries:
            if not isinstance(backend, dict):
                continue
            url = backend.get("url") or backend.get("URL")
            if not url:
                continue
            try:
                parsed = urlsplit(url)
                hostname = parsed.hostname or "localhost"
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                socket.create_connection((hostname, port), timeout=2.0)
                return  # przynajmniej jeden osiągalny backend
            except OSError:
                continue

    pytest.skip("no reachable local backend")


def prepare_home(tmp_path: Path) -> Path:
    """Skopiuj ``models.json`` i ``settings.json`` do izolowanego one-home."""
    home = tmp_path / "one-home"
    home.mkdir(parents=True, exist_ok=True)

    for name in ("models.json", "settings.json"):
        src = REAL_CONFIG_DIR / name
        if src.exists():
            shutil.copy2(src, home / name)

    return home


def message_dump(messages: list[dict]) -> str:
    """Serializuj wiadomości do stringa (małe litery) na potrzeby asercji."""
    return json.dumps(messages, ensure_ascii=False, default=str).lower()
