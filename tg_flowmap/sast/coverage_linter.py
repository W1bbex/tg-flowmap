from __future__ import annotations

from pathlib import Path

from tg_flowmap.core.models import Edge, Issue, MessageNode


def lint_skipped_files(skipped_files: list[tuple[Path, str]]) -> list[Issue]:
    return [
        Issue(
            severity="warning",
            issue_type="syntax_error",
            message=f"Файл пропущен из-за ошибки: {err}",
            source_file=str(filepath),
        )
        for filepath, err in skipped_files
    ]


def lint_skipped_directories(entries: list[tuple[Path, str]]) -> list[Issue]:
    return [
        Issue(
            severity="warning",
            issue_type="directory_error",
            message=f"Каталог недоступен, число пропущенных файлов неизвестно: {error}",
            source_file=str(path),
        )
        for path, error in entries
    ]


def lint_no_sources(no_python_sources: bool, target_path: Path | None = None) -> list[Issue]:
    if not no_python_sources:
        return []
    loc = f" в {target_path}" if target_path is not None else ""
    return [
        Issue(
            severity="warning",
            issue_type="no_sources",
            message=f"Не найдено Python-файлов (.py) для анализа{loc}.",
            source_file=str(target_path) if target_path is not None else "",
        )
    ]


def lint_incomplete_coverage(
    nodes: dict[str, MessageNode],
    *,
    has_bot_signals: bool = False,
    unparsed_registrations: list[tuple[Path, int, str]] | None = None,
    no_python_sources: bool = False,
    target_path: Path | None = None,
) -> list[Issue]:
    if no_python_sources:
        return []
    unparsed = unparsed_registrations or []
    if has_bot_signals and not nodes:
        src_path = str(unparsed[0][0]) if unparsed else (str(target_path) if target_path is not None else "")
        line_no = unparsed[0][1] if unparsed else None
        extra = f" (обнаружено программных регистраций: {len(unparsed)})" if unparsed else ""
        return [
            Issue(
                severity="warning",
                issue_type="incomplete_coverage",
                message=(
                    f"Обнаружены признаки Telegram-бота, но извлечено 0 маршрутов{extra}: "
                    f"покрытие статического анализа неполное."
                ),
                source_file=src_path,
                line_number=line_no,
            )
        ]
    if unparsed:
        return [
            Issue(
                severity="warning",
                issue_type="incomplete_coverage",
                message=(
                    f"Обнаружены нераспознанные программные регистрации обработчиков ({len(unparsed)}): "
                    f"карта экранов и проверка команд могут быть неполными."
                ),
                source_file=str(unparsed[0][0]),
                line_number=unparsed[0][1],
            )
        ]
    return []


def compute_map_stats(nodes: dict[str, MessageNode], edges: list[Edge], issues: list[Issue]) -> dict[str, int]:
    all_buttons = [btn for node in nodes.values() if node.keyboard is not None for btn in node.keyboard.all_buttons()]
    return {
        "total_nodes": len(nodes),
        "total_buttons": len(all_buttons),
        "unverified_buttons": sum(1 for btn in all_buttons if btn.unverified),
        "total_edges": len(edges),
        "total_issues": len(issues),
        "dead_ends": sum(1 for i in issues if i.issue_type == "dead_end"),
        "broken_emojis": sum(1 for i in issues if i.issue_type == "null_emoji"),
        "missing_backs": sum(1 for i in issues if i.issue_type == "missing_back"),
        "orphan_commands": sum(1 for i in issues if i.issue_type == "orphan_command"),
        "ghost_commands": sum(1 for i in issues if i.issue_type == "ghost_command"),
        "duplicate_screens": sum(1 for i in issues if i.issue_type == "duplicate_screen"),
        "no_sources": sum(1 for i in issues if i.issue_type == "no_sources"),
        "incomplete_coverage": sum(1 for i in issues if i.issue_type == "incomplete_coverage"),
    }
