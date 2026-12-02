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

import platformdirs
from wmill import task, workflow

from .. import cache as cache_store
from .. import tasks as tasks_module
from ..profile_maps import parse_review_site_document
from ..profile_site import (
    MESSENGER_PATTERNS,
    SOCIAL_PATTERNS,
    extract_anchors,
    extract_documents_and_interactive,
    extract_language_versions,
    extract_link_snapshot,
    extract_media,
    extract_page_content_images,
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
    "LINK_TRIAGE_SCHEMA",
    "PROFILE_SCHEMA",
    "collect",
    "discover_external_urls",
    "fetch_mentions",
    "fetch_onpage_data",
    "fetch_site_pages",
    "profile",
    "synthesize_profile",
    "triage_site_links",
]

ALL_SOURCES = ("site", "checko", "yandex-maps", "2gis", "google-maps", "mentions")
MENTION_DOMAINS = (
    "hh.ru",
    "otzovik.com",
    "irecommend.ru",
    "flamp.ru",
    "zoon.ru",
    "yell.ru",
    "prodoctorov.ru",
    "dreamjob.ru",
    "pravda-sotrudnikov.ru",
    "spravker.ru",
    "cataloxy.ru",
    "orgpage.ru",
    "gmstar.ru",
    "tulp.ru",
    "retwork.com",
    "2gis.ru",
)
REVIEW_SITE_SKIP_DOMAINS = frozenset({"hh.ru", "2gis.ru"})
REVIEW_SITE_NOISE_PATH_RE = re.compile(r"/(?:vakansii|vacancy|vacancies|search|salary|zarplaty)/", re.IGNORECASE)
CORE_SECTION_ORDER = (
    "price",
    "services",
    "about",
    "history",
    "team",
    "faq",
    "contacts",
    "requisites",
    "policy",
    "reviews",
    "cases",
    "clients",
    "delivery",
    "licenses",
)
DISCOVERY_PATTERNS: dict[str, re.Pattern[str]] = {
    "checko": re.compile(r"^https?://(?:www\.)?checko\.ru/company/", re.IGNORECASE),
    "yandex-maps": re.compile(r"^https?://(?:www\.)?yandex\.[a-z]+/maps/org/", re.IGNORECASE),
    "2gis": re.compile(r"^https?://(?:www\.)?2gis\.[a-z]+/[^/]+/firm/\d+", re.IGNORECASE),
    "google-maps": re.compile(
        r"^https?://(?:www\.)?(?:google\.[a-z]+/maps/(?:place|search)|maps\.google\.[a-z]+|maps\.app\.goo\.gl)",
        re.IGNORECASE,
    ),
}


def _branch_dedup_key(platform: str, url: str) -> str:
    """Unique branch identifier so Yandex Maps orgs under different slugs (`.../109388099714/`) deduplicate."""
    if platform == "yandex-maps":
        m = re.search(r"/maps/org/[^/]+/(\d+)", url, re.IGNORECASE)
        if m:
            return f"ym:{m.group(1)}"
    if platform == "2gis":
        m = re.search(r"/firm/(\d+)", url, re.IGNORECASE)
        if m:
            return f"2gis:{m.group(1)}"
    return url
def _canonical_map_url(platform: str, url: str) -> str:
    """Strip sub-tab suffixes (`/gallery/`, `/reviews/`, `/tab/prices`) so branch cards deduplicate cleanly."""
    if platform == "yandex-maps":
        m = re.match(r"^(https?://(?:www\.)?yandex\.[a-z]+/maps/org/[^/]+/\d+/?)", url, re.IGNORECASE)
        return (m.group(1).rstrip("/") + "/") if m else url
    if platform == "2gis":
        m = re.match(r"^(https?://(?:www\.)?2gis\.[a-z]+/[^/]+/firm/\d+)", url, re.IGNORECASE)
        return m.group(1) if m else url
    return url

LLM_TIMEOUT = 150.0
ONPAGE_TIMEOUT = 120.0
MAX_PAGE_TEXT_FOR_LLM = 3000
MAX_CORP_PAGE_TEXT_FOR_LLM = 8000
MAX_TOTAL_LLM_CHARS = 80_000
CORPORATE_ROLES = frozenset({"about", "history", "team", "faq", "reviews", "cases", "price", "licenses", "clients", "contacts", "requisites"})

LINK_TRIAGE_SCHEMA: dict = {
    "type": "object",
    "required": ["corporate", "core_services"],
    "properties": {
        "corporate": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["role", "url"],
                "properties": {
                    "role": {
                        "type": "string",
                        "enum": [
                            "about",
                            "team",
                            "faq",
                            "licenses",
                            "cases",
                            "reviews",
                            "clients",
                            "price",
                            "contacts",
                            "requisites",
                            "policy",
                            "delivery",
                            "services",
                        ],
                    },
                    "url": {"type": "string"},
                },
            },
        },
        "core_services": {"type": "array", "items": {"type": "string"}},
    },
}

LINK_TRIAGE_SYSTEM_PROMPT = (
    "На входе — список внутренних ссылок с главной страницы сайта компании (url, text, zone). "
    "Отбери только важные страницы о компании и её ключевых услугах, независимо от того, как названы слаги. "
    "1) В `corporate` включи все корпоративные страницы: о компании/история (about), команда/руководство (team), "
    "вопросы и ответы/ЧАВО (faq), сертификаты/лицензии/награды (licenses), кейсы/проекты (cases), отзывы (reviews), "
    "клиенты/партнёры (clients), прайс/цены/калькулятор (price), контакты/офисы (contacts), реквизиты (requisites), "
    "политика/документы (policy), доставка/оплата/гарантии (delivery), общий раздел услуг (services). "
    "2) В `core_services` включи основные направления/услуги компании (не более указанного лимита). "
    "3) ЖЁСТКО ИГНОРИРУЙ блог, новости, статьи, теги, пагинацию и массовые программматик-SEO страницы (например, "
    "сотни однотипных страниц под конкретные товары или города). Возвращай только точные URL из входного списка."
)

