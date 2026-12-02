"""`profile`: collect a structured public company profile from open sources.

Two-phase Windmill Workflow-as-Code pipeline:
1. Deterministic collection (`@task` steps):
   - Website: homepage + main menu + key footer pages (about, contacts, price, requisites, policy, reviews, cases) +
     up to `max_services` core service pages (excluding blogs, news, pagination, and programmatic geo-SEO tails).
   - Anchors: INN/OGRN/KPP, legal name, phones, emails, socials, messengers, JSON-LD, price table rows.
   - Discovery (via `serp`, enabled by default): locates missing Checko (by INN first, then name/domain), Yandex Maps,
     2GIS, and Google Maps cards.
   - External sources: delegates to `checko`, `yandex_maps`, `twogis`, and `google_maps` workflows (all through
     `web-fetch`).
   - Optional `onpage` technical snapshot (`with_onpage=True`).
2. LLM synthesis (`@task` via `llm json`, enabled by default unless `synthesize=False`):
   - Normalizes all collected facts into a strict JSON schema for a website builder / agent, extracting structured
     service items (USP, stages, price, timeline, guarantees, FAQ), price list, review pros/cons, conflicts, and gaps.
   - Falls back gracefully to the deterministic Phase 1 profile if `llm` is unavailable or returns an error.
"""

# ruff: noqa: RUF001 — Russian prompts and gap messages for company profiles.
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from wmill import task, workflow

from ..profile_site import (
    extract_anchors,
    extract_site_links,
    normalize_url,
    select_service_links,
)
from .checko import checko
from .google_maps import google_maps
from .twogis import twogis
from .web_fetch import web_fetch
from .web_search import serp_impl
from .yandex_maps import yandex_maps

__all__ = [
    "ALL_SOURCES",
    "PROFILE_SCHEMA",
    "collect",
    "discover_external_urls",
    "fetch_onpage_data",
    "fetch_site_pages",
    "profile",
    "synthesize_profile",
]

ALL_SOURCES = ("site", "checko", "yandex-maps", "2gis", "google-maps")
CORE_SECTION_ORDER = (
    "price",
    "services",
    "about",
    "contacts",
    "requisites",
    "policy",
    "reviews",
    "cases",
    "delivery",
    "licenses",
)
DISCOVERY_PATTERNS: dict[str, re.Pattern[str]] = {
    "checko": re.compile(r"^https?://(?:www\.)?checko\.ru/company/", re.IGNORECASE),
    "yandex-maps": re.compile(r"^https?://(?:www\.)?yandex\.[a-z]+/maps/org/", re.IGNORECASE),
    "2gis": re.compile(r"^https?://(?:www\.)?2gis\.[a-z]+/.+/(?:firm|geo)/", re.IGNORECASE),
    "google-maps": re.compile(r"^https?://(?:www\.)?(?:google\.[a-z]+/maps|maps\.google\.[a-z]+|maps\.app\.goo\.gl)", re.IGNORECASE),
}

LLM_TIMEOUT = 180.0
ONPAGE_TIMEOUT = 120.0
MAX_PAGE_TEXT_FOR_LLM = 3500
MAX_TOTAL_LLM_CHARS = 65_000

