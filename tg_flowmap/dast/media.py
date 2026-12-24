"""Скачивание медиа в output/<bot>/media/.

- Одно физическое скачивание основного media сообщения (client.download_media);
- file_path присваивается только primary non-web_preview MediaInfo;
- web_preview и вспомогательные элементы остаются метаданными с file_path=None;
- max_size_bytes проверяется ДО скачивания по размеру документа
  (заведомо большой файл не качаем совсем);
- имена файлов формируются с безопасным расширением: msg<id>_<kind>_<tgid>.<ext>;
- при ошибке частично скачанный файл удаляется;
- ошибки скачивания не прерывают обход.
"""

from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .ratelimit import extract_flood_wait_seconds

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe(s: str) -> str:
    return _SAFE.sub("_", str(s))[:48] or "x"


def _ext_for(msg: Any, doc: Any) -> str:
    mime = (getattr(doc, "mime_type", None) or "") if doc is not None else ""
    if "/" in mime:
        sub = mime.split("/")[-1].split("+")[0].split(";")[0][:8]
        clean_sub = _SAFE.sub("", sub)
        if clean_sub:
            return "." + clean_sub
    if getattr(msg, "photo", None) is not None:
        return ".jpg"
    return ".bin"


def media_file_name(msg: Any, kind: str, tg_id: str | None = None, doc: object = None, index: int | None = None) -> str:
    mid = _safe(str(getattr(msg, "id", 0)))
    ext = _ext_for(msg, doc)
    idx_part = f"_{_safe(str(index))}" if index is not None else ""
    return f"msg{mid}{idx_part}_{_safe(kind)}_{_safe(tg_id or '')}{ext}"


_EXTRA_MEDIA_ATTRS = ("video", "animation", "audio", "voice", "sticker")


def _extract_photo_size(photo: Any) -> int | None:
    found_sizes: list[int] = []
    for sz in getattr(photo, "sizes", None) or ():
        s_val = getattr(sz, "size", None)
        if type(s_val) is int:
            found_sizes.append(s_val)
        prog = getattr(sz, "sizes", None)
        if isinstance(prog, (list, tuple)):
            found_sizes.extend(item for item in prog if type(item) is int)
    if found_sizes:
        return max(found_sizes)
    p_size = getattr(photo, "size", None)
    return p_size if type(p_size) is int else None


def _extract_media_size(msg: Any) -> int | None:
    """Извлекает известный размер медиа в байтах (document, photo sizes, video/audio/voice)."""
    doc = getattr(msg, "document", None)
    doc_size = getattr(doc, "size", None) if doc is not None else None
    if type(doc_size) is int:
        return doc_size
    photo = getattr(msg, "photo", None)
    if photo is not None:
        photo_size = _extract_photo_size(photo)
        if photo_size is not None:
            return photo_size
    for attr in _EXTRA_MEDIA_ATTRS:
        m_size = getattr(getattr(msg, attr, None), "size", None)
        if type(m_size) is int:
            return m_size
    return None


def _unlink_quietly(target: Path) -> None:
    if not target.exists():
        return
    try:
        target.unlink()
    except OSError:
        pass


def _resolve_media_target(msg: Any, media_dir: Path, index: int | None) -> Path | None:
    photo = getattr(msg, "photo", None)
    doc = getattr(msg, "document", None)
    if photo is None and doc is None and not any(getattr(msg, attr, None) is not None for attr in _EXTRA_MEDIA_ATTRS):
        return None
    media_dir.mkdir(parents=True, exist_ok=True)
    kind = "photo" if photo is not None else ("document" if doc is not None else "media")
    tg_id = getattr(photo, "id", None) or getattr(doc, "id", None) or ""
    base_root = media_dir.resolve()
    target = media_dir / media_file_name(msg, kind, str(tg_id) if tg_id else None, doc=doc, index=index)
    if not target.resolve().is_relative_to(base_root):
        return None
    return target


async def _pause_for_flood_wait(exc: Exception, flood_gate: Any | None) -> None:
    if flood_gate is None:
        return
    wait_sec = extract_flood_wait_seconds(exc)
    if wait_sec is None:
        return
    await flood_gate.pause(wait_sec + random.uniform(1, 5))


def _is_nonempty_file(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


async def download_media(
    client: Any,
    msg: Any,
    media_dir: Path,
    max_size_bytes: int | None = None,
    index: int | None = None,
    before_download: Callable[[], Awaitable[None]] | None = None,
    flood_gate: Any | None = None,
) -> str | None:
    """Скачивает основное медиа сообщения; возвращает путь или None.
    - Заведомо большой файл (size > max_size_bytes) не качаем вообще;
    - При ошибке частично скачанный файл удаляется;
    - Ошибки не прерывают обход (возвращается None)."""
    try:
        size = _extract_media_size(msg)
        if max_size_bytes is not None and size is not None and size > max_size_bytes:
            return None
        target = await asyncio.to_thread(_resolve_media_target, msg, Path(media_dir), index)
        if target is None:
            return None
        if await asyncio.to_thread(_is_nonempty_file, target):
            return str(target)
        if before_download is not None:
            await before_download()
        try:
            result = await client.download_media(msg, file=str(target))
        except BaseException:
            await asyncio.to_thread(_unlink_quietly, target)
            raise
        if not result:
            await asyncio.to_thread(_unlink_quietly, target)
            return None
        return str(result)
    except Exception as exc:  # noqa: BLE001 — медиа не критично для обхода
        await _pause_for_flood_wait(exc, flood_gate)
        return None
