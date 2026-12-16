#!/usr/bin/env python3
"""PyMuPDF engine: PDF text-layer markdown extraction + VLM image backfill.

Implementation of the ``pymupdf`` parser engine registered in
:mod:`lightrag.tools.register_parsers`.  See the package docstring
(``lightrag/parser/pymupdf_pdf/__init__.py``) for the pipeline overview.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from lightrag.base import logger
from lightrag.constants import (
    DEFAULT_MM_IMAGE_MIN_PIXEL,
    FULL_DOCS_FORMAT_RAW,
)
from lightrag.parser.base import BaseParser, ParseContext, ParseResult

ENGINE_NAME = "pymupdf"

# Defaults matching the built-in multimodal analysis caps (pipeline.py).
_DEFAULT_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_DEFAULT_MIN_IMAGE_PIXEL = DEFAULT_MM_IMAGE_MIN_PIXEL
_DEFAULT_MAX_IMAGES_PER_DOC = 20

# Share of pages allowed to lack a text layer before the document is refused.
# Scanned PDFs have no text layer; pymupdf4llm does no OCR, so silently
# sending whole pages to the VLM would lose most of their text. Fail loud
# instead (same philosophy as LegacyParser's empty-text refusal).
_DEFAULT_MAX_TEXTLESS_PAGE_RATIO = 0.5

# Minimum characters a page's text layer must carry to count as text-bearing.
_MIN_PAGE_TEXT_CHARS = 20

# Backfill marker around the VLM description (user-facing requirement:
# the chunk must make it obvious this came from an image, not the prose).
_IMAGE_MARKER_OPEN = "[图片: "
_IMAGE_MARKER_CLOSE = "]"
_IMAGE_UNANALYZED = "未分析"

# pymupdf4llm's layout engine (2.x default when pymupdf.layout is available)
# corrupts text on PDFs that carry ActualText entries: its extraction flags
# include TEXT_IGNORE_ACTUALTEXT, and a PPT-exported PDF relies on ActualText
# for its ToUnicode mapping — dropping it turns unmapped glyphs into U+FFFD
# (observed: 150 per document) and shifts CJK ideographs onto Kangxi-radical
# codepoints. The layout engine also wraps text inside picture regions in
# ``<!-- Start/End of picture text -->`` fragments; slide-shaped PDFs tile
# every page with image objects, so those fragments dominate the output. The
# classic rag path has neither defect, so it is FORCED here for the text
# pass (image analysis below is independent of it).
#
# ``image_size_limit`` raises the classic path's image-exclusion threshold
# (default 0.05 of the clip box) above every real image: by default the
# classic path DROPS any text line intersecting a qualifying image bbox, and
# slide PDFs place whole paragraphs inside page-tile images — whole pages of
# real text vanished (observed: page 1 empty). 0.99 keeps the exclusion list
# empty for any image smaller than the page while still accepting the call.
_CLASSIC_IMAGE_SIZE_LIMIT = 0.99

# Defensive post-processing for content that still carries layout-engine
# artifacts (future pymupdf versions removing the classic path, or a caller
# re-feeding cached layout output). The picture-text fragments carry
# information the ``[图片: ...]`` VLM markers already own; U+FFFD is never
# meaningful content.
_PICTURE_TEXT_BLOCK_RE = re.compile(
    r"<!--\s*Start of picture text\s*-->.*?<!--\s*End of picture text\s*-->\n?",
    re.DOTALL,
)
_REPLACEMENT_CHAR = "�"


def _clean_layout_artifacts(text: str) -> tuple[str, int]:
    """Strip layout-engine picture-text fragments and U+FFFD from ``text``.

    Returns ``(cleaned_text, removed_marker_count)``; the count lets the
    caller surface the cleaning in parse warnings for operator visibility.
    """
    cleaned, removed = _PICTURE_TEXT_BLOCK_RE.subn("", text)
    cleaned = cleaned.replace(_REPLACEMENT_CHAR, "")
    return cleaned, removed


class ScannedPdfError(ValueError):
    """Raised when a PDF is mostly textless pages (needs an OCR engine)."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


