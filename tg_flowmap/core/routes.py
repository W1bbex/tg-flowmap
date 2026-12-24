from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

RouteKind = Literal["callback", "command", "text"]
MatchKind = Literal["exact", "prefix", "suffix", "contains", "regex"]
Normalization = tuple[tuple[str, str | None], ...]


def _apply_normalization(value: str, normalization: Normalization) -> str:
    for method, argument in normalization:
        if method in ("lower", "upper", "casefold", "capitalize"):
            value = getattr(value, method)()
        elif method in ("strip", "lstrip", "rstrip"):
            value = getattr(value, method)(argument)
    return value


_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*{]")


def has_unsafe_nested_quantifier(pattern: str) -> bool:
    """Rejects obvious catastrophic-backtracking patterns such as `(a+)+`."""
    return _NESTED_QUANTIFIER_RE.search(pattern) is not None


@dataclass(frozen=True)
class RoutePattern:
    kind: RouteKind
    value: str
    match: MatchKind = "exact"
    normalization: Normalization = ()
    constraints: tuple[RoutePattern, ...] = ()
    regex_flags: int = 0
    match_from_start: bool = False
    match_full: bool = False

    @property
    def label(self) -> str:
        if self.match == "regex":
            return f"re:{self.value}"
        left = "*" if self.match in ("suffix", "contains") else ""
        right = "*" if self.match in ("prefix", "contains") else ""
        return f"{left}{self.value}{right}"

    def _matches_regex(self, value: str) -> bool:
        if not self.value or len(self.value) > 256 or has_unsafe_nested_quantifier(self.value):
            return False
        try:
            compiled = re.compile(self.value, self.regex_flags)
            if self.match_full:
                matched = compiled.fullmatch(value)
            elif self.match_from_start:
                matched = compiled.match(value)
            else:
                matched = compiled.search(value)
            return matched is not None
        except re.error:
            return False

    def _matches_self(self, value: str) -> bool:
        value = _apply_normalization(value, self.normalization)
        if self.match == "prefix":
            return value.startswith(self.value)
        if self.match == "suffix":
            return value.endswith(self.value)
        if self.match == "contains":
            return self.value in value
        if self.match == "regex":
            return self._matches_regex(value)
        return value == self.value

    def matches(self, value: str) -> bool:
        return self._matches_self(value) and all(c.matches(value) for c in self.constraints)


def legacy_pattern(kind: RouteKind, value: str) -> RoutePattern:
    if value.startswith("re:"):
        return RoutePattern(kind, value[3:], "regex")
    if len(value) > 2 and kind == "text" and value.startswith("*") and value.endswith("*"):
        return RoutePattern(kind, value[1:-1], "contains")
    if len(value) > 1 and value.endswith("*"):
        return RoutePattern(kind, value[:-1], "prefix")
    if len(value) > 1 and kind == "text" and value.startswith("*"):
        return RoutePattern(kind, value[1:], "suffix")
    return RoutePattern(kind, value)


def intersect_routes(left: RoutePattern, right: RoutePattern) -> RoutePattern | None:
    if left.kind != right.kind:
        return None
    if left == right:
        return left
    if left.match == "exact" and not left.normalization and not left.constraints:
        return left if right.matches(left.value) else None
    if right.match == "exact" and not right.normalization and not right.constraints:
        return right if left.matches(right.value) else None
    if left.match == "prefix" and right.match == "prefix" and left.normalization == right.normalization:
        if left.value.startswith(right.value) and not left.constraints and not right.constraints:
            return left
        if right.value.startswith(left.value) and not left.constraints and not right.constraints:
            return right
        if not left.value.startswith(right.value) and not right.value.startswith(left.value):
            return None
    constraints = tuple(dict.fromkeys((*left.constraints, right)))
    return RoutePattern(
        left.kind,
        left.value,
        left.match,
        left.normalization,
        constraints=constraints,
        regex_flags=left.regex_flags,
        match_from_start=left.match_from_start,
        match_full=left.match_full,
    )


def _legacy_callback_patterns(
    node_id: str,
    primary: str,
    aliases: list[str],
    callback_aliases: list[str] | None,
) -> list[RoutePattern]:
    is_cb_node = node_id.startswith("cb:")
    resolved_aliases = (
        callback_aliases
        if callback_aliases is not None
        else (aliases if is_cb_node else [])
    )
    values = [primary, *resolved_aliases] if is_cb_node else resolved_aliases
    return [legacy_pattern("callback", value) for value in dict.fromkeys(values)]


def _legacy_text_or_command_patterns(
    kind: RouteKind,
    node_id: str,
    trigger_type: str,
    primary: str,
    aliases: list[str],
    callback_aliases: list[str] | None,
) -> list[RoutePattern]:
    prefix = "cmd:" if kind == "command" else "txt:"
    cb_aliases = set(callback_aliases or ())
    include_non_cmd = kind == "command" or node_id.startswith(("txt:", "cmd:"))
    values = [
        alias for alias in aliases
        if alias not in cb_aliases
        and (alias.startswith("/") == (kind == "command"))
        and include_non_cmd
    ]
    if node_id.startswith(prefix) or (kind == "command" and trigger_type == "command"):
        values.insert(0, primary)
    build = legacy_pattern if trigger_type == "text_pattern" else RoutePattern
    return [build(kind, value) for value in dict.fromkeys(values) if value]


def legacy_route_patterns(
    *,
    kind: RouteKind,
    node_id: str,
    trigger_type: str,
    trigger_pattern: str,
    aliases: list[str],
    callback_aliases: list[str] | None,
) -> list[RoutePattern]:
    """Derives RoutePattern entries from legacy MessageNode fields when `routes` is absent."""
    prefix = {"callback": "cb:", "command": "cmd:", "text": "txt:"}[kind]
    primary = trigger_pattern or node_id.removeprefix(prefix)
    if kind == "callback":
        return _legacy_callback_patterns(node_id, primary, aliases, callback_aliases)
    return _legacy_text_or_command_patterns(
        kind, node_id, trigger_type, primary, aliases, callback_aliases
    )
