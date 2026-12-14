"""Telethon-клиент и интерактивная авторизация пользовательской сессии."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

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
        try:
            parent_resolved = session_file.parent.resolve()
            root_resolved = root_dir.resolve()
            inside_root_subdir = parent_resolved != root_resolved and parent_resolved.is_relative_to(root_resolved)
            if (inside_root_subdir or parent_was_missing) and parent_resolved != root_resolved:
                dir_mode = stat.S_IMODE(session_file.parent.stat().st_mode)
                if dir_mode & 0o077:
                    logger.warning(
                        "Права каталога сессий %s (%o) слишком широкие; ограничиваю до 0700.",
                        session_file.parent,
                        dir_mode,
                    )
                    os.chmod(session_file.parent, 0o700)
        except OSError as exc:
            logger.warning("Не удалось проверить права каталога сессий %s: %s", session_file.parent, exc)

    if precreate and not session_file.exists():
        try:
            fd = os.open(session_file, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        except OSError as exc:
            logger.warning("Не удалось создать session-файл %s с правами 0600: %s", session_file, exc)

    for candidate in paths:
        if not candidate.exists():
            continue
        try:
            mode = stat.S_IMODE(candidate.stat().st_mode)
            if mode & 0o077:
                logger.warning(
                    "Session-файл %s имеет слишком широкие права (%o); ограничиваю до 0600.",
                    candidate,
                    mode,
                )
                os.chmod(candidate, 0o600)
        except OSError as exc:
            logger.warning("Не удалось ограничить права на session-файл %s: %s", candidate, exc)


async def create_client(cfg: Config):
    """Создаёт TelegramClient (session-файл в папке проекта)."""
    from telethon import TelegramClient

    api_id = cfg.api_id or os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID")
    api_hash = cfg.api_hash or os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH")

    placeholder_markers = ("PUT_YOUR", "YOUR_TELEGRAM_API_HASH")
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


async def ensure_authorized(client) -> bool:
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
    return await client.is_user_authorized()