class PyMuPdfParser(BaseParser):
    """Parse PDFs via pymupdf4llm; describe images through the VLM role."""

    engine_name = ENGINE_NAME

    async def parse(self, ctx: ParseContext) -> ParseResult:
        rs = ctx.resolve(self.engine_name)
        source = rs.source_path
        if not source.is_file():
            raise FileNotFoundError(f"pymupdf source file not found: {source}")

        suffix = source.suffix.lower().lstrip(".")
        if suffix != "pdf":
            raise ValueError(
                f"pymupdf parser does not support .{suffix or '<no suffix>'}: "
                f"doc_id={ctx.doc_id} file={ctx.file_path}"
            )

        parsed_dir = rs.parsed_dir
        parsed_dir.mkdir(parents=True, exist_ok=True)
        image_dir = parsed_dir / f"{rs.document_name}.pymupdf_images"
        image_dir.mkdir(parents=True, exist_ok=True)

        loop = asyncio.get_running_loop()
        max_image_bytes = max(
            1, _env_int("VLM_MAX_IMAGE_BYTES", _DEFAULT_MAX_IMAGE_BYTES)
        )
        min_image_pixel = max(
            1, _env_int("VLM_MIN_IMAGE_PIXEL", _DEFAULT_MIN_IMAGE_PIXEL)
        )
        max_images = max(0, _env_int("PYMUPDF_MAX_IMAGES_PER_DOC", _DEFAULT_MAX_IMAGES_PER_DOC))
        textless_ratio_cap = _env_float(
            "PYMUPDF_MAX_TEXTLESS_PAGE_RATIO", _DEFAULT_MAX_TEXTLESS_PAGE_RATIO
        )
        want_images = self._wants_images(ctx)

        # Build the loop-side LLM entry only when analysis was opted into
        # (`i`): without it the document must never construct an LLM surface
        # (mirrors analyze_multimodal gating the payload, not the parse).
        llm_invoke = None
        image_registry: dict[str, dict[str, Any]] | None = None
        if want_images:
            submit, image_registry = self._build_llm_submit(ctx)
            if submit is not None:
                from lightrag.parser.llm_bridge import SyncLLMBridge

                # SyncLLMBridge must be constructed ON the loop thread (it
                # records the constructing thread's id and refuses calls from
                # it); the worker below only CALLS it. Same pattern as
                # native_base.
                llm_invoke = SyncLLMBridge(
                    loop, submit, cancel_events=self._cancel_events(ctx)
                )

        warnings: dict[str, Any] = {}

        def _extract_sync() -> tuple[str, dict[str, Any]]:
            return self._extract_and_backfill(
                source_path=source,
                image_dir=image_dir,
                llm_invoke=llm_invoke,
                image_registry=image_registry,
                want_images=want_images,
                max_image_bytes=max_image_bytes,
                min_image_pixel=min_image_pixel,
                max_images=max_images,
                textless_ratio_cap=textless_ratio_cap,
                warnings=warnings,
            )

        content, stats = await asyncio.to_thread(_extract_sync)

        # Defensive cleaning of layout-engine artifacts (picture-text
        # fragments, U+FFFD). The classic path above no longer produces them,
        # but cached re-feeds or a future pymupdf that removes the classic
        # path could re-introduce them; the count is surfaced as a warning.
        content, fragments_removed = _clean_layout_artifacts(content)
        if fragments_removed:
            warnings["pymupdf_picture_fragments_removed"] = fragments_removed

        if not content.strip():
            raise ValueError(
                f"extracted no usable text from {ctx.file_path} (doc_id={ctx.doc_id})"
            )

        if stats.get("dropped_over_cap"):
            warnings["pymupdf_images_over_cap"] = stats["dropped_over_cap"]
        if stats.get("skipped_too_small"):
            warnings["pymupdf_images_too_small"] = stats["skipped_too_small"]
        if stats.get("unanalyzed"):
            warnings["pymupdf_images_unanalyzed"] = stats["unanalyzed"]

        await ctx.rag._persist_parsed_full_docs(
            ctx.doc_id,
            {
                "content": content,
                "file_path": ctx.file_path,
                "parse_format": FULL_DOCS_FORMAT_RAW,
                "parse_engine": self.engine_name,
                "update_time": int(time.time()),
            },
        )
        await ctx.archive_source(str(source))
        return ParseResult(
            doc_id=ctx.doc_id,
            file_path=ctx.file_path,
            parse_format=FULL_DOCS_FORMAT_RAW,
            content=content,
            blocks_path="",
            parse_engine=self.engine_name,
            parse_warnings=warnings or None,
        )

    # ------------------------------------------------------------------
    # Plumbing shared with the native engines
    # ------------------------------------------------------------------
    def _cancel_events(self, ctx: ParseContext) -> tuple:
        """Cancel events for the LLM bridge (mirrors native_base.parse)."""
        from lightrag.parser.exceptions import (
            ParsePipelineCancelled,
            ParseShutdown,
        )

        cancel_event = threading.Event()
        shutdown_event = getattr(ctx.rag, "_parser_shutdown_event", None)
        return (
            cancel_event,
            (ctx.pipeline_cancel_event, ParsePipelineCancelled),
            (shutdown_event, ParseShutdown),
        )

    def _wants_images(self, ctx: ParseContext) -> bool:
        """True when the document opted into image analysis (``i`` option).

        Without ``i`` the parser never calls the VLM and never refuses on
        image grounds: image references are replaced with the unanalyzed
        marker and the document keeps processing (same contract as
        analyze_multimodal: sidecars are always written, analysis is gated).
        """
        raw = ""
        if isinstance(ctx.content_data, dict):
            raw = str(ctx.content_data.get("process_options") or "")
        return "i" in raw.replace(" ", "")

    def _build_llm_submit(self, ctx: ParseContext):
        """Build the loop-side VLM submit callable, or None without a VLM.

        Uses the dedicated ``vlm`` role func under the ``analysis`` cache
        namespace, mirroring the built-in drawing analysis path: hits must
        never collide with entity-extraction prompts, and identity
        partitioning keeps a model/host change from reusing stale rows.

        Returns ``(submit, image_registry)`` where ``image_registry`` maps a
        prompt sentinel to the image payload. The SyncLLMBridge contract
        forwards only ``(prompt, system_prompt)``, so the worker-side caller
        embeds a per-image sentinel in the prompt and the loop side resolves
        the payload through the registry — per-image payloads cross the
        thread boundary without widening the bridge's signature.
        """
        rag = ctx.rag
        build_config = getattr(rag, "_build_global_config", None)
        if build_config is None:
            return None, None
        global_config = build_config()
        vlm_func = (global_config.get("role_llm_funcs") or {}).get("vlm")
        if vlm_func is None:
            return None, None

        image_registry: dict[str, dict[str, Any]] = {}

        # Call the VLM role func DIRECTLY (mirroring the built-in drawing
        # analysis at pipeline.py _call_vlm_once): image_inputs flows through
        # the role wrapper's **kwargs into openai_complete_if_cache, which
        # accepts it. The use_llm_func_with_cache wrapper does NOT accept
        # image_inputs, and per-image payloads have no stable cache key
        # anyway, so caching here would need a per-image hash — an
        # optimization deliberately left out of this engine.
        async def _submit(prompt: str, *, system_prompt: str | None = None) -> str:
            payload = image_registry.get(prompt)
            return await vlm_func(
                prompt,
                system_prompt=system_prompt,
                image_inputs=[payload] if payload else None,
            )

        return _submit, image_registry

    # ------------------------------------------------------------------
    # Extraction (runs in the worker thread)
    # ------------------------------------------------------------------
    def _extract_and_backfill(
        self,
        *,
        source_path: Path,
        image_dir: Path,
        llm_invoke,
        image_registry: dict[str, dict[str, Any]] | None,
        want_images: bool,
        max_image_bytes: int,
        min_image_pixel: int,
        max_images: int,
        textless_ratio_cap: float,
        warnings: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Synchronous extraction; returns ``(final_text, stats)``."""
        import pymupdf
        import pymupdf4llm

        stats: dict[str, Any] = {
            "images_sent": 0,
            "images_analyzed": 0,
            "unanalyzed": 0,
            "skipped_too_small": 0,
            "dropped_over_cap": 0,
            "deduped": 0,
        }

        # Cache bytes by xref to dedup identical embedded images (a logo
        # repeated on every page is ONE VLM call, not N).
        seen_hash: dict[str, str] = {}
        # VLM descriptions keyed by rendered-image content hash: a logo
        # repeated across pages is ONE VLM call.
        description_cache: dict[str, str] = {}

        with pymupdf.open(source_path) as doc:
            self._assert_text_layer(doc, source_path.name, textless_ratio_cap)

            # Collect qualifying embedded images per page (original pixels,
            # byte/pixel/dedup/cap filtered), sorted top-to-bottom by bbox.
            # Markers are inserted INTO each page's markdown text at those
            # positions; pymupdf4llm never renders images for us
            # (``write_images=False``), so there is no second, unfiltered
            # render to reconcile.
            page_images: dict[int, list[dict[str, Any]]] = {}
            if want_images:
                page_images = self._collect_images(
                    doc,
                    image_dir,
                    max_image_bytes,
                    min_image_pixel,
                    max_images,
                    seen_hash,
                    stats,
                )

            # Per-page markdown from the CLASSIC rag path, no image
            # references. Deterministic page order lets markers attach to
            # the right page. The layout engine must be disabled for the
            # duration of this call: it is process-global state (see the
            # _CLASSIC_IMAGE_SIZE_LIMIT comment for why), so the previous
            # value is saved and restored rather than left flipped.
            previous_use_layout = pymupdf4llm._use_layout
            try:
                pymupdf4llm.use_layout(False)
                page_chunks = pymupdf4llm.to_markdown(
                    doc,
                    write_images=False,
                    page_chunks=True,
                    show_progress=False,
                    image_size_limit=_CLASSIC_IMAGE_SIZE_LIMIT,
                )
            finally:
                pymupdf4llm.use_layout(previous_use_layout)
            if not isinstance(page_chunks, list):
                page_chunks = [{"metadata": {"page_number": 1}, "text": page_chunks}]

            # llm_invoke was built on the loop thread (parse()) and is called
            # only here, in this worker thread — exactly the SyncLLMBridge
            # contract (constructed on the loop, called from a worker).

            parts: list[str] = []
            for chunk in page_chunks:
                metadata = chunk.get("metadata") or {}
                # Layout-path chunks key the page as "page_number"; the
                # classic rag path uses "page". Accept both so the image
                # markers attach to the right page on either path.
                page_no = int(
                    metadata.get("page_number") or metadata.get("page") or 0
                )
                page_text = chunk.get("text") or ""
                if not want_images:
                    parts.append(page_text)
                    continue
                items = page_images.get(page_no - 1, [])
                if not items:
                    parts.append(page_text)
                    continue
                # One marker per qualifying image, appended in bbox order.
                # Position within the page is approximate (page end); the
                # marker text carries the attribution, which is what KG
                # extraction and Q&A rely on.
                markers = []
                for item in items:
                    desc = self._analyze_image(
                        llm_invoke,
                        item["path"],
                        stats,
                        image_registry,
                        description_cache=description_cache,
                    )
                    markers.append(f"{_IMAGE_MARKER_OPEN}{desc}{_IMAGE_MARKER_CLOSE}")
                parts.append(page_text.rstrip("\n") + "\n\n" + "\n".join(markers) + "\n")
            return "\n".join(parts), stats

    def _assert_text_layer(
        self, doc, filename: str, textless_ratio_cap: float
    ) -> None:
        """Refuse mostly-textless PDFs (scanned) with a loud, actionable error."""
        total = doc.page_count
        if total == 0:
            raise ScannedPdfError(f"PDF has no pages: {filename}")
        textless = sum(
            1
            for page in doc
            if len((page.get_text("text") or "").strip()) < _MIN_PAGE_TEXT_CHARS
        )
        ratio = textless / total
        if ratio > textless_ratio_cap:
            raise ScannedPdfError(
                f"{ratio:.0%} of {total} pages in {filename} have no text layer "
                f"(cap {textless_ratio_cap:.0%}). The pymupdf engine does no OCR; "
                "route scanned PDFs to an OCR-capable engine (mineru/docling) "
                "instead of losing their content."
            )
        if textless:
            logger.warning(
                "[pymupdf] %d/%d pages without text layer in %s (under cap, proceeding)",
                textless,
                total,
                filename,
            )

    def _collect_images(
        self,
        doc,
        image_dir: Path,
        max_image_bytes: int,
        min_image_pixel: int,
        max_images: int,
        seen_hash: dict[str, str],
        stats: dict[str, Any],
    ) -> dict[int, list[dict[str, Any]]]:
        """Render qualifying embedded raster images to PNG files.

        Returns ``{page_no: [{"path": ..., "bbox": ...}, ...]}`` for images
        that qualify under the byte/pixel/dedup/cap filters, each page's
        list sorted top-to-bottom by bbox so markers read in visual order.
        Rendering goes through the pixmap of the embedded image itself (not
        a page clip), so the VLM sees the original pixels rather than a
        page-region re-render that would include overlapping text.
        """

        page_images: dict[int, list[dict[str, Any]]] = {}
        seen_xref_pages: dict[str, int] = {}
        sent = 0
        for pno in range(doc.page_count):
            page = doc[pno]
            page_items: list[dict[str, Any]] = []
            for info in page.get_image_info(xrefs=True):
                xref = info.get("xref", 0)
                if xref <= 0:
                    continue
                key = str(xref)
                # Same xref on multiple pages (repeated logo): analyze once,
                # mark every occurrence so each page's text carries it.
                if key in seen_xref_pages:
                    stats["deduped"] += 1
                    page_items.append(
                        {
                            "path": image_dir / f"img-{seen_xref_pages[key]}-{xref}.png",
                            "bbox": info.get("bbox"),
                            "repeat": True,
                        }
                    )
                    continue
                if sent >= max_images:
                    stats["dropped_over_cap"] = stats.get("dropped_over_cap", 0) + 1
                    continue
                raw = doc.extract_image(xref)
                if not raw or not raw.get("image"):
                    continue
                data = raw["image"]
                width = int(raw.get("width") or 0)
                height = int(raw.get("height") or 0)
                if width < min_image_pixel or height < min_image_pixel:
                    stats["skipped_too_small"] += 1
                    continue
                if len(data) > max_image_bytes:
                    stats["skipped_too_small"] += 1
                    logger.debug(
                        "[pymupdf] image xref=%s page=%d exceeds VLM_MAX_IMAGE_BYTES (%d > %d); skipped",
                        xref,
                        pno,
                        len(data),
                        max_image_bytes,
                    )
                    continue
                digest = hashlib.sha256(data).hexdigest()
                if digest in seen_hash:
                    # Distinct xref, byte-identical content: analyze once.
                    stats["deduped"] += 1
                    seen_xref_pages[key] = seen_hash[digest]
                    page_items.append(
                        {
                            "path": image_dir / f"img-{seen_hash[digest]}-dup.png",
                            "bbox": info.get("bbox"),
                            "repeat": True,
                        }
                    )
                    continue
                out_path = image_dir / f"img-{pno}-{xref}.png"
                _save_normalized_png(data, out_path)
                if not out_path.exists():
                    continue
                seen_hash[key] = str(pno)
                seen_xref_pages[key] = pno
                seen_hash[digest] = pno  # content-hash → first page index
                page_items.append({"path": out_path, "bbox": info.get("bbox")})
                sent += 1
            if page_items:
                # bbox is a plain (x0, y0, x1, y1) tuple from get_image_info.
                page_items.sort(key=lambda item: item["bbox"][1] if item["bbox"] else 0)
                page_images[pno] = page_items
        stats["images_sent"] = sent
        return page_images

    def _analyze_image(
        self,
        llm_invoke,
        file_path: Path,
        stats: dict[str, Any],
        image_registry: dict[str, dict[str, Any]] | None,
        description_cache: dict[str, str] | None = None,
    ) -> str:
        """Describe one image through the VLM; failures degrade to a marker.

        A VLM failure must not fail the whole document: the position is kept
        with an explicit ``[图片: 未分析]`` marker and counted in
        ``parse_warnings`` so the operator can see and retry. The image
        payload crosses the thread boundary through ``image_registry`` keyed
        by the prompt sentinel (the bridge forwards prompts only).

        ``description_cache`` dedups by rendered-image content hash across
        this document: pymupdf4llm writes one file per page reference, so a
        logo on every page is N byte-identical files but ONE VLM call.
        """
        if llm_invoke is None:
            stats["unanalyzed"] = stats.get("unanalyzed", 0) + 1
            return _IMAGE_UNANALYZED
        try:
            raw = file_path.read_bytes()
        except OSError:
            stats["unanalyzed"] = stats.get("unanalyzed", 0) + 1
            return _IMAGE_UNANALYZED
        # Content-hash dedup across per-page re-renders of the same image.
        digest = hashlib.sha256(raw).hexdigest()
        if description_cache is not None:
            cached = description_cache.get(digest)
            if cached is not None:
                return cached
        payload = {
            "base64": base64.b64encode(raw).decode("ascii"),
            "mime_type": "image/png",
            "source_id": file_path.stem,
            "source_file": str(file_path),
            "modality": "image",
        }
        prompt = f"{_IMAGE_ANALYSIS_PROMPT}\n[image: {file_path.stem}]"
        if image_registry is not None:
            image_registry[prompt] = payload
        try:
            result = llm_invoke(prompt)
        except Exception as exc:  # noqa: BLE001 — degrade, don't fail the doc
            logger.warning(
                "[pymupdf] VLM analysis failed for %s: %s; leaving unanalyzed marker",
                file_path.name,
                exc,
            )
            stats["unanalyzed"] = stats.get("unanalyzed", 0) + 1
            return _IMAGE_UNANALYZED
        desc = _extract_description(result)
        if not desc:
            stats["unanalyzed"] = stats.get("unanalyzed", 0) + 1
            return _IMAGE_UNANALYZED
        if description_cache is not None:
            description_cache[digest] = desc
        stats["images_analyzed"] = stats.get("images_analyzed", 0) + 1
        return desc


def _save_normalized_png(data: bytes, out_path: Path) -> None:
    """Write the embedded image bytes as PNG, converting when needed.

    Most embedded PDF images are already PNG-compatible; for other encodings
    (jpeg2000, cmyk jpeg ...) re-encode through a pixmap so the VLM payload
    is always a decodable raster.
    """
    try:
        # Cheap passthrough: pymupdf extracts png/jpg raw bytes directly and
        # both are accepted by every vision endpoint.
        if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff":
            out_path.write_bytes(data)
            return
        import pymupdf

        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.Pixmap(image=data))
        out_path.write_bytes(pix.tobytes("png"))
    except Exception as exc:  # noqa: BLE001 — one bad image must not fail the doc
        logger.warning(
            "[pymupdf] failed to normalize image for %s: %s; skipped",
            out_path.name,
            exc,
        )


_JSON_DESC_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_description(result: Any) -> str:
    """Pull the human-facing description out of the VLM JSON response.

    The built-in drawing analysis requests ``{"type": "json_object"}`` and
    reads ``summary``; we mirror that so responses stay interoperable.
    Falls back to a trimmed plain-text answer for models that ignore the
    JSON instruction.
    """
    if isinstance(result, (bytes, bytearray)):
        result = result.decode("utf-8", errors="replace")
    text = str(result).strip()
    if not text:
        return ""
    match = _JSON_DESC_RE.search(text)
    if match:
        try:
            obj = json.loads(match.group(0))
            for key in ("summary", "description", "content", "text"):
                value = obj.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return json.dumps(obj, ensure_ascii=False)[:500]
        except json.JSONDecodeError:
            pass
    return text[:500]


# Prompt mirrors the built-in MULTIMODAL_PROMPTS["image_analysis"] intent in a
# compact form: the output feeds KG extraction, so concrete visual facts beat
# meta commentary. Chinese marker text stays inside the parser (the user
# requirement is a Chinese-facing knowledge base); the JSON keys are English.
_IMAGE_ANALYSIS_PROMPT = (
    "Describe this image from a document for a knowledge base. Return ONE JSON "
    'object: {"summary": "<2-4 sentence Chinese description>", '
    '"type": "<chart|diagram|photo|screenshot|logo|table_image|other>"}. '
    "Quote visible text verbatim (short) or summarize it (long). For charts, "
    "state axes/series and the key takeaway. Do not invent content that is "
    "not visible."
)
