"""Reference ``doc_id`` resolution on /query and /query/stream.

The reference list built by ``generate_reference_list_from_chunks`` carries only
``file_path``. The WebUI's clickable citations need a document id to open the
original document, so both endpoints resolve each reference's ``file_path``
through ``doc_status.get_doc_by_file_basename`` — best effort: a resolution
failure or an unresolvable basename leaves ``doc_id`` unset and the query still
succeeds. ``/query/data`` is untouched (raw-dict consumers, out of scope).
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


pytestmark = pytest.mark.offline

_ENV_VARS_TO_ISOLATE = (
    "LLM_BINDING",
    "EMBEDDING_BINDING",
    "OPENAI_API_KEY",
    "AUTH_ACCOUNTS",
    "TOKEN_SECRET",
    "LIGHTRAG_API_KEY",
    "WHITELIST_PATHS",
    "LIGHTRAG_API_PREFIX",
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    for var in _ENV_VARS_TO_ISOLATE:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AUTH_ACCOUNTS", "")
    monkeypatch.setenv("TOKEN_SECRET", "")
    monkeypatch.setenv("LIGHTRAG_API_KEY", "")
    # openai keeps the app importable in a minimal test environment (the
    # optional `ollama` package is not always installed); no provider is
    # reached — aquery_llm itself is mocked.
    monkeypatch.setenv("LLM_BINDING", "openai")
    monkeypatch.setenv("EMBEDDING_BINDING", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    auth_module = sys.modules.get("lightrag.api.auth")
    if auth_module is not None:
        monkeypatch.setattr(auth_module.auth_handler, "accounts", {}, raising=False)
    utils_api_module = sys.modules.get("lightrag.api.utils_api")
    if utils_api_module is not None:
        monkeypatch.setattr(utils_api_module, "auth_configured", False, raising=False)

    import lightrag.api.config as config

    config._global_args = None
    config._initialized = False
    yield
    config._global_args = None
    config._initialized = False


class _FakeDocStatus:
    """Maps basenames to (doc_id, row); records the basenames asked for."""

    def __init__(self, mapping=None, raise_for=None):
        self.mapping = mapping or {}
        self.raise_for = raise_for or set()
        self.asked = []

    async def get_doc_by_file_basename(self, basename):
        self.asked.append(basename)
        if basename in self.raise_for:
            raise RuntimeError("storage transport failure")
        return self.mapping.get(basename)


def _build_client(references: list, doc_status: _FakeDocStatus):
    """A client whose aquery_llm returns these references and whose doc_status
    is the given fake storage."""
    original_argv = sys.argv.copy()
    try:
        sys.argv = ["lightrag-server"]
        from lightrag.api.config import parse_args
        from lightrag.api.lightrag_server import create_app

        args = parse_args()

        mock_rag = MagicMock()
        mock_rag.doc_status = doc_status

        async def _fake_aquery(*_a, **_kw):
            return {
                "llm_response": {"is_streaming": False, "content": "An answer."},
                "data": {"references": references},
            }

        mock_rag.aquery_llm = MagicMock(side_effect=_fake_aquery)

        with patch("lightrag.api.lightrag_server.LightRAG", return_value=mock_rag):
            app = create_app(args)
        return TestClient(app)
    finally:
        sys.argv = original_argv


def _ndjson_lines(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# /query
# --------------------------------------------------------------------------- #
def test_query_reference_resolves_to_doc_id():
    doc_status = _FakeDocStatus({"report.pdf": ("doc-1", {"file_path": "report.pdf"})})
    client = _build_client(
        [{"reference_id": "1", "file_path": "report.pdf"}], doc_status
    )

    body = client.post(
        "/query",
        json={"query": "test query", "mode": "mix", "include_references": True},
    ).json()

    assert body["references"][0]["doc_id"] == "doc-1"
    assert doc_status.asked == ["report.pdf"]


def test_query_reference_unresolvable_file_path_has_no_doc_id():
    """An unknown basename must NOT be guessed into a doc id."""
    doc_status = _FakeDocStatus({})
    client = _build_client(
        [{"reference_id": "1", "file_path": "missing.pdf"}], doc_status
    )

    body = client.post(
        "/query",
        json={"query": "test query", "mode": "mix", "include_references": True},
    ).json()

    assert body["references"][0].get("doc_id") is None


def test_query_reference_unknown_source_is_skipped():
    """The unknown_source sentinel is not a basename; resolving it would be
    meaningless and must not hit the storage."""
    doc_status = _FakeDocStatus({})
    client = _build_client(
        [{"reference_id": "1", "file_path": "unknown_source"}], doc_status
    )

    body = client.post(
        "/query",
        json={"query": "test query", "mode": "mix", "include_references": True},
    ).json()

    assert body["references"][0].get("doc_id") is None
    assert doc_status.asked == []


def test_query_reference_resolution_failure_does_not_fail_the_query():
    """The enrichment is cosmetic: a storage error is swallowed, the query
    still returns 200 and the reference stays without doc_id."""
    doc_status = _FakeDocStatus(raise_for={"broken.pdf"})
    client = _build_client(
        [{"reference_id": "1", "file_path": "broken.pdf"}], doc_status
    )

    response = client.post(
        "/query",
        json={"query": "test query", "mode": "mix", "include_references": True},
    )

    assert response.status_code == 200
    assert response.json()["references"][0].get("doc_id") is None


def test_query_without_references_flag_skips_resolution():
    doc_status = _FakeDocStatus({"report.pdf": ("doc-1", {})})
    client = _build_client(
        [{"reference_id": "1", "file_path": "report.pdf"}], doc_status
    )

    body = client.post(
        "/query",
        json={"query": "test query", "mode": "mix", "include_references": False},
    ).json()

    assert body.get("references") is None
    assert doc_status.asked == []


# --------------------------------------------------------------------------- #
# /query/stream
# --------------------------------------------------------------------------- #
def test_stream_references_line_carries_doc_id():
    doc_status = _FakeDocStatus({"report.pdf": ("doc-1", {"file_path": "report.pdf"})})
    client = _build_client(
        [{"reference_id": "1", "file_path": "report.pdf"}], doc_status
    )

    response = client.post(
        "/query/stream",
        json={"query": "test query", "mode": "mix", "include_references": True},
    )
    lines = _ndjson_lines(response)

    reference_lines = [line for line in lines if "references" in line]
    assert len(reference_lines) == 1
    assert reference_lines[0]["references"][0]["doc_id"] == "doc-1"


def test_stream_complete_response_line_carries_doc_id():
    """Non-streaming (stream=false): the single complete-response line embeds
    the references and must carry doc_id too."""
    doc_status = _FakeDocStatus({"report.pdf": ("doc-1", {"file_path": "report.pdf"})})
    client = _build_client(
        [{"reference_id": "1", "file_path": "report.pdf"}], doc_status
    )

    response = client.post(
        "/query/stream",
        json={
            "query": "test query",
            "mode": "mix",
            "stream": False,
            "include_references": True,
        },
    )
    lines = _ndjson_lines(response)

    complete = [line for line in lines if "response" in line]
    assert len(complete) == 1
    assert complete[0]["references"][0]["doc_id"] == "doc-1"
