from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.evaluator import ast_to_value


@dataclass(frozen=True)
class BuilderAdjust:
    """Row layout configuration extracted from `builder.adjust(*sizes, repeat=...)`."""

    sizes: list[int]
    repeat: bool = True


def _normalize_adjust(raw_adj: Any, default_size: int) -> tuple[list[int], bool]:
    if isinstance(raw_adj, BuilderAdjust):
        return raw_adj.sizes, raw_adj.repeat
    if isinstance(raw_adj, tuple) and len(raw_adj) == 2:
        sizes, repeat = raw_adj
        return [s for s in sizes if type(s) is int and s > 0], bool(repeat)
    if isinstance(raw_adj, list):
        return [s for s in raw_adj if type(s) is int and s > 0], True
    if type(raw_adj) is int and raw_adj > 0:
        return [raw_adj], True
    return ([default_size] if default_size > 0 else []), True


def _layout_buttons(btn_list: list[Button], sizes: list[int], repeat: bool = True) -> list[list[Button]]:
    if not btn_list:
        return []
    if not sizes:
        return [list(btn_list)]
    rows: list[list[Button]] = []
    idx = 0
    total = len(btn_list)
    for size in sizes:
        if idx >= total:
            break
        rows.append(btn_list[idx : idx + size])
        idx += size
    if idx < total:
        if repeat:
            last_size = sizes[-1]
            while idx < total:
                rows.append(btn_list[idx : idx + last_size])
                idx += last_size
        else:
            rows.append(btn_list[idx:])
    return rows


def iter_scope_nodes(root: ast.AST) -> Iterator[ast.AST]:
    """Yields AST nodes within the current scope without descending into nested defs or classes."""
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        yield node
        for child in reversed(list(ast.iter_child_nodes(node))):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.append(child)


