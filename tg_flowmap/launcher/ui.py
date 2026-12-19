"""Вспомогательные функции консольного UI, путей и открытия файлов для launcher."""

from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent.parent.parent
PACKAGE_DATA_DIR = Path(__file__).resolve().parent / "templates"


def is_repo_checkout(base_dir: Path | None = None) -> bool:
    """Возвращает True, если пакет запущен из клона репозитория / editable-установки."""
    root = base_dir if base_dir is not None else SCRIPT_DIR
    return (root / "pyproject.toml").is_file() and (root / "run.py").is_file()


def get_work_dir() -> Path:
    """Возвращает корень репозитория в repo-режиме или CWD при установке в site-packages."""
    return SCRIPT_DIR if is_repo_checkout() else Path.cwd()


def get_output_dir() -> Path:
    """Возвращает директорию вывода отчётов для текущего режима установки."""
    return get_work_dir() / "output"


def get_config_path() -> Path:
    """Возвращает путь к config.json (корень репо, локальный CWD или ~/.config/tg-flowmap)."""
    if is_repo_checkout():
        return SCRIPT_DIR / "config.json"
    cwd_cfg = Path.cwd() / "config.json"
    if cwd_cfg.is_file():
        return cwd_cfg
    return Path.home() / ".config" / "tg-flowmap" / "config.json"


def get_demo_bot_path() -> Path:
    """Возвращает путь к демо-боту (examples/ в репо или встроенный package data)."""
    repo_demo = SCRIPT_DIR / "examples" / "sample_bot.py"
    if repo_demo.is_file():
        return repo_demo
    return PACKAGE_DATA_DIR / "sample_bot.py"

console: Any = None
questionary: Any = None
Choice: Any = None
Separator: Any = None
CUSTOM_STYLE: Any = None

try:
    import questionary as _questionary
    from questionary import Choice as _Choice
    from questionary import Separator as _Separator
    from questionary import Style as _Style
    from rich.console import Console

    HAS_RICH_UI = True
    console = Console(legacy_windows=False)
    questionary = _questionary
    Choice = _Choice
    Separator = _Separator
    CUSTOM_STYLE = _Style([
        ("qmark", "fg:#00d7d7 bold"),
        ("question", "bold"),
        ("answer", "fg:#00ff88 bold"),
        ("pointer", "fg:#00d7d7 bold"),
        ("highlighted", "fg:#00d7d7 bold"),
        ("selected", "fg:#00ff88"),
        ("separator", "fg:#555555"),
        ("instruction", "fg:#777777 italic"),
        ("text", ""),
        ("disabled", "fg:#555555 italic"),
    ])
except ImportError:
    HAS_RICH_UI = False


def setup_console_utf8() -> None:
    """Настраивает UTF-8 вывод для Windows-консоли."""
    if sys.platform != "win32":
        return
    try:
        out_reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(out_reconfigure):
            out_reconfigure(encoding="utf-8", errors="replace")
        err_reconfigure = getattr(sys.stderr, "reconfigure", None)
        if callable(err_reconfigure):
            err_reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass


def is_interactive() -> bool:
    """Возвращает True, если stdin/stdout являются интерактивным TTY и доступен Rich UI."""
    return sys.stdin.isatty() and sys.stdout.isatty() and HAS_RICH_UI


def clean_input_path(raw: str) -> Path | None:
    """Очищает введённый пользователем путь (кавычки, пробелы, drag-and-drop)."""
    text = raw.strip().strip('"').strip("'")
    if not text:
        return None

    def _safe_exists(candidate: Path) -> bool:
        try:
            return candidate.exists()
        except OSError:
            return False

    try:
        p = Path(text).expanduser()
        if _safe_exists(p):
            return p.resolve()
        cwd_p = (Path.cwd() / text).resolve()
        if _safe_exists(cwd_p):
            return cwd_p
        if is_repo_checkout():
            script_p = (SCRIPT_DIR / text).resolve()
            if _safe_exists(script_p):
                return script_p
    except OSError:
        return None
    return None


def open_in_browser(html_path: Path) -> None:
    """Открывает сгенерированную HTML-карту в системном браузере."""
    if not html_path.exists():
        return
    resolved = html_path.resolve()
    try:
        opened = webbrowser.open(resolved.as_uri())
    except Exception as e:
        msg = f"[!] Не удалось открыть браузер автоматически: {e}\n    Откройте файл вручную: {resolved}"
        if HAS_RICH_UI:
            console.print(f"[yellow]{msg}[/yellow]")
        else:
            print(msg)
        return
    if opened:
        if HAS_RICH_UI:
            console.print(f"\n🌐 [bold green]Интерактивная карта открыта в браузере:[/bold green] [cyan]{resolved}[/cyan]")
        else:
            print(f"\n🌐 Интерактивная карта: {resolved}")
    else:
        msg = f"[!] Браузер не открыл карту автоматически.\n    Откройте файл вручную: {resolved}"
        if HAS_RICH_UI:
            console.print(f"[yellow]{msg}[/yellow]")
        else:
            print(msg)


def open_path_in_editor(target_path: Path) -> None:
    """Открывает файл в редакторе ОС по умолчанию."""
    if sys.platform == "win32":
        os.startfile(target_path)
    elif sys.platform == "darwin":
        subprocess.Popen(
            ["open", str(target_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
        subprocess.Popen(
            ["xdg-open", str(target_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def wait_for_exit() -> None:
    """Приостанавливает завершение интерактивного окна до нажатия Enter."""
    if not sys.stdin.isatty():
        return
    try:
        input("\nНажмите Enter для завершения...")
    except (KeyboardInterrupt, EOFError, OSError):
        pass
