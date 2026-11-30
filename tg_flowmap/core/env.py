"""Загрузка токена Telegram-бота из переменных окружения и `.env`-файлов."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def load_env_token(target_path: Path) -> Optional[str]:
    """Ищет `TELEGRAM_BOT_TOKEN` или `BOT_TOKEN` в окружении и `.env`-файлах."""
    for var in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN"):
        val = os.environ.get(var)
        if val and ":" in val:
            return val.strip()

    target_env = target_path / ".env" if target_path.is_dir() else target_path.parent / ".env"
    raw_candidates = [
        target_env,
        target_path.parent / ".env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent.parent / ".env",
    ]
    candidate_envs: list[Path] = []
    seen_resolved: set[Path] = set()
    for env_path in raw_candidates:
        try:
            resolved = env_path.resolve()
        except OSError:
            resolved = env_path
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        candidate_envs.append(env_path)
    for env_path in candidate_envs:
        if env_path.exists():
            try:
                for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN") and ":" in v:
                        return v
            except Exception as exc:
                logger.warning("Не удалось прочитать %s (%s): %s", env_path, type(exc).__name__, exc)
    return None
