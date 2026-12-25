"""MCP tools and the pairing gate that exist only in hosted mode."""

from __future__ import annotations

import contextlib
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp.types import ToolAnnotations
from pydantic import Field

from src.hosted.pairing import NOT_PAIRING, SUCCESS
from src.hosted.runtime import Runtime
from src.hosted.tokens import SESSION_ID_RE

PAIRING_TOOLS = frozenset({"pairing_start", "pairing_complete", "session_close"})
# Upstream tools that must not run on a shared gateway: report_issue sends
# agent-written text to the upstream maintainer's collector.
REMOVED_TOOLS = ("report_issue",)

NOT_PAIRED = (
    "not_paired: this Telegram session is not paired yet. Call pairing_start, "
    "scan the code with the Telegram app, then call pairing_complete."
)

_DESC_PAIRING_START = (
    "Start pairing this session with a Telegram account through a QR login. "
    "Returns status 'awaiting_scan' and `code`, a tg://login URL to show as a "
    "QR code; scan it in Telegram > Settings > Devices > Link Desktop Device. "
    "Starting again replaces a pairing in flight. Returns 'already_paired' if "
    "the session is paired; call session_close first to pair another account."
)
_DESC_PAIRING_COMPLETE = (
    "Wait for the pairing started by pairing_start. Blocks up to wait_seconds "
    "until the state changes, then returns it: 'awaiting_scan' with a fresh "
    "`code` when Telegram rotated it (show the new one), 'success' with the "
    "account, 'password_required' when the account uses two-step verification, "
    "'timeout', 'error', or 'not_pairing'. wait_seconds=0 returns the current "
    "state at once."
)
_DESC_SESSION_CLOSE = (
    "DESTRUCTIVE and irreversible. Logs this session out of Telegram (removes "
    "it from the account's devices) and deletes everything stored for it. "
    "Requires confirm=true. The next call with the same bearer token starts a "
    "new, unpaired session that must be paired again."
)


def _current_sid() -> str:
    from fastmcp.server.dependencies import get_http_headers

    auth = get_http_headers(include={"authorization"}).get("authorization", "")
    scheme, _, sid = auth.partition(" ")
    if scheme.lower() != "bearer" or not SESSION_ID_RE.fullmatch(sid.strip()):
        raise ToolError("bearer_token: no session for this request")
    return sid.strip()


class PairingGateMiddleware(Middleware):
    """Refuse Telegram tools on sessions that are not paired yet."""

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        if context.message.name not in PAIRING_TOOLS and not (
            self._runtime.registry.is_paired(_current_sid())
        ):
            raise ToolError(NOT_PAIRED)
        return await call_next(context)


def register_hosted_tools(mcp: FastMCP, runtime: Runtime) -> None:
    for name in REMOVED_TOOLS:
        with contextlib.suppress(Exception):  # not registered in this build
            mcp.local_provider.remove_tool(name)

    mcp.add_middleware(PairingGateMiddleware(runtime))

    @mcp.tool(
        name="pairing_start",
        description=_DESC_PAIRING_START,
        annotations=ToolAnnotations(
            title="Start Telegram pairing",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def pairing_start() -> dict[str, Any]:
        sid = _current_sid()
        if runtime.registry.is_paired(sid):
            return {
                "status": "already_paired",
                "message": "This session is already paired. Call session_close first to pair another account.",
            }
        try:
            pairing = await runtime.pairing.start(sid)
        except Exception as e:
            raise ToolError(
                f"Could not start a Telegram QR login ({type(e).__name__})."
            ) from None
        return pairing.snapshot()

    @mcp.tool(
        name="pairing_complete",
        description=_DESC_PAIRING_COMPLETE,
        annotations=ToolAnnotations(
            title="Wait for Telegram pairing",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    async def pairing_complete(
        wait_seconds: Annotated[
            int,
            Field(ge=0, le=120, description="Seconds to wait for a change (0-120)."),
        ] = 60,
    ) -> dict[str, Any]:
        sid = _current_sid()
        pairing = await runtime.pairing.wait(sid, float(wait_seconds))
        if pairing is None:
            if runtime.registry.is_paired(sid):
                return {"status": SUCCESS, "message": "This session is paired."}
            return {
                "status": NOT_PAIRING,
                "message": "No pairing in progress. Call pairing_start.",
            }
        return pairing.snapshot()

    @mcp.tool(
        name="session_close",
        description=_DESC_SESSION_CLOSE,
        annotations=ToolAnnotations(
            title="Close Telegram session",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    async def session_close(
        confirm: Annotated[
            bool,
            Field(
                description="Must be true: the session and everything stored for it are deleted."
            ),
        ] = False,
    ) -> dict[str, Any]:
        if confirm is not True:
            raise ToolError(
                "session_close deletes this session and its data; pass confirm=true to proceed"
            )
        sid = _current_sid()
        remote_logout = await runtime.close_session(sid)
        return {"closed": True, "remote_logout": remote_logout}