PROFILE_SCHEMA: dict = {
    "type": "object",
    "required": ["company", "legal", "offerings", "contacts", "reputation", "conflicts", "gaps"],
    "properties": {
        "company": {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "null"]},
                "short_description": {"type": ["string", "null"]},
                "industry": {"type": ["string", "null"]},
                "founded_year": {"type": ["integer", "null"]},
                "geography": {"type": "array", "items": {"type": "string"}},
                "target_audience": {"type": "array", "items": {"type": "string"}},
                "usps": {"type": "array", "items": {"type": "string"}},
                "facts_and_numbers": {"type": "array", "items": {"type": "string"}},
                "cases_summary": {"type": "array", "items": {"type": "string"}},
            },
        },
        "legal": {
            "type": "object",
            "properties": {
                "full_name": {"type": ["string", "null"]},
                "short_name": {"type": ["string", "null"]},
                "inn": {"type": ["string", "null"]},
                "ogrn": {"type": ["string", "null"]},
                "kpp": {"type": ["string", "null"]},
                "status": {"type": ["string", "null"]},
                "registration_date": {"type": ["string", "null"]},
                "director": {"type": ["string", "null"]},
                "legal_address": {"type": ["string", "null"]},
                "okved_main": {"type": ["string", "null"]},
                "okved_extra": {"type": "array", "items": {"type": "string"}},
                "authorized_capital": {"type": ["string", "null"]},
                "employees": {"type": ["integer", "null"]},
                "financials": {"type": "array", "items": {"type": "object"}},
                "licenses": {"type": "array", "items": {"type": "string"}},
                "source_url": {"type": ["string", "null"]},
            },
        },
        "offerings": {
            "type": "object",
            "properties": {
                "categories": {"type": "array", "items": {"type": "string"}},
                "services": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "url": {"type": ["string", "null"]},
                            "summary": {"type": ["string", "null"]},
                            "price": {"type": ["string", "null"]},
                            "usps": {"type": "array", "items": {"type": "string"}},
                            "stages": {"type": "array", "items": {"type": "string"}},
                            "timeline": {"type": ["string", "null"]},
                            "guarantees": {"type": "array", "items": {"type": "string"}},
                            "faq": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "price_list": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "category": {"type": ["string", "null"]},
                            "item": {"type": "string"},
                            "price": {"type": "string"},
                            "unit": {"type": ["string", "null"]},
                            "source_url": {"type": ["string", "null"]},
                        },
                    },
                },
            },
        },
        "contacts": {
            "type": "object",
            "properties": {
                "phones": {"type": "array", "items": {"type": "string"}},
                "emails": {"type": "array", "items": {"type": "string"}},
                "addresses": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "address": {"type": "string"},
                            "working_hours": {"type": ["string", "null"]},
                            "source_url": {"type": ["string", "null"]},
                        },
                    },
                },
                "messengers": {"type": "object"},
                "socials": {"type": "object"},
            },
        },
        "reputation": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "object",
                    "properties": {
                        "pros": {"type": "array", "items": {"type": "string"}},
                        "cons": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
        },
        "conflicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "object"}},
                },
            },
        },
        "gaps": {"type": "array", "items": {"type": "string"}},
    },
}

SYNTHESIS_SYSTEM_PROMPT = (
    "Ты аналитик данных о компаниях. На входе — собранные с сайта, Checko и карт (Яндекс Карты, 2ГИС, Google Maps) "
    "сырые факты. Собери максимально полный, строго фактологический профиль компании в JSON по переданной схеме. "
    "Правила: 1) Ничего не выдумывай — используй только факты из входа; если данных нет, ставь null или []. "
    "2) Для каждой ключевой услуги извлеки: название, url, краткое описание, цену/«от», УТП, этапы работы, сроки, "
    "гарантии, частые вопросы. 3) Вытащи все найденные позиции прайс-листа. 4) Суммируй плюсы и минусы из отзывов "
    "с карт. 5) Все расхождения между источниками (например, разные телефоны, адреса или названия) вынеси в conflicts, "
    "а отсутствующие важные блоки — в gaps."
)


def _remaining(budget_usd: float | None, spent: float) -> float | None:
    if budget_usd is None:
        return None
    return max(0.0, round(budget_usd - spent, 6))


def _compact_page(doc: dict, role: str) -> dict:
    return {
        "url": doc.get("final_url") or doc.get("url"),
        "role": role,
        "title": doc.get("title"),
        "h1": doc.get("h1"),
        "description": doc.get("description"),
        "text": (doc.get("text") or doc.get("markdown") or "")[:MAX_PAGE_TEXT_FOR_LLM],
    }


def _source_entry(kind: str, url: str, doc_or_res: dict) -> dict:
    return {
        "kind": kind,
        "url": doc_or_res.get("final_url") or doc_or_res.get("url") or url,
        "ok": bool(doc_or_res.get("ok")),
        "provider": doc_or_res.get("provider") or doc_or_res.get("source"),
        "reason": doc_or_res.get("reason"),
        "cost_usd": float(doc_or_res.get("budget_spent_usd") or doc_or_res.get("cost_usd") or 0.0),
    }


