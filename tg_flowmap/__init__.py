"""tg-flowmap: статический и динамический анализатор навигации Telegram-ботов."""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _resolve_version() -> str:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8")
            if re.search(r'(?m)^name\s*=\s*["\']tg-flowmap["\']', text):
                m = re.search(r'(?m)^version\s*=\s*["\']([^"\']+)["\']', text)
                if m:
                    return m.group(1).strip()
        except OSError:
            pass
    try:
        return version("tg-flowmap")
    except PackageNotFoundError:
        return "1.2.1"


__version__ = _resolve_version()

__all__ = ["__version__"]
