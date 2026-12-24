"""Pure Markdown and HTML preview formatters for DAST reports (no SQLite or disk I/O)."""

from __future__ import annotations

import html
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

PRICE_WORDS_HINT = ("товар", "аккаунт", "карта", "gift", "account", "card", "ключ", "key")
SECTION_SYNONYMS = {
    "каталог": "Каталог/товары", "catalog": "Каталог/товары", "shop": "Каталог/товары",
    "магазин": "Каталог/товары", "товары": "Каталог/товары", "products": "Каталог/товары",
    "профиль": "Профиль", "profile": "Профиль", "кабинет": "Профиль", "my account": "Профиль",
    "поддержка": "Поддержка", "support": "Поддержка", "help": "Поддержка", "помощь": "Поддержка",
    "корзина": "Корзина", "cart": "Корзина", "checkout": "Оформление заказа",
    "отзывы": "Отзывы", "reviews": "Отзывы", "rules": "Правила", "правила": "Правила",
    "баланс": "Баланс/кошелёк", "balance": "Баланс/кошелёк", "wallet": "Баланс/кошелёк",
    "пополнить": "Баланс/кошелёк", "faq": "FAQ", "инфо": "Инфо", "about": "Инфо",
}
NO_STOCK_PHRASES = [
    "нет в наличии",
    "out of stock",
    "закончились",
    "распродано",
    "недоступен",
    "not available",
    "sold out",
]
PRODUCT_WORDS = PRICE_WORDS_HINT


def _md_fenced_block(content: str, lang: str = "") -> list[str]:
    """Оборачивает текст в fenced-блок с длиной забора, исключающей разрыв на внутренних ```."""
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, max_run + 1)
    return [f"{fence}{lang}", content, fence]

