"""FastMCP instance assembly for the Knowledge-Center MCP gateway.

create_gateway_mcp is the only entry point space_manager.py calls: it builds
the GatewayContext, the FastMCP instance (the Streamable HTTP ASGI app is
produced later by ``.http_app()`` at mount time), the auth verifier, and
registers every tool from tools/.
"""

from __future__ import annotations

from fastmcp import FastMCP

from .auth import GatewayApiKeyVerifier
from .context import GatewayContext
from .tools import register_all

ENGINE_NAME = "knowledge-center"


def create_gateway_mcp(
    registry,
    manager_base_url: str,
    spaces_fetcher,
    root_env_path: str | None = None,
) -> FastMCP:
    """Build the FastMCP instance with all registered tools.

    registry: gateway_registry.UserRegistryStore — API key -> grants lookup
      (shared with the Manager's REST endpoints, one source of truth).
    spaces_fetcher: sync callable returning discover_spaces() rows
      ({name, display, workspace, url, ...}), injected so tools map
      workspace ids to space URLs for internal fan-out calls.
    manager_base_url: the Manager's own base URL — reserved for tools that
      need to call the Manager itself (nothing does today).
    root_env_path: root .env location for the gateway-side LLM binding.
    """
    ctx = GatewayContext(
        registry=registry,
        spaces_fetcher=spaces_fetcher,
        manager_base_url=manager_base_url,
        root_env_path=root_env_path,
    )
    mcp = FastMCP(
        name=ENGINE_NAME,
        instructions=(
            "Knowledge-Center MCP: query multiple knowledge graphs the API "
            "key is authorized for. Start with knowledge_list_authorized_"
            "graphs to see which graphs exist, then knowledge_search with a "
            "workspace or without one to search across all of them."
        ),
        auth=GatewayApiKeyVerifier(registry),
    )
    register_all(mcp, ctx)
    return mcp
