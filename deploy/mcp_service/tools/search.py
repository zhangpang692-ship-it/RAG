"""knowledge_search — cross-space retrieval over authorized knowledge graphs.

Non-streaming: fans out to every authorized space's /query/data with the
same WebUI query settings, merges the structured results (chunk ids
namespaced, references globally re-numbered), renders the merged context,
then ONE LLM completion aggregates it into a full answer. MCP tools return
complete results, so there is no streaming here (design §6 — progress
notifications are a possible phase-2 addition).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token

import gateway_query as gwq

from ..auth import authorized_workspaces
from ..context import GatewayContext


async def _run_cross_space(
    ctx: GatewayContext,
    claims: dict[str, Any] | None,
    query: str,
    workspace: str | None,
    top_k: int,
) -> dict[str, Any]:
    granted = authorized_workspaces(claims)
    spaces = ctx.authorized_spaces(granted, workspace)
    if not spaces:
        raise PermissionError(
            f"workspace {workspace!r} is not in your authorized list"
            if workspace
            else "no authorized workspaces"
        )
    data_by_ws, failed = await gwq.fan_out(
        spaces,
        {
            "query": query,
            "mode": "mix",
            "top_k": top_k,
            "chunk_top_k": 12,
            "max_entity_tokens": 6000,
            "max_relation_tokens": 8000,
            "max_total_tokens": 30000,
            "response_type": "Multiple Paragraphs",
            "enable_rerank": True,
        },
    )
    if not data_by_ws:
        raise RuntimeError("all authorized workspaces failed to respond")
    merged = gwq.merge_space_data(data_by_ws)
    context = gwq.render_merged_context(merged, "mix")
    env = gwq.load_llm_env(ctx.root_env_path)
    messages = gwq.build_messages(query, context, None, None)
    answer_parts: list[str] = []
    async for token in gwq.stream_llm_tokens(env, messages):
        answer_parts.append(token)
    return {
        "answer": "".join(answer_parts),
        "references": merged["references"],
        "failed_workspaces": failed,
    }


def register(mcp: FastMCP, ctx: GatewayContext) -> None:
    @mcp.tool
    async def knowledge_search(
        query: str,
        workspace: str | None = None,
        top_k: int = 10,
    ) -> dict[str, Any]:
        """Search across your authorized knowledge graphs (or one specific
        graph if `workspace` is given; omit it to search all of them).
        Returns a synthesized answer plus per-reference sources with the
        workspace each came from."""
        token = get_access_token()
        claims = token.claims if token else None
        return await _run_cross_space(ctx, claims, query, workspace, top_k)