_PREVIEW_TMPL = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{screen_id}</title>
<style>
body{{font-family:-apple-system,Segoe UI,sans-serif;background:#0f0f0f;display:flex;justify-content:center;padding:24px}}
.phone{{width:380px;background:#17212b;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,.5)}}
.hdr{{padding:10px 14px;color:#fff;background:#231f34;font-weight:600}}
.msg{{padding:14px;color:#fff;background:#2b5278;margin:10px;border-radius:12px;white-space:pre-wrap;font-size:14px}}
.btns{{padding:6px}}
.btnrow{{display:flex;gap:6px;margin:4px 6px}}
.btn{{flex:1;background:#231f34;color:#8ed7ff;padding:10px;border-radius:8px;text-align:center;font-size:14px}}
.btn.blocked{{color:#ff8a8a;background:#3a1f24}}
.meta{{color:#7f91a4;font-size:11px;padding:8px 14px}}
</style></head><body>
<div class="phone">
  <div class="hdr">{bot}</div>
  <div class="msg">{text}</div>
  <div class="btns">{buttons}</div>
  <div class="meta">{screen_id} · depth {depth}</div>
</div></body></html>
"""


def escape_html(s: Any) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def find_prices(text: str, price_re: re.Pattern[str] | None) -> list[str]:
    if price_re is None:
        return []
    return [m.group(0) for m in price_re.finditer(text or "")]


def format_button_style(b: dict[str, Any]) -> str:
    """Formats Telethon KeyboardButtonStyle attributes into compact readable labels."""
    parts = []
    if b.get("style_bg_success"):
        parts.append("bg:success")
    if b.get("style_bg_danger"):
        parts.append("bg:danger")
    if b.get("style_bg_primary"):
        parts.append("bg:primary")
    if b.get("style_icon_id"):
        parts.append(f"icon:{b['style_icon_id']}")
    if b.get("style_requires_password"):
        parts.append("requires_password")
    return ",".join(parts)


def _resolve_tree_roots(
    screens: list[dict[str, Any]], routes: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    root_sids = [r["screen_id"] for r in routes if r.get("parent_route") is None] if routes is not None else []
    if not root_sids:
        return [s for s in screens if s["depth_min"] == 0]
    screens_by_id = {s["screen_id"]: s for s in screens}
    return [screens_by_id[sid] for sid in dict.fromkeys(root_sids) if sid in screens_by_id]


def _append_subtree_lines(
    root_id: str,
    children: dict[str, list[dict[str, Any]]],
    expanded: set[str],
    lines: list[str],
) -> None:
    if root_id in expanded:
        return
    expanded.add(root_id)
    pending: list[tuple[dict[str, Any], str, bool]] = []

    def _push(screen_id: str, prefix: str) -> None:
        kids = children.get(screen_id, [])
        for index in range(len(kids) - 1, -1, -1):
            pending.append((kids[index], prefix, index == len(kids) - 1))

    _push(root_id, "")
    while pending:
        transition, prefix, last = pending.pop()
        target = transition["to_screen"]
        connector = "└── " if last else "├── "
        repeat = f" (повтор) → {target}" if target in expanded else ""
        result = transition["result_type"] or ""
        lines.append(f"{prefix}{connector}{transition['action']}{repeat}  [{result}]")
        if target not in expanded:
            expanded.add(target)
            _push(target, prefix + ("    " if last else "│   "))


def render_tree(
    screens: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
    routes: list[dict[str, Any]] | None = None,
) -> str:
    """Renders each reachable screen's outgoing transitions once."""
    if not screens:
        return "(экранов нет)"
    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in transitions:
        if t["from_screen"] and t["to_screen"]:
            children[t["from_screen"]].append(t)

    lines: list[str] = []
    expanded: set[str] = set()
    for r_i, root in enumerate(_resolve_tree_roots(screens, routes)):
        if r_i > 0:
            lines.append("")
        root_id = root["screen_id"]
        lines.append(f"Root {r_i + 1}: {root_id} (/start)")
        _append_subtree_lines(root_id, children, expanded, lines)

    isolated = [s for s in screens if s["screen_id"] not in expanded]
    if isolated:
        if lines:
            lines.append("")
        lines.append("Несвязанные экраны (не достигнуты от корней):")
        for s in isolated:
            lines.append(f"  - {s['screen_id']} (depth {s['depth_min']})")
    return "\n".join(lines)


def _format_summary_section(
    bot: str,
    screens: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    buttons: list[dict[str, Any]],
    metrics: dict[str, int],
    actions_total: int,
    starts_total: int,
) -> list[str]:
    result_counts: dict[str, int] = defaultdict(int)
    for t in transitions:
        result_counts[t["result_type"] or "?"] += 1
    blocked_counts: dict[str, int] = defaultdict(int)
    for b in buttons:
        if b["blocked_reason"]:
            blocked_counts[b["blocked_reason"].split(":")[0]] += 1

    rec_starts = metrics.get("recovery_start_count", 0)
    cb_pressed = metrics.get("callbacks_pressed", 0)
    reply_pressed = metrics.get("reply_buttons_pressed", 0)
    failed_sends = metrics.get("failed_button_sends", 0)
    local_returns = metrics.get("successful_local_returns", 0)
    avoided = metrics.get("avoided_replays", 0)
    saved_actions = metrics.get("estimated_actions_saved", 0)
    replans = metrics.get("replans", 0)
    unstable_e = metrics.get("unstable_edges", 0)

    lines = [
        f"# Отчёт обхода: {bot}",
        "",
        "## Общая статистика",
        f"- **Экранов (Canonical):** {len(screens)}",
        f"- **Переходов:** {len(transitions)} (edit: {result_counts.get('edit', 0)}, new: {result_counts.get('new', 0)}, answer_only: {result_counts.get('answer_only', 0)}, timeout: {result_counts.get('timeout', 0)}, error: {result_counts.get('error', 0)})",
        f"- **Кнопок:** {len(buttons)} (заблокировано по безопасности: {sum(1 for b in buttons if b['blocked_reason'])})",
    ]
    if blocked_counts:
        lines.append("- **Причины блокировки:** " + ", ".join(f"{k}={v}" for k, v in sorted(blocked_counts.items())))
    failed_note = f" (не отправлено: {failed_sends})" if failed_sends > 0 else ""
    lines.extend([
        "",
        "## Эффективность Graph-First планировщика",
        f"- **Всего Telegram-действий:** {actions_total}",
        f"- **Нажатий кнопок (callback / reply):** {cb_pressed} / {reply_pressed}{failed_note}",
        f"- **Первоначальных /start:** {starts_total}",
        f"- **Восстановительных /start (Recovery):** {rec_starts}",
        f"- **Локальных возвратов по графу:** {local_returns}",
        f"- **Предотвращено повторных /start с корня:** {avoided}",
        f"- **Сэкономлено действий навигации:** ~{saved_actions}",
        f"- **Нестабильных рёбер / перепланирований:** {unstable_e} / {replans}",
        "",
        "## Интерактивные схемы",
        "- [Интерактивная офлайн-карта интерфейса (map.html)](map.html)",
        "- [Векторная диаграмма переходов (map.svg)](map.svg)",
        "- [Исходная схема Mermaid (map.mmd)](map.mmd)",
        "",
        "## Карта экранов",
        "",
        *_md_fenced_block(render_tree(screens, transitions, routes)),
        "",
    ])
    return lines


def _md_code_span(val: Any) -> str:
    text = str(val if val is not None else "").replace("\r", " ").replace("\n", " ")
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0)
    fence = "`" * (max_run + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _format_screen_header(
    screen: dict[str, Any],
    text: str,
    route: dict[str, Any] | None,
    premium_emojis: set[str],
    price_re: re.Pattern[str] | None,
) -> list[str]:
    sid = screen["screen_id"]
    if route is not None:
        path_str = " → ".join(["/start", *(step["action"] for step in route["path"])])
    else:
        path_str = "/start" if screen["depth_min"] == 0 else "маршрут не найден"
    stale_note = " *(устаревший маршрут: stale)*" if (route and route.get("status") == "stale") else ""
    lines = [
        f"## Экран {_md_code_span(sid)} (depth {screen['depth_min']})",
        "",
        f"**Полный путь:** {path_str}{stale_note}",
    ]
    prices = find_prices(text, price_re)
    if prices:
        is_product = any(re.search(rf"\b{re.escape(w)}\b", text.lower()) for w in PRICE_WORDS_HINT)
        lines.append(f"**Цена:** {', '.join(prices[:10])}" + ("  _(похоже на карточку товара)_" if is_product else ""))
    if screen["requires_input"]:
        lines.append("**requires_input:** бот запросил ввод текста")
    if premium_emojis:
        lines.append(f"**Premium emoji:** {', '.join(sorted(premium_emojis))}")
    if text and len(text) > 4000:
        text_header = f"**Текст сообщения (последняя версия, усечено до 4000 из {len(text)} симв., полный текст в messages.json):**"
        text_body = text[:4000] + "\n… [усечено]"
    else:
        text_header = "**Текст сообщения (последняя версия, без изменений):**"
        text_body = text or "(пусто)"
    lines.extend(["", text_header, "", *_md_fenced_block(text_body)])
    return lines


def _format_screen_buttons(buttons: list[dict[str, Any]]) -> list[str]:
    if not buttons:
        return []
    lines = [
        "",
        "**Кнопки:**",
        "",
        "| ряд | поз | метка | тип | callback (hex) | стиль | статус |",
        "|---|---|---|---|---|---|---|",
    ]
    for b in sorted(buttons, key=lambda x: (x["row"], x["col"])):
        safe_reason = str(b["blocked_reason"]).replace("|", "\\|").replace("\r", " ").replace("\n", " ") if b["blocked_reason"] else ""
        status = "OK" if not b["blocked_reason"] else f"BLOCKED: {safe_reason}"
        hexv = (b["callback_hex"] or "")[:24].replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        safe_label = str(b["label"] or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        safe_type = str(b["button_type"] or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        safe_style = (format_button_style(b) or "—").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        lines.append(
            f"| {b['row']} | {b['col']} | {safe_label} | {safe_type} "
            f"| {_md_code_span(hexv)} | {safe_style} | {status} |"
        )
    return lines


def _format_version_diff(rows: list[dict[str, Any]]) -> list[str]:
    prev_text = (rows[-2]["raw_text"] or "").replace("\r\n", "\n").replace("\r", "\n")[:4000]
    curr_text = (rows[-1]["raw_text"] or "").replace("\r\n", "\n").replace("\r", "\n")[:4000]
    diff_body = "- " + prev_text.replace("\n", "\n- ") + "\n+ " + curr_text.replace("\n", "\n+ ")
    return [
        "",
        f"**Версии сообщения** ({len(rows)}): " + ", ".join(f"v{r['version']} ({r['event_type']})" for r in rows),
        "",
        "До/после последнего изменения:",
        "",
        *_md_fenced_block(diff_body, "diff"),
    ]


def _format_message_versions(msg_rows: list[dict[str, Any]]) -> list[str]:
    if len(msg_rows) <= 1:
        return []
    if not any(r.get("message_id") is not None for r in msg_rows):
        return _format_version_diff(msg_rows)
    grouped: dict[tuple[Any, Any], list[dict[str, Any]]] = defaultdict(list)
    group_order: list[tuple[Any, Any]] = []
    for r in msg_rows:
        key = (r.get("chat_id"), r.get("message_id"))
        if key not in grouped:
            group_order.append(key)
        grouped[key].append(r)
    edited_group = next((grouped[k] for k in reversed(group_order) if len(grouped[k]) >= 2), None)
    if edited_group is not None:
        return _format_version_diff(edited_group)
    return ["", f"**Наблюдений экрана (разные сообщения):** {len(msg_rows)}"]


def _format_screen_transitions(transitions: list[dict[str, Any]]) -> list[str]:
    if not transitions:
        return []
    return [
        "",
        "**Переходы:** " + "; ".join(
            f"{_md_code_span(t['action'])} → {t['to_screen'] or '(без экрана)'} ({t['action_type']}/{t['result_type']})"
            for t in transitions
        ),
    ]


def _format_screen_media(medias: list[dict[str, Any]]) -> list[str]:
    from urllib.parse import quote

    if not medias:
        return []
    media_items = []
    for m in medias:
        safe_kind = str(m["kind"] or "").replace("]", "\\]").replace("\r", " ").replace("\n", " ")
        if m["file_path"]:
            encoded = quote(Path(m["file_path"]).name, safe="")
            media_items.append(f"[{safe_kind}](media/{encoded})")
        else:
            media_items.append(f"[{safe_kind}](не скачано)")
    return ["", "**Медиа:** " + "; ".join(media_items)]


def _format_screen_section(
    screen: dict[str, Any],
    text: str,
    route: dict[str, Any] | None,
    buttons: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
    premium_emojis: set[str],
    msg_rows: list[dict[str, Any]],
    medias: list[dict[str, Any]],
    price_re: re.Pattern[str] | None,
) -> list[str]:
    return [
        *_format_screen_header(screen, text, route, premium_emojis, price_re),
        *_format_screen_buttons(buttons),
        *_format_screen_transitions(transitions),
        *_format_message_versions(msg_rows),
        *_format_screen_media(medias),
        "",
    ]


def crawl_coverage_notice(meta: dict[str, Any] | None) -> str:
    if meta is None or meta.get("complete") is not False:
        return ""
    details = []
    status = meta.get("status")
    if status in {"error", "failed", "running", "paused", "pending", "limit_reached", "interrupted"}:
        details.append(f"статус: {status}")
    limit = meta.get("limit_reason")
    if meta.get("depth_limited_actions") or limit == "max_depth":
        details.append("достигнут предел глубины")
    elif limit in {"max_actions_per_bot", "max_restarts_per_bot"}:
        details.append(f"достигнут лимит {limit}")
    if meta.get("run_started") is False:
        details.append("новый обход не запускался")
    if meta.get("frontier_remaining"):
        details.append(f"осталось в очереди: {meta['frontier_remaining']}")
    if meta.get("unreachable_stale_actions"):
        details.append(f"потерянные маршруты (stale), пропущено действий: {meta['unreachable_stale_actions']}")
    if meta.get("exhausted_actions"):
        details.append(f"исчерпаны повторы действий: {meta['exhausted_actions']}")
    return "Карта неполная" + (f" ({', '.join(details)})." if details else ".")


def format_report_markdown(
    bot: str,
    screens: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    buttons: list[dict[str, Any]],
    texts: dict[str, str],
    metrics: dict[str, int],
    actions_total: int,
    starts_total: int,
    premium_by_screen: dict[str, set[str]],
    versions_by_screen: dict[str, list[dict[str, Any]]],
    media_by_screen: dict[str, list[dict[str, Any]]],
    price_re: re.Pattern[str] | None,
    crawl_meta: dict[str, Any] | None = None,
) -> str:
    """Formats full crawl audit Markdown report from pre-loaded data DTOs."""
    by_screen: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for b in buttons:
        by_screen[b["screen_id"]].append(b)
    route_of: dict[str, dict[str, Any]] = {}
    for r in routes:
        sid = r["screen_id"]
        existing = route_of.get(sid)
        if existing is None or (existing.get("status") == "stale" and r.get("status") != "stale"):
            route_of[sid] = r

    lines = _format_summary_section(
        bot=bot,
        screens=screens,
        transitions=transitions,
        routes=routes,
        buttons=buttons,
        metrics=metrics,
        actions_total=actions_total,
        starts_total=starts_total,
    )
    notice = crawl_coverage_notice(crawl_meta)
    if notice:
        lines[2:2] = [f"> {notice}", ""]
    for s in sorted(screens, key=lambda x: (x["depth_min"], x["id"])):
        sid = s["screen_id"]
        lines.extend(
            _format_screen_section(
                screen=s,
                text=texts.get(sid) or "",
                route=route_of.get(sid),
                buttons=by_screen.get(sid, []),
                transitions=[t for t in transitions if t["from_screen"] == sid],
                premium_emojis=premium_by_screen.get(sid, set()),
                msg_rows=versions_by_screen.get(sid, []),
                medias=media_by_screen.get(sid, []),
                price_re=price_re,
            )
        )
    return "\n".join(lines)


def render_screen_preview_html(
    bot: str,
    screen_id: str,
    depth: int,
    text: str,
    button_rows: dict[int, list[Any]],
) -> str:
    """Renders standalone phone-card HTML preview for a single crawled screen."""
    btn_html = []
    for r in sorted(button_rows):
        cells = "".join(
            f'<div class="btn{" blocked" if b.blocked_reason else ""}">'
            f"{escape_html(b.label)}{' 🔒' if b.blocked_reason else ''}</div>"
            for b in sorted(button_rows[r], key=lambda x: x.col)
        )
        btn_html.append(f'<div class="btnrow">{cells}</div>')
    safe_text = escape_html((text or "(пусто)")[:3000])
    return _PREVIEW_TMPL.format(
        screen_id=escape_html(screen_id),
        bot=escape_html(bot),
        text=safe_text,
        buttons="".join(btn_html),
        depth=escape_html(depth),
    )
