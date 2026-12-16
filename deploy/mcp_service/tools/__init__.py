"""MCP tool registry — one module per tool family.

Each module exposes ``register(mcp, ctx)`` which defines its tool functions
(closures over the shared GatewayContext) and decorates them with
``@mcp.tool``. Adding a tool = new module here + one line in register_all.

Tool naming: design §3 mandates the ``knowledge_`` prefix (multiple MCP
servers may coexist in one client, and bare names like ``search`` would
collide).

Current families:
- graphs          — knowledge_list_authorized_graphs (cross-space discovery)
- search          — knowledge_search (cross-space retrieval, LLM-synthesized)
- documents       — knowledge_list_documents (one space's document list)
- document_detail — knowledge_get_document (one document's full content)
- graph_explore   — knowledge_list_entities / knowledge_get_entity_relations
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..context import GatewayContext
from . import document_detail, documents, graph_explore, graphs, search


def register_all(mcp: FastMCP, ctx: GatewayContext) -> None:
    graphs.register(mcp, ctx)
    search.register(mcp, ctx)
    documents.register(mcp, ctx)
    document_detail.register(mcp, ctx)
    graph_explore.register(mcp, ctx)
