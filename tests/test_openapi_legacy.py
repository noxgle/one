"""Kontrakt OpenAPI: komplet tras i oznaczenie legacy (Faza 9)."""
from __future__ import annotations

from fastapi.routing import APIRoute

import fone.main as main_module

#: Trasy legacy, które muszą być widoczne w OpenAPI jako deprecated.
_LEGACY_PATHS = frozenset({"/prompt", "/prompt/stream", "/abort", "/status"})


def _schema() -> dict:
    """Zwróć (cache'owany przez FastAPI) schemat OpenAPI aplikacji."""
    return main_module.app.openapi()


def test_openapi_covers_every_registered_api_route() -> None:
    """Każda trasa API z ``include_in_schema`` musi być w OpenAPI."""
    schema = _schema()
    missing: list[str] = []
    for route in main_module.app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        if route.path not in schema["paths"]:
            missing.append(route.path)
            continue
        for method in route.methods:
            if method.lower() not in schema["paths"][route.path]:
                missing.append(f"{method} {route.path}")
    assert not missing, f"trasy poza OpenAPI: {missing}"


def test_legacy_routes_are_deprecated_and_tagged() -> None:
    """Legacy musi być oznaczone ``deprecated`` i tagiem ``legacy``."""
    schema = _schema()
    for path in sorted(_LEGACY_PATHS):
        assert path in schema["paths"], f"brak trasy legacy w OpenAPI: {path}"
        for operation in schema["paths"][path].values():
            assert operation.get("deprecated") is True, path
            assert "legacy" in operation.get("tags", []), path


def test_v1_routes_are_not_deprecated() -> None:
    """API v1 nie może być przypadkiem oznaczone jako deprecated."""
    schema = _schema()
    for path, operations in schema["paths"].items():
        if not path.startswith("/v1/"):
            continue
        for operation in operations.values():
            assert not operation.get("deprecated"), path


def test_operation_ids_are_unique() -> None:
    """Duplikat ``operationId`` psuje generowanie klientów OpenAPI."""
    schema = _schema()
    ids = [
        operation["operationId"]
        for operations in schema["paths"].values()
        for operation in operations.values()
        if "operationId" in operation
    ]
    duplicates = sorted({operation_id for operation_id in ids if ids.count(operation_id) > 1})
    assert not duplicates, f"zduplikowane operationId: {duplicates}"
