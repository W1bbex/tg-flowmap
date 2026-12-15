from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from tg_flowmap import __version__
from tg_flowmap.compare_loader import load_target_data
from tg_flowmap.core.comparator import BotComparator
from tg_flowmap.core.env import load_env_token
from tg_flowmap.core.fs_utils import atomic_write_text, truncate_utf8_bytes
from tg_flowmap.core.models import BotMap
from tg_flowmap.launcher.ui import setup_console_utf8
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.markdown_report import build_sast_markdown_report
from tg_flowmap.sast.parser import AstParser
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


def _load_sast_emojis(
    parser: AstParser,
    bot_map: BotMap,
    target_path: Path,
    bot_token: str | None,
) -> None:
    if not parser.custom_emoji_ids:
        return
    token = bot_token or load_env_token(target_path)
    if token:
        from tg_flowmap.sast.emoji import fetch_custom_emojis

        try:
            bot_map.custom_emojis = fetch_custom_emojis(token, parser.custom_emoji_ids)
        except OSError as exc:
            print(f"⚠️ Предупреждение: не удалось загрузить кэш эмодзи ({exc}), отчёт сохранён без них.", file=sys.stderr)
        return

    from tg_flowmap.sast.emoji import get_default_cache_dir, load_cached_emoji

    try:
        cache_dir = get_default_cache_dir()
    except OSError as exc:
        print(f"⚠️ Предупреждение: кэш эмодзи недоступен ({exc}), отчёт сохранён без него.", file=sys.stderr)
        return
    if cache_dir is None:
        print("⚠️ Предупреждение: кэш эмодзи недоступен, отчёт сохранён без него.", file=sys.stderr)
        return

    cached = {}
    for eid in parser.custom_emoji_ids:
        data_url = load_cached_emoji(eid, cache_dir)
        if data_url:
            cached[eid] = data_url
    if cached:
        bot_map.custom_emojis = cached


def _trim_stem(stem: str, max_len: int = 180) -> str:
    if len(stem.encode("utf-8")) <= max_len:
        return stem
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8]
    prefix = truncate_utf8_bytes(stem, max(1, max_len - 9)) or "report"
    return f"{prefix}_{digest}"


