from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

RouteKind = Literal["callback", "command", "text"]
MatchKind = Literal["exact", "prefix", "suffix", "contains", "regex"]
Normalization = tuple[tuple[str, str | None], ...]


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

    def _matches_self(self, value: str) -> bool:
        for method, argument in self.normalization:
            if method == "lower":
                value = value.lower()
            elif method == "upper":
                value = value.upper()
            elif method == "casefold":
                value = value.casefold()
            elif method == "capitalize":
                value = value.capitalize()
            elif method == "strip":
                value = value.strip(argument)
            elif method == "lstrip":
                value = value.lstrip(argument)
            elif method == "rstrip":
                value = value.rstrip(argument)

        if self.match == "prefix":
            return value.startswith(self.value)
        if self.match == "suffix":
            return value.endswith(self.value)
        if self.match == "contains":
            return self.value in value
        if self.match == "regex":
            if not self.value or len(self.value) > 256:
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
