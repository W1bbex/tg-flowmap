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


def load_target_data(target: str, out_dir: Path, *, fallback_dir: Path | None = None) -> dict | None:
    """Загружает метрики и список экранов из исходников бота или из DAST `graph.json`."""
    stripped = (target or "").strip()
    if not stripped:
        logger.error("Источник для сравнения не указан (пустой путь).")
        return None
    p = Path(stripped)
    explicit_local_path = "/" in stripped or "\\" in stripped or not stripped.startswith("@")
    if explicit_local_path and p.exists():
        if p.is_file() and p.suffix.lower() != ".py":
            logger.error("Неподдерживаемый тип файла %s: для SAST-анализа требуется .py.", p)
            return None
        parser = AstParser()
        if p.is_file():
            parser.parse_file(p)
        else:
            parser.parse_dir(p)

        skipped_count = len({filepath for filepath, _ in parser.skipped_files})
        skipped_dirs = len({path for path, _ in parser.skipped_directories})
        if not parser.parsed_files:
            errors = parser.skipped_files + parser.skipped_directories
            if errors:
                first_path, first_error = errors[0]
                logger.error("Не удалось разобрать исходники %s (%s: %s)", p, first_path.name, first_error)
            else:
                logger.error("В %s не найдено Python-файлов (.py) для анализа.", p)
            return None
        if skipped_count:
            logger.warning("Неполный анализ %s: пропущено файлов: %d", p, skipped_count)
        if skipped_dirs:
            logger.warning("Неполный анализ %s: недоступно каталогов: %d", p, skipped_dirs)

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
            target_path=p,
            discovered_callbacks=parser.state.discovered_callbacks,
        )
        bot_map = analyzer.build_map()
        incomplete_cov = any(i.issue_type == "incomplete_coverage" for i in bot_map.issues)
        if incomplete_cov:
            logger.warning("Неполный статический анализ %s: обнаружены нераспознанные обработчики или пустой граф.", p)
        return {
            "skipped_files": skipped_count,
            "skipped_directories": skipped_dirs,
            "incomplete_coverage": incomplete_cov,
            "issues": [{"issue_type": i.issue_type, "message": i.message} for i in bot_map.issues if i.issue_type in ("incomplete_coverage", "no_sources", "syntax_error", "directory_error")],
            "metrics": extract_metrics_from_bot_map(bot_map),
            "screens": [
                {
                    "screen_id": nid,
                    "title": n.title,
                    "buttons": [b.text for b in n.keyboard.all_buttons()] if n.keyboard else [],
                }
                for nid, n in bot_map.nodes.items()
            ],
        }

    if _looks_like_source_path(target):
        logger.error("Путь для сравнения не найден: %s", target)
        return None

    norm_bot = normalize_bot_username(target)
    safe_bot = safe_bot_slug(norm_bot)
    cand = out_dir / safe_bot / "graph.json"
    try:
        try:
            cand.lstat()
        except FileNotFoundError:
            legacy_clean = target.lstrip("@").strip()
            if legacy_clean:
                legacy_cand = out_dir / legacy_clean / "graph.json"
                if legacy_cand.resolve().is_relative_to(out_dir.resolve()):
                    legacy_cand.lstat()
                    cand = legacy_cand
                else:
                    raise
            else:
                raise
        if not cand.resolve().is_relative_to(out_dir.resolve()):
            logger.error("Снимок %s находится вне каталога отчётов %s.", cand, out_dir)
            return None
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Не удалось проверить снимок %s: %s", cand, exc)
        return None
    else:
        try:
            graph_data = json.loads(cand.read_text(encoding="utf-8"))
            if not isinstance(graph_data, dict):
                logger.warning("Некорректный формат графа в %s: ожидался JSON-объект.", cand)
                return None
            if "nodes" in graph_data:
                nodes_data = graph_data.get("nodes")
            elif "screens" in graph_data:
                nodes_data = graph_data.get("screens")
            else:
                nodes_data = None
            if not isinstance(nodes_data, (list, dict)):
                logger.warning("Некорректная структура графа в %s: отсутствует корректное поле 'nodes' или 'screens'.", cand)
                return None
            nodes: list[dict] = []
            if isinstance(nodes_data, dict):
                for k, v in nodes_data.items():
                    if isinstance(v, dict):
                        node_copy = dict(v)
                        node_copy.setdefault("id", str(k))
                        node_copy.setdefault("screen_id", str(k))
                        if not node_copy.get("title") and not node_copy.get("text") and not node_copy.get("text_normalized"):
                            node_copy["title"] = str(k)
                        nodes.append(node_copy)
                    else:
                        nodes.append(v)
            else:
                nodes = list(nodes_data)
            raw_edges = graph_data.get("edges")
            edges = [] if raw_edges is None else raw_edges
            if (not isinstance(edges, list) or not all(isinstance(edge, dict) for edge in edges)
                or not all(isinstance(node, dict) for node in nodes)):
                raise ValueError("ожидались списки объектов для экранов и переходов")
            schema_warnings: list[str] = collect_dast_schema_warnings(graph_data)
            for n in nodes:
                raw_btns = n.get("buttons")
                if raw_btns is not None and not isinstance(raw_btns, list):
                    schema_warnings.append(
                        f"Некорректный тип поля buttons у экрана {n.get('id') or n.get('screen_id') or '?'}: ожидался список."
                    )
            owners: set[str] = set()
            top_bot = graph_data.get("bot")
            if isinstance(top_bot, str) and top_bot.strip():
                owners.add(normalize_bot_username(top_bot))
            for n in nodes:
                nbot = n.get("bot")
                if isinstance(nbot, str) and nbot.strip():
                    owners.add(normalize_bot_username(nbot))
            if owners and owners != {norm_bot}:
                logger.error("Снимок %s принадлежит другому боту (%s вместо %s).", cand, ", ".join(sorted(owners)), norm_bot)
                return None
            screens_list: list[dict] = [
                {
                    "screen_id": n.get("id") or n.get("screen_id"),
                    "title": (
                        n.get("title")
                        or (
                            (n.get("text_normalized") or n.get("text") or n.get("id") or "").splitlines()[0][:40]
                            if (n.get("text_normalized") or n.get("text"))
                            else (n.get("id") or n.get("screen_id"))
                        )
                    ),
                    "buttons": n.get("buttons") if isinstance(n.get("buttons"), list) else [],
                }
                for n in nodes
            ]
            raw_meta = graph_data.get("crawl_meta")
            if "crawl_meta" in graph_data and not isinstance(raw_meta, dict):
                schema_warnings.append("Некорректный тип поля crawl_meta в graph.json: ожидался объект.")
                crawl_meta: dict = {"status": "unknown", "complete": None}
            elif isinstance(raw_meta, dict):
                crawl_meta = dict(raw_meta)
                if "complete" in crawl_meta and crawl_meta["complete"] is not None and not isinstance(crawl_meta["complete"], bool):
                    schema_warnings.append("Некорректный тип crawl_meta.complete: ожидалось булево значение.")
                    crawl_meta["complete"] = None
            else:
                crawl_meta = {"status": "unknown", "complete": None}
            return {
                "metrics": extract_metrics_from_dast_graph(graph_data, nodes, edges),
                "screens": screens_list,
                "crawl_meta": crawl_meta,
                **({"schema_warnings": list(dict.fromkeys(schema_warnings))} if schema_warnings else {}),
            }
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logger.warning("Ошибка загрузки данных графа из %s: %s", cand, e)
            return None

    if fallback_dir is not None:
        data = load_target_data(target, fallback_dir)
        if data is not None:
            data["fallback_snapshot"] = str(fallback_dir.resolve())
        return data
    logger.error("Источник для сравнения не найден: %s (ожидался путь или %s)", target, cand)
    return None
