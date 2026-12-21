"""knowledge_get_document — read one document in full.

The MCP counterpart of the WebUI "view document" modal (GET
/documents/{doc_id}). ``content`` is null while the pipeline has not
written full_docs yet (pending / failed documents) — that is reported as
``content_available: false`` with the status, never as a tool failure,
mirroring the endpoint's contract.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .common import resolve_space

# Cap for the tool output: MCP clients choke on megabyte-sized tool
# results, and the full text is only ever a citation-verification aid here.
# A caller that needs more should download the source via the WebUI.
_MAX_CONTENT_CHARS = 20_000


def register(mcp: FastMCP, ctx) -> None:
    @mcp.tool
    async def knowledge_get_document(
        workspace: str,
        doc_id: str,
    ) -> dict[str, Any]:
        """Fetch one document's content by doc_id (as listed by
        knowledge_list_documents or cited in a knowledge_search answer).
        Returns the parsed text (truncated for very large documents), the
        processing status and whether an original file exists."""
        space = await resolve_space(ctx, workspace)

        from ..spaces_client import space_get

        payload = await space_get(space.get('internal_url', space['url']), f"/documents/{doc_id}")
        content = payload.get("content")
        truncated = False
        if isinstance(content, str) and len(content) > _MAX_CONTENT_CHARS:
            content = content[:_MAX_CONTENT_CHARS]
            truncated = True
        return {
            "workspace": workspace,
            "doc_id": doc_id,
            "status": payload.get("status"),
            "file_path": payload.get("file_path"),
            "has_original_file": payload.get("has_original_file"),
            "content_available": content is not None,
            "content": content,
            "content_truncated": truncated,
        }
