from __future__ import annotations

import re
from typing import Any


def _sanitize_inline_text(value: str) -> str:
    return re.sub(r"[\r\n\t]+", " ", value).strip()


def _safe_markdown_fence(lines: list[str], min_len: int = 3) -> str:
    max_run = 0
    for line in lines:
        for match in re.findall(r"`+", line):
            if len(match) > max_run:
                max_run = len(match)
    return "`" * max(min_len, max_run + 1)


def _coerce_screens_list(raw_screens: Any) -> list[Any]:
    if raw_screens is None or isinstance(raw_screens, (str, bytes)):
        return []
    if isinstance(raw_screens, dict):
        out: list[Any] = []
        for key, item in raw_screens.items():
            if isinstance(item, dict):
                merged = dict(item)
                merged.setdefault("screen_id", key)
                if not merged.get("title") and not merged.get("text") and not merged.get("text_normalized"):
                    merged["title"] = str(key)
                out.append(merged)
            else:
                out.append({"screen_id": str(key), "title": str(key)})
        return out
    return list(raw_screens)


def _format_screen_buttons(raw_buttons: Any) -> str:
    if not raw_buttons or not isinstance(raw_buttons, (list, tuple)):
        return "нет кнопок"
    formatted = []
    for b in raw_buttons:
        if isinstance(b, str):
            raw_lbl = b
        elif isinstance(b, dict):
            raw_lbl = str(b.get("label") or b.get("text") or "кнопка")
        else:
            raw_lbl = str(getattr(b, "label", getattr(b, "text", "кнопка")))
        formatted.append(_sanitize_inline_text(raw_lbl) or "кнопка")
    return ", ".join(formatted) or "нет кнопок"


def _extract_screen_name(s: Any) -> str:
    if isinstance(s, dict):
        raw_name = str(s.get("title") or s.get("screen_id") or s.get("id") or "screen")
    else:
        raw_name = str(getattr(s, "title", None) or getattr(s, "screen_id", None) or getattr(s, "id", None) or "screen")
    return _sanitize_inline_text(raw_name) or "screen"


def _flatten_rows(rows: Any) -> list[Any]:
    if not isinstance(rows, (list, tuple)):
        return []
    res: list[Any] = []
    for row in rows:
        if isinstance(row, (list, tuple)):
            res.extend(row)
    return res


def _extract_screen_buttons(s: Any) -> list[Any]:
    is_dict = isinstance(s, dict)
    btns = s.get("buttons") if is_dict else getattr(s, "buttons", None)
    if btns and isinstance(btns, (list, tuple)):
        return list(btns)
    kb = s.get("keyboard") if is_dict else getattr(s, "keyboard", None)
    if kb is None:
        return []
    if isinstance(kb, dict):
        return _flatten_rows(kb.get("rows"))
    all_buttons = getattr(kb, "all_buttons", None)
    if callable(all_buttons):
        return list(all_buttons())
    return _flatten_rows(getattr(kb, "rows", None))


def _format_screens_section(bot_name: str, screens_raw: list[Any]) -> list[str]:
    screens = _coerce_screens_list(screens_raw)
    block = [
        f"- [{_extract_screen_name(s)}]: кнопки -> [{_format_screen_buttons(_extract_screen_buttons(s))}]"
        for s in screens[:30]
    ]
    if len(screens) > 30:
        block.append(f"... и ещё {len(screens) - 30} экранов")
    fence = _safe_markdown_fence(block)
    return [f"### 🗺️ Структура экранов: {bot_name}", f"{fence}text", *block, fence, ""]


def generate_llm_benchmark_prompt(
    bot_a_name: str,
    bot_a_metrics: dict[str, Any],
    bot_b_name: str,
    bot_b_metrics: dict[str, Any],
    bot_a_screens: list[Any] | None = None,
    bot_b_screens: list[Any] | None = None,
    source_warnings: list[str] | None = None,
) -> str:
    """
    Generates a prompt-ready markdown string tailored for LLMs (Claude, ChatGPT, Gemini)
    to perform a rigorous, actionable UX and conversion-rate optimization (CRO) benchmark.
    """
    def _fmt(val: Any) -> str:
        return "не измерено" if val is None else str(val)

    name_a = _sanitize_inline_text(str(bot_a_name)).replace("|", "\\|").replace("`", "'")
    name_b = _sanitize_inline_text(str(bot_b_name)).replace("|", "\\|").replace("`", "'")
    lines = [
        f"# 🤖 Telegram Bot UX Benchmark: {name_a} vs {name_b}",
        "",
        "> Автоматически сгенерировано [tg-flowmap](https://github.com/w1bbex/tg-flowmap).",
        "> Скопируйте текст ниже и отправьте в Claude, ChatGPT или Gemini для глубокого продуктового аудита.",
        "",
        *(source_warnings + [""] if source_warnings else []),
        "---",
        "",
        "## 📋 Сводная таблица метрик интерфейса",
        "",
        f"| Метрика | {name_a} (Мой бот) | {name_b} (Конкурент / Оппонент) |",
        "|---|---|---|",
        f"| **Всего экранов** | {_fmt(bot_a_metrics.get('screens_count', 0))} | {_fmt(bot_b_metrics.get('screens_count', 0))} |",
        f"| **Всего кнопок / действий** | {_fmt(bot_a_metrics.get('buttons_count', 0))} | {_fmt(bot_b_metrics.get('buttons_count', 0))} |",
        f"| **Макс. глубина навигации** | {_fmt(bot_a_metrics.get('max_depth'))} | {_fmt(bot_b_metrics.get('max_depth'))} |",
        f"| **Тупиковые кнопки (Dead-ends)** | {_fmt(bot_a_metrics.get('dead_ends'))} | {_fmt(bot_b_metrics.get('dead_ends'))} |",
        f"| **Экраны без кнопки возврата («Назад»)** | {_fmt(bot_a_metrics.get('missing_back'))} | {_fmt(bot_b_metrics.get('missing_back'))} |",
        "",
    ]

    if bot_a_screens:
        lines.extend(_format_screens_section(name_a, bot_a_screens))
    if bot_b_screens:
        lines.extend(_format_screens_section(name_b, bot_b_screens))

    prompt_body = [
        "Ты — ведущий UX/CPO архитектор Telegram-ботов и эксперт по продуктовой конверсии.",
        f"Перед тобой реальный срез двух Telegram-ботов: Мой бот ({name_a}) и Бот конкурента ({name_b}).",
        "",
        "На основе представленной структуры и метрик проведи беспощадный, аргументированный аудит:",
        f"1. **Анализ воронки и путей пользователя (Customer Journey Map)**: где мой бот ({name_a}) перегружен лишними кликами по сравнению с конкурентом?",
        "2. **Тупики и точки оттока (Drop-off points)**: на каких шагах пользователь с наибольшей вероятностью бросит диалог с ботом?",
        "3. **Психология кнопок и CTA**: какие формулировки или расположение кнопок у конкурента работают эффективнее?",
        "4. **Топ-5 конкретных изменений в меню**: что конкретно переделать в архитектуре моего бота уже сегодня, чтобы превзойти оппонента по удобству и скорости целевого действия (покупка/заказ)?",
    ]
    prompt_fence = _safe_markdown_fence(prompt_body)
    lines.extend([
        "---",
        "",
        "## 🎯 Задача для ИИ (Промпт)",
        "",
        f"{prompt_fence}markdown",
        *prompt_body,
        prompt_fence,
        "",
    ])

    return "\n".join(lines)
