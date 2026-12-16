"""Unit tests for the pymupdf engine (lightrag.parser.pymupdf_pdf.parser).

Covers the parse contract end to end against real (generated) PDFs:
registration/routing wiring, the scanned-PDF text-layer refusal, image
filters (pixel floor, byte cap, content-hash dedup, per-document cap), the
VLM backfill with an explicit placeholder on failure, and the no-`i`
contract that never touches the VLM. The VLM submit callable is stubbed —
no live VLM anywhere.
"""

import re

import pymupdf
import pytest

import lightrag.pipeline as _pipeline
from lightrag.constants import FULL_DOCS_FORMAT_RAW
from lightrag.parser.base import ParseContext
from lightrag.parser.pymupdf_pdf.parser import (
    _IMAGE_MARKER_OPEN,
    PyMuPdfParser,
    ScannedPdfError,
)

pytestmark = pytest.mark.offline


class _FakeRag:
    def __init__(self):
        self.persisted = []

    async def _persist_parsed_full_docs(self, doc_id, payload):
        self.persisted.append((doc_id, payload))

    def _resolve_source_file_for_parser(
        self, file_path, *, source_file=None, parser_engine=None
    ):
        return file_path


@pytest.fixture
def archived(monkeypatch):
    """Record archive calls instead of moving files into __parsed__."""
    calls = []

    async def _record(source_path):
        calls.append(source_path)
        return source_path

    monkeypatch.setattr(_pipeline, "archive_docx_source_after_full_docs_sync", _record)
    return calls


def _ctx(rag, source_path, process_options="i"):
    return ParseContext(
        rag, "doc-pymupdf", str(source_path), {"process_options": process_options}
    )


def _red_png(width=300, height=200, color=(200, 30, 30)):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height))
    pix.set_rect(pix.irect, color)
    return pix.tobytes("png")


