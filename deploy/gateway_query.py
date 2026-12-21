"""Cross-space retrieval gateway for the Knowledge-Center deployment.

Implements docs/design/GatewayUserManagementDesign.md §5/§6: a single user
question fans out to every authorized space's /query/data, the structured
results merge into ONE context (chunk ids namespaced, references globally
re-numbered, doc ids resolved per space BEFORE the merge), the merged
context renders into the same prompt templates the spaces' own query path
uses, and the gateway itself streams the answer from the root .env LLM.

NDJSON response protocol (line-1 references invariant preserved by
construction — retrieval has fully finished before the stream starts):

    line 1: {"references": [{reference_id, file_path, doc_id, workspace}, ...]}
    line n: {"response": "<token>"}              (LLM stream)
    last:   {"response_time": <seconds>}
    ({\"warning\": \"workspace X unreachable\"} lines may precede line 1's
    successor chunks when a space failed and others survived)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx


# Chunk cap for the merged context: each space already applied its own
# chunk_top_k; the merge concatenates, so bound the total (character-based
# approximation — the design's phase-1 truncation policy).
MAX_MERGED_CHUNKS = 40
MAX_MERGED_ENTITIES = 60
MAX_MERGED_RELATIONS = 80

FANOUT_TIMEOUT_S = 90.0


class SpaceQueryError(Exception):
    """One space's retrieval failed (offline, timeout, HTTP error)."""


# ---------------------------------------------------------------------------
# Fan-out
# ---------------------------------------------------------------------------

async def fetch_space_data(
    client: httpx.AsyncClient,
    space: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any]:
    """POST /query/data to one space; returns its ``data`` dict.

    ``params`` is the caller-visible WebUI query settings (mode/top_k/chunk
    tokens/rerank/...), forwarded verbatim — the retrieval behaviour on every
    authorized space matches what the same settings would do on a single
    space's own WebUI.
    """
    body = {"query": params["query"], **{k: v for k, v in params.items() if k != "query"}}
    try:
        resp = await client.post(
            # internal_url：Manager 侧内部直连空间（回环）；space['url'] 是浏览器
            # 用的公网地址（经代理有登录门槛），服务端 fan-out 不得使用
            f"{space.get('internal_url', space['url'])}/query/data", json=body, timeout=FANOUT_TIMEOUT_S
        )
    except (httpx.HTTPError, OSError) as e:
        raise SpaceQueryError(f"{type(e).__name__}: {e}") from e
    if resp.status_code != 200:
        raise SpaceQueryError(f"HTTP {resp.status_code}: {resp.text[:150]}")
    payload = resp.json()
    if payload.get("status") != "success":
        raise SpaceQueryError(payload.get("message") or "query/data failure")
    return payload.get("data") or {}


