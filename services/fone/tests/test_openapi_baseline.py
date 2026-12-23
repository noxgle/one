"""Kontrakt: OpenAPI aplikacji względem zamrożonego baseline 1.0.3 (T004/T060, T063).

Baseline `docs/baseline/openapi-1.0.3.json` to zapis publicznych kontraktów FONE
przed migracją do monorepo, zamrożony ponownie w 1.0.3 (issue #58: diagnostyka
martwego workera — `worker_unavailable`). Struktura kontraktu jest identyczna z
baseline 1.0.2: re-freeze zmieniło wyłącznie pola wersji (`info.version` oraz
defaulty `version` w `HealthResponse`/`ReadyResponse`, które są teraz single-
-source z `fone/__init__.py`). Test pilnuje, że żadna zmiana w `fone/` nie usunęła
ścieżki, metody, kodu odpowiedzi ani pola istniejącego schematu. Różnice są
dopuszczalne wyłącznie jako addytywne i wyłącznie wymienione w allow-listcie
poniżej — każda nowa delta wymaga świadomej decyzji i wpisania jej tu (razem z
taskiem, który ją wprowadził).

Strategia porównania: pełny rekurencyjny diff drzewa OpenAPI, znormalizowany
przez `sort_keys`. Usunięcia i zmiany wartości są błędem; dodania są błędem
poza allow-listcią. `info.version` jest porównywana osobno, bo to wersja FONE
(reportowana przez `/health`), a nie kontrakt — patrz `_VERSION_ONLY_PATHS`.

Allow-lista działa na dwóch poziomach: wpis może być pojedynczą ścieżką delty
albo **poddrzewem**, którego wszystkie potomki są dozwolone (nowy model
`ProtocolStatus` ma kilkadziesiąt pól renderowanych przez FastAPI). Potomek
poddrzewa jest dozwolony tylko wtedy, gdy jego przodek jest w allow-listcie —
jeden wpis nie może więc mimowolnie autoryzować nespokrewnionego rodzeństwa.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import fone.main as main_module

#: Wersja, dla której zamrożono obecny baseline kontraktu (re-freeze 1.0.3).
BASELINE_VERSION = "1.0.3"

BASELINE_PATH = (
    Path(__file__).resolve().parent.parent / "docs" / "baseline" / f"openapi-{BASELINE_VERSION}.json"
)

#: Ścieżki, które NIE są kontraktowe i dlatego są pomijane w diffie drzewa:
#: to wersja FONE, pilnowana osobno (T051: `fone/__init__.py`, `/health`, `/metrics`).
_VERSION_ONLY_PATHS: frozenset[str] = frozenset({"info.version"})

#: Ścieżki (w drzewie OpenAPI) dozwolone jako **dodane** po baseline 1.0.3.
#: Każdy wpis ma uzasadnienie i task; test FAILuje, gdy delta pojawia się poza listą.
ADDED_ALLOWED: dict[str, str] = {
    # T043: addytywne pole handshake protokołu RPC w legacy `/status`.
    "components.schemas.StatusResponse.properties.protocol": "T043 (addytywne pole /status)",
    # Review T043: `protocol` jest typowanym modelem, więc dochodzi definicja
    # schematu. Całe poddrzewo jest dozwolone — to wyłącznie nowy model,
    # żaden istniejący schemat ani wymagane pole nie zostały ruszone.
    "components.schemas.ProtocolStatus": "T043 review (typowane DTO /status.protocol)",
    # Faza 6 (T019): addytywne referencje job -> one_run_id/graph_id (nullable).
    "components.schemas.JobResponse.properties.one_run_id": "T019 (referencja job -> one_run_id)",
    "components.schemas.JobResponse.properties.graph_id": "T019 (referencja job -> graph_id)",
    # Faza 6 (T022): addytywne endpointy grafowe i ich modele odpowiedzi.
    "paths./v1/jobs/{job_id}/execution-tree": "T022 (execution tree joba)",
    "paths./v1/jobs/{job_id}/task-graph": "T022 (Task DAG joba)",
    "paths./v1/runs/{run_id}/execution-tree": "T022 (historyczny execution tree)",
    "paths./v1/runs/{run_id}/task-graph": "T022 (Task DAG runu)",
    "paths./v1/runs/{run_id}/tasks/{task_id}/cancel": "T022 (delegacja cancel_task)",
    "components.schemas.ExecutionTreeNode": "T022 (DTO węzła execution tree)",
    "components.schemas.ExecutionTreeResponse": "T022 (DTO execution tree)",
    "components.schemas.TaskGraphDependency": "T022 (DTO krawędzi DAG)",
    "components.schemas.TaskGraphAttempt": "T022 (DTO próby zadania)",
    "components.schemas.TaskGraphNode": "T022 (DTO zadania DAG)",
    "components.schemas.TaskGraphResponse": "T022 (DTO Task DAG)",
    "components.schemas.TaskCancelResponse": "T022 (DTO cancel_task)",
    # Faza 9 (T029): jawne, idempotentne wznowienie taska i opcjonalny strumień SSE.
    "paths./v1/runs/{run_id}/tasks/{task_id}/resume": "T029 (resume_task)",
    "paths./v1/jobs/{job_id}/events": "T029 (opcjonalny SSE job events)",
    "components.schemas.TaskResumeResponse": "T029 (DTO resume_task)",
    # Faza 8 (sekcja 19, T037): addytywne endpointy polityki, mediacji i approval.
    "paths./v1/sessions/{session_id}/subagent-policy": "T037 (polityka subagentów)",
    "paths./v1/sessions/{session_id}/pending-parent-inputs": "T037 (oczekujące pytania do rodzica)",
    "paths./v1/sessions/{session_id}/parent-inputs/{request_id}/answer": "T037 (odpowiedź na parent input)",
    "paths./v1/sessions/{session_id}/pending-approvals": "T037 (oczekujące approval)",
    "paths./v1/sessions/{session_id}/approvals/{approval_id}/resolve": "T037 (rozstrzygnięcie approval)",
    "components.schemas.SubagentPolicyResponse": "T037 (DTO polityki subagentów)",
    "components.schemas.SubagentPolicyUpdateRequest": "T037 (request polityki subagentów)",
    "components.schemas.ParentInputRequestItem": "T037 (DTO żądania parent input)",
    "components.schemas.ParentInputListResponse": "T037 (lista parent input)",
    "components.schemas.ParentInputAnswerRequest": "T037 (request odpowiedzi parent input)",
    "components.schemas.ParentInputAnswerResponse": "T037 (odpowiedź parent input)",
    "components.schemas.PendingApprovalItem": "T037 (DTO approval z atrybucją źródła)",
    "components.schemas.PendingApprovalsResponse": "T037 (lista approval)",
    "components.schemas.ApprovalResolveRequest": "T037 (request approval_resolve)",
    "components.schemas.ApprovalResolveResponse": "T037 (odpowiedź approval_resolve)",
}

#: Ścieżki dozwolone jako **zmienione** — wyłącznie tekst opisowy, bez wpływu na
#: kształt odpowiedzi ani kody.
CHANGED_ALLOWED: dict[str, str] = {
    # T043: opis `/status` informuje o nowym polu; treść bazowa jest identyczna.
    "paths./status.get.description": "T043 (rozszerzony opis pola protocol)",
    # Issue #58: opis `checks` w `/ready` informuje o addytywnym kluczu
    # `dead_workers`. Kształt pola (`dict[str, bool | null]`) i kody odpowiedzi
    # są niezmienione.
    "components.schemas.ReadyResponse.properties.checks.description": (
        "issue #58 (addytywny klucz checks.dead_workers w opisie)"
    ),
}


def _baseline() -> dict[str, Any]:
    assert BASELINE_PATH.exists(), f"brak baseline OpenAPI: {BASELINE_PATH} (T004)"
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _current() -> dict[str, Any]:
    return main_module.app.openapi()


def _resolve(tree: dict[str, Any], dotted: str) -> Any:
    """Bezwzględnie bezpieczne odczytanie ścieżki z drzewa OpenAPI.

    Zwraca ``None`` zamiast podnosić ``KeyError``, żeby utracona ścieżka
    objawiała się czytelną asercją kontraktową, nie tracebackiem testu.
    """
    node: Any = tree
    for part in dotted.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node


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
            if child in _VERSION_ONLY_PATHS:
                continue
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


def _covered_by_allow_list(path: str, allowed: dict[str, str]) -> bool:
    """Czy delta jest wpisem allow-listy albo potomkiem wpisu-poddrzewa."""
    if path in allowed:
        return True
    return any(path.startswith(f"{root}.") for root in allowed)


def test_openapi_baseline_file_is_loadable_and_matches_public_version() -> None:
    """Baseline jest czytelny, a `info.version` aplikacji nie dryfuje od baseline'u."""
    baseline, current = _baseline(), _current()
    assert baseline["openapi"] == current["openapi"], "wersja OpenAPI (nagłówek) zmieniła się"
    assert current["info"]["version"] == baseline["info"]["version"] == BASELINE_VERSION, (
        "info.version aplikacji musi równać się wersji baseline'u "
        "(a wersja pakietu jest pilnowana w tests/test_versioning.py)"
    )


