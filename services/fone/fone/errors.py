"""Ujednolicony model błędów API: {success:false, error:{code, message}}."""
from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .redact import redact_exception

logger = logging.getLogger(__name__)

CODE_UNAUTHORIZED = "unauthorized"
CODE_FORBIDDEN = "forbidden"
CODE_NOT_FOUND = "not_found"
CODE_CONFLICT = "conflict"
CODE_SESSION_LIMIT = "session_limit"
CODE_QUEUE_FULL = "queue_full"
CODE_RATE_LIMITED = "rate_limited"
CODE_VALIDATION = "validation"
CODE_TIMEOUT = "timeout"
CODE_UPSTREAM_ERROR = "upstream_error"
#: Worker sesji nie wstał (crash-loop, uszkodzony plik sesji, brak procesu).
#: Adytywny kod: oddziela „agent nie ruszył” od awarii providera/modelu, którą
#: raportuje `upstream_error` i którą liczy `/ready` (`model_reachable`).
CODE_WORKER_UNAVAILABLE = "worker_unavailable"
CODE_INTERNAL = "internal"

_STATUS_TO_CODE: dict[int, str] = {
    400: CODE_VALIDATION,
    401: CODE_UNAUTHORIZED,
    403: CODE_FORBIDDEN,
    404: CODE_NOT_FOUND,
    409: CODE_CONFLICT,
    413: CODE_VALIDATION,
    422: CODE_VALIDATION,
    429: CODE_RATE_LIMITED,
    504: CODE_TIMEOUT,
}


class ApiError(Exception):
    """Błąd domenowy API z kodem i statusem HTTP."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    """Zbuduj ujednoliconą odpowiedź błędu."""
    return JSONResponse(
        status_code=status_code,
        content={"success": False, "error": {"code": code, "message": message}},
    )


def install_error_handlers(app: FastAPI) -> None:
    """Zarejestruj handlery błędów zwracające ujednoliconą formę."""

    @app.exception_handler(ApiError)
    async def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(HTTPException)
    async def _http_exc_handler(request: Request, exc: HTTPException) -> JSONResponse:
        code = _STATUS_TO_CODE.get(exc.status_code, CODE_INTERNAL)
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return error_response(exc.status_code, code, message)

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        parts: list[str] = []
        for err in exc.errors()[:3]:
            loc = ".".join(str(p) for p in err.get("loc", ()))
            parts.append(f"{loc}: {err.get('msg', 'invalid')}")
        return error_response(
            422, CODE_VALIDATION, "; ".join(parts) or "Invalid request"
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled error:\n%s", redact_exception(exc))
        return error_response(500, CODE_INTERNAL, "Internal server error")
