#!/usr/bin/env python3
"""Registration for the in-tree ``pymupdf`` parser engine.

The engine ships with this checkout rather than as a separate package, so it
cannot use the ``lightrag.parsers`` entry-point discovery.  Instead
``create_app`` (and the parser debug CLI) call :func:`register_pymupdf_parser`
right after ``load_third_party_parsers()`` and before routing-rule
validation, gated by ``PYMUPDF_PARSER_ENABLE`` (default on) so operators can
turn the engine off without editing routing rules.

Gate semantics:

- enabled (default): the engine registers unconditionally.  Whether it is
  *used* is decided purely by ``LIGHTRAG_PARSER`` routing — an unregistered
  engine name in a routing rule fails startup validation, a registered but
  unrouted engine is dead weight and nothing else.
- disabled: nothing registers; a routing rule naming ``pymupdf`` then fails
  startup validation loudly (the operator asked for an engine that does not
  exist), rather than silently falling back to legacy.

``pymupdf``/``pymupdf4llm`` are imported lazily via the ``ParserSpec.impl``
string — importing this module (and the registration itself) stays cheap,
and a deployment without the packages only fails when a document is actually
parsed with this engine.
"""

from __future__ import annotations

import os

from lightrag.parser.registry import ParserSpec, register_parser

ENGINE_NAME = "pymupdf"


def register_pymupdf_parser() -> bool:
    """Register the ``pymupdf`` engine spec. Returns True when registered.

    Idempotent: re-registration replaces the spec (same contract as
    ``register_parser``).  ``PYMUPDF_PARSER_ENABLE=false`` skips registration
    and returns False.
    """
    enabled = os.getenv("PYMUPDF_PARSER_ENABLE", "true").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return False

    def _concurrency() -> int:
        try:
            return max(1, int(os.getenv("MAX_PARALLEL_PARSE_PYMUPDF", "2")))
        except ValueError:
            return 2

    register_parser(
        ParserSpec(
            engine_name=ENGINE_NAME,
            impl="lightrag.parser.pymupdf_pdf.parser:PyMuPdfParser",
            suffixes=frozenset({"pdf"}),
            user_selectable=True,
            queue_group=ENGINE_NAME,
            # Own its group's concurrency (baked in at registration, same as
            # third-party specs; built-in groups are sized by instance fields).
            concurrency=2,
            endpoint_configured=lambda: True,
        )
    )
    return True