def test_version_only_paths_stay_outside_the_contract_diff() -> None:
    """Wersja serwisu nie może być traktowana jak delta kontraktu ani milczeć.

    `_VERSION_ONLY_PATHS` jest pomijane w diffie drzewa, więc zmiana wersji
    FONE nie wymaga wpisu w allow-liście — ale musi być pilnowana osobno:
    `info.version` = `fone.__version__` = wersja w nazwie pliku baseline.
    """
    import fone

    baseline, current = _baseline(), _current()
    assert current["info"]["version"] == fone.__version__, (
        "OpenAPI `info.version` odeszło od `fone.__version__` (T051: single source)"
    )
    assert BASELINE_PATH.name == f"openapi-{baseline['info']['version']}.json", (
        "nazwa pliku baseline musi odpowiadać wersji w jego contents"
    )
    removed: list[str] = []
    changed: list[str] = []
    added: list[str] = []
    _walk(baseline, current, "", removed, changed, added)
    version_paths = sorted(p for p in _VERSION_ONLY_PATHS if any(p == c or c.startswith(f"{p}.") for c in changed))
    assert not version_paths, f"ścieżka wersji wpadła do diffu kontraktu: {version_paths}"


def test_openapi_has_no_removed_paths_or_operations() -> None:
    """Żadna ścieżka ani metoda z baseline 1.0.2 nie mogła zniknąć."""
    baseline, current = _baseline(), _current()
    missing_paths = sorted(set(baseline["paths"]) - set(current["paths"]))
    assert not missing_paths, f"usunięte ścieżki względem baseline: {missing_paths}"

    missing_operations: list[str] = []
    for path, operations in baseline["paths"].items():
        current_operations = _resolve(current, f"paths.{path}") or {}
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
            current_operation = _resolve(current, f"paths.{path}.{method}")
            if not isinstance(current_operation, dict):
                drift.append(f"{method.upper()} {path}: operacja zniknęła z OpenAPI")
                continue
            cur_codes = set(current_operation.get("responses", {}))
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
            current_operation = _resolve(current, f"paths.{path}.{method}")
            if not isinstance(current_operation, dict):
                drift.append(f"{method.upper()} {path}: operacja zniknęła z OpenAPI")
                continue
            cur_flag = bool(current_operation.get("deprecated"))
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

    illegal_changed = [p for p in changed if not _covered_by_allow_list(p, CHANGED_ALLOWED)]
    assert not illegal_changed, (
        "zmienione pola spoza allow-listy (zmiana kontraktu wymaga decyzji i wpisu "
        "w CHANGED_ALLOWED z numerem tasku):\n" + "\n".join(illegal_changed)
    )

    illegal_added = [p for p in added if not _covered_by_allow_list(p, ADDED_ALLOWED)]
    assert not illegal_added, (
        "nowe pola spoza allow-listy — dodanie do publicznego kontraktu wymaga "
        "świadomej decyzji i wpisu w ADDED_ALLOWED z numerem tasku:\n"
        + "\n".join(illegal_added)
    )


