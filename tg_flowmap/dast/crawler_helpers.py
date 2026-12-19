from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any, TypeVar

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


async def run_db_shielded(fn: Callable[..., _T], *args: Any) -> _T:
    """Выполняет синхронный вызов БД в потоке так, чтобы повторная отмена не теряла запись."""
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        try:
            await fut
        except Exception as exc:  # noqa: BLE001 — keep CancelledError dominant while surfacing DB failure
            logger.warning("Ошибка фоновой операции БД при отмене: %s", exc)
        raise


class AbortScan(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def outcome_event_type(kind: str) -> str:
    return kind if kind in ("new", "edit") else "snapshot"


def _msg_has_buttons(msg: object) -> bool:
    rm = getattr(msg, "reply_markup", None)
    rows = getattr(rm, "rows", None) or []
    return any(getattr(r, "buttons", None) for r in rows)


def select_nav_index(messages: list[object]) -> int:
    """Возвращает индекс последнего сообщения с кнопками, либо последнего сообщения."""
    nav_idx = len(messages) - 1
    for i, msg in enumerate(messages):
        if _msg_has_buttons(msg):
            nav_idx = i
    return nav_idx


def mask_secret(text: str) -> str:
    """Manual answers — секреты: в публичные отчёты только факт и длина."""
    return f"[скрыто, длина {len(text or '')}]"
