"""What a person sees when a dependency is down: a 503 with a plain sentence, not a 500.

- Database unreachable (stopped, restarting, network) → 503 "temporarily unavailable".
- File storage or queue unreachable → 503 "file storage is temporarily unavailable".

Both carry `Retry-After`, because these outages are usually short (a Postgres restart takes
seconds, and the connection pool reconnects by itself: `pool_pre_ping` in app/db.py). The
response never includes the error itself: driver messages name hosts, ports, users and
database names. The full error goes to the server log.

Failures the pipeline handles itself (model providers, query timeouts) never reach here; they
become an answer with status "error" or "unanswerable".
"""

import structlog
from botocore.exceptions import ConnectionError as StorageConnectionError
from botocore.exceptions import HTTPClientError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError

log = structlog.get_logger()

RETRY_AFTER_SECONDS = 5
DATABASE_DOWN = "The service is temporarily unavailable. Please try again shortly."
STORAGE_DOWN = "File storage is temporarily unavailable. Please try again shortly."


def _unavailable(detail: str) -> JSONResponse:
    return JSONResponse(
        {"detail": detail}, status_code=503, headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
    )


def register(app: FastAPI) -> None:
    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def database_down(request: Request, exc: Exception) -> JSONResponse:
        log.error("database_unavailable", path=request.url.path, error=type(exc).__name__)
        return _unavailable(DATABASE_DOWN)

    @app.exception_handler(StorageConnectionError)
    @app.exception_handler(HTTPClientError)
    async def storage_down(request: Request, exc: Exception) -> JSONResponse:
        log.error("storage_unavailable", path=request.url.path, error=type(exc).__name__)
        return _unavailable(STORAGE_DOWN)
