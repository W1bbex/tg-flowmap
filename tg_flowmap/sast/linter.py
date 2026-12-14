from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path

from tg_flowmap.core.models import Button, Edge, Issue, Keyboard, MessageNode
from tg_flowmap.core.routes import RoutePattern
from tg_flowmap.sast.decorator_filters import callback_is_dynamic, callback_matches_route, match_callback_regex

ROOT_NODE_IDS = ("cb:menu", "cmd:/start", "cb:start", "cmd:/menu")
_SPA_ACTION_TOKENS = (
    "_toggle",
    "_add",
    "_back",
    "_clear",
    "_reset",
    "_save",
    "_cancel",
    "_close",
    "_delete",
    "_remove",
    "_on",
    "_off",
    "_set",
    "_switch",
    "_refresh",
    "_retry",
)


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


_CALLBACK_PLACEHOLDER_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|\*")
_TRIVIAL_UTILITY_RE = re.compile(
    r"(?:^|[:_-])(?:back|close|dismiss|cancel|return|exit)(?:$|[:_-])",
    re.IGNORECASE,
)


def _is_trivial_utility_keyboard(kb: Keyboard) -> bool:
    buttons = kb.all_buttons()
    if len(buttons) != 1:
        return False
    btn = buttons[0]
    cb = (btn.callback_data or "").strip()
    txt = (btn.text or "").strip().lower()
    if cb and _TRIVIAL_UTILITY_RE.search(cb):
        return True
    return any(tok in txt for tok in ("назад", "back", "отмена", "cancel", "закрыть", "close", "скрыть", "dismiss"))


