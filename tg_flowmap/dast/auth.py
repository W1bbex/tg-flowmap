"""Telethon-клиент и интерактивная авторизация пользовательской сессии."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import Any

from tg_flowmap.core.env import get_telegram_api_env

from .config import Config

logger = logging.getLogger(__name__)


def _session_storage_paths(session_path: Path) -> list[Path]:
    base = session_path if session_path.suffix == ".session" else session_path.with_name(f"{session_path.name}.session")
    return [
        base,
        Path(f"{base}-journal"),
        Path(f"{base}-wal"),
        Path(f"{base}-shm"),
    ]


def _is_posix() -> bool:
    return os.name == "posix"


def _chmod_if_too_open(path: Path, target_mode: int, label: str) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            logger.warning("%s %s (%o) слишком широкие; ограничиваю до %04o.", label, path, mode, target_mode)
            os.chmod(path, target_mode)
    except OSError as exc:
        logger.warning("Не удалось ограничить права %s %s: %s", label, path, exc)


def _harden_session_dir(session_dir: Path, root_dir: Path, *, parent_was_missing: bool) -> None:
    try:
        parent_resolved = session_dir.resolve()
        root_resolved = root_dir.resolve()
        inside_root_subdir = parent_resolved != root_resolved and parent_resolved.is_relative_to(root_resolved)
        if (inside_root_subdir or parent_was_missing) and parent_resolved != root_resolved:
            _chmod_if_too_open(session_dir, 0o700, "Права каталога сессий")
    except OSError as exc:
        logger.warning("Не удалось проверить права каталога сессий %s: %s", session_dir, exc)


def _precreate_session_file(session_file: Path) -> None:
    if session_file.exists():
        return
    try:
        fd = os.open(session_file, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("Не удалось создать session-файл %s с правами 0600: %s", session_file, exc)


def harden_session_permissions(
    session_path: Path,
    *,
    root_dir: Path | None = None,
    precreate: bool = False,
) -> None:
    """Ограничивает права доступа к файлам Telethon-сессии (0600, и 0700 для выделенной подпапки) на POSIX."""
    paths = _session_storage_paths(session_path)
    session_file = paths[0]
    parent_was_missing = not session_file.parent.exists()
    session_file.parent.mkdir(parents=True, exist_ok=True)
    if not _is_posix():
        return
    if root_dir is not None:
        _harden_session_dir(session_file.parent, root_dir, parent_was_missing=parent_was_missing)
    if precreate:
        _precreate_session_file(session_file)
    for candidate in paths:
        if candidate.exists():
            _chmod_if_too_open(candidate, 0o600, "Права session-файла")


async def create_client(cfg: Config) -> Any:
    """Создаёт TelegramClient (session-файл в папке проекта)."""
    from telethon import TelegramClient

    env_api_id, env_api_hash = get_telegram_api_env()
    api_id = cfg.api_id or env_api_id
    api_hash = cfg.api_hash or env_api_hash

    placeholder_markers = ("PUT_YOUR", "YOUR_TELEGRAM_API_HASH")
    if isinstance(api_id, bool):
        api_id_num = 0
    else:
        try:
            api_id_num = int(api_id) if api_id is not None else 0
        except (TypeError, ValueError):
            api_id_num = 0

    if (
        api_id_num <= 0
        or not api_hash
        or any(m in str(api_hash) for m in placeholder_markers)
        or any(m in str(api_id) for m in placeholder_markers)
    ):
        raise RuntimeError(
            "API credentials не настроены: укажите api_id и api_hash в config.json "
            "или через переменные окружения TELEGRAM_API_ID / TELEGRAM_API_HASH "
            "(получить на my.telegram.org → API development tools). "
            "См. README.md."
        )
    harden_session_permissions(cfg.session_path, root_dir=cfg.root, precreate=True)
    return TelegramClient(str(cfg.session_path), api_id_num, str(api_hash))


async def ensure_authorized(client: Any) -> bool:
    """Подключается и при первом запуске проводит интерактивный вход
    (телефон → код из Telegram → 2FA-пароль, если задан)."""
    session_filename = getattr(getattr(client, "session", None), "filename", None)
    await client.connect()
    if session_filename and session_filename != ":memory:":
        harden_session_permissions(Path(session_filename))
    if await client.is_user_authorized():
        return True
    await client.start()  # интерактивные prompt-ы Telethon в консоли
    if session_filename and session_filename != ":memory:":
        harden_session_permissions(Path(session_filename))
    return bool(await client.is_user_authorized())
