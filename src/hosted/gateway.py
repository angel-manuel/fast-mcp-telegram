"""ASGI middleware in front of the whole app in hosted mode.

Order of checks for every HTTP request:

1. ``GET /health`` (or ``/healthz``) answers ``{"status": ...}`` and nothing
   else, without a key. ``/mcp`` is an alias of upstream's ``/v1/mcp``.
2. ``X-Gateway-Key`` must match ``GATEWAY_KEY`` (constant-time) → else ``401``.
3. The web setup pages, ``/download-config`` and URL-path token auth do not
   exist in hosted mode → ``404``.
4. Until this process owns the session store → ``503 starting``.
5. A bearer token must be well-formed → else ``401 invalid_token``. It is
   replaced by its session id before the request goes any further, so no
   code behind this middleware ever sees the raw token.
6. On the MCP endpoint an unknown token creates an unpaired session
   (``503 session_limit`` past ``MAX_SESSIONS``). Other routes never create
   sessions, and refuse unpaired ones (``403 not_paired``).

``X-Telegram-Password`` (the account's two-step verification password) is
taken off every request before anything behind this middleware sees it. On
the MCP endpoint, for a session that is not paired yet, it is handed to the
pairing manager, which holds it in memory for one pairing window and uses it
only if Telegram asks for it after the scan. It is never stored or logged.
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from src.hosted.registry import SessionLimitError
from src.hosted.runtime import READY, Runtime
from src.hosted.tokens import session_id, valid_token_shape

logger = logging.getLogger(__name__)

MCP_PATH = "/v1/mcp"
# Overslash's gateway contract (shared with whatsapp-mcp-docker): MCP at
# /mcp, liveness at /healthz. Served as aliases of upstream's paths.
MCP_ALIAS = "/mcp"
HEALTH_PATHS = frozenset({"/health", "/healthz"})
DISABLED_PREFIXES = ("/setup", "/download-config", "/v1/url_auth")
PASSWORD_HEADER = b"x-telegram-password"
# Telegram caps the cloud password well below this; anything longer is not one.
MAX_PASSWORD_BYTES = 1024


def _is_under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


async def _respond(
    send: Any, status: int, body: dict[str, Any], headers: list | None = None
) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (b"cache-control", b"no-store"),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def _header(scope: dict[str, Any], name: bytes) -> bytes | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value
    return None


class HostedGatewayMiddleware:
    def __init__(self, app: Any, runtime: Runtime, gateway_key: str) -> None:
        self.app = app
        self.runtime = runtime
        self._key = gateway_key.encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # No websocket routes exist; refuse rather than pass anything through.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return

        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET")
        if _is_under(path, MCP_ALIAS):
            path = "/v1" + path
            scope = {**scope, "path": path, "raw_path": path.encode()}

        if path in HEALTH_PATHS and method in ("GET", "HEAD"):
            await _respond(
                send,
                200,
                {"status": "ok" if self.runtime.ready else self.runtime.state},
            )
            return

        disabled = next((p for p in DISABLED_PREFIXES if _is_under(path, p)), None)
        if disabled:
            # These paths can carry a raw token (/v1/url_auth/<token>/…,
            # /download-config/<token>). The server's access log reads this
            # same scope, so redact it in place before answering anything.
            scope["path"] = disabled + "/-"
            scope["raw_path"] = scope["path"].encode()
            scope["query_string"] = b""

        presented = _header(scope, b"x-gateway-key") or b""
        if not hmac.compare_digest(presented, self._key):
            await _respond(
                send,
                401,
                {
                    "error": "gateway_key",
                    "message": "X-Gateway-Key is missing or wrong",
                },
            )
            return

        if disabled:
            await _respond(send, 404, {"error": "not_found"})
            return

        # Off the request before anything else can read or log it.
        password_raw = _header(scope, PASSWORD_HEADER)
        if password_raw is not None:
            scope = {
                **scope,
                "headers": [
                    (k, v)
                    for k, v in scope.get("headers") or []
                    if k.lower() != PASSWORD_HEADER
                ],
            }
        password: str | None = None
        if password_raw:
            try:
                password = password_raw.decode("utf-8")
            except UnicodeDecodeError:
                password = None
            if password is None or len(password_raw) > MAX_PASSWORD_BYTES:
                del password_raw
                await _respond(
                    send,
                    400,
                    {
                        "error": "invalid_password_header",
                        "message": "X-Telegram-Password must be UTF-8, at most 1024 bytes",
                    },
                )
                return
        del password_raw

        if self.runtime.state != READY:
            await _respond(
                send,
                503,
                {
                    "error": "starting",
                    "message": "the gateway is not serving sessions yet",
                },
                [(b"retry-after", b"5")],
            )
            return

        auth = _header(scope, b"authorization")
        if auth is None:
            if _is_under(path, MCP_PATH):
                await _respond(
                    send,
                    401,
                    {
                        "error": "bearer_token",
                        "message": "Authorization: Bearer <session token> is required",
                    },
                )
                return
            await self.app(scope, receive, send)
            return

        scheme, _, token = auth.decode("latin-1").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not valid_token_shape(token):
            await _respond(
                send,
                401,
                {
                    "error": "invalid_token",
                    "message": "the session token must be 32-512 URL-safe characters",
                },
            )
            return
        sid = session_id(token)
        del token

        if _is_under(path, MCP_PATH):
            try:
                _, created = await self.runtime.registry.ensure(sid)
            except SessionLimitError:
                await _respond(
                    send,
                    503,
                    {
                        "error": "session_limit",
                        "message": "this gateway holds the maximum number of sessions",
                    },
                )
                return
            if created:
                logger.info("Created unpaired session %s...", sid[:8])
        elif self.runtime.registry.get(sid) is None:
            await _respond(send, 401, {"error": "unknown_session"})
            return
        elif not self.runtime.registry.is_paired(sid):
            await _respond(
                send,
                403,
                {
                    "error": "not_paired",
                    "message": "pair this session with pairing_start first",
                },
            )
            return

        if (
            password
            and _is_under(path, MCP_PATH)
            and not self.runtime.registry.is_paired(sid)
        ):
            self.runtime.pairing.offer_password(sid, password)
        del password

        await self.runtime.registry.touch(sid)

        headers = [
            (k, v)
            for k, v in scope.get("headers") or []
            if k.lower() != b"authorization"
        ]
        headers.append((b"authorization", f"Bearer {sid}".encode()))
        await self.app({**scope, "headers": headers}, receive, send)
