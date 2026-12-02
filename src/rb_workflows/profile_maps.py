"""Shared deterministic parser for map/directory cards (Yandex Maps, 2GIS, Google Maps).

Extracts rating, review count, address, working hours, phones, website, categories, and review texts from HTML,
JSON-LD, or markdown/text returned by `web-fetch`.
"""

# ruff: noqa: RUF001 — Cyrillic patterns for Russian map cards (Yandex Maps, 2GIS, Google Maps).
from __future__ import annotations

import re

from .profile_site import (
    MESSENGER_PATTERNS,
    PHONE_RE,
    SOCIAL_PATTERNS,
    _normalize_phone,
    extract_json_ld,
)

__all__ = ["extract_coordinates", "parse_map_document"]

RATING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:рейтинг|оценка|rating)\s*[:\-–]?\s*([1-5][.,]\d)", re.IGNORECASE),
    re.compile(r"\b([1-5][.,]\d)\s*(?:/\s*5|из\s*5|★|⭐)", re.IGNORECASE),
)
REVIEWS_COUNT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![.,\d])(\d{1,3}(?:[ \u00a0]\d{3})*|\d{1,6})[ \u00a0]*(?:отзыв(?:ов|а)?|оценок|оценки|reviews?)\b", re.IGNORECASE),
)
ADDRESS_RE = re.compile(
    r"(?:адрес|address)\s*[:\-–]?\s*([^\n]{8,180}?)(?=\s+(?:Показать вход|Маршрут|Контакты|Телефон|Время работы|Сохранить)|$)",
    re.IGNORECASE,
)
HOURS_RE = re.compile(
    r"(?:режим работы|часы работы|время работы|график работы|сегодня\s+с\s+\d|открыто|закрыто\s+до|ежедневно|пн[\s–-]+(?:пт|сб|вс))"
    r"[^\n]{0,120}?(?=\s+(?:График|Исправить неточность|Как добраться|Показать вход|Показать телефон|Маршрут|Сохранить)|$)",
    re.IGNORECASE,
)
WEBSITE_RE = re.compile(r"https?://(?!yandex\.|2gis\.|google\.|goo\.gl|maps\.app\.goo\.gl)[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s\"'<>]*")
GMAPS_AT_RE = re.compile(r"@(-?\d{1,2}\.\d{3,8}),(-?\d{1,3}\.\d{3,8})")
LL_PARAM_RE = re.compile(r"(?:[?&](?:ll|m|pt)=)(-?\d{1,3}\.\d{3,8})(?:%2C|,)(-?\d{1,2}\.\d{3,8})", re.IGNORECASE)
JSON_LAT_LON_RE = re.compile(
    r'"(?:lat|latitude)"\s*:\s*(-?\d{1,2}\.\d{3,8})\s*,\s*"(?:lon|lng|longitude)"\s*:\s*(-?\d{1,3}\.\d{3,8})',
    re.IGNORECASE,
)
JSON_LON_LAT_RE = re.compile(
    r'"(?:lon|lng|longitude)"\s*:\s*(-?\d{1,3}\.\d{3,8})\s*,\s*"(?:lat|latitude)"\s*:\s*(-?\d{1,2}\.\d{3,8})',
    re.IGNORECASE,
)
JSON_COORDS_ARRAY_RE = re.compile(
    r'"coordinates"\s*:\s*\[\s*(-?\d{1,3}\.\d{3,8})\s*,\s*(-?\d{1,2}\.\d{3,8})\s*\]',
    re.IGNORECASE,
)


def _valid_coords(lat: float, lon: float) -> dict | None:
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0 and (abs(lat) > 0.01 or abs(lon) > 0.01):
        return {"lat": round(lat, 6), "lon": round(lon, 6)}
    return None


def extract_coordinates(url: str, html: str = "", ld_objects: list[dict] | None = None) -> dict | None:
    """Extract `{"lat", "lon"}` from JSON-LD `geo`, map URLs (`@lat,lon`, `ll=lon,lat`), or embedded HTML JSON."""
    for obj in ld_objects or []:
        geo = obj.get("geo")
        if isinstance(geo, dict):
            try:
                lat = float(str(geo.get("latitude")).replace(",", "."))
                lon = float(str(geo.get("longitude")).replace(",", "."))
                if coords := _valid_coords(lat, lon):
                    return coords
            except (TypeError, ValueError):
                pass
    if (m := GMAPS_AT_RE.search(url)) and (coords := _valid_coords(float(m.group(1)), float(m.group(2)))):
        return coords
    # Yandex Maps (`ll=lon,lat`) and 2GIS (`m=lon,lat`) put longitude first
    if (m := LL_PARAM_RE.search(url)) and (coords := _valid_coords(float(m.group(2)), float(m.group(1)))):
        return coords
    if html:
        if (m := JSON_LAT_LON_RE.search(html)) and (coords := _valid_coords(float(m.group(1)), float(m.group(2)))):
            return coords
        if (m := JSON_LON_LAT_RE.search(html)) and (coords := _valid_coords(float(m.group(2)), float(m.group(1)))):
            return coords
        # GeoJSON / Yandex Maps `"coordinates": [lon, lat]`
        if (m := JSON_COORDS_ARRAY_RE.search(html)) and (coords := _valid_coords(float(m.group(2)), float(m.group(1)))):
            return coords
    return None