def _text_pdf(tmp_path, name="doc.pdf"):
    """Two-page PDF with a text layer and one red raster image on page 1."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "First page body text about quarterly revenue.")
    page.insert_image(pymupdf.Rect(72, 100, 400, 300), stream=_red_png())
    page2 = doc.new_page()
    page2.insert_text((72, 72), "Second page body text about market share.")
    out = tmp_path / name
    doc.save(str(out))
    doc.close()
    return out


def _scanned_pdf(tmp_path):
    doc = pymupdf.open()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 600, 800))
    pix.set_rect(pix.irect, (255, 255, 255))
    doc.new_page().insert_image(
        pymupdf.Rect(0, 0, 612, 792), stream=pix.tobytes("png")
    )
    out = tmp_path / "scanned.pdf"
    doc.save(str(out))
    doc.close()
    return out


class _StubSubmit:
    """Loop-side VLM stand-in: returns per-image descriptions, records calls.

    Mirrors the SyncLLMBridge contract: positional prompt only.
    """

    def __init__(self, fail=False, summary="红色矩形示意图，含轴线标注"):
        self.calls = []
        self.fail = fail
        self.summary = summary

    async def __call__(self, prompt, *, system_prompt=None):
        self.calls.append(prompt)
        if self.fail:
            raise RuntimeError("vlm down")
        return f'{{"summary": "{self.summary}", "type": "diagram"}}'


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_registration_registers_engine(monkeypatch):
    monkeypatch.setenv("PYMUPDF_PARSER_ENABLE", "true")
    from lightrag.parser.pymupdf_pdf.register import register_pymupdf_parser
    from lightrag.parser.registry import (
        get_parser,
        parser_specs_snapshot,
        suffix_capabilities,
    )

    # The registry is a module-level singleton; drop the spec again after
    # the assertions so sibling suites (test_registry pins the exact engine
    # set) observe a pristine table.
    monkeypatch.delitem(dict(parser_specs_snapshot()), "pymupdf", raising=False)
    saved = {
        k: v for k, v in parser_specs_snapshot().items() if k != "pymupdf"
    }
    monkeypatch.setattr("lightrag.parser.registry._REGISTRY", saved)

    assert register_pymupdf_parser() is True
    assert "pymupdf" in parser_specs_snapshot()
    assert suffix_capabilities("pymupdf") == frozenset({"pdf"})
    assert type(get_parser("pymupdf")).__name__ == "PyMuPdfParser"


def test_registration_disable_gate(monkeypatch):
    monkeypatch.setenv("PYMUPDF_PARSER_ENABLE", "false")
    from lightrag.parser.pymupdf_pdf.register import register_pymupdf_parser
    from lightrag.parser.registry import parser_specs_snapshot

    # Drop any spec a sibling test registered so absence is attributable to
    # THIS gate call alone.
    monkeypatch.setattr(
        "lightrag.parser.registry._REGISTRY",
        {k: v for k, v in parser_specs_snapshot().items() if k != "pymupdf"},
    )

    assert register_pymupdf_parser() is False
    assert "pymupdf" not in parser_specs_snapshot()


# ---------------------------------------------------------------------------
# Scanned PDF refusal
# ---------------------------------------------------------------------------


async def test_scanned_pdf_refused_loudly(tmp_path, archived):
    source = _scanned_pdf(tmp_path)
    rag = _FakeRag()

    with pytest.raises(ScannedPdfError, match="no text layer"):
        await PyMuPdfParser().parse(_ctx(rag, source))
    # Nothing persisted, nothing archived: the refusal is total.
    assert rag.persisted == []
    assert archived == []


# ---------------------------------------------------------------------------
# Success path with VLM backfill
# ---------------------------------------------------------------------------


async def test_parse_backfills_vlm_description(tmp_path, archived, monkeypatch):
    monkeypatch.delenv("VLM_MAX_IMAGE_BYTES", raising=False)
    monkeypatch.delenv("VLM_MIN_IMAGE_PIXEL", raising=False)
    monkeypatch.delenv("PYMUPDF_MAX_IMAGES_PER_DOC", raising=False)
    source = _text_pdf(tmp_path)
    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit(summary="季度营收柱状图，纵轴单位为百万")
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    assert result.parse_format == FULL_DOCS_FORMAT_RAW
    assert result.parse_engine == "pymupdf"
    assert result.blocks_path == ""
    # The image reference became a labeled description.
    assert "季度营收柱状图" in result.content
    assert _IMAGE_MARKER_OPEN in result.content
    assert "!" not in _strip_before_first_image(result.content)
    # Text survived on both pages.
    assert "quarterly revenue" in result.content
    assert "market share" in result.content
    # One VLM call for the one image; document persisted + archived.
    assert len(submit.calls) == 1
    assert len(rag.persisted) == 1
    assert archived == [str(source)]
    assert result.parse_warnings is None  # nothing unanalyzed


async def test_parse_without_i_option_never_calls_vlm(tmp_path, archived, monkeypatch):
    source = _text_pdf(tmp_path)
    rag = _FakeRag()
    parser = PyMuPdfParser()

    def _must_not_build(ctx):
        raise AssertionError("no-`i` document must not build an LLM submit")

    monkeypatch.setattr(parser, "_build_llm_submit", _must_not_build)

    result = await parser.parse(_ctx(rag, source, process_options="te"))

    assert "quarterly revenue" in result.content
    assert len(rag.persisted) == 1


# ---------------------------------------------------------------------------
# VLM failure degradation
# ---------------------------------------------------------------------------


async def test_vlm_failure_leaves_unanalyzed_marker(tmp_path, archived, monkeypatch):
    source = _text_pdf(tmp_path)
    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit(fail=True)
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    # Position kept, explicitly marked, and surfaced in warnings — a silent
    # drop would hide the loss from both KG extraction and the operator.
    assert f"{_IMAGE_MARKER_OPEN}未分析]" in result.content
    assert result.parse_warnings is not None
    assert result.parse_warnings.get("pymupdf_images_unanalyzed") == 1
    assert len(rag.persisted) == 1  # document still processes


async def test_no_vlm_role_leaves_unanalyzed_marker(tmp_path, archived, monkeypatch):
    source = _text_pdf(tmp_path)
    rag = _FakeRag()
    parser = PyMuPdfParser()
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (None, None))

    result = await parser.parse(_ctx(rag, source))

    assert f"{_IMAGE_MARKER_OPEN}未分析]" in result.content
    assert result.parse_warnings.get("pymupdf_images_unanalyzed") == 1


# ---------------------------------------------------------------------------
# Image filters
# ---------------------------------------------------------------------------


async def test_small_images_skipped_without_vlm_call(tmp_path, archived, monkeypatch):
    """A 20x10 image is below the 64px floor: no VLM call, warning recorded."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Tiny icon page with body text.")
    page.insert_image(pymupdf.Rect(72, 100, 120, 130), stream=_red_png(20, 10))
    source = tmp_path / "small.pdf"
    doc.save(str(source))
    doc.close()

    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit()
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    assert submit.calls == []
    assert result.parse_warnings.get("pymupdf_images_too_small") == 1
    assert len(rag.persisted) == 1


