"""knowledge_list_documents — what material does a knowledge graph hold?

Lets the AI answer "这个库里有什么资料" and name doc_ids for
knowledge_get_document. Mirrors the WebUI document list (POST
/documents/paginated), bounded to one page per call so a tool call can
never materialize an unbounded listing.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .common import resolve_space


def register(mcp: FastMCP, ctx) -> None:
    @mcp.tool
    async def knowledge_list_documents(
        workspace: str,
        status_filter: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List documents in one knowledge graph (title, status, timestamps,
        doc_id). Use status_filter (processed/pending/processing/failed) to
        focus; omit it for everything. The result is capped at `limit`
        entries — use knowledge_get_document to read one in full."""
        space = await resolve_space(ctx, workspace)

        from ..spaces_client import space_post

        body: dict[str, Any] = {
            "page": 1,
            "page_size": min(max(limit, 10), 200),
            "sort_field": "updated_at",
            "sort_direction": "desc",
        }
        # The endpoint validates status_filters as DocStatus values
        # (lowercase enum values); anything else is forwarded unchecked —
        # the space answers 422 and the tool surfaces it verbatim.
        if status_filter:
            body["status_filters"] = [status_filter]
        payload = await space_post(space.get('internal_url', space['url']), "/documents/paginated", body)

        docs = []
        for d in (payload.get("documents") or [])[:limit]:
            docs.append(
                {
                    "doc_id": d.get("id"),
                    "file_path": d.get("file_path"),
                    "status": d.get("status"),
                    "content_summary": d.get("content_summary"),
                    "content_length": d.get("content_length"),
                    "chunks_count": d.get("chunks_count"),
                    "created_at": d.get("created_at"),
                    "updated_at": d.get("updated_at"),
                }
            )
        total = (payload.get("pagination") or {}).get("total_count")
        return {"workspace": workspace, "total_count": total, "documents": docs}