def resolve_sast_output_stem(
    target_path: Path,
    out_dir: Path,
    *,
    reserve: bool = False,
    _owner: str | None = None,
) -> tuple[str, bool]:
    """Resolves output artifact stem while avoiding silent cross-project overwrites."""
    resolved_target = str(target_path.resolve())
    base_stem = _trim_stem((target_path.stem if target_path.is_file() else target_path.resolve().name) or "report")

    def _conflicts(stem: str) -> bool:
        data_file = out_dir / f"{stem}_data.json"
        artifacts = [data_file, out_dir / f"{stem}_report.md", out_dir / f"{stem}_map.html"]
        if not any(path.exists() or path.is_symlink() for path in artifacts):
            return False
        try:
            payload = json.loads(data_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        prev_src = payload.get("source_path") if isinstance(payload, dict) else None
        return prev_src != resolved_target

    def _try_claim(stem: str) -> bool:
        if not reserve:
            return True
        out_dir.mkdir(parents=True, exist_ok=True)
        lock_file = out_dir / f".{stem}.sast.lock"
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # Even the same source must acquire a different reservation.
            return False
        keep_lock = False
        try:
            try:
                owner = (_owner or uuid4().hex).encode("ascii")
                if os.write(fd, owner) != len(owner):
                    raise OSError("Incomplete SAST lock write")
            finally:
                os.close(fd)
            # Recheck after exclusive acquisition: another scan may have
            # published artifacts since the optimistic check above.
            keep_lock = not _conflicts(stem)
            return keep_lock
        finally:
            if not keep_lock:
                lock_file.unlink(missing_ok=True)

    if not _conflicts(base_stem) and _try_claim(base_stem):
        return base_stem, False

    parent_raw = target_path.resolve().parent.name
    parent_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", parent_raw).strip("_")
    if parent_slug and parent_slug != base_stem:
        parent_stem = _trim_stem(f"{parent_slug}_{base_stem}")
        if not _conflicts(parent_stem) and _try_claim(parent_stem):
            return parent_stem, True

    short_hash = hashlib.sha1(resolved_target.encode("utf-8")).hexdigest()[:6]
    hashed_stem = _trim_stem(f"{base_stem}_{short_hash}")
    stem, suffix = hashed_stem, 2
    while _conflicts(stem) or not _try_claim(stem):
        stem = _trim_stem(f"{hashed_stem}_{suffix}")
        suffix += 1
    return stem, True


@contextmanager
def reserved_sast_output_stem(target_path: Path, out_dir: Path) -> Iterator[tuple[str, bool]]:
    """Reserves an output stem via lock file and releases the lock on exit."""
    owner = uuid4().hex
    stem, collision_renamed = resolve_sast_output_stem(target_path, out_dir, reserve=True, _owner=owner)
    lock_file = out_dir / f".{stem}.sast.lock"
    try:
        yield stem, collision_renamed
    finally:
        try:
            if lock_file.read_text(encoding="ascii", errors="replace") == owner:
                lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def _print_sast_summary(parser: AstParser, bot_map: BotMap, target_path: Path) -> None:
    stats = bot_map.stats
    print("=" * 60)
    print("  🧭 TG-FLOWMAP — Telegram Bot Analyzer (SAST)")
    print("=" * 60)
    print(f"Цель:              {target_path.resolve()}")
    print(f"Всего экранов:     {stats.get('total_nodes', 0)}")
    print(f"Всего кнопок:      {stats.get('total_buttons', 0)}")
    print(f"Всего связей:      {stats.get('total_edges', 0)}")
    print(f"Непроверенных:     {stats.get('unverified_buttons', 0)}")
    print(f"Клавиатур найдено: {len(parser.keyboards)}")
    print(f"Дубликатов экранов:{stats.get('duplicate_screens', 0)}")
    if parser.custom_emoji_ids:
        print(f"Премиум эмодзи:    {len(parser.custom_emoji_ids)} (в кэше: {len(bot_map.custom_emojis)})")
    print(f"Тупиков (Dead-end):{stats.get('dead_ends', 0)}")
    print(f"Ошибок эмодзи:     {stats.get('broken_emojis', 0)}")
    print(f"Без кнопки Назад:  {stats.get('missing_backs', 0)}")
    print(f"Скрытых команд:    {stats.get('orphan_commands', 0)}")
    print(f"Призрачных команд: {stats.get('ghost_commands', 0)}")
    print("-" * 60)

    if bot_map.issues:
        print("\n🔍 НАЙДЕННЫЕ ДЕФЕКТЫ И ПРЕДУПРЕЖДЕНИЯ:")
        for idx, issue in enumerate(bot_map.issues, 1):
            icon = "❌" if issue.severity == "error" else "⚠️" if issue.severity == "warning" else "ℹ️"
            src_info = ""
            if issue.source_file:
                p = Path(issue.source_file).name
                line = f":{issue.line_number}" if issue.line_number else ""
                src_info = f" ({p}{line})"
            print(f"  {idx}. {icon} [{issue.issue_type.upper()}] {issue.message}{src_info}")
        print()
    else:
        print("\n✅ Дефектов и тупиков не обнаружено!")


def _write_sast_outputs(
    bot_map: BotMap,
    target_path: Path,
    output_md: Path | None,
    output_html: Path | None,
    output_json: Path | None,
) -> None:
    if output_md:
        atomic_write_text(output_md, build_sast_markdown_report(bot_map, target_path))
        print(f"📄 Отчёт сохранён: {output_md.resolve()}")

    if output_html:
        HtmlVisualizer(bot_map).render(output_html)
        print(f"📊 Интерактивная карта сохранена: {output_html.resolve()}")

    if output_json:
        payload = bot_map.to_dict()
        payload["source_path"] = str(target_path.resolve())
        atomic_write_text(output_json, json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"📦 JSON-структура сохранена: {output_json.resolve()}")


def validate_sast_target(target_path: Path) -> str | None:
    if not target_path.exists():
        return f"Целевой путь не существует: {target_path}"
    if target_path.is_file() and target_path.suffix.lower() != ".py":
        return f"Неподдерживаемый тип файла: {target_path.name} (ожидается .py или каталог)."
    return None


def _resolve_compare_display_names(
    target_a: str,
    path_a: Path,
    target_b: str,
    path_b: Path,
) -> tuple[str, str]:
    name_a = (path_a.resolve().name or target_a) if path_a.exists() else target_a
    name_b = (path_b.resolve().name or target_b) if path_b.exists() else target_b
    if name_a != name_b:
        return name_a, name_b
    if path_a.exists() and path_b.exists():
        res_a = path_a.resolve()
        res_b = path_b.resolve()
        if res_a != res_b:
            try:
                common = Path(os.path.commonpath([str(res_a), str(res_b)]))
                rel_a = res_a.relative_to(common).as_posix()
                rel_b = res_b.relative_to(common).as_posix()
            except ValueError:
                rel_a = res_a.as_posix()
                rel_b = res_b.as_posix()
            return f"{rel_a} [A]", f"{rel_b} [B]"
    return f"{name_a} [A]", f"{name_b} [B]"


def run_analysis(
    target_path: Path,
    output_html: Path | None = None,
    output_json: Path | None = None,
    strict: bool = False,
    bot_token: str | None = None,
    parser: AstParser | None = None,
    output_md: Path | None = None,
) -> int:
    setup_console_utf8()

    target_err = validate_sast_target(target_path)
    if target_err is not None:
        print(f"[ERROR] {target_err}", file=sys.stderr)
        return 1

    if parser is None:
        parser = AstParser()
        if target_path.is_file():
            parser.parse_file(target_path)
        else:
            parser.parse_dir(target_path)

    if parser.skipped_files:
        print(
            f"⚠️ Предупреждение: пропущено файлов из-за ошибок чтения или разбора: {len(parser.skipped_files)}",
            file=sys.stderr,
        )
        for sp, err in parser.skipped_files:
            print(f"   - {sp.name}: {err}", file=sys.stderr)

    if parser.skipped_directories:
        print("⚠️ Недоступны каталоги, число пропущенных файлов неизвестно:", file=sys.stderr)
        for directory, err in parser.skipped_directories:
            print(f"   - {directory}: {err}", file=sys.stderr)

    no_python_sources = not (parser.parsed_files or parser.skipped_files or parser.skipped_directories or parser.nodes)
    if no_python_sources:
        print(f"⚠️ Предупреждение: в {target_path} не найдено Python-файлов (.py) для анализа.", file=sys.stderr)

    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        skipped_files=parser.skipped_files,
        skipped_directories=parser.skipped_directories,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
        definite_menu_commands=parser.definite_menu_commands,
        no_python_sources=no_python_sources,
        target_path=target_path,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
        discovered_callbacks=parser.state.discovered_callbacks,
    )
    bot_map = analyzer.build_map()

    _load_sast_emojis(parser, bot_map, target_path, bot_token)
    _print_sast_summary(parser, bot_map, target_path)
    _write_sast_outputs(bot_map, target_path, output_md, output_html, output_json)

    stats = bot_map.stats
    has_errors = (
        any(i.severity == "error" for i in bot_map.issues)
        or (stats.get("dead_ends", 0) > 0)
        or (stats.get("broken_emojis", 0) > 0)
    )
    empty_bot_map = parser.has_bot_signals and not parser.nodes
    if strict and (has_errors or parser.skipped_files or parser.skipped_directories or no_python_sources or empty_bot_map):
        print("\n[STRICT MODE] Обнаружены критические ошибки! Выход с кодом 1.")
        return 1

    return 0


