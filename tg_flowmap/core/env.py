"""Загрузка токена Telegram-бота из переменных окружения и `.env`-файлов."""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


_TOKEN_VARS = ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN")


def _candidate_env_paths(target_path: Path) -> list[Path]:
    target_env = target_path / ".env" if target_path.is_dir() else target_path.parent / ".env"
    raw_candidates = [
        target_env,
        target_path.parent / ".env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent.parent / ".env",
    ]
    candidates: list[Path] = []
    seen_resolved: set[Path] = set()
    for env_path in raw_candidates:
        try:
            resolved = env_path.resolve()
        except OSError:
            resolved = env_path
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        candidates.append(env_path)
    return candidates


def _read_token_from_env_file(env_path: Path) -> str | None:
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        logger.warning("Не удалось прочитать %s (%s): %s", env_path, type(exc).__name__, exc)
        return None
    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip("'\"")
        if k.strip() in _TOKEN_VARS and ":" in v:
            return v
    return None


def load_env_token(target_path: Path) -> str | None:
    """Ищет `TELEGRAM_BOT_TOKEN` или `BOT_TOKEN` в окружении и `.env`-файлах."""
    for var in _TOKEN_VARS:
        val = os.environ.get(var)
        if val and ":" in val:
            return val.strip()

    for env_path in _candidate_env_paths(target_path):
        if env_path.exists():
            token = _read_token_from_env_file(env_path)
            if token is not None:
                return token
    return None


def get_telegram_api_env() -> tuple[str | None, str | None]:
    """Reads Telegram API credentials (`TELEGRAM_API_ID`/`API_ID`, `TELEGRAM_API_HASH`/`API_HASH`)."""
    api_id = os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH")
    return api_id, api_hash
