"""Unit and contract tests for `profile`, `checko`, `yandex-maps`, `2gis`, `google-maps`, and site/map parsers."""

# ruff: noqa: RUF001 — Russian fixtures for company profile tests.
from __future__ import annotations

import json
import subprocess

import pytest

from rb_workflows import cli, tasks
from rb_workflows.document import document
from rb_workflows.flows import checko as checko_flow
from rb_workflows.flows import google_maps as gmaps_flow
from rb_workflows.flows import profile as profile_flow
from rb_workflows.flows import twogis as twogis_flow
from rb_workflows.flows import yandex_maps as ymaps_flow
from rb_workflows.profile_maps import extract_coordinates, parse_map_document
from rb_workflows.profile_md import render_profile_markdown
from rb_workflows.profile_site import (
    extract_anchors,
    extract_documents_and_interactive,
    extract_language_versions,
    extract_link_snapshot,
    extract_media,
    extract_page_content_images,
    extract_site_links,
    is_excluded_url,
    select_service_links,
    valid_inn,
)

HOMEPAGE_HTML = """
<html>
<head>
  <title>РемСтрой — Ремонт квартир под ключ</title>
  <meta property="og:site_name" content="РемСтрой" />
  <script type="application/ld+json">
    {"@type": "LocalBusiness", "name": "РемСтрой", "telephone": "+7 495 123-45-67"}
  </script>
</head>
<body>
  <header>
    <nav>
      <a href="/uslugi">Услуги</a>
      <a href="/price">Цены и прайс</a>
      <a href="/about">О компании</a>
      <a href="/contacts">Контакты</a>
      <a href="/blog">Блог</a>
      <a href="/news">Новости</a>
      <a href="/login">Войти</a>
    </nav>
  </header>
  <main>
    <h1>Ремонт квартир под ключ в Москве</h1>
  </main>
  <footer>
    <a href="/requisites">Реквизиты</a>
    <a href="/privacy-policy">Политика конфиденциальности</a>
    <a href="https://t.me/remstroy_msk">Telegram</a>
    <a href="https://vk.com/remstroy_msk">VK</a>
    <p>ООО «РемСтрой» ИНН 7707083893 ОГРН 1027700132195 КПП 773601001</p>
    <p>Тел: +7 (495) 123-45-67, info@remstroy.ru</p>
  </footer>
</body>
</html>
"""

SERVICES_HTML = """
<html><body>
  <main>
    <a href="/uslugi/remont-kvartir">Ремонт квартир</a>
    <a href="/uslugi/remont-vannoy">Ремонт ванной</a>
    <a href="/uslugi/dizayn-proekt">Дизайн-проект</a>
    <a href="/uslugi/remont-kvartir-khimki">Ремонт квартир в Химках</a>
    <a href="/uslugi/remont-kvartir-moskva">Ремонт квартир в Москве</a>
    <a href="/blog/kak-vybrat-plitku">Как выбрать плитку</a>
    <a href="/contacts">Контакты</a>
  </main>
</body></html>
"""

PRICE_HTML = """
<html><body>
  <table>
    <tr><th>Услуга</th><th>Ед.</th><th>Цена</th></tr>
    <tr><td>Косметический ремонт</td><td>м²</td><td>от 6 500 ₽</td></tr>
    <tr><td>Капитальный ремонт</td><td>м²</td><td>от 12 000 ₽</td></tr>
  </table>
</body></html>
"""

CHECKO_TEXT = """
ООО «РЕМСТРОЙ»
Статус: Действующая организация
Дата регистрации: 12.05.2016
ИНН: 7707083893
ОГРН: 1027700132195
КПП: 773601001
Генеральный директор: Петров Алексей Сергеевич
Юридический адрес: 117312, г. Москва, ул. Вавилова, д. 19
Основной вид деятельности: 43.39 Производство прочих отделочных и завершающих работ
Уставный капитал: 100 000 руб.
Среднесписочная численность: 24
Выручка за 2025: 85 млн руб.
Чистая прибыль за 2025: 12 млн руб.
"""

