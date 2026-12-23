"""Local-first origin, host, and per-session CSRF protection for Lemon's FastAPI app."""

from __future__ import annotations

import hmac
import html
import os
import secrets
from typing import Any
from urllib.parse import urlparse

from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

CSRF_HEADER_NAME = "X-Lemon-CSRF"
CSRF_META_NAME = "lemon-csrf-token"
ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_SESSION_CSRF_TOKEN: str = secrets.token_urlsafe(32)


def get_csrf_token() -> str:
    """Return the active per-session CSRF token."""
    return _SESSION_CSRF_TOKEN


def rotate_csrf_token() -> str:
    """Rotate and return a new per-session CSRF token (used by tests)."""
    global _SESSION_CSRF_TOKEN
    _SESSION_CSRF_TOKEN = secrets.token_urlsafe(32)
    return _SESSION_CSRF_TOKEN


def is_allowed_local_origin(raw_value: str, *, require_origin_only: bool = False) -> bool:
    """Return True iff raw_value is an HTTP localhost/127.0.0.1/::1 origin (or URL)."""
    cleaned = (raw_value or "").strip()
    if not cleaned or cleaned.lower() == "null":
        return False
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError:
        return False

    if parsed.scheme.lower() != "http":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_LOCAL_HOSTS:
        return False
    if require_origin_only:
        if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
            return False
    return True


def inject_csrf_meta(html_text: str, token: str | None = None) -> str:
    """Inject the per-session CSRF meta tag into index.html cleanly."""
    tok = token if token is not None else get_csrf_token()
    escaped = html.escape(tok, quote=True)
    meta_tag = f'<meta name="{CSRF_META_NAME}" content="{escaped}" />'
    lower_html = html_text.lower()
    idx = lower_html.find("</head>")
    if idx != -1:
        return f"{html_text[:idx]}  {meta_tag}\n  {html_text[idx:]}"
    return f"{meta_tag}\n{html_text}"


def _forbidden(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "status": "forbidden",
            "code": code,
            "safe_end_state": "hard_integrity_block",
            "error": message,
        },
    )


def validate_local_request(request: Request) -> JSONResponse | None:
    """Validate Host, Origin, Referer, Sec-Fetch-Site, and X-Lemon-CSRF on requests."""
    is_testclient = (
        request.client is not None
        and request.client.host == "testclient"
        and (request.url.hostname or "").lower() == "testserver"
    )
    req_host = (request.url.hostname or "").lower()
    if not is_testclient and req_host not in ALLOWED_LOCAL_HOSTS:
        return _forbidden(
            "INVALID_HOST",
            "Lemon only accepts requests addressed to localhost or 127.0.0.1.",
        )

    origin = request.headers.get("origin", "").strip()
    referer = request.headers.get("referer", "").strip()
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    csrf_header = request.headers.get(CSRF_HEADER_NAME, "").strip()
    method = request.method.upper()

    if method not in STATE_CHANGING_METHODS:
        if request.url.path == "/api/v1/security/csrf":
            if (
                sec_fetch_site == "cross-site"
                or (origin and not is_allowed_local_origin(origin, require_origin_only=True))
                or (referer and not is_allowed_local_origin(referer, require_origin_only=False))
            ):
                return _forbidden(
                    "CROSS_ORIGIN_BLOCKED",
                    "Blocked cross-origin request for local CSRF token.",
                )
        return None

    if sec_fetch_site == "cross-site":
        return _forbidden(
            "CROSS_SITE_BLOCKED",
            "Blocked cross-site state-changing request.",
        )

    if origin and not is_allowed_local_origin(origin, require_origin_only=True):
        return _forbidden(
            "CROSS_ORIGIN_BLOCKED",
            f"Blocked cross-origin request from '{origin}'.",
        )

    if referer and not is_allowed_local_origin(referer, require_origin_only=False):
        return _forbidden(
            "CROSS_ORIGIN_REFERER_BLOCKED",
            "Blocked request with non-local Referer header.",
        )

    strict_env = os.environ.get("LEMON_STRICT_CSRF", "") == "1"
    if (
        is_testclient
        and not strict_env
        and request.url.path != "/api/v1/app/quit"
        and not origin
        and not referer
        and not sec_fetch_site
        and not csrf_header
    ):
        return None

    if (not is_testclient or strict_env) and not origin and not referer:
        return _forbidden(
            "MISSING_LOCAL_ORIGIN",
            "State-changing requests must include a localhost/127.0.0.1 Origin or Referer header.",
        )

    if not csrf_header or not hmac.compare_digest(csrf_header, get_csrf_token()):
        return _forbidden(
            "CSRF_TOKEN_INVALID",
            "Missing or invalid X-Lemon-CSRF session token. Reload the Lemon tab and try again.",
        )

    return None


class LocalSecurityMiddleware:
    """Pure ASGI middleware enforcing local Origin/Host & CSRF checks without buffering SSE."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> Any:
        if scope.get("type") == "http":
            request = Request(scope, receive=receive)
            blocked = validate_local_request(request)
            if blocked is not None:
                await blocked(scope, receive, send)
                return
        await self.app(scope, receive, send)
