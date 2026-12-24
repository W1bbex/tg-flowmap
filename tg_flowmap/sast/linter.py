from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping

from tg_flowmap.core.models import Button, Edge, Issue, Keyboard, MessageNode
from tg_flowmap.core.routes import RoutePattern
from tg_flowmap.sast.coverage_linter import (
    compute_map_stats,
    lint_incomplete_coverage,
    lint_no_sources,
    lint_skipped_directories,
    lint_skipped_files,
)
from tg_flowmap.sast.decorator_filters import callback_is_dynamic, callback_matches_route, match_callback_regex
from tg_flowmap.sast.missing_back_linter import ROOT_NODE_IDS, base_route_id

__all__ = [
    "ROOT_NODE_IDS",
    "base_route_id",
    "compute_map_stats",
    "is_callback_in_project_keyboards",
    "lint_button",
    "lint_dangling_handlers",
    "lint_duplicate_screens",
    "lint_incomplete_coverage",
    "lint_no_sources",
    "lint_orphan_commands",
    "lint_skipped_directories",
    "lint_skipped_files",
]

_SPA_ACTION_TOKENS = (
    "_toggle", "_add", "_back", "_clear", "_reset", "_save", "_cancel", "_close",
    "_delete", "_remove", "_on", "_off", "_set", "_switch", "_refresh", "_retry",
)
_CALLBACK_PLACEHOLDER_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|\*")
_TRIVIAL_UTILITY_RE = re.compile(r"(?:^|[:_-])(?:back|close|dismiss|cancel|return|exit)(?:$|[:_-])", re.IGNORECASE)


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


