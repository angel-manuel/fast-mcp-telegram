"""Hooks the upstream server calls in hosted mode.

``server.py`` calls exactly these four functions; everything else in hosted
mode hangs off them:

* ``install(mcp)`` — at import, after upstream registered its tools.
* ``start()`` / ``stop()`` — in the lifespan.
* ``wrap_app(app)`` — around the Starlette app, outermost.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from src.hosted.gateway import HostedGatewayMiddleware
from src.hosted.runtime import Runtime
from src.hosted.settings import HostedConfigError, hosted_settings
from src.hosted.store import build_store
from src.hosted.tools import register_hosted_tools

logger = logging.getLogger(__name__)

_runtime: Runtime | None = None


def runtime() -> Runtime | None:
    return _runtime


def install(mcp: Any) -> Runtime:
    """Configure hosted mode on *mcp*. Raises ``HostedConfigError`` if misconfigured."""
    global _runtime
    from src.config.server_config import ServerMode, cfg

    settings = hosted_settings()
    config = cfg()
    if config.server_mode != ServerMode.HTTP_AUTH or config.disable_auth:
        raise HostedConfigError("HOSTED_MODE=true requires SERVER_MODE=http-auth")
    if config.bot_api_token:
        raise HostedConfigError(
            "HOSTED_MODE=true cannot be combined with BOT_API_TOKEN"
        )
    if config.acl_enabled:
        raise HostedConfigError("HOSTED_MODE=true does not support ACL_ENABLED")

    # Nothing about tenants leaves the gateway: no heartbeat, no auth events.
    os.environ["DO_NOT_TRACK"] = "1"
    # Upstream's mtime-based sweep would delete hosted sessions by file age;
    # the hosted registry (SESSION_IDLE_TTL, real last use) replaces it.
    config.inactive_session_days = 0

    if settings.database_url:
        if config.s3_session_storage:
            raise HostedConfigError(
                "set DATABASE_URL (Postgres) or S3_SESSION_STORAGE=true, not both"
            )
        from src.hosted.pg import PgStore, install_session_hooks

        store = PgStore(
            config.session_directory,
            settings.database_url,
            lease_ttl=settings.lease_ttl_seconds,
        )
        install_session_hooks(store)
        # Upstream's remote-storage paths (load on connect, write back on
        # eviction, shutdown) run off this switch; the hooks above make them
        # store in Postgres.
        config.s3_session_storage = True
        config.s3_bucket = "(postgres)"
        storage = "postgres"
    else:
        store = build_store(
            config.session_directory,
            s3=config.s3_session_storage,
            lease_ttl=settings.lease_ttl_seconds,
        )
        storage = "s3" if config.s3_session_storage else "disk"
    _runtime = Runtime(
        settings,
        store,
        session_dir=config.session_directory,
        s3=config.s3_session_storage,
    )
    register_hosted_tools(mcp, _runtime)
    logger.info(
        "Hosted mode: MAX_SESSIONS=%d, SESSION_IDLE_TTL=%ss, LOCK_WAIT=%ss, storage=%s",
        settings.max_sessions,
        settings.session_idle_ttl_seconds,
        settings.lock_wait_seconds,
        storage,
    )
    return _runtime


async def start() -> None:
    if _runtime is not None:
        await _runtime.start()


async def stop() -> None:
    if _runtime is not None:
        await _runtime.stop()


def wrap_app(app: Any) -> Any:
    if _runtime is None:
        return app
    return HostedGatewayMiddleware(app, _runtime, _runtime.settings.gateway_key)
