from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Callable

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.evaluator import _ast_to_value


def unwind_call_chain(call_node: ast.Call) -> tuple[str | None, list[tuple[str, ast.Call]]]:
    """Unwinds a method call chain like `builder.button(...).adjust(...)`
    into `(root_name, [(method_name, call_node), ...])`.
    """
    chain: list[tuple[str, ast.Call]] = []
    curr: ast.AST = call_node
    while isinstance(curr, ast.Call) and isinstance(curr.func, ast.Attribute):
        chain.append((curr.func.attr, curr))
        curr = curr.func.value
    if isinstance(curr, ast.Name):
        return curr.id, list(reversed(chain))
    if isinstance(curr, ast.Call):
        func_name = getattr(curr.func, "id", None) or getattr(curr.func, "attr", "")
        lineno = getattr(curr, "lineno", 0)
        return f"__builder_{func_name}_{lineno}", list(reversed(chain))
    return None, []


def collect_builder_chain(
    var_name: str,
    chain: list[tuple[str, ast.Call]],
    builders: dict[str, list[Button]],
    builder_adjust: dict[str, int],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]] | None = None,
) -> None:
    """Applies chained `.add()`, `.button()`, `.row()`, `.adjust()`, and `.append()`/.extend() calls."""
    for method, call in chain:
        if list_mutations is not None and method in ("append", "extend") and call.args:
            list_mutations.setdefault(var_name, []).append(call.args[0])
        elif method in ("add", "button", "row"):
            builders.setdefault(var_name, [])
            if method == "button":
                btn = parse_button_fn(call, local_vars)
                if btn:
                    builders[var_name].append(btn)
            else:
                for arg in call.args:
                    btn = parse_button_fn(arg, local_vars)
                    if btn:
                        builders[var_name].append(btn)
        elif method == "adjust" and call.args:
            adj_val = _ast_to_value(call.args[0], local_vars, active_constants)
            if isinstance(adj_val, int) and adj_val > 0:
                builder_adjust[var_name] = adj_val


def build_keyboard_from_builder(
    b_name: str,
    builders: dict[str, list[Button]],
    builder_adjust: dict[str, int],
    builder_types: dict[str, str],
    kb_name: str,
    filepath: Path | str,
    lineno: int,
) -> Keyboard | None:
    """Constructs a `Keyboard` object from collected builder buttons and `.adjust()` row width."""
    if not b_name or b_name not in builders or not builders[b_name]:
        return None
    btn_list = builders[b_name]
    adj = builder_adjust.get(b_name, len(btn_list))
    rows = [btn_list[i : i + adj] for i in range(0, len(btn_list), adj)]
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
    builder_adjust: dict[str, int],
    builder_types: dict[str, str],
    parse_button_fn: Callable[[ast.AST, dict[str, Any]], Button | None],
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    kb_name: str,
    filepath: Path | str,
    lineno: int,
) -> Keyboard | None:
    """Resolves `builder.as_markup()` including inline chained builder calls."""
    b_obj = getattr(call_node.func, "value", None)
    b_name = getattr(b_obj, "id", "")
    if not b_name and isinstance(b_obj, ast.Call):
        root_id, chain = unwind_call_chain(b_obj)
        if root_id:
            b_name = root_id
            collect_builder_chain(
                var_name=b_name,
                chain=chain,
                builders=builders,
                builder_adjust=builder_adjust,
                parse_button_fn=parse_button_fn,
                local_vars=local_vars,
                active_constants=active_constants,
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
