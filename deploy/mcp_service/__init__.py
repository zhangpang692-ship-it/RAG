"""MCP gateway package for the Knowledge-Center Manager.

Exposes the Knowledge-Center's cross-space retrieval as MCP (Model Context
Protocol) tools over Streamable HTTP, mounted by space_manager.py at /mcp.
Auth is the user's gateway API key — every tool call is verified against the
registry (SHA-256 -> lookup_key) and the authorized workspace list rides the
verified token's claims, so tools can never see beyond the key's grants.

Design: docs/design/GatewayMcpServiceDesign.md (§2 架构, §3 工具, §6 鉴权).

Layout:
- auth    — GatewayApiKeyVerifier (Bearer token = gateway API key) and the
            claims -> authorized-workspace helper.
- context — GatewayContext, the per-process dependency bundle (registry,
            spaces fetcher, root .env path) plus the grant/space filtering
            helper every tool shares.
- server  — create_gateway_mcp: FastMCP instance assembly.
- tools/  — one module per tool family; register_all wires them onto the
            FastMCP instance.

The package is importable only when fastmcp is installed; the ImportError
below is what space_manager.py catches to decide whether to mount /mcp
(MCP stays an optional surface — the Manager runs without it).

NOTE: the package is deliberately NOT named ``mcp`` — space_manager.py puts
this directory on sys.path, and a local ``mcp`` package would shadow the
``mcp`` SDK that fastmcp itself imports.
"""

from __future__ import annotations

try:
    from fastmcp import FastMCP  # noqa: F401
except ImportError as e:
    raise ImportError(
        "fastmcp is required for the MCP gateway. Install with: "
        "uv sync --extra mcp (or pip install fastmcp>=2)"
    ) from e

from .context import GatewayContext
from .server import ENGINE_NAME, create_gateway_mcp

__all__ = ["ENGINE_NAME", "GatewayContext", "create_gateway_mcp"]
