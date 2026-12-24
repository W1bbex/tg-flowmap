"""Вспомогательные функции безопасной работы с файловой системой."""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any


def escape_js_json(data: Any) -> str:
    """Safely serializes JSON for inline HTML `<script>` embedding."""
    dumped = json.dumps(data, ensure_ascii=False)
    dumped = dumped.encode("utf-8", errors="replace").decode("utf-8")
    return (
        dumped.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def safe_bot_slug(bot: str) -> str:
    """Преобразует имя/username бота в безопасное ASCII-имя каталога."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", (bot or "").lstrip("@")) or "bot"


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncates text on valid UTF-8 codepoint boundaries so its UTF-8 byte length <= max_bytes."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Атомарно записывает бинарные данные через уникальный временный файл и `os.replace`."""
    path = Path(path)
    if path.parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    effective_mode = mode
    if effective_mode is None and os.name == "posix" and path.exists():
        try:
            existing_mode = stat.S_IMODE(path.stat().st_mode)
            if (existing_mode & 0o077) == 0:
                effective_mode = existing_mode
        except OSError:
            pass
    suffix = f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    max_stem_bytes = max(1, 255 - 1 - len(suffix.encode("utf-8")))
    prefix = truncate_utf8_bytes(path.name, max_stem_bytes) or "file"
    tmp_path = path.parent / f".{prefix}{suffix}"
    try:
        if effective_mode is not None and os.name == "posix":
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, effective_mode)
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
            finally:
                os.close(fd)
            os.chmod(tmp_path, effective_mode)
        else:
            tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(
    path: Path,
    text: str,
    encoding: str = "utf-8",
    *,
    mode: int | None = None,
) -> None:
    """Атомарно записывает текст в UTF-8 через уникальный временный файл и `os.replace`."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode)