def extract_receiver_name(node: ast.AST | None) -> str:
    """Extracts a dotted identifier for Name or Attribute receivers like `builder` or `self.builder`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        curr: ast.AST = node
        while isinstance(curr, ast.Attribute):
            parts.append(curr.attr)
            curr = curr.value
        if isinstance(curr, ast.Name):
            parts.append(curr.id)
            return ".".join(reversed(parts))
        if parts:
            return ".".join(reversed(parts))
    return ""


def detect_builder_type(call_node: ast.Call) -> str | None:
    """Detects 'reply' or 'inline' keyboard builder type from a constructor call."""
    call_name = getattr(call_node.func, "id", "") or getattr(call_node.func, "attr", "")
    low = call_name.lower()
    if "reply" in low:
        return "reply"
    if "inline" in low:
        return "inline"
    return None


def detect_chain_builder_type(call_node: ast.Call) -> str | None:
    """Detects 'reply' or 'inline' keyboard builder type across chained builder calls."""
    curr: ast.AST = call_node
    while isinstance(curr, ast.Call):
        detected = detect_builder_type(curr)
        if detected:
            return detected
        if isinstance(curr.func, ast.Attribute):
            curr = curr.func.value
        else:
            break
    return None


def _iter_starred_asts(
    expr: ast.AST,
    local_vars: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]] | None,
    ast_nodes_map: dict[str, list[ast.AST]] | None = None,
) -> list[ast.AST]:
    if isinstance(expr, (ast.List, ast.Tuple)):
        return list(expr.elts)
    if isinstance(expr, ast.ListComp):
        return [expr]
    if isinstance(expr, ast.Name):
        out: list[ast.AST] = []
        bound = (
            ast_nodes_map.get(expr.id)
            if (ast_nodes_map and expr.id in ast_nodes_map)
            else local_vars.get(expr.id)
        )
        items = bound if isinstance(bound, list) else ([bound] if bound is not None else [])
        for item in items:
            if isinstance(item, (ast.List, ast.Tuple)):
                out.extend(item.elts)
            elif isinstance(item, ast.ListComp):
                out.append(item)
        if list_mutations and expr.id in list_mutations:
            out.extend(list_mutations[expr.id])
        return out
    if isinstance(expr, ast.Call):
        return [expr]
    return []


def collect_assigned_builder_call(
    target_names: list[str],
    val_node: ast.AST,
    builders: dict[str, list[Button]],
    builder_types: dict[str, str],
    builder_adjust: dict[str, BuilderAdjust],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]] | None = None,
    parse_buttons_fn: Callable[[ast.AST, dict[str, Any]], list[Button]] | None = None,
    local_body_nodes: dict[str, list[ast.AST]] | None = None,
) -> None:
    """Collects builder type and chained button/adjust operations from assigned builder calls."""
    if not isinstance(val_node, ast.Call) or not target_names:
        return
    b_type = detect_chain_builder_type(val_node)
    root_name, chain = unwind_call_chain(val_node)
    if any(method == "as_markup" for method, _ in chain):
        return
    if b_type is None and root_name and root_name in builder_types:
        b_type = builder_types[root_name]
    has_builder_ops = any(method in ("add", "button", "row", "insert", "adjust") for method, _ in chain)
    for target_name in target_names:
        if b_type:
            builder_types[target_name] = b_type
        if has_builder_ops:
            if root_name and root_name != target_name:
                if root_name in builders and target_name not in builders:
                    builders[target_name] = list(builders[root_name])
                if root_name in builder_adjust and target_name not in builder_adjust:
                    builder_adjust[target_name] = builder_adjust[root_name]
            collect_builder_chain(
                var_name=target_name,
                chain=chain,
                builders=builders,
                builder_adjust=builder_adjust,
                parse_button_fn=parse_button_fn,
                local_vars=local_vars,
                active_constants=active_constants,
                list_mutations=list_mutations,
                parse_buttons_fn=parse_buttons_fn,
                local_body_nodes=local_body_nodes,
            )


def unwind_call_chain(call_node: ast.Call) -> tuple[str | None, list[tuple[str, ast.Call]]]:
    """Unwinds a method call chain like `builder.button(...).adjust(...)`
    into `(root_name, [(method_name, call_node), ...])`.
    """
    chain: list[tuple[str, ast.Call]] = []
    curr: ast.AST = call_node
    while isinstance(curr, ast.Call) and isinstance(curr.func, ast.Attribute):
        chain.append((curr.func.attr, curr))
        curr = curr.func.value
    if isinstance(curr, (ast.Name, ast.Attribute)):
        root_name = extract_receiver_name(curr)
        return (root_name or None), list(reversed(chain))
    if isinstance(curr, ast.Call):
        func_name = getattr(curr.func, "id", None) or getattr(curr.func, "attr", "")
        lineno = getattr(curr, "lineno", 0)
        return f"__builder_{func_name}_{lineno}", list(reversed(chain))
    return None, []


def _apply_builder_adjust(
    var_name: str,
    call: ast.Call,
    builder_adjust: dict[str, BuilderAdjust],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> None:
    sizes = [
        adj_val
        for arg in call.args
        if type(adj_val := ast_to_value(arg, local_vars, active_constants)) is int and adj_val > 0
    ]
    if not sizes:
        return
    repeat = True
    for kw in call.keywords:
        if kw.arg == "repeat":
            rep_val = ast_to_value(kw.value, local_vars, active_constants)
            if isinstance(rep_val, bool):
                repeat = rep_val
    builder_adjust[var_name] = BuilderAdjust(sizes=sizes, repeat=repeat)


def _append_builder_buttons(
    target_list: list[Button],
    call: ast.Call,
    method: str,
    parse_arg_buttons: Callable[[ast.AST], list[Button]],
    local_vars: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]] | None,
    local_body_nodes: dict[str, list[ast.AST]] | None,
) -> None:
    if method == "button":
        target_list.extend(parse_arg_buttons(call))
        return
    for arg in call.args:
        if isinstance(arg, ast.Starred):
            for item in _iter_starred_asts(arg.value, local_vars, list_mutations, local_body_nodes):
                target_list.extend(parse_arg_buttons(item))
        else:
            target_list.extend(parse_arg_buttons(arg))


def collect_builder_chain(
    var_name: str,
    chain: list[tuple[str, ast.Call]],
    builders: dict[str, list[Button]],
    builder_adjust: dict[str, BuilderAdjust],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]] | None = None,
    parse_buttons_fn: Callable[[ast.AST, dict[str, Any]], list[Button]] | None = None,
    local_body_nodes: dict[str, list[ast.AST]] | None = None,
) -> None:
    """Applies chained `.add()`, `.button()`, `.row()`, `.insert()`, `.adjust()`, and `.append()`/.extend() calls."""
    def _parse_arg_buttons(node: ast.AST) -> list[Button]:
        if parse_buttons_fn is not None:
            return parse_buttons_fn(node, local_vars)
        btn = parse_button_fn(node, local_vars)
        return [btn] if btn is not None else []

    for method, call in chain:
        if list_mutations is not None and method in ("append", "extend") and call.args:
            items = (
                call.args[0].elts
                if method == "extend" and isinstance(call.args[0], (ast.List, ast.Tuple))
                else [call.args[0]]
            )
            list_mutations.setdefault(var_name, []).extend(items)
        elif method in ("add", "button", "row", "insert"):
            _append_builder_buttons(
                builders.setdefault(var_name, []), call, method,
                _parse_arg_buttons, local_vars, list_mutations, local_body_nodes,
            )
        elif method == "adjust" and call.args:
            _apply_builder_adjust(var_name, call, builder_adjust, local_vars, active_constants)


def build_keyboard_from_builder(
    b_name: str,
    builders: dict[str, list[Button]],
    builder_adjust: dict[str, BuilderAdjust],
    builder_types: dict[str, str],
    kb_name: str,
    filepath: Path | str,
    lineno: int,
) -> Keyboard | None:
    """Constructs a `Keyboard` object from collected builder buttons and `.adjust()` row layout."""
    if not b_name or b_name not in builders or not builders[b_name]:
        return None
    btn_list = builders[b_name]
    sizes, repeat = _normalize_adjust(builder_adjust.get(b_name), len(btn_list))
    rows = _layout_buttons(btn_list, sizes, repeat=repeat)
    if not rows:
        return None
    b_type = builder_types.get(b_name, "inline")
    return Keyboard(
        name=kb_name,
        rows=rows,
        keyboard_type=b_type,
        source_file=str(filepath),
        line_number=lineno,
    )


def resolve_as_markup_call(
    call_node: ast.Call,
    builders: dict[str, list[Button]],
    builder_adjust: dict[str, BuilderAdjust],
    builder_types: dict[str, str],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    kb_name: str,
    filepath: Path | str,
    lineno: int,
    parse_buttons_fn: Callable[[ast.AST, dict[str, Any]], list[Button]] | None = None,
) -> Keyboard | None:
    """Resolves `builder.as_markup()` including inline chained builder calls."""
    b_obj = getattr(call_node.func, "value", None)
    b_name = extract_receiver_name(b_obj)
    if not b_name and isinstance(b_obj, ast.Call):
        root_id, chain = unwind_call_chain(b_obj)
        if root_id:
            b_name = root_id
            b_type = detect_chain_builder_type(b_obj)
            if b_type:
                builder_types[b_name] = b_type
            collect_builder_chain(
                var_name=b_name,
                chain=chain,
                builders=builders,
                builder_adjust=builder_adjust,
                parse_button_fn=parse_button_fn,
                local_vars=local_vars,
                active_constants=active_constants,
                parse_buttons_fn=parse_buttons_fn,
            )
    return build_keyboard_from_builder(
        b_name=b_name,
        builders=builders,
        builder_adjust=builder_adjust,
        builder_types=builder_types,
        kb_name=kb_name,
        filepath=filepath,
        lineno=lineno,
    )


def _bind_assigned_target(
    targets: list[str],
    val_node: ast.AST,
    *,
    builders: dict[str, list[Button]],
    builder_types: dict[str, str],
    builder_adjust: dict[str, BuilderAdjust],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]],
    local_body_nodes: dict[str, list[ast.AST]] | None,
    evaluate_assigned: bool,
    parse_buttons_fn: Callable[[ast.AST, dict[str, Any]], list[Button]] | None,
) -> None:
    if isinstance(val_node, ast.Await):
        val_node = val_node.value
    if local_body_nodes is not None:
        for target_name in targets:
            local_body_nodes.setdefault(target_name, []).append(val_node)
    if evaluate_assigned:
        val = ast_to_value(val_node, local_vars, active_constants)
        if val is not None:
            for target_name in targets:
                local_vars[target_name] = val
    else:
        for target_name in targets:
            local_vars.setdefault(target_name, []).append(val_node)

    collect_assigned_builder_call(
        target_names=targets,
        val_node=val_node,
        builders=builders,
        builder_types=builder_types,
        builder_adjust=builder_adjust,
        parse_button_fn=parse_button_fn,
        local_vars=local_vars,
        active_constants=active_constants,
        list_mutations=list_mutations,
        parse_buttons_fn=parse_buttons_fn,
        local_body_nodes=local_body_nodes,
    )


def _extract_stmt_assign_parts(stmt: ast.AST) -> tuple[list[str], list[ast.Tuple | ast.List], ast.AST | None]:
    targets: list[str] = []
    tuple_targets: list[ast.Tuple | ast.List] = []
    if isinstance(stmt, ast.Assign):
        raw_targets, val_node = stmt.targets, stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        raw_targets, val_node = [stmt.target], stmt.value
    else:
        return targets, tuple_targets, None
    for t in raw_targets:
        if isinstance(t, (ast.Tuple, ast.List)):
            tuple_targets.append(t)
        elif rec_name := extract_receiver_name(t):
            targets.append(rec_name)
    return targets, tuple_targets, val_node


def collect_stmt_builder_ops(
    stmt: ast.AST,
    *,
    builders: dict[str, list[Button]],
    builder_types: dict[str, str],
    builder_adjust: dict[str, BuilderAdjust],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]],
    local_body_nodes: dict[str, list[ast.AST]] | None = None,
    evaluate_assigned: bool = False,
    parse_buttons_fn: Callable[[ast.AST, dict[str, Any]], list[Button]] | None = None,
    tuple_call_bindings: dict[str, tuple[ast.Call, int]] | None = None,
) -> None:
    """Collects variable bindings and chained builder operations from a single statement."""
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        var_name, chain = unwind_call_chain(stmt.value)
        if var_name:
            collect_builder_chain(
                var_name=var_name, chain=chain, builders=builders, builder_adjust=builder_adjust,
                parse_button_fn=parse_button_fn, local_vars=local_vars, active_constants=active_constants,
                list_mutations=list_mutations, parse_buttons_fn=parse_buttons_fn, local_body_nodes=local_body_nodes,
            )
        return

    targets, tuple_targets, val_node = _extract_stmt_assign_parts(stmt)
    if val_node is None:
        return

    unwrapped_val = val_node.value if isinstance(val_node, ast.Await) else val_node
    for t_seq in tuple_targets:
        if isinstance(unwrapped_val, (ast.Tuple, ast.List)) and len(t_seq.elts) == len(unwrapped_val.elts):
            for elt_t, elt_v in zip(t_seq.elts, unwrapped_val.elts):
                if elt_name := extract_receiver_name(elt_t):
                    _bind_assigned_target(
                        [elt_name], elt_v, builders=builders, builder_types=builder_types,
                        builder_adjust=builder_adjust, parse_button_fn=parse_button_fn, local_vars=local_vars,
                        active_constants=active_constants, list_mutations=list_mutations,
                        local_body_nodes=local_body_nodes, evaluate_assigned=evaluate_assigned,
                        parse_buttons_fn=parse_buttons_fn,
                    )
        elif isinstance(unwrapped_val, ast.Call) and tuple_call_bindings is not None:
            for idx, elt_t in enumerate(t_seq.elts):
                if elt_name := extract_receiver_name(elt_t):
                    tuple_call_bindings[elt_name] = (unwrapped_val, idx)

    if targets:
        _bind_assigned_target(
            targets, val_node, builders=builders, builder_types=builder_types,
            builder_adjust=builder_adjust, parse_button_fn=parse_button_fn, local_vars=local_vars,
            active_constants=active_constants, list_mutations=list_mutations,
            local_body_nodes=local_body_nodes, evaluate_assigned=evaluate_assigned,
            parse_buttons_fn=parse_buttons_fn,
        )
