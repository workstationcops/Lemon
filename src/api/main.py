"""Lemon FastAPI entrypoint: mounts domain routers, static cockpit UI, and secret-safe 500 handler."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from src.api.deps import (
    DEFAULT_DB_PATH,
    FEATURE_LIST_PATH,
    HARNESS_REPORT_PATH,
    ROOT,
    SAMPLE_DIR,
    STATIC_DIR,
    _build_approved_sample_drafts,
    _build_initial_sample_drafts,
    _safe_response,
    clear_workspace_store_cache,
    get_browser_runtime,
    get_gmail_client,
    get_imap_client,
    get_workspace_store,
    has_workspace_store_override,
    register_app,
    set_browser_runtime,
    set_gmail_client,
    set_imap_client,
    set_workspace_store,
)
from src.api.routers import ALL_ROUTERS
from src.api.routers.bills import _run_gmail_sync
from src.api.routers.filing import _compile_period_filing_context
from src.api.books_mark import BooksMarkMiddleware
from src.api.security import LocalSecurityMiddleware
from src.db.base import SavedDataUnreadableError
from src.schema import SafeEndState
from src.version import __version__

logger = logging.getLogger("lemon.api")


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Initialize singleton WorkspaceStore once on startup and release on shutdown."""
    if not has_workspace_store_override():
        application.state.workspace_store = get_workspace_store()
    yield
    application.state.workspace_store = None
    clear_workspace_store_cache()


app = FastAPI(title="Lemon D2C OS", version=__version__, lifespan=lifespan)
register_app(app)
app.add_middleware(BooksMarkMiddleware)
app.add_middleware(LocalSecurityMiddleware)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(SavedDataUnreadableError)
async def saved_data_unreadable_handler(
    request: Request, exc: SavedDataUnreadableError
) -> JSONResponse:
    logger.error("Saved data unreadable on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "status": "internal_error",
            "code": "SAVED_DATA_UNREADABLE",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "error": str(exc),
        },
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    error_id = uuid.uuid4().hex[:12]
    logger.error(
        "Unhandled API exception [%s] on %s %s (%s)",
        error_id,
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content={
            "status": "internal_error",
            "code": "INTERNAL_SERVER_ERROR",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "error_id": error_id,
            "error": (
                "Something went wrong inside Lemon while handling that request. "
                f"Your saved books are untouched — please retry (ref: {error_id})."
            ),
        },
    )


for router in ALL_ROUTERS:
    app.include_router(router)


__all__ = [
    "app",
    "lifespan",
    "ROOT",
    "STATIC_DIR",
    "SAMPLE_DIR",
    "FEATURE_LIST_PATH",
    "HARNESS_REPORT_PATH",
    "DEFAULT_DB_PATH",
    "get_workspace_store",
    "set_workspace_store",
    "clear_workspace_store_cache",
    "get_gmail_client",
    "set_gmail_client",
    "get_imap_client",
    "set_imap_client",
    "get_browser_runtime",
    "set_browser_runtime",
    "_safe_response",
    "_build_initial_sample_drafts",
    "_build_approved_sample_drafts",
    "_compile_period_filing_context",
    "_run_gmail_sync",
]
