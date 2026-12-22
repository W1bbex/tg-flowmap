"""Append-only timeline.jsonl + ActionLogger.

Правила (по ТЗ):
- старые строки pending НЕ обновляются: у одного действия несколько событий
  с общим action_id (pending → success/timeout/blocked/error/interrupted);
- запись через общий asyncio.Lock — параллельные боты не перемешивают байты;
- каждая строка — один atomic write + flush; читатель игнорирует оборванную
  последнюю строку после аварии;
- timeline.json — только опциональный итоговый экспорт из SQLite.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .tl_serial import clean

if TYPE_CHECKING:
    from .state import State

logger = logging.getLogger(__name__)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class TimelineWriter:
    """Единый writer на файл: строки добавляются атомарно под asyncio.Lock и threading.Lock."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._io_lock = threading.Lock()
        self._closed = False
        self._fh = open(self.path, "a", encoding="utf-8", newline="\n")

    def _write_line_sync(self, line: str) -> None:
        with self._io_lock:
            if self._closed or self._fh.closed:
                return
            self._fh.write(line + "\n")
            self._fh.flush()

    async def write(self, event: dict[str, Any]) -> None:
        line = json.dumps(clean(event), ensure_ascii=False)
        async with self._lock:
            if self._closed or self._fh.closed:
                return
            fut = asyncio.ensure_future(asyncio.to_thread(self._write_line_sync, line))
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                try:
                    await fut
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Ошибка записи timeline при отмене: %s", exc)
                raise

    def close(self) -> None:
        with self._io_lock:
            self._closed = True
            try:
                if not self._fh.closed:
                    self._fh.flush()
                    self._fh.close()
            except OSError as exc:
                logger.warning("Не удалось закрыть timeline %s: %s", self.path, exc)


def read_valid_lines(path: Path | str) -> tuple[list[dict[str, Any]], int]:
    """Читает JSONL построчно, игнорируя оборванные строки и не-объекты.
    Возвращает (валидные события, число пропущенных строк)."""
    path = Path(path)
    if not path.exists():
        return [], 0
    valid: list[dict[str, Any]] = []
    skipped = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if not isinstance(parsed, dict):
                skipped += 1
                continue
            valid.append(parsed)
    return valid, skipped


class ActionLogger:
    """pending до действия → финальный статус после. SQLite-строка обновляется,
    в JSONL каждое событие добавляется НОВОЙ строкой с тем же action_id."""

    def __init__(self, state: State, writer: TimelineWriter) -> None:
        self.state = state
        self.writer = writer

    async def start_action(self, bot: str, action: str, payload: dict[str, Any] | None = None) -> str:
        import uuid
        action_id = uuid.uuid4().hex
        payload = payload or {}
        await asyncio.to_thread(self.state.timeline_create, action_id, bot, action, payload)
        await self.writer.write({
            "action_id": action_id, "bot": bot, "ts": utcnow(), "action": action,
            "status": "pending", "payload": payload,
        })
        return action_id

    async def finish_action(
        self, action_id: str, bot: str, status: str,
        duration_ms: int | None = None, error: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        await asyncio.to_thread(
            self.state.timeline_update, action_id, status, duration_ms=duration_ms, error=error
        )
        event: dict[str, Any] = {
            "action_id": action_id, "bot": bot, "ts": utcnow(), "status": status,
            "duration_ms": duration_ms, "error": error,
        }
        if payload:
            event["payload"] = payload
        await self.writer.write(event)
