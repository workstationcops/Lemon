"""Put a mark on every answer that is new after each change of the books.

The screens compare it with the mark they were drawn with and load their figures again when it
differs. That covers changes from another tab, the email fetch, the chat and a running upload.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.deps import get_workspace_store

logger = logging.getLogger("lemon.api")

BOOKS_MARK_HEADER = "X-Lemon-Books"


class BooksMarkMiddleware:
    """Pure ASGI, so a streamed chat answer still arrives word by word."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> Any:
        if scope.get("type") != "http" or not str(scope.get("path", "")).startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def send_with_mark(message: Message) -> None:
            if message["type"] == "http.response.start":
                try:
                    mark = get_workspace_store().books_version()
                except (OSError, sqlite3.Error, ValueError) as exc:
                    logger.warning("No books mark on this answer (%s)", type(exc).__name__)
                else:
                    header = (BOOKS_MARK_HEADER.lower().encode(), mark.encode())
                    message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        await self.app(scope, receive, send_with_mark)