async def fan_out(
    spaces: list[dict[str, Any]],
    params: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Query every space concurrently with the SAME user settings.

    Returns ``(data_by_workspace, failed_workspaces)`` — partial results are
    acceptable by design; the caller degrades to the survivors.
    """
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(
            *(fetch_space_data(client, space, params) for space in spaces),
            return_exceptions=True,
        )
    data_by_ws: dict[str, dict[str, Any]] = {}
    failed: list[str] = []
    for space, result in zip(spaces, results):
        if isinstance(result, BaseException):
            failed.append(space["name"])
            print(f"[gateway] space {space['name']} failed: {result}", flush=True)
        else:
            data_by_ws[space["name"]] = result
    return data_by_ws, failed


# ---------------------------------------------------------------------------
# Merge + re-number
# ---------------------------------------------------------------------------

def _chunk_content_key(chunk: dict[str, Any]) -> str:
    return (chunk.get("content") or "").strip()


def merge_space_data(data_by_ws: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Merge per-space /query/data payloads into one context-ready structure.

    - chunk ids namespaced ``<workspace>:<chunk_id>`` (per-workspace dedup
      keys would collide across spaces)
    - identical content across spaces deduplicated (first workspace wins)
    - every chunk carries ``workspace`` so post-merge code can attribute it
    - entities/relations concatenated with ``workspace`` tags (phase-1
      residue: no cross-space entity alignment — design §6)
    - references flattened with per-workspace ``doc_id`` (resolved by the
      space itself before the merge) — re-numbering happens after, over the
      merged chunk list, by the same ordinal rule the spaces use
    """
    merged_chunks: list[dict[str, Any]] = []
    seen_content: set[str] = set()
    merged_entities: list[dict[str, Any]] = []
    merged_relations: list[dict[str, Any]] = []
    per_ws_references: dict[str, list[dict[str, Any]]] = {}

    for workspace, data in data_by_ws.items():
        for chunk in data.get("chunks") or []:
            content_key = _chunk_content_key(chunk)
            if content_key and content_key in seen_content:
                continue
            seen_content.add(content_key)
            merged_chunks.append(
                {
                    # project to what render_chunks_context_text needs, plus
                    # merge-attribution fields
                    "content": chunk.get("content") or "",
                    "file_path": chunk.get("file_path") or "unknown_source",
                    "content_headings": chunk.get("content_headings"),
                    "chunk_id": f"{workspace}:{chunk.get('chunk_id') or ''}",
                    "workspace": workspace,
                }
            )
        merged_entities.extend(
            {**e, "workspace": workspace} for e in (data.get("entities") or [])
        )
        merged_relations.extend(
            {**r, "workspace": workspace} for r in (data.get("relationships") or [])
        )
        refs = data.get("references") or []
        # /query/data (post-fix) resolves doc_id per space; keep it attached.
        per_ws_references[workspace] = [
            {
                "file_path": ref.get("file_path") or "",
                "doc_id": ref.get("doc_id"),
                "workspace": workspace,
            }
            for ref in refs
        ]

    # Truncate AFTER dedup, before re-numbering (the ordinal depends on the
    # survivor set).
    merged_chunks = merged_chunks[:MAX_MERGED_CHUNKS]
    merged_entities = merged_entities[:MAX_MERGED_ENTITIES]
    merged_relations = merged_relations[:MAX_MERGED_RELATIONS]

    # Re-number references over the merged chunk list — the same
    # frequency-then-first-appearance rule the spaces use
    # (lightrag.utils.generate_reference_list_from_chunks, reimplemented here
    # to keep the Manager free of the lightrag import; the two implementations
    # must agree on the ordinal rule).
    file_path_counts: dict[str, int] = {}
    for chunk in merged_chunks:
        fp = chunk.get("file_path") or ""
        if fp and fp != "unknown_source":
            file_path_counts[fp] = file_path_counts.get(fp, 0) + 1
    ordered_paths: list[str] = []
    seen_paths: set[str] = set()
    for chunk in merged_chunks:
        fp = chunk.get("file_path") or ""
        if fp and fp != "unknown_source" and fp not in seen_paths:
            ordered_paths.append(fp)
            seen_paths.add(fp)
    ordered_paths.sort(key=lambda fp: -file_path_counts[fp])
    path_to_ref = {fp: str(i + 1) for i, fp in enumerate(ordered_paths)}

    for chunk in merged_chunks:
        chunk["reference_id"] = path_to_ref.get(chunk.get("file_path") or "", "")

    references = []
    for fp in ordered_paths:
        references.append(
            {
                "reference_id": path_to_ref[fp],
                "file_path": fp,
                # per-workspace doc_id: find the FIRST space whose reference
                # list names this file_path (references were doc_id-resolved
                # per space before the merge)
                "doc_id": _resolve_doc_id(fp, data_by_ws),
                "workspace": _resolve_workspace_of_path(fp, data_by_ws),
            }
        )

    return {
        "chunks": merged_chunks,
        "entities": merged_entities,
        "relationships": merged_relations,
        "references": references,
    }


def _resolve_workspace_of_path(file_path: str, data_by_ws: dict[str, dict[str, Any]]) -> str | None:
    for workspace, data in data_by_ws.items():
        for ref in data.get("references") or []:
            if ref.get("file_path") == file_path:
                return workspace
    return None


def _resolve_doc_id(file_path: str, data_by_ws: dict[str, dict[str, Any]]) -> str | None:
    for workspace, data in data_by_ws.items():
        for ref in data.get("references") or []:
            if ref.get("file_path") == file_path:
                return ref.get("doc_id")
    return None


# ---------------------------------------------------------------------------
# Context rendering (mirrors lightrag's kg_query_context / naive path)
# ---------------------------------------------------------------------------

def render_merged_context(merged: dict[str, Any], mode: str) -> str:
    """Render the merged data into the same shape PROMPTS['kg_query_context']
    / ['naive_query_context'] expect (the templates live in the spaces; the
    gateway mirrors their exact placeholder structure)."""
    chunks_text = "\n".join(
        json.dumps(
            {
                "reference_id": c["reference_id"],
                "content": c["content"],
                **({"content_headings": c["content_headings"]} if c.get("content_headings") else {}),
            },
            ensure_ascii=False,
        )
        for c in merged["chunks"]
    )
    reference_list_str = "\n".join(
        f"[{r['reference_id']}] {r['file_path']} ({r['workspace']})"
        for r in merged["references"]
        if r["reference_id"]
    )

    if mode == "naive":
        return (
            "Document Chunks (Each entry has a reference_id refer to the "
            "`Reference Document List`):\n\n```json\n" + chunks_text + "\n```\n\n"
            "Reference Document List (Each entry starts with a [reference_id] "
            "that corresponds to entries in the Document Chunks; the "
            "parenthesised workspace names which knowledge graph holds the "
            "document):\n\n```\n" + reference_list_str + "\n```\n"
        )

    entities_str = "\n".join(
        json.dumps(e, ensure_ascii=False, default=str) for e in merged["entities"]
    )
    relations_str = "\n".join(
        json.dumps(r, ensure_ascii=False, default=str) for r in merged["relationships"]
    )
    return (
        "Knowledge Graph Data (Entity):\n\n```json\n" + entities_str + "\n```\n\n"
        "Knowledge Graph Data (Relationship):\n\n```json\n" + relations_str + "\n```\n\n"
        "Document Chunks (Each entry has a reference_id refer to the "
        "`Reference Document List`):\n\n```json\n" + chunks_text + "\n```\n\n"
        "Reference Document List (Each entry starts with a [reference_id] "
        "that corresponds to entries in the Document Chunks; the "
        "parenthesised workspace names which knowledge graph holds the "
        "document):\n\n```\n" + reference_list_str + "\n```\n"
    )


SYSTEM_PROMPT_TEMPLATE = """---Role---

You are an expert AI assistant specializing in synthesizing information from a provided knowledge base. Your primary function is to answer user queries accurately by ONLY using the information within the provided **Context**.

---Goal---

Generate a comprehensive, well-structured answer to the user query.
The answer must integrate relevant facts from the Knowledge Graph and Document Chunks found in the **Context**.
Consider the conversation history if provided to maintain conversational flow and avoid repeating information.

---Instructions---

1. Step-by-Step Instruction:
  - Carefully determine the user's query intent in the context of the conversation history to fully understand the user's information need.
  - Scrutinize both `Knowledge Graph Data` and `Document Chunks` in the **Context**. Identify and extract all pieces of information that are directly relevant to answering the user query.
  - Weave the extracted facts into a coherent and logical response. Your own knowledge must ONLY be used to formulate fluent sentences and connect ideas, NOT to introduce any external information.
  - Track the reference_id of the document chunk which directly support the facts presented in the response. Correlate reference_id with the entries in the `Reference Document List` to generate the appropriate citations.
  - Generate a references section at the end of the response. Each reference document must directly support the facts presented in the response.
  - Do not generate anything after the reference section.

2. Content & Grounding:
  - Strictly adhere to the provided context from the **Context**; DO NOT invent, assume, or infer any information not explicitly stated.
  - If the answer cannot be found in the **Context**, state that you do not have enough information to answer. Do not attempt to guess.

3. Formatting & Language:
  - The response MUST be in the same language as the user query.
  - The response MUST utilize Markdown formatting for enhanced clarity and structure (e.g., headings, bold text, bullet points).
  - The response should be presented in {response_type}.

4. References Section Format:
  - The References section should be under heading: `### References`
  - Reference list entries should adhere to the format: `* [n] Document Title (Knowledge Graph Name)`. The knowledge graph name in parentheses is MANDATORY — copy it exactly from the Reference Document List entry (the parenthesised name at the end). Do not include a caret (`^`) after opening square bracket (`[`).
  - The Document Title in the citation must retain its original language.
  - Output each citation on an individual line
  - Provide maximum of 5 most relevant citations.
  - Do not generate footnotes section or any comment, summary, or explanation after the references.

5. Reference Section Example:
```
### References

- [1] Document Title One (Knowledge Graph A)
- [2] Document Title Two (Knowledge Graph B)
```

6. Additional Instructions: {user_prompt}


---Context---

{context_data}
"""


def build_messages(
    query: str,
    context_data: str,
    user_prompt: str | None,
    conversation_history: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
        context_data=context_data,
        response_type="Multiple Paragraphs",
        user_prompt=(user_prompt or "").strip() or "None.",
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for turn in conversation_history or []:
        role = turn.get("role")
        content = turn.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": query})
    return messages


# ---------------------------------------------------------------------------
# LLM streaming (root .env OpenAI-compatible binding)
# ---------------------------------------------------------------------------

def load_llm_env(root_env: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in root_env.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


async def stream_llm_tokens(env: dict[str, str], messages: list[dict[str, str]]):
    """Yield tokens from the OpenAI-compatible endpoint in the root .env."""
    from openai import AsyncOpenAI

    host = env.get("LLM_BINDING_HOST") or ""
    api_key = env.get("LLM_BINDING_API_KEY") or ""
    model = env.get("LLM_MODEL") or ""
    if not (host and api_key and model):
        raise RuntimeError("LLM_BINDING_HOST / LLM_BINDING_API_KEY / LLM_MODEL missing in root .env")

    client = AsyncOpenAI(base_url=host, api_key=api_key, timeout=240.0)
    stream = await client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True,
    )
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content
    await client.close()