PROFILE_SCHEMA: dict = {
    "type": "object",
    "required": ["company", "legal", "offerings", "contacts", "reputation", "conflicts", "gaps"],
    "properties": {
        "company": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "short_description": {"type": "string"},
                "history": {"type": "string"},
                "industry": {"type": "string"},
                "founded_year": {"type": "integer"},
                "geography": {"type": "array", "items": {"type": "string"}},
                "target_audience": {"type": "array", "items": {"type": "string"}},
                "usps": {"type": "array", "items": {"type": "string"}},
                "facts_and_numbers": {"type": "array", "items": {"type": "string"}},
                "team": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                        },
                    },
                },
                "clients_and_partners": {"type": "array", "items": {"type": "string"}},
                "certificates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "image_url": {"type": "string"},
                        },
                    },
                },
                "cases": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "url": {"type": "string"},
                        },
                    },
                },
                "faq": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "answer": {"type": "string"},
                        },
                    },
                },
                "site_reviews": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "author": {"type": "string"},
                            "text": {"type": "string"},
                        },
                    },
                },
            },
        },
        "legal": {
            "type": "object",
            "properties": {
                "full_name": {"type": "string"},
                "short_name": {"type": "string"},
                "inn": {"type": "string"},
                "ogrn": {"type": "string"},
                "kpp": {"type": "string"},
                "status": {"type": "string"},
                "registration_date": {"type": "string"},
                "director": {"type": "string"},
                "legal_address": {"type": "string"},
                "okved_main": {"type": "string"},
                "okved_extra": {"type": "array", "items": {"type": "string"}},
                "authorized_capital": {"type": "string"},
                "employees": {"type": "integer"},
                "financials": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "year": {"type": "integer"},
                            "revenue": {"type": "string"},
                            "profit": {"type": "string"},
                        },
                    },
                },
                "licenses": {"type": "array", "items": {"type": "string"}},
                "source_url": {"type": "string"},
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
                            "url": {"type": "string"},
                            "summary": {"type": "string"},
                            "price": {"type": "string"},
                            "usps": {"type": "array", "items": {"type": "string"}},
                            "stages": {"type": "array", "items": {"type": "string"}},
                            "timeline": {"type": "string"},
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
                            "category": {"type": "string"},
                            "item": {"type": "string"},
                            "price": {"type": "string"},
                            "unit": {"type": "string"},
                            "source_url": {"type": "string"},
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
                            "working_hours": {"type": "string"},
                            "source_url": {"type": "string"},
                        },
                    },
                },
                "messengers": {
                    "type": "object",
                    "properties": {
                        "telegram": {"type": "string"},
                        "whatsapp": {"type": "string"},
                        "viber": {"type": "string"},
                        "max": {"type": "string"},
                    },
                },
                "socials": {
                    "type": "object",
                    "properties": {
                        "vk": {"type": "string"},
                        "youtube": {"type": "string"},
                        "dzen": {"type": "string"},
                        "rutube": {"type": "string"},
                        "ok": {"type": "string"},
                        "instagram": {"type": "string"},
                        "tenchat": {"type": "string"},
                        "vc": {"type": "string"},
                    },
                },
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
                    "values": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "value": {"type": "string"},
                                "source": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        "gaps": {"type": "array", "items": {"type": "string"}},
    },
}

SYNTHESIS_SYSTEM_PROMPT = (
    "Ты аналитик данных о компаниях. На входе — собранные с сайта, Checko и карт (Яндекс Карты, 2ГИС, Google Maps) "
    "сырые факты, а также ссылки на картинки/медиа. Собери максимально полный, строго фактологический профиль компании "
    "в JSON по переданной схеме. Правила: 1) Ничего не выдумывай — используй только факты из входа; если данных нет, "
    "ставь null или []. 2) Максимально полно заполни корпоративные блоки: история (history), команда (team), "
    "сертификаты/лицензии (certificates с image_url если есть), кейсы (cases с url/images), FAQ компании (faq), "
    "отзывы с сайта (site_reviews), клиенты/партнёры (clients_and_partners). 3) Для каждой ключевой услуги извлеки: "
    "название, url, краткое описание, цену/«от», УТП, этапы работы, сроки, гарантии, частые вопросы. 4) Вытащи все "
    "найденные позиции прайс-листа. 5) Суммируй плюсы и минусы из отзывов с карт. 6) Все расхождения между источниками "
    "(например, разные телефоны, адреса или ИНН) вынеси в conflicts, а отсутствующие важные блоки — в gaps."
)