MAP_HTML = """
<html>
<head>
  <title>РемСтрой — Яндекс Карты</title>
  <script type="application/ld+json">
    {
      "@type": "HomeAndConstructionBusiness",
      "name": "РемСтрой",
      "aggregateRating": {"ratingValue": "4.9", "reviewCount": 87},
      "address": {"addressLocality": "Москва", "streetAddress": "ул. Вавилова, 19"},
      "telephone": "+7 495 123-45-67",
      "openingHours": "Пн-Сб 09:00-20:00",
      "review": [
        {"author": {"name": "Анна"}, "reviewRating": {"ratingValue": 5}, "datePublished": "2026-01-15", "reviewBody": "Отличный ремонт, уложились в срок и смету."}
      ]
    }
  </script>
</head>
<body>РемСтрой — рейтинг 4.9, 87 отзывов.</body>
</html>
"""


def test_site_link_selection_excludes_blog_and_programmatic_geo() -> None:
    links = extract_site_links("https://remstroy.ru", HOMEPAGE_HTML)
    menu_urls = [item["url"] for item in links["menu_links"]]
    assert "https://remstroy.ru/uslugi" in menu_urls
    assert "https://remstroy.ru/price" in menu_urls
    assert "https://remstroy.ru/blog" not in menu_urls
    assert "https://remstroy.ru/news" not in menu_urls
    assert "https://remstroy.ru/login" not in menu_urls
    assert links["price_links"] == ["https://remstroy.ru/price"]
    assert links["key_links"]["requisites"] == "https://remstroy.ru/requisites"
    assert links["key_links"]["policy"] == "https://remstroy.ru/privacy-policy"

    services = select_service_links(
        "https://remstroy.ru/uslugi",
        SERVICES_HTML,
        existing_urls={"https://remstroy.ru/contacts"},
        max_services=20,
    )
    assert services == [
        "https://remstroy.ru/uslugi/remont-kvartir",
        "https://remstroy.ru/uslugi/remont-vannoy",
        "https://remstroy.ru/uslugi/dizayn-proekt",
    ]
    assert is_excluded_url("https://remstroy.ru/blog/post-1")
    assert is_excluded_url("https://remstroy.ru/uslugi?page=2")
    assert not is_excluded_url("https://remstroy.ru/files/price-2026.pdf", "Скачать прайс")


def test_anchors_inn_validation_and_price_tables() -> None:
    assert valid_inn("7707083893")
    assert not valid_inn("7707083890")
    pages = [
        {"url": "https://remstroy.ru", "title": "РемСтрой", "html": HOMEPAGE_HTML, "text": "ООО «РемСтрой» ИНН 7707083893 ОГРН 1027700132195 КПП 773601001 +7 (495) 123-45-67 info@remstroy.ru"},
        {"url": "https://remstroy.ru/price", "title": "Цены", "html": PRICE_HTML, "text": ""},
    ]
    anchors = extract_anchors(pages)
    assert anchors["company_name"] == "РемСтрой"
    assert anchors["inn"] == "7707083893"
    assert anchors["ogrn"] == "1027700132195"
    assert anchors["kpp"] == "773601001"
    assert "+7 (495) 123-45-67" in anchors["phones"]
    assert "info@remstroy.ru" in anchors["emails"]
    assert anchors["messengers"]["telegram"] == "https://t.me/remstroy_msk"
    assert anchors["socials"]["vk"] == "https://vk.com/remstroy_msk"
    assert len(anchors["price_rows"]) == 2
    assert anchors["price_rows"][0]["item"] == "Косметический ремонт"


