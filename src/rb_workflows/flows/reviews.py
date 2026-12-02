"""`reviews`: collect company reviews across maps and third-party review sites with include/exclude filtering.

Supports both positive selection (`sources=["yandex-maps", "2gis"]`) and subtraction (`exclude=["dreamjob"]`,
or `-name` tokens inside `sources`), reusing the existing map workflows (`yandex_maps`, `twogis`, `google_maps`)
and review-site parser (`parse_review_site_document`).
"""

# ruff: noqa: RUF001 — Russian search queries for review sites.
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

from wmill import task, workflow

from ..profile_maps import parse_review_site_document
from ..profile_site import normalize_url
from .google_maps import google_maps
from .profile import REVIEW_SITE_NOISE_PATH_RE, _matches_brand, discover_external_urls
from .twogis import twogis
from .web_fetch import web_fetch
from .web_search import serp_impl
from .yandex_maps import yandex_maps

__all__ = ["ALL_REVIEW_SOURCES", "REVIEW_SITE_DOMAINS", "discover_review_site_urls", "resolve_review_sources", "reviews"]

MAP_SOURCES = ("yandex-maps", "2gis", "google-maps")
REVIEW_SITE_DOMAINS: dict[str, str] = {
    "zoon": "zoon.ru",
    "flamp": "flamp.ru",
    "yell": "yell.ru",
    "otzovik": "otzovik.com",
    "irecommend": "irecommend.ru",
    "dreamjob": "dreamjob.ru",
    "pravda-sotrudnikov": "pravda-sotrudnikov.ru",
    "prodoctorov": "prodoctorov.ru",
    "spravker": "spravker.ru",
    "cataloxy": "cataloxy.ru",
    "orgpage": "orgpage.ru",
    "gmstar": "gmstar.ru",
    "tulp": "tulp.ru",
    "retwork": "retwork.com",
}
ALL_REVIEW_SOURCES: tuple[str, ...] = (*MAP_SOURCES, *REVIEW_SITE_DOMAINS.keys())

SOURCE_ALIASES: dict[str, str] = {
    "yandex": "yandex-maps",
    "ym": "yandex-maps",
    "ymaps": "yandex-maps",
    "якарт": "yandex-maps",
    "яндекс": "yandex-maps",
    "twogis": "2gis",
    "2гис": "2gis",
    "дубльгис": "2gis",
    "google": "google-maps",
    "gmaps": "google-maps",
    "гугл": "google-maps",
    "pravda": "pravda-sotrudnikov",
    "zoon.ru": "zoon",
    "flamp.ru": "flamp",
    "yell.ru": "yell",
    "otzovik.com": "otzovik",
    "irecommend.ru": "irecommend",
    "dreamjob.ru": "dreamjob",
    "pravda-sotrudnikov.ru": "pravda-sotrudnikov",
    "prodoctorov.ru": "prodoctorov",
    "spravker.ru": "spravker",
    "cataloxy.ru": "cataloxy",
    "orgpage.ru": "orgpage",
    "gmstar.ru": "gmstar",
    "tulp.ru": "tulp",
    "retwork.com": "retwork",
}


def _canonical_source(token: str) -> str:
    norm = token.strip().lower().removeprefix("www.")
    return SOURCE_ALIASES.get(norm, norm)


