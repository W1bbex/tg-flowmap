"""Общие типы, константы и маркер неизвестности для статического AST-вычислителя."""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import Any

MAX_EVAL_STRING_LENGTH = 4096
MAX_COMPREHENSION_ITERS = 128

NON_STRUCT_CTORS = frozenset(
    {
        "InlineKeyboardButton",
        "KeyboardButton",
        "InlineKeyboardMarkup",
        "ReplyKeyboardMarkup",
        "BotCommand",
        "BotCommandScopeDefault",
        "BotCommandScopeAllPrivateChats",
        "BotCommandScopeAllGroupChats",
        "BotCommandScopeAllChatAdministrators",
        "BotCommandScopeChat",
        "Command",
        "CommandStart",
        "WebAppInfo",
        "CopyTextButton",
        "SwitchInlineQueryChosenChat",
        "LoginUrl",
        "CallbackGame",
    }
)

EvalFn = Callable[[ast.AST, dict[str, Any], dict[str, Any], int, int], Any]

UNRESOLVED = object()


class _Placeholder(str):
    """Внутренний строковый маркер невычисленного имени/выражения (отличается от литерала '$...')."""


def make_placeholder(text: str) -> str:
    return _Placeholder(text)


class StaticRecord:
    """Представление вычисленного keyword-конструктора (например, Enum/dataclass)."""

    __slots__ = ("fields",)

    def __init__(self, fields: dict[str, Any]) -> None:
        self.fields = fields


class StaticEnumMember:
    """Представление элемента Enum с поддержкой `.name`, `.value` и приведения к строке."""

    __slots__ = ("name", "value")

    def __init__(self, name: str, value: Any) -> None:
        self.name = name
        self.value = value

    def __str__(self) -> str:
        return str(self.value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, StaticEnumMember):
            return bool(self.value == other.value)
        return bool(self.value == other)

    def __hash__(self) -> int:
        return hash(self.value)


def is_unresolved(val: Any) -> bool:
    """True, если значение не удалось вычислить статически."""
    return val is UNRESOLVED or isinstance(val, _Placeholder)


def is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def safe_to_str(val: Any, conv: str = "str") -> str | None:
    try:
        if conv == "repr":
            return repr(val)
        if conv == "ascii":
            return ascii(val)
        return str(val)
    except (ValueError, TypeError, OverflowError):
        return None


def normalize_static_dict_key(key_val: Any) -> Any:
    if is_unresolved(key_val):
        return UNRESOLVED
    if isinstance(key_val, int) and not isinstance(key_val, bool) and safe_to_str(key_val) is None:
        return UNRESOLVED
    try:
        hash(key_val)
    except TypeError:
        return UNRESOLVED
    return key_val