def _override_routing_model(model: str, routing: str | None) -> tuple[str | None, str | None]:
    """When `--model` is given and `routing.json` already defines `chain`, inject `[model]` into routing JSON."""
    raw_src: str | None = routing
    if not raw_src:
        import os

        env_path = os.environ.get("LLMKIT_ROUTING_FILE")
        candidate = Path(env_path).expanduser() if env_path else (platformdirs.user_config_path("llmkit") / "routing.json")
        if candidate.is_file():
            raw_src = str(candidate)
    if not raw_src:
        return routing, model
    try:
        data = json.loads(raw_src) if raw_src.lstrip().startswith("{") else json.loads(Path(raw_src).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return routing, model
    if isinstance(data, dict):
        data["chain"] = [model]
        return json.dumps(data, ensure_ascii=False), None
    return routing, model


def _extract_json_from_text(text: str) -> dict | None:
    """Parse a JSON object from raw model text, stripping optional ```json ... ``` fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _run_llm_json(
    payload_text: str,
    schema: dict,
    system_prompt: str,
    *,
    tag: str,
    model: str | None = None,
    routing: str | None = None,
) -> dict:
    """Call `llm json --schema` and fall back to `llm ask --json` when a gateway combo drops `response_format`."""
    if model:
        routing, model = _override_routing_model(model, routing)

    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fh:
        json.dump(schema, fh, ensure_ascii=False)
        schema_path = Path(fh.name)

    base_flags = ["--max-tokens", "16384", "--timeout", "120", "--tag", tag, "--json"]
    if routing:
        base_flags.extend(["--routing", routing])
    if model:
        base_flags.extend(["-m", model])

    argv = ["llm", "json", "--schema", str(schema_path), "--system", system_prompt, "--no-retry", *base_flags]
    try:
        done = subprocess.run(  # noqa: S603 — fixed `llm json` CLI invocation without shell
            argv,
            input=payload_text,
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

    cost = 0.0
    try:
        envelope = json.loads(done.stdout)
        cost += float(envelope.get("cost_total") or 0.0)
        if done.returncode == 0 and envelope.get("ok", True):
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else envelope
            if isinstance(data, dict):
                return {"ok": True, "reason": None, "data": data, "cost_usd": cost}
    except ValueError:
        envelope = {}

    # Fallback: `llm ask --json` with the JSON Schema embedded in the system prompt (works on every 9router combo)
    ask_system = (
        f"{system_prompt}\n\nВерни ТОЛЬКО валидный JSON-объект без пояснений и без markdown-обёртки, "
        f"строго соответствующий JSON Schema:\n{json.dumps(schema, ensure_ascii=False)}"
    )
    ask_argv = ["llm", "ask", "--system", ask_system, *base_flags]
    try:
        ask_done = subprocess.run(  # noqa: S603 — fixed `llm ask` CLI invocation without shell
            ask_argv,
            input=payload_text,
            capture_output=True,
            text=True,
            timeout=LLM_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return {"ok": False, "reason": "llm_not_installed", "data": None, "cost_usd": cost}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "llm_timeout", "data": None, "cost_usd": cost}

    try:
        ask_env = json.loads(ask_done.stdout)
    except ValueError:
        return {"ok": False, "reason": f"llm_not_json:{ask_done.returncode}", "data": None, "cost_usd": cost}
    cost += float(ask_env.get("cost_total") or 0.0)
    if ask_done.returncode != 0 or not ask_env.get("ok", True):
        err = ask_env.get("error")
        reason = err.get("code") if isinstance(err, dict) else f"llm_exit:{ask_done.returncode}"
        return {"ok": False, "reason": str(reason), "data": None, "cost_usd": cost}
    parsed = _extract_json_from_text(str(ask_env.get("text") or ""))
    if not parsed:
        return {"ok": False, "reason": "llm_invalid_shape", "data": None, "cost_usd": cost}
    return {"ok": True, "reason": None, "data": parsed, "cost_usd": cost}


@task
async def triage_site_links(
    links: list[dict],
    *,
    max_services: int = 20,
    model: str | None = None,
    routing: str | None = None,
) -> dict:
    """One-shot LLM classification of homepage links into corporate pages vs core services vs skip."""
    if not links:
        return {"ok": False, "reason": "empty_links", "data": None, "cost_usd": 0.0}
    prompt_payload = json.dumps({"max_services": max_services, "links": links}, ensure_ascii=False)
    res = await asyncio.to_thread(
        _run_llm_json,
        prompt_payload,
        LINK_TRIAGE_SCHEMA,
        LINK_TRIAGE_SYSTEM_PROMPT,
        tag="wf=profile-triage",
        model=model,
        routing=routing,
    )
    if not res.get("ok") or not isinstance(res.get("data"), dict):
        return res
    allowed = {item["url"] for item in links if item.get("url")}
    corporate = [
        {"role": str(entry["role"]), "url": str(entry["url"])}
        for entry in (res["data"].get("corporate") or [])
        if isinstance(entry, dict) and entry.get("url") in allowed and entry.get("role")
    ]
    core_services = [
        str(u) for u in (res["data"].get("core_services") or []) if isinstance(u, str) and u in allowed
    ][:max_services]
    return {
        "ok": True,
        "reason": None,
        "data": {"corporate": corporate, "core_services": core_services},
        "cost_usd": res["cost_usd"],
    }


def _remaining(budget_usd: float | None, spent: float) -> float | None:
    if budget_usd is None:
        return None
    return max(0.0, round(budget_usd - spent, 6))


def _compact_page(doc: dict, role: str) -> dict:
    page_url = str(doc.get("final_url") or doc.get("url") or "")
    # Prefer `markdown` (main content without header/menu boilerplate) and strip decorative image tags
    raw_content = str(doc.get("markdown") or doc.get("text") or "")
    content = re.sub(r"!\[[^\]]*\]\([^)\s]+\)\s*", "", raw_content).strip()
    cap = MAX_CORP_PAGE_TEXT_FOR_LLM if role in CORPORATE_ROLES else MAX_PAGE_TEXT_FOR_LLM
    return {
        "url": page_url,
        "role": role,
        "title": doc.get("title"),
        "h1": doc.get("h1"),
        "description": doc.get("description"),
        "text": content[:cap],
        "images": extract_page_content_images(
            page_url, str(doc.get("html") or ""), markdown=str(doc.get("markdown") or "")
        ),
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
    use_llm_triage: bool = True,
    model: str | None = None,
    routing: str | None = None,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch homepage, corporate pages (via one-shot LLM triage or heuristics), price pages, and core services."""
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
            "language_versions": [],
            "pages": [],
            "anchors": extract_anchors([]),
            "media": extract_media([]),
            "documents": [],
            "interactive": {"has_calculator": False, "calculator_urls": [], "has_quiz": False, "forms_count": 0},
            "sources": sources_log,
            "budget_spent_usd": round(spent, 6),
        }

    home_final = home_doc.get("final_url") or homepage
    home_html = str(home_doc.get("html") or "")
    home_md = str(home_doc.get("markdown") or "")
    links_info = extract_site_links(home_final, home_html, markdown=home_md)
    language_versions = extract_language_versions(home_final, home_html)
    key_links: dict[str, str] = links_info["key_links"]
    menu_links: list[dict] = links_info["menu_links"]
    link_snapshot = extract_link_snapshot(home_final, home_html, markdown=home_md)

    triaged_corporate: list[dict] = []
    triaged_services: list[str] = []
    if use_llm_triage and link_snapshot:
        triage_res = await triage_site_links(link_snapshot, max_services=max_services, model=model, routing=routing)
        spent += float(triage_res.get("cost_usd") or 0.0)
        if triage_res.get("ok") and isinstance(triage_res.get("data"), dict):
            triaged_corporate = list(triage_res["data"].get("corporate") or [])
            triaged_services = list(triage_res["data"].get("core_services") or [])

    core_targets: list[tuple[str, str]] = []
    seen_urls: set[str] = {normalize_url(home_final), homepage}

    def _queue(role: str, target: str) -> None:
        norm = normalize_url(target)
        if norm and norm not in seen_urls:
            seen_urls.add(norm)
            core_targets.append((role, norm))

    # Queue LLM-triaged corporate pages first, then deterministic safety net
    for item in triaged_corporate:
        _queue(item["role"], item["url"])
    for price_url in links_info["price_links"]:
        _queue("price", price_url)
    for section in CORE_SECTION_ORDER:
        if section in key_links:
            _queue(section, key_links[section])
    for item in menu_links:
        _queue(item.get("section") or "menu", item["url"])

    raw_docs: list[dict] = [{**home_doc, "role": "home"}]
    pages: list[dict] = [_compact_page(home_doc, "home")]

    if core_targets and (budget_usd is None or spent < budget_usd):
        core_urls = [u for _, u in core_targets]
        core_res = await web_fetch(core_urls, budget_usd=_remaining(budget_usd, spent), proxy=proxy, steps=steps)
        spent += float(core_res.get("budget_spent_usd") or 0.0)
        for (role, target_url), doc in zip(core_targets, core_res.get("documents") or [], strict=False):
            sources_log.append(_source_entry(f"site:{role}", target_url, doc))
            if doc.get("ok"):
                raw_docs.append({**doc, "role": role})
                pages.append(_compact_page(doc, role))

    # Extract up to `max_services` core service URLs (preferring LLM-triaged list, else deterministic selection)
    service_urls: list[str] = []
    if max_services > 0 and (budget_usd is None or spent < budget_usd):
        for candidate in triaged_services:
            norm = normalize_url(candidate)
            if norm and norm not in seen_urls:
                seen_urls.add(norm)
                service_urls.append(norm)
            if len(service_urls) >= max_services:
                break

        if not service_urls:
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
                    markdown=str(hub.get("markdown") or ""),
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
                    raw_docs.append({**doc, "role": "service"})
                    pages.append(_compact_page(doc, "service"))

    anchors = extract_anchors(raw_docs)
    media = extract_media(raw_docs)
    extras = extract_documents_and_interactive(raw_docs)
    media["videos"] = extras["videos"]
    return {
        "ok": True,
        "url": home_final,
        "reason": None,
        "menu_links": menu_links,
        "language_versions": language_versions,
        "pages": pages,
        "anchors": anchors,
        "media": media,
        "documents": extras["documents"],
        "interactive": extras["interactive"],
        "sources": sources_log,
        "budget_spent_usd": round(spent, 6),
    }


