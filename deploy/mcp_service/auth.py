"""MCP authentication: the user's gateway API key as a Bearer token.

Pure token verification, no OAuth metadata endpoints (design §6): every MCP
request carries ``Authorization: Bearer <gateway API key>``, the verifier
hashes it (SHA-256) and looks it up in the gateway registry (enabled keys
only). On success the authorized workspace list rides the returned
AccessToken's ``claims`` — the MCP Context exposes it to tools, and tools
read their grants from THERE, never from client-supplied arguments, so a
caller cannot widen its reach by passing another workspace argument.
"""

from __future__ import annotations

import time
from typing import Any

from fastmcp.server.auth import TokenVerifier
from mcp.server.auth.provider import AccessToken

from gateway_registry import UserRegistryStore


class GatewayApiKeyVerifier(TokenVerifier):
    """Verify gateway API keys (lrag-…) presented as Bearer tokens.

    Every request is verified — MCP session establishment is NOT a
    persistent authorization. ``lookup_key`` covers enabled keys only and
    merges the ACCOUNT-level grant into ``workspaces``.
    """

    def __init__(self, registry: UserRegistryStore):
        # Pure token verification: no OAuth metadata endpoints (design §6).
        super().__init__()
        self._registry = registry

    async def verify_token(self, token: str) -> AccessToken | None:
        row = self._registry.lookup_key(token)
        if row is None:
            return None
        return AccessToken(
            token=token,
            client_id=row["user_id"],
            scopes=["knowledge:read"],
            expires_at=None,
            subject=row["user_id"],
            claims={
                "key_id": row["key_id"],
                "workspaces": row.get("workspaces", []),
                "ts": int(time.time()),
            },
        )


def authorized_workspaces(claims: dict[str, Any] | None) -> list[str]:
    """The granted workspace values for this call (empty = no access)."""
    if not claims:
        return []
    return list(claims.get("workspaces") or [])