def resolve_review_sources(
    sources: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve active and excluded review sources; supports `--sources`, `--exclude`, and `-name` negation."""
    includes: list[str] = []
    excludes: list[str] = []

    for raw in sources or []:
        tok = raw.strip()
        if not tok:
            continue
        if tok.startswith("-"):
            excludes.append(_canonical_source(tok[1:]))
        else:
            includes.append(_canonical_source(tok))

    for raw in exclude or []:
        tok = raw.strip().lstrip("-")
        if tok:
            excludes.append(_canonical_source(tok))

    unknown = [s for s in (*includes, *excludes) if s not in ALL_REVIEW_SOURCES]
    if unknown:
        raise ValueError(f"unknown review source(s): {', '.join(unknown)}; known: {', '.join(ALL_REVIEW_SOURCES)}")

    base = list(dict.fromkeys(includes)) if includes else list(ALL_REVIEW_SOURCES)
    excluded_set = set(excludes)
    active = [s for s in base if s not in excluded_set]
    if not active:
        raise ValueError("no review sources left after applying --sources / --exclude")
    excluded_final = [s for s in ALL_REVIEW_SOURCES if s not in active]
    return active, excluded_final


def _remaining(budget_usd: float | None, spent: float) -> float | None:
    if budget_usd is None:
        return None
    return max(0.0, round(budget_usd - spent, 6))


@task
async def discover_review_site_urls(
    *,
    label: str,
    domain: str | None = None,
    city: str | None = None,
    site_sources: list[str],
    proxy: str | None = None,
) -> dict:
    """Find company pages on the requested third-party review sites via `serp`."""
    if not site_sources or not label:
        return {"urls": {}, "cost_rub": 0.0, "tried": []}

    city_part = f" {city.strip()}" if city and city.strip() else ""
    target_domains = {s: REVIEW_SITE_DOMAINS[s] for s in site_sources if s in REVIEW_SITE_DOMAINS}
    found: dict[str, str] = {}
    tried: list[dict] = []
    cost_rub = 0.0

    # If the user picked <= 3 specific review sites, run targeted `site:` queries; otherwise run a broad sweep first.
    if len(target_domains) <= 3:
        for src, dom in target_domains.items():
            query = f'site:{dom} "{label}"{city_part}'
            res = await serp_impl(query, top=10, engine="yandex", proxy=proxy)
            cost_rub += float(res.get("cost") or 0.0)
            matched_url: str | None = None
            if res.get("ok"):
                for row in res.get("results") or []:
                    u = str(row.get("url") or "")
                    if not u or REVIEW_SITE_NOISE_PATH_RE.search(u):
                        continue
                    if _matches_brand(label, domain, row.get("title"), u):
                        matched_url = u
                        break
            if matched_url:
                found[src] = matched_url
                tried.append({"source": src, "query": query, "ok": True, "url": matched_url})
            else:
                tried.append({"source": src, "query": query, "ok": False, "reason": "not_found"})
    else:
        queries = (
            (f'"{label}"{city_part} отзывы', "yandex", 30),
            (f'"{label}"{city_part} отзывы', "google", 20),
        )
        for query, engine, top in queries:
            res = await serp_impl(query, top=top, engine=engine, proxy=proxy)
            cost_rub += float(res.get("cost") or 0.0)
            if not res.get("ok"):
                tried.append({"source": "sweep", "query": query, "ok": False, "reason": res.get("reason")})
                continue
            for row in res.get("results") or []:
                u = str(row.get("url") or "")
                row_dom = str(row.get("domain") or "").lower().removeprefix("www.")
                if not u or REVIEW_SITE_NOISE_PATH_RE.search(u):
                    continue
                for src, dom in target_domains.items():
                    if src in found:
                        continue
                    if (row_dom == dom or row_dom.endswith(f".{dom}")) and _matches_brand(
                        label, domain, row.get("title"), u
                    ):
                        found[src] = u
                        break
            tried.append({"source": "sweep", "query": query, "ok": True, "found": len(found)})

    return {"urls": found, "cost_rub": round(cost_rub, 4), "tried": tried}


@workflow
async def reviews(
    *,
    name: str | None = None,
    url: str | None = None,
    city: str | None = None,
    sources: list[str] | None = None,
    exclude: list[str] | None = None,
    yandex_maps_url: str | None = None,
    twogis_url: str | None = None,
    google_maps_url: str | None = None,
    max_branches: int = 3,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect reviews from selected maps and review sites with include (`sources`) and exclude (`exclude`) filters."""
    if not any((name, url, yandex_maps_url, twogis_url, google_maps_url)):
        raise ValueError("reviews requires at least one of: name, url, yandex_maps_url, twogis_url, or google_maps_url")

    active_sources, excluded_sources = resolve_review_sources(sources, exclude)
    active_maps = [s for s in active_sources if s in MAP_SOURCES]
    active_sites = [s for s in active_sources if s in REVIEW_SITE_DOMAINS]

    domain = urlsplit(normalize_url(url)).netloc.removeprefix("www.") if url else None
    label = (name or (domain.split(".")[0] if domain else "") or "").strip()

    spent_usd = 0.0
    spent_rub = 0.0
    discovery_tried: list[dict] = []

    explicit_maps: dict[str, list[str]] = {
        "yandex-maps": [yandex_maps_url] if yandex_maps_url else [],
        "2gis": [twogis_url] if twogis_url else [],
        "google-maps": [google_maps_url] if google_maps_url else [],
    }
    missing_maps = [m for m in active_maps if not explicit_maps[m]]

    # 1. Discover missing map URLs and review-site URLs in parallel
    async def _discover_maps() -> dict:
        if not missing_maps or not label:
            return {"urls": {}, "tried": [], "cost_rub": 0.0}
        return await discover_external_urls(
            domain=domain,
            company_name=label,
            city=city,
            missing=missing_maps,
            max_branches=max_branches,
            proxy=proxy,
        )

    async def _discover_sites() -> dict:
        if not active_sites or not label:
            return {"urls": {}, "tried": [], "cost_rub": 0.0}
        return await discover_review_site_urls(
            label=label,
            domain=domain,
            city=city,
            site_sources=active_sites,
            proxy=proxy,
        )

    maps_disc, sites_disc = await asyncio.gather(_discover_maps(), _discover_sites())
    spent_rub += float(maps_disc.get("cost_rub") or 0.0) + float(sites_disc.get("cost_rub") or 0.0)
    discovery_tried.extend(maps_disc.get("tried") or [])
    discovery_tried.extend(sites_disc.get("tried") or [])
    for key, urls_list in (maps_disc.get("urls") or {}).items():
        explicit_maps[key] = list(urls_list)
    site_urls: dict[str, str] = dict(sites_disc.get("urls") or {})

    # 2. Fetch enabled map cards and review-site pages in parallel
    async def _run_map(key: str, fn) -> tuple[str, list[dict]]:
        targets = explicit_maps[key][: max(1, max_branches)]
        if key not in active_maps or not targets:
            return (key, [])
        res = await asyncio.gather(
            *(fn(t, budget_usd=_remaining(budget_usd, spent_usd), proxy=proxy, steps=steps) for t in targets)
        )
        return (key, list(res))

    async def _run_review_sites() -> list[dict]:
        if not site_urls:
            return []
        items = list(site_urls.items())
        fetched = await web_fetch(
            [u for _, u in items],
            budget_usd=_remaining(budget_usd, spent_usd),
            proxy=proxy,
            steps=steps or ["spider"],
        )
        out: list[dict] = []
        docs = fetched.get("documents") or []
        per_cost = float(fetched.get("budget_spent_usd") or 0.0) / max(1, len(items))
        for (src, target_url), doc in zip(items, docs, strict=False):
            if not doc.get("ok"):
                continue
            parsed = parse_review_site_document(REVIEW_SITE_DOMAINS[src], target_url, doc)
            out.append(
                {
                    "source": src,
                    "name": doc.get("title") or REVIEW_SITE_DOMAINS[src],
                    "url": parsed["url"],
                    "rating": parsed["rating"],
                    "reviews_count": parsed["reviews_count"],
                    "reviews": parsed["reviews"],
                    "cost_usd": per_cost,
                }
            )
        return out

    ym_res, dg_res, gm_res, site_entries = await asyncio.gather(
        _run_map("yandex-maps", yandex_maps),
        _run_map("2gis", twogis),
        _run_map("google-maps", google_maps),
        _run_review_sites(),
    )

    platforms: list[dict] = []
    flat_reviews: list[dict] = []
    seen_review_keys: set[str] = set()
    by_source: dict[str, int] = {}

    def _append_reviews(source: str, place: str | None, place_url: str | None, items: list[dict]) -> None:
        for rev in items:
            text = re.sub(r"\s+", " ", str(rev.get("text") or "")).strip()
            if not text:
                continue
            key = f"{source}:{text[:80].lower()}"
            if key in seen_review_keys:
                continue
            seen_review_keys.add(key)
            flat_reviews.append(
                {
                    "source": source,
                    "place": place,
                    "url": place_url,
                    "author": rev.get("author"),
                    "rating": rev.get("rating"),
                    "date": rev.get("date"),
                    "text": text,
                }
            )
            by_source[source] = by_source.get(source, 0) + 1

    for src, res_list in (ym_res, dg_res, gm_res):
        for res in res_list:
            spent_usd += float(res.get("budget_spent_usd") or 0.0)
            if not (res.get("ok") and res.get("card")):
                continue
            card = res["card"]
            card_reviews = list(card.get("reviews") or [])
            platforms.append(
                {
                    "source": src,
                    "name": card.get("name"),
                    "url": card.get("url"),
                    "rating": card.get("rating"),
                    "reviews_count": card.get("reviews_count"),
                    "address": card.get("address"),
                    "reviews": card_reviews,
                }
            )
            _append_reviews(src, card.get("name"), card.get("url"), card_reviews)

    for entry in site_entries:
        spent_usd += float(entry.pop("cost_usd", 0.0))
        platforms.append(entry)
        _append_reviews(entry["source"], entry.get("name"), entry.get("url"), entry.get("reviews") or [])

    return {
        "ok": bool(platforms),
        "cached": False,
        "query": {"name": name, "url": url, "city": city},
        "sources_used": active_sources,
        "sources_excluded": excluded_sources,
        "summary": {
            "total_reviews": len(flat_reviews),
            "platforms_found": len(platforms),
            "by_source": by_source,
        },
        "platforms": platforms,
        "reviews": flat_reviews,
        "discovery": discovery_tried,
        "cost": {"usd": round(spent_usd, 6), "rub": round(spent_rub, 4)},
    }
