"""Offline unit tests for the second-batch MCP tools.

Covers knowledge_list_documents / knowledge_get_document /
knowledge_list_entities / knowledge_get_entity_relations: response
projection, endpoint-boundary clamping, the content-available contract,
graph-shape summaries, and the grant deny path every tool shares.

Run: python -m pytest deploy/tests -p no:cacheprovider
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_DEPLOY = Path(__file__).resolve().parent.parent
if str(_DEPLOY) not in sys.path:
    sys.path.insert(0, str(_DEPLOY))

pytestmark = pytest.mark.offline

# Shared fixtures/helpers live in the first-batch test module.
from test_mcp_service import (  # noqa: E402
    FakeContext,
    create_gateway_mcp,
    call_tool,
    make_registry,
    make_spaces,
)


# ---------------------------------------------------------------------------
# knowledge_list_documents
# ---------------------------------------------------------------------------

class TestListDocuments:
    def _prime(self, monkeypatch, payload):
        """Patch spaces_client.space_post to record the body and return
        the given /documents/paginated payload."""
        import mcp_service.spaces_client as sc

        calls = {}

        async def fake_post(url, path, json_body):
            calls["url"], calls["path"], calls["body"] = url, path, json_body
            return payload

        monkeypatch.setattr(sc, "space_post", fake_post)
        return calls

    async def test_projects_paginated_response(self, tmp_path, monkeypatch):
        """Documents are projected to the tool's field list; total_count
        comes from pagination; workspace echoes the request."""
        payload = {
            "documents": [{
                "id": "doc-1", "file_path": "a.pdf", "status": "PROCESSED",
                "content_summary": "s", "content_length": 100,
                "chunks_count": 3, "created_at": "t1", "updated_at": "t2",
                "extra_field": "dropped",
            }],
            "pagination": {"total_count": 7},
        }
        calls = self._prime(monkeypatch, payload)
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_documents", grants=["proj_a"],
            workspace="proj_a",
        )
        assert result["total_count"] == 7
        assert result["workspace"] == "proj_a"
        assert result["documents"][0] == {
            "doc_id": "doc-1", "file_path": "a.pdf", "status": "PROCESSED",
            "content_summary": "s", "content_length": 100,
            "chunks_count": 3, "created_at": "t1", "updated_at": "t2",
        }
        assert calls["path"] == "/documents/paginated"
        assert calls["body"]["page"] == 1

    async def test_limit_clamped_to_endpoint_bounds(self, tmp_path, monkeypatch):
        """page_size is validated 10-200 by the endpoint — the tool clamps
        instead of letting 422 surface as a tool error."""
        calls = self._prime(monkeypatch, {"documents": [], "pagination": {}})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        await call_tool(
            mcp, "knowledge_list_documents", grants=["proj_a"],
            workspace="proj_a", limit=2,
        )
        assert calls["body"]["page_size"] == 10
        await call_tool(
            mcp, "knowledge_list_documents", grants=["proj_a"],
            workspace="proj_a", limit=500,
        )
        assert calls["body"]["page_size"] == 200

    async def test_status_filter_forwarded(self, tmp_path, monkeypatch):
        calls = self._prime(monkeypatch, {"documents": [], "pagination": {}})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        await call_tool(
            mcp, "knowledge_list_documents", grants=["proj_a"],
            workspace="proj_a", status_filter="processed",
        )
        assert calls["body"]["status_filters"] == ["processed"]

    async def test_workspace_outside_grants_raises(self, tmp_path, monkeypatch):
        self._prime(monkeypatch, {})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(
                mcp, "knowledge_list_documents", grants=["proj_a"],
                workspace="secret",
            )


# ---------------------------------------------------------------------------
# knowledge_get_document
# ---------------------------------------------------------------------------

class TestGetDocument:
    def _prime(self, monkeypatch, payload):
        import mcp_service.spaces_client as sc

        async def fake_get(url, path, params=None):
            return payload

        monkeypatch.setattr(sc, "space_get", fake_get)

    async def test_full_content_passthrough(self, tmp_path, monkeypatch):
        self._prime(monkeypatch, {
            "id": "doc-1", "status": "PROCESSED", "file_path": "a.pdf",
            "content": "full text", "has_original_file": True,
        })
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_get_document", grants=["proj_a"],
            workspace="proj_a", doc_id="doc-1",
        )
        assert result["content_available"] is True
        assert result["content"] == "full text"
        assert result["content_truncated"] is False
        assert result["has_original_file"] is True

    async def test_pending_document_reports_content_unavailable(self, tmp_path, monkeypatch):
        """content=null means "not written yet" (pending/failed docs) —
        reported as content_available=false, never an error."""
        self._prime(monkeypatch, {
            "id": "doc-2", "status": "PENDING", "content": None,
        })
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_get_document", grants=["proj_a"],
            workspace="proj_a", doc_id="doc-2",
        )
        assert result["content_available"] is False
        assert result["content"] is None
        assert result["status"] == "PENDING"

    async def test_oversized_content_truncated(self, tmp_path, monkeypatch):
        self._prime(monkeypatch, {"content": "x" * 25_000, "status": "PROCESSED"})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_get_document", grants=["proj_a"],
            workspace="proj_a", doc_id="doc-1",
        )
        assert result["content_truncated"] is True
        assert len(result["content"]) == 20_000

    async def test_workspace_outside_grants_raises(self, tmp_path, monkeypatch):
        self._prime(monkeypatch, {})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(
                mcp, "knowledge_get_document", grants=["proj_a"],
                workspace="secret", doc_id="doc-1",
            )


# ---------------------------------------------------------------------------
# knowledge_list_entities / knowledge_get_entity_relations
# ---------------------------------------------------------------------------

def _prime_graph_client(monkeypatch, *, search_labels=None, popular_labels=None,
                        subgraphs=None):
    """Patch space_get keyed by path: label search/popular list + /graphs
    subgraph payloads (dict label -> response)."""
    import mcp_service.spaces_client as sc

    calls = []
    subgraphs = subgraphs or {}

    async def fake_get(url, path, params=None):
        calls.append((path, params))
        if path == "/graph/label/search":
            return search_labels or []
        if path == "/graph/label/popular":
            return popular_labels or []
        if path == "/graphs":
            return subgraphs.get((params or {}).get("label"), {"nodes": [], "edges": []})
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(sc, "space_get", fake_get)
    return calls


def _sub(label, etype="person", desc="d", degree=2):
    return {
        "nodes": [{"id": label, "labels": [label],
                   "properties": {"entity_id": label, "entity_type": etype,
                                  "description": desc, "degree": degree}}],
        "edges": [],
    }


class TestListEntities:
    async def test_popular_labels_resolved_to_node_summaries(self, tmp_path, monkeypatch):
        calls = _prime_graph_client(
            monkeypatch,
            popular_labels=["Alpha", "Beta"],
            subgraphs={"Alpha": _sub("Alpha"), "Beta": _sub("Beta", etype="org")},
        )
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_entities", grants=["proj_a"],
            workspace="proj_a",
        )
        assert [e["entity_id"] for e in result["entities"]] == ["Alpha", "Beta"]
        assert result["entities"][0]["entity_type"] == "person"
        assert calls[0][0] == "/graph/label/popular"

    async def test_search_uses_label_search_path(self, tmp_path, monkeypatch):
        calls = _prime_graph_client(
            monkeypatch,
            search_labels=["Alpha"],
            subgraphs={"Alpha": _sub("Alpha")},
        )
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_entities", grants=["proj_a"],
            workspace="proj_a", search="alp",
        )
        assert calls[0] == ("/graph/label/search", {"q": "alp", "limit": 20})
        assert [e["entity_id"] for e in result["entities"]] == ["Alpha"]

    async def test_workspace_outside_grants_raises(self, tmp_path, monkeypatch):
        _prime_graph_client(monkeypatch, popular_labels=["Alpha"])
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(
                mcp, "knowledge_list_entities", grants=["proj_a"],
                workspace="secret",
            )


class TestGetEntityRelations:
    async def test_edges_and_entity_summary_returned(self, tmp_path, monkeypatch):
        subgraph = {
            "nodes": [
                {"id": "Alpha", "labels": ["Alpha"],
                 "properties": {"entity_id": "Alpha", "entity_type": "person",
                                "description": "the subject", "degree": 2}},
                {"id": "Beta", "labels": ["Beta"],
                 "properties": {"entity_id": "Beta", "entity_type": "org",
                                "description": "neighbor", "degree": 1}},
            ],
            "edges": [{
                "source": "Alpha", "target": "Beta", "type": "RELATED",
                "properties": {"weight": 2.0, "description": "works at",
                               "keywords": "job"},
            }],
        }
        _prime_graph_client(monkeypatch, subgraphs={"Alpha": subgraph})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_get_entity_relations", grants=["proj_a"],
            workspace="proj_a", entity_name="Alpha",
        )
        assert result["entity"]["entity_id"] == "Alpha"
        assert result["entity"]["description"] == "the subject"
        rel = result["relations"][0]
        assert rel["source"] == "Alpha"
        assert rel["target"] == "Beta"
        assert rel["weight"] == 2.0

    async def test_unknown_entity_returns_empty_relations(self, tmp_path, monkeypatch):
        """A name that matches no node degrades to an empty relation list —
        not an error (the client may have a stale name)."""
        _prime_graph_client(monkeypatch, subgraphs={})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_get_entity_relations", grants=["proj_a"],
            workspace="proj_a", entity_name="Ghost",
        )
        assert result["relations"] == []
        assert result["entity"] == {"entity_id": "Ghost"}

    async def test_workspace_outside_grants_raises(self, tmp_path, monkeypatch):
        _prime_graph_client(monkeypatch, popular_labels=[])
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(
                mcp, "knowledge_get_entity_relations", grants=["proj_a"],
                workspace="secret", entity_name="Alpha",
            )
