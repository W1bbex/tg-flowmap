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

    @property
    def label(self) -> str:
        if self.match == "regex":
            return f"re:{self.value}"
        left = "*" if self.match in ("suffix", "contains") else ""
        right = "*" if self.match in ("prefix", "contains") else ""
        return f"{left}{self.value}{right}"

    def matches(self, value: str) -> bool:
        for method, argument in self.normalization:
            if method == "lower":
                value = value.lower()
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
                return re.search(self.value, value) is not None
            except re.error:
                return False
        return value == self.value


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
    if left.match == "exact" and not left.normalization:
        return left if right.matches(left.value) else None
    if right.match == "exact" and not right.normalization:
        return right if left.matches(right.value) else None
    if left.match == right.match and left.normalization == right.normalization:
        if left.match == "prefix":
            if left.value.startswith(right.value):
                return left
            if right.value.startswith(left.value):
                return right
    return None
