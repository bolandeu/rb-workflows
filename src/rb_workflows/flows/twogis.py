"""`twogis`: fetch and parse a 2GIS organization card through `web-fetch`."""

from __future__ import annotations

from wmill import task, workflow

from ..profile_maps import parse_map_document
from .web_fetch import web_fetch

__all__ = ["fetch_twogis_page", "twogis"]

API_FALLBACK_STEPS = ["exa", "firecrawl", "tavily"]


def _is_museum_stub(doc: dict) -> bool:
    """2GIS redirects plain/older headless browsers to `/museum?return_url=...` with HTTP 200."""
    final_url = str(doc.get("final_url") or "").lower()
    text = str(doc.get("text") or doc.get("markdown") or "").lower()
    return "/museum" in final_url or "ваш браузер устарел" in text


@task
async def fetch_twogis_page(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch a 2GIS card URL through `web-fetch`, falling back to API providers on `/museum` stub."""
    res = await web_fetch([url], budget_usd=budget_usd, proxy=proxy, steps=steps)
    doc = (res.get("documents") or [{}])[0]
    if doc.get("ok") and _is_museum_stub(doc) and (steps is None or any(s in API_FALLBACK_STEPS for s in steps)):
        fallback_steps = [s for s in (steps or API_FALLBACK_STEPS) if s != "spider"]
        if fallback_steps:
            spent = float(res.get("budget_spent_usd") or 0.0)
            rem = max(0.0, round(budget_usd - spent, 6)) if budget_usd is not None else None
            retry = await web_fetch([url], budget_usd=rem, proxy=proxy, steps=fallback_steps)
            retry["budget_spent_usd"] = round(spent + float(retry.get("budget_spent_usd") or 0.0), 6)
            return retry
    return res


@workflow
async def twogis(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect and parse an organization card from 2GIS."""
    fetched = await fetch_twogis_page(url, budget_usd=budget_usd, proxy=proxy, steps=steps)
    doc = (fetched.get("documents") or [{}])[0]
    spent = float(fetched.get("budget_spent_usd") or 0.0)
    if not doc.get("ok"):
        return {
            "ok": False,
            "platform": "2gis",
            "url": url,
            "card": None,
            "reason": doc.get("reason") or "fetch_failed",
            "provider": doc.get("source"),
            "tried": doc.get("tried") or [],
            "budget_spent_usd": round(spent, 6),
        }
    card = parse_map_document("2gis", url, doc)
    # 2GIS keeps reviews on the `/tab/reviews` sub-tab rather than the main firm card
    if (
        (card.get("reviews_count") or 0) > 0
        and not card.get("reviews")
        and "/tab/reviews" not in card["url"]
    ):
        reviews_url = card["url"].rstrip("/") + "/tab/reviews"
        rem = max(0.0, round(budget_usd - spent, 6)) if budget_usd is not None else None
        rev_fetched = await fetch_twogis_page(reviews_url, budget_usd=rem, proxy=proxy, steps=steps)
        spent += float(rev_fetched.get("budget_spent_usd") or 0.0)
        rev_doc = (rev_fetched.get("documents") or [{}])[0]
        if rev_doc.get("ok"):
            rev_card = parse_map_document("2gis", reviews_url, rev_doc)
            if rev_card.get("reviews"):
                card["reviews"] = rev_card["reviews"]
    return {
        "ok": True,
        "platform": "2gis",
        "url": card["url"],
        "card": card,
        "provider": doc.get("source"),
        "tried": doc.get("tried") or [],
        "budget_spent_usd": round(spent, 6),
    }