async def test_identical_images_deduped_to_one_vlm_call(
    tmp_path, archived, monkeypatch
):
    """The same logo embedded twice makes ONE VLM call (content-hash dedup)."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Logo appears on page one of the annual report.")
    page.insert_image(pymupdf.Rect(72, 100, 400, 300), stream=_red_png())
    page2 = doc.new_page()
    page2.insert_text((72, 72), "The same logo appears on page two of the report.")
    page2.insert_image(pymupdf.Rect(72, 100, 400, 300), stream=_red_png())
    source = tmp_path / "dup.pdf"
    doc.save(str(source))
    doc.close()

    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit(summary="公司徽标")
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    assert len(submit.calls) == 1
    assert result.content.count("公司徽标") == 2  # both positions backfilled
    assert result.parse_warnings is None


async def test_document_image_cap_drops_excess(tmp_path, archived, monkeypatch):
    """PYMUPDF_MAX_IMAGES_PER_DOC=1: second distinct image dropped, warned."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Two distinct images on one page.")
    page.insert_image(pymupdf.Rect(72, 100, 400, 300), stream=_red_png())
    page.insert_image(
        pymupdf.Rect(72, 320, 400, 500), stream=_red_png(color=(30, 200, 30))
    )
    source = tmp_path / "cap.pdf"
    doc.save(str(source))
    doc.close()

    monkeypatch.setenv("PYMUPDF_MAX_IMAGES_PER_DOC", "1")
    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit(summary="第一张图")
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    assert len(submit.calls) == 1
    assert result.parse_warnings.get("pymupdf_images_over_cap") == 1
    assert len(rag.persisted) == 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_before_first_image(content: str) -> str:
    match = re.search(re.escape(_IMAGE_MARKER_OPEN), content)
    return content[match.start() :] if match else content


# ---------------------------------------------------------------------------
# Layout-engine artifact defense (ActualText PDFs, picture-text fragments)
# ---------------------------------------------------------------------------


def test_clean_layout_artifacts_strips_fragments_and_replacement_chars():
    """Picture-text fragments and U+FFFD are stripped; the count is returned.

    The classic path no longer produces them, but the cleaner must stay
    effective on its own: a future pymupdf without the classic path, or a
    re-fed cached extraction, would otherwise put the layout engine's
    `<!-- Start/End of picture text -->` debris and unmapped-glyph U+FFFD
    into chunks verbatim.
    """
    from lightrag.parser.pymupdf_pdf.parser import _clean_layout_artifacts

    raw = (
        "# NSS满意度调研方法论\n"
        "\n"
        "<!-- Start of picture text -->\n"
        "论<br><!-- End of picture text -->\n"
        "\n"
        "NSS（Net�Satisfaction�Score，净满意度评分）\n"
    )
    cleaned, removed = _clean_layout_artifacts(raw)

    assert removed == 1
    assert "Start of picture text" not in cleaned
    assert "End of picture text" not in cleaned
    assert "论<br>" not in cleaned
    assert "�" not in cleaned
    assert "# NSS满意度调研方法论" in cleaned
    assert "净满意度评分" in cleaned