def test_media_and_link_snapshot_extraction() -> None:
    html = """
    <html>
      <head><meta property="og:image" content="/img/og.jpg" /></head>
      <body>
        <div class="header">
          <img class="site-logo" src="/img/logo.svg" alt="РемСтрой логотип" />
          <a href="/chavo">Частые вопросы</a>
          <a href="/nashi-litsa">Команда</a>
        </div>
        <img src="/img/cert-sro.jpg" alt="Сертификат СРО" />
        <img src="https://mc.yandex.ru/watch/12345" alt="" />
      </body>
    </html>
    """
    snap = extract_link_snapshot("https://remstroy.ru", html)
    assert [x["url"] for x in snap] == ["https://remstroy.ru/chavo", "https://remstroy.ru/nashi-litsa"]

    media = extract_media([{"url": "https://remstroy.ru", "role": "home", "html": html}])
    assert media["logo"] == "https://remstroy.ru/img/logo.svg"
    assert media["og_image"] == "https://remstroy.ru/img/og.jpg"
    assert any(img["url"] == "https://remstroy.ru/img/cert-sro.jpg" for img in media["certificates"])
    assert not any("mc.yandex.ru" in img["url"] for bucket in ("certificates", "cases", "team", "company", "services", "other") for img in media[bucket])

    svc_html = """
    <html><body>
      <div class="header"><div class="inner"><img src="/img/header-logo.png" alt="Logo" /></div></div>
      <div class="content">
        <img src="/img/avia-cargo.jpg" alt="Авиадоставка грузов" />
        <img src="/img/avia-scheme.png" alt="Схема доставки" />
        <img src="https://mc.yandex.ru/watch/1" alt="" />
      </div>
      <div class="footer"><img src="/img/footer-badge.png" alt="Badge" /></div>
    </body></html>
    """
    content_imgs = extract_page_content_images("https://remstroy.ru/avia", svc_html)
    assert content_imgs == [
        {"url": "https://remstroy.ru/img/avia-cargo.jpg", "alt": "Авиадоставка грузов"},
        {"url": "https://remstroy.ru/img/avia-scheme.png", "alt": "Схема доставки"},
    ]


def test_checko_and_map_parsers() -> None:
    doc = document("https://checko.ru/company/remstroy", source="spider", ok=True, text=CHECKO_TEXT, title="ООО «РЕМСТРОЙ» — Checko")
    legal = checko_flow.parse_checko_document("https://checko.ru/company/remstroy", doc)
    assert legal["inn"] == "7707083893"
    assert legal["ogrn"] == "1027700132195"
    assert legal["director"] == "Петров Алексей Сергеевич"
    assert legal["employees"] == 24
    assert legal["financials"][0]["revenue"] == "85 млн руб."

    map_doc = document("https://yandex.ru/maps/org/remstroy/123/", source="spider", ok=True, html=MAP_HTML, text="РемСтрой рейтинг 4.9")
    card = parse_map_document("yandex_maps", "https://yandex.ru/maps/org/remstroy/123/", map_doc)
    assert card["name"] == "РемСтрой"
    assert card["rating"] == 4.9
    assert card["reviews_count"] == 87
    assert card["address"] == "Москва, ул. Вавилова, 19"
    assert len(card["reviews"]) == 1

    assert extract_coordinates("https://yandex.ru/maps/org/x/1/?ll=37.705288%2C55.755864") == {"lat": 55.755864, "lon": 37.705288}
    assert extract_coordinates("https://www.google.com/maps/place/Test/@55.751244,37.618423,17z") == {"lat": 55.751244, "lon": 37.618423}
    assert extract_coordinates("https://2gis.ru/moscow/firm/1", '{"coordinates":[37.6173,55.7558]}') == {"lat": 55.7558, "lon": 37.6173}
    ym_hours_doc = document(
        "https://yandex.ru/maps/org/x/1/",
        source="spider",
        ok=True,
        text="Время работы Закрыто до 09:00 График Исправить неточность Как добраться Авиамоторная 1,2 км",
    )
    ym_parsed = parse_map_document("yandex_maps", "https://yandex.ru/maps/org/x/1/", ym_hours_doc)
    assert ym_parsed["working_hours"] == "Время работы Закрыто до 09:00"


