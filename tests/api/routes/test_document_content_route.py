"""The GET /documents/{doc_id} endpoint (WebUI "view document" modal).

The route returns a doc-status row's identity plus the original text stored in
``full_docs``. ``content`` is null while the pipeline has not written
``full_docs`` yet (PENDING / FAILED / pre-stage-1) — that is "not yet
viewable", not a fetch failure, and the caller keys the message off ``status``.

Registration order is load-bearing: the route is the ONLY one-segment wildcard
GET on the /documents prefix, and Starlette matches in declaration order, so
declaring it before the literal GET routes would shadow /documents/pipeline_status
and turn their paths into doc ids. The regression test pins the order.
"""

import importlib
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_original_argv = sys.argv[:]
sys.argv = [sys.argv[0]]
_document_routes = importlib.import_module("lightrag.api.routers.document_routes")
_base = importlib.import_module("lightrag.base")
sys.argv = _original_argv

create_document_routes = _document_routes.create_document_routes
DocStatus = _base.DocStatus

pytestmark = pytest.mark.offline


class _FakeDocStatusStorage:
    def __init__(self):
        self.docs = {
            "doc-1": {"status": "processed", "file_path": "report.pdf"},
            "doc-pending": {"status": "pending", "file_path": "pending.pdf"},
        }

    async def get_by_id(self, doc_id):
        return self.docs.get(doc_id)


class _FakeFullDocs:
    def __init__(self):
        self.docs = {
            "doc-1": {
                "content": "The full original text of document one.",
                "file_path": "report.pdf",
            }
        }

    async def get_by_id(self, doc_id):
        return self.docs.get(doc_id)


class _RaisingFullDocs:
    async def get_by_id(self, doc_id):
        raise RuntimeError("storage transport failure")


_app = FastAPI()
_app.include_router(
    create_document_routes(
        SimpleNamespace(
            workspace="test-workspace",
            doc_status=_FakeDocStatusStorage(),
            full_docs=_FakeFullDocs(),
        ),
        SimpleNamespace(),
        api_key="test-key",
    )
)
_client = TestClient(_app)
_headers = {"X-API-Key": "test-key"}