def _matches_brand(label: str, domain: str | None, title: str | None, url: str) -> bool:
    """Filter out unrelated competitor cards from the tail of SERP results."""
    haystack = f"{title or ''} {url}".lower().replace("ё", "е")
    tokens = [
        tok
        for tok in re.findall(r"[а-яa-z0-9]{4,}", label.lower().replace("ё", "е"))
        if tok not in {"ооо", "компания", "группа", "логистика", "логистикс", "торговый", "центр", "сервис"}
    ]
    if domain:
        stem = domain.split(".")[0].lower()
        if len(stem) >= 4:
            tokens.append(stem)
    if not tokens:
        return True
    # Match prefix (first 4+ chars) to handle Russian declensions / transliteration overlaps
    return any(tok[:5] in haystack for tok in tokens)


@task
async def discover_external_urls(
    *,
    domain: str | None = None,
    company_name: str | None = None,
    legal_name: str | None = None,
    inn: str | None = None,
    city: str | None = None,
    missing: list[str],
    max_branches: int = 3,
    proxy: str | None = None,
) -> dict:
    """Use `serp` to find missing Checko and up to `max_branches` Yandex Maps, 2GIS, and Google Maps card URLs."""
    discovered: dict[str, list[str]] = {}
    all_branch_links: list[dict] = []
    tried: list[dict] = []
    cost_rub = 0.0
    label = (company_name or legal_name or domain or "").strip()
    city_part = f" {city.strip()}" if city and city.strip() else ""

    queries: list[tuple[str, list[tuple[str, str]]]] = []
    for platform in missing:
        if platform == "checko":
            digits = re.sub(r"\D", "", inn or "")
            is_org_legal = bool(legal_name and re.match(r"^(?:ООО|ОАО|ЗАО|ПАО|АО)\b", legal_name))
            if digits and not (len(digits) == 12 and is_org_legal):
                queries.append(("checko", [(f"site:checko.ru/company {digits}", "yandex")]))
            elif legal_name or label:
                queries.append(("checko", [(f"site:checko.ru/company {legal_name or label}{city_part}", "yandex")]))
        elif platform == "yandex-maps" and label:
            queries.append(("yandex-maps", [(f"site:yandex.ru/maps/org {label}{city_part}", "yandex")]))
        elif platform == "2gis" and label:
            queries.append(("2gis", [(f"site:2gis.ru {label}{city_part}", "yandex")]))
        elif platform == "google-maps" and label:
            queries.append(
                (
                    "google-maps",
                    [
                        (f"site:google.com/maps/place {label}{city_part}", "google"),
                        (f'"{label}"{city_part} google maps', "google"),
                    ],
                )
            )

    for platform, attempts in queries:
        pattern = DISCOVERY_PATTERNS[platform]
        limit = 1 if platform == "checko" else max(1, max_branches)
        found_urls: list[str] = []
        seen_keys: set[str] = set()
        for query, engine in attempts:
            res = await serp_impl(query, top=10, engine=engine, proxy=proxy)
            cost_rub += float(res.get("cost") or 0.0)
            if not res.get("ok"):
                tried.append({"platform": platform, "query": query, "ok": False, "reason": res.get("reason")})
                continue
            for row in res.get("results") or []:
                raw_url = str(row.get("url") or "")
                if not pattern.match(raw_url):
                    continue
                canon = _canonical_map_url(platform, raw_url)
                dedup_key = _branch_dedup_key(platform, canon)
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    if platform != "checko":
                        if not _matches_brand(label, domain, row.get("title"), canon):
                            continue
                        all_branch_links.append(
                            {"platform": platform, "url": canon, "title": row.get("title")}
                        )
                    if len(found_urls) < limit:
                        found_urls.append(canon)
            if found_urls:
                tried.append({"platform": platform, "query": query, "ok": True, "urls": found_urls})
                break
            tried.append({"platform": platform, "query": query, "ok": False, "reason": "not_found"})
        if found_urls:
            discovered[platform] = found_urls

    return {"urls": discovered, "branch_links": all_branch_links, "tried": tried, "cost_rub": round(cost_rub, 4)}


