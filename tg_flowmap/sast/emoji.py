from __future__ import annotations

import base64
import json
import logging
import math
import ssl
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tg_flowmap import __version__
from tg_flowmap.core.fs_utils import atomic_write_bytes

logger = logging.getLogger(__name__)

ALLOWED_EMOJI_EXTS = frozenset({".webp", ".png", ".jpg", ".jpeg", ".gif", ".tgs", ".webm"})
_CACHE_EXT_ORDER = (".webp", ".png", ".jpg", ".jpeg", ".gif", ".tgs", ".webm")
MAX_EMOJI_BYTES = 5 * 1024 * 1024
MAX_API_JSON_BYTES = 2 * 1024 * 1024


def _mime_for_ext(ext: str) -> str:
    if ext == ".jpg":
        return "image/jpeg"
    if ext == ".tgs":
        return "application/x-tgsticker"
    if ext == ".webm":
        return "video/webm"
    return f"image/{ext.lstrip('.')}"


def _redact_token(text: str, token: str) -> str:
    if not token:
        return text
    redacted = text.replace(token, "[REDACTED_TOKEN]")
    quoted = urllib.parse.quote(token, safe="")
    if quoted != token:
        redacted = redacted.replace(quoted, "[REDACTED_TOKEN]")
    return redacted


def _read_bounded(resp: Any, max_bytes: int) -> bytes:
    data = resp.read(max_bytes + 1)
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("Unexpected non-bytes HTTP response body")
    if len(data) > max_bytes:
        raise ValueError(f"Response body exceeds {max_bytes} bytes limit")
    return bytes(data)


def _is_valid_telegram_file_path(file_path_str: str) -> bool:
    if not file_path_str or file_path_str.startswith(("/", "\\")):
        return False
    if any(ch in file_path_str for ch in ("?", "#", "\\", "\r", "\n", "\x00")) or "://" in file_path_str:
        return False
    return ".." not in file_path_str.split("/")


def get_default_cache_dir() -> Path | None:
    """Returns local project cache directory for downloaded emojis,
    falling back to user home cache if project directory is read-only or in site-packages.
    Returns None if neither directory is writable.
    """
    local_dir = Path(__file__).resolve().parent.parent / ".cache" / "emojis"
    is_site_packages = any(part.lower() in {"site-packages", "dist-packages"} for part in local_dir.parts)
    if not is_site_packages:
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
            return local_dir
        except (PermissionError, OSError):
            pass

    home_cache = Path.home() / ".cache" / "tg_flowmap" / "emojis"
    try:
        home_cache.mkdir(parents=True, exist_ok=True)
        return home_cache
    except (PermissionError, OSError) as exc:
        logger.warning("Emoji cache directory %s is unavailable: %s", home_cache, exc)
        return None


def load_cached_emoji(emoji_id: str, cache_dir: Path) -> str | None:
    """Loads a cached emoji file as a base64 Data URL if it exists."""
    if not emoji_id or not (emoji_id.isascii() and emoji_id.isdigit()):
        return None
    for ext in _CACHE_EXT_ORDER:
        try:
            cached_file = cache_dir / f"{emoji_id}{ext}"
            if cached_file.is_file() and cached_file.stat().st_size <= MAX_EMOJI_BYTES:
                raw_bytes = cached_file.read_bytes()
                mime = _mime_for_ext(ext)
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                return f"data:{mime};base64,{b64}"
        except Exception as exc:
            logger.warning("Failed to read cached emoji %s (%s): %s", emoji_id, ext, exc)
    return None


def _fetch_sticker_file_path(
    token: str,
    file_id: str,
    headers: dict[str, str],
    ctx: ssl.SSLContext,
    timeout: float,
) -> str | None:
    quoted_file_id = urllib.parse.quote(file_id, safe="")
    get_file_url = f"https://api.telegram.org/bot{token}/getFile?file_id={quoted_file_id}"
    file_req = urllib.request.Request(get_file_url, headers=headers)
    with urllib.request.urlopen(file_req, context=ctx, timeout=timeout) as f_resp:
        f_data = json.loads(_read_bounded(f_resp, MAX_API_JSON_BYTES).decode("utf-8"))
    if not isinstance(f_data, dict) or not f_data.get("ok"):
        return None
    f_result = f_data.get("result")
    file_path_str = f_result.get("file_path") if isinstance(f_result, dict) else None
    if not isinstance(file_path_str, str) or not _is_valid_telegram_file_path(file_path_str):
        return None
    return file_path_str


