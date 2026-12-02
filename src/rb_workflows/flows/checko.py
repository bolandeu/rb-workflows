"""`checko`: fetch and parse a Russian company card from checko.ru through `web-fetch`.

Accepts a direct `url` (e.g. `https://checko.ru/company/...`) or an `inn` (10/12 digits); when only `inn` is passed,
resolves the company page through `serp` (`site:checko.ru/company <inn>`) before fetching it.
"""

# ruff: noqa: RUF001 — Cyrillic patterns for checko.ru legal entity fields.
from __future__ import annotations

import re

from wmill import task, workflow

from ..profile_site import INN_RE, KPP_RE, OGRN_RE, valid_inn
from .web_fetch import web_fetch
from .web_search import serp_impl

__all__ = ["checko", "fetch_checko_page", "parse_checko_document", "resolve_checko_url"]

STATUS_RE = re.compile(
    r"(?:(?:Статус|Состояние)\s*[:\-–]?\s*)?(Действующ(?:ая|ий|ее)\s+(?:компания|организация|предприятие)|Действующ[а-яё]+|Ликвидирован[а-яё]*|В процессе ликвидации|Реорганиз[а-яё]+|Банкрот[а-яё]*)",
    re.IGNORECASE,
)
REG_DATE_RE = re.compile(
    r"(?:Дата регистрации|Зарегистрирован[ао]?)\s*[:\-–]?\s*(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[а-яё]+\s+\d{4}(?:\s+года)?)",
    re.IGNORECASE,
)
DIRECTOR_RE = re.compile(
    r"(?:Генеральный директор|Директор|Руководитель|Управляющий)\s*[:\-–]?\s*([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ][а-яё]+)?)",
)
LEGAL_ADDR_RE = re.compile(
    r"(?:Юридический адрес|Адрес)\s*[:\-–]?\s*([^\n]{10,220}?)(?=\s+(?:\d+\s+юридическ|Организационно-правовая|Показать на карте|Телефон)|$)",
    re.IGNORECASE,
)
OKVED_MAIN_RE = re.compile(
    r"(?:Основной вид деятельности|ОКВЭД-2|ОКВЭД)\s*[:\-–]?\s*(\d{2}\.\d{1,2}(?:\.\d{1,2})?\s+[А-ЯЁа-яё][^\n]{4,140}?)(?=\s+\d{2}\.\d{2}|\s+Все виды|\s*\+|$)",
    re.IGNORECASE,
)
CAPITAL_RE = re.compile(r"(?:Уставный капитал)\s*[:\-–]?\s*([\d\s\u00a0.,]+(?:тыс\.?|млн\.?|млрд\.?)?\s*(?:₽|руб\.?))", re.IGNORECASE)
EMPLOYEES_RE = re.compile(r"(?:Среднесписочная численность|Численность сотрудников|Сотрудники)\s*[:\-–]?\s*(\d[\d\s\u00a0]{0,6})", re.IGNORECASE)
REVENUE_RE = re.compile(
    r"(?:Выручка)(?:\s+за\s+(\d{4}))?\s*[:\-–]?\s*([\d\s\u00a0.,]+(?:тыс\.?|млн\.?|млрд\.?)?\s*(?:₽|руб\.?))",
    re.IGNORECASE,
)
PROFIT_RE = re.compile(
    r"(?:Чистая прибыль|Прибыль)(?:\s+за\s+(\d{4}))?\s*[:\-–]?\s*(-?[\d\s\u00a0.,]+(?:тыс\.?|млн\.?|млрд\.?)?\s*(?:₽|руб\.?))",
    re.IGNORECASE,
)
CHECKO_COMPANY_RE = re.compile(r"^https?://(?:www\.)?checko\.ru/company/", re.IGNORECASE)


