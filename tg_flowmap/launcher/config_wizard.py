"""Мастер настройки Telethon `config.json` для DAST-обхода."""

from __future__ import annotations

import getpass
import json
import logging
from pathlib import Path
from typing import Any

from tg_flowmap.core.env import get_telegram_api_env
from tg_flowmap.core.fs_utils import atomic_write_text
from tg_flowmap.dast.config import SPEED_PROFILES
from tg_flowmap.launcher import ui
from tg_flowmap.launcher.ui import (
    CUSTOM_STYLE,
    HAS_RICH_UI,
    PACKAGE_DATA_DIR,
    SCRIPT_DIR,
    Choice,
    Separator,
    console,
    get_config_path,
    is_interactive,
    open_path_in_editor,
    questionary,
)

logger = logging.getLogger(__name__)


def _parse_api_id(raw: Any) -> int | None:
    if type(raw) is int:
        return raw if raw > 0 else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.isascii() and s.isdigit():
            val = int(s)
            return val if val > 0 else None
    return None


_PLACEHOLDER_MARKERS = ("PUT_YOUR", "YOUR_TELEGRAM_API_HASH")


def _validate_api_hash(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    return len(cleaned) >= 10 and not any(m in cleaned for m in _PLACEHOLDER_MARKERS)


def _diagnose_telethon_config(cfg_path: Path) -> tuple[bool, int | None, str | None]:
    env_api_id, env_api_hash = get_telegram_api_env()
    parsed_env_id = _parse_api_id(env_api_id)
    if not cfg_path.exists():
        if parsed_env_id is not None and _validate_api_hash(env_api_hash):
            return True, parsed_env_id, None
        return False, None, "файл не найден"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        logger.warning("Ошибка чтения %s (%s): %s", cfg_path, type(exc).__name__, exc)
        return False, None, "ошибка кодировки (ожидается UTF-8)"
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ошибка чтения %s (%s): %s", cfg_path, type(exc).__name__, exc)
        return False, None, f"ошибка чтения JSON ({type(exc).__name__})"
    if not isinstance(data, dict):
        return False, None, "ожидался JSON-объект"
    api_id = _parse_api_id(data.get("api_id"))
    if api_id is None:
        api_id = parsed_env_id
    if api_id is None:
        return False, None, "некорректный api_id (нужно целое число > 0)"
    raw_hash = data.get("api_hash")
    if not _validate_api_hash(raw_hash):
        if _validate_api_hash(env_api_hash):
            return True, api_id, None
        return False, None, "не задан валидный api_hash"
    return True, api_id, None


def is_telethon_configured(cfg_path: Path) -> bool:
    """Проверяет, что config.json существует и содержит валидные api_id и api_hash."""
    ok, _, _ = _diagnose_telethon_config(cfg_path)
    return ok


def get_telethon_status_summary(cfg_path: Path) -> tuple[str, bool]:
    """Возвращает короткий бейдж состояния настройки Telethon и булев флаг."""
    ok, api_id, err = _diagnose_telethon_config(cfg_path)
    if ok:
        return f"[green]● готов[/green] [dim](id: {api_id})[/dim]", True
    if cfg_path.exists() and err:
        return f"[yellow]○ {err}[/yellow]", False
    return "[yellow]○ нужен API ключ[/yellow]", False


def _write_template_if_missing(cfg_path: Path) -> None:
    if cfg_path.exists():
        return
    example_path = SCRIPT_DIR / "config.example.json"
    pkg_example = PACKAGE_DATA_DIR / "config.example.json"
    if example_path.exists():
        atomic_write_text(cfg_path, example_path.read_text(encoding="utf-8"), mode=0o600)
    elif pkg_example.exists():
        atomic_write_text(cfg_path, pkg_example.read_text(encoding="utf-8"), mode=0o600)
    else:
        atomic_write_text(
            cfg_path,
            json.dumps(
                {
                    "api_id": 0,
                    "api_hash": "YOUR_TELEGRAM_API_HASH",
                    "session_name": "market_research",
                    "bots": [],
                    "speed_profile": "balanced",
                    "delay_min": 0.3,
                    "delay_max": 0.7,
                },
                indent=2,
            ),
            mode=0o600,
        )


def _validate_api_id_input(raw: Any) -> bool | str:
    return (_parse_api_id(raw) is not None) or "api_id должен быть целым числом > 0"


def _validate_api_hash_input(raw: Any) -> bool | str:
    cleaned = str(raw or "").strip()
    if len(cleaned) < 10 or cleaned == "YOUR_TELEGRAM_API_HASH":
        return "Укажите реальный api_hash (минимум 10 символов)"
    return True


def _load_existing_config_for_update(cfg_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not cfg_path.exists():
        return None, None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Ошибка чтения %s (%s): %s", cfg_path, type(exc).__name__, exc)
        return (
            None,
            f"Не удалось прочитать {cfg_path.name} ({type(exc).__name__}): "
            "существующий файл оставлен без изменений. Исправьте его вручную или используйте «Сбросить настройки».",
        )
    if not isinstance(data, dict):
        return (
            None,
            f"{cfg_path.name} должен содержать JSON-объект: существующий файл оставлен без изменений.",
        )
    return data, None


def _prompt_telegram_credentials() -> tuple[str, str] | None:
    if is_interactive():
        api_id_val = questionary.text(
            "Введите ваш api_id (число):",
            validate=_validate_api_id_input,
            style=CUSTOM_STYLE,
        ).ask()
        if not api_id_val:
            return None
        api_hash_val = questionary.password(
            "Введите ваш api_hash (32 символа):",
            validate=_validate_api_hash_input,
            style=CUSTOM_STYLE,
        ).ask()
        return (api_id_val, api_hash_val) if api_hash_val else None

    api_id_val = input("api_id: ").strip()
    api_hash_val = getpass.getpass("api_hash: ").strip()
    if (
        not api_id_val.isascii()
        or not api_id_val.isdigit()
        or int(api_id_val) <= 0
        or len(api_hash_val) < 10
        or api_hash_val == "YOUR_TELEGRAM_API_HASH"
    ):
        print("[ERROR] Некорректные параметры.")
        return None
    return api_id_val, api_hash_val


def _quick_configure_telethon(cfg_path: Path) -> bool:
    existing_data, read_err = _load_existing_config_for_update(cfg_path)
    if read_err is not None:
        if HAS_RICH_UI:
            console.print(f"[bold red]❌ {read_err}[/bold red]")
        else:
            print(f"[ERROR] {read_err}")
        return False

    creds = _prompt_telegram_credentials()
    if creds is None:
        return False
    api_id_val, api_hash_val = creds

    if existing_data is not None:
        config_data = dict(existing_data)
        config_data["api_id"] = int(api_id_val.strip())
        config_data["api_hash"] = api_hash_val.strip()
    else:
        config_data = {
            "api_id": int(api_id_val.strip()),
            "api_hash": api_hash_val.strip(),
            "session_name": "market_research",
            "bots": [],
            "language": "ru",
            "speed_profile": "balanced",
            "delay_min": 0.3,
            "delay_max": 0.7,
            "max_depth": 8,
            "max_actions_per_bot": 300,
        }
    try:
        atomic_write_text(cfg_path, json.dumps(config_data, ensure_ascii=False, indent=2), mode=0o600)
        if HAS_RICH_UI:
            console.print(f"\n[green]✔ Ключи сохранены в {cfg_path.name} (защищён в .gitignore).[/green]\n")
        else:
            print(f"✔ Конфигурация сохранена в {cfg_path.name}")
        return True
    except Exception as e:
        if HAS_RICH_UI:
            console.print(f"[bold red]❌ Ошибка записи config.json: {e}[/bold red]")
        else:
            print(f"[ERROR] Ошибка записи config.json: {e}")
        return False


def run_telegram_config_wizard(cfg_path: Path) -> bool:
    """Интерактивный мастер настройки config.json для Telethon."""
    if HAS_RICH_UI:
        console.print("\n[bold cyan]⚙️  Настройка Telegram API для обхода чужих ботов[/bold cyan]")
        console.print("[dim]Ключи api_id и api_hash берутся бесплатно за 1 минуту: [underline]https://my.telegram.org/apps[/underline][/dim]\n")
    else:
        print("\n⚙️  Настройка Telegram API (https://my.telegram.org/apps)")

    if is_interactive():
        action = questionary.select(
            "Как настроить ключи?",
            choices=[
                Choice("⚡ Ввести api_id и api_hash прямо сейчас", value="quick"),
                Choice("📝 Создать config.json и открыть в блокноте", value="template"),
                Choice("⬅️  Назад", value="back"),
            ],
            style=CUSTOM_STYLE,
        ).ask()
    else:
        print("[1] Быстрая настройка (ввести api_id и api_hash)")
        print("[2] Создать config.json из шаблона")
        print("[0] Назад")
        raw_choice = input("Выбор [1]: ").strip()
        action = "quick" if raw_choice in ("", "1") else "template" if raw_choice == "2" else "back"

    if action == "quick":
        return _quick_configure_telethon(cfg_path)

    if action == "template":
        _write_template_if_missing(cfg_path)
        if HAS_RICH_UI:
            console.print(f"\n[green]✔ Создан шаблон {cfg_path.name}. Открываем в редакторе...[/green]")
        else:
            print(f"✔ Создан шаблон {cfg_path.name}. Открываем...")

        try:
            open_path_in_editor(cfg_path)
        except Exception:
            print(f"[!] Откройте вручную: {cfg_path.resolve()}")

        if is_interactive():
            ui.questionary.press_any_key_to_continue("Отредактируйте файл, сохраните его и нажмите любую клавишу...").ask()
        else:
            input("Отредактируйте файл и нажмите Enter...")

        return is_telethon_configured(cfg_path)

    return False


def configure_speed_profile(cfg_path: Path) -> bool:
    """Выбирает и сохраняет профиль скорости DAST-обхода (safe / balanced / fast) в config.json."""
    existing_data, read_err = _load_existing_config_for_update(cfg_path)
    if read_err is not None:
        if HAS_RICH_UI:
            console.print(f"[bold red]❌ {read_err}[/bold red]")
        else:
            print(f"[ERROR] {read_err}")
        return False

    if is_interactive():
        selected = questionary.select(
            "Профиль скорости DAST-обхода:",
            choices=[
                Choice("⚖️  Balanced (рекомендуется: пауза 0.3–0.7 с, stab 0.9 с)", value="balanced"),
                Choice("🛡️  Safe (консервативный: пауза 2.0–5.0 с, stab 3.0 с)", value="safe"),
                Choice("⚡ Fast (свои боты/стенды: пауза 0.1–0.2 с, stab 0.9 с)", value="fast"),
                Choice("⬅️  Отмена", value="back"),
            ],
            style=CUSTOM_STYLE,
        ).ask()
    else:
        print("[1] Balanced (по умолчанию: 0.3–0.7 с, stab 0.9 с)")
        print("[2] Safe (консервативный: 2.0–5.0 с, stab 3.0 с)")
        print("[3] Fast (быстрый для своих ботов: 0.1–0.2 с, stab 0.9 с)")
        print("[0] Отмена")
        raw_choice = input("Профиль [1]: ").strip()
        selected = (
            "balanced"
            if raw_choice in ("", "1")
            else "safe"
            if raw_choice == "2"
            else "fast"
            if raw_choice == "3"
            else "back"
        )

    if selected not in SPEED_PROFILES:
        return False

    config_data = dict(existing_data) if existing_data is not None else {
        "api_id": 0,
        "api_hash": "YOUR_TELEGRAM_API_HASH",
        "session_name": "market_research",
        "bots": [],
        "language": "ru",
    }
    config_data["speed_profile"] = selected
    config_data.update(SPEED_PROFILES[selected])
    try:
        atomic_write_text(cfg_path, json.dumps(config_data, ensure_ascii=False, indent=2), mode=0o600)
        if HAS_RICH_UI:
            console.print(f"[green]✔ Профиль скорости '{selected}' сохранён в {cfg_path.name}.[/green]")
        else:
            print(f"✔ Профиль скорости '{selected}' сохранён в {cfg_path.name}")
        return True
    except Exception as e:
        if HAS_RICH_UI:
            console.print(f"[bold red]❌ Ошибка записи config.json: {e}[/bold red]")
        else:
            print(f"[ERROR] Ошибка записи config.json: {e}")
        return False


def _prompt_config_action(can_reset: bool) -> str:
    if is_interactive():
        choices = [
            Choice("⚡ Настроить ключи (api_id и api_hash)", value="wizard"),
            Choice("🚀 Выбрать профиль скорости DAST (safe / balanced / fast)", value="speed"),
            Choice("📝 Открыть config.json в блокноте", value="open"),
        ]
        if can_reset:
            choices.append(Choice("🗑️  Сбросить настройки", value="reset"))
        choices.extend([Separator(), Choice("⬅️  Назад", value="back")])
        return str(questionary.select("Действие:", choices=choices, style=CUSTOM_STYLE).ask() or "back")

    print("[1] Настроить ключи")
    print("[2] Выбрать профиль скорости DAST")
    print("[3] Открыть в блокноте")
    if can_reset:
        print("[4] Сбросить настройки")
    print("[0] Назад")
    raw = input("Выбор [1]: ").strip()
    if raw in ("", "1"):
        return "wizard"
    if raw == "2":
        return "speed"
    if raw == "3":
        return "open"
    if raw == "4" and can_reset:
        return "reset"
    return "back"


def _reset_config_file(cfg_file: Path) -> None:
    if not cfg_file.exists():
        return
    if is_interactive():
        confirmed = questionary.confirm(
            f"Удалить {cfg_file.name} с сохранёнными ключами?",
            default=False,
            style=CUSTOM_STYLE,
        ).ask()
    else:
        ans = input(f"Удалить {cfg_file.name}? [y/N]: ").strip().lower()
        confirmed = ans in ("y", "yes", "д", "да")
    if not confirmed:
        return
    cfg_file.unlink()
    if HAS_RICH_UI:
        console.print("[green]✔ Настройки сброшены.[/green]")
    else:
        print("✔ Настройки сброшены.")


def handle_config_action() -> int:
    cfg_file = get_config_path()
    if HAS_RICH_UI:
        badge, _ = get_telethon_status_summary(cfg_file)
        console.print(f"\n[bold cyan]⚙️  Настройки Telegram API[/bold cyan] [dim]•[/dim] {badge}")
        console.print(f"[dim]Файл: {cfg_file.resolve()}[/dim]\n")

    action = _prompt_config_action(cfg_file.is_file())
    if action == "wizard":
        run_telegram_config_wizard(cfg_file)
    elif action == "speed":
        configure_speed_profile(cfg_file)
    elif action == "open":
        _write_template_if_missing(cfg_file)
        try:
            open_path_in_editor(cfg_file)
        except OSError:
            print(f"[!] Откройте вручную: {cfg_file.resolve()}")
            return 1
    elif action == "reset":
        _reset_config_file(cfg_file)
    return 0
