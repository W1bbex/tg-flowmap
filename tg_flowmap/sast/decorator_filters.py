"""Публичный фасад фильтров декораторов (реэкспорт из callback/command-модулей)."""

from __future__ import annotations

from tg_flowmap.sast.callback_filters import (
    CallbackRouteSpec as CallbackRouteSpec,
    extract_callback_decorator_specs_ast as extract_callback_decorator_specs_ast,
)
from tg_flowmap.sast.callback_matching import (
    callback_is_dynamic as callback_is_dynamic,
    callback_matches_route as callback_matches_route,
    classify_operand_source as classify_operand_source,
    eval_re_flags as eval_re_flags,
    extract_callback_factory_fields as extract_callback_factory_fields,
    extract_callback_prefixes as extract_callback_prefixes,
    extract_compare_routes as extract_compare_routes,
    extract_comparison_patterns as extract_comparison_patterns,
    extract_normalization as extract_normalization,
    extract_prefix_patterns as extract_prefix_patterns,
    iter_eval_strings as iter_eval_strings,
    match_callback_regex as match_callback_regex,
)
from tg_flowmap.sast.command_filters import (
    CommandRouteSpec as CommandRouteSpec,
    extract_command_decorator_patterns_ast as extract_command_decorator_patterns_ast,
    extract_command_decorator_routes_ast as extract_command_decorator_routes_ast,
)

__all__ = [
    "CallbackRouteSpec",
    "CommandRouteSpec",
    "callback_is_dynamic",
    "callback_matches_route",
    "classify_operand_source",
    "eval_re_flags",
    "extract_callback_decorator_specs_ast",
    "extract_callback_factory_fields",
    "extract_callback_prefixes",
    "extract_command_decorator_patterns_ast",
    "extract_command_decorator_routes_ast",
    "extract_compare_routes",
    "extract_comparison_patterns",
    "extract_normalization",
    "extract_prefix_patterns",
    "iter_eval_strings",
    "match_callback_regex",
]

_eval_re_flags = eval_re_flags
_iter_eval_strings = iter_eval_strings
