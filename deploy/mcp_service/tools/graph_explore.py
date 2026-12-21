"""knowledge_list_entities / knowledge_get_entity_relations — graph exploration.

Both tools ride the space's graph endpoints: fuzzy label search
(/graph/label/search) + popular labels (/graph/label/popular) for entity
discovery, and GET /graphs (connected subgraph, max_depth=1) for the node
summary and the edges touching it. All calls are bounded by ``limit`` /
_MAX_NODES so a tool call can never materialize the whole graph.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .. import spaces_client
from .common import resolve_space

_MAX_NODES = 100  # /graphs accepts 1..1000; keep tool output bounded


def _node_summary(node: dict[str, Any]) -> dict[str, Any]:
    props = node.get("properties") or {}
    return {
        "entity_id": props.get("entity_id") or node.get("id"),
        "entity_type": props.get("entity_type"),
        "description": props.get("description"),
        "degree": props.get("degree"),
    }


def _edge_summary(edge: dict[str, Any]) -> dict[str, Any]:
    props = edge.get("properties") or {}
    return {
        "source": edge.get("source"),
        "target": edge.get("target"),
        "weight": props.get("weight"),
        "description": props.get("description"),
        "keywords": props.get("keywords"),
    }


async def _seed_node(space: dict[str, Any], label: str) -> dict[str, Any]:
    """The named node's summary (one /graphs call, single-node subgraph)."""
    sub = await spaces_client.space_get(
        space.get('internal_url', space['url']), "/graphs", params={"label": label, "max_depth": 1, "max_nodes": 1}
    )
    nodes = sub.get("nodes") or []
    return _node_summary(nodes[0]) if nodes else {"entity_id": label}


async def _labels(
    space: dict[str, Any], search: str | None, limit: int
) -> list[str]:
    """Candidate entity labels: fuzzy search when given, popular otherwise."""
    if search:
        path, params = "/graph/label/search", {"q": search, "limit": limit}
    else:
        path, params = "/graph/label/popular", {"limit": limit}
    labels = await spaces_client.space_get(space.get('internal_url', space['url']), path, params=params)
    return labels if isinstance(labels, list) else []


def register(mcp: FastMCP, ctx) -> None:
    @mcp.tool
    async def knowledge_list_entities(
        workspace: str,
        search: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """List entities in one knowledge graph. Give `search` to fuzzy-find
        entities by name (best when you know roughly what you are looking
        for); without it the most-connected entities come back. Use
        knowledge_get_entity_relations afterwards to dig around one."""
        space = await resolve_space(ctx, workspace)
        limit = min(max(limit, 1), 100)
        labels = await _labels(space, search, limit)
        entities = [await _seed_node(space, label) for label in labels]
        return {"workspace": workspace, "entities": entities}

    @mcp.tool
    async def knowledge_get_entity_relations(
        workspace: str,
        entity_name: str,
    ) -> dict[str, Any]:
        """List every relation of one entity (its direct neighbors in the
        knowledge graph), with weight, description and keywords per edge.
        Entity names are exactly what knowledge_list_entities returns."""
        space = await resolve_space(ctx, workspace)

        sub = await spaces_client.space_get(
            space.get('internal_url', space['url']),
            "/graphs",
            params={"label": entity_name, "max_depth": 1, "max_nodes": _MAX_NODES},
        )
        # The start node's own summary rides along (description/type), so
        # the caller does not need a second call to describe the entity.
        entity_summary = None
        for node in sub.get("nodes") or []:
            if node.get("id") == entity_name:
                entity_summary = _node_summary(node)
                break
        relations = [_edge_summary(e) for e in sub.get("edges") or []]
        return {
            "workspace": workspace,
            "entity": entity_summary or {"entity_id": entity_name},
            "relations": relations,
        }
