"""Per-call space resolution shared by every single-space tool.

One function, one rule: the workspace argument must sit inside the API
key's grant list (access-token claims -> GatewayContext.authorized_spaces).
An empty result raises PermissionError — the MCP layer maps it to an error
result — never a silent empty answer (which would read as "no data" and
invite retrying with guessed workspaces).
"""

from __future__ import annotations

from fastmcp.server.dependencies import get_access_token

from ..auth import authorized_workspaces


async def resolve_space(ctx, workspace: str | None):
    """Resolve the request's access token to the one authorized space, or
    raise. No context parameter: fastmcp 4.x exposes the verified token via
    the request-scoped get_access_token() dependency, not the tool Context."""
    token = get_access_token()
    claims = token.claims if token else None
    spaces = ctx.authorized_spaces(authorized_workspaces(claims), workspace)
    if not spaces:
        raise PermissionError(
            f"workspace {workspace!r} is not in your authorized list"
            if workspace
            else "no authorized workspaces"
        )
    return spaces[0]
