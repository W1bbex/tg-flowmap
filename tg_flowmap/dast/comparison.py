"""comparison.md — heuristic comparative analysis across crawled bots."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import atomic_write_text

from .config import Config
from .report_formatters import (
    NO_STOCK_PHRASES,
    PRODUCT_WORDS,
    SECTION_SYNONYMS,
    find_prices,
)
from .state import State


def _classify_section(label: str) -> str | None:
    normalized = (label or "").strip().lower()
    for key, section in SECTION_SYNONYMS.items():
        if key in normalized:
            return section
    return None


def collect_bot_stats(cfg: Config, state: State, bot: str) -> dict[str, Any]:
    """Aggregates per-bot crawl statistics through State repository queries."""
    price_re = cfg.compiled_price()
    screens = state.screens_all(bot)
    transitions = state.transitions_all(bot)
    buttons = state.buttons_all(bot)
    texts = state.screen_texts_map(bot)
    result_counts = Counter(t["result_type"] or "?" for t in transitions)
    blocked = Counter((b["blocked_reason"] or "").split(":")[0] for b in buttons if b["blocked_reason"])

    root_ids = {s["screen_id"] for s in screens if s["depth_min"] == 0}
    root_sections = [b["label"] for b in buttons if b["screen_id"] in root_ids]

    product_screens = 0
    photo_product_screens = 0
    price_examples: list[str] = []
    no_stock_hits = 0
    checkout_zone_screens: list[str] = []

    screens_with_media = state.screens_with_photo_media(bot)
    buttons_by_screen: dict[str, list[dict[str, Any]]] = {}
    for b in buttons:
        buttons_by_screen.setdefault(b["screen_id"], []).append(b)

    for s in screens:
        sid = s["screen_id"]
        raw_text = texts.get(sid) or ""
        text = raw_text.lower()
        prices = find_prices(raw_text, price_re)
        if prices:
            price_examples.extend(prices[:3])
        is_product = bool(prices) and any(w in text for w in PRODUCT_WORDS)
        if is_product:
            product_screens += 1
            if sid in screens_with_media:
                photo_product_screens += 1
        if any(p in text for p in NO_STOCK_PHRASES):
            no_stock_hits += 1
        s_btns = buttons_by_screen.get(sid, [])
        if any((b["blocked_reason"] or "").startswith(("checkout", "payment", "price_with")) for b in s_btns):
            checkout_zone_screens.append(sid)

    catalog_depth = max((s["depth_min"] for s in screens), default=0)
    timeouts = result_counts.get("timeout", 0) + result_counts.get("error", 0)
    return {
        "bot": bot,
        "screens": len(screens),
        "transitions": len(transitions),
        "buttons": len(buttons),
        "blocked_buttons": sum(1 for b in buttons if b["blocked_reason"]),
        "blocked_reasons": dict(blocked),
        "result_counts": dict(result_counts),
        "root_sections": root_sections,
        "product_screens": product_screens,
        "photo_product_screens": photo_product_screens,
        "price_examples": price_examples[:10],
        "no_stock_hits": no_stock_hits,
        "checkout_zone_screens": checkout_zone_screens,
        "max_depth": catalog_depth,
        "timeouts_errors": timeouts,
        "metrics": state.metrics_all(bot),
    }


def _append_facts_section(lines: list[str], stats: list[dict[str, Any]]) -> None:
    lines.extend([
        "## Факты (собранные данные)",
        "",
        "| Бот | Экранов | Кнопок | Заблок. | Карточек товара | С фото | Макс. глубина | Таймауты/ошибки |",
        "|---|---|---|---|---|---|---|---|",
    ])
    for s in stats:
        lines.append(
            f"| {s['bot']} | {s['screens']} | {s['buttons']} | {s['blocked_buttons']} "
            f"| {s['product_screens']} | {s['photo_product_screens']} "
            f"| {s['max_depth']} | {s['timeouts_errors']} |"
        )


def _append_efficiency_section(lines: list[str], stats: list[dict[str, Any]]) -> None:
    lines.extend([
        "",
        "## Эффективность Graph-First планировщика",
        "",
        "| Бот | Действий | /start | Recovery /start | Локальных возвратов | Предотвращено replay | Сэкономлено действий |",
        "|---|---|---|---|---|---|---|",
    ])
    for s in stats:
        m = s.get("metrics", {})
        act = m.get("telegram_actions", s["transitions"])
        st = m.get("start_count", 1)
        rst = m.get("recovery_start_count", 0)
        lr = m.get("successful_local_returns", 0)
        av = m.get("avoided_replays", 0)
        sav = m.get("estimated_actions_saved", 0)
        lines.append(f"| {s['bot']} | {act} | {st} | {rst} | {lr} | {av} | ~{sav} |")
    lines.append("")


def _append_root_sections(lines: list[str], stats: list[dict[str, Any]]) -> Counter[str]:
    section_counter: Counter[str] = Counter()
    for s in stats:
        bot_sections = {
            sec for label in s["root_sections"] if (sec := _classify_section(label))
        }
        for section in bot_sections:
            section_counter[section] += 1
    lines.extend(["## Часто встречающиеся разделы главного меню", ""])
    if section_counter:
        total = len(stats)
        for section, cnt in section_counter.most_common():
            lines.append(f"- **{section}** — у {cnt} из {total} ботов")
    else:
        lines.append("- Разделы не распознаны по словарю (см. отчёты по ботам)")
    lines.append("")
    return section_counter


def _append_structure_and_cards(lines: list[str], stats: list[dict[str, Any]]) -> None:
    lines.extend(["## Типовая структура каталога (эвристика по глубине)", ""])
    for s in stats:
        edit = s["result_counts"].get("edit", 0)
        new = s["result_counts"].get("new", 0)
        total_msg = edit + new
        edit_share = (edit / total_msg * 100) if total_msg else 0
        lines.append(
            f"- **{s['bot']}**: глубина до {s['max_depth']}, карточек товара "
            f"~{s['product_screens']} (с фото {s['photo_product_screens']}); "
            f"edit_message {edit_share:.0f}% vs новые сообщения {100 - edit_share:.0f}%"
        )
    lines.extend(["", "## Оформление карточек товара и цены", ""])
    for s in stats:
        prices = ", ".join(s["price_examples"][:6]) if s["price_examples"] else "не найдены"
        lines.append(f"- **{s['bot']}**: примеры цен: {prices}; экранов с «нет в наличии»: {s['no_stock_hits']}")


def _append_checkout_and_results(lines: list[str], stats: list[dict[str, Any]]) -> None:
    lines.extend([
        "",
        "## Зона checkout",
        "",
        "Кнопки покупки/оплаты не нажимались (политика безопасности) — "
        "зона checkout определена по заблокированным кнопкам:",
        "",
    ])
    any_checkout = False
    for s in stats:
        reasons = {
            k: v
            for k, v in s["blocked_reasons"].items()
            if k in ("danger_word", "price_with_action_word", "checkout_screen", "payment_screen")
        }
        if reasons or s["checkout_zone_screens"]:
            any_checkout = True
            lines.append(
                f"- **{s['bot']}**: экранов в зоне оплаты ~{len(s['checkout_zone_screens'])}; "
                f"заблокировано: {reasons or 'есть'}"
            )
    if not any_checkout:
        lines.append("- Явных признаков checkout не встретилось (либо каталог защищён вводом)")
    lines.extend(["", "## edit_message против новых сообщений", ""])
    for s in stats:
        rc = s["result_counts"]
        lines.append(
            f"- **{s['bot']}**: edit={rc.get('edit', 0)}, new={rc.get('new', 0)}, "
            f"answer_only (callback без смены экрана)={rc.get('answer_only', 0)}, "
            f"timeout={rc.get('timeout', 0)}, error={rc.get('error', 0)}"
        )


def _append_observations_and_recommendations(
    lines: list[str],
    stats: list[dict[str, Any]],
    section_counter: Counter[str],
) -> None:
    lines.extend(["", "## Наблюдения (эвристики)", ""])
    ranked = sorted(stats, key=lambda s: (-s["screens"], s["timeouts_errors"]))
    if ranked:
        best = ranked[0]
        lines.append(f"- Самый подробный интерфейс: **{best['bot']}** ({best['screens']} экранов, {best['buttons']} кнопок)")
    broken = [s for s in stats if s["timeouts_errors"] > 0]
    if broken:
        lines.append("- Возможные проблемы (таймауты/ошибки): " + ", ".join(f"{s['bot']} ({s['timeouts_errors']})" for s in broken))
    photo_users = [s["bot"] for s in stats if s["photo_product_screens"] > 0]
    if photo_users:
        lines.append("- Фото в карточках товара используют: " + ", ".join(photo_users))
    lines.extend(["", "## Рекомендации (шаблон — не факты, проверяйте по report.md)", ""])

    use_edit = any(
        (s["result_counts"].get("edit", 0) > 0 and s["result_counts"].get("edit", 0) >= s["result_counts"].get("new", 0))
        for s in stats
    )
    hierarchy_seen = any(s["max_depth"] >= 2 and s["product_screens"] > 0 for s in stats)
    catalog_line = (
        "Каталог: у обойдённых ботов встречается иерархия уровней "
        "(категории → подкатегории → карточка товара) — судя по глубине и карточкам в данных."
        if hierarchy_seen
        else "Каталог: иерархия глубже 2 уровней НЕ подтверждена собранными данными; безопасный старт — плоский список разделов с карточками."
    )
    lines.append(
        "1. Главное меню: "
        + (", ".join(f"{sec}" for sec, _ in section_counter.most_common(6)) if section_counter else "Каталог, Профиль, Поддержка")
        + "."
    )
    lines.append(f"2. {catalog_line} В карточке: фото + название + цена + кнопки «В корзину»/«Назад».")
    lines.append(
        "3. Навигация: "
        + (
            "переключение экранов через edit_message — не плодит ленту сообщений"
            if use_edit
            else "новые сообщения на каждый экран (проще для пользователя вернуться назад), но лучше комбинировать с edit"
        )
    )
    lines.append("4. Кнопка «Назад» на каждом экране каталога; возврат в главное меню не глубже 2 нажатий.")
    lines.append("5. Отсутствие товара показывать прямо в карточке («нет в наличии» + скрыть кнопку покупки), не отдельным тупиком.")
    lines.extend(["", "_Сформировано автоматически; проверьте выводы по report.md каждого бота._"])


def build_comparison_md(stats: list[dict[str, Any]]) -> str:
    """Formats comparative heuristic Markdown report from aggregated per-bot stats."""
    lines: list[str] = [
        "# Сравнение ботов (эвристический анализ)",
        "",
        "> Выводы построены на ключевых словах, regex цен, статистике "
        "переходов и заблокированным кнопкам — это эвристики, не гарантии.",
        "",
    ]
    if not stats:
        lines.append("Нет данных: сначала выполните обход.")
        return "\n".join(lines)

    _append_facts_section(lines, stats)
    _append_efficiency_section(lines, stats)
    section_counter = _append_root_sections(lines, stats)
    _append_structure_and_cards(lines, stats)
    _append_checkout_and_results(lines, stats)
    _append_observations_and_recommendations(lines, stats, section_counter)
    return "\n".join(lines)


def generate_comparison(cfg: Config, state: State, bots: list[str]) -> Path:
    """Collects stats for all bots and writes comparison.md."""
    stats = [collect_bot_stats(cfg, state, b) for b in bots]
    active_stats = [s for s in stats if s["screens"] > 0]
    content = build_comparison_md(active_stats)
    path = cfg.output_dir / "comparison.md"
    atomic_write_text(path, content)
    return path
