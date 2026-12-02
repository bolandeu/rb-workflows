"""The one shape every step returns: a JSON document, never an object.

A step's result is checkpointed in Windmill, so it has to be JSON: `datetime` comes back as a string, a tuple as a
list. Keeping the document plain also means the local run hands back exactly the shape a deployed run does.
"""

from __future__ import annotations

import hashlib
import re

__all__ = ["MAX_TEXT", "clean_html_for_storage", "document"]

MAX_TEXT = 200_000  # characters kept per page: a checkpoint must not carry a megabyte of text
_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.IGNORECASE | re.DOTALL)
_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*type=['\"]?application/ld\+json)[^>]*>.*?</script>",
    re.IGNORECASE | re.DOTALL,
)


def clean_html_for_storage(html: str | None) -> str | None:
    """Strip bulky `<style>`, `<svg>`, and non-JSON-LD `<script>` before capping at `MAX_TEXT`.

    WordPress/Elementor pages often exceed 500 KB of inline CSS/JS; stripping those keeps 100% of `<header>`, `<nav>`,
    `<main>`, `<img>`, `<table>`, `<footer>`, and JSON-LD intact inside the 200 KB Windmill checkpoint ceiling.
    """
    if not html:
        return None
    if len(html) > MAX_TEXT:
        html = _STYLE_RE.sub("", html)
        html = _SCRIPT_RE.sub("", html)
        html = _SVG_RE.sub("", html)
    return html[:MAX_TEXT] or None


def document(
    url: str,
    *,
    source: str,
    ok: bool,
    text: str | None = None,
    html: str | None = None,
    markdown: str | None = None,
    h1: str | None = None,
    description: str | None = None,
    fetched_at: str | None = None,
    final_url: str | None = None,
    status: int | None = None,
    title: str | None = None,
    via: str | None = None,
    cost_usd: float | None = None,
    reason: str | None = None,
    truncated: bool = False,
) -> dict:
    """One page as JSON: where it came from, how much it cost, when it was fetched, and — for a failure — why.

    The body travels in three views (`text` — main text, `markdown`, `html`) plus the head a page is judged by
    (`title`, `h1`, `description`), because the caller decides which of them it needs.

        A failure is a value, not an exception: `ok: false` with a `reason` (`blocked`, `empty_text`, `error`) is what
        lets the cascade move to the next step.
    """
    kept = (text or "")[:MAX_TEXT]
    return {
        "url": url,
        "final_url": final_url or url,
        "ok": ok,
        "status": status,
        "title": title,
        "h1": h1,
        "description": description,
        "text": kept,
        "html": clean_html_for_storage(html),
        "markdown": (markdown or "")[:MAX_TEXT] or None,
        "fetched_at": fetched_at,
        "text_sha256": hashlib.sha256(kept.encode()).hexdigest() if kept else None,
        "text_truncated": truncated or len(text or "") > len(kept),
        "source": source,
        "via": via,
        "cost_usd": cost_usd,
        "reason": reason,
    }
