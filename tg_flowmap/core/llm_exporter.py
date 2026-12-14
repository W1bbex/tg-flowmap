from __future__ import annotations

import re
from typing import Any, Dict, Optional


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


def _extract_screen_buttons(s: Any) -> list:
    if isinstance(s, dict):
        btns = s.get("buttons")
        if btns and isinstance(btns, (list, tuple)):
            return list(btns)
        kb = s.get("keyboard")
        if isinstance(kb, dict):
            rows = kb.get("rows")
            if not isinstance(rows, (list, tuple)):
                return []
            res: list[Any] = []
            for r in rows:
                if isinstance(r, (list, tuple)):
                    res.extend(r)
            return res
        return []

    btns = getattr(s, "buttons", None)
    if btns and isinstance(btns, (list, tuple)):
        return list(btns)
    kb = getattr(s, "keyboard", None)
    if kb is None:
        return []
    all_buttons = getattr(kb, "all_buttons", None)
    if callable(all_buttons):
        return list(all_buttons())
    rows = getattr(kb, "rows", None)
    if isinstance(rows, (list, tuple)):
        res = []
        for r in rows:
            if isinstance(r, (list, tuple)):
                res.extend(r)
        return res
    return []


def generate_llm_benchmark_prompt(
    bot_a_name: str,
    bot_a_metrics: Dict[str, Any],
    bot_b_name: str,
    bot_b_metrics: Dict[str, Any],
    bot_a_screens: Optional[list] = None,
    bot_b_screens: Optional[list] = None,
    source_warnings: Optional[list[str]] = None,
) -> str:
    """
    Generates a prompt-ready markdown string tailored for LLMs (Claude, ChatGPT, Gemini)
    to perform a rigorous, actionable UX and conversion-rate optimization (CRO) benchmark.
    """
    def _fmt(val: Any) -> str:
        return "не измерено" if val is None else str(val)

    a_screens_count = _fmt(bot_a_metrics.get("screens_count", 0))
    b_screens_count = _fmt(bot_b_metrics.get("screens_count", 0))
    a_buttons_count = _fmt(bot_a_metrics.get("buttons_count", 0))
    b_buttons_count = _fmt(bot_b_metrics.get("buttons_count", 0))
    a_dead_ends = _fmt(bot_a_metrics.get("dead_ends"))
    b_dead_ends = _fmt(bot_b_metrics.get("dead_ends"))
    a_missing_back = _fmt(bot_a_metrics.get("missing_back"))
    b_missing_back = _fmt(bot_b_metrics.get("missing_back"))
    a_max_depth = _fmt(bot_a_metrics.get("max_depth"))
    b_max_depth = _fmt(bot_b_metrics.get("max_depth"))

    lines = [
        f"# 🤖 Telegram Bot UX Benchmark: {bot_a_name} vs {bot_b_name}",
        "",
        "> Автоматически сгенерировано [tg-flowmap](https://github.com/w1bbex/tg-flowmap).",
        "> Скопируйте текст ниже и отправьте в Claude, ChatGPT или Gemini для глубокого продуктового аудита.",
        "",
        *(source_warnings + [""] if source_warnings else []),
        "---",
        "",
        "## 📋 Сводная таблица метрик интерфейса",
        "",
        f"| Метрика | {bot_a_name} (Мой бот) | {bot_b_name} (Конкурент / Оппонент) |",
        "|---|---|---|",
        f"| **Всего экранов** | {a_screens_count} | {b_screens_count} |",
        f"| **Всего кнопок / действий** | {a_buttons_count} | {b_buttons_count} |",
        f"| **Макс. глубина навигации** | {a_max_depth} | {b_max_depth} |",
        f"| **Тупиковые кнопки (Dead-ends)** | {a_dead_ends} | {b_dead_ends} |",
        f"| **Экраны без кнопки возврата («Назад»)** | {a_missing_back} | {b_missing_back} |",
        "",
    ]

    if bot_a_screens:
        screens_a = _coerce_screens_list(bot_a_screens)
        block_a = []
        for s in screens_a[:30]:
            name = _extract_screen_name(s)
            btns = _format_screen_buttons(_extract_screen_buttons(s))
            block_a.append(f"- [{name}]: кнопки -> [{btns}]")
        if len(screens_a) > 30:
            block_a.append(f"... и ещё {len(screens_a) - 30} экранов")
        fence_a = _safe_markdown_fence(block_a)
        lines.append(f"### 🗺️ Структура экранов: {bot_a_name}")
        lines.append(f"{fence_a}text")
        lines.extend(block_a)
        lines.append(fence_a)
        lines.append("")

    if bot_b_screens:
        screens_b = _coerce_screens_list(bot_b_screens)
        block_b = []
        for s in screens_b[:30]:
            name = _extract_screen_name(s)
            btns = _format_screen_buttons(_extract_screen_buttons(s))
            block_b.append(f"- [{name}]: кнопки -> [{btns}]")
        if len(screens_b) > 30:
            block_b.append(f"... и ещё {len(screens_b) - 30} экранов")
        fence_b = _safe_markdown_fence(block_b)
        lines.append(f"### 🗺️ Структура экранов: {bot_b_name}")
        lines.append(f"{fence_b}text")
        lines.extend(block_b)
        lines.append(fence_b)
        lines.append("")

    lines.extend([
        "---",
        "",
        "## 🎯 Задача для ИИ (Промпт)",
        "",
        "```markdown",
        "Ты — ведущий UX/CPO архитектор Telegram-ботов и эксперт по продуктовой конверсии.",
        f"Перед тобой реальный срез двух Telegram-ботов: Мой бот ({bot_a_name}) и Бот конкурента ({bot_b_name}).",
        "",
        "На основе представленной структуры и метрик проведи беспощадный, аргументированный аудит:",
        f"1. **Анализ воронки и путей пользователя (Customer Journey Map)**: где мой бот ({bot_a_name}) перегружен лишними кликами по сравнению с конкурентом?",
        "2. **Тупики и точки оттока (Drop-off points)**: на каких шагах пользователь с наибольшей вероятностью бросит диалог с ботом?",
        "3. **Психология кнопок и CTA**: какие формулировки или расположение кнопок у конкурента работают эффективнее?",
        "4. **Топ-5 конкретных изменений в меню**: что конкретно переделать в архитектуре моего бота уже сегодня, чтобы превзойти оппонента по удобству и скорости целевого действия (покупка/заказ)?",
        "```",
        "",
    ])

    return "\n".join(lines)
