"""Offline unit tests for the deploy/mcp_service MCP gateway.

These exercise the tool functions directly (FunctionTool.fn) rather than
over the wire — the wire-level behavior (Streamable HTTP, auth handshake,
JSON-RPC) is the E2E scripts' job. What is pinned here:

- the auth layer: valid key -> claims with account grants, unknown /
  disabled key -> None (fail closed);
- the grant filter: grants ∩ discover_spaces(), workspace narrowing, and
  the deny case raising instead of returning an empty answer;
- the tools' response shapes: the /documents/status_counts contract
  ({"status_counts": {...}}) and workspace attribution;
- tool schemas: the ``context`` parameter never leaks into the client-
  visible schema (fastmcp injects it only when annotated as Context).

Run: python -m pytest deploy/tests -p no:cacheprovider
Standalone from the main suite: the root pyproject pins testpaths = tests,
so recursive runs never collect deploy/.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

_DEPLOY = Path(__file__).resolve().parent.parent
if str(_DEPLOY) not in sys.path:
    sys.path.insert(0, str(_DEPLOY))

pytestmark = pytest.mark.offline

from gateway_registry import ManagerJsonStore  # noqa: E402

from mcp_service import create_gateway_mcp  # noqa: E402
from mcp_service.auth import GatewayApiKeyVerifier, authorized_workspaces  # noqa: E402
from mcp_service.context import GatewayContext  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes — GatewayContext takes plain callables and tools take a plain
# context object, so no network and no fastmcp Context internals anywhere.
# ---------------------------------------------------------------------------

def make_spaces():
    """discover_spaces()-shaped rows; the main space has workspace ''."""
    return [
        {"name": "main", "display": "主空间", "workspace": "", "url": "http://s0"},
        {"name": "proj_a", "display": "项目A", "workspace": "proj_a", "url": "http://s1"},
        {"name": "jira", "display": "JIRA", "workspace": "jira", "url": "http://s2"},
        {"name": "secret", "display": "机密库", "workspace": "secret", "url": "http://s3"},
    ]


class FakeContext:
    """Stand-in for fastmcp Context: fixed claims, records nothing else."""

    def __init__(self, workspaces):
        self.claims = {"workspaces": list(workspaces), "key_id": "k-test"}

    async def get_access_token(self):
        if self.claims is None:
            return None
        return type("T", (), {"claims": self.claims})()


def make_registry(tmp_path: Path, *, enabled=True, grants=("proj_a",)):
    """A real ManagerJsonStore in tmp_path with one user + one key.

    Returns (store, plaintext_key). The registry is the same implementation
    the Manager runs, so SHA-256 lookup / grant merge / enabled filtering
    are exercised for real.
    """
    store = ManagerJsonStore(tmp_path / "reg.json")
    user = store.create_user("tester", "password123", role="user")
    store.set_user_grants(user["user_id"], list(grants))
    key = store.mint_user_key(user["user_id"], [])
    if not enabled:
        store.revoke_key(key["key_id"])
    return store, key["key"]


def make_ctx(spaces=None):
    return GatewayContext(
        registry=None,
        spaces_fetcher=spaces or make_spaces,
        manager_base_url="http://manager.test",
        root_env_path=Path(tempfile.mkdtemp()) / "no_such_env.env",
    )


async def call_tool(mcp, name, grants=None, **kwargs):
    """Invoke a registered tool function directly, bypassing the wire.

    ``grants`` is the authorized-workspace list the request-scoped
    get_access_token() dependency returns for this call (patched here).
    """
    import fastmcp.server.dependencies as dep_mod
    import mcp_service.tools.common as common_mod
    import mcp_service.tools.graphs as graphs_mod
    import mcp_service.tools.search as search_mod

    class _FakeToken:
        claims = {"workspaces": list(grants or []), "key_id": "k-test"}

    def fake_get():
        return _FakeToken()

    patches = [dep_mod, common_mod, graphs_mod, search_mod]
    originals = [(mod, getattr(mod, "get_access_token")) for mod in patches]
    for mod in patches:
        mod.get_access_token = fake_get
    try:
        tool = await mcp.get_tool(name)
        return await tool.fn(**kwargs)
    finally:
        for mod, orig in originals:
            mod.get_access_token = orig


# ---------------------------------------------------------------------------
# Auth layer
# ---------------------------------------------------------------------------

class TestGatewayApiKeyVerifier:
    async def test_valid_key_yields_claims_with_account_grants(self, tmp_path):
        store, plaintext = make_registry(tmp_path, grants=("proj_a", "jira"))
        verifier = GatewayApiKeyVerifier(store)
        token = await verifier.verify_token(plaintext)
        assert token is not None
        assert token.claims["workspaces"] == ["proj_a", "jira"]
        assert token.claims["key_id"].startswith("key-")

    async def test_unknown_key_returns_none(self, tmp_path):
        store, plaintext = make_registry(tmp_path)
        verifier = GatewayApiKeyVerifier(store)
        assert await verifier.verify_token("lrag-definitely-not-a-key") is None

    async def test_disabled_key_returns_none(self, tmp_path):
        store, plaintext = make_registry(tmp_path, enabled=False)
        verifier = GatewayApiKeyVerifier(store)
        assert await verifier.verify_token(plaintext) is None

    async def test_empty_or_missing_claims_mean_no_access(self):
        assert authorized_workspaces(None) == []
        assert authorized_workspaces({}) == []
        assert authorized_workspaces({"workspaces": None}) == []


# ---------------------------------------------------------------------------
# Grant filtering (GatewayContext.authorized_spaces)
# ---------------------------------------------------------------------------

class TestAuthorizedSpaces:
    def test_grants_intersect_discovered_spaces(self):
        spaces = make_ctx().authorized_spaces(["proj_a", "secret"])
        assert {s["name"] for s in spaces} == {"proj_a", "secret"}

    def test_workspace_argument_narrows_within_grants(self):
        spaces = make_ctx().authorized_spaces(["proj_a", "jira"], workspace="jira")
        assert [s["name"] for s in spaces] == ["jira"]

    def test_workspace_outside_grants_denies(self):
        assert make_ctx().authorized_spaces(["proj_a"], workspace="secret") == []

    def test_empty_grant_list_denies_everything(self):
        assert make_ctx().authorized_spaces([]) == []

    def test_empty_workspace_value_matches_main_space(self):
        spaces = make_ctx().authorized_spaces([""], workspace="")
        assert [s["name"] for s in spaces] == ["main"]


# ---------------------------------------------------------------------------
# knowledge_list_authorized_graphs
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeAsyncClient:
    """httpx.AsyncClient stand-in: fixed responses keyed by URL tail."""

    next_responses: dict = {}
    last_instance = None

    def __init__(self, **kwargs):
        self.gets = []
        _FakeAsyncClient.last_instance = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, timeout=None):
        self.gets.append(url)
        return _FakeAsyncClient.next_responses.get(
            url.rsplit("/", 1)[-1], _FakeResp(status_code=500)
        )


class _RaisingClient(_FakeAsyncClient):
    async def get(self, url, timeout=None):
        raise OSError("connection refused")


def _prime_graphs_client(monkeypatch, responses=None, client_cls=_FakeAsyncClient):
    monkeypatch.setattr(
        "mcp_service.tools.graphs.httpx.AsyncClient", client_cls, raising=True
    )
    _FakeAsyncClient.next_responses = responses or {}
    _FakeAsyncClient.last_instance = None


class TestListAuthorizedGraphs:
    async def test_maps_status_counts_contract(self, tmp_path, monkeypatch):
        """The space endpoint returns {"status_counts": {...}} with lowercase
        keys plus "all"; documents = counts["all"], online = fetch succeeded."""
        _prime_graphs_client(monkeypatch, {
            "status_counts": _FakeResp(200, {"status_counts": {
                "processed": 3, "failed": 1, "all": 4}}),
        })
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_authorized_graphs", grants=["proj_a"]
        )
        graphs = result["graphs"]
        assert len(graphs) == 1
        assert graphs[0]["workspace"] == "proj_a"
        assert graphs[0]["documents"] == 4
        assert graphs[0]["online"] is True

    async def test_offline_space_reports_online_false_and_null_docs(self, tmp_path, monkeypatch):
        _prime_graphs_client(monkeypatch, {})  # every GET -> 500
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_authorized_graphs", grants=["proj_a"]
        )
        g = result["graphs"][0]
        assert g["online"] is False
        assert g["documents"] is None

    async def test_unreachable_space_never_raises(self, tmp_path, monkeypatch):
        """A space error surfaces as degraded output, not a tool failure."""
        _prime_graphs_client(monkeypatch, client_cls=_RaisingClient)
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_authorized_graphs", grants=["proj_a"]
        )
        assert result["graphs"][0]["online"] is False

    async def test_only_granted_spaces_are_polled(self, tmp_path, monkeypatch):
        """The grant filter runs before any HTTP call — unauthorized spaces
        are never contacted (no workspace enumeration through probes)."""
        _prime_graphs_client(monkeypatch, {
            "status_counts": _FakeResp(200, {"status_counts": {"all": 1}}),
        })
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        await call_tool(
            mcp, "knowledge_list_authorized_graphs", grants=["proj_a"]
        )
        polled = [u for u in _FakeAsyncClient.last_instance.gets if "s3" in u]
        assert polled == []  # secret space never contacted

    async def test_no_grants_returns_empty_graph_list(self, tmp_path, monkeypatch):
        _prime_graphs_client(monkeypatch, {})
        store, _ = make_registry(tmp_path, grants=())
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_list_authorized_graphs", grants=[]
        )
        assert result["graphs"] == []


# ---------------------------------------------------------------------------
# knowledge_search
# ---------------------------------------------------------------------------

def _prime_search(monkeypatch, *, data_by_ws=None, failed=None, refs=None,
                  answer="answer text"):
    """Patch gateway_query fan-out/merge/render/LLM to record the fan-out
    call and return a fixed merged result."""
    import mcp_service.tools.search as search_mod

    calls = {}

    async def fake_fan_out(spaces, params):
        calls["spaces"] = [s["name"] for s in spaces]
        calls["params"] = params
        return (data_by_ws if data_by_ws is not None else {}), (failed or [])

    monkeypatch.setattr(search_mod.gwq, "fan_out", fake_fan_out)
    monkeypatch.setattr(
        search_mod.gwq,
        "merge_space_data",
        lambda d: {
            "references": refs if refs is not None else [],
            "chunks": [], "entities": [], "relationships": [],
        },
    )
    monkeypatch.setattr(search_mod.gwq, "render_merged_context", lambda m, mode: "CTX")
    monkeypatch.setattr(search_mod.gwq, "load_llm_env", lambda p: {})
    monkeypatch.setattr(search_mod.gwq, "build_messages", lambda q, c, u, h: [])

    async def fake_stream(env, messages):
        for part in answer:
            yield part

    monkeypatch.setattr(search_mod.gwq, "stream_llm_tokens", fake_stream)
    return calls


class TestSearch:
    async def test_returns_answer_references_and_failed_list(self, tmp_path, monkeypatch):
        refs = [{"reference_id": "1", "file_path": "a.md", "doc_id": "d1",
                 "workspace": "proj_a"}]
        _prime_search(
            monkeypatch,
            data_by_ws={"proj_a": {"chunks": [], "references": refs}},
            failed=["jira"],
            refs=refs,
        )
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_search", grants=["proj_a"], query="what?"
        )
        assert result["answer"] == "answer text"
        assert result["references"] == refs
        assert result["failed_workspaces"] == ["jira"]

    async def test_fan_out_uses_mix_mode_and_forwards_top_k(self, tmp_path, monkeypatch):
        calls = _prime_search(monkeypatch, data_by_ws={"proj_a": {}})
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        await call_tool(
            mcp, "knowledge_search", grants=["proj_a"], query="q", top_k=7
        )
        assert calls["params"]["mode"] == "mix"
        assert calls["params"]["top_k"] == 7

    async def test_workspace_outside_grants_raises_permission_error(self, tmp_path, monkeypatch):
        _prime_search(monkeypatch)
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(
                mcp, "knowledge_search", grants=["proj_a"],
                query="q", workspace="secret",
            )

    async def test_no_authorized_workspaces_raises_permission_error(self, tmp_path, monkeypatch):
        _prime_search(monkeypatch)
        store, _ = make_registry(tmp_path, grants=())
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(PermissionError):
            await call_tool(mcp, "knowledge_search", grants=[], query="q")

    async def test_all_spaces_failed_raises_runtime_error(self, tmp_path, monkeypatch):
        _prime_search(monkeypatch, data_by_ws={}, failed=["proj_a"])
        store, _ = make_registry(tmp_path, grants=("proj_a",))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        with pytest.raises(RuntimeError):
            await call_tool(mcp, "knowledge_search", grants=["proj_a"], query="q")

    async def test_failed_space_degrades_to_survivors(self, tmp_path, monkeypatch):
        """Partial failure is acceptable by design: survivors still answer,
        failed workspaces are reported, references keep their attribution."""
        refs = [{"reference_id": "1", "file_path": "b.md", "doc_id": "d2",
                 "workspace": "jira"}]
        _prime_search(
            monkeypatch,
            data_by_ws={"jira": {"chunks": [], "references": refs}},
            failed=["proj_a"],
            refs=refs,
        )
        store, _ = make_registry(tmp_path, grants=("proj_a", "jira"))
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        result = await call_tool(
            mcp, "knowledge_search", grants=["proj_a", "jira"], query="q"
        )
        assert result["answer"] == "answer text"
        assert result["failed_workspaces"] == ["proj_a"]
        assert {r["workspace"] for r in result["references"]} == {"jira"}


# ---------------------------------------------------------------------------
# Tool schemas (client-visible surface)
# ---------------------------------------------------------------------------

class TestToolSchemas:
    async def test_context_parameter_never_leaks_into_schema(self, tmp_path):
        """fastmcp injects Context only when annotated; the client-visible
        schema must list the real arguments only — a leaked `context`
        property would invite clients to pass credentials themselves."""
        store, _ = make_registry(tmp_path)
        mcp = create_gateway_mcp(store, "x", spaces_fetcher=make_spaces)
        search_props = sorted(
            (await mcp.get_tool("knowledge_search")).parameters.get("properties", {})
        )
        graphs_props = sorted(
            (await mcp.get_tool("knowledge_list_authorized_graphs"))
            .parameters.get("properties", {})
        )
        assert search_props == ["query", "top_k", "workspace"]
        assert graphs_props == []
