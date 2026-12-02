"""Keyed / self-hosted web providers behind ``web_search`` (#5783).

``web.search_provider`` picks the backend: ``duckduckgo`` (default, the keyless ``ddgs``
path in ``tools.lg_tools``), ``tavily``, ``firecrawl`` or ``searxng``. The clients here are
plain async httpx calls that each return a list of ``{title, url, body}`` dicts or raise
:class:`WebProviderError` naming the provider — ``web_search`` falls back to DuckDuckGo
on any failure, so a raise here must never be swallowed into an empty result.

API keys come ONLY from env vars (``TAVILY_API_KEY`` / ``FIRECRAWL_API_KEY``) — never the
config file. A missing key is a provider failure, not a silent skip.
Optional SearXNG basic auth also comes only from env vars:
``SEARXNG_BASIC_AUTH_USER`` / ``SEARXNG_BASIC_AUTH_PASS`` (both or neither).

Extract clients for ``fetch_url`` (``web.extract_provider``) return markdown or raise
so the caller can fall back to plain HTTP fetching.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Any

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v1/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"

TAVILY_KEY_ENV = "TAVILY_API_KEY"
FIRECRAWL_KEY_ENV = "FIRECRAWL_API_KEY"
SEARXNG_USER_ENV = "SEARXNG_BASIC_AUTH_USER"
SEARXNG_PASS_ENV = "SEARXNG_BASIC_AUTH_PASS"

_TIMEOUT_S = 20.0
_USER_AGENT = "protoAgent/0.1 (+https://github.com/protoLabsAI/protoAgent)"

# Display names used in tool output / errors.
PROVIDER_LABELS = {
    "duckduckgo": "DuckDuckGo",
    "tavily": "Tavily",
    "firecrawl": "Firecrawl",
    "searxng": "SearXNG",
}


class WebProviderError(Exception):
    """A web provider call failed. ``str()`` always names the provider."""

    def __init__(self, provider: str, reason: str) -> None:
        self.provider = provider
        self.reason = reason
        super().__init__(f"{PROVIDER_LABELS.get(provider, provider)}: {reason}")


def _api_key(provider: str, env_var: str) -> str:
    key = (os.environ.get(env_var) or "").strip()
    if not key:
        raise WebProviderError(provider, f"{env_var} is not set (provider keys come from env vars only)")
    return key


def _searxng_auth():
    import httpx

    user = (os.environ.get(SEARXNG_USER_ENV) or "").strip()
    password = (os.environ.get(SEARXNG_PASS_ENV) or "").strip()
    if bool(user) != bool(password):
        raise WebProviderError("searxng", f"Set both {SEARXNG_USER_ENV} and {SEARXNG_PASS_ENV}, or neither")
    if not user:
        return None, ()
    credentials = f"{user}:{password}"
    token = base64.b64encode(credentials.encode()).decode()
    return httpx.BasicAuth(user, password), (credentials, token, password)


def _mask_searxng(text: str, secrets: tuple[str, ...]) -> str:
    # Mask URL userinfo even when the scheme fails validation. Redact before
    # truncating details, so a boundary cannot leave a partial secret behind.
    text = re.sub(r"(\b[\w+.-]+://)[^/\s]*@", r"\1***@", text)
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def _check_egress(provider: str, url: str) -> None:
    # The egress allowlist fetch_url honours (ADR 0008). These URLs are fixed or
    # operator-configured (never model-chosen), so with no allowlist there is nothing to
    # check; a configured SearXNG often lives on the LAN/loopback, so private hosts pass
    # (link-local/metadata stay blocked).
    from security import egress

    if not egress.is_enabled():
        return
    blocked = egress.check_url(url, allow_private=True, block_unresolvable=False)
    if blocked:
        raise WebProviderError(provider, blocked.removeprefix("Error:").strip())


def _client(transport: Any = None):
    import httpx

    return httpx.AsyncClient(
        timeout=_TIMEOUT_S,
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT},
        transport=transport,
    )


async def _request_json(
    provider: str, method: str, url: str, *, transport: Any = None,
    secrets: tuple[str, ...] = (), **kwargs,
) -> Any:
    import httpx

    _check_egress(provider, url)
    try:
        async with _client(transport) as client:
            resp = await client.request(method, url, **kwargs)
    except httpx.HTTPError as e:
        if provider == "searxng":
            detail = _mask_searxng(str(e).strip() or type(e).__name__, secrets)
            raise WebProviderError(provider, f"request failed: {detail}") from None
        raise WebProviderError(provider, f"request failed: {str(e).strip() or type(e).__name__}") from e
    if resp.status_code >= 400:
        if provider == "searxng" and resp.status_code in (401, 403):
            reason = "basic auth credentials were rejected" if kwargs.get("auth") else "basic auth appears to be required"
            raise WebProviderError(
                provider, f"HTTP {resp.status_code}: instance requires authentication; {reason}. "
                f"Check {SEARXNG_USER_ENV} and {SEARXNG_PASS_ENV}"
            )
        detail = resp.text or ""
        if provider == "searxng":
            detail = _mask_searxng(detail, secrets)
        detail = detail.strip().replace("\n", " ")[:200]
        raise WebProviderError(provider, f"HTTP {resp.status_code}" + (f": {detail}" if detail else ""))
    try:
        return resp.json()
    except ValueError as e:
        if provider == "searxng":
            raise WebProviderError(provider, "response was not valid JSON") from None
        raise WebProviderError(provider, "response was not valid JSON") from e


async def _post_json(provider: str, url: str, payload: dict, api_key: str, *, transport: Any = None) -> Any:
    return await _request_json(
        provider,
        "POST",
        url,
        json=payload,
        headers={"Authorization": f"Bearer {api_key}"},
        transport=transport,
    )


def _rows(provider: str, items: Any, body_keys: tuple[str, ...]) -> list[dict]:
    if not isinstance(items, list):
        raise WebProviderError(provider, "unexpected response shape (no result list)")
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        body = ""
        for k in body_keys:
            if item.get(k):
                body = str(item[k])
                break
        out.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "body": body,
            }
        )
    return out


async def tavily_search(query: str, max_results: int, *, transport: Any = None) -> list[dict]:
    key = _api_key("tavily", TAVILY_KEY_ENV)
    data = await _post_json(
        "tavily",
        TAVILY_SEARCH_URL,
        {"query": query, "max_results": max_results},
        key,
        transport=transport,
    )
    items = data.get("results") if isinstance(data, dict) else None
    return _rows("tavily", items, ("content", "snippet"))[:max_results]


async def firecrawl_search(query: str, max_results: int, *, transport: Any = None) -> list[dict]:
    key = _api_key("firecrawl", FIRECRAWL_KEY_ENV)
    data = await _post_json(
        "firecrawl",
        FIRECRAWL_SEARCH_URL,
        {"query": query, "limit": max_results},
        key,
        transport=transport,
    )
    if not isinstance(data, dict):
        raise WebProviderError("firecrawl", "unexpected response shape")
    if data.get("success") is False:
        raise WebProviderError("firecrawl", str(data.get("error") or "request was not successful"))
    items = data.get("data")
    if isinstance(items, dict):  # v2 shape: {"data": {"web": [...]}}
        items = items.get("web")
    return _rows("firecrawl", items, ("description", "snippet", "markdown"))[:max_results]


async def searxng_search(query: str, max_results: int, base_url: str, *, transport: Any = None) -> list[dict]:
    auth, secrets = _searxng_auth()
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise WebProviderError("searxng", "web.searxng_url is not set")
    if not (base.startswith("http://") or base.startswith("https://")):
        safe_base = _mask_searxng(base, secrets)
        raise WebProviderError("searxng", f"web.searxng_url must be http(s) — got {safe_base!r}")
    try:
        data = await _request_json(
            "searxng",
            "GET",
            f"{base}/search",
            params={"q": query, "format": "json"},
            transport=transport,
            secrets=secrets,
            **({"auth": auth} if auth is not None else {}),
        )
    except Exception as e:  # Invalid URLs and egress errors also reach the fallback log.
        reason = e.reason if isinstance(e, WebProviderError) else str(e).strip() or type(e).__name__
        raise WebProviderError("searxng", _mask_searxng(reason, secrets)) from None
    items = data.get("results") if isinstance(data, dict) else None
    return _rows("searxng", items, ("content", "snippet"))[:max_results]


async def provider_search(
    provider: str, query: str, max_results: int, *, searxng_url: str = "", transport: Any = None
) -> list[dict]:
    """Dispatch to the configured keyed/self-hosted provider (not DuckDuckGo)."""
    if provider == "tavily":
        return await tavily_search(query, max_results, transport=transport)
    if provider == "firecrawl":
        return await firecrawl_search(query, max_results, transport=transport)
    if provider == "searxng":
        return await searxng_search(query, max_results, searxng_url, transport=transport)
    raise WebProviderError(provider, "unknown search provider")


async def provider_extract(provider: str, url: str, *, transport: Any = None) -> str:
    """Extract one page as markdown using environment-only credentials."""
    if provider == "firecrawl":
        data = await _post_json(
            provider, FIRECRAWL_SCRAPE_URL, {"url": url, "formats": ["markdown"]},
            _api_key(provider, FIRECRAWL_KEY_ENV), transport=transport,
        )
        if not isinstance(data, dict) or data.get("success") is False:
            raise WebProviderError(provider, "scrape was not successful")
        result = data.get("data")
        content = result.get("markdown") if isinstance(result, dict) else None
    elif provider == "tavily":
        data = await _post_json(
            provider, TAVILY_EXTRACT_URL, {"urls": [url], "format": "markdown"},
            _api_key(provider, TAVILY_KEY_ENV), transport=transport,
        )
        results = data.get("results") if isinstance(data, dict) else None
        result = results[0] if isinstance(results, list) and results else None
        content = result.get("raw_content") if isinstance(result, dict) else None
    else:
        raise WebProviderError(provider, "unknown extract provider")
    if not isinstance(content, str) or not content.strip():
        raise WebProviderError(provider, "no extracted content")
    return content
