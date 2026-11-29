"""Мастер настройки Telethon `config.json` для DAST-обхода."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from tg_flowmap.launcher import ui
from tg_flowmap.launcher.ui import (
    CUSTOM_STYLE,
    Choice,
    HAS_RICH_UI,
    SCRIPT_DIR,
    Separator,
    console,
    is_interactive,
    open_path_in_editor,
    questionary,
)


def is_telethon_configured(cfg_path: Path) -> bool:
    """Проверяет, что config.json существует и содержит валидные api_id и api_hash."""
    if not cfg_path.exists():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        api_id = data.get("api_id")
        api_hash = str(data.get("api_hash", "")).strip()
        if isinstance(api_id, int) and api_id > 0 and len(api_hash) >= 10 and api_hash != "YOUR_TELEGRAM_API_HASH":
            return True
    except Exception:
        pass
    return False


def get_telethon_status_summary(cfg_path: Path) -> tuple[str, bool]:
    """Возвращает короткий бейдж состояния настройки Telethon и булев флаг."""
    if is_telethon_configured(cfg_path):
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            api_id = data.get("api_id")
            return f"[green]● готов[/green] [dim](id: {api_id})[/dim]", True
        except Exception:
            return "[green]● готов[/green]", True
    return "[yellow]○ нужен API ключ[/yellow]", False


def _write_template_if_missing(cfg_path: Path) -> None:
    if cfg_path.exists():
        return
    example_path = SCRIPT_DIR / "config.example.json"
    if example_path.exists():
        shutil.copy(example_path, cfg_path)
    else:
        cfg_path.write_text(
            json.dumps(
                {
                    "api_id": 0,
                    "api_hash": "YOUR_TELEGRAM_API_HASH",
                    "session_name": "market_research",
                    "bots": [],
                    "delay_min": 2.0,
                    "delay_max": 5.0,
                },
                indent=2,
            ),
            encoding="utf-8",
        )


def _quick_configure_telethon(cfg_path: Path) -> bool:
    if is_interactive():
        api_id_val = questionary.text(
            "Введите ваш api_id (число):",
            validate=lambda v: (v.strip().isdigit() and int(v.strip()) > 0) or "api_id должен быть числом",
            style=CUSTOM_STYLE,
        ).ask()
        if not api_id_val:
            return False

        api_hash_val = questionary.text(
            "Введите ваш api_hash (32 символа):",
            validate=lambda v: len(v.strip()) >= 10 or "api_hash слишком короткий",
            style=CUSTOM_STYLE,
        ).ask()
        if not api_hash_val:
            return False
    else:
        api_id_val = input("api_id: ").strip()
        api_hash_val = input("api_hash: ").strip()
        if (
            not api_id_val.isascii()
            or not api_id_val.isdigit()
            or int(api_id_val) <= 0
            or len(api_hash_val) < 10
            or api_hash_val == "YOUR_TELEGRAM_API_HASH"
        ):
            print("[ERROR] Некорректные параметры.")
            return False

    config_data = {
        "api_id": int(api_id_val.strip()),
        "api_hash": api_hash_val.strip(),
        "session_name": "market_research",
        "bots": [],
        "language": "ru",
        "delay_min": 2.0,
        "delay_max": 5.0,
        "max_depth": 8,
        "max_actions_per_bot": 300,
    }
    try:
        cfg_path.write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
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


def handle_config_action() -> None:
    cfg_file = SCRIPT_DIR / "config.json"
    configured = is_telethon_configured(cfg_file)

    if HAS_RICH_UI:
        badge, _ = get_telethon_status_summary(cfg_file)
        console.print(f"\n[bold cyan]⚙️  Настройки Telegram API[/bold cyan] [dim]•[/dim] {badge}")
        console.print(f"[dim]Файл: {cfg_file.resolve()}[/dim]\n")

    if is_interactive():
        choices = [
            Choice("⚡ Настроить ключи (api_id и api_hash)", value="wizard"),
            Choice("📝 Открыть config.json в блокноте", value="open"),
        ]
        if configured:
            choices.append(Choice("🗑️  Сбросить настройки", value="reset"))
        choices.append(Separator())
        choices.append(Choice("⬅️  Назад", value="back"))

        action = questionary.select("Действие:", choices=choices, style=CUSTOM_STYLE).ask()
    else:
        print("[1] Настроить ключи")
        print("[2] Открыть в блокноте")
        if configured:
            print("[3] Сбросить настройки")
        print("[0] Назад")
        raw = input("Выбор [1]: ").strip()
        action = (
            "wizard"
            if raw in ("", "1")
            else "open"
            if raw == "2"
            else "reset"
            if (raw == "3" and configured)
            else "back"
        )

    if action == "wizard":
        run_telegram_config_wizard(cfg_file)
    elif action == "open":
        _write_template_if_missing(cfg_file)
        try:
            open_path_in_editor(cfg_file)
        except OSError:
            print(f"[!] Откройте вручную: {cfg_file.resolve()}")
    elif action == "reset":
        if cfg_file.exists():
            if is_interactive():
                confirmed = questionary.confirm(
                    f"Удалить {cfg_file.name} с сохранёнными ключами?",
                    default=False,
                    style=CUSTOM_STYLE,
                ).ask()
            else:
                ans = input(f"Удалить {cfg_file.name}? [y/N]: ").strip().lower()
                confirmed = ans in ("y", "yes", "д", "да")
            if confirmed:
                cfg_file.unlink()
                if HAS_RICH_UI:
                    console.print("[green]✔ Настройки сброшены.[/green]")
                else:
                    print("✔ Настройки сброшены.")
