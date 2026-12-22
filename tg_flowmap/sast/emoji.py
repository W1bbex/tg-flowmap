from __future__ import annotations

import base64
import json
import logging
import re
import ssl
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tg_flowmap import __version__
from tg_flowmap.core.fs_utils import atomic_write_bytes

logger = logging.getLogger(__name__)

ALLOWED_EMOJI_EXTS = frozenset({".webp", ".png", ".jpg", ".jpeg", ".gif", ".tgs", ".webm"})


def _mime_for_ext(ext: str) -> str:
    if ext == ".svg":
        return "image/svg+xml"
    if ext == ".tgs":
        return "application/x-tgsticker"
    if ext == ".webm":
        return "video/webm"
    return f"image/{ext.lstrip('.')}"


def get_default_cache_dir() -> Path | None:
    """Returns local project cache directory for downloaded emojis,
    falling back to user home cache if project directory is read-only or in site-packages.
    Returns None if neither directory is writable.
    """
    local_dir = Path(__file__).resolve().parent.parent / ".cache" / "emojis"
    is_site_packages = any(p in str(local_dir).lower() for p in ("site-packages", "dist-packages"))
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
    for ext in (".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".tgs", ".webm"):
        try:
            cached_file = cache_dir / f"{emoji_id}{ext}"
            if cached_file.exists():
                raw_bytes = cached_file.read_bytes()
                mime = _mime_for_ext(ext)
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                return f"data:{mime};base64,{b64}"
        except Exception as exc:
            logger.warning("Failed to read cached emoji %s (%s): %s", emoji_id, ext, exc)
    return None


def _download_sticker_asset(
    token: str,
    sticker: dict[str, Any],
    cache_path: Path | None,
    ctx: ssl.SSLContext,
    timeout: float,
) -> tuple[str, str] | None:
    custom_id = str(sticker.get("custom_emoji_id") or "")
    if not custom_id:
        return None

    file_id = None
    if sticker.get("thumbnail") and sticker["thumbnail"].get("file_id"):
        file_id = sticker["thumbnail"]["file_id"]
    elif sticker.get("file_id"):
        file_id = sticker["file_id"]
    if not file_id:
        return None

    get_file_url = f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}"
    headers = {"User-Agent": f"tg-flowmap/{__version__}"}
    file_req = urllib.request.Request(get_file_url, headers=headers)
    with urllib.request.urlopen(file_req, context=ctx, timeout=timeout) as f_resp:
        f_data = json.loads(f_resp.read().decode("utf-8"))
    if not f_data.get("ok"):
        return None

    file_path_str = f_data["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{token}/{file_path_str}"
    dl_req = urllib.request.Request(dl_url, headers=headers)
    with urllib.request.urlopen(dl_req, context=ctx, timeout=timeout) as dl_resp:
        raw_bytes = dl_resp.read()

    raw_ext = Path(file_path_str).suffix.lower()
    ext = raw_ext if raw_ext in ALLOWED_EMOJI_EXTS else ".webp"
    if cache_path is not None:
        safe_id = re.sub(r"[^0-9a-zA-Z_-]", "", custom_id) or "emoji"
        target_file = cache_path / f"{safe_id}{ext}"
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
        resp_data = json.loads(resp.read().decode("utf-8"))

    if not resp_data.get("ok"):
        desc = resp_data.get("description", "Unknown error")
        logger.warning("Telegram API error: %s", desc)
        return {}

    fetched: dict[str, str] = {}
    for sticker in resp_data.get("result", []):
        try:
            res = _download_sticker_asset(token, sticker, cache_path, ctx, timeout)
            if res:
                custom_id, data_url = res
                fetched[custom_id] = data_url
        except Exception as exc:
            err_msg = str(exc).replace(token, "[REDACTED_TOKEN]")
            logger.warning("Failed to download custom emoji %s: %s", sticker.get("custom_emoji_id"), err_msg)
            continue
    return fetched


def fetch_custom_emojis(
    token: str,
    emoji_ids: Iterable[str],
    cache_dir: Path | None = None,
    timeout: float = 8.0,
) -> dict[str, str]:
    """Fetches Telegram Premium custom emojis by IDs using Telegram Bot API.

    Caches downloaded assets locally and returns mapping `{emoji_id: data_url}`.
    """
    clean_token = token.strip()
    if not clean_token or not emoji_ids:
        return {}

    cache_path = cache_dir if cache_dir is not None else get_default_cache_dir()
    if cache_path is not None:
        try:
            cache_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Emoji cache directory %s is not writable: %s", cache_path, exc)
            cache_path = None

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

    missing_list = [eid for eid in missing_ids if eid.isascii() and eid.isdigit()]
    if not missing_list:
        return result_map

    ctx = ssl.create_default_context()
    for i in range(0, len(missing_list), 100):
        batch = missing_list[i : i + 100]
        try:
            result_map.update(_fetch_sticker_batch(clean_token, batch, cache_path, ctx, timeout))
        except Exception as e:
            err_msg = str(e).replace(clean_token, "[REDACTED_TOKEN]")
            logger.warning("Failed to fetch Telegram emoji stickers: %s", err_msg)

    return result_map
