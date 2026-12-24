"""Файловый вывод, резервирование имён и загрузка эмодзи для SAST-отчётов."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from tg_flowmap.core.env import load_env_token
from tg_flowmap.core.fs_utils import atomic_write_text, truncate_utf8_bytes
from tg_flowmap.core.models import BotMap
from tg_flowmap.sast.markdown_report import build_sast_markdown_report
from tg_flowmap.sast.parser import AstParser
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


def _load_cached_sast_emojis(emoji_ids: Iterable[str]) -> dict[str, str]:
    from tg_flowmap.sast.emoji import get_default_cache_dir, load_cached_emoji

    try:
        cache_dir = get_default_cache_dir()
    except OSError as exc:
        print(f"⚠️ Предупреждение: кэш эмодзи недоступен ({exc}), отчёт сохранён без них.", file=sys.stderr)
        return {}
    if cache_dir is None:
        print("⚠️ Предупреждение: кэш эмодзи недоступен, отчёт сохранён без них.", file=sys.stderr)
        return {}

    cached: dict[str, str] = {}
    for eid in emoji_ids:
        data_url = load_cached_emoji(eid, cache_dir)
        if data_url:
            cached[eid] = data_url
    return cached


def load_sast_emojis(
    parser: AstParser,
    bot_map: BotMap,
    target_path: Path,
    bot_token: str | None,
    *,
    token_loader: Callable[[Path], str | None] = load_env_token,
) -> None:
    """Подгружает custom-эмодзи из Telegram API (при наличии токена) или локального кэша."""
    if not parser.custom_emoji_ids:
        return
    token = bot_token or token_loader(target_path)
    if token:
        from tg_flowmap.sast.emoji import fetch_custom_emojis

        try:
            bot_map.custom_emojis = fetch_custom_emojis(token, parser.custom_emoji_ids)
        except OSError as exc:
            print(f"⚠️ Предупреждение: не удалось загрузить кэш эмодзи ({exc}), отчёт сохранён без них.", file=sys.stderr)
        return

    cached = _load_cached_sast_emojis(parser.custom_emoji_ids)
    if cached:
        bot_map.custom_emojis = cached


def _trim_stem(stem: str, max_len: int = 180) -> str:
    if len(stem.encode("utf-8")) <= max_len:
        return stem
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8]
    prefix = truncate_utf8_bytes(stem, max(1, max_len - 9)) or "report"
    return f"{prefix}_{digest}"


def _stem_has_conflict(out_dir: Path, stem: str, resolved_target: str) -> bool:
    data_file = out_dir / f"{stem}_data.json"
    artifacts = (data_file, out_dir / f"{stem}_report.md", out_dir / f"{stem}_map.html")
    if not any(path.exists() or path.is_symlink() for path in artifacts):
        return False
    try:
        payload = json.loads(data_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    prev_src = payload.get("source_path") if isinstance(payload, dict) else None
    return prev_src != resolved_target


def _try_claim_stem_lock(out_dir: Path, stem: str, resolved_target: str, owner: str | None) -> bool:
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_file = out_dir / f".{stem}.sast.lock"
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    keep_lock = False
    try:
        try:
            owner_bytes = f"{owner or uuid4().hex}:{os.getpid()}".encode("ascii")
            if os.write(fd, owner_bytes) != len(owner_bytes):
                raise OSError("Incomplete SAST lock write")
        finally:
            os.close(fd)
        keep_lock = not _stem_has_conflict(out_dir, stem, resolved_target)
        return keep_lock
    finally:
        if not keep_lock:
            lock_file.unlink(missing_ok=True)


def _is_stem_available(
    out_dir: Path,
    stem: str,
    resolved_target: str,
    reserve: bool,
    owner: str | None,
) -> bool:
    if _stem_has_conflict(out_dir, stem, resolved_target):
        return False
    return not reserve or _try_claim_stem_lock(out_dir, stem, resolved_target, owner)


def resolve_sast_output_stem(
    target_path: Path,
    out_dir: Path,
    *,
    reserve: bool = False,
    _owner: str | None = None,
) -> tuple[str, bool]:
    """Resolves output artifact stem while avoiding silent cross-project overwrites."""
    resolved_target = str(target_path.resolve())
    base_stem = _trim_stem((target_path.stem if target_path.is_file() else target_path.resolve().name) or "report")

    if _is_stem_available(out_dir, base_stem, resolved_target, reserve, _owner):
        return base_stem, False

    parent_raw = target_path.resolve().parent.name
    parent_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", parent_raw).strip("_")
    if parent_slug and parent_slug != base_stem:
        parent_stem = _trim_stem(f"{parent_slug}_{base_stem}")
        if _is_stem_available(out_dir, parent_stem, resolved_target, reserve, _owner):
            return parent_stem, True

    short_hash = hashlib.sha1(resolved_target.encode("utf-8")).hexdigest()[:6]
    hashed_stem = _trim_stem(f"{base_stem}_{short_hash}")
    stem, suffix = hashed_stem, 2
    while not _is_stem_available(out_dir, stem, resolved_target, reserve, _owner):
        stem = _trim_stem(f"{hashed_stem}_{suffix}")
        suffix += 1
    return stem, True


@contextmanager
def reserved_sast_output_stem(target_path: Path, out_dir: Path) -> Iterator[tuple[str, bool]]:
    """Reserves an output stem via lock file (storing owner token and PID) and releases it on exit."""
    owner = uuid4().hex
    stem, collision_renamed = resolve_sast_output_stem(target_path, out_dir, reserve=True, _owner=owner)
    lock_file = out_dir / f".{stem}.sast.lock"
    try:
        yield stem, collision_renamed
    finally:
        try:
            content = lock_file.read_text(encoding="ascii", errors="replace")
            if content == owner or content.split(":", 1)[0] == owner:
                lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def write_sast_outputs(
    bot_map: BotMap,
    target_path: Path,
    output_md: Path | None,
    output_html: Path | None,
    output_json: Path | None,
) -> None:
    """Записывает Markdown/HTML/JSON-артефакты SAST-анализа на диск."""
    if output_md:
        atomic_write_text(output_md, build_sast_markdown_report(bot_map, target_path))
        print(f"📄 Отчёт сохранён: {output_md.resolve()}")

    if output_html:
        HtmlVisualizer(bot_map).render(output_html)
        print(f"📊 Интерактивная карта сохранена: {output_html.resolve()}")

    if output_json:
        payload = bot_map.to_dict()
        payload["source_path"] = str(target_path.resolve())
        atomic_write_text(output_json, json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"📦 JSON-структура сохранена: {output_json.resolve()}")


def validate_sast_target(target_path: Path) -> str | None:
    """Проверяет существование и расширение цели SAST-анализа."""
    if not target_path.exists():
        return f"Целевой путь не существует: {target_path}"
    if target_path.is_file() and target_path.suffix.lower() != ".py":
        return f"Неподдерживаемый тип файла: {target_path.name} (ожидается .py или каталог)."
    return None
