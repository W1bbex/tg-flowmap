from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, List, Optional, Tuple

from tg_flowmap.sast.evaluator import _ast_to_value

_CALLBACK_VAR_NAMES = ("data", "call_data", "callback_data", "cb_data", "query_data")
_TEXT_VAR_NAMES = (
    "text",
    "lower_text",
    "msg_text",
    "message_text",
    "cmd",
    "command",
    "user_msg",
    "user_text",
    "raw_text",
    "input_text",
)


def _unwrap_operand(node: ast.AST) -> ast.AST:
    """Unwraps string normalization calls (.lower(), .strip(), .casefold(), etc.)."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in ("lower", "strip", "lstrip", "rstrip", "casefold", "capitalize"):
            node = node.func.value
        else:
            break
    return node


def _classify_operand_source(node: ast.AST) -> Optional[str]:
    """Classifies AST operand as data/callback ('callback') or message text/command ('command')."""
    node = _unwrap_operand(node)
    if isinstance(node, ast.Name):
        name = node.id.lower()
        if name in _CALLBACK_VAR_NAMES:
            return "callback"
        if name in _TEXT_VAR_NAMES:
            return "command"
    elif isinstance(node, ast.Attribute):
        attr = node.attr.lower()
        if attr in ("data", "callback_data"):
            return "callback"
        if attr in ("text", "caption"):
            return "command"
    return None


def _extract_compare_routes(compare: ast.Compare, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    routes: List[Tuple[str, str]] = []
    left_kind = _classify_operand_source(compare.left)
    left_val = _ast_to_value(compare.left, {}, active_constants)

    for op, comp in zip(compare.ops, compare.comparators):
        comp_kind = _classify_operand_source(comp)
        comp_val = _ast_to_value(comp, {}, active_constants)

        if isinstance(op, ast.Eq):
            if left_kind and comp_val is not None:
                val_str = str(comp_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, left_kind))
            elif comp_kind and left_val is not None:
                val_str = str(left_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, comp_kind))
        elif isinstance(op, ast.In):
            if left_kind:
                if isinstance(comp, (ast.Set, ast.List, ast.Tuple)):
                    for elt in comp.elts:
                        val = _ast_to_value(elt, {}, active_constants)
                        if val is not None:
                            val_str = str(val).strip("'\"")
                            if val_str and not val_str.startswith("$"):
                                routes.append((val_str, left_kind))
                elif isinstance(comp_val, (set, list, tuple)):
                    for item in comp_val:
                        if item is not None:
                            val_str = str(item).strip("'\"")
                            if val_str and not val_str.startswith("$"):
                                routes.append((val_str, left_kind))
            elif comp_kind and left_val is not None:
                val_str = str(left_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, comp_kind))
    return routes


def _extract_startswith_routes(call_node: ast.Call, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    if not isinstance(call_node.func, ast.Attribute) or call_node.func.attr != "startswith" or not call_node.args:
        return []
    val_kind = _classify_operand_source(call_node.func.value)
    if not val_kind:
        return []
    val = _ast_to_value(call_node.args[0], {}, active_constants)
    if val is None:
        return []
    val_items = list(val) if isinstance(val, (tuple, list, set)) else [val]
    routes: List[Tuple[str, str]] = []
    for item in val_items:
        if item is None:
            continue
        val_str = str(item).strip("'\"")
        if not val_str or val_str.startswith("$"):
            continue
        routes.append((f"{val_str}*" if val_kind == "callback" else val_str, val_kind))
    return routes


def _iter_eval_strings(node: ast.AST, active_constants: dict[str, Any]) -> List[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out: List[str] = []
        for elt in node.elts:
            val = _ast_to_value(elt, {}, active_constants)
            if isinstance(val, str) and val and not val.startswith("$"):
                out.append(val)
        return out
    val = _ast_to_value(node, {}, active_constants)
    if isinstance(val, str) and val and not val.startswith("$"):
        return [val]
    if isinstance(val, (list, tuple, set)):
        return [str(v) for v in val if v is not None and not str(v).startswith("$")]
    return []


def _decorator_has_state_filter(dec: ast.AST) -> bool:
    for node in ast.walk(dec):
        if isinstance(node, ast.Name) and "state" in node.id.lower():
            return True
        if isinstance(node, ast.Attribute) and "state" in node.attr.lower():
            return True
    return False


def _extract_callback_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[str]:
    routes: List[str] = []
    for node in ast.walk(dec):
        if isinstance(node, ast.Compare):
            for val, kind in _extract_compare_routes(node, active_constants):
                if kind == "callback" and val not in routes:
                    routes.append(val)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "startswith":
                for val, kind in _extract_startswith_routes(node, active_constants):
                    if kind == "callback" and val not in routes:
                        routes.append(val)
            elif attr == "in_" and node.args and _classify_operand_source(node.func.value) == "callback":
                for item in _iter_eval_strings(node.args[0], active_constants):
                    if item not in routes:
                        routes.append(item)
            elif attr == "filter":
                factory_name = getattr(node.func.value, "id", "") or getattr(node.func.value, "attr", "")
                if not factory_name:
                    continue
                found_actions: List[str] = []
                for kw in node.keywords:
                    if kw.arg in ("action", "act", "type"):
                        for act in _iter_eval_strings(kw.value, active_constants):
                            found_actions.append(act)
                for arg in node.args:
                    for sub in ast.walk(arg):
                        if isinstance(sub, ast.Compare) and getattr(sub.left, "attr", "") in ("action", "act", "type"):
                            for comp in sub.comparators:
                                for act in _iter_eval_strings(comp, active_constants):
                                    found_actions.append(act)
                        elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "in_" and sub.args:
                            if getattr(sub.func.value, "attr", "") in ("action", "act", "type"):
                                for act in _iter_eval_strings(sub.args[0], active_constants):
                                    found_actions.append(act)
                if found_actions:
                    for act in found_actions:
                        cand = f"{factory_name}:{act}"
                        if cand not in routes:
                            routes.append(cand)
                else:
                    cand = f"{factory_name}:*"
                    if cand not in routes:
                        routes.append(cand)
    if routes:
        return routes
    if _decorator_has_state_filter(dec):
        return []
    return _extract_callback_decorator_routes(ast.unparse(dec) if hasattr(ast, "unparse") else "", func_name)


def _extract_command_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[Tuple[str, str]]:
    commands: List[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()

    def _add(pat: str, kind: str) -> None:
        key = (pat, kind)
        if pat and key not in seen:
            seen.add(key)
            commands.append(key)

    for node in ast.walk(dec):
        if isinstance(node, ast.Call):
            call_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if call_name == "CommandStart":
                _add("start", "command")
            elif call_name == "Command":
                for arg in node.args:
                    for cmd in _iter_eval_strings(arg, active_constants):
                        _add(cmd.lstrip("/"), "command")
                for kw in node.keywords:
                    if kw.arg == "commands":
                        for cmd in _iter_eval_strings(kw.value, active_constants):
                            _add(cmd.lstrip("/"), "command")
            elif call_name == "in_" and isinstance(node.func, ast.Attribute) and node.args:
                if _classify_operand_source(node.func.value) == "command":
                    for item in _iter_eval_strings(node.args[0], active_constants):
                        if item.startswith("/"):
                            _add(item.lstrip("/"), "command")
                        else:
                            _add(item, "text")
            elif (
                call_name in ("startswith", "endswith", "contains", "regexp")
                and isinstance(node.func, ast.Attribute)
                and _classify_operand_source(node.func.value) == "command"
            ):
                pattern_nodes = list(node.args[:1])
                if not pattern_nodes and call_name == "regexp":
                    pattern_nodes = [kw.value for kw in node.keywords if kw.arg == "pattern"]
                for p_node in pattern_nodes:
                    for item in _iter_eval_strings(p_node, active_constants):
                        if call_name == "startswith":
                            _add(f"{item}*", "text_pattern")
                        elif call_name == "endswith":
                            _add(f"*{item}", "text_pattern")
                        elif call_name == "contains":
                            _add(f"*{item}*", "text_pattern")
                        elif call_name == "regexp":
                            _add(f"re:{item}", "text_pattern")
            else:
                for kw in node.keywords:
                    if kw.arg == "commands":
                        for cmd in _iter_eval_strings(kw.value, active_constants):
                            _add(cmd.lstrip("/"), "command")
        elif isinstance(node, ast.Compare):
            for val, kind in _extract_compare_routes(node, active_constants):
                if kind == "command":
                    if val.startswith("/"):
                        _add(val.lstrip("/"), "command")
                    else:
                        _add(val, "text")
    if not commands and not _decorator_has_state_filter(dec):
        if func_name.startswith("cmd_") or func_name.startswith("command_"):
            _add(func_name.split("_", 1)[1], "command")
        elif func_name in ("start", "start_handler", "start_command"):
            _add("start", "command")
    return commands


def _extract_callback_decorator_routes(dec_str: str, func_name: str) -> List[str]:
    routes: List[str] = []
    for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', dec_str):
        routes.append(m.group(1))
    for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']', dec_str):
        routes.append(f"{m.group(1)}*")
    for m in re.finditer(r'F\.data\.in_\(\s*[\[\(\{]([^\]\)\}]+)[\]\)\}]\s*\)', dec_str):
        for item in re.finditer(r'["\']([\w:-]+)["\']', m.group(1)):
            routes.append(item.group(1))
    for m in re.finditer(r'(\w+Callback\w*)\.filter\(([^)]*)\)', dec_str):
        factory_name = m.group(1)
        act_m = re.search(r'action\s*==\s*["\']([\w:-]+)["\']', m.group(2))
        routes.append(f"{factory_name}:{act_m.group(1)}" if act_m else f"{factory_name}:*")
    return routes


def _extract_command_decorator_routes(dec_str: str, func_name: str) -> List[str]:
    commands: List[str] = []
    for m in re.finditer(r'Command\(\s*([^)]+)\)', dec_str):
        for item in re.finditer(r'["\']([\w-]+)["\']', m.group(1)):
            commands.append(item.group(1))
    for m in re.finditer(r'commands\s*=\s*\[([^\]]+)\]', dec_str):
        for item in re.finditer(r'["\']([\w-]+)["\']', m.group(1)):
            commands.append(item.group(1))
    if re.search(r'\bCommandStart\b', dec_str):
        commands.append("start")
    for m in re.finditer(r'["\']/([\w-]+)["\']', dec_str):
        if any(k in dec_str for k in ("==", "in", "equals")):
            commands.append(m.group(1))
    if not commands and (func_name.startswith("cmd_") or func_name.startswith("command_")):
        commands.append(func_name.split("_", 1)[1])
    elif not commands and func_name in ("start", "start_handler", "start_command"):
        commands.append("start")
    return commands


class RouteExtractorMixin:
    """Mixin inspecting if-routes, match-routes, and aiogram/telebot decorated handlers."""

    def _extract_handlers(self, tree: ast.AST, filepath: Path) -> None:
        """Finds if-else blocks, match-case, or decorators handling callback_data or commands."""
        self.state.current_filepath = filepath
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                self._inspect_if_route(node, filepath)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                self._inspect_match_route(node, filepath)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._inspect_decorated_handler(node, filepath)

    def _inspect_match_route(self, match_node: Any, filepath: Path) -> None:
        """Handles Python 3.10+ match ... case statements."""
        subject = getattr(match_node, "subject", None)
        kind = _classify_operand_source(subject)
        if kind is None:
            sub_name = getattr(subject, "id", "") or getattr(subject, "attr", "")
            if sub_name in ("data", "call_data", "callback_data"):
                kind = "callback"
            else:
                return

        active_constants = self._get_constants_for_file(filepath)
        for case in getattr(match_node, "cases", []):
            pattern = case.pattern
            patterns = pattern.patterns if hasattr(ast, "MatchOr") and isinstance(pattern, ast.MatchOr) else [pattern]
            route_vals = [
                str(val)
                for p in patterns
                if hasattr(ast, "MatchValue") and isinstance(p, ast.MatchValue)
                for val in [_ast_to_value(p.value, {}, active_constants)]
                if val and not str(val).startswith("$")
            ]
            if not route_vals:
                continue
            text_template, kb_ref, inline_kb = self._find_message_dispatch(case.body, filepath)
            for route_val in route_vals:
                if kind == "callback":
                    node_id = f"cb:{route_val}"
                    title = route_val
                    trigger_type = "callback"
                    trigger_pattern = route_val
                    aliases: List[str] = []
                elif route_val.startswith("/"):
                    c_clean = route_val.lstrip("/")
                    node_id = f"cmd:/{c_clean}"
                    title = f"/{c_clean}"
                    trigger_type = "command"
                    trigger_pattern = f"/{c_clean}"
                    aliases = []
                else:
                    node_id = f"txt:{route_val}"
                    title = route_val
                    trigger_type = "text"
                    trigger_pattern = route_val
                    aliases = [route_val]
                self._add_node(
                    node_id=node_id,
                    title=title,
                    text_template=text_template or f"Экран {route_val}",
                    source_file=filepath,
                    lineno=getattr(case.pattern, "lineno", 0),
                    trigger_type=trigger_type,
                    trigger_pattern=trigger_pattern,
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    aliases=aliases,
                )

    def _inspect_if_route(self, if_node: ast.If, filepath: Path) -> None:
        route_keys = self._extract_route_conditions(if_node.test)
        if not route_keys:
            return

        text_template, kb_ref, inline_kb = self._find_message_dispatch(if_node.body, filepath)
        canonical_key, trigger_type = route_keys[0]
        for k, t in route_keys:
            if k.startswith("/") or k in ("start", "menu", "exit", "quit"):
                canonical_key, trigger_type = k, t
                break

        if trigger_type == "command":
            c_clean = canonical_key.lstrip("/")
            node_id = f"cmd:/{c_clean}"
            title_str = f"/{c_clean}" if canonical_key.startswith("/") else canonical_key
            trigger_pattern = f"/{c_clean}"
        else:
            node_id = f"cb:{canonical_key}"
            title_str = canonical_key
            trigger_pattern = canonical_key

        aliases = [k for k, _ in route_keys if k != canonical_key]
        if trigger_type == "command" and not canonical_key.startswith("/") and canonical_key not in aliases:
            aliases.append(canonical_key)

        if aliases:
            title_str = f"{title_str} ({', '.join(aliases[:2])})"

        self._add_node(
            node_id=node_id,
            title=title_str,
            text_template=text_template or f"Экран {canonical_key}",
            source_file=filepath,
            lineno=if_node.lineno,
            trigger_type=trigger_type,
            trigger_pattern=trigger_pattern,
            kb_ref=kb_ref,
            inline_kb=inline_kb,
            aliases=aliases,
            callback_aliases=[
                key for key, kind in route_keys
                if kind == "callback" and (key, kind) != (canonical_key, trigger_type)
            ],
        )

    @staticmethod
    def _flatten_and_operands(node: ast.AST) -> List[ast.AST]:
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            out: List[ast.AST] = []
            for sub in node.values:
                out.extend(RouteExtractorMixin._flatten_and_operands(sub))
            return out
        return [node]

    @staticmethod
    def _intersect_kind_values(existing: List[str], incoming: List[str]) -> List[str]:
        matched: List[str] = []
        for val_a in existing:
            for val_b in incoming:
                cand: Optional[str] = None
                if val_a == val_b:
                    cand = val_a
                elif val_a.endswith("*") and len(val_a) > 1 and val_b.endswith("*") and len(val_b) > 1:
                    pa, pb = val_a[:-1], val_b[:-1]
                    if pa.startswith(pb):
                        cand = val_a
                    elif pb.startswith(pa):
                        cand = val_b
                elif val_a.endswith("*") and len(val_a) > 1:
                    if val_b.startswith(val_a[:-1]):
                        cand = val_b
                elif val_b.endswith("*") and len(val_b) > 1:
                    if val_a.startswith(val_b[:-1]):
                        cand = val_a
                if cand is not None and cand not in matched:
                    matched.append(cand)
        return matched

    def _extract_route_conditions(self, test_node: ast.AST) -> List[Tuple[str, str]]:
        if isinstance(test_node, ast.BoolOp):
            if isinstance(test_node.op, ast.Or):
                routes: List[Tuple[str, str]] = []
                seen: set[Tuple[str, str]] = set()
                for val_sub in test_node.values:
                    for item in self._extract_route_conditions(val_sub):
                        if item not in seen:
                            seen.add(item)
                            routes.append(item)
                return routes

            if isinstance(test_node.op, ast.And):
                merged_by_kind: dict[str, List[str]] = {}
                for operand in self._flatten_and_operands(test_node):
                    sub_routes = self._extract_route_conditions(operand)
                    if not sub_routes:
                        continue
                    op_by_kind: dict[str, List[str]] = {}
                    for val, kind in sub_routes:
                        vals = op_by_kind.setdefault(kind, [])
                        if val not in vals:
                            vals.append(val)
                    for kind, vals in op_by_kind.items():
                        if kind not in merged_by_kind:
                            merged_by_kind[kind] = vals
                        else:
                            narrowed = self._intersect_kind_values(merged_by_kind[kind], vals)
                            if not narrowed:
                                return []
                            merged_by_kind[kind] = narrowed
                return [(val, kind) for kind, vals in merged_by_kind.items() for val in vals]

        active_constants = self._get_constants_for_file()
        if isinstance(test_node, ast.Compare):
            return _extract_compare_routes(test_node, active_constants)
        if isinstance(test_node, ast.Call):
            return _extract_startswith_routes(test_node, active_constants)
        return []

    @staticmethod
    def _decorator_kind(dec: ast.AST) -> str:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (getattr(target, "attr", None) or getattr(target, "id", "") or "").lower()
        if "callback" in name:
            return "callback"
        if "message" in name or "command" in name:
            return "message"
        return ""

    def _inspect_decorated_handler(self, func_node: ast.FunctionDef | ast.AsyncFunctionDef, filepath: Path) -> None:
        """Handles aiogram / telebot decorators: `@dp.callback_query(...)` or `@dp.message(Command(...))`."""
        active_constants = self._get_constants_for_file(filepath)
        for dec in func_node.decorator_list:
            dec_kind = self._decorator_kind(dec)

            if dec_kind == "callback":
                routes = _extract_callback_decorator_routes_ast(dec, func_node.name, active_constants)
                if not routes:
                    continue
                text_template, kb_ref, inline_kb = self._find_message_dispatch(func_node.body, filepath)
                for route_name in routes:
                    self._add_node(
                        node_id=f"cb:{route_name}",
                        title=route_name,
                        text_template=text_template or f"Handler {func_node.name}",
                        source_file=filepath,
                        lineno=func_node.lineno,
                        trigger_type="callback",
                        trigger_pattern=route_name,
                        kb_ref=kb_ref,
                        inline_kb=inline_kb,
                    )
            elif dec_kind == "message":
                commands = _extract_command_decorator_routes_ast(dec, func_node.name, active_constants)
                if not commands:
                    continue
                text_template, kb_ref, inline_kb = self._find_message_dispatch(func_node.body, filepath)
                for pat, msg_kind in commands:
                    if msg_kind == "command":
                        c_clean = pat.lstrip("/")
                        node_id = f"cmd:/{c_clean}"
                        title = f"/{c_clean}"
                        trigger_type = "command"
                        trigger_pattern = f"/{c_clean}"
                        aliases: List[str] = []
                        fallback_title = f"Command /{c_clean}"
                    elif msg_kind == "text_pattern":
                        node_id = f"txt:{pat}"
                        title = pat
                        trigger_type = "text_pattern"
                        trigger_pattern = pat
                        aliases = []
                        fallback_title = f"Handler {func_node.name}"
                    else:
                        node_id = f"txt:{pat}"
                        title = pat
                        trigger_type = "text"
                        trigger_pattern = pat
                        aliases = [pat]
                        fallback_title = f"Handler {func_node.name}"
                    self._add_node(
                        node_id=node_id,
                        title=title,
                        text_template=text_template or fallback_title,
                        source_file=filepath,
                        lineno=func_node.lineno,
                        trigger_type=trigger_type,
                        trigger_pattern=trigger_pattern,
                        kb_ref=kb_ref,
                        inline_kb=inline_kb,
                        aliases=aliases,
                    )
