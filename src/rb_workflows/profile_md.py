"""Render a `wf profile` JSON report into a concise, human-readable Markdown company passport.

Designed for a 60-second human verification pass before feeding the JSON profile into a website builder or LLM agent:
shows legal entity facts, services and prices, contacts/branches/socials, map ratings & reviews, media & documents,
and highlights `conflicts` and `gaps` right at the top.
"""

# ruff: noqa: RUF001 — Russian headings and labels for the company passport.
from __future__ import annotations

__all__ = ["render_profile_markdown"]


def _line(label: str, value: object) -> str | None:
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, list):
        return f"- **{label}:** {', '.join(str(x) for x in value)}"
    return f"- **{label}:** {value}"


def render_profile_markdown(report: dict) -> str:
    """Turn a `wf profile` report dict into a structured Markdown document."""
    prof = report.get("profile") or {}
    company = prof.get("company") or {}
    legal = prof.get("legal") or {}
    offerings = prof.get("offerings") or {}
    contacts = prof.get("contacts") or {}
    reputation = prof.get("reputation") or {}
    media = prof.get("media") or {}
    site = prof.get("site") or {}
    cost = report.get("cost") or {}

    title = company.get("name") or legal.get("short_name") or site.get("url") or "Профиль компании"
    out: list[str] = [f"# {title}", ""]
    meta_bits = [
        f"статус: `{'ok' if report.get('ok') else 'error'}`",
        f"LLM-синтез: `{'да' if report.get('synthesized') else 'нет (raw)'}`",
        f"расход: `${cost.get('usd', 0):.4f}` / `{cost.get('rub', 0):.2f} ₽`",
    ]
    if site.get("url"):
        meta_bits.insert(0, f"сайт: {site['url']}")
    out.append("> " + " · ".join(meta_bits))
    out.append("")

    # Conflicts & gaps up front for fast review
    conflicts = report.get("conflicts") or []
    gaps = report.get("gaps") or []
    if conflicts or gaps:
        out.append("## Проверка (конфликты и пробелы)")
        for item in conflicts:
            parts = []
            for v in item.get("values") or []:
                val, src = v.get("value"), v.get("source")
                if val and src:
                    parts.append(f"`{val}` ({src})")
                elif val:
                    parts.append(f"`{val}`")
                elif src:
                    parts.append(str(src))
            out.append(f"- **Конфликт `{item.get('field')}`:** {'; '.join(parts)}")
        for gap in gaps:
            out.append(f"- **Пробел:** {gap}")
        out.append("")

    # Company overview
    out.append("## О компании")
    for row in (
        _line("Описание", company.get("short_description")),
        _line("История", company.get("history")),
        _line("Отрасль", company.get("industry")),
        _line("Год основания", company.get("founded_year")),
        _line("География", company.get("geography")),
        _line("Целевая аудитория", company.get("target_audience")),
        _line("УТП", company.get("usps")),
        _line("Цифры и факты", company.get("facts_and_numbers")),
        _line("Клиенты и партнёры", company.get("clients_and_partners")),
    ):
        if row:
            out.append(row)
    if company.get("team"):
        out.append(f"- **Команда:** {len(company['team'])} записей")
    if company.get("cases"):
        out.append(f"- **Кейсы:** {len(company['cases'])} шт.")
    if company.get("faq"):
        out.append(f"- **FAQ:** {len(company['faq'])} вопросов")
    out.append("")

    # Legal entity (Checko)
    out.append("## Юридическая информация")
    legal_rows = [
        ("Юрлицо", legal.get("full_name") or legal.get("short_name")),
        ("ИНН / ОГРН / КПП", " / ".join(x for x in (legal.get("inn"), legal.get("ogrn"), legal.get("kpp")) if x)),
        ("Статус", legal.get("status")),
        ("Дата регистрации", legal.get("registration_date")),
        ("Руководитель", legal.get("director")),
        ("Юр. адрес", legal.get("legal_address")),
        ("Основной ОКВЭД", legal.get("okved_main")),
        ("Уставный капитал", legal.get("authorized_capital")),
        ("Сотрудники", legal.get("employees")),
        ("Источник", legal.get("source_url")),
    ]
    out.append("| Поле | Значение |")
    out.append("| --- | --- |")
    for k, v in legal_rows:
        if v:
            out.append(f"| {k} | {v} |")
    for fin in legal.get("financials") or []:
        yr = f" ({fin['year']})" if fin.get("year") else ""
        out.append(f"| Финансы{yr} | выручка: {fin.get('revenue') or '—'}, прибыль: {fin.get('profit') or '—'} |")
    out.append("")

    # Offerings & price list
    services = offerings.get("services") or []
    price_list = offerings.get("price_list") or []
    out.append(f"## Услуги ({len(services)}) и прайс-лист ({len(price_list)})")
    if offerings.get("categories"):
        out.append(f"- **Категории меню:** {', '.join(offerings['categories'])}")
    for svc in services:
        bits = [f"**{svc.get('name')}**"]
        if svc.get("price"):
            bits.append(f"— {svc['price']}")
        if svc.get("images"):
            bits.append(f"(картинок: {len(svc['images'])})")
        if svc.get("url"):
            bits.append(f"— {svc['url']}")
        out.append("- " + " ".join(bits))
        if svc.get("usps"):
            out.append(f"  - УТП: {'; '.join(svc['usps'][:5])}")
        if svc.get("stages"):
            out.append(f"  - Этапы: {' → '.join(svc['stages'][:8])}")
    if price_list:
        out.append("")
        out.append("| Позиция | Цена | Ед. |")
        out.append("| --- | --- | --- |")
        for row in price_list[:30]:
            out.append(f"| {row.get('item', '')} | {row.get('price', '')} | {row.get('unit') or '—'} |")
    out.append("")

    # Contacts & socials
    out.append("## Контакты и соцсети")
    for row in (
        _line("Телефоны", contacts.get("phones")),
        _line("Email", contacts.get("emails")),
    ):
        if row:
            out.append(row)
    for addr in contacts.get("addresses") or []:
        hours = f" ({addr['working_hours']})" if addr.get("working_hours") else ""
        coords = addr.get("coordinates")
        coord_txt = f" `[{coords['lat']}, {coords['lon']}]`" if isinstance(coords, dict) else ""
        out.append(f"- **Адрес:** {addr.get('address')}{coord_txt}{hours}")
    if contacts.get("messengers"):
        out.append("- **Мессенджеры:** " + ", ".join(f"{k}: {v}" for k, v in contacts["messengers"].items() if v))
    if contacts.get("socials"):
        out.append("- **Соцсети:** " + ", ".join(f"{k}: {v}" for k, v in contacts["socials"].items() if v))
    out.append("")

    # Reputation (multi-branch maps + mentions)
    out.append("## Репутация, карты и упоминания")
    platforms = reputation.get("platforms") or {}
    branches = reputation.get("branches") or []
    if branches:
        out.append("| Площадка | Название / Филиал | Рейтинг | Отзывы | Координаты | URL |")
        out.append("| --- | --- | --- | --- | --- | --- |")
        for b in branches:
            c = b.get("coordinates")
            coord_s = f"`{c['lat']}, {c['lon']}`" if isinstance(c, dict) else "—"
            out.append(
                f"| {b.get('platform')} | {b.get('name') or '—'} | {b.get('rating') or '—'} | "
                f"{b.get('reviews_count') or 0} | {coord_s} | {b.get('url') or '—'} |"
            )
    branch_links = reputation.get("branch_links") or []
    if len(branch_links) > len(branches):
        out.append(f"- **Все найденные ссылки на филиалы ({len(branch_links)}):**")
        for bl in branch_links:
            out.append(f"  - [{bl.get('platform')}] {bl.get('title') or bl.get('url')} — {bl.get('url')}")
    else:
        for pname, card in platforms.items():
            if card:
                out.append(
                    f"- **{pname}:** рейтинг `{card.get('rating') or '—'}`, отзывов `{card.get('reviews_count') or 0}` — {card.get('url')}"
                )
    summary = reputation.get("summary") or {}
    if summary.get("pros"):
        out.append(f"- **Плюсы из отзывов:** {'; '.join(summary['pros'])}")
    if summary.get("cons"):
        out.append(f"- **Минусы из отзывов:** {'; '.join(summary['cons'])}")
    mentions = reputation.get("mentions") or []
    if mentions:
        out.append("- **Упоминания (отзовики / hh.ru):**")
        for m in mentions[:10]:
            out.append(f"  - [{m.get('source') or m.get('domain')}] {m.get('title') or m.get('url')} — {m.get('url')}")
    out.append("")

    # Media, documents, interactive
    out.append("## Медиа, документы и интерактив")
    if media.get("logo"):
        out.append(f"- **Логотип:** {media['logo']}")
    if media.get("og_image"):
        out.append(f"- **OG Image:** {media['og_image']}")
    for label, key in (
        ("Сертификаты (картинки)", "certificates"),
        ("Кейсы (картинки)", "cases"),
        ("Команда (фото)", "team"),
        ("Фото с карт", "maps_photos"),
        ("Видео", "videos"),
    ):
        items = media.get(key) or []
        if items:
            out.append(f"- **{label}:** {len(items)} шт.")
    docs = prof.get("documents") or []
    if docs:
        out.append(f"- **Документы для скачивания ({len(docs)}):**")
        for doc in docs[:15]:
            out.append(f"  - `[{doc.get('kind')}/{doc.get('ext')}]` {doc.get('title')} — {doc.get('url')}")
    interactive = site.get("interactive") or {}
    if interactive:
        out.append(
            f"- **Интерактив сайта:** калькулятор=`{interactive.get('has_calculator')}`, "
            f"квиз=`{interactive.get('has_quiz')}`, форм=`{interactive.get('forms_count', 0)}`"
        )
    langs = site.get("language_versions") or []
    if langs:
        out.append("- **Языковые версии:** " + ", ".join(f"`{lv.get('lang')}`: {lv.get('url')}" for lv in langs))
    out.append("")
    return "\n".join(out)
