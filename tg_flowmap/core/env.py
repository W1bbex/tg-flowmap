"""Загрузка токена Telegram-бота из переменных окружения и `.env`-файлов."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def load_env_token(target_path: Path) -> Optional[str]:
    """Ищет `TELEGRAM_BOT_TOKEN` или `BOT_TOKEN` в окружении и `.env`-файлах."""
    for var in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN"):
        val = os.environ.get(var)
        if val and ":" in val:
            return val.strip()

    candidate_envs = [
        Path.cwd() / ".env",
        target_path / ".env" if target_path.is_dir() else target_path.parent / ".env",
        target_path.parent / ".env",
        Path(__file__).resolve().parent.parent.parent / ".env",
    ]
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
            except Exception:
                pass
    return None