@task
async def fetch_mentions(
    *,
    company_name: str | None = None,
    legal_name: str | None = None,
    domain: str | None = None,
    city: str | None = None,
    proxy: str | None = None,
) -> dict:
    """Sweep Yandex top-30 & Google top-20 SERP for socials/messengers, review sites (Zoon, Flamp, etc.), and hh.ru."""
    label = (company_name or legal_name or domain or "").strip()
    if not label:
        return {"ok": False, "mentions": [], "socials": {}, "messengers": {}, "cost_rub": 0.0, "reason": "no_label"}
    city_part = f" {city.strip()}" if city and city.strip() else ""
    mentions: list[dict] = []
    socials: dict[str, str] = {}
    messengers: dict[str, str] = {}
    seen: set[str] = set()
    cost_rub = 0.0

    sweep_queries = (
        ("brand_ya", f'"{label}"{city_part}', "yandex", 30),
        ("brand_go", f'"{label}"{city_part}', "google", 20),
        ("reviews", f'"{label}"{city_part} отзывы', "yandex", 10),
        ("hh", f'site:hh.ru/employer "{label}"', "yandex", 10),
    )
    for kind, query, engine, top in sweep_queries:
        res = await serp_impl(query, top=top, engine=engine, proxy=proxy)
        cost_rub += float(res.get("cost") or 0.0)
        if not res.get("ok"):
            continue
        for row in res.get("results") or []:
            u = str(row.get("url") or "")
            dom = str(row.get("domain") or "").lower().removeprefix("www.")
            if not u:
                continue
            for sk, pattern in SOCIAL_PATTERNS:
                if sk not in socials and (found := pattern.search(u)):
                    socials[sk] = found.group(0).rstrip(".,;)\"'")
            for mk, pattern in MESSENGER_PATTERNS:
                if mk not in messengers and (found := pattern.search(u)):
                    messengers[mk] = found.group(0).rstrip(".,;)\"'")
            if u in seen:
                continue
            if kind == "hh" and "hh.ru" not in dom:
                continue
            if not any(dom.endswith(md) for md in MENTION_DOMAINS):
                continue
            if REVIEW_SITE_NOISE_PATH_RE.search(u):
                continue
            seen.add(u)
            mentions.append(
                {
                    "source": "hh.ru" if "hh.ru" in dom else dom,
                    "domain": dom,
                    "url": u,
                    "title": row.get("title"),
                    "snippet": row.get("snippet"),
                    "rating": None,
                    "reviews_count": None,
                    "reviews": [],
                }
            )
            if len(mentions) >= 20:
                break

    # Fetch up to 5 third-party review-site pages (free via `spider`) to extract real review texts
    fetch_targets: list[tuple[int, str, str]] = []
    seen_review_domains: set[str] = set()
    for idx, item in enumerate(mentions):
        dom = str(item.get("domain") or "")
        if any(dom.endswith(skip) for skip in REVIEW_SITE_SKIP_DOMAINS):
            continue
        if dom in seen_review_domains:
            continue
        seen_review_domains.add(dom)
        fetch_targets.append((idx, dom, str(item["url"])))
        if len(fetch_targets) >= 5:
            break

    if fetch_targets:
        fetched = await web_fetch([u for _, _, u in fetch_targets], proxy=proxy, steps=["spider"])
        for (idx, dom, target_url), doc in zip(fetch_targets, fetched.get("documents") or [], strict=False):
            if not doc.get("ok"):
                continue
            parsed = parse_review_site_document(dom, target_url, doc)
            if parsed.get("rating") is not None:
                mentions[idx]["rating"] = parsed["rating"]
            if parsed.get("reviews_count") is not None:
                mentions[idx]["reviews_count"] = parsed["reviews_count"]
            if parsed.get("reviews"):
                mentions[idx]["reviews"] = parsed["reviews"]

    return {
        "ok": bool(mentions or socials or messengers),
        "mentions": mentions,
        "socials": socials,
        "messengers": messengers,
        "cost_rub": round(cost_rub, 4),
    }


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


def _strip_raw_excerpt(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: v for k, v in obj.items() if k != "raw_excerpt"}
    if isinstance(obj, list):
        return [_strip_raw_excerpt(x) for x in obj]
    return obj


