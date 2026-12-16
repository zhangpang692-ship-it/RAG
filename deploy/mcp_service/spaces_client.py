"""Shared REST helpers for tools that call a single space's HTTP API.

Every space-facing tool goes through :func:`space_get` / :func:`space_post`
so error handling is uniform: network/OSError failures raise
:class:`SpaceUnreachableError` (tools convert it into a failed-entries
entry or a RuntimeError), non-200 responses raise with the status code and
a bounded body excerpt, JSON decoding is checked once.

Authorization: these calls are manager-internal (loopback, same trust
domain as the fan-out in gateway_query.py) — spaces accept unauthenticated
requests from localhost, so no API key is forwarded.
"""

from __future__ import annotations

from typing import Any

import httpx

_SPACE_TIMEOUT_S = 15.0


class SpaceRequestError(Exception):
    """A space's REST endpoint failed (offline, timeout, non-200, bad JSON)."""


class SpaceUnreachableError(SpaceRequestError):
    """The space did not answer (connection error / timeout) — degraded
    outputs are allowed; a hard failure is not silently swallowed."""


async def space_get(url: str, path: str, params: dict[str, Any] | None = None) -> Any:
    """GET one space endpoint, return the decoded JSON body."""
    return await _space_request("GET", url, path, params=params)


async def space_post(url: str, path: str, json_body: dict[str, Any]) -> Any:
    """POST one space endpoint with a JSON body, return the decoded JSON."""
    return await _space_request("POST", url, path, json_body=json_body)


async def _space_request(
    method: str,
    url: str,
    path: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Any:
    try:
        async with httpx.AsyncClient(timeout=_SPACE_TIMEOUT_S) as client:
            resp = await client.request(
                method, f"{url}{path}", params=params, json=json_body
            )
    except (httpx.HTTPError, OSError) as e:
        raise SpaceUnreachableError(f"{url}{path}: {type(e).__name__}: {e}") from e
    if resp.status_code != 200:
        raise SpaceRequestError(
            f"{url}{path}: HTTP {resp.status_code}: {resp.text[:150]}"
        )
    try:
        return resp.json()
    except ValueError as e:
        raise SpaceRequestError(f"{url}{path}: invalid JSON response") from e