def parse_checko_document(url: str, doc: dict) -> dict:
    """Deterministically extract legal entity fields from a fetched checko.ru document."""
    text = str(doc.get("text") or "")
    markdown = str(doc.get("markdown") or "")
    body = text or markdown
    title = str(doc.get("h1") or doc.get("title") or "").strip()

    short_name = re.split(r"\s*[—–|]\s*(?:Checko|ИНН|ОГРН)", title)[0].strip() or None
    full_name = short_name

    inn = next((m for m in INN_RE.findall(body) if valid_inn(m)), None)
    ogrn = next((m for m in OGRN_RE.findall(body) if len(m) in {13, 15}), None)
    kpp = next(iter(KPP_RE.findall(body)), None)

    status = m.group(1).strip() if (m := STATUS_RE.search(body)) else None
    reg_date = m.group(1).strip() if (m := REG_DATE_RE.search(body)) else None
    director = m.group(1).strip() if (m := DIRECTOR_RE.search(body)) else None
    legal_address = m.group(1).strip(" .,;") if (m := LEGAL_ADDR_RE.search(body)) else None
    okved_main = m.group(1).strip(" .,;") if (m := OKVED_MAIN_RE.search(body)) else None
    capital = m.group(1).strip(" .,;") if (m := CAPITAL_RE.search(body)) else None
    employees = int(re.sub(r"\D", "", m.group(1))) if (m := EMPLOYEES_RE.search(body)) else None

    financials: list[dict] = []
    if rev := REVENUE_RE.search(body):
        entry: dict[str, object] = {"year": int(rev.group(1)) if rev.group(1) else None, "revenue": rev.group(2).strip()}
        if prof := PROFIT_RE.search(body):
            entry["profit"] = prof.group(2).strip()
        financials.append(entry)

    return {
        "full_name": full_name,
        "short_name": short_name,
        "inn": inn,
        "ogrn": ogrn,
        "kpp": kpp,
        "status": status,
        "registration_date": reg_date,
        "director": director,
        "legal_address": legal_address,
        "okved_main": okved_main,
        "okved_extra": [],
        "authorized_capital": capital,
        "employees": employees,
        "financials": financials,
        "licenses": [],
        "source_url": doc.get("final_url") or url,
        "raw_excerpt": body[:12000],
    }


@task
async def resolve_checko_url(inn: str, *, proxy: str | None = None) -> dict:
    """Locate a checko.ru company page for an INN via `serp`."""
    cleaned = re.sub(r"\D", "", inn)
    found = await serp_impl(f"site:checko.ru/company {cleaned}", top=5, engine="yandex", proxy=proxy)
    if not found.get("ok"):
        return {"ok": False, "url": None, "reason": found.get("reason"), "cost_rub": found.get("cost") or 0.0}
    for row in found.get("results") or []:
        candidate = str(row.get("url") or "")
        if CHECKO_COMPANY_RE.match(candidate):
            return {"ok": True, "url": candidate, "reason": None, "cost_rub": found.get("cost") or 0.0}
    return {"ok": False, "url": None, "reason": "not_found", "cost_rub": found.get("cost") or 0.0}


@task
async def fetch_checko_page(
    url: str,
    *,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Fetch a single checko.ru page through `web-fetch`."""
    return await web_fetch([url], budget_usd=budget_usd, proxy=proxy, steps=steps)


@workflow
async def checko(
    url: str | None = None,
    *,
    inn: str | None = None,
    budget_usd: float | None = None,
    proxy: str | None = None,
    steps: list[str] | None = None,
) -> dict:
    """Collect and parse a company profile from checko.ru by URL or INN."""
    target_url = url.strip() if url else None
    cost_rub = 0.0
    if not target_url and inn:
        resolved = await resolve_checko_url(inn, proxy=proxy)
        cost_rub = float(resolved.get("cost_rub") or 0.0)
        if not resolved.get("ok") or not resolved.get("url"):
            return {
                "ok": False,
                "url": None,
                "inn": inn,
                "legal": None,
                "reason": resolved.get("reason") or "not_found",
                "budget_spent_usd": 0.0,
                "cost_rub": round(cost_rub, 4),
            }
        target_url = str(resolved["url"])
    if not target_url:
        raise ValueError("checko requires `url` or `inn`")

    fetched = await fetch_checko_page(target_url, budget_usd=budget_usd, proxy=proxy, steps=steps)
    doc = (fetched.get("documents") or [{}])[0]
    spent = float(fetched.get("budget_spent_usd") or 0.0)
    if not doc.get("ok"):
        return {
            "ok": False,
            "url": target_url,
            "legal": None,
            "reason": doc.get("reason") or "fetch_failed",
            "tried": doc.get("tried") or [],
            "provider": doc.get("source"),
            "budget_spent_usd": round(spent, 6),
            "cost_rub": round(cost_rub, 4),
        }
    legal = parse_checko_document(target_url, doc)
    if inn and not legal.get("inn"):
        legal["inn"] = re.sub(r"\D", "", inn)
    return {
        "ok": True,
        "url": legal["source_url"],
        "legal": legal,
        "provider": doc.get("source"),
        "tried": doc.get("tried") or [],
        "budget_spent_usd": round(spent, 6),
        "cost_rub": round(cost_rub, 4),
    }
