"""`twogis`: fetch and parse a 2GIS organization card through `web-fetch`."""

from __future__ import annotations

from wmill import task, workflow

from ..profile_maps import parse_map_document
from .web_fetch import web_fetch

__all__ = ["fetch_twogis_page", "twogis"]


@task
async def fetch_twogis_page(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch a 2GIS card URL through `web-fetch`."""
    return await web_fetch([url], budget_usd=budget_usd, proxy=proxy, steps=steps)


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
    return {
        "ok": True,
        "platform": "2gis",
        "url": card["url"],
        "card": card,
        "provider": doc.get("source"),
        "tried": doc.get("tried") or [],
        "budget_spent_usd": round(spent, 6),
    }
