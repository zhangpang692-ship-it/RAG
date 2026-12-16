"""MCP gateway E2E: fastmcp Client over Streamable HTTP against the live
Manager (127.0.0.1:9630/mcp).

Matrix (design §7):
1. tools/list without a key          -> 401
2. tools/list with a bad key         -> 401
3. valid key: tools/list             -> the six knowledge_* tools
4. valid key: knowledge_list_authorized_graphs -> only granted workspaces
5. valid key: knowledge_search (granted workspace)  -> answer + references
6. valid key: search on an UNGRANTED workspace    -> PermissionError (403)
7. key lifecycle: mint (registry) -> use -> revoke -> use fails

Run: .venv/Scripts/python.exe deploy/tests/run_mcp_e2e.py
Requires: Manager running with the new mcp_service code.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_DEPLOY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_DEPLOY))

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

import gateway_registry as gw_reg

MCP_URL = "http://127.0.0.1:9630/mcp/"

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(f"{name}{' — ' + detail if detail else ''}")
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


async def list_tools(api_key: str | None) -> tuple[int, list[str]]:
    """One tools/list round-trip; returns (status, tool_names|error)."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    transport = StreamableHttpTransport(url=MCP_URL, headers=headers)
    async with Client(transport=transport) as client:
        tools = await client.list_tools()
        return 200, sorted(t.name for t in tools)


async def call_search(api_key: str, query: str, workspace: str | None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    transport = StreamableHttpTransport(url=MCP_URL, headers=headers)
    args: dict = {"query": query}
    if workspace is not None:
        args["workspace"] = workspace
    async with Client(transport=transport) as client:
        result = await client.call_tool("knowledge_search", args)
        if result.is_error:
            raise RuntimeError(result.content[0].text[:200] if result.content else "tool error")
        return result.data


async def call_graphs(api_key: str) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    transport = StreamableHttpTransport(url=MCP_URL, headers=headers)
    async with Client(transport=transport) as client:
        result = await client.call_tool("knowledge_list_authorized_graphs", {})
        if result.is_error:
            raise RuntimeError(result.content[0].text[:200] if result.content else "tool error")
        return result.data


async def raw_post(api_key: str | None) -> int:
    """Raw initialize POST — for the 401 matrix the Client raises before we
    can observe the status, so hit the endpoint directly."""
    body = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26",
                   "capabilities": {}, "clientInfo": {"name": "e2e", "version": "0"}},
    }
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(MCP_URL, json=body, headers=headers)
        return resp.status_code


async def main() -> None:
    store, backend = gw_reg.create_registry_store(_DEPLOY.parent / ".env")

    # --- key lifecycle: mint a throwaway user + key for the E2E -----------
    user = store.create_user("mcp-e2e-tmp", "e2e-password-123", role="user")
    store.set_user_grants(user["user_id"], ["proj_a"])
    key = store.mint_user_key(user["user_id"], [])
    plaintext = key["key"]
    print(f"E2E identity minted: user={user['user_id']} grants=['proj_a'] key_prefix={key['key_prefix']}…")

    try:
        # 1. no key -> rejected
        status = await raw_post(None)
        check("no key -> 401", status == 401, f"HTTP {status}")

        # 2. bad key -> rejected
        status = await raw_post("lrag-not-a-real-key-000000")
        check("bad key -> 401", status == 401, f"HTTP {status}")

        # 3. valid key -> tools list
        status, tools = (200, [])
        try:
            _, tools = await list_tools(plaintext)
            check("valid key -> tools/list", len(tools) == 6, f"{len(tools)} tools: {tools}")
        except Exception as e:
            check("valid key -> tools/list", False, f"{type(e).__name__}: {e}")

        # 4. authorized graphs reflect grants
        try:
            data = await call_graphs(plaintext)
            ws = [g["workspace"] for g in data["graphs"]]
            check("list_authorized_graphs honors grants",
                  ws == ["proj_a"], f"workspaces={ws}")
        except Exception as e:
            check("list_authorized_graphs honors grants", False, f"{type(e).__name__}: {e}")

        # 5. search over a granted workspace
        try:
            data = await call_search(plaintext, "项目A知识库里有什么内容？", "proj_a")
            ok = bool(data.get("answer")) and isinstance(data.get("references"), list)
            check("search (granted ws) returns answer+references", ok,
                  f"answer={len(data.get('answer', ''))} chars, refs={len(data.get('references', []))}, "
                  f"failed={data.get('failed_workspaces')}")
        except Exception as e:
            check("search (granted ws) returns answer+references", False, f"{type(e).__name__}: {e}")

        # 6. search on an ungranted workspace -> error, not data
        try:
            data = await call_search(plaintext, "test", "JIRA_bill")
            check("search (ungranted ws) denied", False, f"UNEXPECTED SUCCESS: {str(data)[:100]}")
        except Exception as e:
            msg = str(e)
            denied = "not in your authorized list" in msg or "Permission" in msg
            check("search (ungranted ws) denied", denied, f"{type(e).__name__}: {msg[:120]}")

        # 7. revoke -> next call fails
        store.revoke_key(key["key_id"])
        try:
            _, tools = await list_tools(plaintext)
            check("revoked key -> rejected", False, f"tools still listed: {tools}")
        except Exception as e:
            check("revoked key -> rejected", True, f"{type(e).__name__} (expected)")

        # 8. status endpoint sanity
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get("http://127.0.0.1:9630/api/manager/mcp_status")
            st = resp.json()
            check("mcp_status enabled with 6 tools",
                  st.get("enabled") is True and len(st.get("tools", [])) == 6,
                  f"enabled={st.get('enabled')}, tools={len(st.get('tools', []))}")
    finally:
        # clean up the throwaway user (revoke already done above)
        data = store.load()
        data["users"] = [u for u in data["users"] if u["user_id"] != user["user_id"]]
        data["keys"] = [k for k in data["keys"] if k["user_id"] != user["user_id"]]
        store.save(data)
        print(f"E2E identity cleaned up: user={user['user_id']}")

    print()
    print(f"=== {len(PASS)} passed, {len(FAIL)} failed ===")
    if FAIL:
        for f in FAIL:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