def _pack_bundle_for_llm(raw_bundle: dict, *, max_chars: int = MAX_TOTAL_LLM_CHARS) -> str:
    """Budget LLM context by priority so Checko, maps, anchors, and corporate pages are never truncated by services."""
    maps_clean = {
        k: _strip_raw_excerpt(v) for k, v in (raw_bundle.get("maps") or {}).items()
    }
    core = {
        "hints": raw_bundle.get("hints"),
        "checko": _strip_raw_excerpt(raw_bundle.get("checko")),
        "maps": maps_clean,
        "mentions": raw_bundle.get("mentions"),
        "site_anchors": raw_bundle.get("site_anchors"),
        "site_media": raw_bundle.get("site_media"),
        "documents": raw_bundle.get("documents"),
    }
    core_json = json.dumps(core, ensure_ascii=False)
    remaining = max(4000, max_chars - len(core_json) - 512)

    pages = list(raw_bundle.get("site_pages") or [])
    corporate_pages = [p for p in pages if p.get("role") in CORPORATE_ROLES or p.get("role") == "home"]
    service_pages = [p for p in pages if p.get("role") not in CORPORATE_ROLES and p.get("role") != "home"]

    packed_pages: list[dict] = []
    # Give true corporate pages (home, about, history, price, team, faq, cases, reviews, licenses) priority
    corp_budget = int(remaining * 0.55) if service_pages else remaining
    per_corp = max(1200, corp_budget // max(1, len(corporate_pages)))
    used = 0
    for p in corporate_pages:
        item = {**p, "text": str(p.get("text") or "")[:per_corp]}
        packed_pages.append(item)
        used += len(json.dumps(item, ensure_ascii=False))

    svc_budget = max(1000, remaining - used)
    per_svc = max(80, (svc_budget // max(1, len(service_pages))) - 120)
    for p in service_pages:
        packed_pages.append({**p, "text": str(p.get("text") or "")[:per_svc]})

    return json.dumps({**core, "site_pages": packed_pages}, ensure_ascii=False)[:max_chars]


COMPANY_PART_SCHEMA: dict = {
    "type": "object",
    "required": ["company", "legal", "contacts", "conflicts", "gaps"],
    "properties": {
        "company": PROFILE_SCHEMA["properties"]["company"],
        "legal": PROFILE_SCHEMA["properties"]["legal"],
        "contacts": PROFILE_SCHEMA["properties"]["contacts"],
        "conflicts": PROFILE_SCHEMA["properties"]["conflicts"],
        "gaps": PROFILE_SCHEMA["properties"]["gaps"],
    },
}
OFFERINGS_PART_SCHEMA: dict = {
    "type": "object",
    "required": ["offerings"],
    "properties": {"offerings": PROFILE_SCHEMA["properties"]["offerings"]},
}
REPUTATION_PART_SCHEMA: dict = {
    "type": "object",
    "required": ["reputation", "site_reviews"],
    "properties": {
        "reputation": PROFILE_SCHEMA["properties"]["reputation"],
        "site_reviews": PROFILE_SCHEMA["properties"]["company"]["properties"]["site_reviews"],
    },
}

COMPANY_PART_PROMPT = (
    "Ты аналитик данных о компаниях. На входе — Checko, контакты и корпоративные страницы сайта (о компании, история, "
    "команда, кейсы, FAQ, сертификаты). Собери строго фактологические блоки company, legal, contacts, conflicts и gaps "
    "в JSON по схеме. Ничего не выдумывай. Максимально полно сохрани хронологию истории (history), УТП, цифры, команду, "
    "кейсы, FAQ, лицензии/сертификаты. Расхождения между источниками вынеси в conflicts, пробелы — в gaps."
)
OFFERINGS_PART_PROMPT = (
    "Ты аналитик услуг и тарифов. На входе — страницы ключевых услуг и прайс-лист компании. "
    "Для КАЖДОЙ переданной услуги извлеки: name, url (точный URL из входа), summary, price, usps[], stages[], "
    "timeline, guarantees[], faq[]. Также сведи все найденные тарифы и цены в price_list[]. Ничего не выдумывай."
)
REPUTATION_PART_PROMPT = (
    "Ты аналитик репутации. На входе — отзывы с Яндекс Карт, 2ГИС, Google Maps, страницы отзывов сайта и упоминания "
    "(Zoon, Yell, hh.ru, DreamJob и др.). Собери выжимку pros[] и cons[] в reputation.summary и ключевые отзывы с сайта "
    "в site_reviews[]. Ничего не выдумывай."
)


@task
async def synthesize_profile(raw_bundle: dict, *, model: str | None = None, routing: str | None = None) -> dict:
    """Synthesize the profile via 3 parallel focused LLM calls (company/legal, offerings/prices, reputation/reviews)."""
    pages = list(raw_bundle.get("site_pages") or [])
    corp_pages = [p for p in pages if p.get("role") in CORPORATE_ROLES or p.get("role") == "home"]
    svc_pages = [p for p in pages if p.get("role") in {"service", "menu", "delivery"}]
    price_pages = [p for p in pages if p.get("role") == "price"]
    review_pages = [p for p in pages if p.get("role") == "reviews"]

    maps_clean = {k: _strip_raw_excerpt(v) for k, v in (raw_bundle.get("maps") or {}).items()}
    company_payload = json.dumps(
        {
            "hints": raw_bundle.get("hints"),
            "checko": _strip_raw_excerpt(raw_bundle.get("checko")),
            "site_anchors": raw_bundle.get("site_anchors"),
            "site_media": raw_bundle.get("site_media"),
            "documents": raw_bundle.get("documents"),
            "maps_addresses": [
                {
                    "platform": k,
                    "name": c.get("name"),
                    "address": c.get("address"),
                    "working_hours": c.get("working_hours"),
                    "phones": c.get("phones"),
                    "url": c.get("url"),
                }
                for k, cards in maps_clean.items()
                for c in (cards if isinstance(cards, list) else [])
                if isinstance(c, dict)
            ],
            "corporate_pages": [
                {**p, "text": str(p.get("text") or "")[:4500]} for p in corp_pages if p.get("role") != "reviews"
            ],
        },
        ensure_ascii=False,
    )[:45_000]

    reputation_payload = json.dumps(
        {
            "maps": maps_clean,
            "mentions": raw_bundle.get("mentions") or [],
            "site_review_pages": [{**p, "text": str(p.get("text") or "")[:5000]} for p in review_pages],
        },
        ensure_ascii=False,
    )[:30_000]

    # Split service pages into batches of at most 10 so every service gets rich USP/stages extraction without truncation
    svc_batches: list[list[dict]] = [svc_pages[i : i + 10] for i in range(0, len(svc_pages), 10)] or [[]]
    price_rows = (raw_bundle.get("site_anchors") or {}).get("price_rows") or []

    async def _call(payload: str, schema: dict, prompt: str, tag: str) -> dict:
        return await asyncio.to_thread(
            _run_llm_json, payload, schema, prompt, tag=tag, model=model, routing=routing
        )

    jobs = [
        _call(company_payload, COMPANY_PART_SCHEMA, COMPANY_PART_PROMPT, "wf=profile-company"),
        _call(reputation_payload, REPUTATION_PART_SCHEMA, REPUTATION_PART_PROMPT, "wf=profile-reputation"),
    ]
    for idx, batch in enumerate(svc_batches):
        off_payload = json.dumps(
            {
                "price_rows": price_rows if idx == 0 else [],
                "price_pages": [{**p, "text": str(p.get("text") or "")[:4500]} for p in price_pages] if idx == 0 else [],
                "service_pages": [{**p, "text": str(p.get("text") or "")[:2200]} for p in batch],
            },
            ensure_ascii=False,
        )[:38_000]
        jobs.append(_call(off_payload, OFFERINGS_PART_SCHEMA, OFFERINGS_PART_PROMPT, f"wf=profile-offerings-{idx + 1}"))

    results = await asyncio.gather(*jobs)
    comp_res, rep_res, *off_results = results
    total_cost = sum(float(r.get("cost_usd") or 0.0) for r in results)

    merged: dict = {}
    reasons: list[str] = []

    if comp_res.get("ok") and isinstance(comp_res.get("data"), dict):
        cd = comp_res["data"]
        for key in ("company", "legal", "contacts", "conflicts", "gaps"):
            if key in cd:
                merged[key] = cd[key]
    else:
        reasons.append(f"company:{comp_res.get('reason')}")

    # Merge offerings across batches
    merged_categories: list[str] = []
    merged_services: list[dict] = []
    merged_prices: list[dict] = []
    any_off_ok = False
    for idx, ores in enumerate(off_results):
        if ores.get("ok") and isinstance(ores.get("data"), dict):
            off = ores["data"].get("offerings")
            if isinstance(off, dict):
                any_off_ok = True
                for cat in off.get("categories") or []:
                    if cat not in merged_categories:
                        merged_categories.append(cat)
                merged_services.extend(s for s in (off.get("services") or []) if isinstance(s, dict))
                merged_prices.extend(pr for pr in (off.get("price_list") or []) if isinstance(pr, dict))
        else:
            reasons.append(f"offerings-{idx + 1}:{ores.get('reason')}")
    if any_off_ok:
        merged["offerings"] = {
            "categories": merged_categories,
            "services": merged_services,
            "price_list": merged_prices,
        }

    if rep_res.get("ok") and isinstance(rep_res.get("data"), dict):
        rd = rep_res["data"]
        if isinstance(rd.get("reputation"), dict):
            merged["reputation"] = rd["reputation"]
        if isinstance(rd.get("site_reviews"), list) and rd["site_reviews"]:
            if isinstance(merged.get("company"), dict):
                merged["company"]["site_reviews"] = rd["site_reviews"]
            else:
                merged["site_reviews"] = rd["site_reviews"]
    else:
        reasons.append(f"reputation:{rep_res.get('reason')}")

    if not merged:
        return {"ok": False, "reason": "; ".join(reasons) or "llm_failed", "data": None, "cost_usd": round(total_cost, 6)}
    return {"ok": True, "reason": "; ".join(reasons) or None, "data": merged, "cost_usd": round(total_cost, 6)}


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
    maps_data: dict[str, list[dict]],
    branch_links: list[dict],
    mentions_data: dict | None,
    onpage_data: dict | None,
    hint_name: str | None,
    hint_city: str | None,
    hint_inn: str | None,
) -> tuple[dict, list[dict], list[str]]:
    """Build the Phase 1 deterministic profile, conflicts, and gaps from collected sources."""
    anchors = (site_data or {}).get("anchors") or {}
    legal_src = (checko_data or {}).get("legal") if (checko_data or {}).get("ok") else None

    phones = list(anchors.get("phones") or [])
    socials = dict(anchors.get("socials") or {})
    messengers = dict(anchors.get("messengers") or {})
    for sk, sv in ((mentions_data or {}).get("socials") or {}).items():
        socials.setdefault(sk, sv)
    for mk, mv in ((mentions_data or {}).get("messengers") or {}).items():
        messengers.setdefault(mk, mv)
    maps_photos: list[dict] = []
    addresses: list[dict] = []
    seen_addresses: set[str] = set()
    phone_sources: dict[str, list[str]] = {}
    for phone in phones:
        phone_sources.setdefault(phone, []).append(str((site_data or {}).get("url") or "site"))

    platforms: dict[str, dict | None] = {"yandex_maps": None, "2gis": None, "google_maps": None}
    branches: list[dict] = []
    for key, platform_key in (("yandex-maps", "yandex_maps"), ("2gis", "2gis"), ("google-maps", "google_maps")):
        for res in maps_data.get(key) or []:
            if not (res and res.get("ok") and res.get("card")):
                continue
            card = res["card"]
            branch_entry = {
                "platform": platform_key,
                "url": card.get("url"),
                "name": card.get("name"),
                "rating": card.get("rating"),
                "reviews_count": card.get("reviews_count"),
                "address": card.get("address"),
                "coordinates": card.get("coordinates"),
                "working_hours": card.get("working_hours"),
                "categories": card.get("categories") or [],
                "photos": card.get("photos") or [],
                "reviews": card.get("reviews") or [],
            }
            branches.append(branch_entry)
            if platforms[platform_key] is None:
                platforms[platform_key] = branch_entry
            for phone in card.get("phones") or []:
                phones.append(phone)
                phone_sources.setdefault(phone, []).append(str(card.get("url") or key))
            for sk, sv in (card.get("socials") or {}).items():
                socials.setdefault(sk, sv)
            for mk, mv in (card.get("messengers") or {}).items():
                messengers.setdefault(mk, mv)
            for photo_url in card.get("photos") or []:
                maps_photos.append({"url": photo_url, "platform": platform_key, "page_url": card.get("url")})
            if card.get("address") and card["address"] not in seen_addresses:
                seen_addresses.add(card["address"])
                addresses.append(
                    {
                        "address": card["address"],
                        "coordinates": card.get("coordinates"),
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
    about_excerpts: list[str] = []
    cases_items: list[dict] = []
    site_reviews_items: list[dict] = []
    faq_items: list[dict] = []
    for page in (site_data or {}).get("pages") or []:
        role = page.get("role")
        if role in {"service", "menu", "delivery"}:
            summary = page.get("description") or (str(page.get("text") or "")[:300].strip() or None)
            services.append(
                {
                    "name": page.get("h1") or page.get("title") or page.get("url"),
                    "url": page.get("url"),
                    "summary": summary,
                    "price": None,
                    "usps": [],
                    "stages": [],
                    "timeline": None,
                    "guarantees": [],
                    "faq": [],
                    "images": list(page.get("images") or []),
                }
            )
        elif role in {"about", "history"} and page.get("text"):
            about_excerpts.append(str(page["text"])[:1500].strip())
        elif role == "cases" and page.get("text"):
            cases_items.append(
                {
                    "title": page.get("h1") or page.get("title") or page.get("url"),
                    "url": page.get("url"),
                    "summary": str(page["text"])[:600].strip(),
                    "images": list(page.get("images") or []),
                }
            )
        elif role == "reviews" and page.get("text"):
            site_reviews_items.append({"url": page.get("url"), "excerpt": str(page["text"])[:1000].strip()})
        elif role == "faq" and page.get("text"):
            faq_items.append({"url": page.get("url"), "excerpt": str(page["text"])[:1000].strip()})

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

    site_media = dict((site_data or {}).get("media") or extract_media([]))
    site_media["maps_photos"] = maps_photos

    base_profile = {
        "company": {
            "name": company_name,
            "short_description": next(
                (p.get("description") for p in ((site_data or {}).get("pages") or []) if p.get("role") == "home"),
                None,
            ),
            "history": "\n\n".join(about_excerpts) or None,
            "industry": legal.get("okved_main"),
            "founded_year": None,
            "geography": [hint_city] if hint_city else [],
            "target_audience": [],
            "usps": [],
            "facts_and_numbers": [],
            "team": [],
            "clients_and_partners": [],
            "certificates": site_media.get("certificates") or [],
            "cases": cases_items,
            "faq": faq_items,
            "site_reviews": site_reviews_items,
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
            "messengers": messengers,
            "socials": socials,
        },
        "reputation": {
            "platforms": platforms,
            "branches": branches,
            "branch_links": branch_links,
            "mentions": list((mentions_data or {}).get("mentions") or []),
            "summary": {"pros": [], "cons": []},
        },
        "media": site_media,
        "documents": list((site_data or {}).get("documents") or []),
        "site": {
            "url": (site_data or {}).get("url"),
            "menu_links": (site_data or {}).get("menu_links") or [],
            "language_versions": (site_data or {}).get("language_versions") or [],
            "fetched_pages": [p["url"] for p in ((site_data or {}).get("pages") or [])],
            "interactive": (site_data or {}).get("interactive") or {},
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
    max_branches: int = 3,
    discover: bool = True,
    synthesize: bool = True,
    model: str | None = None,
    routing: str | None = None,
    with_onpage: bool = False,
    force_raw: bool = False,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect a public company profile from website, Checko, Yandex Maps, 2GIS, Google Maps, and mentions."""
    if not any((url, checko_url, yandex_maps_url, twogis_url, google_maps_url, name, inn)):
        raise ValueError("profile requires at least one of: url, checko_url, maps urls, name, or inn")

    enabled = [s for s in (sources or list(ALL_SOURCES)) if s in ALL_SOURCES]
    if not enabled:
        raise ValueError(f"no source of {sources!r} exists; known: {list(ALL_SOURCES)}")

    spent_usd = 0.0
    spent_rub = 0.0
    sources_log: list[dict] = []

    raw_cache_key = {
        "url": url,
        "checko_url": checko_url,
        "yandex_maps_url": yandex_maps_url,
        "twogis_url": twogis_url,
        "google_maps_url": google_maps_url,
        "name": name,
        "city": city,
        "inn": inn,
        "sources": enabled,
        "max_services": max_services,
        "max_branches": max_branches,
        "discover": discover,
        "with_onpage": with_onpage,
        "steps": steps,
    }
    stored_raw = cache_store.lookup("profile:raw", raw_cache_key, force=force_raw) if synthesize else None

    if stored_raw is not None:
        site_data = stored_raw.get("site_data")
        checko_data = stored_raw.get("checko_data")
        maps_data = stored_raw.get("maps_data") or {"yandex-maps": [], "2gis": [], "google-maps": []}
        branch_links = stored_raw.get("branch_links") or []
        mentions_data = stored_raw.get("mentions_data")
        onpage_data = stored_raw.get("onpage_data")
        discovery_tried = stored_raw.get("discovery_tried") or []
        sources_log = stored_raw.get("sources_log") or []
        anchors = (site_data or {}).get("anchors") or {}
        tasks_module.report_progress("raw_cached", 75)
    else:
        # 1. Website collection
        tasks_module.report_progress("site", 10)
        site_data = None
        if url and "site" in enabled:
            site_data = await fetch_site_pages(
                url,
                max_services=max_services,
                use_llm_triage=synthesize,
                model=model,
                routing=routing,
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

        # 2. Discover missing external URLs via serp (up to `max_branches` per map platform)
        tasks_module.report_progress("discover", 35)
        explicit_urls: dict[str, list[str]] = {
            "checko": [checko_url] if checko_url else [],
            "yandex-maps": [yandex_maps_url] if yandex_maps_url else [],
            "2gis": [twogis_url] if twogis_url else [],
            "google-maps": [google_maps_url] if google_maps_url else [],
        }
        missing = [
            key
            for key in ("checko", "yandex-maps", "2gis", "google-maps")
            if key in enabled and not explicit_urls[key]
        ]
        discovery_tried = []
        branch_links = []
        if discover and missing and any((domain, effective_name, effective_legal, effective_inn)):
            found = await discover_external_urls(
                domain=domain,
                company_name=effective_name,
                legal_name=effective_legal,
                inn=effective_inn,
                city=city,
                missing=missing,
                max_branches=max_branches,
                proxy=proxy,
            )
            spent_rub += float(found.get("cost_rub") or 0.0)
            discovery_tried = list(found.get("tried") or [])
            branch_links = list(found.get("branch_links") or [])
            for key, urls_list in (found.get("urls") or {}).items():
                explicit_urls[key] = list(urls_list)

        # 3. Fetch external sources (Checko, multi-branch maps, mentions) in parallel
        tasks_module.report_progress("external_sources", 55)
        checko_data = None
        maps_data = {"yandex-maps": [], "2gis": [], "google-maps": []}
        mentions_data = None

        async def _run_checko() -> tuple[str, list[dict]]:
            target_list = explicit_urls["checko"]
            if "checko" not in enabled or (not target_list and not effective_inn):
                return ("checko", [])
            res = await checko(
                target_list[0] if target_list else None,
                inn=effective_inn if not target_list else None,
                budget_usd=_remaining(budget_usd, spent_usd),
                proxy=proxy,
                steps=steps,
            )
            return ("checko", [res])

        async def _run_map_branches(key: str, fn) -> tuple[str, list[dict]]:
            targets = explicit_urls[key][: max(1, max_branches)]
            if key not in enabled or not targets:
                return (key, [])
            results = await asyncio.gather(
                *(fn(t, budget_usd=_remaining(budget_usd, spent_usd), proxy=proxy, steps=steps) for t in targets)
            )
            return (key, list(results))

        async def _run_mentions() -> tuple[str, list[dict]]:
            if not discover or "mentions" not in enabled or not any((effective_name, effective_legal, domain)):
                return ("mentions", [])
            res = await fetch_mentions(
                company_name=effective_name,
                legal_name=effective_legal,
                domain=domain,
                city=city,
                proxy=proxy,
            )
            return ("mentions", [res])

        ext_results = await asyncio.gather(
            _run_checko(),
            _run_map_branches("yandex-maps", yandex_maps),
            _run_map_branches("2gis", twogis),
            _run_map_branches("google-maps", google_maps),
            _run_mentions(),
        )
        for key, res_list in ext_results:
            for res in res_list:
                spent_usd += float(res.get("budget_spent_usd") or 0.0)
                spent_rub += float(res.get("cost_rub") or 0.0)
                if key == "checko":
                    checko_data = res
                    sources_log.append(_source_entry(key, str(res.get("url") or effective_inn or ""), res))
                elif key == "mentions":
                    mentions_data = res
                else:
                    maps_data[key].append(res)
                    sources_log.append(_source_entry(key, str(res.get("url") or ""), res))

        # 4. Optional onpage technical snapshot
        onpage_data = None
        if with_onpage and url:
            tasks_module.report_progress("onpage", 70)
            onpage_data = await fetch_onpage_data(normalize_url(url))

        # Store Phase 1 raw data separately so re-synthesis with another model skips crawling
        if (site_data and site_data.get("ok")) or (checko_data and checko_data.get("ok")):
            cache_store.save(
                "profile:raw",
                raw_cache_key,
                {
                    "site_data": site_data,
                    "checko_data": checko_data,
                    "maps_data": maps_data,
                    "branch_links": branch_links,
                    "mentions_data": mentions_data,
                    "onpage_data": onpage_data,
                    "discovery_tried": discovery_tried,
                    "sources_log": sources_log,
                },
            )

    # 5. Deterministic Phase 1 profile
    base_profile, conflicts, gaps = _build_deterministic_profile(
        site_data=site_data,
        checko_data=checko_data,
        maps_data=maps_data,
        branch_links=branch_links,
        mentions_data=mentions_data,
        onpage_data=onpage_data,
        hint_name=name,
        hint_city=city,
        hint_inn=inn,
    )

    # 6. Optional Phase 2 LLM synthesis
    synthesized = False
    if synthesize:
        tasks_module.report_progress("synthesize", 85)
        raw_bundle = {
            "hints": {"url": url, "name": name, "city": city, "inn": inn},
            "site_pages": (site_data or {}).get("pages") or [],
            "site_anchors": anchors,
            "site_media": (site_data or {}).get("media") or {},
            "documents": (site_data or {}).get("documents") or [],
            "checko": (checko_data or {}).get("legal") if (checko_data or {}).get("ok") else None,
            "maps": {
                k: [item["card"] for item in items if item and item.get("ok") and item.get("card")]
                for k, items in maps_data.items()
            },
            "mentions": (mentions_data or {}).get("mentions") or [],
        }
        llm_res = await synthesize_profile(raw_bundle, model=model, routing=routing)
        spent_usd += float(llm_res.get("cost_usd") or 0.0)
        if llm_res.get("ok") and isinstance(llm_res.get("data"), dict):
            synthesized = True
            merged = llm_res["data"]
            for section in ("company", "legal", "offerings", "contacts"):
                if isinstance(merged.get(section), dict):
                    base_profile[section] = merged[section]
            # Deterministically attach content-zone images by service URL so LLM never drops or invents URLs
            images_by_url = {
                normalize_url(str(p.get("url") or "")): list(p.get("images") or [])
                for p in ((site_data or {}).get("pages") or [])
                if p.get("url")
            }
            for svc in (base_profile.get("offerings") or {}).get("services") or []:
                if isinstance(svc, dict):
                    svc_url = normalize_url(str(svc.get("url") or ""))
                    if svc_url in images_by_url and not svc.get("images"):
                        svc["images"] = images_by_url[svc_url]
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
        or any(item and item.get("ok") for items in maps_data.values() for item in items)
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