def _download_sticker_asset(
    token: str,
    sticker: dict[str, Any],
    cache_path: Path | None,
    ctx: ssl.SSLContext,
    timeout: float,
) -> tuple[str, str] | None:
    if not isinstance(sticker, dict):
        return None
    custom_id = str(sticker.get("custom_emoji_id") or "")
    if not (custom_id.isascii() and custom_id.isdigit()):
        return None

    thumb = sticker.get("thumbnail")
    file_id = thumb.get("file_id") if isinstance(thumb, dict) else None
    file_id = file_id or sticker.get("file_id")
    if not file_id or not isinstance(file_id, str):
        return None

    headers = {"User-Agent": f"tg-flowmap/{__version__}"}
    file_path_str = _fetch_sticker_file_path(token, file_id, headers, ctx, timeout)
    if file_path_str is None:
        return None

    dl_url = f"https://api.telegram.org/file/bot{token}/{file_path_str}"
    dl_req = urllib.request.Request(dl_url, headers=headers)
    with urllib.request.urlopen(dl_req, context=ctx, timeout=timeout) as dl_resp:
        raw_bytes = _read_bounded(dl_resp, MAX_EMOJI_BYTES)

    raw_ext = Path(file_path_str).suffix.lower()
    ext = raw_ext if raw_ext in ALLOWED_EMOJI_EXTS else ".webp"
    if cache_path is not None:
        target_file = cache_path / f"{custom_id}{ext}"
        if target_file.resolve().is_relative_to(cache_path.resolve()):
            try:
                atomic_write_bytes(target_file, raw_bytes)
            except OSError as exc:
                logger.warning("Failed to cache custom emoji %s in %s: %s", custom_id, target_file, exc)

    mime = _mime_for_ext(ext)
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return custom_id, f"data:{mime};base64,{b64}"


def _fetch_sticker_batch(
    token: str,
    batch: list[str],
    cache_path: Path | None,
    ctx: ssl.SSLContext,
    timeout: float,
) -> dict[str, str]:
    api_url = f"https://api.telegram.org/bot{token}/getCustomEmojiStickers"
    req_body = json.dumps({"custom_emoji_ids": batch}).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=req_body,
        headers={"Content-Type": "application/json", "User-Agent": f"tg-flowmap/{__version__}"},
        method="POST",
    )
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        resp_data = json.loads(_read_bounded(resp, MAX_API_JSON_BYTES).decode("utf-8"))

    if not isinstance(resp_data, dict):
        return {}
    if not resp_data.get("ok"):
        desc = _redact_token(str(resp_data.get("description") or "Unknown error"), token)
        logger.warning("Telegram API error: %s", desc)
        return {}
    stickers = resp_data.get("result")
    if not isinstance(stickers, list):
        return {}

    fetched: dict[str, str] = {}
    for sticker in stickers:
        try:
            res = _download_sticker_asset(token, sticker, cache_path, ctx, timeout)
            if res:
                custom_id, data_url = res
                fetched[custom_id] = data_url
        except Exception as exc:
            err_msg = _redact_token(str(exc), token)
            logger.warning(
                "Failed to download custom emoji %s: %s",
                sticker.get("custom_emoji_id") if isinstance(sticker, dict) else None,
                err_msg,
            )
            continue
    return fetched


def _partition_cached_emojis(
    emoji_ids: Iterable[str],
    cache_path: Path | None,
) -> tuple[dict[str, str], list[str]]:
    result_map: dict[str, str] = {}
    missing_ids: set[str] = set()
    for eid in emoji_ids:
        eid_str = str(eid).strip()
        if not eid_str:
            continue
        data_url = load_cached_emoji(eid_str, cache_path) if cache_path is not None else None
        if data_url:
            result_map[eid_str] = data_url
        else:
            missing_ids.add(eid_str)
    return result_map, [eid for eid in missing_ids if eid.isascii() and eid.isdigit()]


def fetch_custom_emojis(
    token: str,
    emoji_ids: Iterable[str],
    cache_dir: Path | None = None,
    timeout: float = 8.0,
) -> dict[str, str]:
    """Fetches Telegram Premium custom emojis by IDs using Telegram Bot API.

    Caches downloaded assets locally and returns mapping `{emoji_id: data_url}`.
    """
    if not isinstance(token, str) or not emoji_ids:
        return {}
    if not (isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and math.isfinite(timeout) and timeout > 0):
        timeout = 8.0
    clean_token = token.strip()
    if not clean_token:
        return {}

    cache_path = cache_dir if cache_dir is not None else get_default_cache_dir()
    if cache_path is not None:
        try:
            cache_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Emoji cache directory %s is not writable: %s", cache_path, exc)
            cache_path = None

    result_map, missing_list = _partition_cached_emojis(emoji_ids, cache_path)
    if not missing_list:
        return result_map

    ctx = ssl.create_default_context()
    for i in range(0, len(missing_list), 100):
        batch = missing_list[i : i + 100]
        try:
            result_map.update(_fetch_sticker_batch(clean_token, batch, cache_path, ctx, timeout))
        except Exception as e:
            err_msg = _redact_token(str(e), clean_token)
            logger.warning("Failed to fetch Telegram emoji stickers: %s", err_msg)

    return result_map
