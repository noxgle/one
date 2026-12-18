"""Redakcja sekretów w logach — klucze API, Bearer, apiKey i komendy login.

Moduł jest celowo niezależny od reszty aplikacji: może być używany zarówno
przez bridge RPC, jak i przez handlery błędów HTTP. Redakcja jest
best-effort — wzorce pokrywają typowe formaty, a nie każdy możliwy sekret.
"""
from __future__ import annotations

import json
import re
import traceback
from typing import Any

#: Znacznik zastępujący wrażliwą wartość.
REDACTED = "[REDACTED]"

#: Klucze JSON/query, których wartości nigdy nie powinny trafić do logu.
_SENSITIVE_KEYS = re.compile(
    r"(?i)^(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
    r"token|secret|password|authorization)$"
)

#: ``apiKey=...`` / ``"api_key": "..."`` / ``token: ...``.
_KEY_VALUE_RE = re.compile(
    r"(?i)([\"']?)(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
    r"token|secret|password)\1(\s*[:=]\s*)([\"']?)([^\"'\s,;&}]+)\4"
)

#: ``Bearer <token>``.
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{4,})")

#: Klucze w stylu OpenAI/Anthropic: ``sk-...``, ``sk-proj-...``.
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")

#: Nagłówek ``Authorization: Basic ...`` / ``Authorization: Bearer ...``.
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Authorization\s*:\s*)((?:Bearer|Basic)\s+)?([^\s,;]+)"
)


def _key_value_replacement(match: re.Match[str]) -> str:
    quote = match.group(1)
    return (
        f"{quote}{match.group(2)}{quote}"
        f"{match.group(3)}{match.group(4)}{REDACTED}{match.group(4)}"
    )


def redact(text: Any) -> str:
    """Zamień rozpoznane sekrety w ``text`` na ``[REDACTED]``.

    Funkcja przyjmuje dowolną wartość (konwertuje ją do stringa), dzięki
    czemu można jej używać bezpośrednio w argumentach loggera.
    """
    value = text if isinstance(text, str) else str(text)
    value = _KEY_VALUE_RE.sub(_key_value_replacement, value)
    value = _BEARER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", value)
    value = _SK_RE.sub(REDACTED, value)
    value = _AUTH_HEADER_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) or ''}{REDACTED}", value
    )
    return value


def redact_exception(exc: BaseException) -> str:
    """Sformatuj traceback wyjątku i zredaguj z niego sekrety.

    Używane tam, gdzie ``logger.exception``/``exc_info=True`` wylałoby do
    logu nieprzetworzoną treść wyjątku (np. błąd walidacji z payloadem).
    """
    formatted = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    return redact(formatted)


def redact_payload(value: Any) -> Any:
    """Rekurencyjnie zredaguj słowniki/listy (np. sparsowaną komendę RPC)."""
    if isinstance(value, dict):
        is_login = value.get("type") in {"login", "auth"}
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _SENSITIVE_KEYS.match(key):
                result[key] = REDACTED
            elif is_login and key in {"message", "prompt"}:
                # Treść komendy login może zawierać sam klucz bez etykiety.
                result[key] = REDACTED
            else:
                result[key] = redact_payload(item)
        return result
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, str):
        return redact(value)
    return value


def redact_rpc_line(line: str) -> str:
    """Zredaguj pojedynczy wiersz JSON-RPC przed zapisaniem do logu.

    Gdy linia nie jest poprawnym JSON-em, działa redakcja tekstowa. Dla
    ``type=login``/``auth`` cała treść ``message``/``prompt`` jest ukrywana,
    bo może zawierać sam klucz API bez etykiety.
    """
    try:
        payload = json.loads(line)
    except (TypeError, ValueError):
        return redact(line)
    if not isinstance(payload, dict):
        return redact(line)
    return json.dumps(redact_payload(payload), ensure_ascii=False)