@task
async def fetch_site_pages(
    url: str,
    *,
    max_services: int = 20,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch homepage, key menu/footer/price pages, and up to `max_services` core service pages via `web-fetch`."""
    homepage = normalize_url(url)
    spent = 0.0
    sources_log: list[dict] = []

    home_res = await web_fetch([homepage], budget_usd=_remaining(budget_usd, spent), proxy=proxy, steps=steps)
    spent += float(home_res.get("budget_spent_usd") or 0.0)
    home_doc = (home_res.get("documents") or [{}])[0]
    sources_log.append(_source_entry("site:home", homepage, home_doc))
    if not home_doc.get("ok"):
        return {
            "ok": False,
            "url": homepage,
            "reason": home_doc.get("reason") or "homepage_fetch_failed",
            "menu_links": [],
            "pages": [],
            "anchors": extract_anchors([]),
            "sources": sources_log,
            "budget_spent_usd": round(spent, 6),
        }

    home_html = str(home_doc.get("html") or "")
    links_info = extract_site_links(home_doc.get("final_url") or homepage, home_html)
    key_links: dict[str, str] = links_info["key_links"]
    menu_links: list[dict] = links_info["menu_links"]

    # Build ordered list of core pages: price & services hub first, then key sections, then remaining menu links
    core_targets: list[tuple[str, str]] = []
    seen_urls: set[str] = {normalize_url(home_doc.get("final_url") or homepage), homepage}

    def _queue(role: str, target: str) -> None:
        norm = normalize_url(target)
        if norm and norm not in seen_urls:
            seen_urls.add(norm)
            core_targets.append((role, norm))

    for price_url in links_info["price_links"]:
        _queue("price", price_url)
    for section in CORE_SECTION_ORDER:
        if section in key_links:
            _queue(section, key_links[section])
    for item in menu_links:
        _queue(item.get("section") or "menu", item["url"])

    raw_docs: list[dict] = [home_doc]
    pages: list[dict] = [_compact_page(home_doc, "home")]

    if core_targets and (budget_usd is None or spent < budget_usd):
        core_urls = [u for _, u in core_targets]
        core_res = await web_fetch(core_urls, budget_usd=_remaining(budget_usd, spent), proxy=proxy, steps=steps)
        spent += float(core_res.get("budget_spent_usd") or 0.0)
        for (role, target_url), doc in zip(core_targets, core_res.get("documents") or [], strict=False):
            sources_log.append(_source_entry(f"site:{role}", target_url, doc))
            if doc.get("ok"):
                raw_docs.append(doc)
                pages.append(_compact_page(doc, role))

    # Extract up to `max_services` core service URLs from fetched services hub pages (or homepage)
    service_urls: list[str] = []
    if max_services > 0 and (budget_usd is None or spent < budget_usd):
        hub_docs = [
            doc
            for doc, page in zip(raw_docs, pages, strict=False)
            if page["role"] == "services" and doc.get("html")
        ]
        if not hub_docs and home_html:
            hub_docs = [home_doc]
        for hub in hub_docs:
            found = select_service_links(
                hub.get("final_url") or homepage,
                str(hub.get("html") or ""),
                existing_urls=seen_urls,
                max_services=max_services - len(service_urls),
            )
            for candidate in found:
                if candidate not in seen_urls:
                    seen_urls.add(candidate)
                    service_urls.append(candidate)
            if len(service_urls) >= max_services:
                break

        if service_urls:
            svc_res = await web_fetch(service_urls, budget_usd=_remaining(budget_usd, spent), proxy=proxy, steps=steps)
            spent += float(svc_res.get("budget_spent_usd") or 0.0)
            for target_url, doc in zip(service_urls, svc_res.get("documents") or [], strict=False):
                sources_log.append(_source_entry("site:service", target_url, doc))
                if doc.get("ok"):
                    raw_docs.append(doc)
                    pages.append(_compact_page(doc, "service"))

    anchors = extract_anchors(raw_docs)
    return {
        "ok": True,
        "url": home_doc.get("final_url") or homepage,
        "reason": None,
        "menu_links": menu_links,
        "pages": pages,
        "anchors": anchors,
        "sources": sources_log,
        "budget_spent_usd": round(spent, 6),
    }


@task
async def discover_external_urls(
    *,
    domain: str | None = None,
    company_name: str | None = None,
    legal_name: str | None = None,
    inn: str | None = None,
    city: str | None = None,
    missing: list[str],
    proxy: str | None = None,
) -> dict:
    """Use `serp` to find missing Checko, Yandex Maps, 2GIS, and Google Maps card URLs."""
    discovered: dict[str, str] = {}
    tried: list[dict] = []
    cost_rub = 0.0
    label = (company_name or legal_name or domain or "").strip()
    city_part = f" {city.strip()}" if city and city.strip() else ""

    queries: list[tuple[str, str, str]] = []
    for platform in missing:
        if platform == "checko":
            digits = re.sub(r"\D", "", inn or "")
            is_org_legal = bool(legal_name and re.match(r"^(?:ООО|ОАО|ЗАО|ПАО|АО)\b", legal_name))
            # A 12-digit INN alongside an LLC/JSC legal name is usually a director's personal INN; search by legal name first
            if digits and not (len(digits) == 12 and is_org_legal):
                queries.append(("checko", f"site:checko.ru/company {digits}", "yandex"))
            elif legal_name or label:
                queries.append(("checko", f"site:checko.ru/company {legal_name or label}{city_part}", "yandex"))
        elif platform == "yandex-maps" and label:
            queries.append(("yandex-maps", f"site:yandex.ru/maps/org {label}{city_part}", "yandex"))
        elif platform == "2gis" and label:
            queries.append(("2gis", f"site:2gis.ru {label}{city_part}", "yandex"))
        elif platform == "google-maps" and label:
            queries.append(("google-maps", f"site:google.com/maps {label}{city_part}", "google"))

    for platform, query, engine in queries:
        res = await serp_impl(query, top=5, engine=engine, proxy=proxy)
        cost_rub += float(res.get("cost") or 0.0)
        if not res.get("ok"):
            tried.append({"platform": platform, "query": query, "ok": False, "reason": res.get("reason")})
            continue
        pattern = DISCOVERY_PATTERNS[platform]
        matched = next(
            (str(row["url"]) for row in res.get("results") or [] if pattern.match(str(row.get("url") or ""))),
            None,
        )
        if matched:
            discovered[platform] = matched
            tried.append({"platform": platform, "query": query, "ok": True, "url": matched})
        else:
            tried.append({"platform": platform, "query": query, "ok": False, "reason": "not_found"})

    return {"urls": discovered, "tried": tried, "cost_rub": round(cost_rub, 4)}


@task
async def fetch_onpage_data(url: str) -> dict:
    """Optionally collect public technical snapshot through `onpage` CLI."""
    argv = ["onpage", "run", url, "--json"]
    try:
        done = await asyncio.to_thread(
            subprocess.run,
            argv,
            capture_output=True,
            text=True,
            timeout=ONPAGE_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return {"ok": False, "reason": "not_installed", "data": None}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout", "data": None}
    try:
        envelope = json.loads(done.stdout)
    except ValueError:
        return {"ok": False, "reason": f"not_json:{done.returncode}", "data": None}
    if done.returncode != 0 or not envelope.get("ok", True):
        reason = (envelope.get("error") or {}).get("code") if isinstance(envelope.get("error"), dict) else f"exit:{done.returncode}"
        return {"ok": False, "reason": str(reason), "data": None}
    return {"ok": True, "reason": None, "data": envelope}


@task
async def synthesize_profile(raw_bundle: dict, *, model: str | None = None) -> dict:
    """Synthesize the raw collected bundle into a strict JSON profile using `llm json` (rb-llmkit / 9router)."""
    serialized = json.dumps(raw_bundle, ensure_ascii=False)
    if len(serialized) > MAX_TOTAL_LLM_CHARS:
        serialized = serialized[:MAX_TOTAL_LLM_CHARS]

    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fh:
        json.dump(PROFILE_SCHEMA, fh, ensure_ascii=False)
        schema_path = Path(fh.name)

    argv = [
        "llm",
        "json",
        "--schema",
        str(schema_path),
        "--system",
        SYNTHESIS_SYSTEM_PROMPT,
        "--tag",
        "wf=profile",
        "--json",
    ]
    if model:
        argv.extend(["-m", model])

    try:
        done = await asyncio.to_thread(
            subprocess.run,
            argv,
            input=serialized,
            capture_output=True,
            text=True,
            timeout=LLM_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return {"ok": False, "reason": "llm_not_installed", "data": None, "cost_usd": 0.0}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "llm_timeout", "data": None, "cost_usd": 0.0}
    finally:
        schema_path.unlink(missing_ok=True)

    try:
        envelope = json.loads(done.stdout)
    except ValueError:
        return {"ok": False, "reason": f"llm_not_json:{done.returncode}", "data": None, "cost_usd": 0.0}

    cost = float(envelope.get("cost_total") or 0.0)
    if done.returncode != 0 or not envelope.get("ok", True):
        err = envelope.get("error")
        reason = err.get("code") if isinstance(err, dict) else f"llm_exit:{done.returncode}"
        return {"ok": False, "reason": str(reason), "data": None, "cost_usd": cost}

    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else envelope
    if not isinstance(data, dict) or "company" not in data:
        return {"ok": False, "reason": "llm_invalid_shape", "data": None, "cost_usd": cost}
    return {"ok": True, "reason": None, "data": data, "cost_usd": cost}


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _build_deterministic_profile(
    *,
    site_data: dict | None,
    checko_data: dict | None,
    maps_data: dict[str, dict | None],
    onpage_data: dict | None,
    hint_name: str | None,
    hint_city: str | None,
    hint_inn: str | None,
) -> tuple[dict, list[dict], list[str]]:
    """Build the Phase 1 deterministic profile, conflicts, and gaps from collected sources."""
    anchors = (site_data or {}).get("anchors") or {}
    legal_src = (checko_data or {}).get("legal") if (checko_data or {}).get("ok") else None

    phones = list(anchors.get("phones") or [])
    addresses: list[dict] = []
    phone_sources: dict[str, list[str]] = {}
    for phone in phones:
        phone_sources.setdefault(phone, []).append(str((site_data or {}).get("url") or "site"))

    platforms: dict[str, dict | None] = {"yandex_maps": None, "2gis": None, "google_maps": None}
    for key, platform_key in (("yandex-maps", "yandex_maps"), ("2gis", "2gis"), ("google-maps", "google_maps")):
        res = maps_data.get(key)
        if res and res.get("ok") and res.get("card"):
            card = res["card"]
            platforms[platform_key] = {
                "url": card.get("url"),
                "name": card.get("name"),
                "rating": card.get("rating"),
                "reviews_count": card.get("reviews_count"),
                "address": card.get("address"),
                "working_hours": card.get("working_hours"),
                "categories": card.get("categories") or [],
                "reviews": card.get("reviews") or [],
            }
            for phone in card.get("phones") or []:
                phones.append(phone)
                phone_sources.setdefault(phone, []).append(str(card.get("url") or key))
            if card.get("address"):
                addresses.append(
                    {
                        "address": card["address"],
                        "working_hours": card.get("working_hours"),
                        "source_url": card.get("url"),
                    }
                )

    legal = {
        "full_name": (legal_src or {}).get("full_name") or anchors.get("legal_name"),
        "short_name": (legal_src or {}).get("short_name") or anchors.get("legal_name"),
        "inn": (legal_src or {}).get("inn") or anchors.get("inn") or hint_inn,
        "ogrn": (legal_src or {}).get("ogrn") or anchors.get("ogrn"),
        "kpp": (legal_src or {}).get("kpp") or anchors.get("kpp"),
        "status": (legal_src or {}).get("status"),
        "registration_date": (legal_src or {}).get("registration_date"),
        "director": (legal_src or {}).get("director"),
        "legal_address": (legal_src or {}).get("legal_address"),
        "okved_main": (legal_src or {}).get("okved_main"),
        "okved_extra": (legal_src or {}).get("okved_extra") or [],
        "authorized_capital": (legal_src or {}).get("authorized_capital"),
        "employees": (legal_src or {}).get("employees"),
        "financials": (legal_src or {}).get("financials") or [],
        "licenses": (legal_src or {}).get("licenses") or [],
        "source_url": (legal_src or {}).get("source_url"),
    }

    services: list[dict] = []
    for page in (site_data or {}).get("pages") or []:
        if page.get("role") == "service":
            services.append(
                {
                    "name": page.get("h1") or page.get("title") or page.get("url"),
                    "url": page.get("url"),
                    "summary": page.get("description"),
                    "price": None,
                    "usps": [],
                    "stages": [],
                    "timeline": None,
                    "guarantees": [],
                    "faq": [],
                }
            )

    company_name = (
        hint_name
        or anchors.get("company_name")
        or (legal_src or {}).get("short_name")
        or next((p["name"] for p in platforms.values() if p and p.get("name")), None)
    )

    conflicts: list[dict] = []
    if anchors.get("inn") and legal_src and legal_src.get("inn") and anchors["inn"] != legal_src["inn"]:
        conflicts.append(
            {
                "field": "legal.inn",
                "values": [
                    {"value": anchors["inn"], "source": (site_data or {}).get("url") or "site"},
                    {"value": legal_src["inn"], "source": legal_src.get("source_url") or "checko"},
                ],
            }
        )

    gaps: list[str] = []
    if not legal["inn"]:
        gaps.append("ИНН компании не найден")
    if not (checko_data and checko_data.get("ok")):
        gaps.append("Данные с Checko не получены")
    for label, key in (("Яндекс Карты", "yandex_maps"), ("2ГИС", "2gis"), ("Google Maps", "google_maps")):
        if not platforms[key]:
            gaps.append(f"Карточка {label} не найдена или недоступна")

    base_profile = {
        "company": {
            "name": company_name,
            "short_description": next(
                (p.get("description") for p in ((site_data or {}).get("pages") or []) if p.get("role") == "home"),
                None,
            ),
            "industry": legal.get("okved_main"),
            "founded_year": None,
            "geography": [hint_city] if hint_city else [],
            "target_audience": [],
            "usps": [],
            "facts_and_numbers": [],
            "cases_summary": [],
        },
        "legal": legal,
        "offerings": {
            "categories": [m["text"] for m in ((site_data or {}).get("menu_links") or []) if m.get("text")],
            "services": services,
            "price_list": list(anchors.get("price_rows") or []),
        },
        "contacts": {
            "phones": _dedupe(phones),
            "emails": list(anchors.get("emails") or []),
            "addresses": addresses,
            "messengers": dict(anchors.get("messengers") or {}),
            "socials": dict(anchors.get("socials") or {}),
        },
        "reputation": {
            "platforms": platforms,
            "summary": {"pros": [], "cons": []},
        },
        "site": {
            "url": (site_data or {}).get("url"),
            "menu_links": (site_data or {}).get("menu_links") or [],
            "fetched_pages": [p["url"] for p in ((site_data or {}).get("pages") or [])],
            "onpage": (onpage_data or {}).get("data") if (onpage_data or {}).get("ok") else None,
        },
    }
    return base_profile, conflicts, gaps


@workflow
async def profile(
    url: str | None = None,
    *,
    checko_url: str | None = None,
    yandex_maps_url: str | None = None,
    twogis_url: str | None = None,
    google_maps_url: str | None = None,
    name: str | None = None,
    city: str | None = None,
    inn: str | None = None,
    sources: list[str] | None = None,
    max_services: int = 20,
    discover: bool = True,
    synthesize: bool = True,
    model: str | None = None,
    with_onpage: bool = False,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect a public company profile from website, Checko, Yandex Maps, 2GIS, and Google Maps."""
    if not any((url, checko_url, yandex_maps_url, twogis_url, google_maps_url, name, inn)):
        raise ValueError("profile requires at least one of: url, checko_url, maps urls, name, or inn")

    enabled = [s for s in (sources or list(ALL_SOURCES)) if s in ALL_SOURCES]
    if not enabled:
        raise ValueError(f"no source of {sources!r} exists; known: {list(ALL_SOURCES)}")

    spent_usd = 0.0
    spent_rub = 0.0
    sources_log: list[dict] = []

    # 1. Website collection
    site_data: dict | None = None
    if url and "site" in enabled:
        site_data = await fetch_site_pages(
            url,
            max_services=max_services,
            budget_usd=_remaining(budget_usd, spent_usd),
            proxy=proxy,
            steps=steps,
        )
        spent_usd += float(site_data.get("budget_spent_usd") or 0.0)
        sources_log.extend(site_data.get("sources") or [])

    anchors = (site_data or {}).get("anchors") or {}
    effective_inn = inn or anchors.get("inn")
    effective_name = name or anchors.get("company_name")
    effective_legal = anchors.get("legal_name")
    domain = urlsplit(normalize_url(url)).netloc.removeprefix("www.") if url else None

    # 2. Discover missing external URLs via serp
    explicit_urls = {
        "checko": checko_url,
        "yandex-maps": yandex_maps_url,
        "2gis": twogis_url,
        "google-maps": google_maps_url,
    }
    missing = [key for key in ("checko", "yandex-maps", "2gis", "google-maps") if key in enabled and not explicit_urls[key]]
    discovery_tried: list[dict] = []
    if discover and missing and any((domain, effective_name, effective_legal, effective_inn)):
        found = await discover_external_urls(
            domain=domain,
            company_name=effective_name,
            legal_name=effective_legal,
            inn=effective_inn,
            city=city,
            missing=missing,
            proxy=proxy,
        )
        spent_rub += float(found.get("cost_rub") or 0.0)
        discovery_tried = list(found.get("tried") or [])
        for key, discovered_url in (found.get("urls") or {}).items():
            explicit_urls[key] = discovered_url

    # 3. Fetch external sources in parallel
    checko_data: dict | None = None
    maps_data: dict[str, dict | None] = {"yandex-maps": None, "2gis": None, "google-maps": None}

    async def _run_checko() -> tuple[str, dict | None]:
        if "checko" not in enabled or (not explicit_urls["checko"] and not effective_inn):
            return ("checko", None)
        res = await checko(
            explicit_urls["checko"],
            inn=effective_inn if not explicit_urls["checko"] else None,
            budget_usd=_remaining(budget_usd, spent_usd),
            proxy=proxy,
            steps=steps,
        )
        return ("checko", res)

    async def _run_map(key: str, fn) -> tuple[str, dict | None]:
        target = explicit_urls[key]
        if key not in enabled or not target:
            return (key, None)
        res = await fn(target, budget_usd=_remaining(budget_usd, spent_usd), proxy=proxy, steps=steps)
        return (key, res)

    ext_results = await asyncio.gather(
        _run_checko(),
        _run_map("yandex-maps", yandex_maps),
        _run_map("2gis", twogis),
        _run_map("google-maps", google_maps),
    )
    for key, res in ext_results:
        if res is None:
            continue
        spent_usd += float(res.get("budget_spent_usd") or 0.0)
        spent_rub += float(res.get("cost_rub") or 0.0)
        sources_log.append(_source_entry(key, str(explicit_urls[key] or effective_inn or ""), res))
        if key == "checko":
            checko_data = res
        else:
            maps_data[key] = res

    # 4. Optional onpage technical snapshot
    onpage_data: dict | None = None
    if with_onpage and url:
        onpage_data = await fetch_onpage_data(normalize_url(url))

    # 5. Deterministic Phase 1 profile
    base_profile, conflicts, gaps = _build_deterministic_profile(
        site_data=site_data,
        checko_data=checko_data,
        maps_data=maps_data,
        onpage_data=onpage_data,
        hint_name=name,
        hint_city=city,
        hint_inn=inn,
    )

    # 6. Optional Phase 2 LLM synthesis
    synthesized = False
    if synthesize:
        raw_bundle = {
            "hints": {"url": url, "name": name, "city": city, "inn": inn},
            "site_pages": (site_data or {}).get("pages") or [],
            "site_anchors": anchors,
            "checko": (checko_data or {}).get("legal") if (checko_data or {}).get("ok") else None,
            "maps": {
                k: (v.get("card") if v and v.get("ok") else None)
                for k, v in maps_data.items()
            },
        }
        llm_res = await synthesize_profile(raw_bundle, model=model)
        spent_usd += float(llm_res.get("cost_usd") or 0.0)
        if llm_res.get("ok") and isinstance(llm_res.get("data"), dict):
            synthesized = True
            merged = llm_res["data"]
            for section in ("company", "legal", "offerings", "contacts"):
                if isinstance(merged.get(section), dict):
                    base_profile[section] = merged[section]
            if isinstance(merged.get("reputation"), dict) and isinstance(merged["reputation"].get("summary"), dict):
                base_profile["reputation"]["summary"] = merged["reputation"]["summary"]
            if isinstance(merged.get("conflicts"), list):
                conflicts = merged["conflicts"]
            if isinstance(merged.get("gaps"), list):
                gaps = merged["gaps"]
        else:
            gaps.append(f"LLM-синтез пропущен ({llm_res.get('reason')}); возвращены детерминированные данные")

    any_ok = bool(
        (site_data and site_data.get("ok"))
        or (checko_data and checko_data.get("ok"))
        or any(v and v.get("ok") for v in maps_data.values())
    )
    return {
        "ok": any_ok,
        "cached": False,
        "synthesized": synthesized,
        "profile": base_profile,
        "conflicts": conflicts,
        "gaps": gaps,
        "discovery": discovery_tried,
        "sources": sources_log,
        "cost": {"usd": round(spent_usd, 6), "rub": round(spent_rub, 4)},
    }


async def collect(request: dict) -> dict:
    """Entry point for `tasks.py` (`wf profile --submit` → `wf task <id>`)."""
    return await profile(**request)