def run_dast_scan(
    bot_target: str,
    output_dir: Path | None = None,
    config_path: Path | None = None,
    speed_profile: str | None = None,
) -> int:
    import asyncio
    import importlib.util

    if importlib.util.find_spec("telethon") is None:
        print(
            "[ERROR] Для DAST режима требуется Telethon.\n"
            'Установите зависимость: pip install "tg-flowmap[dast]"',
            file=sys.stderr,
        )
        return 1

    try:
        from tg_flowmap.dast.config import load_config, normalize_bot_username
        from tg_flowmap.dast.reports import generate_reports
        from tg_flowmap.dast.scheduler import run_scan
        from tg_flowmap.dast.state import State
    except Exception as e:
        print(f"[ERROR] Ошибка инициализации DAST модулей: {e}", file=sys.stderr)
        return 1

    bot_name = normalize_bot_username(bot_target)
    cfg_file = config_path or Path("config.json")
    if not cfg_file.exists():
        print(
            f"[ERROR] Не найден конфигурационный файл: {cfg_file}\n"
            "Создайте config.json с параметрами api_id и api_hash (см. config.example.json)",
            file=sys.stderr,
        )
        return 1

    try:
        cfg = load_config(cfg_file)
    except (ValueError, OSError) as e:
        print(f"[ERROR] Ошибка чтения конфигурации {cfg_file}: {e}", file=sys.stderr)
        return 1
    if speed_profile is not None:
        cfg.apply_speed_profile(speed_profile)
    if output_dir is not None:
        cfg.custom_output_dir = output_dir

    print("=" * 60)
    print("  🤖 TG-FLOWMAP — Telegram Bot Crawler (DAST)")
    print("=" * 60)
    print(f"Целевой бот:   {bot_name}")
    print(f"Директория:    {cfg.output_dir.resolve()}")
    print("-" * 60)

    scan_exit_code = 0
    try:
        statuses = asyncio.run(run_scan(cfg, bots=[bot_name]))
        bot_status = statuses.get(bot_name, "error: не получен результат обхода")
        if "error" in bot_status.lower():
            scan_exit_code = 1
            print(f"[ERROR] Обход завершился со статусом: {bot_status}", file=sys.stderr)
    except KeyboardInterrupt:
        scan_exit_code = 130
        print("\n[INFO] Обход прерван пользователем. Прогресс сохранён в БД.")
    except Exception as e:
        print(f"[ERROR] Ошибка выполнения обхода: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 1

    state = State(cfg.db_path)
    try:
        reports = generate_reports(cfg, state, bot_name)
    finally:
        state.close()

    if scan_exit_code == 0:
        print("\n✅ Обход завершён!")
    if reports.get("report"):
        print(f"📄 Отчёт сохранён: {reports.get('report')}")
    if reports.get("map_html"):
        print(f"📊 Интерактивная карта: {reports.get('map_html')}")
    return scan_exit_code


def run_compare(
    target_a: str,
    target_b: str,
    output_dir: Path | None = None,
) -> int:
    out_dir = output_dir or Path("output")

    print("=" * 60)
    print("  ⚔️ TG-FLOWMAP — Telegram Bot Benchmark & Comparison")
    print("=" * 60)
    print(f"Бот A (Исходный):   {target_a}")
    print(f"Бот B (Конкурент):  {target_b}")
    print("-" * 60)

    default_output = Path("output")
    fallback = default_output if out_dir.resolve() != default_output.resolve() else None
    data_a = load_target_data(target_a, out_dir, fallback_dir=fallback)
    data_b = load_target_data(target_b, out_dir, fallback_dir=fallback)
    if data_a is None or data_b is None:
        print("[ERROR] Не удалось загрузить данные для сравнения.", file=sys.stderr)
        return 1

    name_a, name_b = _resolve_compare_display_names(target_a, Path(target_a), target_b, Path(target_b))
    comparator = BotComparator(
        bot_a_name=name_a,
        bot_a_data=data_a,
        bot_b_name=name_b,
        bot_b_data=data_b,
    )

    exported = comparator.export(out_dir)
    print("\n✅ Сравнение успешно завершено!")
    print(f"📊 Отчёт сравнения сохранён: {exported['comparison'].resolve()}")
    print(f"🤖 Промпт для нейросети (ChatGPT / Claude) готов: {exported['llm_prompt'].resolve()}")
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-flowmap",
        description="Unified Telegram Bot Analyzer: Static AST (SAST) + Dynamic Userbot Crawler (DAST) + LLM Benchmarker",
    )
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", help="Доступные режимы анализа")

    sast_parser = subparsers.add_parser("sast", aliases=["code", "scan"], help="Статический анализ кода бота (Zero-Runtime AST)")
    sast_parser.add_argument("target", type=str, help="Путь к файлу бота (.py) или папке проекта")
    sast_parser.add_argument("--strict", action="store_true", help="Возвращать код 1 при критических дефектах (для CI/CD)")
    sast_parser.add_argument("--html", action="store_true", help="Сгенерировать интерактивную HTML-карту")
    sast_parser.add_argument("-t", "--token", type=str, default=None, help="Токен бота для подгрузки оригинальных Premium эмодзи")
    sast_parser.add_argument("-o", "--output-dir", type=str, default="output", help="Директория для отчетов (по умолчанию: output/)")

    dast_parser = subparsers.add_parser("dast", aliases=["crawl", "bot"], help="Динамический реверс-инжиниринг через Telethon юзербота")
    dast_parser.add_argument("bot", type=str, help="Имя или юзернейм целевого бота (например, @example_bot)")
    dast_parser.add_argument("--config", type=str, default="config.json", help="Путь к config.json Telethon")
    dast_parser.add_argument("-o", "--output-dir", type=str, default=None, help="Директория для отчетов (по умолчанию: output/ рядом с config.json)")
    dast_parser.add_argument("--speed", choices=["safe", "balanced", "fast"], default=None, help="Профиль скорости обхода (переопределяет настройки задержек)")

    compare_parser = subparsers.add_parser("compare", aliases=["diff", "bench"], help="Сравнение двух ботов и генерация промпта для ИИ")
    compare_parser.add_argument("target_a", type=str, help="Бот A (путь к коду или @bot)")
    compare_parser.add_argument("target_b", type=str, help="Бот B (путь к коду или @bot конкурента)")
    compare_parser.add_argument("-o", "--output-dir", type=str, default="output", help="Директория для отчетов (по умолчанию: output/)")
    return parser