GENERIC_PLATFORM_NAMES = frozenset({"яндекс карты", "яндекс.карты", "2гис", "google maps", "google карты"})


def _clean_card_name(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.split(r"\s+[—–|\-]\s+(?:Яндекс|2ГИС|Google)", raw.strip())[0].strip()
    if not cleaned or cleaned.lower().replace("\u00a0", " ") in GENERIC_PLATFORM_NAMES:
        return None
    return cleaned


def _parse_float(value: object) -> float | None:
    if isinstance(value, (int, float)):
        num = float(value)
        return round(num, 2) if 0.0 < num <= 5.0 else None
    if isinstance(value, str):
        try:
            num = float(value.replace(",", ".").strip())
            return round(num, 2) if 0.0 < num <= 5.0 else None
        except ValueError:
            return None
    return None


def _parse_int(value: object) -> int | None:
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        digits = re.sub(r"\D", "", value)
        return int(digits) if digits else None
    return None


YANDEX_REVIEW_RE = re.compile(
    r"(?P<author>[А-ЯЁа-яёA-Za-z0-9_.\- ]{2,40}?)\s+(?:Знаток города[^\n]{0,30}?\s+)?Подписаться\s+"
    r"(?P<date>\d{1,2}\s+[а-яё]+(?:\s+\d{4})?)\s+"
    r"(?P<text>.+?)(?=\s+(?:Посмотреть ответ организации|Посмотреть все \d+ отзыв|Написать отзыв|Оцените это место)|$)",
    re.DOTALL,
)
TWOGIS_DATE_REVIEW_RE = re.compile(
    r"(?P<date>\d{1,2}\s+[а-яё]+\s+\d{4})\s*\n+(?P<text>[^\n]{25,1200})",
    re.IGNORECASE,
)
AD_NOISE_RE = re.compile(
    r"(?:ПАО Сбербанк|Генеральная лицензия Банка России|ОГРН \d{13}|cookie|политика конфиденциальности|"
    r"пользовательское соглашение|скачать приложение|на карте,\s*[^,]+—\s*2ГИС)",
    re.IGNORECASE,
)


def _extract_yandex_reviews(body: str, *, limit: int = 30) -> list[dict]:
    """Extract structured reviews (author, date, text) from Yandex Maps card text."""
    reviews: list[dict] = []
    seen: set[str] = set()
    start_m = re.search(r"\d+\s+отзыв(?:ов|а)?\s+По умолчанию", body, re.IGNORECASE)
    chunk = body[start_m.end() :] if start_m else body
    for part in re.split(r"Посмотреть ответ организации", chunk):
        m = YANDEX_REVIEW_RE.search(part)
        if not m:
            continue
        text = re.sub(r"\s+", " ", m.group("text")).strip(" \t\r\n0123456789")
        if len(text) < 15 or AD_NOISE_RE.search(text):
            continue
        key = text[:80].lower()
        if key in seen:
            continue
        seen.add(key)
        author = re.sub(r"^(?:[A-ZА-ЯЁ]\s+)+", "", m.group("author").strip()).strip()
        reviews.append(
            {
                "author": author or None,
                "rating": None,
                "date": m.group("date").strip(),
                "text": text[:1500],
            }
        )
        if len(reviews) >= limit:
            break
    return reviews


def _extract_2gis_reviews(body: str, *, limit: int = 30) -> list[dict]:
    """Extract only real dated reviews from 2GIS `/tab/reviews` text, never page headers or ads."""
    reviews: list[dict] = []
    seen: set[str] = set()
    for m in TWOGIS_DATE_REVIEW_RE.finditer(body):
        text = re.sub(r"\s+", " ", m.group("text")).strip()
        if len(text) < 20 or AD_NOISE_RE.search(text):
            continue
        key = text[:80].lower()
        if key in seen:
            continue
        seen.add(key)
        reviews.append({"author": None, "rating": None, "date": m.group("date").strip(), "text": text[:1500]})
        if len(reviews) >= limit:
            break
    return reviews


def parse_map_document(platform: str, url: str, doc: dict) -> dict:
    """Turn a fetched map card document into a normalized structure for `wf <platform>` and `wf profile`."""
    html = str(doc.get("html") or "")
    text = str(doc.get("text") or "")
    markdown = str(doc.get("markdown") or "")
    body = text or markdown
    ld_objects = extract_json_ld(html) if html else []

    name: str | None = None
    rating: float | None = None
    reviews_count: int | None = None
    address: str | None = None
    working_hours: str | None = None
    phones: list[str] = []
    website: str | None = None
    categories: list[str] = []
    reviews: list[dict] = []
    photos: list[str] = []
    socials: dict[str, str] = {}
    messengers: dict[str, str] = {}

    for obj in ld_objects:
        if not name and isinstance(obj.get("name"), str):
            name = _clean_card_name(obj["name"])
        agg = obj.get("aggregateRating")
        if isinstance(agg, dict):
            rating = rating or _parse_float(agg.get("ratingValue"))
            reviews_count = reviews_count or _parse_int(agg.get("reviewCount") or agg.get("ratingCount"))
        addr = obj.get("address")
        if not address:
            if isinstance(addr, str) and addr.strip():
                address = addr.strip()
            elif isinstance(addr, dict):
                parts = [
                    str(addr.get(k)).strip()
                    for k in ("addressLocality", "streetAddress", "addressRegion")
                    if addr.get(k)
                ]
                if parts:
                    address = ", ".join(parts)
        tel = obj.get("telephone")
        if isinstance(tel, str):
            norm = _normalize_phone(tel)
            if norm not in phones:
                phones.append(norm)
        elif isinstance(tel, list):
            for item in tel:
                if isinstance(item, str):
                    norm = _normalize_phone(item)
                    if norm not in phones:
                        phones.append(norm)
        if not website and isinstance(obj.get("url"), str) and WEBSITE_RE.match(obj["url"]):
            website = obj["url"]
        if not working_hours and isinstance(obj.get("openingHours"), str):
            working_hours = obj["openingHours"]
        elif not working_hours and isinstance(obj.get("openingHours"), list):
            working_hours = "; ".join(str(x) for x in obj["openingHours"] if x)
        obj_type = obj.get("@type")
        if isinstance(obj_type, str) and obj_type not in {"Thing", "WebPage", "BreadcrumbList"} and obj_type not in categories:
            categories.append(obj_type)
        for img_field in ("image", "photo"):
            val = obj.get(img_field)
            if isinstance(val, str) and val.startswith(("http://", "https://")) and val not in photos:
                photos.append(val)
            elif isinstance(val, list):
                for item in val:
                    url_val = item.get("url") if isinstance(item, dict) else item
                    if isinstance(url_val, str) and url_val.startswith(("http://", "https://")) and url_val not in photos:
                        photos.append(url_val)
        if isinstance(obj.get("review"), list):
            for rev in obj["review"]:
                if not isinstance(rev, dict):
                    continue
                rev_text = str(rev.get("reviewBody") or rev.get("description") or "").strip()
                if not rev_text:
                    continue
                author = rev.get("author")
                author_name = author.get("name") if isinstance(author, dict) else (str(author) if author else None)
                rev_rating = rev.get("reviewRating")
                rating_val = _parse_float(rev_rating.get("ratingValue")) if isinstance(rev_rating, dict) else None
                reviews.append(
                    {
                        "author": author_name,
                        "rating": rating_val,
                        "date": rev.get("datePublished"),
                        "text": rev_text[:1200],
                    }
                )

    if not name:
        name = _clean_card_name(str(doc.get("h1") or "")) or _clean_card_name(str(doc.get("title") or ""))

    if rating is None:
        for pat in RATING_PATTERNS:
            if m := pat.search(body):
                rating = _parse_float(m.group(1))
                if rating is not None:
                    break

    if reviews_count is None:
        for pat in REVIEWS_COUNT_PATTERNS:
            if m := pat.search(body):
                reviews_count = _parse_int(m.group(1))
                if reviews_count is not None:
                    break

    if not address and (m := ADDRESS_RE.search(body)):
        address = m.group(1).strip(" .,;")

    if not working_hours and (m := HOURS_RE.search(body)):
        working_hours = re.sub(r"\s+", " ", m.group(0)).strip(" .,;")

    for raw_phone in PHONE_RE.findall(body):
        norm = _normalize_phone(raw_phone)
        if norm not in phones:
            phones.append(norm)

    if not website and (m := WEBSITE_RE.search(body)):
        website = m.group(0).rstrip(".,;)\"'")

    combined = f"{body}\n{html}"
    for key, pattern in SOCIAL_PATTERNS:
        if key not in socials and (found := pattern.search(combined)):
            socials[key] = found.group(0).rstrip(".,;)\"'")
    for key, pattern in MESSENGER_PATTERNS:
        if key not in messengers and (found := pattern.search(combined)):
            messengers[key] = found.group(0).rstrip(".,;)\"'")

    if not reviews and body:
        if platform == "yandex_maps":
            reviews = _extract_yandex_reviews(body)
        elif platform == "2gis":
            reviews = _extract_2gis_reviews(body)

    final_url = str(doc.get("final_url") or url)
    coordinates = extract_coordinates(final_url, html, ld_objects)

    return {
        "platform": platform,
        "url": final_url,
        "name": name,
        "rating": rating,
        "reviews_count": reviews_count,
        "address": address,
        "coordinates": coordinates,
        "working_hours": working_hours,
        "phones": phones[:10],
        "website": website,
        "socials": socials,
        "messengers": messengers,
        "categories": categories[:10],
        "photos": photos[:20],
        "reviews": reviews[:30],
        "raw_excerpt": body[:12000],
    }
