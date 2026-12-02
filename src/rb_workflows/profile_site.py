"""Deterministic site link selection, price/service extraction, and company anchor parsing.

Pure functions without network or LLM calls: given HTML/text documents fetched through `web-fetch`, this module picks
only the important pages (main menu, footer service/contact/price/legal pages, and up to `max_services` core services
without blogs or programmatic SEO tails) and extracts structured anchors (INN, OGRN, KPP, legal name, phones, emails,
socials, messengers, JSON-LD, and price table rows).
"""

# ruff: noqa: RUF001 — Cyrillic patterns for Russian company websites and requisites.
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

__all__ = [
    "MESSENGER_PATTERNS",
    "SOCIAL_PATTERNS",
    "extract_anchors",
    "extract_documents_and_interactive",
    "extract_json_ld",
    "extract_language_versions",
    "extract_link_snapshot",
    "extract_media",
    "extract_page_content_images",
    "extract_price_rows",
    "extract_site_links",
    "is_excluded_url",
    "normalize_url",
    "select_service_links",
    "valid_inn",
]

EXCLUDED_PATH_RE = re.compile(
    r"/(?:blog|news|novosti|articles|stati|journal|zhurnal|media|press|tag|tags|category|"
    r"author|page|search|cart|basket|checkout|account|login|register|auth|lk|wp-admin|wp-json|"
    r"feed|rss|sitemap|compare|wishlist|favorites)(?:/|$)",
    re.IGNORECASE,
)
EXCLUDED_TEXT_RE = re.compile(
    r"\b(?:блог|новости|статьи|журнал|войти|вход|регистрация|корзина|личный кабинет|поиск|читать далее)\b",
    re.IGNORECASE,
)
EXCLUDED_EXT_RE = re.compile(
    r"\.(?:jpg|jpeg|png|gif|webp|svg|ico|css|js|xml|zip|rar|7z|mp4|mp3|avi|mov|woff2?|ttf|eot)$",
    re.IGNORECASE,
)
PRICE_RE = re.compile(
    r"(?:price|prais|tsen|cen[ay]|tarif|cost|stoimost|прайс|цен[аы]|тариф|стоимост)",
    re.IGNORECASE,
)
SERVICE_HUB_RE = re.compile(
    r"(?:^|/)(?:services?|uslugi|napravleniya|katalog|catalog|catalog-uslug)(?:/|$)|"
    r"\b(?:услуги|направления|каталог услуг|виды работ)\b",
    re.IGNORECASE,
)
KEY_SECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("price", PRICE_RE),
    ("contacts", re.compile(r"(?:contact|kontakt|kontact|контакт|адрес|филиал|офис)", re.IGNORECASE)),
    ("about", re.compile(r"(?:about|o-kompanii|company|о компании|о нас|миссия)", re.IGNORECASE)),
    ("history", re.compile(r"(?:history|istoriy|история)", re.IGNORECASE)),
    ("team", re.compile(r"(?:team|komand|sotrudnik|rukovodstv|команда|сотрудник|руководств|специалист)", re.IGNORECASE)),
    ("faq", re.compile(r"(?:faq|chavo|vopros|чаво|вопрос[\s-]*ответ|частые вопросы)", re.IGNORECASE)),
    ("requisites", re.compile(r"(?:rekvizit|requisite|legal|jurid|реквизит|юридическ)", re.IGNORECASE)),
    ("policy", re.compile(r"(?:privacy|policy|politic|oferta|offer|политик|оферт|соглашени)", re.IGNORECASE)),
    ("services", SERVICE_HUB_RE),
    ("reviews", re.compile(r"(?:review|otzyv|testimonial|отзыв|благодарност)", re.IGNORECASE)),
    ("cases", re.compile(r"(?:case|portfolio|project|keis|кейс|портфолио|проект|выполненн)", re.IGNORECASE)),
    ("clients", re.compile(r"(?:client|partner|klient|клиент|партн[её]р)", re.IGNORECASE)),
    ("delivery", re.compile(r"(?:delivery|payment|dostavk|oplat|гаранти|доставк|оплат)", re.IGNORECASE)),
    ("licenses", re.compile(r"(?:licen|certif|sertif|допуск|лиценз|сертификат|сро|наград)", re.IGNORECASE)),
)
GEO_SUFFIX_RE = re.compile(
    r"-(?:moskva|moscow|spb|sankt-peterburg|ekaterinburg|novosibirsk|kazan|krasnodar|"
    r"nizhny-novgorod|samara|chelyabinsk|omsk|rostov|ufa|krasnoyarsk|voronezh|perm|volgograd|"
    r"khimki|balashikha|podolsk|korolev|mytishchi|lyubertsy|odintsovo|domodedovo|zelenograd|"
    r"v-[a-z0-9-]+)$",
    re.IGNORECASE,
)