def main() -> None:
    setup_console_utf8()
    parser = _build_arg_parser()

    args_list = sys.argv[1:]
    if args_list and args_list[0] not in (
        "sast", "code", "scan", "dast", "crawl", "bot", "compare", "diff", "bench",
        "-h", "--help", "-v", "--version",
    ):
        args_list = ["sast"] + args_list

    args = parser.parse_args(args_list)
    if not args.subcommand:
        parser.print_help()
        sys.exit(0)

    if args.subcommand in ("sast", "code", "scan"):
        if not (args.target or "").strip() or not (getattr(args, "output_dir", "output") or "").strip():
            print("[ERROR] Указан пустой путь цели или директории отчётов.", file=sys.stderr)
            sys.exit(1)
        target = Path(args.target)
        target_err = validate_sast_target(target)
        if target_err is not None:
            print(f"[ERROR] {target_err}", file=sys.stderr)
            sys.exit(1)
        out_dir = Path(getattr(args, "output_dir", "output"))
        with reserved_sast_output_stem(target, out_dir) as (stem, collision_renamed):
            if collision_renamed:
                print(f"Имя отчёта в {out_dir} занято; используем '{stem}'.")
            exit_code = run_analysis(
                target_path=target,
                output_md=out_dir / f"{stem}_report.md",
                output_html=(out_dir / f"{stem}_map.html") if getattr(args, "html", False) else None,
                output_json=out_dir / f"{stem}_data.json",
                strict=args.strict,
                bot_token=args.token,
            )
        sys.exit(exit_code)

    if args.subcommand in ("dast", "crawl", "bot"):
        if not (args.bot or "").strip() or (args.output_dir is not None and not str(args.output_dir).strip()) or (args.config is not None and not str(args.config).strip()):
            print("[ERROR] Указан пустой параметр бота, конфигурации или директории отчётов.", file=sys.stderr)
            sys.exit(1)
        sys.exit(
            run_dast_scan(
                bot_target=args.bot,
                output_dir=Path(args.output_dir) if args.output_dir else None,
                config_path=Path(args.config) if args.config else None,
                speed_profile=getattr(args, "speed", None),
            )
        )

    if args.subcommand in ("compare", "diff", "bench"):
        if not (args.target_a or "").strip() or not (args.target_b or "").strip() or not (args.output_dir or "").strip():
            print("[ERROR] Указан пустой источник или директория отчётов для compare.", file=sys.stderr)
            sys.exit(1)
        sys.exit(
            run_compare(
                target_a=args.target_a,
                target_b=args.target_b,
                output_dir=Path(args.output_dir),
            )
        )


if __name__ == "__main__":
    main()
