"""Talk to a Lemon server already running on this computer (loopback only).

HTTP clients live only in ``src/ai``, so the launcher's "is Lemon already open?" and
"stop Lemon" requests are here. Nothing in this module leaves the computer:
the address is always 127.0.0.1 or ::1 and proxy settings are ignored.
"""

from __future__ import annotations

import httpx


def _client(host: str, port: int, timeout_s: float) -> httpx.Client:
    url_host = "[::1]" if host == "::1" else "127.0.0.1"
    return httpx.Client(
        base_url=f"http://{url_host}:{port}",
        timeout=timeout_s,
        trust_env=False,
    )


def read_lemon_identity(host: str, port: int, *, timeout_s: float) -> dict[str, str] | None:
    """Return the identity of the Lemon answering on this port, or None."""
    try:
        with _client(host, port, timeout_s) as client:
            response = client.get("/api/v1/app/identity")
            body = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    return {str(key): str(value) for key, value in body.items()}


def request_lemon_quit(host: str, port: int, *, csrf_header: str, timeout_s: float = 10.0) -> bool:
    """Ask the Lemon on this port to close. True if it agreed."""
    try:
        with _client(host, port, timeout_s) as client:
            token = str(client.get("/api/v1/security/csrf").json().get("csrf_token", ""))
            origin = str(client.base_url).rstrip("/")
            response = client.post(
                "/api/v1/app/quit",
                headers={"Origin": origin, csrf_header: token},
            )
    except (httpx.HTTPError, ValueError, AttributeError):
        return False
    return response.status_code == 200