def test_clean_layout_artifacts_noop_on_clean_text():
    from lightrag.parser.pymupdf_pdf.parser import _clean_layout_artifacts

    clean = "# Heading\n\nBody text without artifacts.\n"
    cleaned, removed = _clean_layout_artifacts(clean)
    assert cleaned == clean
    assert removed == 0


async def test_parse_survives_tiled_image_pdf_with_text_inside_images(
    tmp_path, archived, monkeypatch
):
    """A slide-shaped PDF (page tiled with image objects covering the text)
    keeps its text: the classic extraction path must NOT drop lines that
    intersect image bboxes.

    With the default image_size_limit=0.05, pymupdf_rag discards every text
    line whose rect intersects a qualifying image bbox — on PPT-exported PDFs
    that swallowed whole pages (the NSS-deck regression: page 1 empty, and the
    layout path answered with U+FFFD soup plus picture-text fragments). The
    engine pins image_size_limit=0.99 so no real image is excluded.
    """
    doc = pymupdf.open()
    page = doc.new_page()
    # A large image whose bbox CONTAINS the page's text line, plus the text
    # itself — the layout/classic-default combination drops such text.
    page.insert_image(pymupdf.Rect(36, 36, 556, 300), stream=_red_png())
    page.insert_text((72, 200), "Critical methodology paragraph inside a tiled deck.")
    page2 = doc.new_page()
    page2.insert_text((72, 72), "Second page prose survives normally.")
    source = tmp_path / "tiled.pdf"
    doc.save(str(source))
    doc.close()

    rag = _FakeRag()
    parser = PyMuPdfParser()
    monkeypatch.setattr(
        parser, "_build_llm_submit", lambda ctx: (_StubSubmit(), {})
    )

    result = await parser.parse(_ctx(rag, source, process_options=""))

    assert "Critical methodology paragraph inside a tiled deck." in result.content
    assert "Second page prose survives normally." in result.content


async def test_parse_keeps_vlm_marker_on_page_with_tiled_image(
    tmp_path, archived, monkeypatch
):
    """Image markers still attach to the right page on the classic path.

    The classic rag path keys its page chunks as metadata["page"] while the
    layout path uses metadata["page_number"] — a mismatch that silently
    dropped every VLM marker (page_no resolved to 0 for all pages). Two
    pages, image only on page 1: the marker must appear in the page-1
    segment, BEFORE the page-2 text.
    """
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Body text of the page carrying one image.")
    page.insert_image(pymupdf.Rect(72, 100, 400, 300), stream=_red_png())
    page2 = doc.new_page()
    page2.insert_text((72, 72), "Second page has no images at all.")
    source = tmp_path / "marker.pdf"
    doc.save(str(source))
    doc.close()

    rag = _FakeRag()
    parser = PyMuPdfParser()
    submit = _StubSubmit(summary="季度营收柱状图")
    monkeypatch.setattr(parser, "_build_llm_submit", lambda ctx: (submit, {}))

    result = await parser.parse(_ctx(rag, source))

    assert "Body text of the page carrying one image." in result.content
    assert f"{_IMAGE_MARKER_OPEN}季度营收柱状图]" in result.content
    # Page order is preserved: the page-1 marker must precede the page-2
    # text. A page_no of 0 (the metadata-key mismatch) would have attached
    # the marker to NO page — the marker would be missing entirely, so this
    # position assertion also pins the "attached to the right page" half.
    assert result.content.find("季度营收柱状图") < result.content.find(
        "Second page has no images at all."
    )
    assert len(rag.persisted) == 1