def test_document_content_returns_full_text_for_processed_doc():
    response = _client.get("/documents/doc-1", headers=_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "doc-1"
    assert payload["status"] == "processed"
    assert payload["file_path"] == "report.pdf"
    assert payload["content"] == "The full original text of document one."


def test_document_content_unknown_doc_is_404():
    response = _client.get("/documents/no-such-doc", headers=_headers)

    assert response.status_code == 404
    assert "Document not found" in response.json()["detail"]


def test_document_content_missing_full_docs_row_has_null_content():
    """A doc-status row without full_docs content (pending / pre-stage-1) is a
    200 with content: null — the caller must see the status, not an error."""

    full_docs_only_doc1 = _FakeFullDocs()
    app = FastAPI()
    app.include_router(
        create_document_routes(
            SimpleNamespace(
                doc_status=_FakeDocStatusStorage(), full_docs=full_docs_only_doc1
            ),
            SimpleNamespace(),
            api_key="test-key",
        )
    )
    client = TestClient(app)

    response = client.get("/documents/doc-pending", headers=_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "doc-pending"
    assert payload["status"] == "pending"
    assert payload["file_path"] == "pending.pdf"
    assert payload["content"] is None


def test_document_content_storage_error_is_500():
    app = FastAPI()
    app.include_router(
        create_document_routes(
            SimpleNamespace(
                doc_status=_FakeDocStatusStorage(), full_docs=_RaisingFullDocs()
            ),
            SimpleNamespace(),
            api_key="test-key",
        )
    )
    client = TestClient(app)

    response = client.get("/documents/doc-1", headers=_headers)

    assert response.status_code == 500


def test_document_content_requires_auth():
    response = _client.get("/documents/doc-1")

    assert response.status_code in (401, 403)


def test_wildcard_route_does_not_shadow_literal_get_routes():
    """The /{doc_id} route must be declared LAST: /documents/pipeline_status
    is a literal GET route that a wildcard declared before it would swallow.
    The fake rag has no shared-storage namespaces, so the pipeline route
    errors out on its own — what matters is WHICH handler answered: the
    wildcard would return the DocumentContentResponse shape."""

    response = _client.get("/documents/pipeline_status", headers=_headers)

    payload = response.json()
    assert "id" not in payload or "file_path" not in payload
    assert payload.get("status") != "processed"


# ---------------------------------------------------------------------------
# Archived original file: has_original_file flag + GET /documents/{id}/file
# ---------------------------------------------------------------------------


def _make_rag_and_doc_manager(tmp_path, doc_status, resolver):
    """Build a fresh app whose fake rag resolves sources under tmp_path."""
    doc_manager = SimpleNamespace(input_dir=tmp_path)
    rag = SimpleNamespace(
        workspace="test-workspace",
        doc_status=doc_status,
        full_docs=_FakeFullDocs(),
        _resolve_source_file_for_parser=resolver,
    )
    app = FastAPI()
    app.include_router(
        create_document_routes(rag, doc_manager, api_key="test-key")
    )
    return TestClient(app)


def _doc_status_with_source(metadata=None):
    class _Storage:
        def __init__(self):
            self.docs = {
                "doc-file": {
                    "status": "processed",
                    "file_path": "report.pdf",
                    "metadata": metadata if metadata is not None else {},
                },
                "doc-text": {
                    "status": "processed",
                    "file_path": "unknown_source",
                    "metadata": {},
                },
            }

        async def get_by_id(self, doc_id):
            return self.docs.get(doc_id)

    return _Storage()


def test_content_endpoint_flags_archived_original(tmp_path):
    """has_original_file=True when the resolver finds the archived file."""
    archived = tmp_path / "__parsed__" / "report.pdf"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"%PDF-1.4 original bytes")
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(metadata={"source_file": "report.pdf"}),
        lambda fp, source_file=None, parser_engine=None: str(archived),
    )

    response = client.get("/documents/doc-file", headers=_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["has_original_file"] is True


def test_content_endpoint_flags_missing_original(tmp_path):
    """Text-inserted docs (no source identity) report has_original_file=False
    and the parsed content stays fully viewable."""
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(),
        lambda fp, source_file=None, parser_engine=None: fp,
    )

    response = client.get("/documents/doc-text", headers=_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["has_original_file"] is False


def test_download_serves_the_archived_original_bytes(tmp_path):
    """GET /documents/{id}/file streams the archived file with its name."""
    archived = tmp_path / "__parsed__" / "report.pdf"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"%PDF-1.4 original bytes")
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(metadata={"source_file": "report.pdf"}),
        lambda fp, source_file=None, parser_engine=None: str(archived),
    )

    response = client.get("/documents/doc-file/file", headers=_headers)

    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 original bytes"
    assert "report.pdf" in response.headers.get("content-disposition", "")
    assert response.headers["content-type"].startswith("application/pdf")


def test_download_404_for_text_inserted_document(tmp_path):
    """No source identity -> no archived file -> 404 with a clear message."""
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(),
        lambda fp, source_file=None, parser_engine=None: fp,
    )

    response = client.get("/documents/doc-text/file", headers=_headers)

    assert response.status_code == 404
    assert "not available" in response.json()["detail"].lower()


def test_download_refuses_file_outside_input_dir(tmp_path):
    """A resolver answer outside the workspace input tree is never served."""
    outside = tmp_path.parent / "escape.pdf"
    outside.write_bytes(b"%PDF-1.4 escaped")
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(metadata={"source_file": "report.pdf"}),
        lambda fp, source_file=None, parser_engine=None: str(outside),
    )

    response = client.get("/documents/doc-file/file", headers=_headers)

    assert response.status_code == 404


def test_download_refuses_symlink_escape(tmp_path):
    """A symlink inside __parsed__ pointing outside the input dir is refused."""
    outside = tmp_path.parent / "real.pdf"
    outside.write_bytes(b"%PDF-1.4 outside")
    link = tmp_path / "__parsed__" / "report.pdf"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(metadata={"source_file": "report.pdf"}),
        lambda fp, source_file=None, parser_engine=None: str(link),
    )

    response = client.get("/documents/doc-file/file", headers=_headers)

    assert response.status_code == 404


def test_download_404_for_unknown_document(tmp_path):
    client = _make_rag_and_doc_manager(
        tmp_path,
        _doc_status_with_source(),
        lambda fp, source_file=None, parser_engine=None: fp,
    )

    response = client.get("/documents/no-such-doc/file", headers=_headers)

    assert response.status_code == 404