def lint_button(btn: Button, node: MessageNode) -> list[Issue]:
    """Checks Telegram Bot API button constraints (custom emoji ID, missing action, >64B callback)."""
    issues: list[Issue] = []
    btn_source = (
        node.keyboard.source_file
        if (btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None))
        else node.source_file
    )
    line_no = btn.line_number or node.line_number

    if btn.icon_custom_emoji_id is not None:
        val = str(btn.icon_custom_emoji_id).strip()
        if not val.startswith("$") and (val.lower() in ("none", "null", "") or not (val.isascii() and val.isdigit())):
            issues.append(
                Issue(
                    severity="error",
                    issue_type="null_emoji",
                    message=(
                        f"В кнопке '{btn.text}' поле icon_custom_emoji_id='{btn.icon_custom_emoji_id}' "
                        f"(невалидное числовое значение). Telegram API вернёт 400 Bad Request!"
                    ),
                    node_id=node.id,
                    source_file=btn_source,
                    line_number=line_no,
                )
            )

    is_reply = bool(node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply")
    actions = (
        btn.callback_data, btn.url, btn.web_app, btn.switch_inline_query,
        btn.switch_inline_query_current_chat, btn.switch_inline_query_chosen_chat, btn.copy_text, btn.login_url, btn.callback_game,
        True if btn.pay else None,
    )
    action_count = sum(action is not None for action in actions)
    if not is_reply and not btn.unverified and action_count != 1:
        issues.append(
            Issue(
                severity="error",
                issue_type="invalid_button",
                message=f"Inline-кнопка '{btn.text}' должна задавать ровно одно действие (найдено: {action_count}).",
                node_id=node.id,
                source_file=btn_source,
                line_number=line_no,
            )
        )

    cb_str = str(btn.callback_data) if btn.callback_data is not None else ""
    raw_cb_bytes = len(cb_str.encode("utf-8")) if cb_str else 0
    if raw_cb_bytes > 64:
        has_placeholders = bool(btn.callback_dynamic) and bool(_CALLBACK_PLACEHOLDER_RE.search(cb_str))
        static_cb_bytes = len(_CALLBACK_PLACEHOLDER_RE.sub("", cb_str).encode("utf-8")) if has_placeholders else raw_cb_bytes
        if has_placeholders and static_cb_bytes <= 64:
            issues.append(
                Issue(
                    severity="warning",
                    issue_type="callback_too_long",
                    message=(
                        f"Кнопка '{btn.text}' использует шаблон callback_data длиной {raw_cb_bytes} байт "
                        f"с динамическими плейсхолдерами (статическая часть: {static_cb_bytes} байт); "
                        f"при длинных значениях Telegram API может вернуть 400 BUTTON_DATA_INVALID."
                    ),
                    node_id=node.id,
                    source_file=btn_source,
                    line_number=line_no,
                )
            )
        else:
            issues.append(
                Issue(
                    severity="error",
                    issue_type="callback_too_long",
                    message=(
                        f"Кнопка '{btn.text}' имеет callback_data длиннее 64 байт "
                        f"({raw_cb_bytes} байт). Telegram API вернёт 400 BUTTON_DATA_INVALID!"
                    ),
                    node_id=node.id,
                    source_file=btn_source,
                    line_number=line_no,
                )
            )
    return issues


def _callback_matches_target(pcb: str, target: str) -> bool:
    if not pcb or not target:
        return False
    if pcb == target:
        return True
    if target.startswith("re:"):
        return match_callback_regex(pcb, target[3:])
    target_prefix = target[:-1] if target.endswith("*") and len(target) > 1 else None
    if target_prefix is not None and pcb.startswith(target_prefix):
        return True
    if pcb.endswith("*") and len(pcb) > 1 and target.startswith(pcb[:-1]):
        return True
    if "$" in pcb:
        dyn_prefix = pcb.split("$", 1)[0]
        if dyn_prefix and (
            target.startswith(dyn_prefix)
            or (target_prefix is not None and target_prefix.startswith(dyn_prefix))
        ):
            return True
    return False


def is_callback_in_project_keyboards(
    node_id: str,
    all_project_callbacks: set[str],
    callback_aliases: Iterable[str] | None = None,
) -> bool:
    """Checks if a callback node matches any button defined across project keyboards."""
    if not node_id.startswith("cb:"):
        return False
    cb = node_id[3:]
    if not cb:
        return False
    if cb not in all_project_callbacks:
        cb = re.sub(r"#\d+$", "", cb)
    candidates = [cb]
    if callback_aliases:
        candidates.extend(alias for alias in callback_aliases if alias)
    return any(
        _callback_matches_target(pcb, cand)
        for pcb in all_project_callbacks
        for cand in candidates
    )


def base_route_id(node: MessageNode) -> str:
    if node.routes is not None:
        return f"{node.id.partition(':')[0]}:{node.trigger_pattern}"
    return re.sub(r"#\d+$", "", node.id)


def lint_dangling_handlers(
    nodes: dict[str, MessageNode],
    edges: list[Edge],
    keyboards: Mapping[str, Keyboard],
    *,
    discovered_callbacks: set[tuple[str, bool]] | None = None,
    has_incomplete_coverage: bool = False,
) -> list[Issue]:
    has_unverified_buttons = any(
        btn.unverified
        for kb in keyboards.values()
        for btn in kb.all_buttons()
    ) or any(
        btn.unverified
        for node in nodes.values()
        if node.keyboard is not None
        for btn in node.keyboard.all_buttons()
    )
    if has_incomplete_coverage or has_unverified_buttons:
        return []

    called_targets = {e.to_node_id for e in edges}
    all_project_callbacks: set[tuple[str, bool]] = {
        (btn.callback_data, callback_is_dynamic(btn.callback_data, btn.callback_dynamic))
        for kb in keyboards.values()
        for btn in kb.all_buttons()
        if btn.callback_data
    }
    for node in nodes.values():
        if node.keyboard is None:
            continue
        for btn in node.keyboard.all_buttons():
            if btn.callback_data:
                all_project_callbacks.add(
                    (btn.callback_data, callback_is_dynamic(btn.callback_data, btn.callback_dynamic))
                )
    if discovered_callbacks:
        all_project_callbacks.update(discovered_callbacks)

    issues: list[Issue] = []
    for node_id, node in nodes.items():
        base_node_id = base_route_id(node)
        if (
            node_id in called_targets
            or base_node_id in called_targets
            or base_node_id in ROOT_NODE_IDS
            or node_id.startswith(("cmd:", "txt:"))
        ):
            continue
        if any(callback_matches_route(value, route, dynamic)
               for route in node.route_patterns("callback") for value, dynamic in all_project_callbacks):
            continue
        issues.append(
            Issue(
                severity="info",
                issue_type="dangling_handler",
                message=f"Обработчик '{node.title}' определён в коде, но ни одна кнопка на него не ссылается.",
                node_id=node_id,
                source_file=node.source_file,
                line_number=node.line_number,
            )
        )
    return issues


def lint_duplicate_screens(nodes: dict[str, MessageNode]) -> list[Issue]:
    kb_groups: dict[tuple[str, str, int | None], list[MessageNode]] = defaultdict(list)
    for n in nodes.values():
        if not n.keyboard or not n.keyboard.rows or not n.keyboard.name:
            continue
        if getattr(n.keyboard, "keyboard_type", "inline") == "reply":
            continue
        if _is_trivial_utility_keyboard(n.keyboard):
            continue
        total_btns = len(n.keyboard.all_buttons())
        kb_name_lower = n.keyboard.name.lower()
        is_generic_back = any(k in kb_name_lower for k in ("back", "cancel", "close", "nav", "назад", "отмена"))
        if is_generic_back and total_btns <= 1:
            continue
        n_id_low = n.id.lower()
        if n_id_low.startswith("cb:") and (
            n_id_low.endswith("*") or any(tok in n_id_low for tok in _SPA_ACTION_TOKENS)
        ):
            continue
        if n_id_low.startswith("cmd:/exit"):
            continue
        kb_groups[(n.keyboard.name, n.keyboard.source_file, n.keyboard.line_number)].append(n)

    issues: list[Issue] = []
    for (kb_name, _, _), group_nodes in kb_groups.items():
        deduped_nodes: list[MessageNode] = []
        seen_handlers: set[tuple[str, str | int]] = set()
        for n in group_nodes:
            handler_key = (n.source_file, n.line_number or n.id)
            if handler_key in seen_handlers:
                continue
            seen_handlers.add(handler_key)
            deduped_nodes.append(n)
        if len(deduped_nodes) <= 1:
            continue
        first = deduped_nodes[0]
        others = ", ".join(f"'{n.title}'" for n in deduped_nodes[1:4])
        if len(deduped_nodes) > 4:
            others += f" и ещё {len(deduped_nodes) - 4}"
        issues.append(
            Issue(
                severity="warning",
                issue_type="duplicate_screen",
                message=(
                    f"Экраны '{first.title}' и {others} используют одинаковую клавиатуру '{kb_name}'. "
                    f"Рекомендуется объединить обработчики или сделать редирект."
                ),
                node_id=first.id,
                source_file=first.source_file,
                line_number=first.line_number,
            )
        )
    return issues


def lint_orphan_commands(
    nodes: dict[str, MessageNode],
    registered_commands: set[str],
    has_set_my_commands: bool,
    ambiguous_menu_commands: bool = False,
    definite_menu_commands: set[str] | None = None,
    unparsed_registrations: bool = False,
    has_partial_handlers: bool = False,
) -> list[Issue]:
    if not has_set_my_commands:
        return []

    handled_commands: dict[str, MessageNode] = {}
    handled_command_patterns: list[RoutePattern] = []
    for nid, node in nodes.items():
        if node.routes is not None:
            for route in node.route_patterns("command"):
                if route.match == "exact":
                    handled_commands.setdefault(route.value.strip().lstrip("/"), node)
                else:
                    handled_command_patterns.append(route)
            for route in node.route_patterns("text"):
                if route.match != "exact":
                    handled_command_patterns.append(route)
            continue
        if nid.startswith("cmd:/") or nid.startswith("cmd:"):
            clean = nid.split("cmd:/", 1)[-1] if "cmd:/" in nid else nid.split("cmd:", 1)[-1]
            clean = re.sub(r"#\d+$", "", clean.strip()).lstrip("/")
            if clean:
                handled_commands.setdefault(clean, node)
        elif getattr(node, "trigger_type", "") == "command":
            clean = re.sub(r"#\d+$", "", getattr(node, "trigger_pattern", "").strip()).lstrip("/")
            if clean:
                handled_commands.setdefault(clean, node)

        for alias in getattr(node, "aliases", []):
            if alias.startswith("/"):
                clean_alias = alias.strip().lstrip("/")
                handled_commands.setdefault(clean_alias, node)

    issues: list[Issue] = []
    if ambiguous_menu_commands:
        if any(cmd not in registered_commands for cmd in handled_commands):
            issues.append(
                Issue(
                    severity="info",
                    issue_type="incomplete_menu_analysis",
                    message=(
                        "Состав команд в set_my_commands определён частично/динамически: "
                        "проверка скрытых команд (ORPHAN_COMMAND) пропущена."
                    ),
                )
            )
    else:
        for cmd, node in sorted(handled_commands.items()):
            if cmd not in registered_commands:
                issues.append(
                    Issue(
                        severity="warning",
                        issue_type="orphan_command",
                        message=(
                            f"Команда /{cmd} объявлена в коде бота, но не зарегистрирована в set_my_commands "
                            f"(скрыта из системного меню Telegram)."
                        ),
                        node_id=node.id,
                        source_file=node.source_file,
                        line_number=node.line_number,
                    )
                )

    for reg_cmd in sorted(registered_commands):
        if reg_cmd not in handled_commands and not any(
            p.matches(f"/{reg_cmd}") for p in handled_command_patterns
        ):
            if unparsed_registrations or has_partial_handlers:
                severity = "warning"
                suffix = (
                    " (в проекте есть нераспознанные или частично разобранные фильтры обработчиков; "
                    "отсутствие обработчика не доказано)."
                )
            else:
                uncertain = ambiguous_menu_commands and reg_cmd not in (definite_menu_commands or set())
                severity = "warning" if uncertain else "error"
                suffix = (
                    " (список команд в set_my_commands определён частично/условно)."
                    if uncertain
                    else " (вызовет тупик у пользователя при клике в меню)."
                )
            issues.append(
                Issue(
                    severity=severity,
                    issue_type="ghost_command",
                    message=(
                        f"Команда /{reg_cmd} зарегистрирована в set_my_commands, "
                        f"но не имеет обработчика в коде бота{suffix}"
                    ),
                    node_id=f"cmd:/{reg_cmd}",
                )
            )
    return issues


def compute_map_stats(
    nodes: dict[str, MessageNode],
    edges: list[Edge],
    issues: list[Issue],
) -> dict[str, int]:
    all_buttons = [
        btn
        for node in nodes.values()
        if node.keyboard is not None
        for btn in node.keyboard.all_buttons()
    ]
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