INN_RE = re.compile(r"(?:ИНН|INN)\s*[:№#]?\s*(\d{10,12})\b", re.IGNORECASE)
OGRN_RE = re.compile(r"(?:ОГРНИП|ОГРН|OGRN)\s*[:№#]?\s*(\d{13,15})\b", re.IGNORECASE)
KPP_RE = re.compile(r"(?:КПП|KPP)\s*[:№#]?\s*(\d{9})\b", re.IGNORECASE)
LEGAL_NAME_RE = re.compile(
    r"\b((?:ООО|ОАО|ЗАО|ПАО|АО|НКО|ГБУ|МУП|ФГУП|ИП)\s*(?:[«\"„]?[А-ЯЁA-Z0-9][^\"»\n\r,;]{2,80}[»\"“]?))"
)
PHONE_RE = re.compile(r"(?:\+7|8)[\s\-()]*(?:\d[\s\-()]*){10}")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PRICE_CELL_RE = re.compile(
    r"(?:от\s*)?\d[\d\s\u00a0.,]{0,12}\s*(?:₽|руб\.?|р\.|тыс\.?|USD|EUR|CNY|юан[а-яё]*|\$|€|%)",
    re.IGNORECASE,
)

SOCIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("vk", re.compile(r"https?://(?:www\.|m\.)?vk\.com/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("youtube", re.compile(r"https?://(?:www\.)?(?:youtube\.com/(?:@|channel/|c/|user/)[A-Za-z0-9_.-]+|youtu\.be/[A-Za-z0-9_-]+)", re.IGNORECASE)),
    ("dzen", re.compile(r"https?://(?:www\.)?dzen\.ru/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("ok", re.compile(r"https?://(?:www\.)?ok\.ru/[A-Za-z0-9_./-]+", re.IGNORECASE)),
    ("rutube", re.compile(r"https?://(?:www\.)?rutube\.ru/channel/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("instagram", re.compile(r"https?://(?:www\.)?instagram\.com/(?!p/|reel/|reels/|explore/|stories/)[A-Za-z0-9_.-]{2,}", re.IGNORECASE)),
    ("facebook", re.compile(r"https?://(?:www\.|m\.)?facebook\.com/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("tiktok", re.compile(r"https?://(?:www\.)?tiktok\.com/@[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("linkedin", re.compile(r"https?://(?:www\.)?linkedin\.com/(?:company|in)/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("tenchat", re.compile(r"https?://(?:www\.)?tenchat\.ru/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("vc", re.compile(r"https?://(?:www\.)?vc\.ru/(?:u/)?[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("habr", re.compile(r"https?://(?:www\.)?habr\.com/ru/companies/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("pinterest", re.compile(r"https?://(?:www\.)?pinterest\.[a-z]+/[A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("twitter", re.compile(r"https?://(?:www\.)?(?:twitter\.com|x\.com)/[A-Za-z0-9_.-]+", re.IGNORECASE)),
)
MESSENGER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram", re.compile(r"https?://(?:t\.me|telegram\.me)/(?:s/)?[A-Za-z0-9_+.-]{3,}", re.IGNORECASE)),
    ("whatsapp", re.compile(r"https?://(?:wa\.me/[0-9]+|api\.whatsapp\.com/send\?[^\s\"'<>]+)", re.IGNORECASE)),
    ("viber", re.compile(r"(?:https?://(?:invite\.)?viber\.com/[^\s\"'<>]+|viber://chat\?[^\s\"'<>]+)", re.IGNORECASE)),
    ("max", re.compile(r"https?://(?:www\.)?max\.ru/[A-Za-z0-9_.-]+", re.IGNORECASE)),
)
IMAGE_NOISE_RE = re.compile(
    r"(?:mc\.yandex|doubleclick|facebook\.com/tr|google-analytics|pixel|spacer|blank|1x1|favicon|sprite|arrow|chevron)",
    re.IGNORECASE,
)
DOC_EXT_RE = re.compile(r"\.(pdf|docx?|xlsx?|pptx?)(?:\?|$)", re.IGNORECASE)
VIDEO_URL_RE = re.compile(
    r"(?:youtube\.com/embed/|youtu\.be/|rutube\.ru/play/embed/|vk\.com/video_ext|vkvideo\.ru|vimeo\.com/video/|dzen\.ru/embed/)",
    re.IGNORECASE,
)
CALC_RE = re.compile(r"(?:calc|kalkul|калькулятор|расч[её]т стоимост|рассчитать)", re.IGNORECASE)
QUIZ_RE = re.compile(r"(?:quiz|marquiz|квиз|пройдите тест|подбор)", re.IGNORECASE)
LANG_CODES = frozenset({"ru", "en", "zh", "cn", "tr", "de", "fr", "es", "it", "uz", "kz", "kk", "by", "be", "uk", "ar", "ja", "ko"})
LANG_PATH_RE = re.compile(r"^/([a-z]{2})(?:-[a-z]{2})?(?:/|$)", re.IGNORECASE)
LANG_TEXT_MAP = {
    "en": "en",
    "eng": "en",
    "english": "en",
    "ru": "ru",
    "rus": "ru",
    "рус": "ru",
    "русский": "ru",
    "zh": "zh",
    "cn": "zh",
    "中文": "zh",
    "汉语": "zh",
    "tr": "tr",
    "türkçe": "tr",
    "de": "de",
    "deutsch": "de",
    "fr": "fr",
    "es": "es",
    "kz": "kk",
    "қаз": "kk",
    "uz": "uz",
}


def normalize_url(url: str) -> str:
    """Ensure a URL has a scheme and no fragment, keeping the path and query intact."""
    raw = url.strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    parts = urlsplit(raw)
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def _same_host(a: str, b: str) -> bool:
    ha = urlsplit(a).netloc.lower().removeprefix("www.")
    hb = urlsplit(b).netloc.lower().removeprefix("www.")
    return bool(ha and ha == hb)


def valid_inn(value: str) -> bool:
    """Validate a Russian INN (10 digits for legal entities, 12 digits for sole proprietors)."""
    digits = re.sub(r"\D", "", value)
    if len(digits) == 10:
        weights = (2, 4, 10, 3, 5, 9, 4, 6, 8)
        check = sum(int(d) * w for d, w in zip(digits[:9], weights, strict=True)) % 11 % 10
        return check == int(digits[9])
    if len(digits) == 12:
        w1 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        w2 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        c1 = sum(int(d) * w for d, w in zip(digits[:10], w1, strict=True)) % 11 % 10
        c2 = sum(int(d) * w for d, w in zip(digits[:11], w2, strict=True)) % 11 % 10
        return c1 == int(digits[10]) and c2 == int(digits[11])
    return False


def is_excluded_url(url: str, anchor_text: str = "") -> bool:
    """Return True for blogs, news, pagination, auth/cart pages, and non-HTML assets."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        return True
    path = parts.path or "/"
    if EXCLUDED_EXT_RE.search(path):
        return True
    if path.lower().endswith(".pdf") and not PRICE_RE.search(f"{path} {anchor_text}"):
        return True
    if EXCLUDED_PATH_RE.search(path):
        return True
    if re.search(r"(?:^|&)(?:page|p|sort|order|filter|utm_|yclid|gclid)=", parts.query, re.IGNORECASE):
        return True
    return bool(anchor_text and EXCLUDED_TEXT_RE.search(anchor_text))


class _LinkAndMetaParser(HTMLParser):
    """Lightweight stdlib HTML parser that tracks header/nav/footer zones, links, JSON-LD, and tables."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.zone_stack: list[tuple[str, str]] = []
        self.links: list[dict] = []
        self._current_link: dict | None = None
        self.json_ld: list[str] = []
        self._in_json_ld = False
        self._json_ld_buf: list[str] = []
        self.og_site_name: str | None = None
        self.og_image: str | None = None
        self.alternates: list[dict] = []
        self.images: list[dict] = []
        self.videos: list[str] = []
        self.forms_count: int = 0
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._current_table: list[list[str]] = []
        self._current_row: list[str] | None = None
        self._current_cell: list[str] | None = None

    def _zone(self) -> str:
        for _tag, zone in reversed(self.zone_stack):
            if zone in {"header", "nav", "footer"}:
                return zone
        return "body"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        role = attr_map.get("role", "").lower()
        cls_id = f"{attr_map.get('class', '')} {attr_map.get('id', '')}".lower()
        if tag in {"header", "nav", "footer"}:
            self.zone_stack.append((tag, tag))
        elif tag in {"div", "section", "ul"} and (
            role in {"navigation", "banner"} or re.search(r"\b(?:header|navbar|main-menu|top-menu|nav-menu)\b", cls_id)
        ):
            self.zone_stack.append((tag, "nav"))
        elif tag in {"div", "section"} and (role == "contentinfo" or re.search(r"\bfooter\b", cls_id)):
            self.zone_stack.append((tag, "footer"))
        elif self.zone_stack and tag in {"div", "section", "ul"}:
            # Track nested container tags so closing `</div>` pops only the matching level
            self.zone_stack.append((tag, self.zone_stack[-1][1]))
        elif tag == "a" and attr_map.get("href"):
            fallback = (attr_map.get("aria-label") or attr_map.get("title") or "").strip()
            self._current_link = {"href": attr_map["href"].strip(), "text": [], "fallback": fallback, "zone": self._zone()}
        elif tag == "script" and "ld+json" in attr_map.get("type", "").lower():
            self._in_json_ld = True
            self._json_ld_buf = []
        elif tag == "meta":
            prop = attr_map.get("property", "").lower() or attr_map.get("name", "").lower()
            if prop == "og:site_name" and attr_map.get("content"):
                self.og_site_name = attr_map["content"].strip()
            elif prop == "og:image" and attr_map.get("content"):
                self.og_image = attr_map["content"].strip()
        elif tag == "link" and "alternate" in attr_map.get("rel", "").lower() and attr_map.get("hreflang") and attr_map.get("href"):
            self.alternates.append({"lang": attr_map["hreflang"].strip().lower(), "href": attr_map["href"].strip()})
        elif tag == "img":
            src = (
                attr_map.get("src")
                or attr_map.get("data-lazy-src")
                or attr_map.get("data-src")
                or attr_map.get("data-original")
                or ""
            ).strip()
            if src and not src.startswith("data:"):
                self.images.append(
                    {
                        "src": src,
                        "alt": (attr_map.get("alt") or attr_map.get("title") or "").strip(),
                        "cls_id": cls_id,
                        "zone": self._zone(),
                    }
                )
        elif tag in {"iframe", "video", "source"}:
            src = (attr_map.get("src") or attr_map.get("data-src") or "").strip()
            if src and (VIDEO_URL_RE.search(src) or tag in {"video", "source"}):
                self.videos.append(src)
        elif tag == "form":
            self.forms_count += 1
        elif tag == "table":
            self._in_table = True
            self._current_table = []
        elif tag == "tr" and self._in_table:
            self._current_row = []
        elif tag in {"td", "th"} and self._current_row is not None:
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.zone_stack and self.zone_stack[-1][0] == tag:
            self.zone_stack.pop()
        elif tag == "a" and self._current_link is not None:
            text = re.sub(r"\s+", " ", "".join(self._current_link["text"])).strip() or self._current_link["fallback"]
            self.links.append({"href": self._current_link["href"], "text": text, "zone": self._current_link["zone"]})
            self._current_link = None
        elif tag == "script" and self._in_json_ld:
            raw = "".join(self._json_ld_buf).strip()
            if raw:
                self.json_ld.append(raw)
            self._in_json_ld = False
            self._json_ld_buf = []
        elif tag in {"td", "th"} and self._current_cell is not None and self._current_row is not None:
            cell = re.sub(r"\s+", " ", "".join(self._current_cell)).strip()
            self._current_row.append(cell)
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None:
            if any(self._current_row):
                self._current_table.append(self._current_row)
            self._current_row = None
        elif tag == "table" and self._in_table:
            if self._current_table:
                self.tables.append(self._current_table)
            self._in_table = False
            self._current_table = []

    def handle_data(self, data: str) -> None:
        if self._current_link is not None:
            self._current_link["text"].append(data)
        if self._in_json_ld:
            self._json_ld_buf.append(data)
        if self._current_cell is not None:
            self._current_cell.append(data)


def _classify_section(url: str, text: str) -> str | None:
    haystack = f"{urlsplit(url).path} {text}"
    for kind, pattern in KEY_SECTION_PATTERNS:
        if pattern.search(haystack):
            return kind
    return None


def extract_site_links(homepage_url: str, html: str, *, markdown: str = "", max_menu: int = 16) -> dict:
    """Extract main menu links, key service/footer pages, price links, and service hub links from HTML + markdown."""
    base = normalize_url(homepage_url)
    parser = _LinkAndMetaParser()
    parser.feed(html or "")
    all_links = [*parser.links, *_extract_markdown_links(markdown)]

    menu_links: list[dict] = []
    key_links: dict[str, str] = {}
    price_links: list[str] = []
    service_hub_links: list[str] = []
    seen_menu: set[str] = {base}

    for item in all_links:
        href = item["href"]
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = normalize_url(urljoin(base + "/", href))
        if not resolved or not _same_host(base, resolved) or resolved == base:
            continue
        text = item["text"]
        if is_excluded_url(resolved, text):
            continue

        section = _classify_section(resolved, text)
        if section == "price" and resolved not in price_links:
            price_links.append(resolved)
        if section == "services" and resolved not in service_hub_links:
            service_hub_links.append(resolved)
        if section and section not in key_links and item["zone"] in {"header", "nav", "footer", "body"}:
            key_links[section] = resolved

        if item["zone"] in {"header", "nav"} and resolved not in seen_menu:
            path_depth = len([seg for seg in urlsplit(resolved).path.split("/") if seg])
            if path_depth <= 2 and len(menu_links) < max_menu:
                seen_menu.add(resolved)
                menu_links.append({"url": resolved, "text": text, "section": section})

    return {
        "menu_links": menu_links,
        "key_links": key_links,
        "price_links": price_links[:3],
        "service_hub_links": service_hub_links[:3],
    }


def extract_language_versions(homepage_url: str, html: str) -> list[dict]:
    """Extract links to alternate language versions from `hreflang` and header/footer language switchers."""
    base = normalize_url(homepage_url)
    base_host = urlsplit(base).netloc.lower().removeprefix("www.")
    parser = _LinkAndMetaParser()
    parser.feed(html or "")

    versions: list[dict] = []
    seen_urls: set[str] = {base}

    for alt in parser.alternates:
        lang = alt["lang"]
        if lang == "x-default":
            continue
        resolved = normalize_url(urljoin(base + "/", alt["href"]))
        if resolved and resolved not in seen_urls:
            seen_urls.add(resolved)
            versions.append({"lang": lang, "url": resolved})

    for item in parser.links:
        href = item["href"]
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = normalize_url(urljoin(base + "/", href))
        if not resolved or resolved in seen_urls:
            continue
        parts = urlsplit(resolved)
        host = parts.netloc.lower().removeprefix("www.")
        sub_prefix = host.split(".")[0] if host.endswith(f".{base_host}") else ""
        text_lang = LANG_TEXT_MAP.get(item["text"].strip().lower())
        path_m = LANG_PATH_RE.match(parts.path or "/")
        path_lang = path_m.group(1).lower() if path_m and path_m.group(1).lower() in LANG_CODES else None

        detected: str | None = None
        if sub_prefix in LANG_CODES:
            detected = sub_prefix
        elif text_lang and (host == base_host or host.endswith(f".{base_host}")):
            detected = text_lang
        elif path_lang and host == base_host and len([s for s in parts.path.split("/") if s]) == 1 and item["zone"] in {"header", "nav", "footer"}:
            detected = path_lang

        if detected:
            seen_urls.add(resolved)
            versions.append({"lang": detected, "url": resolved})

    return versions


def extract_link_snapshot(homepage_url: str, html: str, *, markdown: str = "", limit: int = 150) -> list[dict]:
    """Return a deduplicated snapshot of all internal links on a page (HTML + markdown) for one-shot LLM triage."""
    base = normalize_url(homepage_url)
    parser = _LinkAndMetaParser()
    parser.feed(html or "")
    all_links = [*parser.links, *_extract_markdown_links(markdown)]
    snapshot: list[dict] = []
    seen: set[str] = {base}
    for item in all_links:
        href = item["href"]
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = normalize_url(urljoin(base + "/", href))
        if not resolved or resolved in seen or not _same_host(base, resolved):
            continue
        if EXCLUDED_EXT_RE.search(urlsplit(resolved).path):
            continue
        seen.add(resolved)
        snapshot.append({"url": resolved, "text": item["text"][:120], "zone": item["zone"]})
        if len(snapshot) >= limit:
            break
    return snapshot


def extract_media(pages: list[dict], *, limit_per_bucket: int = 30) -> dict:
    """Extract logo, og:image, and categorized image URLs (certificates, cases, team, company, services, other)."""
    logo: str | None = None
    og_image: str | None = None
    buckets: dict[str, list[dict]] = {
        "certificates": [],
        "cases": [],
        "team": [],
        "company": [],
        "services": [],
        "other": [],
    }
    seen_urls: set[str] = set()

    for page in pages:
        page_url = normalize_url(str(page.get("url") or ""))
        role = str(page.get("role") or "other")
        html = str(page.get("html") or "")
        if not html or not page_url:
            continue
        parser = _LinkAndMetaParser()
        parser.feed(html)
        if not og_image and parser.og_image:
            og_image = urljoin(page_url + "/", parser.og_image)

        for img in parser.images:
            resolved = urljoin(page_url + "/", img["src"])
            if not resolved.startswith(("http://", "https://")) or IMAGE_NOISE_RE.search(resolved):
                continue
            haystack = f"{resolved} {img['alt']} {img['cls_id']}".lower()
            if not logo and ("logo" in haystack or "лого" in haystack):
                logo = resolved
            if resolved in seen_urls:
                continue
            seen_urls.add(resolved)

            if role == "licenses" or any(k in haystack for k in ("cert", "sertif", "licen", "сертификат", "лиценз", "допуск", "благодар")):
                bucket = "certificates"
            elif role == "cases" or any(k in haystack for k in ("case", "portfolio", "project", "кейс", "проект")):
                bucket = "cases"
            elif role == "team" or any(k in haystack for k in ("team", "staff", "director", "команд", "сотрудник")):
                bucket = "team"
            elif role in {"about", "home", "reviews", "clients"}:
                bucket = "company"
            elif role in {"service", "services", "price"}:
                bucket = "services"
            else:
                bucket = "other"

            if len(buckets[bucket]) < limit_per_bucket:
                buckets[bucket].append({"url": resolved, "alt": img["alt"] or None, "page_url": page_url})

    return {"logo": logo, "og_image": og_image, **buckets}


def _classify_doc_kind(url: str, title: str) -> str:
    haystack = f"{url} {title}".lower()
    if PRICE_RE.search(haystack):
        return "price"
    if any(k in haystack for k in ("present", "презентац", "каталог", "буклет", "кп")):
        return "presentation"
    if any(k in haystack for k in ("rekvizit", "карточк", "реквизит", "устав")):
        return "requisites"
    if any(k in haystack for k in ("dogovor", "contract", "оферт", "договор")):
        return "contract"
    if any(k in haystack for k in ("cert", "sertif", "licen", "сертификат", "лиценз", "допуск")):
        return "certificate"
    return "other"


def extract_documents_and_interactive(pages: list[dict], *, limit: int = 40) -> dict:
    """Extract downloadable documents (PDF/DOCX/XLSX), embedded videos, and interactive widgets from pages."""
    documents: list[dict] = []
    seen_docs: set[str] = set()
    videos: list[dict] = []
    seen_videos: set[str] = set()
    calculator_urls: list[str] = []
    has_quiz = False
    forms_count = 0

    for page in pages:
        page_url = normalize_url(str(page.get("url") or ""))
        html = str(page.get("html") or "")
        if not html or not page_url:
            continue
        parser = _LinkAndMetaParser()
        parser.feed(html)
        forms_count += parser.forms_count
        if QUIZ_RE.search(html):
            has_quiz = True
        if CALC_RE.search(page_url) and page_url not in calculator_urls:
            calculator_urls.append(page_url)

        for item in parser.links:
            href = item["href"]
            if href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            resolved = normalize_url(urljoin(page_url + "/", href))
            if not resolved:
                continue
            if CALC_RE.search(f"{resolved} {item['text']}") and resolved not in calculator_urls:
                calculator_urls.append(resolved)
            m = DOC_EXT_RE.search(resolved)
            if m and resolved not in seen_docs and len(documents) < limit:
                seen_docs.add(resolved)
                title = item["text"] or urlsplit(resolved).path.rsplit("/", 1)[-1]
                documents.append(
                    {
                        "url": resolved,
                        "title": title[:160],
                        "ext": m.group(1).lower(),
                        "kind": _classify_doc_kind(resolved, title),
                        "page_url": page_url,
                    }
                )

        for raw_vid in parser.videos:
            resolved = urljoin(page_url + "/", raw_vid)
            if resolved.startswith(("http://", "https://")) and resolved not in seen_videos and len(videos) < limit:
                seen_videos.add(resolved)
                videos.append({"url": resolved, "page_url": page_url})

    return {
        "documents": documents,
        "videos": videos,
        "interactive": {
            "has_calculator": bool(calculator_urls),
            "calculator_urls": calculator_urls[:10],
            "has_quiz": has_quiz,
            "forms_count": forms_count,
        },
    }


MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]{0,140})\]\(([^)\s]+)\)")


def _extract_markdown_links(markdown: str) -> list[dict]:
    """Extract links from markdown (`[text](url)`), which is never truncated by 200KB of inline CSS/JS."""
    if not markdown:
        return []
    return [
        {"href": href.strip(), "text": re.sub(r"\s+", " ", text).strip(), "zone": "body"}
        for text, href in MD_LINK_RE.findall(markdown)
    ]


def extract_page_content_images(page_url: str, html: str, *, markdown: str = "", limit: int = 15) -> list[dict]:
    """Extract graphical asset links strictly from the content zone (`body`) and markdown fallback."""
    base = normalize_url(page_url)
    if (not html and not markdown) or not base:
        return []
    images: list[dict] = []
    seen: set[str] = set()
    if html:
        parser = _LinkAndMetaParser()
        parser.feed(html)
        for img in parser.images:
            if img["zone"] != "body":
                continue
            resolved = urljoin(base + "/", img["src"])
            if not resolved.startswith(("http://", "https://")) or resolved in seen:
                continue
            if IMAGE_NOISE_RE.search(resolved):
                continue
            haystack = f"{resolved} {img['alt']} {img['cls_id']}".lower()
            if "logo" in haystack or "лого" in haystack:
                continue
            seen.add(resolved)
            images.append({"url": resolved, "alt": img["alt"] or None})
            if len(images) >= limit:
                return images
    if markdown and len(images) < limit:
        for alt, raw_url in MD_IMAGE_RE.findall(markdown):
            resolved = raw_url.strip()
            if resolved in seen or IMAGE_NOISE_RE.search(resolved):
                continue
            haystack = f"{resolved} {alt}".lower()
            if "logo" in haystack or "лого" in haystack:
                continue
            seen.add(resolved)
            images.append({"url": resolved, "alt": alt.strip() or None})
            if len(images) >= limit:
                break
    return images


def _looks_programmatic_geo(url: str) -> bool:
    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return bool(GEO_SUFFIX_RE.search(slug))


def select_service_links(
    base_url: str,
    html: str,
    *,
    markdown: str = "",
    existing_urls: set[str] | None = None,
    max_services: int = 20,
    programmatic_threshold: int = 6,
) -> list[str]:
    """Select up to `max_services` core service URLs, preferring depth-1 pages and dropping programmatic SEO clusters."""
    base = normalize_url(base_url)
    skip = {normalize_url(u) for u in (existing_urls or set())}
    skip.add(base)
    parser = _LinkAndMetaParser()
    parser.feed(html or "")
    all_links = [*parser.links, *_extract_markdown_links(markdown)]

    depth1: list[str] = []
    deeper: list[tuple[str, str]] = []
    seen: set[str] = set()
    prefix_totals: dict[str, int] = {}
    for item in all_links:
        href = item["href"]
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = normalize_url(urljoin(base + "/", href))
        if not resolved or resolved in skip or resolved in seen or not _same_host(base, resolved):
            continue
        text = item["text"]
        if is_excluded_url(resolved, text):
            continue
        if _looks_programmatic_geo(resolved):
            continue
        path_parts = [seg for seg in urlsplit(resolved).path.split("/") if seg]
        if not path_parts or len(path_parts) > 3:
            continue
        section = _classify_section(resolved, text)
        if section in {"contacts", "about", "team", "faq", "requisites", "policy", "reviews", "cases", "clients", "delivery", "licenses"}:
            continue
        seen.add(resolved)
        if len(path_parts) == 1:
            depth1.append(resolved)
        else:
            prefix_totals[path_parts[0]] = prefix_totals.get(path_parts[0], 0) + 1
            if not text or len(text) < 3:
                continue
            deeper.append((path_parts[0], resolved))

    # Any depth-2+ prefix with >= `programmatic_threshold` child links on a homepage is a programmatic SEO cluster
    # (e.g. `/kontejnernye-perevozki/elektrokarnizy`, `.../khalaty`, ...): drop it unless we are on a `/uslugi` hub.
    base_parts = [seg for seg in urlsplit(base).path.split("/") if seg]
    hub_prefix = base_parts[0] if len(base_parts) == 1 else None
    selected: list[str] = list(depth1[:max_services])
    for prefix, candidate in deeper:
        if len(selected) >= max_services:
            break
        is_dedicated_hub = bool(hub_prefix and prefix == hub_prefix)
        if not is_dedicated_hub and prefix_totals.get(prefix, 0) >= programmatic_threshold:
            continue
        selected.append(candidate)
    return selected


def extract_json_ld(html: str) -> list[dict]:
    """Parse all valid JSON-LD objects from `<script type='application/ld+json'>` blocks."""
    parser = _LinkAndMetaParser()
    parser.feed(html or "")
    objects: list[dict] = []
    for raw in parser.json_ld:
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            if isinstance(parsed.get("@graph"), list):
                objects.extend(item for item in parsed["@graph"] if isinstance(item, dict))
            else:
                objects.append(parsed)
        elif isinstance(parsed, list):
            objects.extend(item for item in parsed if isinstance(item, dict))
    return objects


def extract_price_rows(html: str, source_url: str, *, markdown: str = "", is_price_page: bool = False, limit: int = 100) -> list[dict]:
    """Extract structured price rows from HTML tables and (on price pages) div-based markdown line pairs."""
    parser = _LinkAndMetaParser()
    parser.feed(html or "")
    rows: list[dict] = []
    seen_items: set[str] = set()
    for table in parser.tables:
        for row in table:
            if len(row) < 2:
                continue
            price_idx = next((idx for idx, cell in enumerate(row) if PRICE_CELL_RE.search(cell)), None)
            if price_idx is None:
                continue
            item = row[0] if price_idx != 0 else (row[1] if len(row) > 1 else "")
            if not item or len(item) < 2 or item in seen_items:
                continue
            seen_items.add(item)
            unit = row[price_idx - 1] if price_idx >= 2 else None
            rows.append(
                {
                    "category": None,
                    "item": item,
                    "price": row[price_idx],
                    "unit": unit if unit and unit != item else None,
                    "source_url": source_url,
                }
            )
            if len(rows) >= limit:
                return rows

    # Fallback for div-based price grids (common on Elementor/Tilda): consecutive non-empty lines where line[i+1] is a price
    if is_price_page and markdown and len(rows) < limit:
        clean_md = MD_IMAGE_RE.sub("", markdown)
        lines = [line.strip() for line in clean_md.splitlines() if line.strip() and not line.strip().startswith("#")]
        idx = 0
        while idx + 1 < len(lines) and len(rows) < limit:
            name_line, val_line = lines[idx], lines[idx + 1]
            if (
                2 <= len(name_line) <= 100
                and len(val_line) <= 120
                and not PRICE_CELL_RE.search(name_line)
                and (PRICE_CELL_RE.search(val_line) or "по запросу" in val_line.lower())
                and name_line not in seen_items
            ):
                seen_items.add(name_line)
                rows.append(
                    {
                        "category": None,
                        "item": name_line,
                        "price": val_line,
                        "unit": None,
                        "source_url": source_url,
                    }
                )
                idx += 2
                continue
            idx += 1
    return rows


def _normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        digits = "7" + digits[1:]
        return f"+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    return raw.strip()


def extract_anchors(pages: list[dict]) -> dict:
    """Extract deterministic company anchors (INN, OGRN, KPP, legal name, contacts, socials, JSON-LD) from pages."""
    inns: list[str] = []
    ogrns: list[str] = []
    kpps: list[str] = []
    legal_names: list[str] = []
    phones: list[str] = []
    emails: list[str] = []
    socials: dict[str, str] = {}
    messengers: dict[str, str] = {}
    json_ld_all: list[dict] = []
    price_rows: list[dict] = []
    company_name: str | None = None

    for page in pages:
        url = str(page.get("url") or "")
        html = str(page.get("html") or "")
        text = str(page.get("text") or "")
        markdown = str(page.get("markdown") or "")
        combined = "\n".join(part for part in (text, markdown, html) if part)

        if html:
            parser = _LinkAndMetaParser()
            parser.feed(html)
            if not company_name and parser.og_site_name:
                company_name = parser.og_site_name
            ld_objects = extract_json_ld(html)
            json_ld_all.extend(ld_objects)
            for obj in ld_objects:
                if (
                    not company_name
                    and obj.get("@type") in {"Organization", "LocalBusiness", "Corporation"}
                    and isinstance(obj.get("name"), str)
                    and obj["name"].strip()
                ):
                    company_name = obj["name"].strip()
            price_rows.extend(
                extract_price_rows(
                    html,
                    url,
                    markdown=markdown,
                    is_price_page=(page.get("role") == "price" or bool(PRICE_RE.search(url))),
                )
            )

        if not company_name and page.get("title"):
            company_name = str(page["title"]).split("|")[0].split("—")[0].split("-")[0].strip() or None

        for match in INN_RE.findall(combined):
            if valid_inn(match) and match not in inns:
                inns.append(match)
        for match in OGRN_RE.findall(combined):
            if len(match) in {13, 15} and match not in ogrns:
                ogrns.append(match)
        for match in KPP_RE.findall(combined):
            if match not in kpps:
                kpps.append(match)
        for match in LEGAL_NAME_RE.findall(text or markdown):
            cleaned = re.sub(r"\s+", " ", match).strip(" .,;:")
            if cleaned and cleaned not in legal_names:
                legal_names.append(cleaned)
        for match in PHONE_RE.findall(text or markdown or html):
            normalized = _normalize_phone(match)
            if normalized not in phones:
                phones.append(normalized)
        for match in EMAIL_RE.findall(combined):
            low = match.lower()
            if not low.endswith((".png", ".jpg", ".svg", ".webp")) and low not in emails:
                emails.append(low)
        for key, pattern in SOCIAL_PATTERNS:
            if key not in socials and (found := pattern.search(combined)):
                socials[key] = found.group(0).rstrip(".,;)\"'")
        for key, pattern in MESSENGER_PATTERNS:
            if key not in messengers and (found := pattern.search(combined)):
                messengers[key] = found.group(0).rstrip(".,;)\"'")

    return {
        "company_name": company_name,
        "inn": inns[0] if inns else None,
        "inns": inns,
        "ogrn": ogrns[0] if ogrns else None,
        "kpp": kpps[0] if kpps else None,
        "legal_name": legal_names[0] if legal_names else None,
        "phones": phones[:15],
        "emails": emails[:10],
        "socials": socials,
        "messengers": messengers,
        "json_ld": json_ld_all[:10],
        "price_rows": price_rows[:100],
    }
