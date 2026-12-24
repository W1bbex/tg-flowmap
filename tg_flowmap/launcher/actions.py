"""Интерактивные сценарии и главное меню `run.py`."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

from tg_flowmap import __version__
from tg_flowmap.cli import (
    reserved_sast_output_stem,
    run_analysis,
    run_compare,
    run_dast_scan,
    validate_sast_target,
)
from tg_flowmap.core.env import load_env_token
from tg_flowmap.core.fs_utils import safe_bot_slug
from tg_flowmap.dast.config import normalize_bot_username
from tg_flowmap.launcher.config_wizard import (
    get_telethon_status_summary,
    is_telethon_configured,
    run_telegram_config_wizard,
)
from tg_flowmap.launcher.config_wizard import (
    handle_config_action as handle_config_action,
)
from tg_flowmap.launcher.ui import (
    CUSTOM_STYLE,
    HAS_RICH_UI,
    Choice,
    Separator,
    console,
    get_config_path,
    get_demo_bot_path,
    get_output_dir,
    is_interactive,
    open_in_browser,
    questionary,
)
from tg_flowmap.launcher.ui import (
    clean_input_path as clean_input_path,
)
from tg_flowmap.sast.parser import AstParser

RESERVED_CLI_COMMANDS = {
    "sast", "code", "scan", "dast", "crawl", "bot", "compare", "diff", "bench"
}


def _find_uncached_emoji_ids(emoji_ids: set[str]) -> list[str]:
    from tg_flowmap.sast.emoji import get_default_cache_dir, load_cached_emoji

    numeric_ids = [eid for eid in emoji_ids if eid.isascii() and eid.isdigit()]
    if not numeric_ids:
        return []
    cache_dir = get_default_cache_dir()
    if cache_dir is None:
        return numeric_ids
    return [eid for eid in numeric_ids if not load_cached_emoji(eid, cache_dir)]


def _prompt_emoji_token(uncached_count: int) -> str | None:
    msg = f"✨ В коде обнаружено {uncached_count} некэшированных Telegram Premium эмодзи."
    if HAS_RICH_UI:
        console.print(f"\n[bold magenta]{msg}[/bold magenta]")
    else:
        print(f"\n{msg}")
    if is_interactive():
        raw_tok = questionary.password(
            "🔑 Токен бота для стикеров (Enter для пропуска):",
            style=CUSTOM_STYLE,
        ).ask()
    else:
        raw_tok = getpass.getpass("🔑 Токен бота для стикеров (Enter для пропуска): ").strip()
    return raw_tok.strip() if raw_tok else None


def _print_status_line(message: str, *, rich_style: str | None = None, prefix: str = "") -> None:
    if HAS_RICH_UI:
        body = f"[{rich_style}]{message}[/{rich_style}]" if rich_style else message
        console.print(body)
    else:
        print(f"{prefix}{message}")


def execute_sast_scan(target_path: Path, output_dir: Path | None = None) -> int:
    """Выполняет SAST-анализ и открывает интерактивную HTML-карту в браузере."""
    target_err = validate_sast_target(target_path)
    if target_err is not None:
        _print_status_line(f"❌ {target_err}", rich_style="bold red", prefix="[ERROR] ")
        return 1

    bot_token = load_env_token(target_path)
    parser = AstParser()
    if target_path.is_file():
        parser.parse_file(target_path)
    else:
        parser.parse_dir(target_path)

    if parser.custom_emoji_ids and not bot_token and sys.stdin.isatty():
        uncached_emoji_ids = _find_uncached_emoji_ids(parser.custom_emoji_ids)
        if uncached_emoji_ids:
            bot_token = _prompt_emoji_token(len(uncached_emoji_ids))

    target_out_dir = output_dir or get_output_dir()
    with reserved_sast_output_stem(target_path, target_out_dir) as (bot_name, collision_renamed):
        if collision_renamed:
            _print_status_line(f"Имя отчёта в {target_out_dir} занято; используем '{bot_name}'.", rich_style="yellow")

        output_html = target_out_dir / f"{bot_name}_map.html"
        output_md = target_out_dir / f"{bot_name}_report.md"
        output_json = target_out_dir / f"{bot_name}_data.json"

        if HAS_RICH_UI:
            console.print(f"\n[bold cyan]🚀 Анализ своего бота:[/bold cyan] [underline]{target_path.resolve()}[/underline]")
        else:
            print(f"\n🚀 Запуск анализа для: {target_path.resolve()}")

        exit_code = run_analysis(
            target_path=target_path,
            output_html=output_html,
            output_md=output_md,
            output_json=output_json,
            bot_token=bot_token,
            parser=parser,
        )
        if exit_code == 0:
            open_in_browser(output_html)
        return exit_code


def handle_sast_action() -> None:
    if HAS_RICH_UI:
        console.print("\n[bold cyan]🔍 Анализ своего бота (Zero-Runtime SAST)[/bold cyan]")
        console.print("[dim]Поиск тупиков, битых коллбэков, дубликатов и экранов без «Назад» без запуска кода[/dim]\n")
    else:
        print("\n─" * 60)
        print("  🔍 Анализ своего бота (SAST)")
        print("─" * 60)

    if is_interactive():
        raw = questionary.text(
            "📁 Перетащите файл (.py) или папку бота (Enter для отмены):",
            style=CUSTOM_STYLE,
        ).ask()
    else:
        raw = input("📁 Путь к файлу/папке бота (или Enter для отмены): ").strip()

    if not raw or not raw.strip():
        if HAS_RICH_UI:
            console.print("[yellow]Отмена.[/yellow]")
        return

    path = clean_input_path(raw)
    if not path:
        err_msg = f"❌ Путь не найден: {raw}"
        if HAS_RICH_UI:
            console.print(f"[bold red]{err_msg}[/bold red]")
        else:
            print(f"[ERROR] {err_msg}")
        return

    execute_sast_scan(path)


def handle_dast_action() -> None:
    cfg_file = get_config_path()

    if HAS_RICH_UI:
        console.print("\n[bold green]🕵️  Обход чужого бота (Telethon DAST)[/bold green]")
        console.print("[dim]Исследование воронки конкурента юзерботом в реальном времени[/dim]\n")
    else:
        print("\n─" * 60)
        print("  🕵️  Обход чужого бота (DAST)")
        print("─" * 60)

    if not is_telethon_configured(cfg_file):
        if not run_telegram_config_wizard(cfg_file):
            if HAS_RICH_UI:
                console.print("[yellow]Обход отменён: Telethon не настроен.[/yellow]")
            return

    if is_interactive():
        bot_username = questionary.text(
            "🤖 Юзернейм чужого бота (например, @example_bot):",
            validate=lambda v: len(v.strip().lstrip("@")) > 0 or "Юзернейм бота не может быть пустым",
            style=CUSTOM_STYLE,
        ).ask()
    else:
        bot_username = input("🤖 Юзернейм чужого бота: ").strip()

    if not bot_username or not bot_username.strip().lstrip("@"):
        if HAS_RICH_UI:
            console.print("[yellow]Отмена.[/yellow]")
        return

    out_dir = get_output_dir()
    if HAS_RICH_UI:
        console.print(f"\n[bold cyan]🚀 Обход чужого бота {bot_username}...[/bold cyan]")
    else:
        print(f"\n🚀 Запуск обхода для: {bot_username}")

    exit_code = run_dast_scan(bot_target=bot_username, output_dir=out_dir, config_path=cfg_file)
    if exit_code == 0:
        norm_bot = normalize_bot_username(bot_username)
        clean_bot = safe_bot_slug(norm_bot)
        open_in_browser(out_dir / clean_bot / "map.html")


def handle_compare_action() -> int:
    if HAS_RICH_UI:
        console.print("\n[bold magenta]⚔️  Сравнение своего и чужого бота (AI Benchmark)[/bold magenta]")
        console.print("[dim]Сопоставляет воронки и готовит промпт для нейросети (ChatGPT / Claude)[/dim]\n")
    else:
        print("\n─" * 60)
        print("  ⚔️ Сравнение своего и чужого бота")
        print("─" * 60)

    if is_interactive():
        bot_a = questionary.text(
            "1️⃣  Ваш бот (путь к коду или @bot):",
            validate=lambda v: bool(v.strip()) or "Укажите первого бота",
            style=CUSTOM_STYLE,
        ).ask()
        if not bot_a:
            return 0
        bot_b = questionary.text(
            "2️⃣  Чужой бот (путь к коду или @bot):",
            validate=lambda v: bool(v.strip()) or "Укажите второго бота",
            style=CUSTOM_STYLE,
        ).ask()
        if not bot_b:
            return 0
    else:
        bot_a = input("Ваш бот (путь или @bot): ").strip()
        bot_b = input("Чужой бот (путь или @bot): ").strip()
        if not bot_a or not bot_b:
            print("Отмена.")
            return 0

    raw_a = bot_a.strip().strip('"').strip("'")
    raw_b = bot_b.strip().strip('"').strip("'")
    if not raw_a or not raw_b:
        return 1
    path_a = clean_input_path(raw_a)
    path_b = clean_input_path(raw_b)
    target_a = str(path_a) if path_a is not None else raw_a
    target_b = str(path_b) if path_b is not None else raw_b
    return run_compare(target_a=target_a, target_b=target_b, output_dir=get_output_dir())


def handle_demo_action() -> int:
    demo_file = get_demo_bot_path()
    if not demo_file.exists():
        err_msg = f"[ERROR] Демо-бот не найден: {demo_file}"
        if HAS_RICH_UI:
            console.print(f"[bold red]{err_msg}[/bold red]")
        else:
            print(err_msg)
        return 1

    if HAS_RICH_UI:
        console.print(f"\n[bold yellow]🎨 Демо-тур по готовому примеру ({demo_file.name})[/bold yellow]")
    else:
        print("\n🎨 Запуск демо-примера")

    exit_code = execute_sast_scan(demo_file)

    if exit_code == 0:
        if HAS_RICH_UI:
            console.print(f"\n[bold green]💡 Демонстрационная карта построена![/bold green] [dim]Исходник: {demo_file}[/dim]")
        else:
            print("\n💡 Демонстрационная карта построена!")
    return exit_code


_MENU_KEY_MAP = {
    "": "demo",
    "4": "demo",
    "1": "sast",
    "2": "dast",
    "3": "compare",
    "5": "config",
    "0": "exit",
    "q": "exit",
    "exit": "exit",
}


def _prompt_menu_choice(cfg_file: Path) -> tuple[str | None, bool]:
    """Returns `(choice, should_retry)` for one menu prompt iteration."""
    telethon_badge, _ = get_telethon_status_summary(cfg_file)
    if HAS_RICH_UI:
        console.print()
        console.print(f"[bold cyan]🧭 TG-FLOWMAP v{__version__}[/bold cyan]  [dim]•[/dim]  Telethon: {telethon_badge}")
        console.print("[dim]Аудит своего бота, обход конкурента и AI-бенчмаркинг воронок[/dim]\n")
    else:
        print("\n" + "=" * 60)
        print("  🧭 TG-FLOWMAP — Интерактивный запуск анализатора ботов")
        print("=" * 60)

    if is_interactive():
        try:
            choice = questionary.select(
                "Выберите действие:",
                choices=[
                    Choice("🔍 1. Анализ своего бота          (исходный код .py)", value="sast"),
                    Choice("🕵️  2. Обход чужого бота          (Telegram @username)", value="dast"),
                    Choice("⚔️  3. Сравнить своего и чужого   (AI UX Benchmark)", value="compare"),
                    Choice("🎨 4. Демо-тур                   (пример готовой карты)", value="demo"),
                    Choice("⚙️  5. Настройки API              (config.json)", value="config"),
                    Separator(),
                    Choice("🚪 0. Выход", value="exit"),
                ],
                style=CUSTOM_STYLE,
            ).ask()
        except (KeyboardInterrupt, EOFError):
            return None, False
        return choice, False

    print("  [1] 🔍 Анализ своего бота (.py)")
    print("  [2] 🕵️  Обход чужого бота (@username)")
    print("  [3] ⚔️  Сравнить своего и чужого (AI Benchmark)")
    print("  [4] 🎨 Демо-тур (Sample Bot)")
    print("  [5] ⚙️  Настройки API (config.json)")
    print("  [0] 🚪 Выход")
    try:
        raw_c = input("Выбор [4]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None, False
    choice = _MENU_KEY_MAP.get(raw_c)
    if choice is None:
        print(f"[ERROR] Неизвестный пункт меню: {raw_c!r}. Выберите от 0 до 5.")
        return None, True
    return choice, False


def interactive_menu() -> None:
    cfg_file = get_config_path()
    handlers = {
        "sast": handle_sast_action,
        "dast": handle_dast_action,
        "compare": handle_compare_action,
        "demo": handle_demo_action,
        "config": handle_config_action,
    }
    while True:
        choice, should_retry = _prompt_menu_choice(cfg_file)
        if should_retry:
            continue
        if not choice or choice == "exit":
            _print_status_line("До свидания!", rich_style="dim")
            break
        action = handlers.get(choice)
        if action is not None:
            action()