def _lint_button_emoji(btn: Button, node: MessageNode, btn_source: str, line_no: int | None) -> Issue | None:
    if btn.icon_custom_emoji_id is None:
        return None
    val = str(btn.icon_custom_emoji_id).strip()
    if val.startswith("$") or (val.lower() not in ("none", "null", "") and val.isascii() and val.isdigit()):
        return None
    return Issue(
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


def _lint_button_callback_length(btn: Button, node: MessageNode, btn_source: str, line_no: int | None) -> Issue | None:
    cb_str = str(btn.callback_data) if btn.callback_data is not None else ""
    raw_cb_bytes = len(cb_str.encode("utf-8")) if cb_str else 0
    if raw_cb_bytes <= 64:
        return None
    has_placeholders = bool(btn.callback_dynamic) and bool(_CALLBACK_PLACEHOLDER_RE.search(cb_str))
    static_cb_bytes = len(_CALLBACK_PLACEHOLDER_RE.sub("", cb_str).encode("utf-8")) if has_placeholders else raw_cb_bytes
    if has_placeholders and static_cb_bytes <= 64:
        return Issue(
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
    return Issue(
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


def lint_button(btn: Button, node: MessageNode) -> list[Issue]:
    """Checks Telegram Bot API button constraints (custom emoji ID, missing action, >64B callback)."""
    issues: list[Issue] = []
    btn_source = (
        node.keyboard.source_file
        if (btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None))
        else node.source_file
    )
    line_no = btn.line_number or node.line_number

    if (emoji_issue := _lint_button_emoji(btn, node, btn_source, line_no)) is not None:
        issues.append(emoji_issue)

    is_reply = bool(node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply")
    actions = (
        btn.callback_data, btn.url, btn.web_app, btn.switch_inline_query,
        btn.switch_inline_query_current_chat, btn.switch_inline_query_chosen_chat,
        btn.copy_text, btn.login_url, btn.callback_game, True if btn.pay else None,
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

    if (len_issue := _lint_button_callback_length(btn, node, btn_source, line_no)) is not None:
        issues.append(len_issue)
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
            target.startswith(dyn_prefix) or (target_prefix is not None and target_prefix.startswith(dyn_prefix))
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
    return any(_callback_matches_target(pcb, cand) for pcb in all_project_callbacks for cand in candidates)


def _collect_project_callbacks(
    nodes: dict[str, MessageNode],
    keyboards: Mapping[str, Keyboard],
    discovered_callbacks: set[tuple[str, bool]] | None,
) -> set[tuple[str, bool]]:
    callbacks: set[tuple[str, bool]] = {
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
                callbacks.add((btn.callback_data, callback_is_dynamic(btn.callback_data, btn.callback_dynamic)))
    if discovered_callbacks:
        callbacks.update(discovered_callbacks)
    return callbacks


def lint_dangling_handlers(
    nodes: dict[str, MessageNode],
    edges: list[Edge],
    keyboards: Mapping[str, Keyboard],
    *,
    discovered_callbacks: set[tuple[str, bool]] | None = None,
    has_incomplete_coverage: bool = False,
) -> list[Issue]:
    has_unverified = any(
        btn.unverified and btn.request_kind is None for kb in keyboards.values() for btn in kb.all_buttons()
    ) or any(
        btn.unverified and btn.request_kind is None
        for node in nodes.values() if node.keyboard is not None for btn in node.keyboard.all_buttons()
    )
    if has_incomplete_coverage or has_unverified:
        return []

    called_targets = {e.to_node_id for e in edges}
    all_callbacks = _collect_project_callbacks(nodes, keyboards, discovered_callbacks)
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
        if any(callback_matches_route(v, r, d) for r in node.route_patterns("callback") for v, d in all_callbacks):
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


def _normalize_screen_text_key(node: MessageNode) -> str:
    txt = " ".join((getattr(node, "text_template", "") or "").split()).strip().lower()
    return "" if (not txt or txt.startswith("handler ")) else txt


def _is_duplicate_screen_candidate(node: MessageNode) -> bool:
    if not node.keyboard or not node.keyboard.rows or not node.keyboard.name:
        return False
    if getattr(node.keyboard, "keyboard_type", "inline") == "reply" or _is_trivial_utility_keyboard(node.keyboard):
        return False
    kb_name_lower = node.keyboard.name.lower()
    if any(k in kb_name_lower for k in ("back", "cancel", "close", "nav", "назад", "отмена")) and len(node.keyboard.all_buttons()) <= 1:
        return False
    n_id_low = node.id.lower()
    if n_id_low.startswith("cb:") and (n_id_low.endswith("*") or any(tok in n_id_low for tok in _SPA_ACTION_TOKENS)):
        return False
    return not n_id_low.startswith("cmd:/exit")


def lint_duplicate_screens(nodes: dict[str, MessageNode]) -> list[Issue]:
    kb_groups: dict[tuple[str, str, int | None, str], list[MessageNode]] = defaultdict(list)
    for node in nodes.values():
        if not _is_duplicate_screen_candidate(node) or node.keyboard is None:
            continue
        text_key = "__ROOT_HUB__" if base_route_id(node) in ROOT_NODE_IDS else _normalize_screen_text_key(node)
        kb_groups[(node.keyboard.name, node.keyboard.source_file, node.keyboard.line_number, text_key)].append(node)

    issues: list[Issue] = []
    for (kb_name, _, _, _), group_nodes in kb_groups.items():
        deduped_nodes: list[MessageNode] = []
        seen_handlers: set[tuple[str, str | int]] = set()
        for node in group_nodes:
            handler_key = (node.source_file, node.line_number or node.id)
            if handler_key not in seen_handlers:
                seen_handlers.add(handler_key)
                deduped_nodes.append(node)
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


def _register_node_commands(
    nid: str,
    node: MessageNode,
    handled: dict[str, MessageNode],
    patterns: list[RoutePattern],
) -> None:
    if node.routes is not None:
        for route in node.route_patterns("command"):
            if route.match == "exact":
                handled.setdefault(route.value.strip().lstrip("/"), node)
            else:
                patterns.append(route)
        patterns.extend(node.route_patterns("text"))
        return
    if nid.startswith(("cmd:/", "cmd:")):
        raw_cmd = nid.split("cmd:/", 1)[-1] if "cmd:/" in nid else nid.split("cmd:", 1)[-1]
        if clean := re.sub(r"#\d+$", "", raw_cmd.strip()).lstrip("/"):
            handled.setdefault(clean, node)
    elif getattr(node, "trigger_type", "") == "command":
        if clean := re.sub(r"#\d+$", "", getattr(node, "trigger_pattern", "").strip()).lstrip("/"):
            handled.setdefault(clean, node)
    for alias in getattr(node, "aliases", []):
        if alias.startswith("/"):
            handled.setdefault(alias.strip().lstrip("/"), node)


def _collect_handled_commands(nodes: dict[str, MessageNode]) -> tuple[dict[str, MessageNode], list[RoutePattern]]:
    handled: dict[str, MessageNode] = {}
    patterns: list[RoutePattern] = []
    for nid, node in nodes.items():
        _register_node_commands(nid, node, handled, patterns)
    return handled, patterns


def _ghost_command_issue(
    reg_cmd: str,
    ambiguous_menu_commands: bool,
    definite_menu_commands: set[str] | None,
    unparsed_registrations: bool,
    has_partial_handlers: bool,
) -> Issue:
    if unparsed_registrations or has_partial_handlers:
        severity = "warning"
        suffix = " (в проекте есть нераспознанные или частично разобранные фильтры обработчиков; отсутствие обработчика не доказано)."
    else:
        uncertain = ambiguous_menu_commands and reg_cmd not in (definite_menu_commands or set())
        severity = "warning" if uncertain else "error"
        suffix = (
            " (список команд в set_my_commands определён частично/условно)."
            if uncertain
            else " (вызовет тупик у пользователя при клике в меню)."
        )
    return Issue(
        severity=severity,
        issue_type="ghost_command",
        message=f"Команда /{reg_cmd} зарегистрирована в set_my_commands, но не имеет обработчика в коде бота{suffix}",
        node_id=f"cmd:/{reg_cmd}",
    )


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
    handled_commands, handled_patterns = _collect_handled_commands(nodes)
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
        if reg_cmd not in handled_commands and not any(p.matches(f"/{reg_cmd}") for p in handled_patterns):
            issues.append(
                _ghost_command_issue(
                    reg_cmd, ambiguous_menu_commands, definite_menu_commands,
                    unparsed_registrations, has_partial_handlers,
                )
            )
    return issues
