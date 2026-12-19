"""Безопасный сериализатор raw TL-объектов и любых данных в JSON.

Правила:
- TLObject (всё с to_dict()) -> рекурсивно очищенный dict;
- bytes/bytearray -> {"$bytes": {"b64": ..., "hex": ...}};
- datetime -> ISO 8601;
- set/tuple -> list;
- неизвестное -> {"$unknown": type, "repr": ...}.

Ошибка сериализации никогда не прерывает обход: safe_dumps возвращет
заглушку с описанием ошибки.
"""

from __future__ import annotations

import base64
import datetime
import json
import math
from pathlib import Path
from typing import Any

_MAX_REPR = 500


def _unknown_repr(value: Any) -> dict[str, str]:
    return {
        "$unknown": type(value).__name__,
        "repr": repr(value)[:_MAX_REPR],
    }


def _clean_container(value: Any, seen: set[int], depth: int, max_depth: int) -> Any:
    val_id = id(value)
    if val_id in seen:
        return {"$cycle": type(value).__name__, "id": val_id}
    seen.add(val_id)
    try:
        if isinstance(value, dict):
            return {str(k): clean(v, seen, depth + 1, max_depth) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [clean(v, seen, depth + 1, max_depth) for v in value]
        try:
            converted = value.to_dict()
        except Exception:  # noqa: BLE001 - падение to_dict не должно ломать обход
            return _unknown_repr(value)
        return clean(converted, seen, depth + 1, max_depth)
    finally:
        seen.discard(val_id)


def clean(value: Any, _seen: set[int] | None = None, _depth: int = 0, max_depth: int = 30) -> Any:
    """Рекурсивно превращает значение в JSON-совместимое с защитой от циклов."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if _depth >= max_depth:
        return _unknown_repr(value)
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return {"$bytes": {"b64": base64.b64encode(raw).decode("ascii"), "hex": raw.hex()}}
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    seen = set() if _seen is None else _seen
    if isinstance(value, (dict, list, tuple, set, frozenset)) or callable(getattr(value, "to_dict", None)):
        return _clean_container(value, seen, _depth, max_depth)
    return _unknown_repr(value)


def safe_dumps(obj: Any, indent: int | None = None) -> str:
    """json.dumps, который не падает ни на чём."""
    try:
        return json.dumps(clean(obj), ensure_ascii=False, indent=indent)
    except Exception as e:  # noqa: BLE001
        fallback = {"$error": f"serialization failed: {type(e).__name__}: {e}"}
        try:
            return json.dumps(fallback, ensure_ascii=False, indent=indent)
        except Exception:  # noqa: BLE001 - совсем безнадёжный случай
            return '{"$error": "serialization failed"}'
