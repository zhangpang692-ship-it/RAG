"""Per-process dependency bundle and grant filtering shared by MCP tools.

Tools never reach into module globals: everything environment-specific
(the registry, the spaces fetcher, where the root .env lives) rides one
GatewayContext instance that server.create_gateway_mcp builds and hands to
each tool registration — tests construct their own with fakes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

# discover_spaces()-shaped rows: {name, display, port, url, workspace, ...}
SpacesFetcher = Callable[[], list[dict[str, Any]]]

# deploy/mcp_service/context.py -> mcp_service/ -> deploy/ -> project root
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class GatewayContext:
    """Everything a tool needs besides the request itself."""

    def __init__(
        self,
        registry,
        spaces_fetcher: SpacesFetcher,
        manager_base_url: str = "",
        root_env_path: str | Path | None = None,
    ):
        self.registry = registry
        self.spaces_fetcher = spaces_fetcher
        self.manager_base_url = manager_base_url
        self.root_env_path = (
            Path(root_env_path) if root_env_path else _PROJECT_ROOT / ".env"
        )

    def authorized_spaces(
        self, granted: list[str], workspace: str | None = None
    ) -> list[dict[str, Any]]:
        """Spaces this call may touch: grant list ∩ discover_spaces(),
        narrowed to ``workspace`` when one is named.

        Grants hold WORKSPACE values (``''`` = the main space). An empty
        result means "not authorized" — tools turn that into a
        PermissionError so the caller sees a 403-equivalent, never a silent
        empty answer (which would read as "no data" and invite retrying
        with guessed workspaces).
        """
        wanted = set(granted)
        if workspace is not None:
            wanted &= {workspace}
        return [
            s for s in self.spaces_fetcher()
            if (s["workspace"] or "") in wanted
        ]
