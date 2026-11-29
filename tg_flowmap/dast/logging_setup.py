"""Настройка логирования: запись детальных логов Telethon в logs/telethon.log
с ротацией файлов и предотвращение засорения консоли.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging(
    log_dir: Path | str = "logs",
    max_mb: float = 5.0,
    backup_count: int = 3,
) -> None:
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = (log_dir / "telethon.log").resolve()

    max_bytes = int(max_mb * 1024 * 1024)
    file_formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s [%(name)s:%(lineno)d] %(message)s"
    )

    def _find_existing_handler(target_logger: logging.Logger) -> RotatingFileHandler | None:
        for h in target_logger.handlers:
            if isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == log_file:
                return h
        return None

    telethon_logger = logging.getLogger("telethon")
    telethon_logger.setLevel(logging.DEBUG)
    telethon_logger.propagate = False

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    file_handler = _find_existing_handler(telethon_logger) or _find_existing_handler(root_logger)
    if file_handler is None:
        file_handler = RotatingFileHandler(
            str(log_file),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(logging.DEBUG)

    if file_handler not in telethon_logger.handlers:
        telethon_logger.addHandler(file_handler)
    if file_handler not in root_logger.handlers:
        root_logger.addHandler(file_handler)
