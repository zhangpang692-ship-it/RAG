"""PDF parser engine built on pymupdf4llm with VLM image description backfill.

Pipeline inside one ``parse`` call:

1. ``pymupdf4llm.to_markdown`` extracts the text layer as markdown
   (headings, lists, tables-as-text) and renders each qualifying image
   region to a PNG file next to the document.
2. Images are pre-filtered (raster presence, byte/pixel floors from the
   shared VLM caps, content-hash dedup, per-document cap) — the same
   thresholds as the built-in multimodal analysis so ``VLM_MAX_IMAGE_BYTES``
   / ``VLM_MIN_IMAGE_PIXEL`` behave identically for both engines.
3. Every surviving image is sent to the VLM role (``VLM_LLM_*`` config) and
   its description replaces the ``![](path)`` markdown reference with
   ``[图片: <description>]``. A failed or skipped analysis leaves
   ``[图片: 未分析]`` so the position information is never silently lost.
4. The final text is stored as a ``raw`` document; chunking and KG
   extraction then see plain text exactly as with the legacy engine.

Scanned PDFs (pages without a text layer above the configured share) are
REFUSED with a clear error — pymupdf4llm has no OCR, so silently sending
whole pages to the VLM would lose most of the text.
"""
