"""`yandex_maps`: fetch and parse a Yandex Maps organization card through `web-fetch`."""

from __future__ import annotations

from wmill import task, workflow

from ..profile_maps import parse_map_document
from .web_fetch import web_fetch

__all__ = ["fetch_yandex_maps_page", "yandex_maps"]


@task
async def fetch_yandex_maps_page(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch a Yandex Maps card URL through `web-fetch`."""
    return await web_fetch([url], budget_usd=budget_usd, proxy=proxy, steps=steps)


@workflow
async def yandex_maps(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect and parse an organization card from Yandex Maps."""
    fetched = await fetch_yandex_maps_page(url, budget_usd=budget_usd, proxy=proxy, steps=steps)
    doc = (fetched.get("documents") or [{}])[0]
    spent = float(fetched.get("budget_spent_usd") or 0.0)
    if not doc.get("ok"):
        return {
            "ok": False,
            "platform": "yandex_maps",
            "url": url,
            "card": None,
            "reason": doc.get("reason") or "fetch_failed",
            "provider": doc.get("source"),
            "tried": doc.get("tried") or [],
            "budget_spent_usd": round(spent, 6),
        }
    card = parse_map_document("yandex_maps", url, doc)
    return {
        "ok": True,
        "platform": "yandex_maps",
        "url": card["url"],
        "card": card,
        "provider": doc.get("source"),
        "tried": doc.get("tried") or [],
        "budget_spent_usd": round(spent, 6),
    }
