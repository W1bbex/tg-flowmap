"""Формирование Markdown-отчёта по результатам статического анализа (SAST)."""

from __future__ import annotations

import re
from pathlib import Path

from tg_flowmap.core.models import BotMap


def _md_inline_text(raw: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(raw)).strip()


def _md_code_span(raw: str) -> str:
    text = _md_inline_text(raw)
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0)
    fence = "`" * (max_run + 1)
    if text.startswith("`") or text.endswith("`"):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def build_sast_markdown_report(bot_map: BotMap, target_path: Path) -> str:
    """Формирует текстовый Markdown-отчёт о графе экранов и найденных дефектах."""
    stats = bot_map.stats
    name = target_path.name or target_path.resolve().name or str(target_path)
    lines = [
        f"# 🧭 TG-FLOWMAP SAST Report: {name}",
        "",
        f"- **Путь:** `{target_path.resolve()}`",
        f"- **Всего экранов:** {stats.get('total_nodes', 0)}",
        f"- **Всего кнопок (действий):** {stats.get('total_buttons', 0)}",
        f"- **Всего переходов / связей (возможных целей):** {stats.get('total_edges', 0)}",
        f"- **Непроверенных кнопок:** {stats.get('unverified_buttons', 0)}",
        f"- **Тупиков (Dead-end):** {stats.get('dead_ends', 0)}",
        f"- **Ошибок эмодзи:** {stats.get('broken_emojis', 0)}",
        f"- **Экранов без кнопки «Назад»:** {stats.get('missing_backs', 0)}",
        f"- **Скрытых команд (Orphan Commands):** {stats.get('orphan_commands', 0)}",
        f"- **Команд без обработчика (Ghost Commands):** {stats.get('ghost_commands', 0)}",
        "",
        "---",
        "",
        "## 🔍 Найденные дефекты и предупреждения",
        "",
    ]
    if bot_map.issues:
        for idx, issue in enumerate(bot_map.issues, 1):
            icon = "❌" if issue.severity == "error" else "⚠️" if issue.severity == "warning" else "ℹ️"
            src_info = ""
            if issue.source_file:
                p = Path(issue.source_file).name
                line = f":{issue.line_number}" if issue.line_number else ""
                src_info = f" *({p}{line})*"
            lines.append(f"{idx}. {icon} **[{issue.issue_type.upper()}]** {_md_inline_text(issue.message)}{src_info}")
    else:
        lines.append("✅ *Дефектов и тупиков в навигации не обнаружено.*")

    lines.extend([
        "",
        "---",
        "",
        "## 🗺️ Зарегистрированные экраны и клавиатуры",
        "",
    ])
    if not bot_map.nodes and stats.get("no_sources"):
        lines.append("⚠️ *Python-файлы для анализа не найдены — карта экранов не построена.*")
    elif not bot_map.nodes and stats.get("incomplete_coverage"):
        lines.append("⚠️ *Обнаружены признаки Telegram-бота, но маршруты не распознаны — карта экранов неполная.*")
    for node_id, node in sorted(bot_map.nodes.items(), key=lambda x: x[0]):
        btns = []
        if node.keyboard:
            btns = [b.text for b in node.keyboard.all_buttons()]
        btn_str = ", ".join(_md_code_span(b) for b in btns) if btns else "*(без кнопок)*"
        title = _md_inline_text(node.title or "screen")
        lines.append(f"- **{_md_code_span(node_id)}** ({title}): кнопки -> {btn_str}")

    return "\n".join(lines)
