"""Загрузка и нормализация данных SAST/DAST-источников для режима сравнения."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from tg_flowmap.core.comparison_metrics import (
    collect_dast_schema_warnings,
    extract_metrics_from_bot_map,
    extract_metrics_from_dast_graph,
)
from tg_flowmap.core.fs_utils import safe_bot_slug
from tg_flowmap.dast.config import normalize_bot_username
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser

logger = logging.getLogger(__name__)


def _looks_like_source_path(target: str) -> bool:
    """Returns True when target syntactically refers to a filesystem path rather than a bot username."""
    stripped = target.strip()
    low = stripped.lower()
    if not stripped or low.startswith(("https://", "http://", "tg://", "t.me/", "telegram.me/")):
        return False
    if "/" in stripped or "\\" in stripped:
        return True
    if stripped.startswith("@"):
        return False
    return (
        stripped in (".", "..")
        or Path(stripped).suffix.lower() in (".py", ".json", ".txt", ".md")
    )


def _build_sast_bot_map(parser: AstParser, path: Path):
    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
        definite_menu_commands=parser.definite_menu_commands,
        skipped_files=parser.skipped_files,
        skipped_directories=parser.skipped_directories,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
        no_python_sources=(not parser.parsed_files and not parser.skipped_files and not parser.nodes),
        target_path=path,
        discovered_callbacks=parser.state.discovered_callbacks,
    )
    return analyzer.build_map()


def _load_sast_target(path: Path) -> dict | None:
    if path.is_file() and path.suffix.lower() != ".py":
        logger.error("Неподдерживаемый тип файла %s: для SAST-анализа требуется .py.", path)
        return None
    parser = AstParser()
    if path.is_file():
        parser.parse_file(path)
    else:
        parser.parse_dir(path)

    skipped_count = len({filepath for filepath, _ in parser.skipped_files})
    skipped_dirs = len({dir_path for dir_path, _ in parser.skipped_directories})
    if not parser.parsed_files:
        errors = parser.skipped_files + parser.skipped_directories
        if errors:
            first_path, first_error = errors[0]
            logger.error("Не удалось разобрать исходники %s (%s: %s)", path, first_path.name, first_error)
        else:
            logger.error("В %s не найдено Python-файлов (.py) для анализа.", path)
        return None
    if skipped_count:
        logger.warning("Неполный анализ %s: пропущено файлов: %d", path, skipped_count)
    if skipped_dirs:
        logger.warning("Неполный анализ %s: недоступно каталогов: %d", path, skipped_dirs)

    bot_map = _build_sast_bot_map(parser, path)
    incomplete_cov = any(i.issue_type == "incomplete_coverage" for i in bot_map.issues)
    if incomplete_cov:
        logger.warning("Неполный статический анализ %s: обнаружены нераспознанные обработчики или пустой граф.", path)
    issue_types = ("incomplete_coverage", "no_sources", "syntax_error", "directory_error")
    return {
        "skipped_files": skipped_count,
        "skipped_directories": skipped_dirs,
        "incomplete_coverage": incomplete_cov,
        "issues": [{"issue_type": i.issue_type, "message": i.message} for i in bot_map.issues if i.issue_type in issue_types],
        "metrics": extract_metrics_from_bot_map(bot_map),
        "screens": [
            {
                "screen_id": nid,
                "title": node.title,
                "buttons": [b.text for b in node.keyboard.all_buttons()] if node.keyboard else [],
            }
            for nid, node in bot_map.nodes.items()
        ],
    }


def _find_dast_snapshot_path(target: str, norm_bot: str, out_dir: Path) -> tuple[Path | None, bool]:
    out_root = out_dir.resolve()
    cand = out_dir / safe_bot_slug(norm_bot) / "graph.json"
    try:
        try:
            cand.lstat()
        except FileNotFoundError:
            legacy_clean = target.lstrip("@").strip()
            if not legacy_clean:
                return None, False
            legacy_cand = out_dir / legacy_clean / "graph.json"
            if not legacy_cand.resolve().is_relative_to(out_root):
                return None, False
            legacy_cand.lstat()
            cand = legacy_cand
        if not cand.resolve().is_relative_to(out_root):
            logger.error("Снимок %s находится вне каталога отчётов %s.", cand, out_dir)
            return None, True
        return cand, False
    except FileNotFoundError:
        return None, False
    except OSError as exc:
        logger.warning("Не удалось проверить снимок %s: %s", cand, exc)
        return None, True


def _parse_dast_graph_nodes(graph_data: dict) -> tuple[list[dict], list[dict]] | None:
    if "nodes" in graph_data:
        nodes_data = graph_data.get("nodes")
    elif "screens" in graph_data:
        nodes_data = graph_data.get("screens")
    else:
        nodes_data = None
    if not isinstance(nodes_data, (list, dict)):
        return None

    nodes: list[dict] = []
    if isinstance(nodes_data, dict):
        for key, value in nodes_data.items():
            if isinstance(value, dict):
                node_copy = dict(value)
                node_copy.setdefault("id", str(key))
                node_copy.setdefault("screen_id", str(key))
                if not node_copy.get("title") and not node_copy.get("text") and not node_copy.get("text_normalized"):
                    node_copy["title"] = str(key)
                nodes.append(node_copy)
            else:
                nodes.append(value)
    else:
        nodes = list(nodes_data)

    raw_edges = graph_data.get("edges")
    edges = [] if raw_edges is None else raw_edges
    if (
        not isinstance(edges, list)
        or not all(isinstance(edge, dict) for edge in edges)
        or not all(isinstance(node, dict) for node in nodes)
    ):
        raise ValueError("ожидались списки объектов для экранов и переходов")
    return nodes, edges


def _validate_dast_bot_owner(graph_data: dict, nodes: list[dict], norm_bot: str, cand: Path) -> bool:
    owners: set[str] = set()
    top_bot = graph_data.get("bot")
    if isinstance(top_bot, str) and top_bot.strip():
        owners.add(normalize_bot_username(top_bot))
    for node in nodes:
        nbot = node.get("bot")
        if isinstance(nbot, str) and nbot.strip():
            owners.add(normalize_bot_username(nbot))
    if owners and owners != {norm_bot}:
        logger.error("Снимок %s принадлежит другому боту (%s вместо %s).", cand, ", ".join(sorted(owners)), norm_bot)
        return False
    return True


def _build_dast_screen_entry(node: dict) -> dict:
    fallback_id = node.get("id") or node.get("screen_id")
    preview_src = node.get("text_normalized") or node.get("text")
    default_title = preview_src.splitlines()[0][:40] if preview_src else fallback_id
    return {
        "screen_id": fallback_id,
        "title": node.get("title") or default_title,
        "buttons": node.get("buttons") if isinstance(node.get("buttons"), list) else [],
    }


def _normalize_crawl_meta(raw_meta: object) -> dict:
    if not isinstance(raw_meta, dict):
        return {"status": "unknown", "complete": None}
    crawl_meta = dict(raw_meta)
    if "complete" in crawl_meta and crawl_meta["complete"] is not None and not isinstance(crawl_meta["complete"], bool):
        crawl_meta["complete"] = None
    return crawl_meta


def _load_dast_target(cand: Path, norm_bot: str) -> dict | None:
    try:
        graph_data = json.loads(cand.read_text(encoding="utf-8"))
        if not isinstance(graph_data, dict):
            logger.warning("Некорректный формат графа в %s: ожидался JSON-объект.", cand)
            return None
        parsed = _parse_dast_graph_nodes(graph_data)
        if parsed is None:
            logger.warning("Некорректная структура графа в %s: отсутствует корректное поле 'nodes' или 'screens'.", cand)
            return None
        nodes, edges = parsed
        schema_warnings: list[str] = collect_dast_schema_warnings(graph_data)
        for node in nodes:
            raw_btns = node.get("buttons")
            if raw_btns is not None and not isinstance(raw_btns, list):
                schema_warnings.append(
                    f"Некорректный тип поля buttons у экрана {node.get('id') or node.get('screen_id') or '?'}: ожидался список."
                )
        if not _validate_dast_bot_owner(graph_data, nodes, norm_bot, cand):
            return None
        return {
            "metrics": extract_metrics_from_dast_graph(graph_data, nodes, edges),
            "screens": [_build_dast_screen_entry(node) for node in nodes],
            "crawl_meta": _normalize_crawl_meta(graph_data.get("crawl_meta")),
            **({"schema_warnings": list(dict.fromkeys(schema_warnings))} if schema_warnings else {}),
        }
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Ошибка загрузки данных графа из %s: %s", cand, exc)
        return None


def load_target_data(target: str, out_dir: Path, *, fallback_dir: Path | None = None) -> dict | None:
    """Загружает метрики и список экранов из исходников бота или из DAST `graph.json`."""
    stripped = (target or "").strip()
    if not stripped:
        logger.error("Источник для сравнения не указан (пустой путь).")
        return None

    path = Path(stripped)
    explicit_local_path = "/" in stripped or "\\" in stripped or not stripped.startswith("@")
    if explicit_local_path and path.exists():
        return _load_sast_target(path)

    if _looks_like_source_path(target):
        logger.error("Путь для сравнения не найден: %s", target)
        return None

    norm_bot = normalize_bot_username(target)
    cand, had_error = _find_dast_snapshot_path(target, norm_bot, out_dir)
    if had_error:
        return None
    if cand is not None:
        return _load_dast_target(cand, norm_bot)

    if fallback_dir is not None:
        data = load_target_data(target, fallback_dir)
        if data is not None:
            data["fallback_snapshot"] = str(fallback_dir.resolve())
        return data

    default_cand = out_dir / safe_bot_slug(norm_bot) / "graph.json"
    logger.error("Источник для сравнения не найден: %s (ожидался путь или %s)", target, default_cand)
    return None
