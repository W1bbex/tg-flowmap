"""Вспомогательные функции безопасной работы с файловой системой."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path


def safe_bot_slug(bot: str) -> str:
    """Преобразует имя/username бота в безопасное ASCII-имя каталога."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", (bot or "").lstrip("@")) or "bot"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Атомарно записывает бинарные данные через уникальный временный файл и `os.replace`."""
    path = Path(path)
    if path.parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    suffix = f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    max_stem = max(1, 255 - 1 - len(suffix))
    tmp_path = path.parent / f".{path.name[:max_stem]}{suffix}"
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Атомарно записывает текст в UTF-8 через уникальный временный файл и `os.replace`."""
    atomic_write_bytes(path, text.encode(encoding))
