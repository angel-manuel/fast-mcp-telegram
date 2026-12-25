"""Session tokens and the session ids derived from them.

The bearer token a tenant sends is replaced at the edge (see ``gateway.py``)
by its session id: the unpadded base64url SHA-256 of the token. Everything
behind the gateway — file and object names, cache keys, log lines — only ever
sees the id. Tokens carry at least 32 characters of a URL-safe alphabet, so a
fast hash is enough: there is no low-entropy secret for a slow KDF to protect.

The id has the same shape as upstream's own bearer tokens (43 URL-safe
characters), so upstream's path validation accepts it unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import re

MIN_TOKEN_LEN = 32
MAX_TOKEN_LEN = 512
# Rejects long tokens that are obviously not random ("aaaa…", "abab…").
MIN_DISTINCT_TOKEN_CHARS = 8

_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def valid_token_shape(token: str) -> bool:
    """True if *token* is acceptable as a hosted session token."""
    return (
        MIN_TOKEN_LEN <= len(token) <= MAX_TOKEN_LEN
        and _TOKEN_RE.fullmatch(token) is not None
        and len(set(token)) >= MIN_DISTINCT_TOKEN_CHARS
    )


def session_id(token: str) -> str:
    """Stored form of *token*: base64url(SHA-256(token)) without padding."""
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
