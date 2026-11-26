"""Steps: each one gets a URL and returns a `document()` — JSON, never an object, never an exception for a bad page.

A step is an `@task`: in Windmill it becomes its own job (with `retry`, `timeout` and cache), locally it is a plain
coroutine. `ok: false` with a `reason` is the signal for the cascade to try the next step; an exception is for the
unexpected and is retried by Windmill.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime

import httpx
import trafilatura
from wmill import task

from ..credentials import binding
from ..document import MAX_TEXT, document

__all__ = ["direct", "exa", "firecrawl", "spider", "tavily"]

TIMEOUT = 30.0
UA = "rb-workflows/0.1 (+https://github.com/bolandeu)"

# `blocked` — the service refused this page (403/429): another service may still get it.
BLOCKED = frozenset({401, 403, 429})


def _empty(service: str, url: str, *, reason: str, status: int | None = None, cost: float | None = None) -> dict:
    return document(url, source=service, ok=False, reason=reason, status=status, cost_usd=cost, fetched_at=_now())


def _now() -> str:
    """When this attempt happened, UTC: a service that reports no date still gets an honest one for our own fetch."""
    return datetime.now(UTC).isoformat(timespec="seconds")


_H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _first(html: str, pattern: re.Pattern[str]) -> str | None:
    found = pattern.search(html)
    return re.sub(r"<[^>]+>", " ", found.group(1)).strip() or None if found else None


def _h1(html: str) -> str | None:
    """The first `<h1>` as text: the cheap answer for a step that has no parser of its own (see `direct`)."""
    return _first(html, _H1)


def _title(html: str) -> str | None:
    """`<title>` as written — trafilatura may prefer the `<h1>`, which is not what the head says."""
    return _first(html, _TITLE)


@task
async def exa(url: str, *, proxy: str | None = None) -> dict:
    """Exa `/contents`: the best text for an LLM, billed per page (`costDollars.total`)."""
    api_key, proxy = binding("exa", proxy=proxy)
    if not api_key:
        return _empty("exa", url, reason="no_key")
    payload = {"urls": [url], "text": {"maxCharacters": MAX_TEXT}}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, proxy=proxy, trust_env=False) as client:
            response = await client.post(
                "https://api.exa.ai/contents", json=payload, headers={"x-api-key": api_key, "User-Agent": UA}
            )
    except httpx.HTTPError as exc:
        return _empty("exa", url, reason=f"error:{type(exc).__name__}")
    cost = ((response.json().get("costDollars") or {}).get("total")) if response.text else None
    if response.status_code in BLOCKED:
        return _empty("exa", url, reason="blocked", status=response.status_code, cost=cost)
    if response.status_code >= 400:
        return _empty("exa", url, reason=f"http:{response.status_code}", status=response.status_code, cost=cost)
    found = (response.json().get("results") or [None])[0]
    if not found or not found.get("text"):
        return _empty("exa", url, reason="empty_text", status=response.status_code, cost=cost)
    return document(
        url,
        source="exa",
        ok=True,
        text=found.get("text"),
        fetched_at=_now(),  # Exa answers with the text only: no markup, no head, no date
        final_url=found.get("url"),
        title=found.get("title"),
        status=response.status_code,
        via="proxy" if proxy else "direct",
        cost_usd=cost,
    )


@task
async def tavily(url: str, *, proxy: str | None = None) -> dict:
    """Tavily `/extract`: `raw_content` of the page, billed per successful extraction."""
    api_key, proxy = binding("tavily", proxy=proxy)
    if not api_key:
        return _empty("tavily", url, reason="no_key")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, proxy=proxy, trust_env=False) as client:
            response = await client.post(
                "https://api.tavily.com/extract",
                json={"urls": [url]},
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": UA},
            )
    except httpx.HTTPError as exc:
        return _empty("tavily", url, reason=f"error:{type(exc).__name__}")
    if response.status_code in BLOCKED:
        return _empty("tavily", url, reason="blocked", status=response.status_code)
    if response.status_code >= 400:
        return _empty("tavily", url, reason=f"http:{response.status_code}", status=response.status_code)
    body = response.json()
    found = (body.get("results") or [None])[0]
    if not found or not found.get("raw_content"):
        return _empty("tavily", url, reason="empty_text", status=response.status_code)
    return document(
        url,
        source="tavily",
        ok=True,
        text=found.get("raw_content"),
        fetched_at=_now(),  # Tavily answers with the text only: no markup, no head, no date
        final_url=found.get("url"),
        status=response.status_code,
        via="proxy" if proxy else "direct",
        cost_usd=1.0 / 1000 if body.get("usage", {}).get("credits") else None,  # credits, not USD: keep it honest
    )


@task
async def firecrawl(url: str, *, proxy: str | None = None) -> dict:
    """Firecrawl `/v1/scrape`: the page as markdown and html, with the head it read — billed in credits, not USD."""
    api_key, proxy = binding("firecrawl", proxy=proxy)
    if not api_key:
        return _empty("firecrawl", url, reason="no_key")
    payload = {"url": url, "formats": ["markdown", "html"], "onlyMainContent": True}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT * 3, proxy=proxy, trust_env=False) as client:
            response = await client.post(
                "https://api.firecrawl.dev/v1/scrape",
                json=payload,
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": UA},
            )
    except httpx.HTTPError as exc:
        return _empty("firecrawl", url, reason=f"error:{type(exc).__name__}")
    if response.status_code in BLOCKED:
        return _empty("firecrawl", url, reason="blocked", status=response.status_code)
    if response.status_code >= 400:
        return _empty("firecrawl", url, reason=f"http:{response.status_code}", status=response.status_code)
    found = response.json().get("data") or {}
    meta = found.get("metadata") or {}
    markdown, html = found.get("markdown"), found.get("html")
    if not markdown and not html:
        return _empty("firecrawl", url, reason="empty_text", status=response.status_code)
    return document(
        url,
        source="firecrawl",
        ok=True,
        text=markdown or trafilatura.extract(html or "") or html,
        html=html,
        markdown=markdown,
        title=meta.get("title"),
        h1=_h1(html or ""),
        description=meta.get("description"),
        fetched_at=meta.get("cachedAt") or _now(),
        final_url=meta.get("url") or meta.get("sourceURL"),
        status=meta.get("statusCode") or response.status_code,
        via="proxy" if proxy else "direct",
        cost_usd=None,  # credits, not USD: the price of a credit is the account's business, not ours
    )


@task
async def spider(url: str, *, proxy: str | None = None, render: bool = False) -> dict:
    """`spider fetch --json`: our own stack (fingerprint, proxies, browser) — the step that survives blocks."""
    argv = ["spider", "fetch", url, "--json", "--include", "markdown,text,html"]
    if render:
        argv.append("--render")
    if proxy:
        argv += ["--set", f"crawl.proxy_urls={proxy}"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT * 3, check=False)  # noqa: S603
    except FileNotFoundError:
        return _empty("spider", url, reason="not_installed")
    except subprocess.TimeoutExpired:
        return _empty("spider", url, reason="timeout")
    try:
        page = json.loads(proc.stdout)
    except ValueError:
        return _empty("spider", url, reason=f"not_json:{proc.returncode}")
    if proc.returncode != 0 or page.get("error"):
        reason = "blocked" if page.get("status") in BLOCKED else f"error:{page.get('error') or proc.returncode}"
        return _empty("spider", url, reason=reason, status=page.get("status"))
    body = page.get("text") or page.get("markdown")
    if not body:
        return _empty("spider", url, reason="empty_text", status=page.get("status"))
    seo = page.get("seo") or {}
    return document(
        url,
        source="spider",
        ok=True,
        text=body,
        html=page.get("html"),
        markdown=page.get("markdown"),
        h1=seo.get("h1"),
        description=seo.get("meta_description"),
        fetched_at=page.get("fetched_at"),
        final_url=page.get("final_url"),
        status=page.get("status"),
        title=seo.get("title"),
        via=page.get("via"),
    )


@task
async def direct(url: str, *, proxy: str | None = None) -> dict:
    """Plain HTTP GET: the last resort, no key, no cost — and no way around a JS-only page."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, proxy=proxy, follow_redirects=True, trust_env=False) as client:
            response = await client.get(url, headers={"User-Agent": UA})
    except httpx.HTTPError as exc:
        return _empty("direct", url, reason=f"error:{type(exc).__name__}")
    if response.status_code in BLOCKED:
        return _empty("direct", url, reason="blocked", status=response.status_code)
    if response.status_code >= 400:
        return _empty("direct", url, reason=f"http:{response.status_code}", status=response.status_code)
    body = response.text
    if not body.strip():
        return _empty("direct", url, reason="empty_text", status=response.status_code)
    main = trafilatura.extract(body, include_comments=False, include_tables=True, favor_precision=True)
    meta = trafilatura.extract_metadata(body, default_url=str(response.url))
    return document(
        url,
        source="direct",
        ok=True,
        text=main or body,
        html=body,
        markdown=trafilatura.extract(body, include_comments=False, output_format="markdown"),
        h1=_h1(body),
        title=_title(body) or (meta.title if meta else None),
        description=meta.description if meta else None,
        fetched_at=(meta.date if meta and meta.date else _now()),
        final_url=str(response.url),
        status=response.status_code,
        via="proxy" if proxy else "direct",
        cost_usd=0.0,
    )


def text_sha256(text: str) -> str:
    """Content identity, for deduplicating the same page fetched twice."""
    return hashlib.sha256(text.encode()).hexdigest()
