"""Kontrakt: OpenAPI aplikacji względem zamrożonego baseline 1.0.2 (T004/T060, T063).

Baseline `docs/baseline/openapi-1.0.2.json` to zapis publicznych kontraktów FONE
przed migracją do monorepo. Test pilnuje, że żadna zmiana w `fone/` nie usunęła
ścieżki, metody, kodu odpowiedzi ani pola istniejącego schematu. Różnice są
dopuszczalne wyłącznie jako addytywne i wyłącznie wymienione w allow-listcie
poniżej — każda nowa delta wymaga świadomej decyzji i wpisania jej tu (razem z
taskiem, który ją wprowadził).

Strategia porównania: pełny rekurencyjny diff drzewa OpenAPI, znormalizowany
przez `sort_keys`. Usunięcia i zmiany wartości są błędem; dodania są błędem
poza allow-listcią. `info.version` jest porównywana osobno, bo to wersja FONE
(reportowana przez `/health`), a nie kontrakt.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import fone.main as main_module

BASELINE_PATH = Path(__file__).resolve().parent.parent / "docs" / "baseline" / "openapi-1.0.2.json"

#: Ścieżki (w drzewie OpenAPI) dozwolone jako **dodane** po baseline 1.0.2.
#: Każdy wpis ma uzasadnienie i task; test FAILuje, gdy delta pojawia się poza listą.
ADDED_ALLOWED: dict[str, str] = {
    # T043: addytywne pole handshake protokołu RPC w legacy `/status`.
    "components.schemas.StatusResponse.properties.protocol": "T043 (addytywne pole /status)",
}

#: Ścieżki dozwolone jako **zmienione** — wyłącznie tekst opisowy, bez wpływu na
#: kształt odpowiedzi ani kody.
CHANGED_ALLOWED: dict[str, str] = {
    # T043: opis `/status` informuje o nowym polu; treść bazowa jest identyczna.
    "paths./status.get.description": "T043 (rozszerzony opis pola protocol)",
}


def _baseline() -> dict[str, Any]:
    assert BASELINE_PATH.exists(), f"brak baseline OpenAPI: {BASELINE_PATH} (T004)"
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _current() -> dict[str, Any]:
    return main_module.app.openapi()


def _walk(
    base: Any,
    current: Any,
    path: str,
    removed: list[str],
    changed: list[str],
    added: list[str],
) -> None:
    if isinstance(base, dict) and isinstance(current, dict):
        for key in sorted(set(base) | set(current)):
            child = f"{path}.{key}" if path else key
            if key not in current:
                removed.append(child)
            elif key not in base:
                added.append(child)
            else:
                _walk(base[key], current[key], child, removed, changed, added)
        return
    if isinstance(base, list) and isinstance(current, list):
        if json.dumps(base, sort_keys=True) != json.dumps(current, sort_keys=True):
            changed.append(path)
        return
    if base != current:
        changed.append(path)


def test_openapi_baseline_file_is_loadable_and_matches_public_version() -> None:
    """Baseline jest czytelny, a `info.version` aplikacji nie dryfuje od 1.0.2."""
    baseline, current = _baseline(), _current()
    assert baseline["openapi"] == current["openapi"], "wersja OpenAPI (nagłówek) zmieniła się"
    assert current["info"]["version"] == baseline["info"]["version"] == "1.0.2", (
        "info.version aplikacji musi równać się wersji baseline'u "
        "(a wersja pakietu jest pilnowana w tests/test_versioning.py)"
    )


def test_openapi_has_no_removed_paths_or_operations() -> None:
    """Żadna ścieżka ani metoda z baseline 1.0.2 nie mogła zniknąć."""
    baseline, current = _baseline(), _current()
    missing_paths = sorted(set(baseline["paths"]) - set(current["paths"]))
    assert not missing_paths, f"usunięte ścieżki względem baseline: {missing_paths}"

    missing_operations: list[str] = []
    for path, operations in baseline["paths"].items():
        current_operations = current["paths"].get(path, {})
        for method in operations:
            if method not in current_operations:
                missing_operations.append(f"{method.upper()} {path}")
    assert not missing_operations, f"usunięte operacje: {missing_operations}"


def test_openapi_response_codes_are_unchanged() -> None:
    """Zbiór kodów odpowiedzi każdej operacji pozostaje identyczny z baseline."""
    baseline, current = _baseline(), _current()
    drift: list[str] = []
    for path, operations in baseline["paths"].items():
        for method, operation in operations.items():
            base_codes = set(operation.get("responses", {}))
            cur_codes = set(current["paths"][path][method].get("responses", {}))
            if base_codes - cur_codes:
                drift.append(f"{method.upper()} {path}: brak kodów {sorted(base_codes - cur_codes)}")
            if cur_codes - base_codes:
                drift.append(f"{method.upper()} {path}: nowe kody {sorted(cur_codes - base_codes)}")
    assert not drift, "kody odpowiedzi zmieniły się względem baseline:\n" + "\n".join(drift)


def test_openapi_legacy_and_v1_markers_are_unchanged() -> None:
    """Oznaczenia `deprecated` nie mogą się pojawić na `/v1/*` ani zniknąć z legacy."""
    baseline, current = _baseline(), _current()
    drift: list[str] = []
    for path, operations in baseline["paths"].items():
        for method, operation in operations.items():
            base_flag = bool(operation.get("deprecated"))
            cur_flag = bool(current["paths"][path][method].get("deprecated"))
            if base_flag != cur_flag:
                drift.append(f"{method.upper()} {path}: deprecated {base_flag} -> {cur_flag}")
    assert not drift, f"oznaczenia deprecated zmieniły się: {drift}"


def test_openapi_matches_baseline_apart_from_additive_allow_list() -> None:
    """Pełny diff baseline vs aktualne OpenAPI: tylko addytywne, udokumentowane delty."""
    baseline, current = _baseline(), _current()
    removed: list[str] = []
    changed: list[str] = []
    added: list[str] = []
    _walk(baseline, current, "", removed, changed, added)

    assert not removed, (
        "baseline OpenAPI (T004) nie jest już spełniony — usunięte pola/ścieżki:\n"
        + "\n".join(removed)
    )

    illegal_changed = [p for p in changed if p not in CHANGED_ALLOWED]
    assert not illegal_changed, (
        "zmienione pola spoza allow-listy (zmiana kontraktu wymaga decyzji i wpisu "
        "w CHANGED_ALLOWED z numerem tasku):\n" + "\n".join(illegal_changed)
    )

    illegal_added = [p for p in added if p not in ADDED_ALLOWED]
    assert not illegal_added, (
        "nowe pola spoza allow-listy — dodanie do publicznego kontraktu wymaga "
        "świadomej decyzji i wpisu w ADDED_ALLOWED z numerem tasku:\n"
        + "\n".join(illegal_added)
    )


def test_allow_list_entries_are_still_needed() -> None:
    """Allow-lista nie może przeżyć własnych delt: martwy wpis FAILuje."""
    baseline, current = _baseline(), _current()
    removed: list[str] = []
    changed: list[str] = []
    added: list[str] = []
    _walk(baseline, current, "", removed, changed, added)
    stale = sorted(
        set(ADDED_ALLOWED) - set(added)
        | set(CHANGED_ALLOWED) - set(changed)
    )
    assert not stale, (
        "allow-lista zawiera delty, których już nie ma — usuń je albo wyjaśnij, "
        f"dlaczego baseline ma inny stan: {stale}"
    )


@pytest.mark.parametrize("schema_name", ["StatusResponse"])
def test_status_schema_keeps_every_baseline_field(schema_name: str) -> None:
    """Pola znane klientom z 1.0.2 nadal istnieją i mają ten sam typ."""
    baseline, current = _baseline(), _current()
    base_props = baseline["components"]["schemas"][schema_name]["properties"]
    cur_props = current["components"]["schemas"][schema_name]["properties"]
    missing = sorted(set(base_props) - set(cur_props))
    assert not missing, f"{schema_name}: utracone pola znane z 1.0.2: {missing}"

    changed = [
        name
        for name in sorted(set(base_props) & set(cur_props))
        if json.dumps(base_props[name], sort_keys=True) != json.dumps(cur_props[name], sort_keys=True)
    ]
    assert not changed, f"{schema_name}: zmienione definicje pól (kontrakt!): {changed}"

    base_required = set(baseline["components"]["schemas"][schema_name].get("required", []))
    cur_required = set(current["components"]["schemas"][schema_name].get("required", []))
    assert base_required - cur_required == set(), f"{schema_name}: pola wymagane przestały być wymagane"
    assert cur_required - base_required == set(), (
        f"{schema_name}: nowe pola wymagane to zmiana łamiąca: {sorted(cur_required - base_required)}"
    )