def test_allow_list_entries_are_explicit_and_not_blanket_wildcards() -> None:
    """Allow-lista nie może być jednym wpisem-maską na całe `components.schemas`.

    Dozwolone jest poddrzewo nowe (brak odpowiednika w baseline), ale nie
    istniejący węzeł kontraktu: wpis typu `components` albo `components.schemas`
    unieważniłby cały test.
    """
    baseline = _baseline()
    for label, allowed in (("ADDED_ALLOWED", ADDED_ALLOWED), ("CHANGED_ALLOWED", CHANGED_ALLOWED)):
        for entry in allowed:
            assert entry, f"{label}: pusty wpis allow-listy"
            parts = entry.split(".")
            # Nowe endpointy są addytywne jako całe poddrzewo `paths.<route>`
            # (trasa zawiera kropki w parametrach, np. `{job_id}`), więc dla
            # nich kryterium jest konkretna, pełna ścieżka endpointu, nie liczba
            # członów po kropce. Wpis `paths` / `components.schemas` nadal FAILuje.
            is_full_route = (
                label == "ADDED_ALLOWED"
                and entry.startswith("paths./")
                and len(entry.removeprefix("paths./").strip("/")) >= 8
            )
            assert len(parts) >= 3 or is_full_route, (
                f"{label}: wpis {entry!r} jest zbyt ogólnikowy (maskuje kontrakt)"
            )
            if label == "ADDED_ALLOWED":
                assert _resolve(baseline, entry) is None, (
                    f"{label}: wpis {entry!r} istnieje w baseline — to zmiana, nie dodanie"
                )
            else:
                assert _resolve(baseline, entry) is not None, (
                    f"{label}: wpis {entry!r} nie istnieje w baseline — nie jest zmianą"
                )


