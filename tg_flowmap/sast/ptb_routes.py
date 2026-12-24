"""Извлечение маршрутов и обработчиков python-telegram-bot (PTB)."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tg_flowmap.core.routes import RoutePattern
from tg_flowmap.sast.branch_routes import (
    attr_chain,
    resolve_scope_expr,
    unwrap_regex_pattern_and_flags,
)
from tg_flowmap.sast.decorator_filters import iter_eval_strings
from tg_flowmap.sast.dispatch_parser import DispatchResult
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file

PTB_NON_NAV_HANDLERS = {
    "TypeHandler",
    "InlineQueryHandler",
    "ChosenInlineResultHandler",
    "PreCheckoutQueryHandler",
    "ShippingQueryHandler",
    "PollHandler",
    "PollAnswerHandler",
    "ChatMemberHandler",
    "ChatJoinRequestHandler",
}

_PTB_NON_NAV_FILTER_PARTS = {
    "text", "command", "photo", "document", "video", "voice", "audio",
    "sticker", "location", "contact", "animation", "caption", "forwarded",
    "reply", "status_update", "entity", "chat_type", "user", "chat",
    "game", "invoice", "successful_payment", "video_note", "dice", "poll",
    "venue", "story",
}


def kw_arg(call: ast.Call, *names: str) -> ast.AST | None:
    return next((kw.value for kw in call.keywords if kw.arg in names), None)


def ptb_filter_has_all(expr: ast.AST | None) -> bool:
    if expr is None:
        return False
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Attribute):
            chain = [p.lower() for p in attr_chain(sub)]
            if len(chain) == 2 and chain[0] == "filters" and chain[1] == "all":
                return True
    return False


def is_non_nav_ptb_filter(expr: ast.AST | None) -> bool:
    if expr is None or ptb_filter_has_all(expr):
        return False
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Invert):
        return is_non_nav_ptb_filter(expr.operand)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        if isinstance(expr.op, ast.BitAnd):
            return is_non_nav_ptb_filter(expr.left) or is_non_nav_ptb_filter(expr.right)
        return is_non_nav_ptb_filter(expr.left) and is_non_nav_ptb_filter(expr.right)
    if isinstance(expr, ast.Attribute):
        chain = [p.lower() for p in attr_chain(expr)]
        return bool(chain) and chain[0] == "filters" and chain != ["filters", "all"] and any(
            part in _PTB_NON_NAV_FILTER_PARTS for part in chain[1:]
        )
    if isinstance(expr, ast.Call):
        cname = getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or ""
        if cname.endswith("Filter") or cname.startswith("Filter"):
            return True
        if isinstance(expr.func, ast.Attribute):
            chain = [p.lower() for p in attr_chain(expr.func)]
            return bool(chain) and chain[0] == "filters" and chain[-1] in ("regex", "text")
    return False


def _find_nav_ptb_filter_call(expr: ast.AST | None) -> ast.Call | None:
    """Извлекает `filters.Regex(...)` / `filters.Text(...)` из `BitAnd`-выражения."""
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        chain = [p.lower() for p in attr_chain(expr.func)]
        if chain and chain[0] == "filters" and chain[-1] in ("regex", "text"):
            return expr
        return None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitAnd):
        return _find_nav_ptb_filter_call(expr.left) or _find_nav_ptb_filter_call(expr.right)
    return None


class PtbRouteParser:
    """Разбирает `add_handler`/`add_handlers`, `ConversationHandler` и прочие PTB-обработчики."""

    def __init__(
        self,
        state: AstParseState,
        resolve_dispatch_fn: Callable[..., tuple[str, Path, int, DispatchResult, bool]],
        add_node_fn: Callable[..., None],
    ) -> None:
        self.state = state
        self._resolve_dispatch = resolve_dispatch_fn
        self._add_node = add_node_fn

    def expand_expr_detailed(
        self,
        expr: ast.AST,
        scope_bindings: dict[str, ast.AST],
        visited: set[str] | None = None,
        *,
        conditional: bool = False,
    ) -> tuple[list[tuple[ast.Call, bool]], bool]:
        """Возвращает список вызовов-регистраций с флагом условности и признаком неразрешённости."""
        seen = set() if visited is None else set(visited)
        conditional = conditional or bool(getattr(expr, "_tg_conditional", False))
        if isinstance(expr, ast.Name):
            if expr.id in seen or expr.id not in scope_bindings:
                return [], True
            seen.add(expr.id)
            return self.expand_expr_detailed(scope_bindings[expr.id], scope_bindings, seen, conditional=conditional)
        if isinstance(expr, ast.Call):
            return [(expr, conditional)], False
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            entries, unresolved = expr.elts, False
        elif isinstance(expr, ast.Dict):
            entries, unresolved = expr.values, any(k is None for k in expr.keys)
        else:
            return [], True

        out: list[tuple[ast.Call, bool]] = []
        for entry in entries:
            calls, sub_unresolved = self.expand_expr_detailed(entry, scope_bindings, seen, conditional=conditional)
            out.extend(calls)
            unresolved = unresolved or sub_unresolved
        return out, unresolved

    def _emit_ptb_command(
        self,
        prefix: str,
        clean: str,
        src_path: Path,
        lineno: int,
        dispatch: DispatchResult,
        in_debug_guard: bool,
        is_conditional: bool,
    ) -> None:
        if prefix == "/":
            if in_debug_guard:
                self.state.debug_commands.add(clean)
                return
            self._add_node(
                node_id=f"cmd:/{clean}", title=f"/{clean}",
                text_template=dispatch.text or f"Command /{clean}",
                source_file=src_path, lineno=lineno, trigger_type="command",
                trigger_pattern=f"/{clean}", kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb,
                aliases=[], routes=[RoutePattern("command", f"/{clean}")],
                has_partial_filter=is_conditional, is_toast_only=dispatch.is_toast_only,
            )
            return
        trig = f"{prefix}{clean}"
        self._add_node(
            node_id=f"txt:{trig}", title=trig,
            text_template=dispatch.text or f"Command {trig}",
            source_file=src_path, lineno=lineno, trigger_type="text",
            trigger_pattern=trig, kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb,
            aliases=[trig], routes=[RoutePattern("text", trig)],
            has_partial_filter=is_conditional, is_toast_only=dispatch.is_toast_only,
        )

    def _parse_command_or_prefix_handler(
        self,
        call: ast.Call,
        ctor: str,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        active_constants: dict[str, Any],
        in_debug_guard: bool,
        owner_class: str | None,
        is_conditional: bool,
    ) -> int:
        if ctor == "PrefixHandler":
            pref_expr = resolve_scope_expr(kw_arg(call, "prefix") or (call.args[0] if call.args else None), scope_bindings)
            cmd_expr = kw_arg(call, "command") or (call.args[1] if len(call.args) >= 2 else None)
            cb_expr = kw_arg(call, "callback") or (call.args[2] if len(call.args) >= 3 else None)
            prefixes = iter_eval_strings(pref_expr, active_constants) if pref_expr is not None else []
            if not prefixes:
                return 0
        else:
            prefixes = ["/"]
            cmd_expr = kw_arg(call, "command") or (call.args[0] if call.args else None)
            cb_expr = kw_arg(call, "callback") or (call.args[1] if len(call.args) >= 2 else None)
        cmd_expr = resolve_scope_expr(cmd_expr, scope_bindings)
        cb_expr = resolve_scope_expr(cb_expr, scope_bindings) or cb_expr
        cmds = iter_eval_strings(cmd_expr, active_constants) if cmd_expr is not None else []
        if not cmds:
            return 0
        if cb_expr is not None:
            _, src_path, src_line, dispatch, _ = self._resolve_dispatch(
                cb_expr, filepath, "command", owner_class=owner_class
            )
        else:
            src_path, src_line, dispatch = filepath, getattr(call, "lineno", 0), DispatchResult()
        lineno = src_line or getattr(call, "lineno", 0)
        count = 0
        for prefix in prefixes:
            for raw_cmd in cmds:
                clean = raw_cmd.lstrip("/")
                if clean:
                    self._emit_ptb_command(
                        prefix, clean, src_path, lineno, dispatch, in_debug_guard, is_conditional
                    )
                    count += 1
        return count

    def _parse_callback_handler(
        self,
        call: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        active_constants: dict[str, Any],
        owner_class: str | None,
        is_conditional: bool,
    ) -> int:
        cb_expr = kw_arg(call, "callback") or (call.args[0] if call.args else None)
        pat_expr = kw_arg(call, "pattern") or (call.args[1] if len(call.args) >= 2 else None)
        if cb_expr is None:
            return 0
        cb_expr = resolve_scope_expr(cb_expr, scope_bindings) or cb_expr
        fn_name, src_path, src_line, dispatch, _ = self._resolve_dispatch(
            cb_expr, filepath, "callback", owner_class=owner_class
        )
        lineno = src_line or getattr(call, "lineno", 0)
        if pat_expr is None:
            self._add_node(
                node_id=f"cb:{fn_name}", title=fn_name, text_template=dispatch.text or f"Handler {fn_name}",
                source_file=src_path, lineno=lineno, trigger_type="callback", trigger_pattern=fn_name,
                kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, routes=[RoutePattern("callback", ".*", "regex")],
                has_partial_filter=True, is_toast_only=dispatch.is_toast_only,
            )
            return 1
        pat_expr = resolve_scope_expr(pat_expr, scope_bindings) or pat_expr
        pat, rflags, flags_ok = unwrap_regex_pattern_and_flags(pat_expr, active_constants)
        if not pat:
            return 0
        self._add_node(
            node_id=f"cb:re:{pat}", title=f"re:{pat}", text_template=dispatch.text or f"Handler {fn_name}",
            source_file=src_path, lineno=lineno, trigger_type="callback", trigger_pattern=f"re:{pat}",
            kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb,
            routes=[RoutePattern("callback", pat, "regex", regex_flags=rflags, match_from_start=True)],
            has_partial_filter=is_conditional or (not flags_ok), is_toast_only=dispatch.is_toast_only,
        )
        return 1

    def _parse_conversation_handler(
        self,
        call: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        owner_class: str | None,
        is_conditional: bool,
    ) -> int:
        total = 0
        any_branch = False
        any_unresolved = False
        branches = (
            kw_arg(call, "entry_points") or (call.args[0] if len(call.args) >= 1 else None),
            kw_arg(call, "states") or (call.args[1] if len(call.args) >= 2 else None),
            kw_arg(call, "fallbacks") or (call.args[2] if len(call.args) >= 3 else None),
        )
        for branch_expr in branches:
            if branch_expr is None:
                continue
            any_branch = True
            sub_calls, has_unresolved = self.expand_expr_detailed(branch_expr, scope_bindings)
            if has_unresolved:
                any_unresolved = True
                self.state.unparsed_registrations.append(
                    (filepath, getattr(branch_expr, "lineno", getattr(call, "lineno", 0)), "ConversationHandler")
                )
            for sub_call, branch_cond in sub_calls:
                sub_res = self.parse_handler_call(
                    sub_call, filepath, scope_bindings, in_debug_guard,
                    owner_class=owner_class, is_conditional=(is_conditional or branch_cond),
                )
                if sub_res <= 0:
                    sub_ctor = getattr(sub_call.func, "attr", None) or getattr(sub_call.func, "id", "") or "handler"
                    self.state.unparsed_registrations.append((filepath, getattr(sub_call, "lineno", 0), sub_ctor))
                total += sub_res
        return total if (total > 0 or any_unresolved or not any_branch) else 1

    def _extract_message_filter_patterns(
        self, filters_expr: ast.Call, scope_bindings: dict[str, ast.AST], active_constants: dict[str, Any]
    ) -> tuple[str, list[str], int, bool] | int:
        f_name = getattr(filters_expr.func, "attr", None) or getattr(filters_expr.func, "id", "") or ""
        if f_name.lower() not in ("regex", "text"):
            return 1 if is_non_nav_ptb_filter(filters_expr) else 0
        arg0 = resolve_scope_expr(filters_expr.args[0], scope_bindings) if filters_expr.args else None
        if arg0 is None:
            return 0
        if isinstance(arg0, ast.Call) and getattr(arg0.func, "attr", None) == "compile" and arg0.args:
            pat_val, pat_flags, flags_ok = unwrap_regex_pattern_and_flags(arg0, active_constants)
            return (f_name.lower(), [pat_val], pat_flags, flags_ok) if pat_val else 0
        patterns = iter_eval_strings(arg0, active_constants)
        return (f_name.lower(), patterns, 0, True) if patterns else 0

    def _parse_message_handler(
        self,
        call: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        active_constants: dict[str, Any],
        owner_class: str | None,
        is_conditional: bool,
    ) -> int:
        filters_expr = kw_arg(call, "filters") or (call.args[0] if len(call.args) >= 1 else None)
        cb_expr = kw_arg(call, "callback") or (call.args[1] if len(call.args) >= 2 else None)
        if filters_expr is None or cb_expr is None:
            return 0
        filters_expr = resolve_scope_expr(filters_expr, scope_bindings)
        if filters_expr is None:
            return 0
        if not isinstance(filters_expr, ast.Call):
            nav_call = _find_nav_ptb_filter_call(filters_expr)
            if nav_call is None:
                return 1 if is_non_nav_ptb_filter(filters_expr) else 0
            filters_expr = nav_call
        extracted = self._extract_message_filter_patterns(filters_expr, scope_bindings, active_constants)
        if isinstance(extracted, int):
            return extracted
        filter_kind, patterns, pat_flags, flags_ok = extracted
        fn_name, src_path, src_line, dispatch, _ = self._resolve_dispatch(
            cb_expr, filepath, "message", owner_class=owner_class
        )
        lineno = src_line or getattr(call, "lineno", 0)
        for pat in patterns:
            if filter_kind == "regex":
                route = RoutePattern("text", pat, "regex", regex_flags=pat_flags)
                node_id, title, trig_type, trig_pat, aliases = f"txt:re:{pat}", f"re:{pat}", "text_pattern", f"re:{pat}", []
            else:
                route = RoutePattern("text", pat, "exact")
                node_id, title, trig_type, trig_pat, aliases = f"txt:{pat}", pat, "text", pat, [pat]
            self._add_node(
                node_id=node_id, title=title, text_template=dispatch.text or f"Handler {fn_name}",
                source_file=src_path, lineno=lineno, trigger_type=trig_type, trigger_pattern=trig_pat,
                kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, aliases=aliases, routes=[route],
                has_partial_filter=is_conditional or (not flags_ok), is_toast_only=dispatch.is_toast_only,
            )
        return len(patterns)

    def parse_handler_call(
        self,
        call: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        owner_class: str | None = None,
        is_conditional: bool = False,
    ) -> int:
        ctor = getattr(call.func, "attr", None) or getattr(call.func, "id", "") or ""
        active_constants = get_constants_for_file(self.state, filepath)
        if ctor in ("CommandHandler", "PrefixHandler"):
            return self._parse_command_or_prefix_handler(
                call, ctor, filepath, scope_bindings, active_constants, in_debug_guard, owner_class, is_conditional
            )
        if ctor == "CallbackQueryHandler":
            return self._parse_callback_handler(
                call, filepath, scope_bindings, active_constants, owner_class, is_conditional
            )
        if ctor == "ConversationHandler":
            return self._parse_conversation_handler(
                call, filepath, scope_bindings, in_debug_guard, owner_class, is_conditional
            )
        if ctor in PTB_NON_NAV_HANDLERS:
            return 1
        if ctor == "MessageHandler":
            return self._parse_message_handler(call, filepath, scope_bindings, active_constants, owner_class, is_conditional)
        return 0

    def inspect_add_handler(
        self,
        node: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        owner_class: str | None = None,
    ) -> bool:
        assert isinstance(node.func, ast.Attribute)
        target_expr = (
            kw_arg(node, "handlers" if node.func.attr == "add_handlers" else "handler")
            or (node.args[0] if node.args else None)
        )
        if target_expr is None:
            return False
        calls, has_unresolved = self.expand_expr_detailed(target_expr, scope_bindings)
        has_tg_framework = bool(self.state.file_frameworks.get(str(filepath)))
        if not calls:
            return has_tg_framework and not has_unresolved
        if has_unresolved and has_tg_framework:
            self.state.unparsed_registrations.append((filepath, getattr(node, "lineno", 0), node.func.attr))
        handled = 0
        for sub_call, is_cond in calls:
            sub_res = self.parse_handler_call(
                sub_call, filepath, scope_bindings, in_debug_guard, owner_class=owner_class, is_conditional=is_cond
            )
            if sub_res <= 0 and has_tg_framework:
                sub_ctor = getattr(sub_call.func, "attr", None) or getattr(sub_call.func, "id", "") or node.func.attr
                self.state.unparsed_registrations.append((filepath, getattr(sub_call, "lineno", 0), sub_ctor))
            handled += sub_res
        return handled > 0 or (has_tg_framework and bool(calls))