@pytest.mark.asyncio
async def test_checko_workflow_resolves_by_inn(monkeypatch) -> None:
    async def fake_serp(query: str, **_kwargs) -> dict:
        assert "7707083893" in query
        return {"ok": True, "results": [{"url": "https://checko.ru/company/remstroy-123"}], "cost": 0.05}

    async def fake_web_fetch(urls: list[str], **_kwargs) -> dict:
        return {
            "ok": True,
            "budget_spent_usd": 0.0,
            "documents": [document(urls[0], source="spider", ok=True, text=CHECKO_TEXT, title="ООО «РЕМСТРОЙ» — Checko")],
        }

    monkeypatch.setattr(checko_flow, "serp_impl", fake_serp)
    monkeypatch.setattr(checko_flow, "web_fetch", fake_web_fetch)

    res = await checko_flow.checko(inn="7707083893")
    assert res["ok"] is True
    assert res["url"] == "https://checko.ru/company/remstroy-123"
    assert res["legal"]["inn"] == "7707083893"
    assert res["cost_rub"] == 0.05


@pytest.mark.asyncio
async def test_maps_workflows_return_normalized_cards(monkeypatch) -> None:
    async def fake_web_fetch(urls: list[str], **_kwargs) -> dict:
        return {
            "ok": True,
            "budget_spent_usd": 0.001,
            "documents": [document(urls[0], source="firecrawl", ok=True, html=MAP_HTML, text="РемСтрой 4.9")],
        }

    monkeypatch.setattr(ymaps_flow, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(twogis_flow, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(gmaps_flow, "web_fetch", fake_web_fetch)

    ym = await ymaps_flow.yandex_maps("https://yandex.ru/maps/org/remstroy/123/")
    dg = await twogis_flow.twogis("https://2gis.ru/moscow/firm/123")
    gm = await gmaps_flow.google_maps("https://www.google.com/maps/place/RemStroy")
    assert (ym["ok"], ym["platform"], ym["card"]["rating"]) == (True, "yandex_maps", 4.9)
    assert (dg["ok"], dg["platform"], dg["card"]["rating"]) == (True, "2gis", 4.9)
    assert (gm["ok"], gm["platform"], gm["card"]["rating"]) == (True, "google_maps", 4.9)


@pytest.mark.asyncio
async def test_profile_full_pipeline_with_discovery_and_llm(monkeypatch) -> None:
    pages_by_url = {
        "https://remstroy.ru/": document("https://remstroy.ru/", source="spider", ok=True, html=HOMEPAGE_HTML, text="ООО «РемСтрой» ИНН 7707083893 ОГРН 1027700132195", title="РемСтрой", description="Ремонт квартир"),
        "https://remstroy.ru/uslugi": document("https://remstroy.ru/uslugi", source="spider", ok=True, html=SERVICES_HTML, text="Услуги ремонта", title="Услуги"),
        "https://remstroy.ru/price": document("https://remstroy.ru/price", source="spider", ok=True, html=PRICE_HTML, text="Прайс-лист", title="Цены"),
        "https://remstroy.ru/uslugi/remont-kvartir": document("https://remstroy.ru/uslugi/remont-kvartir", source="spider", ok=True, text="Ремонт квартир от 6500 руб. Этапы: замер, смета, ремонт.", title="Ремонт квартир", h1="Ремонт квартир"),
        "https://checko.ru/company/remstroy-123": document("https://checko.ru/company/remstroy-123", source="spider", ok=True, text=CHECKO_TEXT, title="ООО «РЕМСТРОЙ» — Checko"),
        "https://yandex.ru/maps/org/remstroy/123/": document("https://yandex.ru/maps/org/remstroy/123/", source="firecrawl", ok=True, html=MAP_HTML, text="РемСтрой"),
    }

    async def fake_web_fetch(urls: list[str], **_kwargs) -> dict:
        docs = [
            pages_by_url.get(u, document(u, source="spider", ok=True, text=f"Страница {u}", title=u))
            for u in urls
        ]
        return {"ok": True, "budget_spent_usd": 0.0, "documents": docs}

    async def fake_serp(query: str, **_kwargs) -> dict:
        if "checko.ru" in query:
            return {"ok": True, "results": [{"url": "https://checko.ru/company/remstroy-123"}], "cost": 0.02}
        if "yandex.ru/maps" in query:
            return {"ok": True, "results": [{"url": "https://yandex.ru/maps/org/remstroy/123/"}], "cost": 0.02}
        return {"ok": False, "results": [], "reason": "empty", "cost": 0.02}

    llm_payload = {
        "ok": True,
        "cost_total": 0.015,
        "data": {
            "company": {"name": "РемСтрой", "short_description": "Ремонт квартир под ключ", "usps": ["Фиксированная смета"]},
            "legal": {"short_name": "ООО «РЕМСТРОЙ»", "inn": "7707083893", "status": "Действующая организация"},
            "offerings": {
                "categories": ["Ремонт квартир"],
                "services": [{"name": "Ремонт квартир", "url": "https://remstroy.ru/uslugi/remont-kvartir", "stages": ["Замер", "Смета", "Ремонт"]}],
                "price_list": [{"category": "Ремонт", "item": "Косметический ремонт", "price": "от 6 500 ₽", "unit": "м²"}],
            },
            "contacts": {"phones": ["+7 (495) 123-45-67"], "emails": ["info@remstroy.ru"], "addresses": [], "messengers": {}, "socials": {}},
            "reputation": {"summary": {"pros": ["Укладываются в срок"], "cons": []}},
            "conflicts": [],
            "gaps": ["Карточка 2ГИС не найдена"],
        },
    }

    triage_payload = {
        "ok": True,
        "cost_total": 0.002,
        "data": {
            "corporate": [
                {"role": "price", "url": "https://remstroy.ru/price"},
                {"role": "services", "url": "https://remstroy.ru/uslugi"},
            ],
            "core_services": ["https://remstroy.ru/uslugi/remont-kvartir"],
        },
    }

    def fake_subprocess_run(argv, *_args, **_kwargs):
        if "wf=profile-triage" in argv:
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=json.dumps(triage_payload, ensure_ascii=False), stderr="")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=json.dumps(llm_payload, ensure_ascii=False), stderr="")

    monkeypatch.setattr(profile_flow, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(checko_flow, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(ymaps_flow, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(profile_flow, "serp_impl", fake_serp)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    res = await profile_flow.profile("https://remstroy.ru", city="Москва")
    assert res["ok"] is True
    assert res["synthesized"] is True
    assert res["profile"]["company"]["name"] == "РемСтрой"
    assert res["profile"]["legal"]["inn"] == "7707083893"
    assert res["profile"]["offerings"]["services"][0]["stages"] == ["Замер", "Смета", "Ремонт"]
    assert res["profile"]["reputation"]["platforms"]["yandex_maps"]["rating"] == 4.9
    assert res["profile"]["reputation"]["summary"]["pros"] == ["Укладываются в срок"]
    assert res["cost"]["usd"] == 0.047
    assert res["cost"]["rub"] == 0.18
    md = render_profile_markdown(res)
    assert "# РемСтрой" in md
    assert "7707083893" in md
    assert "Ремонт квартир" in md


def test_documents_videos_interactive_and_context_packing() -> None:
    html = """
    <html><body>
      <a href="/files/price-2026.pdf">Скачать прайс-лист</a>
      <a href="/files/company-presentation.pdf">Презентация компании</a>
      <a href="/kalkulyator">Рассчитать стоимость</a>
      <iframe src="https://www.youtube.com/embed/abc123"></iframe>
      <form><input type="text" /></form>
      <div class="marquiz-widget">Пройдите тест</div>
    </body></html>
    """
    extras = extract_documents_and_interactive([{"url": "https://remstroy.ru", "html": html}])
    assert [d["kind"] for d in extras["documents"]] == ["price", "presentation"]
    assert extras["videos"] == [{"url": "https://www.youtube.com/embed/abc123", "page_url": "https://remstroy.ru/"}]
    assert extras["interactive"]["has_calculator"] is True
    assert extras["interactive"]["has_quiz"] is True
    assert extras["interactive"]["forms_count"] == 1

    lang_html = """
    <html>
      <head>
        <link rel="alternate" hreflang="en" href="https://remstroy.ru/en/" />
        <link rel="alternate" hreflang="x-default" href="https://remstroy.ru/" />
      </head>
      <body>
        <header>
          <a href="https://zh.remstroy.ru/">中文</a>
          <a href="/tr">TR</a>
        </header>
      </body>
    </html>
    """
    langs = extract_language_versions("https://remstroy.ru/", lang_html)
    assert langs == [
        {"lang": "en", "url": "https://remstroy.ru/en"},
        {"lang": "zh", "url": "https://zh.remstroy.ru/"},
        {"lang": "tr", "url": "https://remstroy.ru/tr"},
    ]

    big_bundle = {
        "hints": {"url": "https://remstroy.ru"},
        "checko": {"inn": "7707083893", "revenue": "2,5 млрд руб."},
        "maps": {"yandex-maps": [{"rating": 4.9}]},
        "mentions": [{"source": "hh.ru", "url": "https://hh.ru/employer/1"}],
        "site_anchors": {},
        "site_media": {},
        "documents": extras["documents"],
        "site_pages": [
            {"url": "https://remstroy.ru/", "role": "home", "text": "A" * 5000},
            *[{"url": f"https://remstroy.ru/s{i}", "role": "service", "text": "B" * 5000} for i in range(20)],
        ],
    }
    packed = profile_flow._pack_bundle_for_llm(big_bundle, max_chars=12_000)
    assert len(packed) <= 12_000
    assert "7707083893" in packed
    assert "hh.ru" in packed
    assert "s19" in packed


def test_profile_cli_submit_and_raw(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setenv("RB_WORKFLOWS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tasks, "spawn", lambda _task_id, _base: 99999)

    code = cli.main(["profile", "--url", "https://remstroy.ru", "--raw", "--no-discover", "--submit", "--json"])
    assert code == 0
    submitted = json.loads(capsys.readouterr().out)
    assert submitted["ok"] is True
    assert submitted["task_id"].startswith("local:profile:")
    assert submitted["kind"] == "profile"


def test_yandex_and_review_site_parsers() -> None:
    from rb_workflows.profile_maps import _extract_yandex_reviews, parse_review_site_document

    ym_text = (
        "115 отзывов По умолчанию Персонал · 78% положительный 30 отзывов Чистота · 11% отрицательный 21 отзыв "
        "Игорь Козырев Знаток города 13 уровня Подписаться 4 июля "
        "Отличная компания. Никаких задержек. Оформился менее чем за 30 минут. Посмотреть ответ организации "
        "БурАл Знаток города 10 уровня Подписаться 15 мая 2022 "
        "Парковка имеется, быстрое оформление документов, столовая нормальная. 6 1 "
        "Александр П Знаток города 23 уровня Подписаться 20 мая 2023 "
        "Нормальная парковка, асфальт, документы оформили без проволочек."
    )
    revs = _extract_yandex_reviews(ym_text)
    assert len(revs) == 3
    assert [r["author"] for r in revs] == ["Игорь Козырев", "БурАл", "Александр П"]
    assert "6 1" not in revs[1]["text"]

    zoon_doc = document(
        "https://zoon.ru/msk/org/",
        source="spider",
        ok=True,
        markdown="Рейтинг: 4.5\n- 5,0 **Марианна Перминова** 21 января 2026 Привезли оборудование быстро и без задержек.\n",
    )
    zoon_parsed = parse_review_site_document("zoon.ru", "https://zoon.ru/msk/org/", zoon_doc)
    assert len(zoon_parsed["reviews"]) == 1
    assert zoon_parsed["reviews"][0]["author"] == "Марианна Перминова"
    assert zoon_parsed["reviews"][0]["rating"] == 5.0

    dj_doc = document(
        "https://dreamjob.ru/employers/1",
        source="spider",
        ok=True,
        markdown="Что нравится?\n\nОтличный коллектив и ДМС.\n\nЧто можно улучшить?\n\nДобавить парковку.",
    )
    dj_parsed = parse_review_site_document("dreamjob.ru", "https://dreamjob.ru/employers/1", dj_doc)
    assert len(dj_parsed["reviews"]) == 1
    assert "Отличный коллектив" in dj_parsed["reviews"][0]["text"]
    assert "Добавить парковку" in dj_parsed["reviews"][0]["text"]

    ps_doc = document(
        "https://pravda-sotrudnikov.ru/company/x",
        source="spider",
        ok=True,
        markdown="14:45 16.10.2026\n\nПлюсы в работе\n\nБелая зарплата\n\nОтрицательные стороны\n\nМного переработок по выходным.",
    )
    ps_parsed = parse_review_site_document("pravda-sotrudnikov.ru", "https://pravda-sotrudnikov.ru/company/x", ps_doc)
    assert len(ps_parsed["reviews"]) == 1
    assert ps_parsed["reviews"][0]["date"] == "16.10.2026"
    assert "Белая зарплата" in ps_parsed["reviews"][0]["text"]


@pytest.mark.asyncio
async def test_reviews_workflow_include_and_exclude(monkeypatch) -> None:
    from rb_workflows.flows import reviews as reviews_flow

    active, excluded = reviews_flow.resolve_review_sources(["yandex", "2гис"])
    assert active == ["yandex-maps", "2gis"]
    assert "zoon" in excluded

    active2, excluded2 = reviews_flow.resolve_review_sources(None, ["dreamjob", "google"])
    assert "yandex-maps" in active2
    assert "dreamjob" in excluded2 and "google-maps" in excluded2

    active3, _ = reviews_flow.resolve_review_sources(["-dreamjob", "-pravda"])
    assert "dreamjob" not in active3 and "pravda-sotrudnikov" not in active3 and "yandex-maps" in active3

    async def fake_serp(query: str, **_kwargs) -> dict:
        if "yandex.ru/maps" in query:
            return {"ok": True, "results": [{"url": "https://yandex.ru/maps/org/remstroy/123/", "title": "РемСтрой"}], "cost": 0.02}
        if "zoon.ru" in query:
            return {"ok": True, "results": [{"url": "https://zoon.ru/msk/org/remstroy/", "title": "РемСтрой"}], "cost": 0.02}
        return {"ok": True, "results": [], "cost": 0.02}

    async def fake_ym(url: str, **_kwargs) -> dict:
        return {
            "ok": True,
            "platform": "yandex_maps",
            "url": url,
            "card": {
                "name": "РемСтрой",
                "url": url,
                "rating": 4.8,
                "reviews_count": 12,
                "address": "Москва",
                "reviews": [{"author": "Иван", "rating": None, "date": "4 июля", "text": "Отличный ремонт без задержек."}],
            },
            "budget_spent_usd": 0.0,
        }

    async def fake_web_fetch(urls: list[str], **_kwargs) -> dict:
        return {
            "ok": True,
            "budget_spent_usd": 0.0,
            "documents": [
                document(
                    urls[0],
                    source="spider",
                    ok=True,
                    title="РемСтрой — Zoon",
                    markdown="- 5,0 **Анна** 10 мая 2025 Всё сделали аккуратно и в срок.\n",
                )
            ],
        }

    monkeypatch.setattr(profile_flow, "serp_impl", fake_serp)
    monkeypatch.setattr(reviews_flow, "serp_impl", fake_serp)
    monkeypatch.setattr(reviews_flow, "yandex_maps", fake_ym)
    monkeypatch.setattr(reviews_flow, "web_fetch", fake_web_fetch)

    res = await reviews_flow.reviews(name="РемСтрой", city="Москва", sources=["yandex", "zoon"])
    assert res["ok"] is True
    assert res["sources_used"] == ["yandex-maps", "zoon"]
    assert res["summary"]["total_reviews"] == 2
    assert res["summary"]["by_source"] == {"yandex-maps": 1, "zoon": 1}