def test_allow_list_entries_are_still_needed() -> None:
    """Allow-lista nie może przeżyć własnych delt: martwy wpis FAILuje."""
    baseline, current = _baseline(), _current()
    removed: list[str] = []
    changed: list[str] = []
    added: list[str] = []
    _walk(baseline, current, "", removed, changed, added)
    stale_added = sorted(
        entry for entry in ADDED_ALLOWED if not any(p == entry or p.startswith(f"{entry}.") for p in added)
    )
    stale_changed = sorted(entry for entry in CHANGED_ALLOWED if entry not in changed)
    stale = sorted(set(stale_added) | set(stale_changed))
    assert not stale, (
        "allow-lista zawiera delty, których już nie ma — usuń je albo wyjaśnij, "
        f"dlaczego baseline ma inny stan: {stale}"
    )


@pytest.mark.parametrize("schema_name", ["StatusResponse"])
def test_status_schema_keeps_every_baseline_field(schema_name: str) -> None:
    """Pola znane klientom z 1.0.2 nadal istnieją i mają ten sam typ."""
    baseline, current = _baseline(), _current()
    base_props = _resolve(baseline, f"components.schemas.{schema_name}.properties")
    cur_props = _resolve(current, f"components.schemas.{schema_name}.properties")
    assert isinstance(base_props, dict) and isinstance(cur_props, dict), (
        f"{schema_name}: schemat lub jego properties zniknęły (kontrakt!)"
    )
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


def test_added_protocol_schema_stays_optional_and_self_contained() -> None:
    """Nowe DTO `/status.protocol` nie może wymusić pola ani wyciec w legacy.

    `protocol` pozostaje opcjonalny (`nullable`), a `ProtocolStatus` nie zawiera
    pól wymaganych spoza własnego zestawu — klienci 1.0.2 nie mogą się rozsypać.
    """
    current = _current()
    status_schema = _resolve(current, "components.schemas.StatusResponse")
    assert isinstance(status_schema, dict), "StatusResponse zniknął z komponentów"
    assert "protocol" not in set(status_schema.get("required", [])), (
        "pole handshake'u nie może być wymagane (addytywność względem 1.0.2)"
    )
    protocol_prop = _resolve(current, "components.schemas.StatusResponse.properties.protocol")
    assert isinstance(protocol_prop, dict), "/status.protocol zniknął z schematu odpowiedzi"
    assert "null" in json.dumps(protocol_prop), (
        "protocol musi dopuszczać brak wartości (brak handshake'u to normalny stan)"
    )
    new_schema = _resolve(current, "components.schemas.ProtocolStatus")
    assert isinstance(new_schema, dict), "definicja ProtocolStatus zniknęła z komponentów"
    assert set(new_schema.get("required", [])) <= set(new_schema["properties"]), (
        "ProtocolStatus wymaga pola, którego nie opisuje"
    )
    assert "protocol" not in set(new_schema["properties"]), (
        "zagnieżdżenie /status.protocol w sobie — pętla w schemacie"
    )
