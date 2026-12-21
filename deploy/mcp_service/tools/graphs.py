"""knowledge_list_authorized_graphs — discover what this key may query.

The first tool an MCP client should call: it answers "which knowledge
graphs exist for my API key" so the model can name a ``workspace`` in
subsequent knowledge_search calls instead of guessing.

Response shapes consumed here (lightrag/api/routers/document_routes.py):
``GET /documents/status_counts`` returns ``{"status_counts": {...}}`` with
lowercase status keys plus an ``"all"`` total. A successful fetch doubles
as the online signal — discover_spaces() rows carry no health field, so
"the space answered" is the honest liveness test.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token

from ..auth import authorized_workspaces
from ..context import GatewayContext


async def _fetch_stats(client: httpx.AsyncClient, s: dict[str, Any]) -> dict[str, Any] | None:
    """GET /documents/status_counts for one space; ``None`` = unreachable."""
    try:
        resp = await client.get(f"{s.get('internal_url', s['url'])}/documents/status_counts", timeout=8)
        if resp.status_code == 200:
            return resp.json()
    except (httpx.HTTPError, OSError):
        pass
    return None


def register(mcp: FastMCP, ctx: GatewayContext) -> None:
    @mcp.tool
    async def knowledge_list_authorized_graphs() -> dict[str, Any]:
        """List the knowledge graphs your API key is authorized to query,
        with document counts and online status. Call this first to discover
        what you can search."""
        token = get_access_token()
        granted = authorized_workspaces(token.claims if token else None)
        spaces = ctx.authorized_spaces(granted)
        async with httpx.AsyncClient(timeout=10) as client:
            results = await asyncio.gather(
                *(_fetch_stats(client, s) for s in spaces),
                return_exceptions=True,
            )
        graphs = []
        for s, r in zip(spaces, results):
            stats = r if isinstance(r, dict) else None
            counts = (stats or {}).get("status_counts") or {}
            graphs.append(
                {
                    "workspace": s["workspace"],
                    "name": s["name"],
                    "display": s["display"],
                    "url": s["url"],
                    "documents": counts.get("all"),
                    "online": stats is not None,
                }
            )
        return {"graphs": graphs}
